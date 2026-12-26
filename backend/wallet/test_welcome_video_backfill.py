"""The one-time send of the how-to video to customers who joined before it existed
(migration 0040)."""
from datetime import timedelta
from importlib import import_module

from django.apps import apps
from django.test import override_settings
from django.utils import timezone

from wallet.models import CustomerNotice, TransactionAlertDelivery as Delivery, Wallet
from wallet.services import get_or_create_wallet

from . import test_welcome_video as base
from .test_customer_notices import wrote_today


@override_settings(WEMA=base.WEMA_CB, PAYMENT_PROVIDER="wema", WHATSAPP=base.WHATSAPP)
class WelcomeVideoBackfillTests(base.TestCase):
    setUp = base.WelcomeVideoTests.setUp
    customer = base.WelcomeVideoTests.customer

    def give_number(self, user, number=base.NUBAN):
        """An account number issued before the video existed."""
        Wallet.objects.filter(pk=get_or_create_wallet(user).pk).update(
            account_number=number, account_name="ADA EZE", bank_name="Wema Bank",
            account_reference=f"zitch-{user.pk}")

    def backfill(self):
        import_module("wallet.migrations.0040_send_welcome_video_to_existing").queue(apps, None)

    def rows(self):
        return Delivery.objects.filter(notice__kind=CustomerNotice.WELCOME_VIDEO)

    def sweep(self):
        """The worker's look at the row once the release that queued it is running."""
        self.rows().update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        return base._dispatch_alert(self.rows().get().pk)

    def test_an_existing_customer_who_wrote_today_gets_it_at_once(self):
        self.give_number(self.user)
        wrote_today(base.MSISDN)
        self.backfill()
        self.sweep()
        self.assertEqual([m["to"] for m in self.graph.videos], [base.MSISDN])

    def test_one_without_an_account_number_or_pin_gets_it_too(self):
        type(self.user).objects.filter(pk=self.user.pk).update(transaction_pin="")
        wrote_today(base.MSISDN)
        self.backfill()
        self.sweep()
        self.assertEqual(len(self.graph.videos), 1)

    def test_an_old_user_gets_it_when_they_write_again_weeks_later(self):
        self.backfill()
        self.sweep()
        self.assertEqual((self.graph.videos, self.rows().get().state), ([], Delivery.READY))
        CustomerNotice.objects.update(created=timezone.now() - timedelta(days=29))
        wrote_today(base.MSISDN)
        self.sweep()
        self.assertEqual(len(self.graph.videos), 1)

    def test_it_is_dropped_after_30_days(self):
        self.backfill()
        CustomerNotice.objects.update(created=timezone.now() - timedelta(days=31))
        wrote_today(base.MSISDN)
        self.sweep()
        self.assertEqual((self.graph.videos, self.rows().get().state), ([], Delivery.SKIPPED))

    def test_the_worker_of_the_release_being_replaced_leaves_it_alone(self):
        """It runs for minutes after the migration, and would close these rows."""
        wrote_today(base.MSISDN)
        self.backfill()
        self.assertFalse(base._dispatch_alert(self.rows().get().pk))
        self.assertGreater(self.rows().get().next_attempt_at,
                           timezone.now() + timedelta(minutes=10))

    def test_the_log_says_how_many(self):
        self.customer("08030000772", "2348030000772")
        wrote_today(base.MSISDN)
        wrote_today("2348030000999")  # chatted, never joined
        with self.assertLogs("zitch", "INFO") as logs:
            self.backfill()
        self.assertIn("welcome_video_backfill queued=2 wrote_today=1 chatted=2 not_joined=1",
                      logs.output[0])

    def test_running_it_twice_queues_one_video(self):
        self.backfill()
        self.backfill()
        self.assertEqual(self.rows().count(), 1)

    def test_a_customer_without_whatsapp_is_not_queued(self):
        self.user.whatsapp_links.all().delete()
        self.backfill()
        self.assertFalse(CustomerNotice.objects.exists())

    def test_a_suspended_customer_is_not_queued(self):
        type(self.user).objects.filter(pk=self.user.pk).update(is_active=False)
        self.backfill()
        self.assertFalse(CustomerNotice.objects.exists())
