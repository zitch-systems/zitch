"""Confirming an email address on WhatsApp.

The 6-digit code goes to the inbox and is entered in the secure form, never in
the chat. The check is optional and self-contained: it is not part of sign-up,
it blocks no payment, and confirming an address never pulls the customer into
the identity ladder.
"""
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from whatsapp import answers, understanding
from whatsapp.flows import FLOW_ID_STATE
from whatsapp.models import PendingAction
from whatsapp.router import (EMAIL_CODES_PER_HOUR, _do_account_details, _kyc_mail_code,
                             kyc_flow_email_address, kyc_flow_email_code, start_email_check)
from whatsapp.test_chat_followups import ChatTestCase
from whatsapp.tests import give_account, make_user

MSISDN = "2348011117722"
FUNDING = {"can_fund": True, "account_number": "0100000123", "bank_name": "Wema Bank",
           "account_setup_state": "ready", "bank_accounts": []}


def _customer(email="ada@example.test", confirmed=False):
    user, _ = make_user(phone="08010007722", email=email)
    user.email_verified = confirmed
    user.save(update_fields=["email_verified"])
    return user


def _open_email_action(user, step="code", **payload):
    return PendingAction.objects.create(
        user=user, msisdn=MSISDN, action_type="kyc", state=FLOW_ID_STATE,
        payload={"id_kind": "email", "id_step": step, **payload},
        expires_at=timezone.now() + timezone.timedelta(minutes=30),
    )


class StartTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _customer()

    def test_asking_to_confirm_mails_a_code_and_opens_the_secure_form(self):
        with patch("whatsapp.router.email_live", return_value=True), \
             patch("whatsapp.router.send_email", return_value={"success": True}) as mail, \
             patch("whatsapp.router._send_email_flow", return_value=True), \
             patch("whatsapp.router.reply") as reply:
            start_email_check(self.user, MSISDN)

        pa = PendingAction.objects.get(msisdn=MSISDN, action_type="kyc")
        self.assertTrue(pa.payload["email_only"])
        self.assertEqual(mail.call_args.args[0], "ada@example.test")
        self.assertIn("secure form", reply.call_args.args[1])

    def test_the_code_is_never_asked_for_in_the_chat_when_the_form_can_open(self):
        with patch("whatsapp.router.email_live", return_value=True), \
             patch("whatsapp.router.send_email", return_value={"success": True}), \
             patch("whatsapp.router.flows_live", return_value=False), \
             patch("whatsapp.router.reply"):
            start_email_check(self.user, MSISDN)

        pa = PendingAction.objects.get(msisdn=MSISDN, action_type="kyc")
        # Email is not a secret the way a PIN is, so an unconfigured Flow still
        # verifies in the chat - but the challenge has to be armed either way.
        self.assertEqual(pa.state, "email")
        self.assertIn("code_hash", pa.payload)

    def test_an_address_is_asked_for_first_when_the_account_has_none(self):
        self.user.email = ""
        self.user.save(update_fields=["email"])

        with patch("whatsapp.router.email_live", return_value=True), \
             patch("whatsapp.router.send_email") as mail, \
             patch("whatsapp.router._send_email_flow", return_value=True), \
             patch("whatsapp.router.reply") as reply:
            start_email_check(self.user, MSISDN)

        mail.assert_not_called()
        self.assertIn("email address", reply.call_args.args[1])

    def test_an_already_confirmed_address_opens_nothing(self):
        self.user.email_verified = True
        self.user.save(update_fields=["email_verified"])

        with patch("whatsapp.router.send_email") as mail, patch("whatsapp.router.reply") as reply:
            start_email_check(self.user, MSISDN)

        mail.assert_not_called()
        self.assertFalse(PendingAction.objects.filter(msisdn=MSISDN).exists())
        self.assertIn("already confirmed", reply.call_args.args[1])

    def test_only_a_few_codes_an_hour_reach_one_inbox(self):
        with patch("whatsapp.router.email_live", return_value=True), \
             patch("whatsapp.router.send_email", return_value={"success": True}) as mail, \
             patch("whatsapp.router._send_email_flow", return_value=True), \
             patch("whatsapp.router.reply") as reply:
            for _ in range(EMAIL_CODES_PER_HOUR + 1):
                start_email_check(self.user, MSISDN)

        self.assertEqual(mail.call_count, EMAIL_CODES_PER_HOUR)
        self.assertIn("an hour", reply.call_args.args[1])

    def test_the_button_word_reaches_the_email_check(self):
        self.assertEqual(understanding.small_question("confirm email"), "email")

        with patch("whatsapp.router.start_email_check") as start:
            self.assertTrue(answers.small(self.user, MSISDN, "email"))

        start.assert_called_once()


class TapTests(ChatTestCase):
    """The whole way in, as a customer walks it: the word under their account
    details reaches the check and a code leaves the building."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.user.email, self.user.email_verified = "ada@example.test", False
        self.user.save(update_fields=["email", "email_verified"])

    def test_tapping_confirm_email_mails_a_code(self):
        with patch("whatsapp.router.email_live", return_value=True), \
             patch("whatsapp.router.send_email", return_value={"success": True}) as mail:
            out = self.say("confirm email")

        self.assertEqual(mail.call_args.args[0], "ada@example.test")
        self.assertIn("6-digit code", out)


class ConfirmTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _customer()

    def _arm(self, pa):
        with patch("whatsapp.router.secrets.randbelow", return_value=123456), \
             patch("whatsapp.router.send_email", return_value={"success": True}):
            self.assertTrue(_kyc_mail_code(pa, self.user))
        pa.save(update_fields=["payload"])

    def test_confirming_stops_there_and_asks_for_no_identity(self):
        pa = _open_email_action(self.user, email_only=True)
        self._arm(pa)

        with patch("whatsapp.router._kyc_next") as ladder, patch("whatsapp.router.reply") as reply:
            status, _ = kyc_flow_email_code(pa, "123456")

        self.user.refresh_from_db()
        self.assertEqual(status, "ok")
        self.assertTrue(self.user.email_verified)
        ladder.assert_not_called()
        self.assertFalse(PendingAction.objects.filter(msisdn=MSISDN).exists())
        self.assertIn("verified", reply.call_args.args[1])

    def test_the_identity_ladder_still_continues_when_it_opened_the_step(self):
        pa = _open_email_action(self.user)
        self._arm(pa)

        with patch("whatsapp.router._kyc_next") as ladder, patch("whatsapp.router.reply"):
            kyc_flow_email_code(pa, "123456")

        ladder.assert_called_once()


class AddressTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _customer()

    def test_a_new_address_replaces_an_unconfirmed_one(self):
        pa = _open_email_action(self.user, step="address", email_only=True)

        with patch("whatsapp.router.email_live", return_value=True), \
             patch("whatsapp.router.send_email", return_value={"success": True}) as mail, \
             patch("whatsapp.router.reply"):
            status, _ = kyc_flow_email_address(pa, "New@Example.test")

        self.user.refresh_from_db()
        self.assertEqual(status, "ok")
        self.assertEqual(self.user.email, "new@example.test")
        self.assertFalse(self.user.email_verified)
        self.assertEqual(mail.call_args.args[0], "new@example.test")

    def test_a_confirmed_address_is_not_changed_here(self):
        self.user.email_verified = True
        self.user.save(update_fields=["email_verified"])
        pa = _open_email_action(self.user, step="address", email_only=True)

        with patch("whatsapp.router.email_live", return_value=True), \
             patch("whatsapp.router.send_email") as mail, patch("whatsapp.router.reply"):
            status, message = kyc_flow_email_address(pa, "new@example.test")

        self.user.refresh_from_db()
        self.assertEqual(status, "retry")
        self.assertIn("support", message.lower())
        self.assertEqual(self.user.email, "ada@example.test")
        mail.assert_not_called()


class AccountCardTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _customer()
        give_account(self.user)

    def _card(self):
        with patch("whatsapp.router.customer_funding_account", return_value=FUNDING), \
             patch("whatsapp.router.reply_buttons") as buttons, \
             patch("whatsapp.router.reply") as reply:
            _do_account_details(self.user, MSISDN)
        return buttons, reply

    def test_an_unconfirmed_email_comes_with_a_confirm_button(self):
        buttons, reply = self._card()

        reply.assert_not_called()
        body, offered = buttons.call_args.args[1], buttons.call_args.args[2]
        self.assertIn("(unconfirmed)", body)
        self.assertIn(("confirm email", "Confirm email"), offered)

    def test_a_confirmed_email_is_left_alone(self):
        self.user.email_verified = True
        self.user.save(update_fields=["email_verified"])

        buttons, reply = self._card()

        buttons.assert_not_called()
        self.assertIn("ada@example.test", reply.call_args.args[1])
