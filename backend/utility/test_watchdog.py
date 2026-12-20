"""The services watch each other (utility/watchdog.py)."""
import time
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from utility import watchdog
from utility.models import ScheduledJobRun


class WorkerHeartbeatTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_a_beating_worker_is_healthy(self):
        watchdog.beat_worker()
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_worker())
        alert.assert_not_called()

    def test_a_silent_worker_is_reported(self):
        watchdog.beat_worker()
        with mock.patch("utility.alerts.alert") as alert:
            self.assertFalse(watchdog.check_worker(now=time.time() + 6 * 60))
        self.assertEqual(alert.call_args.kwargs["level"], "error")
        self.assertEqual(alert.call_args.kwargs["minutes_silent"], 6)

    def test_no_heartbeat_yet_is_not_an_outage(self):
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_worker())
        alert.assert_not_called()


class SchedulerWatchTests(TestCase):
    def run_at(self, finished):
        ScheduledJobRun.objects.create(job="reconcile_wema", slot=finished, status=ScheduledJobRun.SUCCEEDED,
                                       attempts=1, started=finished, finished=finished)

    def test_a_recent_run_is_healthy(self):
        self.run_at(timezone.now() - timedelta(minutes=6))
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_scheduler())
        alert.assert_not_called()

    def test_a_stopped_scheduler_is_reported(self):
        self.run_at(timezone.now() - timedelta(minutes=25))
        with mock.patch("utility.alerts.alert") as alert:
            self.assertFalse(watchdog.check_scheduler())
        self.assertEqual(alert.call_args.kwargs["minutes_silent"], 25)

    def test_a_run_that_failed_because_the_bank_was_down_is_still_a_run(self):
        # 25 November 2026: the bank answered 500 for half an hour. The cron ran
        # every ten minutes and reported each failure itself; this then emailed
        # "the scheduler cron has not completed a run" about a cron that was running.
        self.run_at(timezone.now() - timedelta(minutes=25))
        failed = timezone.now() - timedelta(minutes=4)
        ScheduledJobRun.objects.create(job="reconcile_wema", slot=failed, status=ScheduledJobRun.FAILED,
                                       attempts=1, started=failed, finished=failed, exit_code=1)
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_scheduler())
        alert.assert_not_called()

    def test_a_run_that_never_finished_does_not_count(self):
        self.run_at(timezone.now() - timedelta(minutes=25))
        started = timezone.now() - timedelta(minutes=4)
        ScheduledJobRun.objects.create(job="reconcile_wema", slot=started, status=ScheduledJobRun.RUNNING,
                                       attempts=1, started=started)
        with mock.patch("utility.alerts.alert") as alert:
            self.assertFalse(watchdog.check_scheduler())
        self.assertEqual(alert.call_args.kwargs["minutes_silent"], 25)

    def test_before_the_scheduler_is_in_use_nothing_is_reported(self):
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_scheduler())
        alert.assert_not_called()


class AlertOutboxWatchTests(TestCase):
    def setUp(self):
        from wallet.services import credit
        from wallet.tests import make_user

        self.user, _token = make_user("08071250001", "outbox@zitch.test")
        self.txn = credit(self.user, "100", "Deposit")

    def delivery(self, minutes_ago, state="ready", next_try_in=None, channel="email"):
        from wallet.models import TransactionAlertDelivery as Delivery

        row, _ = Delivery.objects.get_or_create(transaction=self.txn, channel=channel, reversal=False)
        next_try = None if next_try_in is None else timezone.now() + timedelta(minutes=next_try_in)
        Delivery.objects.filter(pk=row.pk).update(
            state=state, created=timezone.now() - timedelta(minutes=minutes_ago),
            next_attempt_at=next_try)

    def test_an_alert_waiting_five_minutes_is_reported(self):
        self.delivery(7)
        with mock.patch("utility.alerts.alert") as alert:
            self.assertFalse(watchdog.check_alert_outbox())
        self.assertEqual(alert.call_args.kwargs["waiting"], 1)

    def test_a_fresh_alert_or_a_scheduled_retry_is_not(self):
        self.delivery(1)
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_alert_outbox())
            self.delivery(30, state="retry")
            self.assertTrue(watchdog.check_alert_outbox())
        alert.assert_not_called()

    def test_an_alert_parked_on_a_channel_that_is_not_set_up_is_not_reported(self):
        # Weeks old, but the worker looked at it under a minute ago and will
        # look again in a minute: the channel is off, the worker is fine.
        self.delivery(60 * 24 * 30, next_try_in=1, channel="sms")
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_alert_outbox())
        alert.assert_not_called()

    def test_a_parked_alert_the_worker_stopped_rechecking_is_reported(self):
        self.delivery(60 * 24 * 30, next_try_in=-10, channel="sms")
        with mock.patch("utility.alerts.alert") as alert:
            self.assertFalse(watchdog.check_alert_outbox())
        self.assertEqual(alert.call_args.kwargs["waiting"], 1)


class WemaNotificationWatchTests(TestCase):
    def setUp(self):
        from wallet.services import credit
        from wallet.tests import make_user

        self.user, _token = make_user("08071250002", "notify@zitch.test")
        self.credit = credit

    def deposit(self, reference="WEMA-CR-1", minutes_ago=30):
        from wallet.models import Transaction

        self.credit(self.user, "100", "Deposit", reference=reference)
        Transaction.objects.filter(reference=reference).update(
            created=timezone.now() - timedelta(minutes=minutes_ago))

    def notice(self, minutes_ago=1, outcome="accepted", action="reconciled:1"):
        from whatsapp.models import WebhookEvent

        row = WebhookEvent.objects.create(source="wema.notify", outcome=outcome,
                                          verified=True, action=action)
        WebhookEvent.objects.filter(pk=row.pk).update(
            created=timezone.now() - timedelta(minutes=minutes_ago))

    def test_deposits_with_no_notification_are_reported(self):
        self.deposit()
        with mock.patch("utility.alerts.alert") as alert:
            self.assertFalse(watchdog.check_wema_notifications())
        self.assertEqual(alert.call_args.kwargs["deposits_last_6h"], 1)
        self.assertEqual(alert.call_args.kwargs["last_notification"], "never")

    def test_a_recent_notification_is_healthy(self):
        self.deposit()
        self.notice(minutes_ago=30)
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_wema_notifications())
        alert.assert_not_called()

    def test_a_debit_notification_cannot_hide_missing_credit_notifications(self):
        self.deposit()
        self.notice(action="ignored:not_credit_or_missing_account")
        with mock.patch("utility.alerts.alert") as alert:
            self.assertFalse(watchdog.check_wema_notifications())
        self.assertEqual(alert.call_args.kwargs["last_notification_action"],
                         "ignored:not_credit_or_missing_account")

    def test_a_refused_or_old_notification_does_not_count(self):
        self.deposit()
        self.notice(minutes_ago=5, outcome="rejected_ip")
        self.notice(minutes_ago=60 * 8)
        with mock.patch("utility.alerts.alert") as alert:
            self.assertFalse(watchdog.check_wema_notifications())
        self.assertIn("rejected_ip", alert.call_args.kwargs["last_notification"])

    def test_a_link_preview_fetching_the_url_is_not_the_banks_last_notification(self):
        # 27 November 2026: the callback URLs were pasted into a chat, its link
        # preview fetched each one with GET, and the alert named that refused GET
        # as the bank's last notification. The bank's last one was hours earlier.
        self.deposit()
        self.notice(minutes_ago=60 * 7)
        self.notice(minutes_ago=5, outcome="rejected_method")
        with mock.patch("utility.alerts.alert") as alert:
            self.assertFalse(watchdog.check_wema_notifications())
        last = alert.call_args.kwargs["last_notification"]
        self.assertIn("(accepted)", last)
        self.assertNotIn("rejected_method", last)

    def test_a_deposit_polled_moments_ago_waits_for_its_notification(self):
        # 19 December 2026: polling credited a deposit, this check alerted
        # seconds later, and Wema's credit notification arrived 24 s after it.
        self.deposit(minutes_ago=1)
        self.notice(minutes_ago=60 * 4, action="ignored:not_credit_or_missing_account")
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_wema_notifications())
        alert.assert_not_called()

    def test_no_deposits_means_nothing_to_judge(self):
        with mock.patch("utility.alerts.alert") as alert:
            self.assertTrue(watchdog.check_wema_notifications())
        alert.assert_not_called()

