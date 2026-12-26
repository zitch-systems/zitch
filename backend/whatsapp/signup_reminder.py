"""One WhatsApp reminder for a customer who left sign-up before finishing.

The sign-up link closes after 30 minutes and nothing used to follow it. The
worker now sends the "Continue" button once more, with a fresh link:

* an hour after they stopped, if they simply left;
* once the bank is answering again, if it was the bank that failed on their BVN.

Once per customer, ever. Only inside WhatsApp's 24-hour window, never to a
number that asked us to stop, never at night, and never while a person from
support has the chat.
"""
import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.db.models import F, Max
from django.utils import timezone

from . import signup_web
from .how_to_video import MAX_ATTEMPTS, RETRY_AFTER, asked_to_stop
from .models import (AuditLog, ConversationState, PendingAction, SignupReminder, WaMessageLog,
                     WhatsAppLink)

log = logging.getLogger("whatsapp")

#: WhatsApp's window, less a margin for the send itself.
WINDOW = timedelta(hours=24) - timedelta(minutes=5)
LEFT_WAIT = timedelta(hours=1)
#: The page keeps trying the bank by itself for a few minutes first.
BANK_WAIT = timedelta(minutes=10)
#: With nobody else's try to go by, this long without an error counts as back.
BANK_QUIET = timedelta(hours=1)
#: Lagos hours a reminder may go out.
DAY = range(7, 22)

LEFT_TEXT = ("Your Zitch account is almost ready. Verify your identity to get your account "
             "number. You'll need your BVN and NIN. Tap Continue to finish.")
FINISH_TEXT = "Your Zitch account is almost ready. Tap Continue to finish."
BANK_TEXT = ("Sorry, your bank wasn't responding when you tried to verify your BVN. "
             "Please try again now. Tap Continue to finish.")


def will_remind(user, msisdn) -> bool:
    """May the page promise this customer a message?"""
    return not (SignupReminder.objects.filter(user=user).exists() or asked_to_stop([msisdn]))


def _down_at(pa):
    stamp = pa.payload.get("bank_down_at") if isinstance(pa.payload, dict) else None
    return datetime.fromtimestamp(stamp, dt_timezone.utc) if isinstance(stamp, int) else None


def _bank_is_back(last_failure, now) -> bool:
    from wallet.models import WemaProvisioningAttempt

    return (now - last_failure >= BANK_QUIET
            or WemaProvisioningAttempt.objects.filter(
                identity_type=WemaProvisioningAttempt.BVN, created__gt=last_failure).exists())


def _waiting(now) -> list:
    """``(user, msisdn, text)`` for everyone due one now, oldest first."""
    from .router import _EXISTING_CUSTOMER_REVIEW

    if not signup_web.live() or timezone.localtime(now).hour not in DAY:
        return []
    latest = {pa.user_id: pa for pa in PendingAction.objects.filter(
        action_type=signup_web.ACTION_TYPE, created__gte=now - WINDOW,
    ).select_related("user").order_by("created", "pk")}
    failures = [at for at in map(_down_at, latest.values()) if at]
    tries = dict(SignupReminder.objects.filter(user__in=latest).values_list(
        "user_id", "next_attempt_at"))
    settled = {pk for pk, due_at in tries.items() if due_at is None or due_at > now}
    rows = [pa for pa in latest.values()
            if pa.user_id not in settled and pa.state != signup_web.DONE
            and signup_web._must_finish(pa.user)]
    if not rows:
        return []
    numbers = [pa.msisdn for pa in rows]
    linked = set(WhatsAppLink.objects.filter(
        status=WhatsAppLink.ACTIVE, wa_msisdn__in=numbers).values_list("user_id", "wa_msisdn"))
    wrote = dict(WaMessageLog.objects.filter(
        direction=WaMessageLog.IN, msisdn__in=numbers, created__gte=now - WINDOW)
        .order_by().values_list("msisdn").annotate(Max("created")))
    skip = asked_to_stop(numbers) | set(ConversationState.objects.filter(msisdn__in=numbers)
                                        .exclude(status=ConversationState.BOT)
                                        .values_list("msisdn", flat=True))
    due = []
    for pa in rows:
        last = wrote.get(pa.msisdn)
        if last is None or pa.msisdn in skip or (pa.user_id, pa.msisdn) not in linked:
            continue
        user, down = pa.user, _down_at(pa)
        verified = user.bvn_verified or user.nin_verified
        if not verified and AuditLog.objects.filter(
                action=_EXISTING_CUSTOMER_REVIEW, target=f"user:{user.pk}").exists():
            continue    # the bank refused them as an existing customer: support has it
        if down and not verified:
            if now - down >= BANK_WAIT and _bank_is_back(max(failures), now):
                due.append((user, pa.msisdn, BANK_TEXT))
        # A refused try already made a new link: that is not the customer coming back.
        elif now - (last if user.pk in tries else max(last, pa.created)) >= LEFT_WAIT:
            due.append((user, pa.msisdn, FINISH_TEXT if verified else LEFT_TEXT))
    return due


def _claim(user, now):
    """Take this customer's one send. None when another worker has it."""
    row, created = SignupReminder.objects.get_or_create(user=user, defaults={"attempts": 1})
    if not created and not SignupReminder.objects.filter(
            pk=row.pk, next_attempt_at__lte=now).update(
            attempts=F("attempts") + 1, next_attempt_at=None):
        return None
    row.refresh_from_db()
    return row


def send_due(limit: int = 20) -> int:
    """Send every reminder due. Returns how many WhatsApp accepted."""
    now, count = timezone.now(), 0
    for user, msisdn, text in _waiting(now)[:limit]:
        row = _claim(user, now)
        if row is None:
            continue
        try:
            result = signup_web.send_button(user, msisdn, text, text_fallback=False)
        except Exception:  # noqa: BLE001 - it may have gone out: never repeated
            log.warning("wa_signup_reminder_unknown user=%s", user.pk, exc_info=True)
            continue
        if result.get("success") is True:
            row.sent_at, count = timezone.now(), count + 1
            row.save(update_fields=["sent_at"])
            log.info("wa_signup_reminder_sent user=%s bank=%s", user.pk, text == BANK_TEXT)
            continue
        refused = result.get("uncertain") is False or result.get("retryable") is True
        if refused and row.attempts < MAX_ATTEMPTS:
            row.next_attempt_at = timezone.now() + RETRY_AFTER
            row.save(update_fields=["next_attempt_at"])
        log.warning("wa_signup_reminder_not_sent user=%s attempts=%s code=%s",
                    user.pk, row.attempts, result.get("error_code"))
    return count
