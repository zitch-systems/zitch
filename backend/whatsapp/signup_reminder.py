"""One WhatsApp reminder for someone who left sign-up before finishing: a customer who
left the sign-up page, and a number that left the form before it had an account.

The sign-up link closes after 30 minutes and nothing used to follow it. The
worker now sends the "Continue" button once more, with a fresh link:

* an hour after they stopped, if they simply left;
* once the bank is answering again, if it was the bank that failed on their BVN.

A number that opened the form and left gets the "Create account" button an hour later.

Once per customer or number, ever. Only inside WhatsApp's 24-hour window, never to a
number that asked us to stop, never at night, and never while a person from
support has the chat.
"""
import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, Max, Q
from django.utils import timezone

from . import signup_web
from .how_to_video import MAX_ATTEMPTS, RETRY_AFTER, asked_to_stop
from .models import (AuditLog, ConversationState, PendingAction, SignupFormStart, SignupReminder,
                     WaMessageLog, WaOnboarding, WhatsAppLink)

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
FINISH_TEXT = "Your Zitch account is almost ready.{} Tap Continue to finish."
BANK_TEXT = ("Sorry, your bank wasn't responding when you tried to verify your BVN. "
             "Please try again now. Tap Continue to finish.")
FORM_TEXT = "You started opening your Zitch account. Tap Create account to finish."
FORM_BUTTON = ("create account", "Create account")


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


def _wrote(numbers, now) -> dict:
    """{msisdn: its last message inside WhatsApp's window}."""
    return dict(WaMessageLog.objects.filter(
        direction=WaMessageLog.IN, msisdn__in=numbers, created__gte=now - WINDOW)
        .order_by().values_list("msisdn").annotate(Max("created")))


def _not_to(numbers) -> set:
    """Those who ever said stop, or whose chat a person from support has."""
    return asked_to_stop(numbers) | set(ConversationState.objects.filter(msisdn__in=numbers)
                                        .exclude(status=ConversationState.BOT)
                                        .values_list("msisdn", flat=True))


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
    wrote, skip = _wrote(numbers, now), _not_to(numbers)
    due = []
    for pa in rows:
        last = wrote.get(pa.msisdn)
        if last is None or pa.msisdn in skip or (pa.user_id, pa.msisdn) not in linked:
            continue
        user, down = pa.user, _down_at(pa)
        verified = user.nin_verified or signup_web.bvn_done(user)
        if not verified and AuditLog.objects.filter(
                action=_EXISTING_CUSTOMER_REVIEW, target=f"user:{user.pk}").exists():
            continue    # the bank refused them as an existing customer: support has it
        if down and not verified:
            if now - down >= BANK_WAIT and _bank_is_back(max(failures), now):
                due.append((user, pa.msisdn, BANK_TEXT))
        # A refused try already made a new link: that is not the customer coming back.
        elif now - (last if user.pk in tries else max(last, pa.created)) >= LEFT_WAIT:
            due.append((user, pa.msisdn,
                        FINISH_TEXT.format(signup_web.whats_left(user)) if verified else LEFT_TEXT))
    return due


def _claim(model, now, **who):
    """Take the one send ``who`` may get. None when another worker has it."""
    row, created = model.objects.get_or_create(**who, defaults={"attempts": 1})
    if not created and not model.objects.filter(pk=row.pk).filter(
            Q(next_attempt_at__lte=now) | Q(attempts=0)).update(
            attempts=F("attempts") + 1, next_attempt_at=None):
        return None
    row.refresh_from_db()
    return row


def _deliver(row, send, who: str) -> bool:
    """Make the send that was claimed and record what Meta said. True when accepted.
    Tried again only after a refusal Meta stated clearly."""
    try:
        result = send()
    except Exception:  # noqa: BLE001 - it may have gone out: never repeated
        log.warning("wa_signup_reminder_unknown %s", who, exc_info=True)
        return False
    if result.get("success") is True:
        row.sent_at = timezone.now()
        row.save(update_fields=["sent_at"])
        return True
    refused = result.get("uncertain") is False or result.get("retryable") is True
    if refused and row.attempts < MAX_ATTEMPTS:
        row.next_attempt_at = timezone.now() + RETRY_AFTER
        row.save(update_fields=["next_attempt_at"])
    log.warning("wa_signup_reminder_not_sent %s attempts=%s code=%s",
                who, row.attempts, result.get("error_code"))
    return False


def send_due(limit: int = 20) -> int:
    """Send every reminder due to a customer. Returns how many WhatsApp accepted."""
    now, count = timezone.now(), 0
    for user, msisdn, text in _waiting(now)[:limit]:
        row = _claim(SignupReminder, now, user=user)
        if row is not None and _deliver(
                row, lambda: signup_web.send_button(user, msisdn, text, text_fallback=False),
                f"user={user.pk}"):
            count += 1
            log.info("wa_signup_reminder_sent user=%s bank=%s", user.pk, text == BANK_TEXT)
    return count


# --------------------------------------------------------------------------- #
# the form, before there is an account
# --------------------------------------------------------------------------- #
def _noted(work, otherwise=None):
    """Do ``work`` on the form's row. Never raises: the reply matters more."""
    try:
        with transaction.atomic():
            return work()
    except Exception:  # noqa: BLE001
        log.warning("wa_signup_form_not_noted", exc_info=True)
        return otherwise


def form_opened(msisdn) -> None:
    """The sign-up form was sent to this number."""
    _noted(lambda: SignupFormStart.objects.update_or_create(
        msisdn=msisdn, defaults={"opened_at": timezone.now()}))


def form_dropped(msisdn) -> None:
    """They said cancel: nothing to go on with, and no reminder."""
    _noted(lambda: SignupFormStart.objects.filter(msisdn=msisdn).update(opened_at=None))


def left_a_form(msisdn) -> bool:
    """Was this number sent the form in the last day?"""
    return _noted(lambda: SignupFormStart.objects.filter(
        msisdn=msisdn, opened_at__gte=timezone.now() - WINDOW).exists(), False)


def _forms_left(now) -> list:
    """The numbers due a reminder about the form now, oldest first."""
    from .login_flow import STATES as SIGN_IN
    from .router import _chat_signup_allowed, _phone_forms, flows_live

    if (timezone.localtime(now).hour not in DAY or not flows_live()
            or not _chat_signup_allowed()):
        return []
    numbers = list(SignupFormStart.objects.filter(
        Q(attempts=0) | Q(next_attempt_at__lte=now),
        opened_at__gte=now - WINDOW, opened_at__lte=now - LEFT_WAIT, sent_at__isnull=True)
        .order_by("opened_at").values_list("msisdn", flat=True))
    if not numbers:
        return []
    held_as = {form: number for number in numbers for form in _phone_forms(number)}
    skip = _not_to(numbers)
    skip |= {held_as[phone] for phone in get_user_model().objects.filter(phone__in=held_as)
             .values_list("phone", flat=True)}
    skip |= set(WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE, wa_msisdn__in=numbers)
                .values_list("wa_msisdn", flat=True))
    # Filling it in now, or signing in instead.
    skip |= set(WaOnboarding.objects.filter(
        Q(expires_at__gt=now) | Q(step__in=SIGN_IN), msisdn__in=numbers)
        .values_list("msisdn", flat=True))
    wrote = _wrote(numbers, now)
    return [n for n in numbers
            if n not in skip and n in wrote and now - wrote[n] >= LEFT_WAIT]


def _send_form_reminder(msisdn) -> dict:
    from .providers import send_buttons
    from .router import _log_out

    result = send_buttons(msisdn, FORM_TEXT, [FORM_BUTTON])
    _log_out(msisdn, f"{FORM_TEXT}\n[button: {FORM_BUTTON[1]}]", result)
    return result


def send_forms_due(limit: int = 20) -> int:
    """Send every reminder due about the form. Returns how many WhatsApp accepted."""
    now, count = timezone.now(), 0
    for msisdn in _forms_left(now)[:limit]:
        row = _claim(SignupFormStart, now, msisdn=msisdn)
        if row is not None and _deliver(row, lambda: _send_form_reminder(msisdn),
                                        f"form={row.pk}"):
            count += 1
            log.info("wa_signup_form_reminder_sent form=%s", row.pk)
    return count
