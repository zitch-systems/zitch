"""Tier 3 is open again, and the bank's Tier 2 cap is shown and explained
(20 Dec 2026).

A Tier 2 customer was refused a transfer at the bank's own N100,000 daily cap
while the verification card promised N1,000,000. The refusal said "Complete the
next verification step", the card offered "Upgrade to Tier 3", and the tap
answered "not approved ... unavailable": address checks were switched off in
code, and the bank's "address already verified" had been recorded as a refusal.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from accounts.models import User
from accounts.views import bank_says_address_verified, send_tier3_address, tier3_claim_state
from wallet.address_verification import tier3_address_capability
from wallet.models import Wallet
from wallet.services import bank_spend_error
from wallet.tests import make_user

ALREADY = {"success": False, "message": "Customer's Address has already been verified",
           "raw": {"status": False, "statusCode": "BadRequest"}}


class CapabilityTests(TestCase):
    def test_open_while_the_bank_address_service_is_live(self):
        with patch("utility.wema.address_verify_live", return_value=True):
            self.assertIs(tier3_address_capability()["tier3_address_available"], True)

    def test_closed_while_it_is_not(self):
        with patch("utility.wema.address_verify_live", return_value=False):
            cap = tier3_address_capability()
        self.assertIs(cap["tier3_address_available"], False)
        self.assertIn("temporarily unavailable", cap["tier3_address_unavailable_reason"])


class AlreadyVerifiedTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08031110071", "t3a@zitch.app", tier=2)
        User.objects.filter(pk=self.user.pk).update(
            address="12 Allen Avenue, Ikeja, Lagos", tier3_review="rejected",
            tier3_review_at=timezone.now() - timedelta(days=1))
        Wallet.objects.filter(user=self.user).update(account_number="0155500071", bank_tier=2)
        self.user.refresh_from_db()

    def send(self, status_tier):
        with patch("utility.wema.upgrade_tier3", return_value=ALREADY), \
             patch("utility.wema.get_kyc_status",
                   return_value={"success": True, "tier": status_tier}):
            return send_tier3_address(self.user, "12", "Allen Avenue", "Lagos", "Ikeja")

    def test_the_bank_message_is_recognised(self):
        self.assertTrue(bank_says_address_verified(ALREADY))
        self.assertFalse(bank_says_address_verified({"message": "Invalid address"}))
        self.assertFalse(bank_says_address_verified(None))

    def test_already_verified_with_tier_3_on_the_bank_is_ready(self):
        sent, state, _address = self.send("Tier 3")
        self.assertTrue(sent)
        self.assertEqual(state, "ready")
        self.user.refresh_from_db()
        self.assertTrue(self.user.address_verified)
        self.assertEqual(self.user.tier3_review, "")
        self.assertEqual(Wallet.objects.get(user=self.user).bank_tier, 3)

    def test_already_verified_before_the_bank_shows_tier_3_is_processing_not_refused(self):
        _sent, state, _address = self.send("Tier 2")
        self.assertEqual(state, "processing")
        self.user.refresh_from_db()
        self.assertFalse(self.user.address_verified)
        self.assertEqual(self.user.tier3_review, "bank_ok")
        self.assertTrue(self.user.address_verification_pending)
        self.assertEqual(tier3_claim_state(self.user), "processing")

    def test_a_real_refusal_is_still_a_refusal(self):
        with patch("utility.wema.upgrade_tier3",
                   return_value={"success": False, "message": "Address mismatch"}):
            _sent, state, _address = send_tier3_address(
                self.user, "12", "Allen Avenue", "Lagos", "Ikeja")
        self.assertEqual(state, "not_confirmed")

    def test_a_refused_resend_leaves_the_corrected_address_free_to_go(self):
        """An unanswered send left the request marked as waiting; a refusal of the
        next one kept that mark, and it blocked the corrected address for days."""
        long_ago = timezone.now() - timedelta(days=9)
        User.objects.filter(pk=self.user.pk).update(
            address_verification_pending=True, address_verification_requested_at=long_ago,
            tier3_review="pending", tier3_review_at=long_ago)
        with patch("utility.wema.upgrade_tier3",
                   return_value={"success": False, "message": "Address mismatch"}):
            send_tier3_address(self.user, "12", "Allen Avenue", "Lagos", "Ikeja")
        self.user.refresh_from_db()
        self.assertFalse(self.user.address_verification_pending)
        with patch("utility.wema.upgrade_tier3", return_value={"success": True}) as bank:
            _sent, state, _address = send_tier3_address(
                self.user, "14", "Allen Avenue", "Lagos", "Ikeja")
        bank.assert_called_once()
        self.assertEqual(state, "processing")


class ShownLimitTests(TestCase):
    def test_tier_2_with_a_bank_account_shows_the_updated_daily_limit(self):
        self.assertEqual(User.shown_daily_transfer_limit(2), Decimal("100000"))
        self.assertEqual(User.shown_daily_transfer_limit(1), Decimal("30000"))
        self.assertEqual(User.shown_daily_transfer_limit(3), Decimal("5000000"))

    def test_without_a_bank_account_ours_stands(self):
        self.assertEqual(User.shown_daily_transfer_limit(2, banked=False), Decimal("1000000"))

    def test_the_whatsapp_card_shows_the_real_tier_2_limit(self):
        from whatsapp.router import _tier_ladder_lines

        user, _ = make_user("08031110072", "t3c@zitch.app", tier=2)
        Wallet.objects.filter(user=user).update(account_number="0155500072", bank_tier=2)
        lines = _tier_ladder_lines(user)
        self.assertIn("100,000", lines)
        self.assertNotIn("1,000,000", lines)


class CapMessageTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08031110073", "t3m@zitch.app", tier=2)
        User.objects.filter(pk=self.user.pk).update(address="12 Allen Avenue, Ikeja, Lagos")
        Wallet.objects.filter(user=self.user).update(account_number="0155500073", bank_tier=2)
        self.user.refresh_from_db()

    def test_tier2_limit_message_is_concise(self):
        self.assertEqual(bank_spend_error(self.user, Decimal("100001")), "Limit exceeded.")

    def test_pending_address_does_not_change_the_limit_message(self):
        User.objects.filter(pk=self.user.pk).update(
            address_verification_pending=True, tier3_review="pending",
            tier3_review_at=timezone.now())
        self.user.refresh_from_db()
        self.assertEqual(bank_spend_error(self.user, Decimal("100001")), "Limit exceeded.")

    def test_whatsapp_sends_only_the_limit_message(self):
        from whatsapp.router import _limit_reply

        with patch("whatsapp.router.reply") as reply:
            _limit_reply("2348031110073", self.user, "Limit exceeded.")
        reply.assert_called_once_with("2348031110073", "Limit exceeded.")

    def test_address_passed_but_bank_tier_lags_is_not_called_an_address_check(self):
        User.objects.filter(pk=self.user.pk).update(
            address_verification_pending=True, tier3_review="bank_ok",
            tier3_review_at=timezone.now())
        self.user.refresh_from_db()
        msg = bank_spend_error(self.user, Decimal("100001"))
        # Every limit refusal is the same short line (#892, #893); what must not
        # come back is calling this an address check.
        self.assertEqual(msg, "Limit exceeded.")


class ChatTapTests(TestCase):
    MSISDN = "2348031110074"

    def setUp(self):
        self.user, _ = make_user("08031110074", "t3t@zitch.app", tier=2)
        User.objects.filter(pk=self.user.pk).update(
            address="12 Allen Avenue, Ikeja, Lagos", tier3_review="rejected",
            tier3_review_at=timezone.now() - timedelta(hours=9))
        Wallet.objects.filter(user=self.user).update(account_number="0155500074", bank_tier=2)
        self.user.refresh_from_db()

    def tap(self, result):
        from whatsapp.router import _send_tier3_from_chat

        with patch("accounts.views.send_tier3_address", return_value=result) as sent, \
             patch("whatsapp.router.reply") as reply, \
             patch("whatsapp.verification_web.send_address_page") as page:
            _send_tier3_from_chat(self.user, self.MSISDN)
        return sent, reply, page

    def test_an_old_refusal_resends_the_sign_up_address_instead_of_asking(self):
        sent, reply, page = self.tap((True, "processing", ""))
        sent.assert_called_once()
        _user, house, street, state, lga = sent.call_args.args
        self.assertEqual((house, street, lga, state), ("12", "Allen Avenue", "Ikeja", "Lagos"))
        page.assert_not_called()
        self.assertIn("pending", reply.call_args.args[1])

    def test_a_refusal_moments_ago_is_not_resent(self):
        User.objects.filter(pk=self.user.pk).update(tier3_review_at=timezone.now())
        self.user.refresh_from_db()
        sent, _reply, page = self.tap((True, "processing", ""))
        sent.assert_not_called()
        page.assert_called_once()

    def test_the_bank_already_verified_applies_tier_3_on_the_tap(self):
        with patch("accounts.views.apply_confirmed_tier", return_value=3):
            sent, reply, _page = self.tap((True, "ready", ""))
        sent.assert_called_once()
        self.assertIn("Tier 3 verification complete", reply.call_args.args[1])

    def test_tap_refreshes_bank_status_and_applies_the_new_tier(self):
        from django.core.cache import cache
        from whatsapp.router import _send_tier3_from_chat

        cache.clear()
        wallet = Wallet.objects.get(user=self.user)
        User.objects.filter(pk=self.user.pk).update(
            address_verification_pending=True, tier3_review="bank_ok",
            tier3_review_at=timezone.now(),
            address_verification_account_number=wallet.account_number,
            phone_verified=True, bvn_verified=True, face_verified=True)
        self.user.refresh_from_db()
        with patch("utility.wema.get_kyc_status", return_value={"success": True, "tier": "Tier 3"}), \
             patch("whatsapp.router.reply") as reply:
            _send_tier3_from_chat(self.user, self.MSISDN)
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier, 3)
        self.assertIn("Tier 3 verification complete", reply.call_args.args[1])

    def test_tap_explains_bank_tier_is_still_pending(self):
        from django.core.cache import cache
        from whatsapp.router import _send_tier3_from_chat

        cache.clear()
        User.objects.filter(pk=self.user.pk).update(
            address_verification_pending=True, tier3_review="bank_ok",
            tier3_review_at=timezone.now())
        self.user.refresh_from_db()
        with patch("utility.wema.get_kyc_status", return_value={"success": True, "tier": "Tier 2"}), \
             patch("whatsapp.router.reply") as reply:
            _send_tier3_from_chat(self.user, self.MSISDN)
        self.assertIn("address is verified", reply.call_args.args[1])
        self.assertIn("not yet confirmed", reply.call_args.args[1])
