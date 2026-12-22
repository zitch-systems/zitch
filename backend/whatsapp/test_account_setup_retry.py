"""Account setup after a try that was not finished.

22 Dec 2026, one customer in one evening: they answered "1" (BVN) after the
five-minute question had expired, so "1" was read as menu option 1 and they were
asked for their PIN and shown a ₦0.00 balance, twice. Upgrade to Tier 2 told them
to reply 6. They requested an SMS code and did not enter it in time, and from then
on 6 offered only the bank's face check, which was failing.
"""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import IdentityProof, User, hash_identifier
from wallet.models import WemaFaceSession, WemaProvisioningAttempt
from wallet.partnership import first_partnership_setup
from wallet.services import get_or_create_wallet

from . import router
from .models import ConversationState, PendingAction, WhatsAppLink
from .test_face_kyc import FACE_ON, MSISDN, VERIFIED_BVN, _user


@override_settings(WEMA=FACE_ON, BANK_ACCOUNT_PROVIDER="partnership",
                   WEMA_PARTNERSHIP_MODE="active", WA_REAUTH_IDLE_MINUTES=15)
class SetupTestCase(TestCase):
    """A customer whose BVN was verified before Wema and who has no account yet."""

    def setUp(self):
        cache.clear()
        self.user = _user()
        self.user.nin_verified = False
        self.user.save(update_fields=["nin_verified"])
        self.user.set_transaction_pin("123456")
        self.user.save()
        IdentityProof.objects.create(
            user=self.user, identity_type="bvn", identity_hash=self.user.bvn_hash,
            source=IdentityProof.IDENTITY_PROVIDER_OTP,
            provider_reference="before-wema", verified_name="Ada Eze")
        ConversationState.objects.create(
            msisdn=MSISDN, last_verified=timezone.now() - timedelta(hours=3))
        self.enterContext(patch.object(
            router.wallet_views, "_wema_funding_enabled", return_value=True))
        self.reply = self.enterContext(patch.object(router, "reply"))
        self.unlock = self.enterContext(patch.object(router, "_send_unlock"))
        self.readback = self.enterContext(patch.object(
            router, "attach_existing_bank_account", return_value=(None, "not found")))

    def said(self):
        return "\n".join(str(call.args[1]) for call in self.reply.call_args_list)

    def action(self):
        return PendingAction.objects.filter(msisdn=MSISDN).order_by("-created").first()

    def expire(self, minutes):
        PendingAction.objects.filter(msisdn=MSISDN).update(
            expires_at=timezone.now() - timedelta(minutes=minutes))


class LateAnswerTests(SetupTestCase):
    def ask(self):
        router._start_add_account(self.user, MSISDN)
        self.assertEqual(self.action().state, "id_type")
        self.reply.reset_mock()

    def test_a_late_1_still_answers_the_bvn_or_nin_question(self):
        self.ask()
        self.expire(28)
        router.handle_inbound(MSISDN, "1")
        self.unlock.assert_not_called()
        self.assertEqual(self.action().state, "verification_method")
        self.assertEqual(self.action().payload["id_type"], "bvn")
        self.assertGreater(self.action().expires_at, timezone.now())
        self.assertIn("How should our partner bank verify your BVN", self.said())
        self.assertNotIn("expired", self.said())

    def test_a_late_typed_nin_is_kept_too(self):
        self.ask()
        self.expire(10)
        router.handle_inbound(MSISDN, "NIN")
        self.assertEqual(self.action().payload["id_type"], "nin")

    def test_a_late_choice_between_sms_and_face_is_kept(self):
        self.ask()
        router.handle_inbound(MSISDN, "1")
        self.expire(12)
        with patch.object(router, "_send_identity_flow", return_value=True) as form:
            router.handle_inbound(MSISDN, "1")
        form.assert_called_once()
        self.unlock.assert_not_called()
        self.assertEqual(self.action().payload["verification_method"], "sms")

    def test_a_late_reply_that_is_not_an_answer_is_still_the_menu(self):
        self.ask()
        self.expire(10)
        with patch.object(router, "_start_kyc") as verify:
            router.handle_inbound(MSISDN, "8")
        self.assertIn("session expired", self.said())
        verify.assert_called_once()

    def test_after_an_hour_1_is_the_menu_again(self):
        self.ask()
        self.expire(61)
        router.handle_inbound(MSISDN, "1")
        self.unlock.assert_called_once()
        self.assertIsNone(self.action())

    def test_1_after_something_newer_was_started_is_not_the_setup_answer(self):
        self.ask()
        PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="airtime", state="amount",
            payload={}, expires_at=timezone.now())
        self.expire(10)
        router.handle_inbound(MSISDN, "1")
        self.unlock.assert_called_once()

    def test_1_is_the_balance_once_the_account_has_arrived(self):
        """The message with the number ends "reply 1 to see your balance"."""
        self.ask()
        self.expire(10)
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0100000456"
        wallet.save(update_fields=["account_number"])
        router.handle_inbound(MSISDN, "1")
        self.unlock.assert_called_once_with(self.user, MSISDN, "1")
        self.assertNotIn("expired", self.said())

    def test_a_question_is_answered_once_even_when_setup_is_switched_off(self):
        """Otherwise every "1" for an hour would be about the account, not the menu."""
        self.ask()
        self.expire(10)
        with patch.object(router.wallet_views, "_wema_funding_enabled", return_value=False):
            router.handle_inbound(MSISDN, "1")
            self.assertIn("isn't available right now", self.said())
            self.unlock.assert_not_called()
            router.handle_inbound(MSISDN, "1")
        self.unlock.assert_called_once_with(self.user, MSISDN, "1")

    def test_another_customers_question_is_never_answered(self):
        """The number was re-linked: the open question belongs to someone else."""
        self.ask()
        self.expire(10)
        other = User.objects.create(username="f2", phone="08010000010", transaction_pin="set")
        WhatsAppLink.objects.filter(wa_msisdn=MSISDN).update(user=other)
        router.handle_inbound(MSISDN, "1")
        self.unlock.assert_called_once_with(other, MSISDN, "1")
        self.assertIsNone(self.action())


class Tier2BeforeAnAccountTests(SetupTestCase):
    def test_upgrade_to_tier_2_starts_the_account_it_needs(self):
        with patch("wallet.views.refresh_tier2_face"), \
                patch("wallet.views.tier2_face_available", return_value=True):
            router.handle_inbound(MSISDN, "tier2")
        self.assertEqual(self.action().state, "id_type")
        self.assertIn("Tier 2 upgrades your Zitch account", self.said())
        self.assertIn("1️⃣  BVN", self.said())
        self.assertNotIn("Reply 6", self.said())


class BalanceBeforeAnAccountTests(SetupTestCase):
    def test_the_balance_says_what_is_missing_not_that_bills_are_down(self):
        router._do_balance(self.user, MSISDN)
        self.assertIn("₦0.00", self.said())
        self.assertNotIn("Bill payments are currently unavailable", self.said())
        self.assertIn("Reply *6*", self.said())


class RestartAfterAnUnfinishedTryTests(SetupTestCase):
    def attempt(self, **values):
        return WemaProvisioningAttempt.objects.create(**{
            "user": self.user, "tracking_id": "code-never-entered", "identity_type": "bvn",
            "identity_hash": self.user.bvn_hash, "identity_last4": VERIFIED_BVN[-4:],
            "expires_at": timezone.now() - timedelta(minutes=3), **values})

    def face(self, **values):
        return WemaFaceSession.objects.create(**{
            "user": self.user, "state": "failed-try", "identity_type": "bvn",
            "identity_hash": self.user.bvn_hash, "status": WemaFaceSession.FAILED,
            "expires_at": timezone.now() + timedelta(minutes=10), **values})

    def test_6_offers_sms_again_after_a_code_that_was_never_entered(self):
        self.attempt()
        router.handle_inbound(MSISDN, "6")
        self.readback.assert_called_once()        # the bank is asked first
        self.assertEqual(self.action().state, "id_type")
        router.handle_inbound(MSISDN, "1")
        self.assertIn("*1* SMS OTP", self.said())
        self.assertIn("*2* Face verification", self.said())

    def test_6_offers_sms_again_after_a_failed_face_check(self):
        self.attempt()
        self.face()
        router.handle_inbound(MSISDN, "6")
        self.assertEqual(self.action().state, "id_type")
        with patch.object(router, "_send_identity_flow", return_value=True):
            router.handle_inbound(MSISDN, "1")
            router.handle_inbound(MSISDN, "1")
        with patch("utility.wema.create_wallet_request", return_value={
                "success": True, "tracking_id": "second-code"}) as code, \
                patch.object(router, "_send_identity_face_option") as face:
            outcome = router._account_submit_identity(
                self.action(), self.user, MSISDN, VERIFIED_BVN, in_flow=True)
        face.assert_not_called()
        self.assertEqual(outcome, "otp")
        code.assert_called_once()

    def test_an_account_the_bank_already_opened_is_attached_not_asked_for_again(self):
        self.attempt()
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0100000456"
        self.readback.return_value = (wallet, "found")
        with patch.object(router, "_send_account_details") as details:
            router.handle_inbound(MSISDN, "6")
        details.assert_called_once()
        self.assertIsNone(self.action())

    def test_a_code_the_bank_accepted_is_never_started_over(self):
        for status in (WemaProvisioningAttempt.PENDING, WemaProvisioningAttempt.VERIFIED):
            with self.subTest(status=status):
                row = self.attempt(status=status, otp_verified_at=timezone.now())
                self.assertFalse(first_partnership_setup(self.user))
                row.delete()

    def test_a_code_still_waiting_is_resumed_not_replaced(self):
        self.attempt(expires_at=timezone.now() + timedelta(minutes=5))
        self.assertFalse(first_partnership_setup(self.user))

    def test_a_face_check_the_bank_acted_on_is_never_started_over(self):
        for values in ({"status": WemaFaceSession.VERIFIED},
                       {"account_state": "rejected"},
                       {"account_failure_category": "existing_customer"},
                       {"is_account_recovery": True}):
            with self.subTest(values=values):
                row = self.face(**values)
                self.assertFalse(first_partnership_setup(self.user))
                row.delete()

    def test_the_same_bvn_is_still_required(self):
        self.attempt()
        pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="add_account", state="bvn",
            payload={"id_type": "bvn", "verification_method": "sms"},
            expires_at=router._flow_deadline("bvn"))
        with patch("utility.wema.create_wallet_request") as code:
            outcome = router._account_submit_identity(pa, self.user, MSISDN, "33333333333")
        self.assertEqual(outcome, "fail")
        code.assert_not_called()
        self.assertNotEqual(hash_identifier("33333333333"), self.user.bvn_hash)
