"""The sign-up link: after the SMS code in WhatsApp, one web page for the rest.

Phone, email and the 6-digit PIN stay in the WhatsApp form. Then the chat sends a
"Verify your identity" button, and the page it opens copies the app's sign-up:
BVN (the bank's SMS code, or the bank's own face page), NIN with a live face
check, and the home address. The PIN chosen in the form starts working when that
is done; an account that chose none (a password, before 26 Dec 2026) sets it last. Switched on with
``WHATSAPP_FLOW_SIGNUP_LINK``; off, sign-up stays wholly inside the form.

The page calls the services the app calls, so the two cannot drift:
``wallet.views.start_wema_identity`` / ``complete_wema_provisioning`` for the
BVN, ``wallet.face_check`` then ``upgrade_wema_identity(at_signup=True)`` for
NIN and face, ``accounts.views.send_tier3_address`` for the address.

What the link is. A 30-minute pointer (``/s/<code>``) to one PendingAction of
type ``signup_web``, bound to the account's WhatsApp link, phone and password.
It only works while the account has no working PIN: finishing turns the PIN on,
and the link closes. A new link retires the old ones. The first
browser that acts on the page holds it (a cookie); a forwarded link opened
elsewhere after that sees only "This link is closed". Link previews never
reach the page.

No raw BVN or NIN is stored. The BVN is kept encrypted on the link, only until
the Tier 2 request that needs it has gone to the bank or the link ends.
"""
import copy
import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import RequestDataTooBig, SuspiciousOperation
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.csrf import csrf_exempt, csrf_protect, ensure_csrf_cookie
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from common.ratelimit import count_in_window, opaque_cache_identifier, ratelimit

from . import guidance, understanding
from .liveness import camera_csp, liveness_context, secure_camera_headers
from .models import PendingAction, WhatsAppLink
from .pin_words import PIN_IN_CHAT

log = logging.getLogger("whatsapp")

ACTION_TYPE = "signup_web"
FACE_PAUSED_TEXT = ("The face check is temporarily not available. Please use the SMS code "
                    "instead.")
OPEN, DONE, RETIRED = "open", "done", "retired"
TTL_SECONDS = 30 * 60
SALT = "whatsapp.signup.web.v1"
#: Selfie frames as base64 in one form post (see verification_web).
MAX_REQUEST_BYTES = 3_000_000
#: How long the Welcome page stays readable in the browser that finished.
DONE_SECONDS = 60 * 60
#: A sign-up left unfinished is offered its link again from the menu this long.
RESUME_HOURS = 24
#: Bank calls one account may make from its links in a day. Generous for a real
#: customer; a link cannot be used to hammer the bank, and asking the chat for
#: a new link does not start the count again. ``codes`` is per SMS code sent.
#: ``bank_failures``: tries the bank did not answer, which are given back to the
#: customer up to this many a day (24 Dec 2026: the bank was down, and after eight
#: tries the page told a new customer to come back tomorrow).
LIMITS = {"bvn_starts": 8, "bvn_faces": 8, "resends": 5, "codes": 8, "faces": 12, "tier3": 3,
          "bank_failures": 20}
LIMIT_SECONDS = 24 * 60 * 60
#: Requests one link may make in five minutes (the page polls every 5 seconds).
LINK_REQUESTS, LINK_WINDOW = 240, 300
OVER_LIMIT_TEXT = "Too many tries for today. Please try again tomorrow."
#: After this many refused face checks, or waits for the account number, the
#: customer may leave NIN and face for later in WhatsApp.
FACE_TRIES_BEFORE_LATER = 2
WAITS_BEFORE_LATER = 3
_T2_SENT = ("pending", "confirmed", "rejected")
#: Carried from a replaced link, so a new link continues where the old one was.
_CARRIED = ("bvn_sealed", "tracking", "sent_to", "t2", "face_fails", "waits", "stage",
            "counted_from", "bank_down_at", *LIMITS)

TICKS_TEXT = "✓ Phone number verified\n✓ Email saved\n✓ App password created"
TICKS_TEXT_PIN = "✓ Phone number verified\n✓ Email saved\n✓ PIN created"
LINK_HEADER = "Verify your identity"
LINK_BODY = ("Verify your BVN and NIN, take a quick face check, add your address, "
             "then create your PIN. About 3 minutes.")
LINK_BODY_NO_BANK = "Add your address, then create your PIN. About 1 minute."
LINK_BODY_PIN = ("Verify your BVN and NIN, take a quick face check, then add your address. "
                 "About 3 minutes.")
LINK_BODY_NO_BANK_PIN = "Add your address to finish. About 1 minute."
#: The BVN is verified: the chat stops asking for it and names what is left. (The page
#: may still need it typed once more for the face check: see ``need_bvn``.)
LEFT_HEADER = "Finish signing up"
BVN_DONE_TEXT = "Your BVN is verified."
LINK_FOOTER = "The link expires in 30 minutes"
LINK_CTA = "Continue"
FORM_DONE_TEXT = ("Password saved. Tap Continue in the chat to verify your identity "
                  "and create your PIN.")
FORM_DONE_TEXT_PIN = "PIN saved. Tap Continue in the chat to verify your identity."
LINK_DOWN_TEXT = ("We couldn't open your sign-up page just now. Reply *continue* in a "
                  "few minutes to try again.")
CLOSED_TEXT = ("Links work for 30 minutes. Nothing you entered was lost. To get a new "
               "link, go back to your chat with Zitch and send Continue.")
OTHER_BROWSER_TEXT = ("This link is already open in another browser. Go back to that "
                      "browser, or send Continue in your chat with Zitch for a new link.")
BANK_DOWN_TEXT = ("We couldn't reach your bank just now. Your details are saved. "
                  "Try again in a minute.")
#: While the page keeps trying the bank by itself (``bank_down`` in the answer).
BANK_WAIT_TEXT = ("Your bank isn't responding right now, so we're trying again for you. You can "
                  "wait here, or close this page and we'll message you on WhatsApp when it's "
                  "time to continue.")
BANK_WAIT_TEXT_NO_MESSAGE = ("Your bank isn't responding right now, so we're trying again for "
                             "you. You can wait here, or send Continue in your chat with Zitch "
                             "later.")
T2_OFF_TEXT = "Not available right now. You can finish this later in WhatsApp."


def live() -> bool:
    from . import flows as F

    return F.signup_link_live()


def _origin() -> str:
    from .verification_web import _public_origin

    return _public_origin()


def _stamp(user) -> str:
    # The phone or the app password changing retires every outstanding link.
    # The PIN is left out: the link itself sets it, and then it is closed.
    value = json.dumps([user.pk, user.phone, user.password])
    return salted_hmac(SALT + ".credentials", value, algorithm="sha256").hexdigest()


def _link_stamp(link) -> list:
    return [link.created.isoformat(), link.linked_at.isoformat() if link.linked_at else ""]


def _new_code() -> str:
    from .router import _CODE_ALPHABET

    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(10))


def _url(pa) -> str:
    return _origin() + reverse("whatsapp_signup", kwargs={"code": pa.approve_code})


def start(user, msisdn) -> str:
    """Mint this account's sign-up link and return its URL. Older links for the
    account are retired; what they had reached is carried over. ValueError when
    the account cannot use one (no chat link, or its PIN is already set)."""
    msisdn = str(msisdn or "").removeprefix("+")
    if not re.fullmatch(r"[1-9][0-9]{7,14}", msisdn):
        raise ValueError("An active WhatsApp link is required")
    _origin()   # refuse to mint a link that cannot be opened
    with transaction.atomic():
        current = get_user_model().objects.select_for_update().filter(
            pk=user.pk, is_active=True).first()
        link = WhatsAppLink.objects.select_for_update().filter(
            user_id=user.pk, wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE).first()
        if current is None or link is None:
            raise ValueError("An active WhatsApp link is required")
        if current.transaction_pin:
            raise ValueError("This account has finished sign-up")
        carried = {}
        since = timezone.now() - timedelta(hours=RESUME_HOURS)
        for old in (PendingAction.objects.select_for_update()
                    .filter(user=current, action_type=ACTION_TYPE, created__gte=since)
                    .exclude(state=DONE).order_by("created")):
            if isinstance(old.payload, dict) and old.payload.get("credentials") == _stamp(current):
                carried = {key: old.payload[key] for key in _CARRIED if key in old.payload}
                # A request still on its way to the bank belongs to the old
                # link; the account's own marks say how it ended.
                if carried.get("t2") not in (*_T2_SENT, "later"):
                    carried.pop("t2", None)
            if old.state == OPEN:
                old.state, old.expires_at = RETIRED, timezone.now()
                old.payload = _without_bvn(old.payload)
                old.save(update_fields=["state", "expires_at", "payload"])
        payload = {**carried, "link_id": link.pk, "link_stamp": _link_stamp(link),
                   "credentials": _stamp(current), "opened_at": 0}
        pa = None
        for _ in range(5):
            try:
                with transaction.atomic():
                    pa = PendingAction.objects.create(
                        user=current, msisdn=msisdn, action_type=ACTION_TYPE, state=OPEN,
                        expires_at=timezone.now() + timedelta(seconds=TTL_SECONDS),
                        payload=payload, approve_code=_new_code())
                break
            except IntegrityError:
                continue
        if pa is None:
            raise ValueError("Could not create a sign-up link")
    _forget_old_bvns()
    return _url(pa)


def _without_bvn(payload) -> dict:
    return {key: value for key, value in (payload or {}).items() if key != "bvn_sealed"}


def _forget_old_bvns() -> None:
    """Drop the encrypted BVN from links nobody came back to. Never raises."""
    try:
        cutoff = timezone.now() - timedelta(hours=RESUME_HOURS)
        for old in (PendingAction.objects.filter(action_type=ACTION_TYPE, expires_at__lt=cutoff)
                    .exclude(state=DONE).order_by("-expires_at")[:50]):
            if isinstance(old.payload, dict) and "bvn_sealed" in old.payload:
                PendingAction.objects.filter(pk=old.pk).update(payload=_without_bvn(old.payload))
    except Exception:  # noqa: BLE001 - housekeeping must not stop a sign-up
        log.warning("wa_signup_link_sweep_failed", exc_info=True)


def bvn_done(user) -> bool:
    from .release4 import _account_open

    return bool(user.bvn_verified or _account_open(user))


def whats_left(user) -> str:
    """" What's left: your NIN, a quick face check and your address." for a customer
    whose BVN is done, or "" when only the last tap is."""
    pa = (PendingAction.objects.filter(user=user, action_type=ACTION_TYPE)
          .exclude(state=DONE).order_by("-created").first())
    if pa is None or not isinstance(pa.payload, dict):
        pa = PendingAction(payload={})
    left = []
    if _t2_step(pa, user, "done") == "form":
        left += ["your NIN", "a quick face check"]
    if not (_address_parts(user) or user.address_verified or user.address_verification_pending):
        left.append("your address")
    if not user.signup_pin:
        left.append("your PIN")
    if not left:
        return ""
    return f" What's left: {' and '.join(filter(None, [', '.join(left[:-1]), left[-1]]))}."


def _header(user) -> str:
    return LEFT_HEADER if bvn_done(user) else LINK_HEADER


def send_link(user, msisdn, lead: str = "") -> bool:
    """Send the "Verify your identity" button for a fresh link, under ``lead``
    when there is one. Never raises."""
    from .providers import send_cta_url
    from .release4 import _bank_ready

    try:
        url = start(user, msisdn)
    except Exception:  # noqa: BLE001 - the caller falls back or says so
        log.warning("wa_signup_link_unavailable user=%s", getattr(user, "pk", None), exc_info=True)
        return False
    bank = bool(bvn_done(user) or _bank_ready(user))
    if bvn_done(user):
        body = BVN_DONE_TEXT + (whats_left(user) or " Tap Continue to finish.")
    elif user.signup_pin:
        body = LINK_BODY_PIN if bank else LINK_BODY_NO_BANK_PIN
    else:
        body = LINK_BODY if bank else LINK_BODY_NO_BANK
    if lead:
        body = f"{lead}\n\n{body}"
    sent = send_cta_url(msisdn, body, url, cta=LINK_CTA, header=_header(user), footer=LINK_FOOTER)
    if not sent.get("success"):
        for row in PendingAction.objects.filter(user=user, action_type=ACTION_TYPE, state=OPEN):
            PendingAction.objects.filter(pk=row.pk).update(
                state=RETIRED, expires_at=timezone.now(), payload=_without_bvn(row.payload))
        log.warning("wa_signup_link_send_failed user=%s", user.pk)
        return False
    log.info("wa_signup_link_sent user=%s", user.pk)
    return True


def hand_over(user, msisdn) -> bool:
    """The password is set: say what is done and send the link, in one message.
    False when it could not be sent, so the form carries on with its own pages."""
    return send_link(user, msisdn,
                     lead=TICKS_TEXT_PIN if user.signup_pin else TICKS_TEXT)


#: How soon after the link is sent the form's "finished" message must arrive
#: for the button to be sent again under it.
FOLLOW_UP_SECONDS = 15 * 60
FOLLOW_UP_BODY = "Tap Continue to finish setting up your account."


def follow_up_after_form(msisdn) -> bool:
    """The sign-up form closed. Its link button was sent while the form was
    still open, so WhatsApp shows it above the form's own reply and the chat
    looks finished (6 Dec 2026: the customer saw nothing and had to send "hi").
    Send the same link's button again, once, now that it is the last thing in
    the chat. The link itself is unchanged, so either button works. Never raises."""
    from .providers import send_cta_url

    try:
        msisdn = str(msisdn or "").removeprefix("+")
        since = timezone.now() - timedelta(seconds=FOLLOW_UP_SECONDS)
        with transaction.atomic():
            pa = (PendingAction.objects.select_for_update()
                  .filter(msisdn=msisdn, action_type=ACTION_TYPE, state=OPEN,
                          created__gte=since, expires_at__gt=timezone.now())
                  .order_by("-created").first())
            if (pa is None or not isinstance(pa.payload, dict)
                    or pa.payload.get("followed_up") or pa.payload.get("browser")):
                # Nothing to follow up, already done, or the page is open.
                return False
            pa.payload["followed_up"] = True
            pa.save(update_fields=["payload"])
        user = pa.user
        if user.transaction_pin:
            return False
        sent = send_cta_url(msisdn, FOLLOW_UP_BODY, _url(pa), cta=LINK_CTA, header=LINK_HEADER,
                            footer=LINK_FOOTER)
        log.info("wa_signup_link_follow_up user=%s sent=%s", user.pk, bool(sent.get("success")))
        return bool(sent.get("success"))
    except Exception:  # noqa: BLE001 - a missed nudge must not fail the webhook job
        log.warning("wa_signup_link_follow_up_failed", exc_info=True)
        return False


def _unfinished(user) -> bool:
    since = timezone.now() - timedelta(hours=RESUME_HOURS)
    return (PendingAction.objects.filter(user=user, action_type=ACTION_TYPE, created__gte=since)
            .exclude(state=DONE).exists())


def chat_wants_link(user, msisdn, low: str) -> bool:
    """Should this chat message be answered with a fresh sign-up link? Only for
    an account with no PIN: "continue" from an account opened in WhatsApp, or a
    greeting while a link from the last day is unfinished."""
    if not live() or user.transaction_pin or not user.is_active:
        return False
    if low in ("continue", "verify", "verify identity", "verify your identity"):
        return bool(_unfinished(user) or getattr(user, "onboarded_via_whatsapp", False))
    if low in ("hi", "hello", "menu", "start", "link"):
        return _unfinished(user)
    if low in _FINISH_WORDS or _menu_word(low) in _FINISH_WORDS:
        # 5 Dec 2026 audit: the spend refusal and "set pin" both say "reply 8",
        # and 8 opened the old chat verification - a second, different route to
        # the same thing, which also cannot set the PIN at the end. For an
        # account whose identity is not verified yet, the link is that route.
        # So is one that chose its PIN already and only has to finish.
        return _must_finish(user)
    return False


def _must_finish(user) -> bool:
    """The link is this account's one way to a working PIN."""
    if not live() or user.transaction_pin or not user.is_active:
        return False
    if (user.bvn_verified or user.nin_verified) and not user.signup_pin:
        return False
    return bool(_unfinished(user) or getattr(user, "onboarded_via_whatsapp", False))


#: Words that mean "finish setting up" to an account that has no PIN yet.
_FINISH_WORDS = ("verify", "verify me", "kyc", "upgrade", "limits", "pin", "set pin",
                 "reset pin", "change pin", "forgot pin", "new pin", "create pin")


def _menu_word(low: str) -> str:
    from .router import menu_keyword

    return menu_keyword(low)


#: 26 Dec 2026: a customer who left before verifying replied 7, was told to "set"
#: the PIN they had already chosen, typed it in the chat, replied 2 and was told
#: to reply 8. What they asked for is answered with the button itself.
NUDGE_TEXT = {
    "account": "Verify your identity to get your account number. Tap Continue to finish.",
    "send": "Verify your identity to send money. Tap Continue to finish.",
    "read": "Verify your identity to see your balance and history. Tap Continue to finish.",
    "trouble": "Sorry about that. Tap Continue to open the page again and finish signing up.",
    "ready": "Not yet. Tap Continue to finish signing up.",
    "unclear": "Sorry, I didn't get that. Tap Continue to finish signing up.",
    "resume": "Tap Continue to pick up where you stopped.",
}
#: The same once the BVN is verified, in front of what is left.
NUDGE_LEFT = {
    "account": "Finish signing up to get your account number. ",
    "send": "Finish signing up to send money. ",
    "read": "Finish signing up to see your balance and history. ",
    "resume": "",
}
#: Under the assistant's own sentence, in place of the menu.
NUDGE_AFTER = "{}\n\nTap Continue to finish signing up."
NUDGE_CODE = PIN_IN_CHAT + "\n\n"
NUDGE_CODE_PIN = "Your PIN starts working once you verify your identity. Tap Continue to finish."
NUDGE_CODE_PIN_LEFT = "Your PIN starts working once you finish signing up. Tap Continue."
NUDGE_CODE_NO_PIN = "Tap Continue to verify your identity, then create your PIN on that page."
_SEND_WORDS = ("send money", "send", "transfer")
#: A link with less than this left is replaced rather than sent again.
NUDGE_MIN_LEFT = timedelta(minutes=10)


def nudge_reason(user, low: str) -> str:
    """Which NUDGE_TEXT answers this message, or "" for the ordinary answer."""
    from .router import _NO_PIN_ACCOUNT_READS

    word = _menu_word(low)
    if word in _SEND_WORDS:
        return "send"
    if word in _NO_PIN_ACCOUNT_READS:
        wallet = getattr(user, "wallet", None)
        # A number the bank has already issued is shown, not held back.
        return "" if getattr(wallet, "account_number", "") else "account"
    return "resume" if understanding.wants_to_go_on(low) else ""


def _nudge_text(user, reason: str) -> str:
    if reason in NUDGE_LEFT and bvn_done(user):
        return f"{NUDGE_LEFT[reason]}{BVN_DONE_TEXT}{whats_left(user)} Tap Continue to finish."
    return NUDGE_TEXT[reason]


def send_button(user, msisdn, body: str, *, text_fallback=True) -> dict:
    """Send ``body`` over the "Continue" button and return Meta's answer. The
    link still open is used while it has time left, else a new one."""
    from .providers import send_cta_url

    msisdn = str(msisdn or "").removeprefix("+")
    now = timezone.now()
    pa = (PendingAction.objects.filter(
        user=user, msisdn=msisdn, action_type=ACTION_TYPE, state=OPEN,
        expires_at__gt=now + NUDGE_MIN_LEFT).order_by("-created").first())
    if pa is not None and _resolve(pa.approve_code)[0] is not None:
        url = _url(pa)
        left = round((pa.expires_at - now).total_seconds() / 60)
        footer = f"The link expires in {left} minutes"
    else:
        url, footer = start(user, msisdn), LINK_FOOTER
    return send_cta_url(msisdn, body, url, cta=LINK_CTA, header=_header(user), footer=footer,
                        **({} if text_fallback else {"allow_text_fallback": False}))


def nudge(user, msisdn, reason: str, said: str = "") -> bool:
    """Answer an unfinished sign-up with the "Continue" button. False when it is
    not one, or the button could not be sent: the caller gives its usual answer.
    `said` is a sentence to send over the button instead of a NUDGE_TEXT.

    A page the customer may have open is sent again as it is: a new link would
    close it under them. Never raises."""
    if not _must_finish(user):
        return False
    try:
        if said:
            body = NUDGE_AFTER.format(said)
        elif reason == "code":
            body = NUDGE_CODE + (NUDGE_CODE_NO_PIN if not user.signup_pin
                                 else NUDGE_CODE_PIN_LEFT if bvn_done(user) else NUDGE_CODE_PIN)
        else:
            body = guidance.say(msisdn, "signup", _nudge_text(user, reason))
        sent = send_button(user, msisdn, body)
    except Exception:  # noqa: BLE001 - the ordinary answer still goes out
        log.warning("wa_signup_link_nudge_failed user=%s", user.pk, exc_info=True)
        return False
    log.info("wa_signup_link_nudge user=%s reason=%s sent=%s", user.pk, reason,
             bool(sent.get("success")))
    return bool(sent.get("success"))


def resend(user, msisdn) -> None:
    from .router import reply

    if not send_link(user, msisdn):
        reply(msisdn, LINK_DOWN_TEXT)


# --------------------------------------------------------------------------- #
# the page
# --------------------------------------------------------------------------- #
def _json(http_status, **body):
    return JsonResponse(body, status=http_status)


def _closed(request, *, status=410, message=CLOSED_TEXT, title="This link is closed"):
    from .verification_web import _chat_link

    return render(request, "whatsapp/signup_web.html", {
        "nonce": request.signup_nonce, "screen": "closed", "closed_title": title,
        "closed_text": message, "return_to": _chat_link(),
    }, status=status)


def _resolve(code, *, lock=False, allow_done=False):
    """``(action, user)`` for a link that may still be used, else ``(None, None)``.
    Locks user -> link -> action, the order every browser grant uses."""
    safe = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9]{6,12}", code) else ""
    if not safe:
        return None, None
    pa = PendingAction.objects.filter(approve_code=safe, action_type=ACTION_TYPE).first()
    if pa is None or not isinstance(pa.payload, dict):
        return None, None
    users, links = get_user_model().objects, WhatsAppLink.objects
    if lock:
        users, links = users.select_for_update(), links.select_for_update()
    user = users.filter(pk=pa.user_id, is_active=True).first()
    link = links.filter(pk=pa.payload.get("link_id"), user_id=pa.user_id,
                        wa_msisdn=pa.msisdn, status=WhatsAppLink.ACTIVE).first()
    if lock:
        pa = PendingAction.objects.select_for_update().filter(pk=pa.pk).first()
    if (pa is None or user is None or link is None
            or pa.payload.get("link_stamp") != _link_stamp(link)
            or not hmac.compare_digest(str(pa.payload.get("credentials", "")), _stamp(user))):
        return None, None
    if pa.state == DONE and allow_done:
        if timezone.now() > pa.expires_at + timedelta(seconds=DONE_SECONDS):
            return None, None
        return pa, user
    if pa.state != OPEN or pa.expired or user.transaction_pin:
        return None, None
    return pa, user


def _cookie_name(pa) -> str:
    return f"__Secure-zs_{pa.pk}"


def _held_by_this_browser(request, pa) -> bool:
    proof = request.COOKIES.get(_cookie_name(pa), "")
    expected = pa.payload.get("browser", "")
    return bool(expected and len(proof) == 43 and hmac.compare_digest(
        hashlib.sha256(proof.encode()).hexdigest(), expected))


def _candidate(request, pa) -> str:
    """The cookie this browser was given when it opened the page, or ""."""
    proof = request.COOKIES.get(_cookie_name(pa), "")
    return proof if re.fullmatch(r"[A-Za-z0-9_-]{43}", proof) else ""


def _hold(request, pa):
    """Give the link to this browser, if no browser holds it yet. Returns the
    cookie value to set, "" when this browser already has its cookie, or None
    when another browser holds the link. Called under the action lock.

    The cookie is handed out when the page is opened and only its hash is
    kept here, on the first step. A first step whose answer is lost on the
    way back therefore leaves the browser still holding its link."""
    if pa.payload.get("browser"):
        return "" if _held_by_this_browser(request, pa) else None
    proof = _candidate(request, pa)
    fresh = "" if proof else secrets.token_urlsafe(32)
    pa.payload["browser"] = hashlib.sha256((proof or fresh).encode()).hexdigest()
    pa.save(update_fields=["payload"])
    return fresh


_GONE = object()
_COUNTERS = ("counted_from", *LIMITS)


def _track(pa):
    """Remember the payload as read, so ``_save`` writes only what this request
    changed and never undoes what another request did meanwhile."""
    pa._seen = copy.deepcopy(pa.payload)
    return pa


def _save(pa) -> None:
    """Write this request's changes to the link's payload, key by key, onto
    the row as it is now. Counters are spent in ``_spend`` and never lowered."""
    seen = getattr(pa, "_seen", None)
    if seen is None:
        pa.save(update_fields=["payload"])
        return
    with transaction.atomic():
        row = PendingAction.objects.select_for_update().filter(pk=pa.pk).first()
        if row is None or not isinstance(row.payload, dict):
            return
        mine, now = pa.payload, row.payload
        for key in set(mine) | set(seen):
            if key in _COUNTERS or mine.get(key, _GONE) == seen.get(key, _GONE):
                continue
            if key in mine:
                now[key] = mine[key]
            else:
                now.pop(key, None)
        if row.state == OPEN:
            row.save(update_fields=["payload"])
        # In place: the step handlers keep a reference to this dict.
        pa.payload.clear()
        pa.payload.update(now)
        _track(pa)


# --- where they stop, for staff ------------------------------------------------- #
# Kept on the link: ``opened_at`` (0 until the page is opened), ``at`` (the step it
# stands on) and ``problem`` (the last refusal on that step). Words and a time only.
_BVN_AT = {"form": "bvn", "code": "bvn_code", "face": "bvn_face"}


def _mark(pa, user, **changes) -> None:
    """Keep ``changes`` when they are new, and log them. Never raises: the page must
    work without it."""
    try:
        p = pa.payload
        if changes.get("at", p.get("at")) != p.get("at"):
            changes.setdefault("problem", None)     # it belonged to the step before
        new = {key: value for key, value in changes.items() if p.get(key) != value}
        if not new:
            return
        p.update(new)
        _save(pa)
        if new.get("opened_at"):
            log.info("wa_signup_link_opened user=%s at=%s", user.pk, p.get("at"))
        elif new.get("at"):
            log.info("wa_signup_link_step user=%s at=%s", user.pk, new["at"])
        if new.get("problem"):
            log.info("wa_signup_link_problem user=%s at=%s kind=%s", user.pk, p.get("at"),
                     new["problem"])
    except Exception:  # noqa: BLE001 - staff see less, the customer nothing
        log.warning("wa_signup_link_mark_failed user=%s", user.pk, exc_info=True)


def _opened_now(pa) -> int:
    return pa.payload.get("opened_at") or int(timezone.now().timestamp())


def _standing(pa, state) -> str:
    """The step this page is on, from what it draws."""
    if pa.payload.get("stage") == "pin":
        return "pin"
    if state["bvn"] in _BVN_AT:
        return _BVN_AT[state["bvn"]]
    if state["t2"] == "form":
        return "face" if pa.payload.get("at") == "face" else "nin"
    return "address"


def _problem(http_status, status) -> str:
    """What kind of refusal an answer is. A number typed short is none."""
    if status in ("off", "wait"):
        return status
    if http_status >= 500:
        return "bank"
    return {429: "limit", 400: ""}.get(http_status, "refused")


def _late_visit(code) -> None:
    """A link opened after it closed: they came, and too late. Never raises."""
    try:
        safe = code if re.fullmatch(r"[A-Za-z0-9]{6,12}", str(code)) else ""
        with transaction.atomic():
            pa = (PendingAction.objects.select_for_update(of=("self",)).select_related("user")
                  .filter(approve_code=safe, action_type=ACTION_TYPE).exclude(state=DONE).first()
                  if safe else None)
            if (pa is None or not isinstance(pa.payload, dict) or pa.user.transaction_pin
                    or pa.payload.get("problem") == "closed"):
                return
            pa.payload.update(opened_at=_opened_now(pa), problem="closed")
            pa.save(update_fields=["payload"])
        log.info("wa_signup_link_opened_late user=%s", pa.user_id)
    except Exception:  # noqa: BLE001 - the closed page is shown either way
        log.warning("wa_signup_link_mark_failed", exc_info=True)


def _set_cookie(response, request, pa, proof):
    if proof:
        life = max(60, int((pa.expires_at - timezone.now()).total_seconds())) + DONE_SECONDS
        # Lax, not Strict: the customer comes back to this page from WhatsApp
        # and from the bank's face page, and both are cross-site navigations.
        response.set_cookie(_cookie_name(pa), proof, max_age=life, secure=True, httponly=True,
                            samesite="Lax", path=request.path)
    return response


def _address_parts(user):
    from accounts.views import saved_address_parts

    parts = saved_address_parts(user.address)
    if not parts:
        return None
    house, street, lga, state = parts
    return {"house": house, "street": street, "lga": lga, "state": state}


def _bvn_step(pa, user) -> str:
    """Where step 1 stands: done, off (the bank cannot open accounts right
    now), code (the SMS code is awaited), face (the bank's face page is open)
    or form. Drops marks that have run out."""
    from wallet.models import WemaFaceSession, WemaProvisioningAttempt

    from .release4 import _account_open, _bank_ready

    p = pa.payload
    if user.bvn_verified or _account_open(user):
        return "done"
    if not _bank_ready(user):
        return "off"
    changed = False
    if p.get("face_session"):
        session = WemaFaceSession.objects.filter(user=user, state=p["face_session"]).first()
        paused = _face_paused()
        if (session is not None and session.status == WemaFaceSession.PENDING
                and not session.expired and not paused):
            return "face"
        p.pop("face_session", None)
        p["face_ended"] = bool(session is not None and session.status != WemaFaceSession.VERIFIED)
        changed = True
    step = "form"
    if p.get("tracking"):
        if WemaProvisioningAttempt.objects.filter(
                user=user, tracking_id=p["tracking"], status=WemaProvisioningAttempt.PENDING,
                expires_at__gt=timezone.now()).exists():
            step = "code"
        else:
            p.pop("tracking", None)
            changed = True
    if changed:
        _save(pa)
    return step


def _t2_available() -> bool:
    from wallet import selfie
    from wallet.views import tier2_face_available

    return bool(tier2_face_available() and selfie.face_checks_available())


def _t2_step(pa, user, bvn: str) -> str:
    """Where NIN and the face check (steps 2 and 3) stand: done (sent to the
    bank), later (left for WhatsApp), off (not available), locked (step 1
    first) or form."""
    p = pa.payload
    # "sending" is a request whose answer never came back: it may be with the
    # bank, so it counts as sent and no second photo is ever sent for it.
    if (p.get("t2") in (*_T2_SENT, "sending") or user.face_verified or user.tier >= 2
            or user.tier2_review == "pending"):
        return "done"
    if p.get("t2") == "later":
        return "later"
    if bvn == "off" or not _t2_available():
        return "off"
    if bvn != "done":
        return "locked"
    return "form"


def _face_url(pa, user) -> str:
    """The bank's own face page for this link's BVN, or ""."""
    from accounts.views import _face_callback_url

    from .router import wema_provider

    digits = _unsealed(pa)
    state = pa.payload.get("face_session") or ""
    if not digits or not state:
        return ""
    return wema_provider.face_verification_url("bvn", digits, _face_callback_url(state))


def _sealed(digits: str) -> str:
    from .release4 import _seal_bvn

    return _seal_bvn(digits)


def _unsealed(pa) -> str:
    from .release4 import _unseal_bvn

    return _unseal_bvn(pa)


def _state(pa, user, *, held: bool) -> dict:
    """What the page draws. Nothing personal unless this browser holds the link."""
    bvn = _bvn_step(pa, user)
    t2 = _t2_step(pa, user, bvn)
    p = pa.payload
    state = {
        "stage": "pin" if (held and p.get("stage") == "pin") else "identity",
        "held": held, "bvn": bvn, "t2": t2, "pin_chosen": bool(user.signup_pin),
        "face_offered": bool(bvn in ("form", "code", "face") and _face_offered()),
        "face_paused": FACE_PAUSED_TEXT if _face_paused() else "",
        "expires_in": max(0, int((pa.expires_at - timezone.now()).total_seconds())),
        "can_later": bool(t2 == "form" and (int(p.get("face_fails") or 0) >= FACE_TRIES_BEFORE_LATER
                                            or int(p.get("waits") or 0) >= WAITS_BEFORE_LATER)),
    }
    if held and p.pop("face_ended", False):
        _save(pa)
        state["notice"] = (FACE_PAUSED_TEXT if _face_paused() else
                           "Your bank could not confirm the face check. Try again, "
                           "or use the SMS code.")
    if held:
        if bvn == "code":
            state["sent_to"] = str(p.get("sent_to") or "")
        state["address"] = _address_parts(user)
        state["address_locked"] = bool(user.address_verified or user.address_verification_pending)
        state["need_bvn"] = bool(t2 == "form" and not _unsealed(pa))
        state["account_ready"] = _account_ready(user)
        if bvn == "face":
            state["face_url"] = _face_url(pa, user)
    return state


def _account_ready(user) -> bool:
    """Has the bank issued the account number? The Tier 2 request needs it."""
    from wallet.models import Wallet

    return Wallet.objects.filter(user=user).exclude(account_number="").exists()


def _face_offered() -> bool:
    from .router import _face_step_available

    return bool(_face_step_available())


def _face_paused() -> bool:
    from .router import wema_provider

    return wema_provider.face_verify_paused()


def _digits(value, length: int = 11) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits if len(digits) == length else ""


def _spend(pa, key: str) -> bool:
    """Count one bank call against this account's links. False when there are
    no more for today. Counted on the locked row, so requests sent together
    cannot share one count."""
    with transaction.atomic():
        row = PendingAction.objects.select_for_update().filter(pk=pa.pk, state=OPEN).first()
        if row is None or not isinstance(row.payload, dict):
            return False
        now = int(timezone.now().timestamp())
        # Not "spent_from": counts kept under that name include the bank's failures.
        started = int(row.payload.get("counted_from") or 0)
        if not started or now - started > LIMIT_SECONDS:
            for name in LIMITS:
                row.payload.pop(name, None)
            row.payload["counted_from"] = now
        used = int(row.payload.get(key) or 0)
        allowed = used < LIMITS[key]
        if allowed:
            row.payload[key] = used + 1
        row.save(update_fields=["payload"])
        _copy_counters(row, pa)
    return allowed


def _give_back(pa, key: str) -> None:
    """The bank did not answer, so that was not the customer's try. Bounded, so
    an outage is not a way to keep asking the bank."""
    with transaction.atomic():
        row = PendingAction.objects.select_for_update().filter(pk=pa.pk, state=OPEN).first()
        if row is None or not isinstance(row.payload, dict):
            return
        failures = int(row.payload.get("bank_failures") or 0)
        used = int(row.payload.get(key) or 0)
        if failures < LIMITS["bank_failures"] and used:
            row.payload["bank_failures"] = failures + 1
            row.payload[key] = used - 1
            row.save(update_fields=["payload"])
        _copy_counters(row, pa)


def _copy_counters(row, pa) -> None:
    for name in _COUNTERS:
        if name in row.payload:
            pa.payload[name] = row.payload[name]
        else:
            pa.payload.pop(name, None)


def _new_code_sent(pa) -> None:
    """A new SMS code starts its own count of guesses."""
    with transaction.atomic():
        row = PendingAction.objects.select_for_update().filter(pk=pa.pk, state=OPEN).first()
        if row is not None and isinstance(row.payload, dict):
            row.payload.pop("codes", None)
            row.save(update_fields=["payload"])
    pa.payload.pop("codes", None)


def _answer(pa, user, *, ok=True, http_status=200, problem="", **extra):
    state = _state(pa, user, held=True)
    marks = {"at": _standing(pa, state)}
    if not ok:
        kind = problem or _problem(http_status, extra.get("status"))
        marks.update({"problem": kind} if kind else {})
    _mark(pa, user, opened_at=_opened_now(pa), **marks)
    return _json(http_status, ok=ok, state=state, **extra)


def _body(response) -> dict:
    try:
        body = json.loads(response.content)
    except (ValueError, TypeError):
        body = {}
    return body if isinstance(body, dict) else {}


# --- step 1: the BVN --------------------------------------------------------- #
def _bank_down(pa, user):
    """The bank failed, not the customer. The page tries again by itself, and
    ``signup_reminder`` writes to them once the bank answers if they leave."""
    from .signup_reminder import will_remind

    _give_back(pa, "bvn_starts")
    pa.payload["bank_down_at"] = int(timezone.now().timestamp())
    _save(pa)
    log.info("wa_signup_link_bank_down user=%s", user.pk)
    return _answer(pa, user, ok=False, http_status=503, title="Could not send code",
                   bank_down=True, message=(BANK_WAIT_TEXT if will_remind(user, pa.msisdn)
                                            else BANK_WAIT_TEXT_NO_MESSAGE))


@sensitive_variables("digits")
def _bvn_start(pa, user, data):
    """The BVN to the bank: for its SMS code, or for its own face page."""
    from wallet import views as wallet_views

    if _bvn_step(pa, user) in ("done", "off"):
        return _answer(pa, user)
    if data.get("via") == "face" and _face_paused():
        return _answer(pa, user, ok=False, http_status=409, via="sms",
                       title="Face check not available", message=FACE_PAUSED_TEXT)
    digits = _digits(data.get("bvn"))
    if not digits:
        return _answer(pa, user, ok=False, http_status=400, field="bvn",
                       message="Your BVN is 11 digits. Check it and try again.")
    # The bank's face page has its own count: it failing leaves the SMS code.
    if not _spend(pa, "bvn_faces" if data.get("via") == "face" else "bvn_starts"):
        return _answer(pa, user, ok=False, http_status=429, message=OVER_LIMIT_TEXT)
    p = pa.payload
    p["bvn_sealed"] = _sealed(digits)
    p.pop("tracking", None)
    p.pop("face_session", None)
    _save(pa)
    if data.get("via") == "face":
        from .router import _face_session_for_link

        session = _face_session_for_link(user, "bvn", digits) if _face_offered() else None
        if session is None:
            return _answer(pa, user, ok=False, http_status=409, field="bvn",
                           message="We couldn't open the face check for this BVN. Check the "
                                   "number, or use the SMS code.")
        p["face_session"] = session.state
        _save(pa)
        log.info("wa_signup_link_bvn_face user=%s session=%s", user.pk, session.state[:8])
        return _answer(pa, user)
    try:
        response = wallet_views.start_wema_identity(user, bvn=digits)
    except Exception:  # noqa: BLE001 - never log the BVN or the provider payload
        log.warning("wa_signup_link_bvn_start_failed user=%s", user.pk)
        return _bank_down(pa, user)
    body = _body(response)
    user.refresh_from_db()
    if response.status_code == 200 and body.get("otp_required") and body.get("tracking_id"):
        p.pop("bank_down_at", None)
        p["tracking"] = str(body["tracking_id"])[:128]
        # Only what the bank itself named (already masked), for the page's
        # "Enter the code sent to ..." line.
        p["sent_to"] = str(body.get("otp_destination") or "")[:24]
        _new_code_sent(pa)
        _save(pa)
        if body.get("reused"):
            # The earlier request is still open: the bank sends nothing unless asked.
            return _bvn_resend(pa, user, data)
        return _answer(pa, user, sent=True)
    if response.status_code in (200, 202) and (body.get("success") or body.get("pending")
                                              or body.get("already")):
        # The bank already has it: an account, or one being created.
        return _answer(pa, user)
    if response.status_code >= 500:
        if body.get("code") == "bank_unavailable":
            return _bank_down(pa, user)
        return _answer(pa, user, ok=False, http_status=503, title="Could not send code",
                       message=body.get("message") or BANK_DOWN_TEXT)
    message = str(body.get("message") or "")
    # The kind only: the message can carry details about the customer.
    existing = body.get("code") == "existing_customer" or "already registered" in message
    log.info("wa_signup_link_bvn_refused user=%s status=%s existing_customer=%s",
             user.pk, response.status_code, existing)
    if existing:
        from .router import _page_existing_customer, record_existing_customer

        record_existing_customer(user, "bvn")
    if existing and _face_paused():
        _page_existing_customer(user, "bvn")
        return _answer(pa, user, ok=False, http_status=409, field="bvn", problem="existing",
                       title="You already have an account",
                       message="Your bank already has an account for this BVN, so it can't send a "
                               "code. The face check that links it is temporarily not available. "
                               "Our support team has been alerted and will contact you.")
    if existing and _face_offered():
        # The bank holds an account for this BVN and sends no code for it; its
        # face check verifies the BVN and links that account (as in the chat).
        return _answer(pa, user, ok=False, http_status=409, field="bvn", via="face",
                       problem="existing",
                       title="Use the face check",
                       message="Your bank already has an account for this BVN, so it can't send "
                               "a code. Choose Face check to confirm it's you and link that account.")
    return _answer(pa, user, ok=False, http_status=409, field="bvn", title="Could not send code",
                   message=message or "We couldn't verify that BVN. Check it and try again.")


@sensitive_variables("code")
def _bvn_code(pa, user, data):
    """The bank's SMS code, through the completion the app and the chat use."""
    from wallet import views as wallet_views

    code = "".join(ch for ch in str(data.get("code") or "") if ch.isdigit())[:8]
    tracking = pa.payload.get("tracking") or ""
    if _bvn_step(pa, user) == "done":
        return _answer(pa, user)
    if not code:
        return _answer(pa, user, ok=False, http_status=400, field="code",
                       message="Enter the code from the SMS.")
    if not tracking:
        return _answer(pa, user, ok=False, http_status=409, field="bvn",
                       message="That code has expired. Send your BVN again for a new one.")
    if not _spend(pa, "codes"):
        # This code is spent: back to the BVN box for a new one.
        pa.payload.pop("tracking", None)
        _save(pa)
        return _answer(pa, user, ok=False, http_status=429, field="bvn",
                       message="Too many tries with this code. Send your BVN again for a new one.")
    try:
        payload, status = wallet_views.complete_wema_provisioning(user, code, tracking)
    except Exception:  # noqa: BLE001
        log.warning("wa_signup_link_bvn_code_failed user=%s", user.pk)
        return _answer(pa, user, ok=False, http_status=503, title="Verification failed",
                       message=BANK_DOWN_TEXT)
    user.refresh_from_db()
    if payload.get("success") or payload.get("pending") or status == 202:
        pa.payload.pop("tracking", None)
        _save(pa)
        return _answer(pa, user)
    if payload.get("code") == "bank_unavailable":
        _give_back(pa, "codes")
        return _answer(pa, user, ok=False, http_status=503, title="Verification failed",
                       message=BANK_DOWN_TEXT)
    if status == 409:   # the code was right, the account needs a person: not a code error
        pa.payload.pop("tracking", None)
        _save(pa)
        return _answer(pa, user, ok=False, http_status=409, field="bvn", title="Verification failed",
                       message=payload.get("message") or "Please contact Zitch support.")
    if status == 400:   # the attempt is over: the same code cannot help
        pa.payload.pop("tracking", None)
        _save(pa)
        return _answer(pa, user, ok=False, http_status=409, field="bvn", title="Verification failed",
                       message=(payload.get("message") or "That code has expired.")
                       + " Send your BVN again for a new code.")
    return _answer(pa, user, ok=False, http_status=422, field="code", title="Verification failed",
                   message=payload.get("message") or "That code is not correct. Check the SMS and try again.")


def _bvn_resend(pa, user, data):
    from .router import wema_provider

    tracking = pa.payload.get("tracking") or ""
    if _bvn_step(pa, user) != "code" or not tracking:
        return _answer(pa, user, ok=False, http_status=409, message="Send your BVN first.")
    if not _spend(pa, "resends"):
        return _answer(pa, user, ok=False, http_status=429,
                       message="No more resends for today. Enter the code already sent, or try "
                               "again tomorrow." if _face_paused() else
                       "No more resends for today. Use the face check instead.")
    try:
        res = wema_provider.resend_wallet_otp(user.phone or "", tracking, bvn=True)
    except Exception:  # noqa: BLE001
        res = {}
    if res.get("success"):
        return _answer(pa, user, sent=True, message="We asked your bank to send the code again.")
    _give_back(pa, "resends")
    return _answer(pa, user, ok=False, http_status=502, title="Could not resend",
                   message=res.get("message") or "Couldn't resend the code. Try again shortly.")


def _bvn_change(pa, user, data):
    """Back to the BVN box: another number, or the other way to verify."""
    pa.payload.pop("tracking", None)
    pa.payload.pop("face_session", None)
    _save(pa)
    return _answer(pa, user)


# --- steps 2 and 3: NIN and the live face check -------------------------------- #
@sensitive_variables("image", "turns", "bvn", "nin")
def _face(pa, user, data):
    """Check the live face here, then send BVN, NIN and the photo to the bank
    once, as sign-up's Tier 2 request (Tier 2 applies when the bank confirms). A refused photo is never sent; the customer tries again."""
    from wallet import face_check
    from wallet.views import upgrade_wema_identity

    step = _t2_step(pa, user, _bvn_step(pa, user))
    if step == "done":
        return _answer(pa, user, status="done")
    if step in ("off", "later"):
        return _answer(pa, user, ok=False, http_status=503, status="off", message=T2_OFF_TEXT)
    if step == "locked":
        return _answer(pa, user, ok=False, http_status=409, status="retry", field="bvn",
                       message="Verify your BVN first.")
    nin = _digits(data.get("nin"))
    if not nin:
        return _answer(pa, user, ok=False, http_status=400, status="retry", field="nin",
                       message="Your NIN is 11 digits. Check it and try again.")
    bvn = _unsealed(pa) or _digits(data.get("bvn"))
    if not bvn:
        return _answer(pa, user, ok=False, http_status=400, status="retry", field="bvn2",
                       message="Enter your 11-digit BVN again to finish the face check.")
    image = [frame for frame in str(data.get("image") or "").split(",") if frame]
    turns = [frame for frame in str(data.get("turns") or "").split(",") if frame]
    if (not image or not turns or len(image) > face_check.MAX_FRONTAL_FRAMES
            or len(turns) > face_check.MAX_TURN_FRAMES):
        return _answer(pa, user, ok=False, http_status=400, status="retry", field="face",
                       message="Take the face check again using this page.")
    if not _spend(pa, "faces"):
        return _answer(pa, user, ok=False, http_status=429, status="retry", field="face",
                       message=OVER_LIMIT_TEXT)
    checked = face_check.check_live_face(image, turns)
    face_check.log_outcome("whatsapp_signup", user, checked)
    if checked.code == "face_check_unavailable":
        # Not the customer's doing: let them leave this step for WhatsApp.
        pa.payload["face_fails"] = max(int(pa.payload.get("face_fails") or 0), FACE_TRIES_BEFORE_LATER)
        _save(pa)
        return _answer(pa, user, ok=False, http_status=503, status="off", message=checked.message)
    if not checked.ok:
        pa.payload["face_fails"] = int(pa.payload.get("face_fails") or 0) + 1
        _save(pa)
        return _answer(pa, user, ok=False, http_status=422, status="retry", field="face",
                       code=checked.code, message=checked.message)
    # Claim before the bank call: a double tap must not send the photo twice.
    with transaction.atomic():
        current = PendingAction.objects.select_for_update().filter(pk=pa.pk, state=OPEN).first()
        if current is None:
            return _json(410, ok=False, status="closed", message=CLOSED_TEXT)
        if current.payload.get("t2") in (*_T2_SENT, "sending"):
            return _answer(_track(current), user, status="done")
        current.payload["t2"] = "sending"
        current.save(update_fields=["payload"])
        pa = _track(current)
    try:
        response = upgrade_wema_identity(user, {"bvn": bvn, "nin": nin, "at_signup": True},
                                         checked=checked.frontal)
        body = _body(response)
    except Exception:  # noqa: BLE001 - never log the image, identities or provider payloads
        # It may have reached the bank: never send a second photo for it.
        log.warning("wa_signup_link_tier2_uncertain user=%s", user.pk)
        return _t2_finish(pa, user, "pending")
    user.refresh_from_db()
    if response.status_code == 200 and body.get("sent"):
        return _t2_finish(pa, user, str(body.get("tier2_state") or "pending"))
    if response.status_code in (200, 202):
        return _t2_finish(pa, user, "pending")
    pa.payload.pop("t2", None)
    if body.get("code") == "account_not_ready":
        # The bank verified the BVN a moment before it issues the account
        # number. The page keeps the photos and sends again shortly.
        pa.payload["waits"] = int(pa.payload.get("waits") or 0) + 1
        _save(pa)
        return _answer(pa, user, ok=False, http_status=409, status="wait",
                       message="Your bank is still creating your account number. "
                               "Keep this page open; we'll send your face check as soon as it's ready.")
    if body.get("code") == "bank_unavailable":
        # Nothing reached the bank (6 Dec 2026: a TLS error was recorded as a
        # refusal). The face check passed: the page keeps the photos and sends
        # the same ones again when the customer taps Try again.
        _give_back(pa, "faces")
        pa.payload["waits"] = int(pa.payload.get("waits") or 0) + 1
        _save(pa)
        return _answer(pa, user, ok=False, http_status=503, status="bank",
                       message="We couldn't reach your bank just now. Your face check is "
                               "fine. Tap Try again to send it.")
    _save(pa)
    message = str(body.get("message") or "")
    if response.status_code in (400, 409) and re.search(r"\b(BVN|NIN)\b", message):
        field = "nin" if "NIN" in message and "BVN" not in message else "bvn2"
        if field == "bvn2":
            pa.payload.pop("bvn_sealed", None)
            _save(pa)
        return _answer(pa, user, ok=False, http_status=409, status="retry", field=field,
                       message=message)
    pa.payload["face_fails"] = int(pa.payload.get("face_fails") or 0) + 1
    _save(pa)
    return _answer(pa, user, ok=False, http_status=422, status="retry", field="face",
                   message="We couldn't send your face check to your bank. Please try again.")


def _t2_finish(pa, user, outcome: str):
    """The Tier 2 request is with the bank: steps 2 and 3 are done, and the
    encrypted BVN kept for it goes."""
    pa.payload.pop("bvn_sealed", None)
    pa.payload["t2"] = outcome if outcome in _T2_SENT else "pending"
    _save(pa)
    log.info("wa_signup_link_tier2_sent user=%s state=%s", user.pk, pa.payload.get("t2"))
    return _answer(pa, user, status="done")


def _face_open(pa, user, data):
    """The camera screen was opened. Kept apart from "add your NIN", because the
    page tells the server nothing else until the photos are sent."""
    if _t2_step(pa, user, _bvn_step(pa, user)) == "form":
        _mark(pa, user, at="face")
    return _answer(pa, user)


def _face_later(pa, user, data):
    """Leave NIN and the face check for WhatsApp, when the page cannot finish
    them: not available, the account number is not ready, or the check keeps
    failing."""
    step = _t2_step(pa, user, _bvn_step(pa, user))
    allowed = step == "off" or (step == "form" and (
        int(pa.payload.get("face_fails") or 0) >= FACE_TRIES_BEFORE_LATER
        or int(pa.payload.get("waits") or 0) >= WAITS_BEFORE_LATER
        or not _account_ready(user)))
    if step == "form" and not allowed:
        return _answer(pa, user, ok=False, http_status=409,
                       message="Take the face check to continue.")
    if allowed and step == "form":
        pa.payload["t2"] = "later"
        _save(pa)
        log.info("wa_signup_link_tier2_later user=%s", user.pk)
    return _answer(pa, user)


# --- step 4 and Continue: the address ------------------------------------------ #
def _address(pa, user, data):
    """Continue. Every step above must be finished (or not available), then the
    address is kept as the app keeps it and, when the Tier 2 request went to
    the bank, sent as the Tier 3 request too."""
    from accounts.views import _NIGERIAN_STATES, _address_part, send_tier3_address

    bvn = _bvn_step(pa, user)
    t2 = _t2_step(pa, user, bvn)
    if bvn not in ("done", "off"):
        return _answer(pa, user, ok=False, http_status=409, field="bvn",
                       message="Verify your BVN to continue.")
    if t2 not in ("done", "later", "off"):
        return _answer(pa, user, ok=False, http_status=409, field="nin",
                       message="Add your NIN and take the face check to continue.")
    house = _address_part(data, "house", 20)
    street = _address_part(data, "street", 120)
    state = _address_part(data, "state", 40)
    lga = _address_part(data, "lga", 60)
    match = next((s for s in _NIGERIAN_STATES if s.lower() == state.lower()), "")
    if not house or not street:
        return _answer(pa, user, ok=False, http_status=400, field="house" if not house else "street",
                       message="Enter your house number and street.")
    if not match:
        return _answer(pa, user, ok=False, http_status=400, field="state",
                       message="Choose your state from the list.")
    if not lga:
        return _answer(pa, user, ok=False, http_status=400, field="lga",
                       message="Enter your local government area.")
    if not (user.address_verified or user.address_verification_pending):
        # Only after Tier 2 reached the bank: without it the bank has no record
        # to upgrade, and refuses Tier 3 ("Customer record not found").
        if (pa.payload.get("t2") in ("pending", "confirmed") and _account_ready(user)
                and _spend(pa, "tier3")):
            try:
                _sent, state3, _saved = send_tier3_address(user, house, street, match, lga)
                user.refresh_from_db()
                if state3 == "not_confirmed" and user.face_verified:
                    # Without Tier 2 the bank refuses any address; that one is
                    # sent again once Tier 2 is confirmed (check_sent_tier2).
                    from wallet.notices import queue_tier3_refused
                    queue_tier3_refused(user, user.tier3_review_at)
            except Exception:  # noqa: BLE001 - the address is still saved below
                log.warning("wa_signup_link_tier3_failed user=%s", user.pk)
        user.refresh_from_db()
        if not (user.address_verified or user.address_verification_pending):
            user.set_address(f"{house} {street}, {lga}, {match}")
            user.save(update_fields=["address"])
    if user.signup_pin:
        # Chosen with the SMS code: the address was the last step.
        _save(pa)
        return _finish(pa, lambda locked: locked.use_signup_pin())
    pa.payload["stage"] = "pin"
    _save(pa)
    return _answer(pa, user)


def _back(pa, user, data):
    """From the PIN back to the identity page."""
    pa.payload.pop("stage", None)
    _save(pa)
    return _answer(pa, user)


# --- the PIN ------------------------------------------------------------------- #
def _pin_problem(pin: str, again=None) -> str:
    from accounts.models import transaction_pin_rejection

    if not re.fullmatch(r"[0-9]{6}", pin or ""):
        return "Your PIN is 6 digits."
    if again is not None and pin != again:
        return "PINs don't match, try again"
    rejected = transaction_pin_rejection(pin)
    return (rejected.rstrip(".") + ".") if rejected else ""


@sensitive_variables("pin")
def _pin_check(pa, user, data):
    """Is this PIN acceptable? Asked after the first six digits, so a refused
    PIN is said before the customer types it twice. Nothing is set."""
    if pa.payload.get("stage") != "pin":
        return _answer(pa, user, ok=False, http_status=409, message="Finish the steps first.")
    problem = _pin_problem(str(data.get("pin") or ""))
    if problem:
        return _answer(pa, user, ok=False, http_status=422, field="pin", message=problem)
    return _answer(pa, user)


@sensitive_variables("pin", "again")
def _pin_set(request, pa, user, data):
    """Set the PIN, close the link and send the welcome to the chat."""
    if pa.payload.get("stage") != "pin":
        return _answer(pa, user, ok=False, http_status=409, message="Finish the steps first.")
    pin, again = str(data.get("pin") or ""), str(data.get("confirm") or "")
    problem = _pin_problem(pin, again)
    if problem:
        return _answer(pa, user, ok=False, http_status=422, field="pin", message=problem)
    if not _held_by_this_browser(request, pa):
        return _json(410, ok=False, status="closed", message=CLOSED_TEXT)
    return _finish(pa, lambda locked: locked.set_transaction_pin(pin))


def _finish(pa, put_pin):
    """The last step is done: the PIN works from now, the link closes and the
    welcome goes to the chat. ``pa`` is already held by this browser (_post)."""
    from .release4 import send_signup_welcome

    with transaction.atomic():
        current, locked = _resolve(pa.approve_code, lock=True)
        if current is None or current.payload.get("browser") != pa.payload.get("browser"):
            return _json(410, ok=False, status="closed", message=CLOSED_TEXT)
        put_pin(locked)
        locked.save()
        current.state = DONE
        current.payload = {key: value for key, value in current.payload.items()
                           if key in ("link_id", "link_stamp", "browser", "t2", "opened_at")}
        # The stamp is kept current so the Welcome page still opens.
        current.payload["credentials"] = _stamp(locked)
        current.save(update_fields=["state", "payload"])
    log.info("wa_signup_link_finished user=%s", locked.pk)
    try:
        from .router import _mark_verified

        _mark_verified(pa.msisdn)       # the PIN was just given: not asked for again today
    except Exception:  # noqa: BLE001 - the account is finished either way
        log.warning("wa_signup_link_verified_mark_failed user=%s", locked.pk, exc_info=True)
    try:
        send_signup_welcome(locked, pa.msisdn)
    except Exception:  # noqa: BLE001 - the account is finished either way
        log.warning("wa_signup_link_welcome_failed user=%s", locked.pk, exc_info=True)
    return _json(200, ok=True, state=_done_state(locked), first_name=_first_name(locked))


def _done_state(user) -> dict:
    """The Welcome page's state. ``account`` says whether the account number
    exists yet ("ready"), the bank accepted the BVN and is still creating it
    ("creating"), or there is none to wait for ("none"), so the page never
    calls an account ready that the bank is still opening."""
    from wallet.identity import accepted_identity_pending

    from .router import customer_funding_account

    try:
        if customer_funding_account(user).get("account_number"):
            account = "ready"
        elif accepted_identity_pending(user):
            account = "creating"
        else:
            account = "none"
    except Exception:  # noqa: BLE001 - the page still opens, without the claim
        log.warning("wa_signup_link_account_state_failed user=%s", user.pk, exc_info=True)
        account = "none"
    return {"stage": "done", "account": account}


def _link_over_limit(pa) -> bool:
    """One link's own request allowance, so customers who share a mobile
    network's address are not counted together."""
    if not getattr(settings, "RATELIMIT_ENABLE", True):
        return False
    key = "rl:wa_signup_link:" + opaque_cache_identifier("wa_signup_link", str(pa.pk))
    return count_in_window(key, LINK_WINDOW) > LINK_REQUESTS


def _first_name(user) -> str:
    return (user.first_name or "").strip().title()


_ACTIONS = {
    "status": lambda pa, user, data: _answer(pa, user),
    "bvn_start": _bvn_start, "bvn_code": _bvn_code, "bvn_resend": _bvn_resend,
    "bvn_change": _bvn_change, "face": _face, "face_open": _face_open,
    "face_later": _face_later,
    "address": _address, "back": _back, "pin_check": _pin_check,
}
_FIELDS = {"action", "csrfmiddlewaretoken", "bvn", "via", "code", "nin", "image", "turns",
           "house", "street", "state", "lga", "pin", "confirm"}


@sensitive_variables("data")
def _post(request, code):
    if (request.content_type not in ("application/x-www-form-urlencoded", "multipart/form-data")
            or set(request.POST) - _FIELDS or request.FILES
            or any(len(request.POST.getlist(key)) != 1 for key in request.POST)):
        return _json(400, ok=False, message="Use the page to continue.")
    data = request.POST
    action = data.get("action", "")
    if action not in _ACTIONS and action != "pin":
        return _json(400, ok=False, message="Use the page to continue.")
    # Hold the link for this browser in a short transaction; the bank calls
    # that follow run without the user, link or action locked.
    with transaction.atomic():
        pa, user = _resolve(code, lock=True)
        if pa is None:
            return _json(410, ok=False, status="closed", message=CLOSED_TEXT)
        proof = _hold(request, pa)
        if proof is None:
            return _json(403, ok=False, status="closed", message=OTHER_BROWSER_TEXT)
        _track(pa)
    if _link_over_limit(pa):
        return _set_cookie(_json(429, ok=False, message="Too many requests. Wait a moment "
                                                        "and try again."), request, pa, proof)
    if action == "pin":
        response = _pin_set(request, pa, user, data) if not proof else _json(
            409, ok=False, message="Finish the steps first.")
    else:
        response = _ACTIONS[action](pa, user, data)
    return _set_cookie(response, request, pa, proof)


def _get(request, code):
    from .lgas import LGAS_BY_STATE
    from .verification_web import _android_in_app, _chat_link, _chrome_handoff, _is_preview_fetch

    pa, user = _resolve(code, allow_done=True)
    if pa is None:
        if not _is_preview_fetch(request):
            _late_visit(code)
        return _closed(request)
    if _is_preview_fetch(request):
        return _closed(request, status=200)
    held = _held_by_this_browser(request, pa)
    if pa.payload.get("browser") and not held:
        return _closed(request, status=403, message=OTHER_BROWSER_TEXT)
    proof = ""
    if pa.state == DONE:
        state = _done_state(user)
    else:
        if _android_in_app(request) and request.GET.get("stay") != "1":
            # WhatsApp's in-app browser on Android often never opens the camera.
            if not pa.payload.get("at"):
                _mark(_track(pa), user, opened_at=_opened_now(pa), at="handoff")
            return _chrome_handoff(request, _url(pa))
        state = _state(_track(pa), user, held=held)
        _mark(pa, user, opened_at=_opened_now(pa), at=_standing(pa, state))
        if not pa.payload.get("browser") and not _candidate(request, pa):
            # This browser's cookie, before its first step (see _hold).
            proof = secrets.token_urlsafe(32)
    from accounts.views import _NIGERIAN_STATES

    return _set_cookie(render(request, "whatsapp/signup_web.html", {
        **liveness_context(request.signup_nonce),
        "screen": "page", "state": state, "return_to": _chat_link(),
        "first_name": _first_name(user) if pa.state == DONE else "",
        "picker_only": request.GET.get("stay") == "1",
        "places": {"states": sorted(_NIGERIAN_STATES),
                   "lgas": {state_name: list(lgas) for state_name, lgas in LGAS_BY_STATE.items()}},
    }), request, pa, proof)


@csrf_protect
@ensure_csrf_cookie
@ratelimit("wa_signup_web", limit=1500, window=300)
def _protected(request, code):
    if request.method == "POST":
        return _post(request, code)
    return _get(request, code)


@sensitive_post_parameters()
@csrf_exempt
def signup_page(request, code):
    """GET + POST on ``/s/<code>``: the sign-up link's page and its steps.

    No PIN gates this page, because it is where the PIN is created. What the
    link is worth is bounded instead: it only exists for an account with no
    PIN, for 30 minutes, for the first browser that acts on it, and nothing
    on it moves money. Identity is decided by the bank (the SMS code to the
    BVN's own phone line, or the bank's face match), never by the page.
    This is NOT a CSRF exemption: the inner csrf_protect checks every POST.
    """
    request.signup_nonce = request.verification_nonce = secrets.token_urlsafe(24)
    try:
        if request.method not in ("GET", "POST"):
            response = _closed(request, status=405)
            response["Allow"] = "GET, POST"
        elif not request.is_secure() or request.build_absolute_uri("/").rstrip("/") != _origin():
            response = _closed(request, status=403)
        elif not live():
            response = _closed(request)
        elif request.method == "POST" and (
            request.headers.get("Origin") != _origin()
            or request.headers.get("Sec-Fetch-Site") == "cross-site"
        ):
            response = _json(403, ok=False, message="Open this link from WhatsApp.")
        elif request.method == "POST" and int(request.META.get("CONTENT_LENGTH") or 0) > MAX_REQUEST_BYTES:
            response = _json(413, ok=False, status="retry", field="face",
                             message="Those photos are too large. Please take the face check again.")
        else:
            response = _protected(request, code)
    except (RequestDataTooBig, SuspiciousOperation, ValueError):
        response = _json(400, ok=False, message="We could not read that. Please try again.")
    secure_camera_headers(response, request.signup_nonce)
    # The page's own logo is served from this origin.
    response["Content-Security-Policy"] = camera_csp(request.signup_nonce).replace(
        "img-src data: blob:", "img-src 'self' data: blob:")
    return response
