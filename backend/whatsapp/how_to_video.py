"""The how-to video, sent once to every number that writes to Zitch.

A new number's first reply carries it above the welcome when the upload is ready
(``router._send_welcome``). For everyone else the worker looks every few seconds for numbers that wrote in the last 24 hours
(WhatsApp's window for a free-form message) and were not sent it yet, so it
follows the reply to a first "Hi". An account, account number or PIN is not
needed. Customers from before it existed are owed it by ``wallet`` migration
0040 instead and are left to that.
"""
import logging
import re
from datetime import timedelta

from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

from .models import (ConversationState, HowToVideo, SystemSetting, WaMessageLog,
                     WaOnboarding, WhatsAppLink)

log = logging.getLogger("zitch")

WINDOW = timedelta(hours=24)
#: The reply goes first. A message nothing answered holds the video this long.
REPLY_WAIT = timedelta(minutes=1)
RETRY_AFTER = timedelta(minutes=5)
MAX_ATTEMPTS = 3
#: The words ``whatsapp.router`` takes as an opt-out, however they were typed.
STOP = r"^\s*(stop|unsubscribe|stop promotions)\s*[.!]*\s*$"


def asks_to_stop(text: str) -> bool:
    return bool(re.match(STOP, text, re.IGNORECASE))


#: SystemSetting that turns the video above the first reply off without a deploy.
SWITCH = "wa_first_reply_video"
#: Where the first reply's message id is kept, in case Meta rejects the video later.
SENT_KEY = "wa-first-reply:"


def asked_to_stop(msisdns) -> set:
    """The numbers that ever told us to stop. WhatsApp's policy is to keep to that,
    also when they write again later for something else."""
    return set(WaMessageLog.objects.filter(
        msisdn__in=msisdns, direction=WaMessageLog.IN, text__iregex=STOP)
        .order_by().values_list("msisdn", flat=True).distinct())


def _skip(msisdns) -> set:
    """Which of these numbers must not be sent it."""
    from wallet.models import CustomerNotice, TransactionAlertDelivery

    links = WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE, wa_msisdn__in=msisdns)
    skip = set(links.filter(user__is_active=False).values_list("wa_msisdn", flat=True))
    # Sent or still owed the first send. One dropped unsent does not count.
    skip |= set(links.filter(user__in=TransactionAlertDelivery.objects.filter(
        notice__kind=CustomerNotice.WELCOME_VIDEO)
        .exclude(state=TransactionAlertDelivery.SKIPPED).values("notice__user"))
        .values_list("wa_msisdn", flat=True))
    skip |= asked_to_stop(msisdns)
    skip |= set(ConversationState.objects.filter(msisdn__in=msisdns)
                .exclude(status=ConversationState.BOT).values_list("msisdn", flat=True))
    return skip


def _waiting(now) -> list:
    """Numbers to send it to now, longest wait first."""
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
    skip = _skip(latest)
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


def claim_for_first_reply(msisdn):
    """Take this number's one send for its first reply. None when it had it, has
    another try waiting, or must not be sent it."""
    if HowToVideo.objects.filter(msisdn=msisdn).exists() or _skip([msisdn]):
        return None
    return _claim(msisdn, timezone.now())


def _refused(result) -> bool:
    """Meta said no. Anything less clear may have been delivered."""
    return result.get("uncertain") is False or result.get("retryable") is True


def _media_error(code, detail="") -> bool:
    """Whether the upload itself is what Meta would not take, so it is made again.
    A rate limit or an unreachable number says nothing about the file."""
    code, detail = str(code), str(detail or "").lower()
    return code in ("131052", "131053") or (
        code in ("100", "131009") and ("media" in detail or "video" in detail))


def _forget_if_media_error(code, detail="") -> None:
    from wallet import notices

    if _media_error(code, detail):
        notices.forget_how_to_media()


def first_reply_result(row, result) -> None:
    """Record what Meta said to a first reply that carried the video."""
    if result.get("success") is True:
        row.sent_at = timezone.now()
        row.save(update_fields=["sent_at"])
        if result.get("message_id"):
            cache.set(SENT_KEY + result["message_id"], row.msisdn, int(WINDOW.total_seconds()))
        return
    if _refused(result):
        # The worker sends the video on its own.
        _forget_if_media_error(result.get("error_code"), result.get("error_detail"))
        row.next_attempt_at = timezone.now()
        row.save(update_fields=["next_attempt_at"])
    log.warning("how_to_video_not_sent row=%s attempts=%s code=%s",
                row.pk, row.attempts, result.get("error_code"))


def first_reply_failed(message_id, code, detail="") -> None:
    """Meta accepted a first reply and then rejected its video, so the customer
    got nothing. Only marked here, inside Meta's webhook; the worker sends."""
    msisdn = cache.get(SENT_KEY + message_id)
    # The delete is what makes a repeated status report count once.
    if not msisdn or not _media_error(code, detail) or not cache.delete(SENT_KEY + message_id):
        return
    _forget_if_media_error(code, detail)
    # attempts=0 is nothing else: it marks the welcome as still owed.
    HowToVideo.objects.filter(msisdn=msisdn, sent_at__isnull=False).update(
        sent_at=None, attempts=0, next_attempt_at=timezone.now())


def _owes_welcome(msisdn, now) -> bool:
    """Still a new number that may be written to unprompted."""
    return not (
        WhatsAppLink.objects.filter(wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE).exists()
        or WaOnboarding.objects.filter(msisdn=msisdn, expires_at__gt=now).exists()
        or not WaMessageLog.objects.filter(
            msisdn=msisdn, direction=WaMessageLog.IN, created__gte=now - WINDOW).exists()
        or _skip([msisdn]))


def _send_owed_welcomes(now, limit) -> None:
    from .router import _send_welcome

    owed = HowToVideo.objects.filter(attempts=0, next_attempt_at__lte=now)
    for row in list(owed[:limit]):
        # One worker takes it. The video follows on a later pass.
        if not owed.filter(pk=row.pk).update(
                attempts=1, next_attempt_at=timezone.now() + RETRY_AFTER):
            continue
        if _owes_welcome(row.msisdn, now):
            try:
                _send_welcome(row.msisdn, video=False)
            except Exception:  # noqa: BLE001 - never repeated
                log.warning("how_to_welcome_unknown row=%s", row.pk, exc_info=True)


def _keep_upload_ready() -> None:
    """Upload ahead of the first reply that will carry it. A failure is tried
    again five minutes later."""
    from wallet import notices

    from .providers import wa_live

    if (not wa_live() or not SystemSetting.get_bool(SWITCH, True)
            or notices.how_to_media_id(upload=False)
            or not cache.add("how-to-media-try", 1, 300)):
        return
    try:
        notices.how_to_media_id()
    except Exception:  # noqa: BLE001 - the first reply then goes without it
        log.warning("how_to_video_upload_failed", exc_info=True)


def send_due(limit: int = 20) -> int:
    """Send it to everyone due. Returns how many WhatsApp accepted."""
    from wallet import notices

    _keep_upload_ready()
    now, sent = timezone.now(), 0
    _send_owed_welcomes(now, limit)
    for msisdn in _waiting(now)[:limit]:
        row = _claim(msisdn, now)
        if row is None:
            continue
        try:
            result = notices.send_how_to_video(msisdn)
        except Exception:  # noqa: BLE001 - it may have gone out: never repeated
            log.warning("how_to_video_unknown row=%s", row.pk, exc_info=True)
            continue
        if result.get("success") is True:
            row.sent_at, sent = timezone.now(), sent + 1
            row.save(update_fields=["sent_at"])
            log.info("how_to_video_sent row=%s", row.pk)
            continue
        refused = _refused(result)
        if refused:
            _forget_if_media_error(result.get("error_code"), result.get("error_detail"))
        if refused and row.attempts < MAX_ATTEMPTS:
            row.next_attempt_at = timezone.now() + RETRY_AFTER
            row.save(update_fields=["next_attempt_at"])
        log.warning("how_to_video_not_sent row=%s attempts=%s code=%s",
                    row.pk, row.attempts, result.get("error_code"))
    return sent
