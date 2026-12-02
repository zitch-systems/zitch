"""A WhatsApp customer whose account arrived without a PIN (2 Dec 2026).

The account came from the reconcile job after sign-up had stopped, so no PIN was
ever set. "7" asked for a PIN they did not have; "reset pin" asked for an email
they never gave and said "reply 8", which never offers email. They could neither
see the account number nor pay.
"""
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

    def test_replacing_a_pin_still_needs_a_real_email_verified_and_never_says_reply_8(self):
        user = _make_user()
        user.email_verified = False
        user.save(update_fields=["email_verified"])
        replies, sms = self._start(user)
        sms.assert_not_called()
        text = "\n".join(replies)
        self.assertIn("email address", text)
        self.assertNotIn("Reply *8*", text)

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


class NameCheckUnansweredTests(TestCase):
    """2 Dec 2026: OPay's name check hung during Wema's NIP outage."""

    def test_an_unanswered_name_check_leaves_nothing_open_and_asks_twice(self):
        from transfers.models import Bank

        user = _make_user()
        bank = Bank.objects.create(code="opay", name="OPay", bank_code="100004", active=True)
        pa = PendingAction.objects.create(
            user=user, msisdn=MSISDN, action_type="transfer", state="account",
            payload={"amount": "200", "account": "8166938327"},
            expires_at=router._flow_deadline("idle"))
        replies = []
        with patch("whatsapp.router.payout_resolve_account",
                   return_value={"success": False, "unreachable": True}) as lookup, \
             patch("whatsapp.router.reply", side_effect=lambda m, t, **k: replies.append(t)):
            router._resolve_and_confirm(pa, user, MSISDN, bank)
        self.assertEqual(lookup.call_count, 2)
        self.assertFalse(PendingAction.objects.filter(msisdn=MSISDN).exists())
        self.assertIn("OPay isn't answering", replies[-1])
        self.assertNotIn("check the number", replies[-1])
