"""Customer notices: messages a customer is owed that are not a ledger movement.

The chat promises some of these out loud. "We'll message you here as soon as
it's ready" at the end of sign-up; "you'll get an update here" when a problem is
reported. They used to go out as one free-form WhatsApp text, or not at all, so
a customer whose 24-hour window had closed (Meta accepts the text, then fails it
with 131047) or who hit a transient Meta error was never told.

Each notice is one ``CustomerNotice`` row, unique per event, with one
``TransactionAlertDelivery`` per channel. That is the outbox transaction alerts
already use, so a notice gets the same worker, retries, lease recovery,
watchdog and status-webhook reopen. The text is built from current state when
it is sent and is never stored.

WhatsApp, closed window: there is one approved UTILITY template on the account,
``txn_alert`` ("Zitch: {{1}}" / "Ref {{2}} — open the Zitch app for full
details. ..."). A notice goes out as that template when the customer has not
written to us within the window (read from the inbound audit log), or when a
send was refused or failed for being outside it. Inside the window it goes as
the richer free-form message, with the same fallbacks transaction alerts use.

The how-to video a new customer gets is the one notice with no template form: it
waits for the window to open instead (``_welcome_video_owed``).
"""
import hashlib
import logging
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.db import transaction as db_transaction
from django.utils import timezone

log = logging.getLogger("zitch")

#: ``notice_unavailable`` answers that mean the message is no longer owed: the
#: delivery is closed as skipped instead of waiting.
NOTICE_SKIP_REASONS = frozenset({"no_longer_owed", "chat_already_announced",
                                 "account_unavailable"})

ACCOUNT_READY_INTRO = "✅ *Your Zitch account number is ready*"
#: The how-to video everyone gets once (``whatsapp.how_to_video``). Replacing the
#: file is enough: its content is part of the key its Meta upload is remembered by.
WELCOME_VIDEO_PATH = (Path(__file__).resolve().parent.parent
                      / "whatsapp" / "assets" / "zitch-how-to.mp4")
WELCOME_VIDEO_CAPTION = ("🎬 *How to use Zitch on WhatsApp*\n\n"
                         "Watch how to send money, buy airtime, pay bills, check your balance "
                         "and see your history, all in this chat.")
#: How long a customer from before the video existed is owed it.
WELCOME_VIDEO_WAIT = timedelta(days=30)
#: Meta deletes an uploaded file after 30 days, so its id is remembered for less.
WELCOME_VIDEO_MEDIA_LIFE = timedelta(days=25)
PIN_STEP_TEXT = ("🔐 One step left: set your 6-digit transaction PIN to make payments. "
                 "Reply *set pin* to set it now.")


def pin_step_text(user) -> str:
    """The step left before this customer can pay. One who chose a PIN at the
    start of sign-up only has to finish it."""
    if user.signup_pin:
        return "🔐 One step left: reply *continue* to finish your sign-up and start making payments."
    return PIN_STEP_TEXT


def _channels(kind):
    from .models import CustomerNotice

    # The app has no screen for these yet: a push only says something changed
    # and opens the app, so it is used where WhatsApp may not be linked at all.
    return ("whatsapp", "push") if kind == CustomerNotice.DISPUTE_RESOLVED else ("whatsapp",)


def queue_notice(user, kind, subject, *, context=None) -> list:
    """Record a notice once and queue its deliveries; return the new delivery ids.

    Safe to call again for the same event (a bank callback delivered twice, a
    repair sweep after the callback): the second call finds the notice and
    queues nothing. Only channels the customer can be reached on are queued.
    Never raises: the event that owes the notice has already happened.
    """
    from whatsapp.models import WhatsAppLink

    from .models import CustomerNotice, TransactionAlertDelivery

    try:
        with db_transaction.atomic():
            notice, created = CustomerNotice.objects.get_or_create(
                user=user, kind=kind, subject=str(subject)[:100],
                defaults={"context": context or {}})
            if not created:
                return []
            ids = []
            for channel in _channels(kind):
                if channel == "whatsapp" and not WhatsAppLink.objects.filter(
                        user=user, status=WhatsAppLink.ACTIVE).exclude(wa_msisdn="").exists():
                    continue
                if channel == "push" and not user.push_devices.filter(enabled=True).exists():
                    continue
                ids.append(TransactionAlertDelivery.objects.create(notice=notice, channel=channel).pk)
    except Exception:  # noqa: BLE001
        log.warning("customer_notice_queue_failed user=%s kind=%s", getattr(user, "pk", None),
                    kind, exc_info=True)
        return []
    log.info("customer_notice_queued user=%s kind=%s notice=%s deliveries=%s",
             user.pk, kind, notice.pk, len(ids))
    # Production sends belong to the worker's outbox sweep; local and test runs
    # send after commit, as transaction alerts do (alerts._defer).
    if ids and (settings.DEBUG or getattr(settings, "TESTING", False)):
        def _fire():
            from .alerts import _dispatch_alert

            for pk in ids:
                try:
                    _dispatch_alert(pk)
                except Exception:  # noqa: BLE001
                    log.warning("customer_notice_dispatch_failed delivery=%s", pk)

        db_transaction.on_commit(_fire)
    return ids


# --------------------------------------------------------------------------- #
# is it still owed, and can it be sent now?
# --------------------------------------------------------------------------- #
def notice_unavailable(row) -> str:
    """Why this delivery cannot go out now ("" when it can).

    A reason in ``NOTICE_SKIP_REASONS`` closes it; a contact-route reason
    waits the outbox's ROUTE_WAIT; anything else is checked again in a minute.
    """
    from whatsapp.providers import wa_live

    from .alerts import _active_msisdn
    from .models import CustomerNotice

    notice = row.notice
    if not notice.user.is_active:
        return "no_longer_owed"     # closed or erased since
    owed = {
        CustomerNotice.ACCOUNT_READY: _account_ready_owed,
        CustomerNotice.DISPUTE_RESOLVED: _dispute_owed,
        CustomerNotice.TIER3_REFUSED: _tier3_owed,
        CustomerNotice.TIER2_REFUSED: _tier2_owed,
        CustomerNotice.FACE_RETRY: _face_retry_owed,
        CustomerNotice.WELCOME_VIDEO: _welcome_video_owed,
        CustomerNotice.ADD_MONEY: _add_money_owed,
    }.get(notice.kind, lambda _row, _notice: "")(row, notice)
    if owed:
        return owed
    local = settings.DEBUG or getattr(settings, "TESTING", False)
    if row.channel == "whatsapp":
        if not _active_msisdn(notice.user_id):
            return "no_active_link"
        if not local and not wa_live():
            return "whatsapp_unconfigured"
    if row.channel == "push" and not notice.user.push_devices.filter(enabled=True).exists():
        return "no_push_device"
    return ""


def _signing_up(user) -> bool:
    """Still on the sign-up page, with the PIN not set yet."""
    from whatsapp.models import PendingAction

    return not user.transaction_pin and PendingAction.objects.filter(
        user=user, action_type="signup_web", state="open",
        expires_at__gt=timezone.now()).exists()


def _account_ready_owed(row, notice) -> str:
    from whatsapp.models import WaMessageLog

    from .alerts import _active_msisdn
    from .services import customer_funding_account

    user = notice.user
    funding = customer_funding_account(user)
    if not funding.get("can_fund") or not funding.get("account_number"):
        # Under review or not fundable: "send money to it" would be wrong.
        return "account_unavailable"
    if row.channel != "whatsapp":
        return ""
    if _signing_up(user):
        # Still on the sign-up page: its welcome message, sent when the PIN is
        # set, carries the number. Wait for it rather than send it twice.
        return "signup_in_progress"
    msisdn = _active_msisdn(user.pk)
    if row.attempts == 0 and msisdn and WaMessageLog.objects.filter(
            msisdn=msisdn, direction=WaMessageLog.OUT, processing_error="",
            created__gte=notice.created, text__contains=notice.subject).exists():
        # The chat showed the number after the bank sent it (the sign-up
        # welcome, or the customer asking to add money).
        return "chat_already_announced"
    return ""


def _welcome_video_owed(row, notice) -> str:
    from whatsapp.how_to_video import asked_to_stop
    from whatsapp.models import HowToVideo

    from .alerts import _active_msisdn, whatsapp_window_open

    if timezone.now() - notice.created > WELCOME_VIDEO_WAIT:
        return "no_longer_owed"
    msisdn = _active_msisdn(notice.user_id)
    if not msisdn:
        return "no_active_link"
    if HowToVideo.objects.filter(msisdn=msisdn).exists() or asked_to_stop([msisdn]):
        return "no_longer_owed"     # sent when they wrote (whatsapp.how_to_video), or opted out
    if not whatsapp_window_open(msisdn):
        # WhatsApp's rule: not until the customer writes to us again.
        return "chat_window_closed"
    return ""


def _add_money_owed(row, notice) -> str:
    from whatsapp.add_money import not_owed

    from .alerts import WINDOW_CLOSED, _active_msisdn

    if row.error_code == WINDOW_CLOSED:
        return "no_longer_owed"     # a reminder is never worth the paid template
    return not_owed(notice.user, _active_msisdn(notice.user_id))


def _dispute(notice):
    from compliance.models import Dispute

    return Dispute.objects.filter(pk=notice.context.get("dispute"), user_id=notice.user_id,
                                  status=notice.context.get("status")).first()


def _dispute_owed(row, notice) -> str:
    # Reopened since, or closed again another way: that decision is told instead.
    return "" if _dispute(notice) is not None else "no_longer_owed"


def _tier3_owed(row, notice) -> str:
    user = notice.user
    user.refresh_from_db(fields=["address_verified", "tier3_review"])
    # Verified since, or a new address is already with the bank.
    if user.address_verified or user.tier3_review != "rejected":
        return "no_longer_owed"
    return "signup_in_progress" if _signing_up(user) else ""


def _tier2_owed(row, notice) -> str:
    from whatsapp.how_to_video import asked_to_stop
    from whatsapp.models import PendingAction
    from whatsapp.verification_web import ACTION_TYPE, PIN, READY

    from .alerts import _active_msisdn

    user = notice.user
    user.refresh_from_db(fields=["face_verified", "tier2_review"])
    # "pending" is still owed only for the check the bank never answered.
    no_answer = notice.context.get("reason") == TIER2_NO_ANSWER
    if user.face_verified or user.tier2_review != ("pending" if no_answer else "rejected"):
        return "no_longer_owed"
    if _signing_up(user):
        return "signup_in_progress"
    if no_answer:
        # Only news, with no button: not for a number that said stop, and there
        # is no link in it that would close an open page.
        msisdn = _active_msisdn(user.pk)
        return "no_longer_owed" if msisdn and asked_to_stop([msisdn]) else ""
    if PendingAction.objects.filter(user=user, action_type=ACTION_TYPE, payload__tier=2,
                                    state__in=(PIN, READY), expires_at__gt=timezone.now()).exists():
        # Trying again on an open page, which says what went wrong. The button
        # in this message would close that page.
        return "retry_page_open"
    return ""


def _face_retry_owed(row, notice) -> str:
    from .models import WemaFaceSession

    session_id = notice.context.get("session")
    if notice.context.get("reason") == WemaFaceSession.NOT_PASSED:
        return _face_failed_owed(notice, session_id)
    if session_id and not WemaFaceSession.objects.filter(
            pk=session_id, status=WemaFaceSession.PENDING).exists():
        # The bank answered on a later try: the check is no longer waiting.
        return "no_longer_owed"
    return ""


def _face_failed_owed(notice, session_id) -> str:
    from whatsapp.models import PendingAction

    from .models import WemaFaceSession

    session = WemaFaceSession.objects.filter(
        pk=session_id, status=WemaFaceSession.FAILED,
        account_failure_category=WemaFaceSession.NOT_PASSED).first()
    if session is None or WemaFaceSession.objects.filter(
            user=notice.user, pk__gt=session.pk).exists():
        # Passed on a later try, or already on a new link.
        return "no_longer_owed"
    if PendingAction.objects.filter(
            user=notice.user, action_type="signup_web", expires_at__gt=timezone.now(),
            payload__face_session=session.state).exists():
        # Opened from the sign-up page, which says so itself.
        return "no_longer_owed"
    return ""


# --------------------------------------------------------------------------- #
# sending
# --------------------------------------------------------------------------- #
def send_notice(row):
    """Send one notice delivery; return the provider outcome for the outbox."""
    from .alerts import (WINDOW_CLOSED, _active_msisdn, _window_closed, push_to_user,
                         send_alert_template, whatsapp_window_open)
    from .models import CustomerNotice

    notice = row.notice
    if row.channel == "push":
        title, body = _push_text(notice)
        return push_to_user(notice.user, title, body, {"screen": "notifications"},
                            log_ref=f"notice:{notice.pk}")
    msisdn = _active_msisdn(notice.user_id)
    if not msisdn:
        return {"success": False, "not_dispatched": True, "code": "no_active_link"}
    if notice.kind == CustomerNotice.WELCOME_VIDEO:
        return send_how_to_video(msisdn, fresh=row.attempts > 1)
    if notice.kind == CustomerNotice.ADD_MONEY:
        from whatsapp.add_money import send_reminder

        return send_reminder(notice.user, msisdn)
    summary, reference = _template_text(notice)
    if row.error_code == WINDOW_CLOSED or not whatsapp_window_open(msisdn):
        # No message from the customer in the last day: free-form text would be
        # accepted and then fail with 131047. The template is what lands.
        return send_alert_template(msisdn, summary, reference, log_ref=f"notice:{notice.pk}")
    result = _send_chat(notice, msisdn)
    if isinstance(result, dict) and result.get("success") is True:
        return result
    if _window_closed(result):
        return send_alert_template(msisdn, summary, reference, log_ref=f"notice:{notice.pk}")
    log.warning("customer_notice_whatsapp_not_delivered notice=%s kind=%s code=%s",
                notice.pk, notice.kind, (result or {}).get("error_code"))
    return result


def _send_chat(notice, msisdn):
    """The free-form message, for a customer inside the 24-hour window."""
    from whatsapp.router import reply, send_number_to_copy

    from .models import CustomerNotice

    if notice.kind == CustomerNotice.ACCOUNT_READY:
        result = reply(msisdn, _account_ready_text(notice.user))
        if isinstance(result, dict) and result.get("success") is True:
            send_number_to_copy(msisdn, _funding(notice.user).get("account_number"))
        return result
    if notice.kind == CustomerNotice.DISPUTE_RESOLVED:
        return reply(msisdn, _dispute_text(notice))
    if notice.kind == CustomerNotice.TIER3_REFUSED:
        from whatsapp.verification_web import TIER3_REFUSED_TEXT, send_address_page_result

        # The "Enter address" button opens a fresh 15-minute page.
        return send_address_page_result(notice.user, msisdn, TIER3_REFUSED_TEXT)
    if notice.kind == CustomerNotice.TIER2_REFUSED and notice.context.get("reason") == TIER2_NO_ANSWER:
        return reply(msisdn, TIER2_ONGOING_TEXT)
    if notice.kind == CustomerNotice.TIER2_REFUSED:
        from whatsapp.verification_web import send_face_page_result

        # The "Enter NIN" button opens a fresh 15-minute page.
        return send_face_page_result(notice.user, msisdn, tier2_refused_text(notice))
    if notice.context.get("reason"):
        return reply(msisdn, face_failed_text(
            notice.user, notice.context.get("kind", ""),
            page_fault=bool(notice.context.get("page_fault"))))
    return reply(msisdn, face_retry_text(notice.context.get("kind", "")))


@lru_cache(maxsize=1)
def _welcome_video_digest() -> str:
    return hashlib.sha256(WELCOME_VIDEO_PATH.read_bytes()).hexdigest()[:16]


def _how_to_media_key() -> str:
    sender = (getattr(settings, "WHATSAPP", {}) or {}).get("PHONE_NUMBER_ID", "")
    return f"whatsapp-media:{sender}:{_welcome_video_digest()}"


def how_to_media_id(*, upload=True, fresh=False) -> str:
    """Meta's id for the uploaded how-to video, or "". ``upload=False`` never
    uploads: a customer waiting for a reply is not made to wait for 5.7 MB."""
    from whatsapp.providers import upload_media

    key = _how_to_media_key()
    media_id = None if fresh else cache.get(key)
    if not media_id and upload:
        media_id = upload_media(WELCOME_VIDEO_PATH.read_bytes(), "video/mp4",
                                WELCOME_VIDEO_PATH.name)
        if not media_id:
            log.warning("welcome_video_upload_failed")
            return ""
        cache.set(key, media_id, timeout=int(WELCOME_VIDEO_MEDIA_LIFE.total_seconds()))
    return media_id or ""


def forget_how_to_media() -> None:
    cache.delete(_how_to_media_key())


def send_how_to_video(msisdn, *, fresh=False):
    """Send the how-to video, uploading it to Meta only when there is no upload to
    reuse. ``fresh`` uploads it again: Meta may have dropped the first one."""
    from whatsapp.providers import send_video_media
    from whatsapp.router import _log_out

    media_id = how_to_media_id(fresh=fresh)
    if not media_id:
        return {"success": False, "retryable": True, "error_code": "media_upload_failed"}
    result = send_video_media(msisdn, media_id, caption=WELCOME_VIDEO_CAPTION)
    _log_out(msisdn, f"[video] {WELCOME_VIDEO_CAPTION}", result)
    return result


def _account_ready_text(user) -> str:
    """The account-details message the chat shows for "add money"
    (``whatsapp.router._send_account_details``), built here rather than captured
    from it because the outbox needs Meta's answer for the one message sent."""
    from whatsapp.router import _funding_spending_notice

    from .identity import name_check_attempt

    funding = _funding(user)
    accounts = funding.get("bank_accounts") or []
    if len(accounts) > 1:
        body = "\n".join(f"🔢 *{a.get('account_number')}* - {a.get('bank_name')}" for a in accounts)
    else:
        body = f"🔢 *{funding.get('account_number', '')}*\n🏛️ {funding.get('bank_name', '')}"
    text = (f"{ACCOUNT_READY_INTRO}\n\n"
            "Transfer to your dedicated Zitch account from any bank. Your wallet is credited "
            "automatically once the transfer arrives.\n\n"
            f"{body}\n"
            f"👤 {funding.get('account_name', '')}{_funding_spending_notice(funding)}\n\n"
            "Send money to it whenever you're ready, then reply *1* to see your balance.")
    if not user.transaction_pin:
        # Sign-up stops before the PIN when the account comes late, so the
        # customer is told the one step left before they can pay.
        text += "\n\n" + pin_step_text(user)
    elif name_check_attempt(user) is not None:
        text += "\n\nOne step left before you can pay: reply *8* to confirm your name."
    return text


_DISPUTE_OUTCOMES = {
    "upheld": ("we agreed with you",
               "Any money owed to you is paid back to your Zitch account separately, and "
               "you will get an alert when it arrives."),
    "declined": ("we could not confirm a problem with this transaction",
                 "No money will be returned for it."),
    "withdrawn": ("the case was withdrawn", ""),
}


def _dispute_parts(notice):
    dispute = _dispute(notice)
    case = notice.context.get("dispute")
    reference = dispute.reference if dispute else notice.context.get("reference", "")
    outcome, follow_up = _DISPUTE_OUTCOMES.get(notice.context.get("status"), ("it is closed", ""))
    note = " ".join((dispute.resolution if dispute else "").split())
    return case, reference, outcome, follow_up, note


def _dispute_text(notice) -> str:
    case, reference, outcome, follow_up, note = _dispute_parts(notice)
    text = (f"📋 *Your support case #{case} is closed*\n\n"
            f"Transaction {reference}: {outcome}.")
    if follow_up:
        text += f" {follow_up}"
    if note:
        text += f"\n\nNote from our team: {note}"
    return text + "\n\nIf you still need help, just reply here."


TIER3_REFUSED_SUMMARY = ("The bank could not verify your address, so your account stays on "
                         "its current tier. Reply 8 in this chat, then tap Upgrade to Tier 3 "
                         "to enter it again.")


#: Why a Tier 2 notice went out. The bank's own words are never kept or shown:
#: they can carry an identity number.
TIER2_NIN, TIER2_CHECK, TIER2_NO_ANSWER = "nin", "check", "no_answer"
_TIER2_HEADLINES = {
    TIER2_NIN: "Your NIN was not accepted.",
    TIER2_CHECK: "Your NIN and face check were not accepted.",
}
#: The bank has not answered. Not a refusal, so nothing is asked of the customer
#: (28 Dec 2026: this said "We couldn't confirm your NIN and face check").
TIER2_ONGOING_TEXT = ("⏳ *Tier 2 verification is ongoing.*\n\n"
                      "There's nothing you need to do. Your account works as normal.")
#: The same in one line, for the template.
TIER2_ONGOING_LINE = ("Tier 2 verification is ongoing. There's nothing you need to do. "
                      "Your account works as normal.")


def _tier2_headline(notice) -> str:
    return _TIER2_HEADLINES.get(notice.context.get("reason"), _TIER2_HEADLINES[TIER2_CHECK])


def tier2_refused_text(notice) -> str:
    return (f"⚠️ *{_tier2_headline(notice)}*\n\n"
            "Tap *Enter NIN* to enter it again and retake the face check. You'll need your BVN too.\n\n"
            "Your account still works as normal.")


def _face_paused_text(otherwise: str) -> str:
    from utility.wema import FACE_PAUSED_TEXT

    return f"⚠️ {FACE_PAUSED_TEXT} Nothing on your account has changed.\n\n{otherwise}"


def _face_paused() -> bool:
    from utility.wema import face_verify_paused

    return face_verify_paused()


def face_retry_text(kind: str) -> str:
    if _face_paused():
        return _face_paused_text("Reply *6* to check your account or use an SMS code instead.")
    return (f"⚠️ Our partner bank could not confirm your {kind.upper()} face check just now. "
            "Nothing was lost - open the same face check link again in a few minutes. "
            "If the link has expired, reply *verify* for a new one.")


def _sms_code_offered(user) -> bool:
    """Whether replying 6 offers the bank's SMS code (whatsapp.router._start_add_account)."""
    from whatsapp.models import AuditLog
    from whatsapp.router import _EXISTING_CUSTOMER_REVIEW

    from .partnership import first_partnership_setup

    if user.bvn_verified or user.nin_verified:
        return first_partnership_setup(user)
    # The bank refuses a code to a customer it already has an account for.
    return not AuditLog.objects.filter(
        action=_EXISTING_CUSTOMER_REVIEW, target=f"user:{user.pk}").exists()


def face_failed_text(user, kind: str, *, page_fault: bool = False) -> str:
    """``page_fault``: the bank's page broke, so better light would not have helped."""
    if _face_paused():
        return _face_paused_text(
            "Reply *6* and choose SMS OTP to get a code instead."
            if not _funding(user).get("has_account") and _sms_code_offered(user)
            else "Please try again later.")
    kind = kind.upper()
    if _funding(user).get("has_account"):
        otherwise = "If the link has expired, reply *verify* for a new one."
    elif _sms_code_offered(user):
        otherwise = "Or reply *6* and choose SMS OTP to get a code instead."
    else:
        otherwise = "If the link has expired, reply *6*."
    if page_fault:
        return (f"⚠️ Our partner bank's face check page had a problem, so your {kind} check didn't "
                "go through. It's not your photo, and nothing on your account has changed.\n\n"
                "Open the same link again in a few minutes. " + otherwise)
    return (f"⚠️ Your {kind} face check didn't go through on our partner bank's page. "
            "Nothing on your account has changed.\n\n"
            "Open the same link to try again, in good light and with your whole face showing. "
            + otherwise)


def _template_text(notice):
    """``{{1}}`` and ``{{2}}`` of the alert template: one line each."""
    from .alerts import _mask_account
    from .models import CustomerNotice

    if notice.kind == CustomerNotice.ACCOUNT_READY:
        funding = _funding(notice.user)
        name = f" ({funding['account_name']})" if funding.get("account_name") else ""
        summary = (f"Your account number is ready: {funding.get('account_number') or notice.subject}, "
                   f"{funding.get('bank_name') or 'Wema Bank'}{name}. Transfer money to it from "
                   "any bank to add money to your Zitch wallet; it is credited automatically.")
        if not notice.user.transaction_pin:
            summary += (" Then reply continue in this chat to finish your sign-up."
                        if notice.user.signup_pin else
                        " Then reply set pin in this chat to set your transaction PIN.")
        return summary, notice.subject
    if notice.kind == CustomerNotice.DISPUTE_RESOLVED:
        case, reference, outcome, follow_up, note = _dispute_parts(notice)
        summary = f"Your support case #{case} is closed: {outcome}."
        if follow_up:
            summary += f" {follow_up}"
        if note:
            summary += f" Note from our team: {note[:300]}"
        return summary, reference or f"case {case}"
    if notice.kind == CustomerNotice.TIER3_REFUSED:
        from .models import Wallet

        number = (Wallet.objects.filter(user_id=notice.user_id)
                  .values_list("account_number", flat=True).first() or "")
        return TIER3_REFUSED_SUMMARY, _mask_account(number) if number else "Tier 3"
    if notice.kind == CustomerNotice.TIER2_REFUSED and notice.context.get("reason") == TIER2_NO_ANSWER:
        return TIER2_ONGOING_LINE, "Tier 2"
    if notice.kind == CustomerNotice.TIER2_REFUSED:
        return (f"{_tier2_headline(notice)} Your account still works as normal. Reply 8 in this "
                "chat, then tap Upgrade to Tier 2 to enter it again and retake the face check."), "Tier 2"
    kind = str(notice.context.get("kind", "")).upper()
    if notice.context.get("reason"):
        text = face_failed_text(notice.user, kind, page_fault=bool(notice.context.get("page_fault")))
        return " ".join(text.replace("*", "").split()), f"{kind} face check".strip()
    return (f"Our partner bank could not confirm your {kind} face check just now. Nothing was "
            "lost: open the same face check link again in a few minutes, or reply verify in "
            "this chat for a new one."), f"{kind} face check".strip()


def _push_text(notice):
    case, _reference, outcome, _follow_up, _note = _dispute_parts(notice)
    # The lock screen shows this: the outcome, no amount or account details.
    return "Your support case is closed", f"Case #{case}: {outcome}. Tap to open Zitch."


def _funding(user) -> dict:
    from .services import customer_funding_account

    return customer_funding_account(user)


# --------------------------------------------------------------------------- #
# the events
# --------------------------------------------------------------------------- #
def queue_account_ready(user) -> list:
    """Tell the customer the account number the bank just opened for them."""
    from .models import CustomerNotice
    from .services import get_or_create_wallet

    number = get_or_create_wallet(user).account_number
    if not number:
        return []
    return queue_notice(user, CustomerNotice.ACCOUNT_READY, number)


def queue_dispute_resolved(dispute) -> list:
    """Tell the customer how their problem report was closed."""
    from .models import CustomerNotice

    resolved = dispute.resolved or timezone.now()
    return queue_notice(dispute.user, CustomerNotice.DISPUTE_RESOLVED,
                        f"{dispute.pk}@{resolved.isoformat()}",
                        context={"dispute": dispute.pk, "status": dispute.status,
                                 "reference": dispute.reference})


def queue_tier3_refused(user, refused_at) -> list:
    """Tell the customer the bank refused their Tier 3 address."""
    from .models import CustomerNotice

    return queue_notice(user, CustomerNotice.TIER3_REFUSED, refused_at.isoformat())


def queue_tier2_refused(user, message="") -> list:
    """Tell the customer the bank refused their NIN and face check. At most once
    an hour, so quick retries on one page are not a message each."""
    from .models import CustomerNotice

    words = set("".join(c if c.isalpha() else " " for c in str(message).upper()).split())
    reason = TIER2_NIN if "NIN" in words else TIER2_CHECK
    return queue_notice(user, CustomerNotice.TIER2_REFUSED, f"{timezone.now():%Y-%m-%dT%H}",
                        context={"reason": reason})


def queue_tier2_no_answer(user) -> list:
    """The bank never answered a sent NIN and face check. Once per customer: if
    the bank stays silent, asking them again every day would not help."""
    from .models import CustomerNotice

    return queue_notice(user, CustomerNotice.TIER2_REFUSED, TIER2_NO_ANSWER,
                        context={"reason": TIER2_NO_ANSWER})


def queue_face_retry(user, kind: str, *, correlation: str = "", session_id=None) -> list:
    """Tell the customer the bank could not confirm their face check yet."""
    from .models import CustomerNotice

    # A repeated callback for the same face check is one notice; a new check
    # (a new correlation) is another.
    marker = (hashlib.sha256(correlation.encode()).hexdigest()[:32] if correlation
              else timezone.now().isoformat())
    return queue_notice(user, CustomerNotice.FACE_RETRY, f"{kind}:{marker}",
                        context={"kind": kind, "session": session_id})


def queue_face_failed(user, kind: str, session_id, *, page_fault: bool = False) -> list:
    """Tell the customer their face check did not pass on the bank's page, once per link."""
    from .models import CustomerNotice, WemaFaceSession

    return queue_notice(user, CustomerNotice.FACE_RETRY, f"{kind}:not-passed:{session_id}",
                        context={"kind": kind, "session": session_id, "page_fault": page_fault,
                                 "reason": WemaFaceSession.NOT_PASSED})
