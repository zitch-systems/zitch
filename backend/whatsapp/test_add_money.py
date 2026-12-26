"""From an account number to a first deposit: the number on its own to copy, one
reminder to add money (whatsapp/add_money.py), and what to do once it lands."""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test import TestCase, override_settings

from wallet.alerts import _dispatch_alert, _whatsapp_alert
from wallet.models import CustomerNotice, Transaction, Wallet
from wallet.models import TransactionAlertDelivery as Delivery
from wallet.services import get_or_create_wallet
from wallet.tests import make_user

from . import add_money, router
from .models import ConversationState, WaMessageLog, WhatsAppLink

MSISDN, NUBAN = "2348030000555", "0155500055"
NOON = datetime(2026, 12, 28, 12, 0, tzinfo=ZoneInfo("Africa/Lagos"))
OK = {"success": True, "message_id": "wamid.1"}


@override_settings(BANK_ACCOUNT_PROVIDER="partnership", WEMA_PARTNERSHIP_MODE="active")
class _Base(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user, _ = make_user("08030000555", "fund@example.test")
        type(self.user).objects.filter(pk=self.user.pk).update(date_joined=NOON)
        self.wallet = get_or_create_wallet(self.user)
        Wallet.objects.filter(pk=self.wallet.pk).update(account_number=NUBAN)
        self.wallet.refresh_from_db()
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        self.enterContext(patch("utility.wema.lift_debit_restriction", return_value={"success": True}))
        self.reply = self.enterContext(patch("whatsapp.router.reply", return_value=OK))
        self.template = self.enterContext(patch("whatsapp.router.reply_template", return_value=OK))
        self.buttons = self.enterContext(patch("whatsapp.router.reply_buttons"))
        self.funding = {"can_fund": True, "account_number": NUBAN, "bank_name": "Wema Bank",
                        "account_name": "ADA EZE", "transfers_available": True,
                        "bill_payments_available": True}
        for where in ("whatsapp.router", "wallet.services", "whatsapp.add_money"):
            self.enterContext(patch(f"{where}.customer_funding_account",
                                    side_effect=lambda _user: self.funding))
        self.wrote(NOON)

    def wrote(self, at, text="hi"):
        row = WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.IN, text=text)
        WaMessageLog.objects.filter(pk=row.pk).update(created=at)

    def credit(self, reference="C-1", **fields):
        return Transaction.objects.create(**{
            "user": self.user, "service": "Bank transfer", "amount": Decimal("5000"),
            "direction": Transaction.IN, "transaction_status": Transaction.SUCCESS,
            "reference": reference, **fields})

    def texts(self):
        return [call.args[1] for call in self.reply.call_args_list]


class NumberToCopyTests(_Base):

    def test_the_account_number_follows_on_its_own(self):
        router._send_account_details(MSISDN, self.wallet)
        self.assertIn("ADA EZE", self.texts()[0])
        self.assertEqual(self.texts()[1:], [NUBAN])

    def test_a_page_that_shows_the_details_itself_sends_no_number(self):
        router.capture_replies(router._send_account_details, MSISDN, self.wallet)
        self.assertEqual(len(self.texts()), 1)

    def test_no_number_when_the_account_cannot_be_paid_into(self):
        self.funding = {"can_fund": False, "account_number": NUBAN}
        router._send_account_details(MSISDN, self.wallet)
        self.assertEqual(len(self.texts()), 1)


class ReminderTests(_Base):

    def run_at(self, **after):
        """Queue what is due, then let the outbox send it a few minutes later."""
        now = NOON + timedelta(**after)
        with patch("django.utils.timezone.now", return_value=now):
            count = add_money.queue_due()
        with patch("django.utils.timezone.now", return_value=now + timedelta(minutes=5)):
            for row in Delivery.objects.filter(notice__kind=CustomerNotice.ADD_MONEY,
                                               state=Delivery.READY):
                _dispatch_alert(row.pk)
        return count

    def test_three_hours_after_they_last_wrote(self):
        self.assertEqual(self.run_at(hours=2, minutes=59), 0)
        self.assertEqual(self.run_at(hours=3, minutes=1), 1)
        self.assertIn("Add money", self.texts()[0])
        self.assertIn(NUBAN, self.texts()[0])
        self.assertEqual(self.texts()[1:], [NUBAN])

    def test_once_only(self):
        self.run_at(hours=4)
        self.wrote(NOON + timedelta(hours=5))
        self.assertEqual(self.run_at(hours=9), 0)
        self.assertEqual(len(self.texts()), 2)

    def test_not_to_anyone_who_has_ever_been_paid(self):
        self.credit()
        self.assertEqual(self.run_at(hours=4), 0)

    def test_not_to_anyone_with_a_balance(self):
        Wallet.objects.filter(pk=self.wallet.pk).update(balance=Decimal("10"))
        self.assertEqual(self.run_at(hours=4), 0)

    def test_not_before_the_account_number_or_the_pin(self):
        Wallet.objects.filter(pk=self.wallet.pk).update(account_number="")
        self.assertEqual(self.run_at(hours=4), 0)
        Wallet.objects.filter(pk=self.wallet.pk).update(account_number=NUBAN)
        type(self.user).objects.filter(pk=self.user.pk).update(transaction_pin="")
        self.assertEqual(self.run_at(hours=4), 0)

    def test_not_when_the_account_cannot_be_paid_into(self):
        self.funding = {"can_fund": False, "account_number": NUBAN}
        self.assertEqual(self.run_at(hours=4), 0)

    def test_not_to_someone_who_said_stop_or_is_with_support_or_suspended(self):
        self.wrote(NOON - timedelta(days=20), "STOP")
        self.assertEqual(self.run_at(hours=4), 0)
        WaMessageLog.objects.filter(text="STOP").delete()
        state = ConversationState.objects.create(msisdn=MSISDN, status=ConversationState.HUMAN)
        self.assertEqual(self.run_at(hours=4), 0)
        state.delete()
        type(self.user).objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.run_at(hours=4), 0)

    def test_only_new_customers(self):
        type(self.user).objects.filter(pk=self.user.pk).update(date_joined=NOON - timedelta(days=30))
        self.assertEqual(self.run_at(hours=4), 0)

    def test_not_at_night_or_after_24_hours(self):
        self.assertEqual(self.run_at(hours=11), 0)      # 11pm
        self.assertEqual(self.run_at(hours=24), 0)

    def test_money_that_arrives_before_it_goes_out_cancels_it(self):
        now = NOON + timedelta(hours=4)
        with patch("django.utils.timezone.now", return_value=now), \
                patch("wallet.alerts._dispatch_alert"):
            self.assertEqual(add_money.queue_due(), 1)
        self.credit()
        row = Delivery.objects.get(notice__kind=CustomerNotice.ADD_MONEY)
        with patch("django.utils.timezone.now", return_value=now + timedelta(minutes=5)):
            _dispatch_alert(row.pk)
        row.refresh_from_db()
        self.assertEqual(row.state, Delivery.SKIPPED)
        self.reply.assert_not_called()

    def test_never_as_the_paid_template(self):
        self.reply.return_value = {"success": False, "error_code": 131047}
        self.run_at(hours=4)
        self.template.assert_not_called()


class FirstDepositTests(_Base):

    def alert(self, txn, **kwargs):
        with patch("wallet.alerts._whatsapp_credit_image", return_value=None), \
                patch("wallet.alerts._alerts_on", return_value=True):
            return _whatsapp_alert(txn, "Credit", "You received money", **kwargs)

    def test_the_first_deposit_is_followed_by_what_to_do_next(self):
        self.assertTrue(self.alert(self.credit())["success"])
        buttons = self.buttons.call_args.args[2]
        self.assertEqual([title for _, title in buttons], ["Send money", "Airtime", "Pay bills"])

    def test_only_the_first(self):
        self.credit("C-0")
        self.alert(self.credit("C-1"))
        self.buttons.assert_not_called()

    def test_not_for_money_going_out_or_an_alert_that_did_not_go(self):
        self.alert(self.credit("D-1", direction=Transaction.OUT))
        self.reply.return_value = {"success": False}
        self.alert(self.credit())
        self.buttons.assert_not_called()

    def test_only_what_the_account_can_do(self):
        self.funding["transfers_available"] = False
        self.alert(self.credit())
        self.assertNotIn("Send money", [t for _, t in self.buttons.call_args.args[2]])

    def test_a_failure_here_never_repeats_the_alert(self):
        self.buttons.side_effect = RuntimeError("down")
        self.assertTrue(self.alert(self.credit())["success"])

    def test_sent_again_after_a_delivery_failure_it_does_not_repeat_the_buttons(self):
        txn = self.credit()
        self.alert(txn)
        self.alert(txn)
        self.buttons.assert_called_once()

    def test_every_button_is_a_word_the_chat_answers(self):
        for word, _title, _needs in add_money.NEXT_STEPS:
            self.assertIn(word, router._STANDALONE)
