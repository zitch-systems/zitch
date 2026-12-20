"""The services watch each other, so a stopped one is reported, not discovered.

- The WhatsApp worker writes a heartbeat every 30 seconds. The scheduler cron
  checks it on every run: no heartbeat for 5 minutes means chat replies and
  transaction alerts have stopped.
- The worker checks the scheduler: no finished reconcile_wema run for 20
  minutes means the cron itself has stopped (a run that failed is reported by
  the cron, not here).
- The scheduler checks the alert outbox: an alert that has waited 5 minutes for
  its first send (the worker picks them up within a second) is stuck.
- The scheduler checks Wema's deposit notifications: deposits credited in the
  last few hours with no notification from Wema in that time means the bank is
  not calling (polling still credits them, minutes later instead of at once).

Each check alerts through utility.alerts (log, email, Sentry) and never raises.
"""
import logging
import time
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

log = logging.getLogger("zitch")

WORKER_HEARTBEAT_KEY = "ops:heartbeat:whatsapp-worker"
WORKER_SILENT_AFTER = 300          # seconds
SCHEDULER_SILENT_AFTER = 20 * 60   # seconds
OUTBOX_STUCK_AFTER = 300           # seconds
#: Deposits credited in this window with no Wema notification in it means the
#: bank's notifications are not reaching us.
NOTIFICATION_WINDOW = timedelta(hours=6)
#: A deposit polling credited this recently may still have its notification on
#: the way. On 19 December 2026 the statement poll credited a deposit, this
#: check ran seconds later and alerted, and Wema's credit notification arrived
#: 24 seconds after the alert. Only deposits older than this are judged.
NOTIFICATION_GRACE = timedelta(minutes=15)


def beat_worker() -> None:
    try:
        cache.set(WORKER_HEARTBEAT_KEY, time.time(), timeout=7 * 24 * 3600)
    except Exception:  # noqa: BLE001 - the heartbeat must never stop the worker
        pass


def check_worker(now=None) -> bool:
    """Alert when the worker's heartbeat is stale. True when it is healthy."""
    from utility.alerts import alert

    try:
        last = cache.get(WORKER_HEARTBEAT_KEY)
    except Exception:  # noqa: BLE001 - cache down: nothing to judge by
        return True
    if last is None:
        return True    # never seen since the cache was last emptied; not proof of an outage
    silent = (now or time.time()) - float(last)
    if silent < WORKER_SILENT_AFTER:
        return True
    alert("The WhatsApp worker has stopped reporting: chat replies and transaction "
          "alerts are not being sent", level="error", minutes_silent=int(silent // 60))
    return False


def check_scheduler(now=None) -> bool:
    """Alert when the scheduler cron has stopped completing runs.

    A run that finished with a failure still proves the cron is running, and
    run_schedule reports that failure itself. Counting only clean runs made a
    bank outage arrive as three alerts, the third wrongly naming the cron.
    """
    from utility.alerts import alert
    from utility.models import ScheduledJobRun

    try:
        latest = (ScheduledJobRun.objects
                  .filter(job="reconcile_wema", finished__isnull=False,
                          status__in=(ScheduledJobRun.SUCCEEDED, ScheduledJobRun.FAILED))
                  .order_by("-finished").values_list("finished", flat=True).first())
    except Exception:  # noqa: BLE001 - the database check runs again next time
        log.warning("watchdog_scheduler_check_failed")
        return True
    if latest is None:
        return True    # the scheduler cron is not in use yet
    silent = ((now or timezone.now()) - latest).total_seconds()
    if silent < SCHEDULER_SILENT_AFTER:
        return True
    alert("The scheduler cron has not completed a run: deposits, pending payouts and "
          "the daily checks rely on the worker alone", level="error",
          minutes_silent=int(silent // 60))
    return False


def check_alert_outbox(now=None) -> bool:
    """Alert when the worker has stopped picking up transaction alerts.

    An alert waiting on a channel that is not set up (a WhatsApp template, an
    SMS provider) stays ready and the worker looks at it again every minute,
    moving its next try forward each time. That is not the worker failing, and
    reporting it would repeat every few hours for as long as the channel stays
    off. What is stuck is an alert the worker has not looked at for five
    minutes: never tried and created before the cutoff, or due before it.
    """
    from django.db.models import Q

    from utility.alerts import alert
    from wallet.models import TransactionAlertDelivery as Delivery

    cutoff = (now or timezone.now()) - timedelta(seconds=OUTBOX_STUCK_AFTER)
    try:
        stuck = Delivery.objects.filter(
            Q(next_attempt_at__isnull=True, created__lt=cutoff) | Q(next_attempt_at__lt=cutoff),
            state=Delivery.READY)
        count = stuck.count()
        oldest = stuck.order_by("created").values_list("created", flat=True).first()
    except Exception:  # noqa: BLE001
        log.warning("watchdog_outbox_check_failed")
        return True
    if not count:
        return True
    alert("Transaction alerts are waiting to be sent: the worker is not dispatching them",
          level="error", waiting=count,
          oldest_minutes=int(((now or timezone.now()) - oldest).total_seconds() // 60))
    return False


def check_wema_notifications(now=None) -> bool:
    """Alert when deposits arrive but Wema's deposit notifications do not.

    The bank also sends debit notifications to this endpoint. Only an
    authenticated credit callback that reached reconciliation counts here.
    """
    from utility.alerts import alert
    from wallet.models import Transaction
    from wallet.reconciliation import has_wema_credit_notification
    from whatsapp.models import WebhookEvent

    now = now or timezone.now()
    since = now - NOTIFICATION_WINDOW
    try:
        deposits = Transaction.objects.filter(reference__startswith="WEMA-CR-",
                                              created__gte=since,
                                              created__lt=now - NOTIFICATION_GRACE).count()
        if not deposits:
            return True
        notices = WebhookEvent.objects.filter(source="wema.notify")
        if has_wema_credit_notification(since):
            return True
        # A GET is never the bank, whose notifications are POSTs. On 27 November
        # 2026 the callback URLs were pasted into a chat whose link preview fetched
        # each with GET, and this alert named that refused GET as the bank's last
        # notification. A refused POST (wrong token or address) still counts.
        last_any = (notices.exclude(outcome=WebhookEvent.REJECTED_METHOD)
                    .order_by("-created").values_list("created", "outcome", "action").first())
    except Exception:  # noqa: BLE001
        log.warning("watchdog_wema_notification_check_failed")
        return True
    alert("Zitch recorded deposits without a usable Wema credit notification",
          level="error", deposits_last_6h=deposits,
          last_notification=(f"{last_any[0]:%Y-%m-%d %H:%M} UTC ({last_any[1]})"
                             if last_any else "never"),
          last_notification_action=(last_any[2] or "unknown") if last_any else "none",
          next=("Ask Wema to trace credit notifications for this channel and endpoint. "
                "Statement polling continues to check for deposits."))
    return False

