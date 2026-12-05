"""Customer notices the chat promises, such as the account number once the bank
opens it. They ride the transaction-alert outbox, so they are sent once,
retried, and sent as the approved template when the customer's 24-hour
WhatsApp window has closed."""
import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib import admin
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from wallet.alerts import _dispatch_alert, whatsapp_alert_failed
from wallet.models import CustomerNotice, TransactionAlertDelivery as Delivery, Wallet
from wallet.tests import make_user
from whatsapp.models import PendingAction, WaMessageLog, WhatsAppLink

from .test_wema_callbacks import TOKEN, WEMA_CB

PHONE, MSISDN, NUBAN = "08030000777", "2348030000777", "0155500099"


def wrote_today(msisdn=MSISDN):
    """The customer messaged the bot recently: free-form text can still land."""
    WaMessageLog.objects.create(msisdn=msisdn, direction=WaMessageLog.IN, text="hi")


@override_settings(WEMA=WEMA_CB, PAYMENT_PROVIDER="wema")
class AccountReadyNoticeTests(TestCase):
    def setUp(self):
        self.user, _ = make_user(PHONE, "cb@zitch.app")
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        self.enterContext(patch("utility.wema.lift_debit_restriction", return_value={"success": True}))
        self.reply = self.enterContext(patch(
            "whatsapp.router.reply", return_value={"success": True, "message_id": "wamid.TEXT"}))
        self.template = self.enterContext(patch(
            "whatsapp.router.reply_template", return_value={"success": True, "message_id": "wamid.TPL"}))

    def callback(self):
        payload = {"title": "t", "message": "m", "requestType": 2,
                   "data": {"email": "cb@zitch.app", "nuban": NUBAN, "nubanName": "ADA EZE",
                            "type": 1, "nubanStatus": "Active", "phoneNumber": PHONE}}
        with self.captureOnCommitCallbacks(execute=True):
            response = Client().post(f"/webhooks/wema/account/{TOKEN}", data=json.dumps(payload),
                                     content_type="application/json")
        self.assertEqual(response.status_code, 200)

    def delivery(self):
        return Delivery.objects.get(notice__user=self.user, notice__kind=CustomerNotice.ACCOUNT_READY)

    def test_the_bank_callback_sends_the_account_number_once_however_often_it_arrives(self):
        wrote_today()
        self.callback()
        self.callback()
        self.reply.assert_called_once()
        number, text = self.reply.call_args.args
        self.assertEqual(number, MSISDN)
        self.assertIn("account number is ready", text)
        self.assertIn(NUBAN, text)
        self.assertIn("Wema Bank", text)
        self.assertIn("Transfer to your dedicated Zitch account from any bank", text)
        self.template.assert_not_called()
        self.assertEqual(self.delivery().state, Delivery.ACCEPTED)
        self.assertEqual(CustomerNotice.objects.count(), 1)

    def test_after_the_chat_window_closed_the_number_goes_as_the_approved_template(self):
        """Nobody had written in a day: Meta would accept free-form text and then
        fail it with 131047, so the number has to go as the template."""
        self.callback()
        self.reply.assert_not_called()
        number, name, (summary, reference) = self.template.call_args.args
        self.assertEqual((number, name), (MSISDN, "txn_alert"))
        self.assertIn(f"Your account number is ready: {NUBAN}, Wema Bank (ADA EZE)", summary)
        self.assertIn("add money", summary)
        self.assertEqual(reference, NUBAN)
        self.assertNotIn("\n", summary)
        self.assertEqual(self.delivery().state, Delivery.ACCEPTED)

    def test_a_text_meta_fails_later_for_the_window_is_sent_again_as_the_template(self):
        wrote_today()
        self.callback()
        self.assertTrue(whatsapp_alert_failed("wamid.TEXT", 131047))
        self.assertTrue(_dispatch_alert(self.delivery().pk))
        self.template.assert_called_once()
        self.assertEqual(self.reply.call_count, 1)
        row = self.delivery()
        self.assertEqual((row.state, row.provider_reference), (Delivery.ACCEPTED, "wamid.TPL"))

    def test_a_refused_text_falls_back_to_the_template_in_the_same_send(self):
        wrote_today()
        self.reply.return_value = {"success": False, "error_code": 131047}
        self.callback()
        self.template.assert_called_once()
        self.assertEqual(self.delivery().state, Delivery.ACCEPTED)

    def test_a_customer_without_a_pin_is_told_the_step_left(self):
        wrote_today()
        type(self.user).objects.filter(pk=self.user.pk).update(transaction_pin="")
        self.callback()
        self.assertIn("Reply *set pin*", self.reply.call_args.args[1])

    def test_on_the_sign_up_page_the_welcome_carries_the_number_instead(self):
        """The welcome sent when the PIN is set already shows the number."""
        wrote_today()
        type(self.user).objects.filter(pk=self.user.pk).update(transaction_pin="")
        link = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="signup_web", state="open",
            expires_at=timezone.now() + timedelta(minutes=20))
        self.callback()
        self.reply.assert_not_called()
        row = self.delivery()
        self.assertEqual((row.state, row.error_code), (Delivery.READY, "signup_in_progress"))
        # The PIN is set and the welcome goes out with the number.
        link.state = "done"
        link.save(update_fields=["state"])
        WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.OUT,
                                    text=f"🎉 Welcome to Zitch! ... 🔢 *{NUBAN}*")
        Delivery.objects.filter(pk=row.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        self.assertFalse(_dispatch_alert(row.pk))
        self.reply.assert_not_called()
        self.template.assert_not_called()
        self.assertEqual(self.delivery().state, Delivery.SKIPPED)

    def test_operator_tools_show_a_notice_row_without_a_transaction(self):
        self.template.return_value = {"success": False, "uncertain": True}
        with patch("wallet.alerts.MAX_ALERT_ATTEMPTS", 1):
            self.callback()
        row = self.delivery()
        self.assertEqual(row.state, Delivery.EXHAUSTED)
        model_admin = admin.site._registry[Delivery]
        self.assertEqual(model_admin.ledger_reference(row), f"notice {row.notice_id}: account_ready")
        out = StringIO()
        call_command("requeue_transaction_alerts", stdout=out)
        self.assertIn("notice account_ready", out.getvalue())
