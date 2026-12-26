"""The how-to video, sent once to every number that writes to Zitch.

The worker looks every few seconds for numbers that wrote in the last 24 hours
(WhatsApp's window for a free-form message) and were not sent it yet, so it
follows the reply to a first "Hi". An account, account number or PIN is not
needed. Customers from before it existed are owed it by ``wallet`` migration
0040 instead and are left to that.
"""
import logging
from datetime import timedelta

from django.db.models import F
from django.utils import timezone

from .models import ConversationState, HowToVideo, WaMessageLog, WhatsAppLink

log = logging.getLogger("zitch")

WINDOW = timedelta(hours=24)
#: The reply goes first. A message nothing answered holds the video this long.
REPLY_WAIT = timedelta(minutes=1)
RETRY_AFTER = timedelta(minutes=5)
MAX_ATTEMPTS = 3
#: The words ``whatsapp.router`` takes as an opt-out, however they were typed.
STOP = r"^\s*(stop|unsubscribe|stop promotions)\s*[.!]*\s*$"


def asked_to_stop(msisdns) -> set:
    """The numbers that ever told us to stop. WhatsApp's policy is to keep to that,
    also when they write again later for something else."""
    return set(WaMessageLog.objects.filter(
        msisdn__in=msisdns, direction=WaMessageLog.IN, text__iregex=STOP)
        .order_by().values_list("msisdn", flat=True).distinct())


def _waiting(now) -> list:
    """Numbers to send it to now, longest wait first."""
    from wallet.models import CustomerNotice, TransactionAlertDelivery

    wrote = (WaMessageLog.objects.filter(direction=WaMessageLog.IN, created__gte=now - WINDOW)
             .exclude(msisdn="").order_by("created", "pk"))
    latest = {row["msisdn"]: row for row in
              wrote.values("msisdn", "processed_at", "created")}
    for msisdn, due in HowToVideo.objects.filter(msisdn__in=latest).values_list(
            "msisdn", "next_attempt_at"):
        if due is None or due > now:
            del latest[msisdn]
    if not latest:
        return []
    links = WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE, wa_msisdn__in=latest)
    skip = set(links.filter(user__is_active=False).values_list("wa_msisdn", flat=True))
    # Sent or still owed the first send. One dropped unsent does not count.
    skip |= set(links.filter(user__in=TransactionAlertDelivery.objects.filter(
        notice__kind=CustomerNotice.WELCOME_VIDEO)
        .exclude(state=TransactionAlertDelivery.SKIPPED).values("notice__user"))
        .values_list("wa_msisdn", flat=True))
    skip |= asked_to_stop(latest)
    skip |= set(ConversationState.objects.filter(msisdn__in=latest)
                .exclude(status=ConversationState.BOT).values_list("msisdn", flat=True))
    return [msisdn for msisdn, row in latest.items()
            if msisdn not in skip
            and (row["processed_at"] or row["created"] <= now - REPLY_WAIT)]


def _claim(msisdn, now):
    """Take this number's one send. None when another worker has it."""
    row, created = HowToVideo.objects.get_or_create(msisdn=msisdn, defaults={"attempts": 1})
    if not created and not HowToVideo.objects.filter(
            pk=row.pk, next_attempt_at__lte=now).update(
            attempts=F("attempts") + 1, next_attempt_at=None):
        return None
    row.refresh_from_db()
    return row


def send_due(limit: int = 20) -> int:
    """Send it to everyone due. Returns how many WhatsApp accepted."""
    from wallet import notices

    now, sent = timezone.now(), 0
    for msisdn in _waiting(now)[:limit]:
        row = _claim(msisdn, now)
        if row is None:
            continue
        try:
            result = notices.send_how_to_video(msisdn, fresh=row.attempts > 1)
        except Exception:  # noqa: BLE001 - it may have gone out: never repeated
            log.warning("how_to_video_unknown row=%s", row.pk, exc_info=True)
            continue
        if result.get("success") is True:
            row.sent_at, sent = timezone.now(), sent + 1
            row.save(update_fields=["sent_at"])
            log.info("how_to_video_sent row=%s", row.pk)
            continue
        refused = result.get("uncertain") is False or result.get("retryable") is True
        if refused and row.attempts < MAX_ATTEMPTS:
            row.next_attempt_at = timezone.now() + RETRY_AFTER
            row.save(update_fields=["next_attempt_at"])
        log.warning("how_to_video_not_sent row=%s attempts=%s code=%s",
                    row.pk, row.attempts, result.get("error_code"))
    return sent
