"""The one-time send of the how-to video to customers who joined before it existed
(migration 0040)."""
from importlib import import_module

from django.apps import apps
from django.test import override_settings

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

    def test_an_existing_customer_who_wrote_today_gets_it_at_once(self):
        self.give_number(self.user)
        wrote_today(base.MSISDN)
        self.backfill()
        base._dispatch_alert(self.rows().get().pk)
        self.assertEqual([m["to"] for m in self.graph.videos], [base.MSISDN])

    def test_one_who_has_not_written_waits_for_their_next_message(self):
        self.give_number(self.user)
        self.backfill()
        base._dispatch_alert(self.rows().get().pk)
        self.assertEqual(self.graph.videos, [])
        self.assertEqual(self.rows().get().state, Delivery.READY)

    def test_running_it_twice_queues_one_video(self):
        self.give_number(self.user)
        self.backfill()
        self.backfill()
        self.assertEqual(self.rows().count(), 1)

    def test_a_customer_without_a_number_is_left_for_the_normal_send(self):
        self.backfill()
        self.assertFalse(CustomerNotice.objects.exists())

    def test_a_customer_without_whatsapp_is_not_queued(self):
        self.give_number(self.user)
        self.user.whatsapp_links.all().delete()
        self.backfill()
        self.assertFalse(CustomerNotice.objects.exists())
