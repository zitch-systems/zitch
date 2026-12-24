"""The bank accepted the BVN, but the name on it is not the name typed at sign-up.

24 Dec 2026: a customer signed up, got an account number and was paid into it, then
was refused airtime with "we need to verify your BVN or NIN". The two names differed,
nobody had told them, and nothing they could reply would fix it. Now the chat shows
the name on the BVN and asks "is this you?" - and only when the names differ.
"""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import IdentityProof, User, hash_identifier
from common.http import unverified_error
from wallet.models import CustomerNotice, WemaProvisioningAttempt
from wallet.services import get_or_create_wallet
from wallet.tests import make_user
from wallet.views import complete_wema_provisioning

from . import router
from .models import AuditLog, PendingAction, WhatsAppLink

TOKEN = "name-check-test-callback"
MSISDN = "2348030000041"
BVN = "22222222222"
NUBAN = "0100000041"
LIVE = {"CHANNEL_ID": "test-channel", "KEYS": {"wallet": "test-wallet"},
        "SIMULATION": False, "CALLBACK_TOKEN": TOKEN, "CALLBACK_ENFORCE_IPS": False,
        "CALLBACK_IPS": ["135.236.18.76"]}


@override_settings(WEMA=LIVE, PAYMENT_PROVIDER="wema", KYC_PROVIDER="wema")
class NameCheckTests(TestCase):
    bank_name = "FOLASADE BELLO"

    def setUp(self):
        cache.clear()
        self.user, self.token = make_user("08030000041", "name@example.test", pin="123456",
                                          identity_verified=False)
        User.objects.filter(pk=self.user.pk).update(first_name="Sade", last_name="Bello")
        self.user.refresh_from_db()
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        self.attempt = WemaProvisioningAttempt.objects.create(
            user=self.user, tracking_id="BANK-OTP-41", identity_type="bvn",
            identity_hash=hash_identifier(BVN), identity_last4=BVN[-4:],
            expires_at=timezone.now() + timedelta(minutes=10))
        self.sent, self.asked = [], []
        self.bank = {"success": True, "name": self.bank_name}
        for target, new in (
                ("requests.sessions.Session.request", {"side_effect": AssertionError("Unexpected network")}),
                ("whatsapp.router.reply", {"side_effect": lambda to, text, *a, **k: self.sent.append(text)}),
                ("whatsapp.router.reply_buttons",
                 {"side_effect": lambda to, body, buttons, *a, **k: self.asked.append((body, buttons))}),
                ("utility.wema.get_kyc_status", {"side_effect": lambda number: dict(self.bank)})):
            patcher = patch(target, **new)
            patcher.start()
            self.addCleanup(patcher.stop)

    # --- the state the customer was left in ---------------------------------- #
    def accept_code(self):
        with patch("utility.wema.validate_wallet_otp", return_value={"success": True}), \
                patch("utility.wema.get_account_details", return_value={"success": False}):
            _result, status = complete_wema_provisioning(self.user, "123456", self.attempt.tracking_id)
        self.assertEqual(status, 202)

    def account_arrives(self):
        with patch("utility.wema.lift_debit_restriction", return_value={"success": True}):
            response = self.client.post(f"/webhooks/wema/account/{TOKEN}", {
                "requestType": 2, "data": {"nuban": NUBAN, "nubanName": self.bank_name,
                                           "phoneNumber": self.user.phone, "email": self.user.email,
                                           "nubanStatus": "Active", "type": 1}},
                content_type="application/json")
        self.assertEqual(response.status_code, 200)

    def sign_up(self):
        self.accept_code()
        self.account_arrives()
        self.user.refresh_from_db()
        self.sent.clear()
        self.asked.clear()

    def say(self, text):
        router.handle_inbound(MSISDN, text)
        self.user.refresh_from_db()

    # --- asking --------------------------------------------------------------- #
    def assertAsked(self, times=1):
        self.assertEqual(len(self.asked), times, (self.asked, self.sent))
        body, buttons = self.asked[-1]
        self.assertIn(self.bank_name, body)
        self.assertIn("name on your BVN", body)
        self.assertEqual(body.count("Is this you?"), 1)
        self.assertEqual([button for button, _ in buttons], ["name_yes", "name_no"])
        self.assertTrue(all(len(title) <= 20 for _, title in buttons))

    def test_blocked_recharge_asks_about_the_name(self):
        self.sign_up()
        self.say("airtime")
        self.assertAsked()
        self.assertFalse([text for text in self.sent if "Before you can send money" in text])

    def test_reply_8_asks_about_the_name(self):
        self.sign_up()
        self.say("8")
        self.assertAsked()

    def test_the_end_of_sign_up_asks_about_the_name(self):
        from .release4 import send_signup_welcome

        self.sign_up()
        send_signup_welcome(self.user, MSISDN)
        self.assertAsked()

    def test_matching_names_are_never_asked(self):
        self.bank["name"] = "BELLO SADE AMAKA"
        self.sign_up()
        self.assertTrue(self.user.bvn_verified)
        self.say("8")
        self.say("airtime")
        self.assertEqual([body for body, _ in self.asked if "Is this you?" in body], [])

    def test_a_code_the_bank_never_accepted_is_not_asked(self):
        self.account_arrives()
        WemaProvisioningAttempt.objects.update(status=WemaProvisioningAttempt.FAILED)
        self.asked.clear()
        self.say("8")
        self.assertEqual([body for body, _ in self.asked if "Is this you?" in body], [])

    def test_a_bvn_on_another_zitch_account_is_not_asked(self):
        self.sign_up()
        other, _ = make_user("08030000042", "other@example.test", identity_verified=False)
        User.objects.filter(pk=other.pk).update(bvn_hash=hash_identifier(BVN), bvn_verified=True)
        self.say("8")
        self.assertEqual([body for body, _ in self.asked if "Is this you?" in body], [])

    def test_a_bank_that_does_not_answer_is_not_a_refusal(self):
        self.sign_up()
        self.bank = {"success": False}
        self.say("8")
        self.assertEqual(self.asked, [])
        self.assertIn("8", self.sent[-1])
        self.assertIn("few minutes", self.sent[-1])
        self.bank = {"success": True, "name": self.bank_name}
        self.say("8")
        self.assertAsked()

    # --- answering ------------------------------------------------------------ #
    def test_yes_verifies_the_bvn_and_uses_the_name_on_it(self):
        self.sign_up()
        self.assertIsNotNone(unverified_error(self.user))
        self.say("8")
        self.say("name_yes")
        self.assertTrue(self.user.bvn_verified)
        self.assertEqual((self.user.first_name, self.user.last_name), ("Folasade", "Bello"))
        self.assertIsNone(unverified_error(self.user))
        self.assertEqual(IdentityProof.objects.filter(user=self.user, identity_type="bvn").count(), 1)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, WemaProvisioningAttempt.VERIFIED)
        self.assertFalse(PendingAction.objects.filter(msisdn=MSISDN).exists())
        self.assertIn("verified", self.sent[-1])
        self.assertIn("You can now send money", self.sent[-1])
        row = AuditLog.objects.get(action="kyc.bank_name_confirmed")
        self.assertEqual((row.actor_type, row.actor_id, row.target),
                         ("user", str(self.user.pk), f"user:{self.user.pk}"))
        self.assertEqual((row.before, row.after["name"]), ({"name": "Sade Bello"}, "Folasade Bello"))

    def test_typed_yes_works_and_the_recharge_then_starts(self):
        self.sign_up()
        self.say("airtime")
        self.say("Yes")
        self.assertTrue(self.user.bvn_verified)
        self.assertFalse(router._blocked_from_spending(self.user, MSISDN))

    def test_natural_answers_are_understood(self):
        for text, verified in (("Yes, it’s me", True), ("yes that's me", True), ("Yes please.", True),
                               ("No", False), ("no, it's not me", False), ("Not me!", False),
                               ("yes but the spelling is wrong", False)):
            with self.subTest(text=text):
                pa = PendingAction(user=self.user, msisdn=MSISDN, payload={"bank_name": self.bank_name})
                with patch("wallet.identity.check_bank_name") as check, \
                        patch.object(router, "handle_inbound"), patch.object(router, "_start_kyc"):
                    router._answer_name_check(pa, self.user, MSISDN, text)
                self.assertEqual(check.called, verified)

    def test_a_nin_is_called_a_nin(self):
        WemaProvisioningAttempt.objects.filter(pk=self.attempt.pk).update(identity_type="nin")
        self.sign_up()
        self.say("8")
        self.assertIn("name on your NIN", self.asked[-1][0])
        self.say("name_yes")
        self.assertTrue(self.user.nin_verified)
        self.assertFalse(self.user.bvn_verified)
        self.assertIsNone(unverified_error(self.user))

    def test_a_name_the_bank_writes_surname_first(self):
        self.bank["name"] = "BELLO FOLASADE AMAKA"
        self.sign_up()
        self.say("8")
        self.say("name_yes")
        self.assertEqual((self.user.first_name, self.user.last_name), ("Folasade", "Amaka Bello"))

    def test_yes_does_not_promise_payments_while_the_phone_is_unverified(self):
        self.sign_up()
        self.say("8")
        User.objects.filter(pk=self.user.pk).update(phone_verified=False)
        self.say("name_yes")
        self.assertTrue(self.user.bvn_verified)
        self.assertIn("verified", self.sent[-1])
        self.assertNotIn("You can now send money", self.sent[-1])

    def test_no_keeps_the_block_and_the_typed_name(self):
        self.sign_up()
        self.say("8")
        self.say("name_no")
        self.assertFalse(self.user.bvn_verified)
        self.assertEqual(self.user.get_full_name(), "Sade Bello")
        self.assertIn("support", self.sent[-1].lower())
        self.assertFalse(PendingAction.objects.filter(msisdn=MSISDN).exists())
        self.assertFalse(AuditLog.objects.filter(action="kyc.bank_name_confirmed").exists())

    def test_anything_else_leaves_the_question_and_is_read_as_a_message(self):
        self.sign_up()
        self.say("8")
        with patch.object(router, "_do_support") as support:
            self.say("help")
        support.assert_called_once()
        self.say("8")
        with patch.object(router, "_do_balance") as balance, \
                patch.object(router, "_needs_reauth", return_value=False):
            self.say("balance")
        balance.assert_called_once()
        self.assertFalse(self.user.bvn_verified)

    def test_a_late_tap_asks_again_and_verifies_nothing(self):
        self.sign_up()
        self.say("name_yes")
        self.assertFalse(self.user.bvn_verified)
        self.assertAsked()

    def test_the_question_waits_for_a_customer_who_answers_later(self):
        self.sign_up()
        self.say("8")
        later = timezone.now() + timedelta(hours=3)
        with patch("django.utils.timezone.now", return_value=later):
            self.say("name_yes")
        self.assertTrue(self.user.bvn_verified)

    def test_a_different_name_from_the_one_shown_is_asked_again(self):
        self.sign_up()
        self.say("8")
        self.bank_name = self.bank["name"] = "HALIMA OKORO"
        self.say("name_yes")
        self.assertFalse(self.user.bvn_verified)
        self.assertAsked(times=2)

    def test_a_bvn_taken_while_the_question_was_open_changes_nothing(self):
        self.sign_up()
        self.say("8")
        other, _ = make_user("08030000043", "taken@example.test", identity_verified=False)
        User.objects.filter(pk=other.pk).update(bvn_hash=hash_identifier(BVN), bvn_verified=True)
        self.say("name_yes")
        self.assertFalse(self.user.bvn_verified)
        self.assertEqual(self.user.get_full_name(), "Sade Bello")
        self.assertFalse(AuditLog.objects.filter(action="kyc.bank_name_confirmed").exists())

    def test_a_name_support_already_corrected_needs_no_question(self):
        self.sign_up()
        User.objects.filter(pk=self.user.pk).update(first_name="Folasade")
        self.say("airtime")
        self.assertTrue(self.user.bvn_verified)
        self.assertEqual([body for body, _ in self.asked if "Is this you?" in body], [])
        self.assertFalse([text for text in self.sent if "Before you can send money" in text])

    # --- the account details -------------------------------------------------- #
    def test_the_account_shows_the_confirmed_name(self):
        """A callback without a name leaves the typed one on the account."""
        self.sign_up()
        wallet = get_or_create_wallet(self.user)
        wallet.account_name = "Sade Bello"
        wallet.save(update_fields=["account_name"])
        self.say("8")
        self.say("name_yes")
        self.assertEqual(get_or_create_wallet(self.user).account_name, self.bank_name)

    def test_the_account_ready_message_says_one_step_is_left(self):
        from wallet.notices import _account_ready_text

        self.sign_up()
        self.assertTrue(CustomerNotice.objects.filter(user=self.user).exists())
        self.assertIn("reply *8* to confirm your name", _account_ready_text(self.user))
        self.say("8")
        self.say("name_yes")
        self.assertNotIn("confirm your name", _account_ready_text(self.user))
