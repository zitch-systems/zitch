"""28 Dec 2026: while the bank has not answered, the chat says Tier 2
verification is ongoing, however long it takes.

After 24 hours it said "Not approved" on the reply 8 card and asked for the BVN,
NIN and face check again. Now sending them again is offered only to someone who
taps Upgrade to Tier 2 after a day, and every tap asks the bank first.
"""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User, hash_identifier
from accounts.views import tier2_claim_state
from wallet import views
from wallet.models import Wallet
from wallet.tests import make_user

from . import router
from .models import PendingAction, WhatsAppLink
from .money_questions import limits_text

BVN, PHONE, MSISDN = "22222222222", "08030000772", "2348030000772"
ONGOING = ("⏳ *Tier 2 verification is ongoing.*\n\n"
           "There's nothing you need to do. Your account works as normal.")
LONGER = ("⏳ *Tier 2 verification is ongoing.*\n\n"
          "There's nothing you need to do. If you prefer, you can send your details again.")
AGAIN = [("tier2 again", "Send again")]


@override_settings(PAYMENT_PROVIDER="wema")
class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.user, _token = make_user(PHONE, "ongoing@example.test", identity_verified=False)
        User.objects.filter(pk=self.user.pk).update(
            bvn_verified=True, bvn_hash=hash_identifier(BVN), bvn_last4=BVN[-4:], tier=1)
        Wallet.objects.filter(user=self.user).update(
            account_number="0123456789", account_name="ADA EZE", bank_name="Wema Bank")
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN,
                                    status=WhatsAppLink.ACTIVE, linked_at=timezone.now())
        self.reply = self.enterContext(patch.object(router, "reply"))
        self.buttons = self.enterContext(patch.object(router, "reply_buttons"))
        self.cta = self.enterContext(patch.object(router, "send_cta_url", return_value={"success": True}))
        self.enterContext(patch("wallet.views.tier2_face_available", return_value=True))
        self.bank = self.enterContext(patch.object(
            views.wema_provider, "get_kyc_status",
            return_value={"success": True, "tier": "Tier 1", "name": "ADA EZE"}))
        self.user.refresh_from_db()

    def review(self, state, **ago):
        User.objects.filter(pk=self.user.pk).update(
            tier2_review=state, tier2_review_at=timezone.now() - timedelta(**ago) if ago else None)
        self.user.refresh_from_db()

    def say(self, text):
        for sent in (self.reply, self.buttons, self.cta, self.bank):
            sent.reset_mock()
        cache.delete(f"wema_tier2_readback:{self.user.pk}")
        router.handle_inbound(MSISDN, text)
        self.user.refresh_from_db()


class UpgradeTapTests(_Base):
    def test_within_a_day_it_only_says_ongoing(self):
        self.review("pending", hours=3)
        self.say("tier2")
        self.reply.assert_called_once_with(MSISDN, ONGOING)
        self.buttons.assert_not_called()
        self.cta.assert_not_called()
        self.bank.assert_called_once()

    def test_after_a_day_it_offers_to_send_again(self):
        for days in (1.1, 3, 6.9):
            with self.subTest(days=days):
                self.review("pending", days=days)
                self.say("tier2")
                self.buttons.assert_called_once_with(MSISDN, LONGER, AGAIN)
                self.reply.assert_not_called()
                self.cta.assert_not_called()

    def test_the_same_from_the_reply_8_card(self):
        self.review("pending", days=2)
        self.say("8")
        self.assertEqual(self.buttons.call_args.args[2][0], ("tier2", "Upgrade to Tier 2"))
        self.assertTrue(PendingAction.objects.filter(state=router.KYC_UPGRADE_STATE).exists())
        self.say("tier2")
        self.buttons.assert_called_once_with(MSISDN, LONGER, AGAIN)

    def test_after_a_week_the_page_opens(self):
        self.review("pending", days=8)
        self.say("tier2")
        self.cta.assert_called_once()
        self.assertEqual(self.cta.call_args.kwargs["cta"], "Verify face")

    def test_a_refusal_opens_the_page(self):
        self.review("rejected", hours=1)
        self.say("tier2")
        self.cta.assert_called_once()

    def test_the_bank_is_asked_first_and_its_yes_applies(self):
        for text, ago in (("tier2", {"hours": 3}), ("tier2", {"days": 3}), ("tier2 again", {"days": 3}),
                          ("tier2 again", {"days": 30})):
            with self.subTest(text=text, ago=ago):
                User.objects.filter(pk=self.user.pk).update(tier=1, face_verified=False)
                self.review("pending", **ago)
                self.bank.return_value = {"success": True, "tier": "Tier 2", "name": "ADA EZE"}
                self.say(text)
                self.reply.assert_called_once()
                self.assertIn("You're now Tier 2", self.reply.call_args.args[1])
                self.assertEqual(self.user.tier, 2)
                self.cta.assert_not_called()

    def test_quick_taps_do_not_each_ask_the_bank(self):
        self.review("pending", days=2)
        self.say("tier2")
        self.bank.assert_called_once()
        router.handle_inbound(MSISDN, "tier2")
        self.bank.assert_called_once()

    def test_a_tap_starts_no_new_wait(self):
        """One tap made the check look a day younger, and the follow-up stopped."""
        self.review("pending", days=2)
        self.say("tier2")
        self.assertFalse(views.tier2_face_pending(self.user))


class SendAgainTests(_Base):
    def test_it_opens_the_page_for_a_check_older_than_a_day(self):
        self.review("pending", days=2)
        self.say("tier2 again")
        self.bank.assert_called_once()
        self.cta.assert_called_once()
        self.buttons.assert_not_called()

    def test_it_works_on_the_reply_8_card_too(self):
        self.review("pending", days=2)
        self.say("8")
        self.say("tier2 again")
        self.cta.assert_called_once()

    def test_an_old_button_never_sends_a_second_one_beside_a_fresh_one(self):
        self.review("pending", hours=2)
        self.say("tier2 again")
        self.reply.assert_called_once_with(MSISDN, ONGOING)
        self.cta.assert_not_called()

    def test_it_opens_the_page_after_a_refusal(self):
        self.review("rejected", hours=2)
        self.say("tier2 again")
        self.cta.assert_called_once()

    def test_an_old_button_on_a_tier_2_account_opens_nothing(self):
        User.objects.filter(pk=self.user.pk).update(tier=2, face_verified=True)
        self.review("")
        self.say("tier2 again")
        self.cta.assert_not_called()

    def test_without_a_verified_identity_tier_1_comes_first(self):
        User.objects.filter(pk=self.user.pk).update(bvn_verified=False)
        self.review("pending", days=2)
        with patch.object(router, "_start_kyc") as start:
            self.say("tier2 again")
        start.assert_called_once()
        self.cta.assert_not_called()


class CardTests(_Base):
    def card(self):
        self.say("8")
        return self.buttons.call_args.args[1]

    def test_silence_is_never_shown_as_not_approved(self):
        for days in (0.1, 1.5, 6.9, 9):
            with self.subTest(days=days):
                self.review("pending", days=days)
                card = self.card()
                self.assertIn("⏳ Tier 2 · BVN, NIN and face check\n      _Verification ongoing · up to", card)
                self.assertNotIn("Not approved", card)

    def test_nothing_is_asked_for_while_it_is_ongoing(self):
        self.review("pending", days=2)
        card = self.card()
        self.assertNotIn("Enter your BVN", card)
        self.assertIn("There's nothing you need to do", card)

    def test_it_is_asked_for_when_it_is_needed(self):
        for state, ago in (("", {}), ("rejected", {"hours": 1})):
            with self.subTest(state=state):
                self.review(state, **ago)
                self.assertIn("Enter your BVN and NIN and take a quick selfie", self.card())

    def test_a_refusal_still_says_not_approved(self):
        self.review("rejected", hours=1)
        self.assertIn("❌ Tier 2 · BVN, NIN and face check\n      _Not approved", self.card())

    def test_the_app_still_offers_it_again_after_a_day(self):
        self.review("pending", days=2)
        self.assertEqual(tier2_claim_state(self.user), "not_confirmed")


class HowLongTests(_Base):
    def test_within_a_day(self):
        self.review("pending", hours=3)
        text = limits_text(self.user, "timing")
        self.assertIn("Your Tier 2 verification is ongoing.", text)
        self.assertIn("up to 24 hours", text)

    def test_after_a_day_it_does_not_promise_24_hours(self):
        self.review("pending", days=2)
        text = limits_text(self.user, "timing")
        self.assertIn("Your Tier 2 verification is ongoing. It is taking longer than usual.", text)
        self.assertNotIn("24 hours", text)
        self.assertIn("Tier 3 (home address): it can take up to 5 days", text)

    def test_nothing_sent_or_refused(self):
        for state, ago in (("", {}), ("rejected", {"hours": 1})):
            with self.subTest(state=state):
                self.review(state, **ago)
                text = limits_text(self.user, "timing")
                self.assertNotIn("ongoing", text)
                self.assertIn("up to 24 hours", text)

    def test_what_an_upgrade_needs_while_it_is_ongoing(self):
        """Neither answer asks for a BVN, NIN and selfie the bank already has."""
        for topic in ("upgrade", "limit"):
            with self.subTest(topic=topic):
                self.review("")
                self.assertIn("your BVN, your NIN and a quick selfie", limits_text(self.user, topic))
                self.review("pending", days=2)
                text = limits_text(self.user, topic)
                self.assertNotIn("selfie", text)
                self.assertNotIn("to upgrade", text)
                self.assertIn("Verification is ongoing", text)
