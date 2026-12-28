""""Like which time??" and "Can I use the bank now?", answered from where the account
really stands (28 Dec 2026).

Both went to the model, which cannot see the account. Nobody still signing up hears of
Tier 2, and nobody is told "yes" when a payment would be refused.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.hashers import make_password
from django.utils import timezone

from accounts.models import User
from wallet.models import Transaction, Wallet, WemaProvisioningAttempt

from . import router, signup_web
from .flows import FLOW_FORM_STATE, FLOW_PIN_STATE
from .models import ConversationState, PendingAction, SystemSetting, WaMessageLog
from .test_flows import MSISDN
from .test_short_messages import ShortMessageCase
from .test_signup_web import MSISDN as SIGNING_UP, _LinkBase
from .test_tier2_ongoing import MSISDN as TIER2_NUMBER, ONGOING, _Base as Tier2Base

WHEN = ("Like which time??", "when?", "How long again?", "any update", "e never ready")
READY = ("Can I use the bank now?", "Can I use the bank now for transactions or something else??",
         "is my account ready", "can I transfer now", "Can I transact now?")
CREATING = ("⏳ *Your account number is still being created.*\n\nWe'll message you here as soon as "
            "it's ready. You don't need to do anything.")
NOT_YET = ("⏳ *Not yet.* Your account number is still being created. We'll message you here as "
           "soon as it's ready.")


class StatusCase(ShortMessageCase):

    def creating(self):
        """The bank took the code and has not issued the number yet."""
        Wallet.objects.filter(user=self.user).update(account_number="")
        WemaProvisioningAttempt.objects.create(
            user=self.user, tracking_id="T-9", identity_type="bvn", identity_hash="h" * 64,
            identity_last4="1234", otp_verified_at=timezone.now(),
            expires_at=timezone.now() + timedelta(minutes=10))

    def transfer(self, **over):
        Transaction.objects.create(**{
            "user": self.user, "service": "Transfer to BOLA ADE", "amount": Decimal("2000"),
            "direction": Transaction.OUT, "transaction_status": Transaction.PENDING,
            "reference": "TRF-1", **over})


class WhenTests(StatusCase):

    def test_the_account_number_is_still_being_created(self):
        self.creating()
        for text in WHEN:
            with self.subTest(text=text):
                self.assertEqual(self.say(text), CREATING)

    def test_a_transfer_that_is_still_processing(self):
        self.transfer()
        self.assertEqual(self.say("how long?"),
                         "⏳ Your ₦2,000.00 transfer to BOLA ADE is still processing. We'll message "
                         "you here once it's confirmed.")

    def test_the_transfer_is_not_described_to_whoever_picks_up_the_phone(self):
        self.transfer()
        convo = ConversationState.for_msisdn(MSISDN)
        convo.last_verified = timezone.now() - timedelta(days=30)
        convo.save()
        with self.settings(WA_REAUTH_IDLE_MINUTES=60):
            out = self.say("how long?")
        self.assertEqual(out, "⏳ Your last transfer is still processing. We'll message you here "
                              "once it's confirmed.")

    def test_a_finished_transfer_is_not_pending(self):
        self.transfer(transaction_status=Transaction.SUCCESS)
        self.assertNotIn("still processing", self.say("how long?"))

    def test_with_nothing_pending_it_goes_on_to_the_model(self):
        SystemSetting.objects.create(key="ai_enabled_global", value="1")
        router.WhatsAppLink.objects.filter(user=self.user).update(ai_enabled=True)
        asked = {"name": "clarify", "input": {"reason": "Which payment do you mean?"}}
        with patch("whatsapp.ai.llm_available", return_value=True), \
                patch("whatsapp.llm.call_tools", return_value=asked) as model:
            out = self.say("Like which time??")
        model.assert_called_once()
        self.assertIn("Which payment do you mean?", out)

    def test_an_answer_to_the_assistants_question_is_left_to_the_assistant(self):
        self.creating()
        self.open("clarify", "answer", {"text": "statement", "question": "What period do you need?",
                                        "rounds": 1})
        self.assertNotIn("being created", self.say("when?"))

    def test_under_a_card_it_is_the_payment_that_is_waiting(self):
        # "can I transfer now" is asking for this payment, and gets its card again.
        for text in (*WHEN, *(t for t in READY if "transfer now" not in t), "how far"):
            with self.subTest(text=text):
                pa = self.open()
                self.assertEqual(self.say(text), router._CARD_WAITING)
                self.assertTrue(self.is_open(pa))

    def test_under_a_card_whose_pin_passed_the_payment_is_going_through(self):
        pa = self.open()
        PendingAction.objects.filter(pk=pa.pk).update(state=router.EXECUTING_STATE)
        with patch.object(router, "_current_action", return_value=pa):
            self.assertEqual(self.say("when?"), router.PAYMENT_GOING_THROUGH)

    def test_beside_the_send_money_form_the_form_stays_open(self):
        self.transfer()
        pa = self.open("transfer", FLOW_FORM_STATE, {"pin_attempts": 0})
        self.assertIn("still processing", self.say("how long?"))
        self.assertIn("Yes, your account is ready", self.say("Can I use the bank now?"))
        self.assertTrue(self.is_open(pa))
        self.assertNotIn("typed", PendingAction.objects.get(pk=pa.pk).payload)


class ReadyTests(StatusCase):

    def test_a_ready_account_is_told_what_it_can_do_and_its_limit(self):
        for text in READY:
            with self.subTest(text=text):
                out = self.say(text)
                self.assertTrue(out.startswith("✅ *Yes, your account is ready.*\n\n"))
                self.assertIn("You can receive money, send money", out)
                self.assertRegex(out, r"Your limit is ₦[\d,]+ a day\.")
                self.assertTrue(out.endswith("Reply *2* to send money or *7* for your account details."))
                self.assertNotIn("50,000.00", out)          # the balance stays private

    def test_a_number_still_being_created(self):
        self.creating()
        self.assertEqual(self.say("can i use the bank now"), NOT_YET)

    def test_no_number_and_nothing_started_starts_the_setup(self):
        # "We'll message you" would leave them waiting for something nobody began.
        Wallet.objects.filter(user=self.user).update(account_number="")
        with patch.object(router, "_start_add_account") as setup:
            self.say("is my account ready")
        setup.assert_called_once_with(self.user, MSISDN)

    def test_identity_missing_can_only_receive(self):
        User.objects.filter(pk=self.user.pk).update(bvn_verified=False, nin_verified=False)
        with patch.object(router, "reply_buttons") as buttons:
            self.say("can I transfer now")
        buttons.assert_called_once_with(
            MSISDN, "✅ You can receive money now.\n\nTo send money, verify your identity first.",
            [("verify identity", "Verify identity")])

    def test_no_pin_yet(self):
        User.objects.filter(pk=self.user.pk).update(transaction_pin="")
        with patch.object(router, "reply_buttons") as buttons:
            self.say("can I transfer now")
        buttons.assert_called_once_with(
            MSISDN, "✅ You can receive money now.\n\nTo send money, set your PIN first.",
            [("reset pin", "Set PIN")])

    def test_a_verified_customer_on_hold_is_told_the_real_reason(self):
        with patch.object(router, "bank_spend_error", return_value="Transfers are paused for review."):
            out = self.say("can I transact now?")
        self.assertIn("Transfers are paused for review.", out)
        self.assertNotIn("verify your identity", out)
        self.assertNotIn("Yes", out)

    def test_a_locked_pin_is_not_a_yes(self):
        User.objects.filter(pk=self.user.pk).update(
            pin_locked_until=timezone.now() + timedelta(hours=23), pin_lockout_strikes=2)
        for text in READY:
            with self.subTest(text=text):
                out = self.say(text)
                self.assertTrue(out.startswith(
                    "✅ You can receive money now.\n\nTransaction PIN locked after too many wrong "
                    "attempts. Try again in about 23 hours. You can reset your PIN instead"), out)
                self.assertNotIn("Yes", out)
        User.objects.filter(pk=self.user.pk).update(pin_locked_until=timezone.now() - timedelta(minutes=1))
        self.assertIn("Yes, your account is ready", self.say(READY[0]))

    def test_an_own_limit_of_nothing_is_not_a_yes(self):
        User.objects.filter(pk=self.user.pk).update(self_txn_limit=0)
        for text in READY:
            with self.subTest(text=text):
                self.assertEqual(self.say(text), "✅ You can receive money now.\n\nYou've set your own limit "
                                                 "to ₦0, so payments are off. Our support team can help you "
                                                 "change it.")
        User.objects.filter(pk=self.user.pk).update(self_txn_limit=5000)
        self.assertIn("Yes, your account is ready", self.say(READY[0]))

    def test_an_account_under_review_gets_the_review_message(self):
        with patch.object(router, "customer_funding_account", return_value={
                "account_number": "", "has_account": False, "migration_message": "Under review.",
                "account_setup_state": "legacy_funding_review"}):
            self.assertEqual(self.say("is my account ready"), "Under review.")

    def test_a_used_up_limit_is_not_a_yes(self):
        with patch("whatsapp.money_questions._left_today",
                   return_value=(Decimal("50000"), Decimal("0"))):
            out = self.say("can I transfer now")
        self.assertEqual(out, "✅ Your account is ready, but you've used today's transfer limit. "
                              "You can receive money now and send again tomorrow.")


class OrderTests(StatusCase):

    def test_a_pending_transfer_is_answered_before_a_tier_2_check(self):
        self.transfer()
        User.objects.filter(pk=self.user.pk).update(
            tier2_review="pending", tier2_review_at=timezone.now() - timedelta(hours=3))
        for text in ("how long?", "any update"):
            with self.subTest(text=text):
                WaMessageLog.objects.all().delete()
                self.assertIn("still processing", self.say(text))

    def test_a_bare_how_far_is_a_greeting_unless_something_pending_was_just_said(self):
        self.transfer()
        for text in ("how far", "How far na?"):
            with self.subTest(text=text):
                WaMessageLog.objects.all().delete()
                out = self.say(text)
                self.assertIn("what would you like to do?", out)
                self.assertNotIn("still processing", out)
        WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.OUT,
                                    text="⏳ Your transfer is processing.")
        self.assertIn("still processing", self.say("how far"))


class Tier2StatusTests(Tier2Base):

    def test_an_unanswered_check_is_ongoing_and_never_called_failed(self):
        for text in (*WHEN, "Does that mean my selfie failed?"):
            with self.subTest(text=text):
                self.review("pending", hours=3)
                self.say(text)
                self.reply.assert_called_once_with(TIER2_NUMBER, ONGOING)
                self.cta.assert_not_called()

    def test_a_refused_check_gets_the_page_again(self):
        self.review("rejected", hours=3)
        self.say("how long?")
        self.assertEqual(self.cta.call_args.kwargs["cta"], "Verify face")

    def test_no_link_for_someone_who_never_started_or_is_past_it(self):
        for tier in (1, 2, 3):
            with self.subTest(tier=tier):
                User.objects.filter(pk=self.user.pk).update(tier=tier)
                self.say("when?")
                self.cta.assert_not_called()

    def test_tier_3_waiting_for_the_bank(self):
        User.objects.filter(pk=self.user.pk).update(
            tier=2, tier3_review="pending", tier3_review_at=timezone.now(),
            address_verification_pending=True)
        self.say("how long e go take")
        self.reply.assert_called_once_with(
            TIER2_NUMBER, "⏳ *Tier 3 is pending.*\n\nThe address check can take up to 5 days. "
                          "You don't need to send it again.")

    def test_the_thing_zitch_last_wrote_about_comes_first(self):
        self.review("pending", hours=3)
        Transaction.objects.create(
            user=self.user, service="Transfer to BOLA ADE", amount=Decimal("2000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING, reference="TRF-2")
        WaMessageLog.objects.create(msisdn=TIER2_NUMBER, direction=WaMessageLog.OUT,
                                    text="Your payment is processing.")
        self.say("when?")
        self.assertIn("transfer to BOLA ADE is still processing", self.reply.call_args.args[1])
        WaMessageLog.objects.create(msisdn=TIER2_NUMBER, direction=WaMessageLog.OUT,
                                    text="Tier 2 verification is ongoing.")
        self.say("when?")
        self.reply.assert_called_once_with(TIER2_NUMBER, ONGOING)


class SigningUpTests(_LinkBase):

    def test_not_yet_with_the_button_and_no_word_of_tier_2(self):
        User.objects.filter(pk=self.user.pk).update(tier2_review="pending", tier2_review_at=timezone.now())
        for text in (*WHEN, *READY, "Does that mean my selfie failed?"):
            with self.subTest(text=text):
                self.cta.reset_mock()
                router.handle_inbound(SIGNING_UP, text)
                self.assertEqual(self.cta.call_args.args[1],
                                 "Not yet. Tap Continue to finish signing up.")
        self.reply.assert_not_called()

    def test_even_when_the_account_number_is_already_out(self):
        self.verified()
        User.objects.filter(pk=self.user.pk).update(signup_pin=make_password("638291"))
        self.cta.reset_mock()
        router.handle_inbound(SIGNING_UP, "Can I use the bank now?")
        self.assertEqual(self.cta.call_args.args[1], signup_web.NUDGE_TEXT["ready"])
