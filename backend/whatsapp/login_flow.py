"""Existing-account sign-in using the registered phone, email OTP and private PIN.

Uses already-published CODE_SCREEN -> PIN_CHAIN routes. No account token, PIN or
OTP is placed in the chat, and an OTP alone never connects a banking channel.
"""
import hmac
import json
import logging
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from accounts.models import User
from common.http import evaluate_transaction_pin
from common.ratelimit import opaque_cache_identifier
from utility.providers import email_live, send_email
from .auth_proof import hash_chat_code
from .models import PendingAction, WaOnboarding, WhatsAppLink

PREFIX = "lg"
CODE_STATE = "flow_login_code"
PIN_STATE = "flow_login_pin"
STATES = (CODE_STATE, PIN_STATE)
TTL = timedelta(minutes=10)
log = logging.getLogger("zitch.security")


def _support_suffix():
    """Actionable recovery contacts without making app installation a prerequisite."""
    links = getattr(settings, "ZITCH_LINKS", {}) or {}
    lines = []
    support_wa = re.sub(r"\D", "", links.get("SUPPORT_WA") or "")
    if support_wa:
        lines.append(f"WhatsApp support: https://wa.me/{support_wa}")
    if links.get("SUPPORT_EMAIL"):
        lines.append(f"Email support: {links['SUPPORT_EMAIL']}")
    return ("\n\n" + "\n".join(lines)) if lines else ""


def _credentials(user):
    """Revoke an unfinished login after any credential/contact change.

    Only a keyed digest is retained, never password/PIN hashes or a plaintext
    email address in the challenge payload.
    """
    value = json.dumps([user.pk, user.password, user.transaction_pin, user.phone, user.email])
    return salted_hmac("whatsapp.login.credentials.v1", value, algorithm="sha256").hexdigest()


def _canonical_phone(value):
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("0"):
        return "234" + digits[1:]
    return digits


def _token(ob):
    from .flows import _sig
    return f"{PREFIX}{ob.id}." + _sig(
        f"login:{ob.id}:{ob.msisdn}:{ob.payload.get('user_id')}:"
        f"{ob.payload.get('credentials')}:{ob.payload['nonce']}"
    )


def _resolve(token, *, lock=False):
    # Bound before int()/ORM access; isdigit() also admits non-ASCII characters
    # int() cannot parse. The HMAC alphabet is ASCII, so compare_digest is safe.
    if not isinstance(token, str) or len(token) > 44:
        return None
    match = re.fullmatch(r"lg([1-9][0-9]{0,18})\.([A-Za-z0-9_-]{22})", token)
    if match is None:
        return None
    action_id, signature = int(match[1]), match[2]
    if action_id >= 2**63:
        return None
    rows = WaOnboarding.objects.select_for_update() if lock else WaOnboarding.objects
    ob = rows.filter(pk=action_id, step__in=STATES).first()
    if (not ob or ob.expired or not isinstance(ob.payload, dict)
            or not isinstance(ob.payload.get("credentials"), str)
            or len(ob.payload["credentials"]) != 64 or not ob.payload.get("nonce")):
        return None
    expected = _token(ob).partition(".")[2]
    return ob if hmac.compare_digest(signature, expected) else None


#: Release 2 (WHATSAPP_FLOW['LOGIN_ONE_SCREEN']): the email code and the PIN on
#: ONE page. A wrong code lands on LOGIN_RETRY (a different id, so both masked
#: boxes arrive empty); a right code with a wrong PIN lands on PIN_RETRY, since
#: the code is then proved and only the PIN is asked again. The attempt budgets
#: are the two-page flow's: two codes, then two PINs.
ONE_SCREEN_SUMMARY = ("Enter the 6-digit code we sent to your verified Zitch email, "
                      "then your existing PIN.")
#: The approved design: the same code by SMS to the account's phone number too.
BOTH_SUMMARY = "Enter the code sent to your Zitch phone number and email."
#: No verified email: the code goes to the phone only.
SMS_SUMMARY = "Enter the 6-digit code we sent by SMS to your Zitch phone number, then your PIN."


def _summary(ob) -> str:
    if ob.payload.get("sms_sent"):
        # Older sessions carry no email_sent flag; they always emailed.
        return BOTH_SUMMARY if ob.payload.get("email_sent", True) else SMS_SUMMARY
    return ONE_SCREEN_SUMMARY


def _send_login_sms(user, code: str) -> bool:
    """The sign-in code by SMS to the phone on the account, beside the email.

    Off with WHATSAPP_LOGIN_SMS_CODE=false. Either channel's copy of the code
    works and the PIN is still required. Sent only when the SMS rail is keyed,
    so the form never says "sent by SMS" over a rail that sent nothing."""
    from utility.providers import send_sms, sms_live
    from .router import FLOW_SEND_TIMEOUT

    if not getattr(settings, "WHATSAPP_LOGIN_SMS_CODE", True) or not user.phone:
        return False
    if not sms_live() and not (settings.DEBUG or getattr(settings, "TESTING", False)):
        return False
    try:
        res = send_sms(user.phone, f"Zitch: your WhatsApp sign-in code is {code}. It expires in "
                                   "10 minutes. Never share it.",
                       timeout=FLOW_SEND_TIMEOUT)
    except Exception:  # noqa: BLE001 - the email copy still carries the sign-in
        log.warning("wa_login_sms_failed")
        return False
    return bool(res.get("success"))


def _one_screen(ob):
    return bool(ob.payload.get("one_screen"))


def _screen(ob, error=""):
    from .flows import CODE_SCREEN, LOGIN_SCREEN, PIN_CHAIN, _identity_screen, _pin_screen
    screen = ob.payload.get("screen") or CODE_SCREEN
    if _one_screen(ob) and ob.step == CODE_STATE:
        return {"screen": ob.payload.get("screen") or LOGIN_SCREEN,
                "data": {"summary": _summary(ob), "error": error or ""}}
    if ob.step == PIN_STATE:
        return _pin_screen("Confirm your identity to connect WhatsApp. No payment will be made.", title="Confirm it's you",
                           error=error, screen=screen or PIN_CHAIN)
    if ob.payload.get("sms_sent"):
        return _identity_screen("email", label="Code", error=error, screen=screen,
                                summary=_summary(ob))
    return _identity_screen("email", label="Email code", error=error, screen=screen,
                            summary="Enter the code sent to your verified Zitch email.")


#: A form may open only on a page no other page leads to (Meta answers 131009
#: otherwise), so a card tapped again starts on one of these, not on the retry or
#: chained page the session stands on.
def _opening_screen(ob) -> str:
    from .flows import CODE_SCREEN, LOGIN_SCREEN, PIN_SCREEN
    if ob.step == PIN_STATE:
        return PIN_SCREEN
    return LOGIN_SCREEN if _one_screen(ob) else CODE_SCREEN


def send_form(ob, lead="", body="") -> bool:
    """The sign-in card. Sent again it opens the same session: same code, same
    ten minutes. `lead` goes above its words; `body` replaces them."""
    from .providers import send_flow
    if not body:
        sms_sent, email_sent = ob.payload.get("sms_sent"), ob.payload.get("email_sent")
        body = ("Enter your PIN to connect this WhatsApp." if ob.step == PIN_STATE else
                "Enter the code sent to your email and phone number, then your PIN, "
                "to connect this WhatsApp." if sms_sent and email_sent else
                "Enter the code sent to your phone number, then your PIN, "
                "to connect this WhatsApp." if sms_sent else
                "Enter your email code and existing PIN privately to connect this WhatsApp.")
    response = _screen(ob)
    sent = send_flow(ob.msisdn, _token(ob), header="Sign in to Zitch",
                     body=f"{lead}\n\n{body}" if lead else body,
                     screen=response["screen"], screen_data=response["data"],
                     cta="Sign in", on_open="data_exchange")
    return bool(sent.get("success"))


def _code_waiting(msisdn):
    """A sign-in is open whose code has been sent and still works."""
    return WaOnboarding.objects.filter(
        msisdn=msisdn, step=CODE_STATE, expires_at__gt=timezone.now()).exists()


def _try_again(msisdn, text, *, new_code=False):
    """`text` with a Try again button. With a sign-in open, only "resend" asks for
    another code; "I have an account" brings its form back."""
    from .router import reply_buttons
    if new_code and _code_waiting(msisdn):
        return reply_buttons(msisdn, text, [("resend", "Try again")],
                             fallback=f"{text}\n\nReply *resend* to try again.")
    return reply_buttons(msisdn, text, [("i have an account", "Try again")],
                         fallback=f"{text}\n\nReply *2* to try again.")


def form_not_opened(msisdn, lead=""):
    text = "The sign-in form didn't open. Please try again."
    return _try_again(msisdn, f"{lead}\n\n{text}" if lead else text)


def _no_account(msisdn):
    from .router import UNLINKED_SIGNUP_UNAVAILABLE, _chat_signup_allowed, reply, reply_buttons
    if not _chat_signup_allowed():
        return reply(msisdn, UNLINKED_SIGNUP_UNAVAILABLE)
    text = ("There's no Zitch account on this number yet. {how} to open one.\n\n"
            "If you opened Zitch with another number, message us from that number.")
    return reply_buttons(msisdn, text.format(how="Tap *Create account*"),
                         [("create account", "Create account")],
                         fallback=text.format(how="Reply *1*"))


@sensitive_variables()
def start_login(msisdn):
    from .providers import flows_live
    from .router import _phone_forms, reply
    from .flows import CODE_SCREEN, LOGIN_SCREEN, login_one_screen_live
    if not flows_live():
        return _try_again(msisdn, "Secure sign-in is temporarily unavailable. Please try again shortly.")
    # Who is asking comes before the minute's wait: with no account no code is
    # sent, and telling that customer to wait for one was a dead end.
    here = User.objects.filter(phone__in=_phone_forms(msisdn)).order_by("pk")
    user = here.filter(is_active=True, phone_verified=True).exclude(transaction_pin="").first()
    if user is None:
        if not here.exists():
            return _no_account(msisdn)
        # Never "Create account" here: that sends a number with an account back
        # to sign-in.
        return reply(msisdn, "We found your Zitch account, but it can't sign in here yet. "
                             "Our support team will help you finish." + _support_suffix())
    if user.pin_reset_required:
        return reply(msisdn, "Your PIN needs a reset before you can sign in. "
                             "Our support team will help you." + _support_suffix())
    key = "wa-login-send:" + opaque_cache_identifier("wa-login-send", msisdn)
    if not cache.add(key, True, 60):
        # The code may never have gone out, or went with a sign-in that has ended.
        return _try_again(msisdn, "Your sign-in code was just sent. Please try again in a minute."
                          if _code_waiting(msisdn) else "Please wait a moment, then try again.",
                          new_code=True)
    code = f"{secrets.randbelow(10**6):06d}"
    # The verified phone is the sign-in channel; a verified email gets a copy.
    # Either copy works and the PIN is still required. Email is never needed.
    email_sent = False
    if user.email and user.email_verified and (
            email_live() or settings.DEBUG or getattr(settings, "TESTING", False)):
        email_sent = bool(send_email(user.email, "Connect your Zitch WhatsApp",
                                     f"Your Zitch sign-in code is {code}. It expires in 10 minutes. "
                                     "Enter it only in the secure WhatsApp form. Never share it.").get("success"))
    sms_sent = _send_login_sms(user, code)
    if not (email_sent or sms_sent):
        # Nothing went out, so there is no minute to wait for.
        cache.set(key, True, 10)
        return _try_again(msisdn, "We couldn't send your sign-in code. Please try again.",
                          new_code=True)
    one_screen = login_one_screen_live()
    payload = {"user_id": user.pk, "credentials": _credentials(user), "nonce": secrets.token_urlsafe(24),
               "code_hash": hash_chat_code(code), "attempts": 0,
               "screen": LOGIN_SCREEN if one_screen else CODE_SCREEN}
    if one_screen:
        payload["one_screen"] = True
    if sms_sent:
        payload["sms_sent"] = True
    if email_sent:
        payload["email_sent"] = True
    ob, _ = WaOnboarding.objects.update_or_create(msisdn=msisdn, defaults={
        "step": CODE_STATE, "expires_at": timezone.now() + TTL, "payload": payload,
    })
    if not send_form(ob):
        # The code did go out. The session stays, so Try again sends the form for
        # that code instead of another SMS.
        return form_not_opened(msisdn)


def _send_login_menu(msisdn, first_name=""):
    """Delivery failure after commit must not turn successful authentication into
    a failed Flow or log provider exception text containing customer data.

    The approved message: "✅ WhatsApp connected." with the customer's name and
    one line on what to do next - the menu is a reply away."""
    from .router import reply

    try:
        reply(msisdn, f"✅ *WhatsApp connected.*\n\nHi {first_name or 'there'}, your Zitch account "
                      "now works here. Reply *hi* to see everything you can do.")
    except Exception:
        log.warning("wa_login_menu_delivery_failed")


@sensitive_variables()
def handle_login(token, action, data):
    from .flows import CODE_RETRY, FORM_OVER, LOGIN_RETRY, PIN_CHAIN, PIN_RETRY, _result_screen
    from .router import EXECUTING_STATE, _mark_verified
    with transaction.atomic():
        ob = _resolve(token, lock=True)
        if ob is None:
            return _result_screen(FORM_OVER if action == "INIT" else
                                  "This sign-in has ended. Reply 2 in the chat to start again.", "failed")
        one_screen = _one_screen(ob)
        # Payment dispatch locks action -> user. Use that same order when a
        # successful re-link will retire old chat challenges. Browser grants are
        # excluded: they lock user -> link -> action and their link binding already
        # revokes them when we replace the old link below.
        from .verification_web import ACTION_TYPE as WEB_ACTION_TYPE
        old_actions = []
        # The one-page form can reach the PIN check in the same exchange as
        # the code, so it takes the same locks up front.
        if (ob.step == PIN_STATE or one_screen) and action == "data_exchange":
            old_actions = list(PendingAction.objects.select_for_update().filter(
                user_id=ob.payload.get("user_id"),
            ).exclude(action_type__in=(WEB_ACTION_TYPE, "signup_web")).exclude(state=EXECUTING_STATE))
        user = User.objects.select_for_update().filter(pk=ob.payload.get("user_id"), is_active=True).first()
        registered = _canonical_phone(user.phone) if user else ""
        if (not user or not registered or registered != ob.msisdn
                or not user.phone_verified
                or not hmac.compare_digest(ob.payload["credentials"], _credentials(user))):
            ob.delete()
            return _result_screen("Account details changed. Start sign-in again in the chat.", "failed")
        if user.pin_reset_required:
            ob.delete()
            return _result_screen("Reset your transaction PIN securely before signing in again.", "failed")
        if action != "data_exchange":
            if action == "INIT":
                ob.payload["screen"] = _opening_screen(ob)
                ob.save(update_fields=["payload"])
            return _screen(ob)
        if ob.step == CODE_STATE:
            code = str(data.get("number", "")).strip()
            if not re.fullmatch(r"[0-9]{6}", code) or not check_password(code, ob.payload.get("code_hash", "")):
                ob.payload["attempts"] = int(ob.payload.get("attempts", 0)) + 1
                if ob.payload["attempts"] >= 2:
                    ob.delete()
                    return _result_screen("Incorrect code. Reply 2 to request a fresh sign-in.", "failed")
                ob.payload["screen"] = LOGIN_RETRY if one_screen else CODE_RETRY
                ob.save(update_fields=["payload"])
                return _screen(ob, "Incorrect code. Please try again.")
            ob.step = PIN_STATE
            ob.payload.pop("code_hash", None)
            ob.payload.update(screen=PIN_RETRY if one_screen else PIN_CHAIN, attempts=0)
            ob.save(update_fields=["step", "payload"])
            if not one_screen:
                return _screen(ob)
            # One page: the PIN arrived with the code - check it now.
        raw_pin = str(data.get("pin", "")).strip()
        pin = raw_pin if re.fullmatch(r"[0-9]{6}", raw_pin) else ""
        valid, reason, message = evaluate_transaction_pin(user, pin)
        if not valid:
            ob.payload["attempts"] = int(ob.payload.get("attempts", 0)) + 1
            if reason in ("pin_locked", "no_pin") or ob.payload["attempts"] >= 2:
                ob.delete()
                return _result_screen(message + " Start sign-in again in the chat.", "failed")
            ob.payload["screen"] = PIN_RETRY
            ob.save(update_fields=["payload"])
            return _screen(ob, message)
        # A forwarded form can authenticate only the account registered to the
        # original WhatsApp number. It cannot choose a different destination.
        if WhatsAppLink.objects.filter(wa_msisdn=ob.msisdn, status=WhatsAppLink.ACTIVE).exclude(user=user).exists():
            ob.delete()
            return _result_screen("This number is already connected. Contact support for recovery."
                                  + _support_suffix(), "failed")
        prior = list(WhatsAppLink.objects.select_for_update().filter(user=user).order_by("-created"))
        preferences = [link for link in prior if link.status == WhatsAppLink.ACTIVE] or prior[:1]
        preserved = ({
            "ai_enabled": all(link.ai_enabled for link in preferences),
            "marketing_opt_in": all(link.marketing_opt_in for link in preferences),
        } if preferences else {})
        # Retire unsubmitted capabilities at previous linked numbers, including
        # this number. Already-authorized payments/provider work must survive.
        # Portal grants additionally become invalid when their link row disappears.
        old_numbers = {link.wa_msisdn for link in prior if link.wa_msisdn} | {ob.msisdn}
        PendingAction.objects.filter(pk__in=[
            action.pk for action in old_actions if action.msisdn in old_numbers
        ]).update(expires_at=timezone.now())
        WhatsAppLink.objects.filter(user=user).delete()
        WhatsAppLink.objects.create(user=user, wa_msisdn=ob.msisdn,
                                    status=WhatsAppLink.ACTIVE, linked_at=timezone.now(), **preserved)
        msisdn = ob.msisdn
        ob.delete()
        _mark_verified(msisdn)
        first = (getattr(user, "first_name", "") or "").strip().title()
        transaction.on_commit(lambda: _send_login_menu(msisdn, first))
    return _result_screen("WhatsApp is connected. Return to the chat to use your account.", "done")
