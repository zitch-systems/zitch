"""A WhatsApp customer whose account arrived without a PIN (2 Dec 2026).

The account came from the reconcile job after sign-up had stopped, so no PIN was
ever set. "7" asked for a PIN they did not have; "reset pin" asked for an email
they never gave and said "reply 8", which never offers email. They could neither
see the account number nor pay.
"""
import re
from unittest.mock import patch

from django.test import TestCase, override_settings

from whatsapp import router
from whatsapp.models import PendingAction
from whatsapp.test_flows import MSISDN, _make_user


def _no_pin(user, *, email="", email_verified=False):
    user.transaction_pin = ""
    user.email = email
    user.email_verified = email_verified
    user.save(update_fields=["transaction_pin", "email", "email_verified"])
    return user


@override_settings(TESTING=False, DEBUG=False)
class FirstPinWithoutEmailTests(TestCase):
    def _start(self, user):
        replies = []
        with patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.send_flow", return_value={"success": True}), \
             patch("whatsapp.router.reply", side_effect=lambda m, t, **k: replies.append(t)), \
             patch("whatsapp.router.sms_live", return_value=True), \
             patch("whatsapp.router.send_sms", return_value={"success": True}) as sms:
            router._start_pin_reset(user, MSISDN)
        return replies, sms

    def test_a_first_pin_needs_no_email_but_still_a_live_sms_code(self):
        user = _no_pin(_make_user())
        replies, sms = self._start(user)
        sms.assert_called_once()
        self.assertTrue(PendingAction.objects.filter(msisdn=MSISDN, action_type="setpin").exists())
        self.assertNotIn("email", "\n".join(replies).lower())

    def test_the_bank_placeholder_email_is_not_asked_for_either(self):
        user = _make_user()
        user.email, user.email_verified = f"{user.phone}@zitch.app", False
        user.save(update_fields=["email", "email_verified"])
        replies, sms = self._start(user)
        sms.assert_called_once()

    def test_replacing_a_pin_needs_the_sms_code_not_a_confirmed_email(self):
        # The owner's decision, 26 Dec 2026: sign-up never confirms the email.
        user = _make_user()
        user.email_verified = False
        user.save(update_fields=["email_verified"])
        replies, sms = self._start(user)
        self.assertEqual(sms.call_args.args[0], user.phone)
        self.assertNotIn("email", "\n".join(replies).lower())

    def test_an_unconfirmed_email_customer_finishes_the_reset_with_the_code(self):
        from whatsapp import flows

        user = _make_user()
        user.email_verified = False
        user.save(update_fields=["email_verified"])
        _, sms = self._start(user)
        code = re.search(r"\b\d{6}\b", sms.call_args.args[1]).group()
        pa = PendingAction.objects.get(msisdn=MSISDN, action_type="setpin")
        wrong = "000000" if code != "000000" else "111111"
        flows._submit_pin_reset_code(pa, user, wrong)
        self.assertIn("pin_reset_otp_hash", pa.payload)      # still at the code
        flows._submit_pin_reset_code(pa, user, code)
        flows._submit_new_pin(pa, user, "739164")
        with patch("whatsapp.router.reply"):
            flows._submit_new_pin(pa, user, "739164")
        user.refresh_from_db()
        self.assertTrue(user.check_transaction_pin("739164"))

    def test_an_unverified_identity_is_still_sent_to_8(self):
        user = _no_pin(_make_user())
        user.bvn_verified = user.nin_verified = False
        user.save(update_fields=["bvn_verified", "nin_verified"])
        replies, sms = self._start(user)
        sms.assert_not_called()
        self.assertIn("Reply *8*", "\n".join(replies))


class NoPinAccountDetailsTests(TestCase):
    def test_account_details_show_the_number_and_how_to_set_a_pin(self):
        user = _no_pin(_make_user())
        wallet = user.wallet
        wallet.account_number = "0123453105"
        wallet.save(update_fields=["account_number"])
        replies = []
        with patch("whatsapp.router._send_account_details") as details, \
             patch("whatsapp.router._send_unlock") as unlock, \
             patch("whatsapp.router.reply", side_effect=lambda m, t, **k: replies.append(t)):
            router._no_pin_read(user, MSISDN, "7")
        details.assert_called_once()
        unlock.assert_not_called()
        self.assertIn("set pin", "\n".join(replies))

    def test_balance_waits_for_a_pin(self):
        user = _no_pin(_make_user())
        replies = []
        with patch("whatsapp.router._send_account_details") as details, \
             patch("whatsapp.router.reply", side_effect=lambda m, t, **k: replies.append(t)):
            router._no_pin_read(user, MSISDN, "balance")
        details.assert_not_called()
        self.assertIn("set pin", "\n".join(replies))
