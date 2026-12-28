""""Link has expired" brings back whatever that link was for (28 Dec 2026).

It was read as a new request, or as cancelling the payment on the card. A Tier 2 link
goes only to someone below Tier 2 who was given one, and a card is only ever sent again
for a payment that is still waiting.
"""
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from accounts.models import User

from . import answers, router, signup_web
from .flows import (ACCOUNT_OTP, CODE_SCREEN, EMAIL_SCREEN, FLOW_BILL_STATE, FLOW_FORM_STATE,
                    FLOW_ID_STATE, FLOW_PIN_STATE, FLOW_VTU_STATE, IDENTITY_SCREEN)
from .login_flow import CODE_STATE
from .models import ConversationState, PendingAction
from .test_flows import MSISDN
from .test_short_messages import ShortMessageCase
from .test_sign_in_entry import MSISDN as NEW_NUMBER, SignInEntryBase
from .test_signup_web import MSISDN as SIGNING_UP, _LinkBase
from .test_tier2_ongoing import ONGOING, _Base as Tier2Base

NONE_OPEN = "There is no open link right now. What would you like to do?"
#: Each has a word the open card reads as "cancel", or as something new.
UNDER_A_CARD = ("the link is showing error", "error on the page", "the page no gree open",
                "e no gree open", "page no dey load", "link has expired", "page not opening")
#: A cancel, or a wrong payee, that also says why. The card is for BOLA ADE.
CALLED_OFF = (
    "cancel, link no gree open", "cancel the link is not working", "stop it, the page no dey open",
    "don't send again, link has expired", "I don't want to send again, the button is not opening",
    "I no wan send again, page no dey open", "leave it, page not opening", "abort, link expired",
    "cancel it, the page is showing error", "wrong person, the page is blank", "never mind, link expired",
    "wrong account, link expired", "not Bola, the page is not opening", "no be Bola, link no gree open",
    "I can't cancel, the page is not opening")
#: These have the same words, and call nothing off.
NOT_CALLED_OFF = (
    "don't cancel, the link is not opening", "I didn't cancel, the link just expired",
    "the cancel button is not opening", "you don't send the link again, page not opening",
    "did you cancel it? the link is not opening",
    "wrong link, the page is blank", "no, the link is not opening", "it's not opening, the link is blank",
    "I don't want it to expire, page not opening", "the page stopped, link no dey open",
    "stop sending me a link that is not opening")


class NothingOpenTests(ShortMessageCase):

    def test_with_no_link_open_it_offers_two_next_steps(self):
        with patch.object(router, "reply_buttons") as buttons:
            router.handle_inbound(MSISDN, "Link has expired")
        buttons.assert_called_once_with(MSISDN, NONE_OPEN, [("verify identity", "Verify identity"),
                                                            ("reset pin", "Reset PIN")])

    def test_e_no_gree_open_says_nothing_about_links_when_there_was_none(self):
        self.assertNotIn(NONE_OPEN, self.say("e no gree open"))

    def test_a_card_or_a_data_plan_that_expired_is_not_a_link(self):
        for text in ("my card expired", "my data don expire"):
            with self.subTest(text=text):
                self.assertNotIn(NONE_OPEN, self.say(text))

    def test_a_chat_handed_to_staff_stays_silent(self):
        convo = ConversationState.for_msisdn(MSISDN)
        convo.status = ConversationState.HUMAN
        convo.save()
        self.assertEqual(self.say("Link has expired"), "")

    def test_an_expired_pin_reset_starts_again_with_one_message(self):
        pa = self.open("setpin", FLOW_PIN_STATE, {"pin_attempts": 0})
        PendingAction.objects.filter(pk=pa.pk).update(
            expires_at=timezone.now() - timedelta(minutes=20))
        with patch.object(router, "_start_pin_reset") as reset:
            out = self.say("the link no dey open")
        reset.assert_called_once_with(self.user, MSISDN)
        self.assertEqual(out, "")

    def test_after_an_expired_payment_the_notice_is_the_answer(self):
        pa = self.open()
        PendingAction.objects.filter(pk=pa.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1))
        out = self.say("link has expired")
        self.assertIn("nothing was charged", out)
        self.assertNotIn(NONE_OPEN, out)


class CardTests(ShortMessageCase):

    def test_the_payment_card_is_sent_again_and_the_payment_kept(self):
        for text in UNDER_A_CARD:
            with self.subTest(text=text), \
                    patch.object(router, "_send_pin_flow", return_value=True) as card:
                pa = self.open()
                out = self.say(text)
                self.assertTrue(self.is_open(pa))
                card.assert_called_once()
                self.assertNotIn("cancelled", out)

    def test_the_identity_card_is_sent_again(self):
        with patch.object(router, "_send_pin_flow", return_value=True) as card:
            pa = self.open("unlock", FLOW_PIN_STATE, {"resume": "balance", "pin_attempts": 0})
            self.say("page not opening")
        self.assertTrue(self.is_open(pa))
        card.assert_called_once()

    def test_the_pin_reset_card_is_sent_again_with_the_same_code(self):
        with patch.object(router, "_send_pin_reset_card", return_value=True) as card, \
                patch.object(router, "_start_pin_reset") as again:
            pa = self.open("setpin", FLOW_PIN_STATE, {"pin_reset_otp_hash": "x", "pin_attempts": 0})
            out = self.say("the link is showing error")
        self.assertTrue(self.is_open(pa))
        card.assert_called_once()
        again.assert_not_called()
        self.assertNotIn("cancelled the PIN reset", out)

    def test_a_payment_whose_pin_just_passed_gets_no_second_card(self):
        # The copy this message read is a moment old; the row is already on its way.
        pa = self.open()
        PendingAction.objects.filter(pk=pa.pk).update(state=router.EXECUTING_STATE)
        with patch.object(router, "_send_pin_flow", return_value=True) as card, \
                patch.object(router, "_current_action", return_value=pa):
            out = self.say("the link is showing error")
        card.assert_not_called()
        self.assertIn(router.PAYMENT_GOING_THROUGH, out)
        self.assertIn("already processing and cannot be cancelled", self.say("cancel"))
        self.assertEqual(PendingAction.objects.get(pk=pa.pk).state, router.EXECUTING_STATE)

    def test_a_money_complaint_under_a_card_does_not_cancel_it(self):
        for text in ("I was debited but the page showed error", "I closed the page, did the 5k go?",
                     "the site debit me and e dey show error"):
            with self.subTest(text=text):
                pa = self.open()
                self.assertEqual(self.say(text), router._CARD_WAITING)
                self.assertTrue(self.is_open(pa))

    def test_a_clear_cancel_or_a_wrong_payee_wins_over_the_link(self):
        for text in CALLED_OFF:
            with self.subTest(text=text), \
                    patch.object(router, "_send_pin_flow", return_value=True) as card:
                pa = self.open("transfer", FLOW_PIN_STATE, {"amount": "200", "name": "BOLA ADE"})
                out = self.say(text)
                self.assertFalse(self.is_open(pa))
                card.assert_not_called()
                self.assertEqual(out, "Okay - I've cancelled that payment. Nothing was sent.")

    def test_the_same_words_about_the_link_itself_keep_the_payment(self):
        for text in NOT_CALLED_OFF:
            with self.subTest(text=text), \
                    patch.object(router, "_send_pin_flow", return_value=True) as card:
                pa = self.open("transfer", FLOW_PIN_STATE, {"amount": "200", "name": "BOLA ADE"})
                out = self.say(text)
                self.assertTrue(self.is_open(pa))
                card.assert_called_once()
                self.assertNotIn("cancelled", out)

    def test_a_cancel_never_stops_a_payment_whose_pin_just_passed(self):
        pa = self.open("transfer", FLOW_PIN_STATE, {"amount": "200", "name": "BOLA ADE"})
        PendingAction.objects.filter(pk=pa.pk).update(state=router.EXECUTING_STATE)
        with patch.object(router, "_current_action", return_value=pa):
            out = self.say("cancel, link no gree open")
        self.assertEqual(out, router.PAYMENT_GOING_THROUGH)
        self.assertTrue(PendingAction.objects.filter(pk=pa.pk, state=router.EXECUTING_STATE).exists())

    def while_read(self, text, happens):
        """Say `text` with `happens(row)` taking place just before the step is closed."""
        pa = self.open()
        row = PendingAction.objects.filter(pk=pa.pk)
        find = router._current_action
        with patch.object(router, "_close", wraps=router._close) as close, \
                patch.object(router, "_current_action",
                             side_effect=lambda m: find(m) if close.called else pa), \
                patch.object(router, "_meant", side_effect=lambda *a: happens(row) and None or (
                    "menu" if text == "Meni" else "help" if text == "help me" else None)):
            return self.say(text), row

    def test_nothing_was_sent_is_said_only_when_this_message_closed_the_payment(self):
        for text in ("Meni", "help me", "no", "wrong person", "send 5000 to 0142867395 gtbank"):
            with self.subTest(text=text, now="executing"):
                out, row = self.while_read(text, lambda row: row.update(state=router.EXECUTING_STATE))
                self.assertTrue(out.startswith(router.PAYMENT_GOING_THROUGH), out)
                self.assertNotIn("Nothing was sent", out)
                self.assertNotIn("unconfirmed", out)
                self.assertTrue(row.exists())
            with self.subTest(text=text, now="finished"):
                out, row = self.while_read(text, lambda row: row.delete())
                self.assertTrue(out.startswith(router.PAYMENT_CLOSED), out)
                self.assertNotIn("Nothing was sent", out)
                self.assertNotIn("unconfirmed", out)
        self.assertIn("0142867395", out)        # the new payment still starts

    def test_a_plain_cancel_is_not_confirmed_for_a_payment_already_gone(self):
        for happens, told in ((lambda row: row.update(state=router.EXECUTING_STATE),
                               "Your confirmed payment is already processing and cannot be cancelled "
                               "here. We will send its final result in this chat."),
                              (lambda row: row.delete(), router.PAYMENT_CLOSED)):
            with self.subTest(told=told):
                pa = self.open()
                row = PendingAction.objects.filter(pk=pa.pk)
                close = router._close
                with patch.object(router, "_close", side_effect=lambda p: happens(row) and None or close(p)):
                    self.assertEqual(self.say("cancel"), told)
        self.open("clarify", "answer", {"text": "abeg", "question": "What do you need?", "rounds": 1})
        self.assertEqual(self.say("cancel"), 'Okay, cancelled. Reply "menu" for options.')
        self.assertFalse(PendingAction.objects.exists())

    def test_closing_a_step_is_one_statement(self):
        pa = self.open()
        with self.assertNumQueries(1):
            self.assertTrue(router._close(pa))
        with self.assertNumQueries(1):
            self.assertFalse(router._close(pa))

    def test_no_after_the_card_still_cancels(self):
        pa = self.open()
        self.assertIn("cancelled that payment", self.say("no"))
        self.assertFalse(self.is_open(pa))


class FormTests(ShortMessageCase):

    def test_the_open_form_is_sent_again(self):
        self.open("transfer", FLOW_FORM_STATE, {"pin_attempts": 0})
        with patch.object(router, "_start_transfer") as form:
            self.say("the form is not opening")
        form.assert_called_once_with(self.user, MSISDN)
        self.open("airtime", FLOW_VTU_STATE, {"vtu_kind": "data"})
        with patch("whatsapp.release3.start_vtu_form", return_value=True) as form:
            self.say("page no dey load")
        form.assert_called_once_with(self.user, MSISDN, "data")

    def test_a_clear_cancel_or_a_wrong_payee_closes_it(self):
        for state, action in ((FLOW_FORM_STATE, "transfer"), (FLOW_VTU_STATE, "airtime"),
                              (FLOW_BILL_STATE, "electricity"), (FLOW_ID_STATE, "kyc")):
            for text in ("cancel, link no gree open", "wrong account, link expired",
                         "leave it, page not opening"):
                with self.subTest(state=state, text=text), \
                        patch.object(answers, "_form_again", return_value=True) as again:
                    pa = self.open(action, state, {"id_kind": "bvn"} if state == FLOW_ID_STATE else {})
                    out = self.say(text)
                    again.assert_not_called()
                    self.assertFalse(self.is_open(pa))
                    self.assertEqual(out, 'Okay, cancelled. Reply "menu" for options.')

    def test_the_identity_form_is_sent_again(self):
        pa = self.open("kyc", FLOW_ID_STATE, {"id_kind": "bvn", "id_fallback_state": "bvn"})
        with patch.object(router, "_send_identity_flow", return_value=True) as form:
            out = self.say("link has expired")
        self.assertEqual(form.call_args.args[:2], (pa, "bvn"))
        self.assertTrue(self.is_open(pa))
        self.assertNotIn("leaving", out)

    def test_the_identity_form_comes_back_on_the_page_it_was_on(self):
        waiting = {"id_kind": "bvn", "id_otp_hash": "x", "id_otp_kind": "bvn", "id_otp_to": "•••••1234"}
        for payload, screen, label in (
                ({"id_kind": "bvn"}, IDENTITY_SCREEN, "BVN"),
                ({"id_kind": "nin"}, IDENTITY_SCREEN, "NIN"),
                ({"id_kind": ACCOUNT_OTP, "using_bvn": True}, CODE_SCREEN, "SMS code"),
                ({"id_kind": "email", "id_step": "address"}, EMAIL_SCREEN, "Email address"),
                ({"id_kind": "email", "id_step": "code"}, CODE_SCREEN, "Email code"),
                (waiting, CODE_SCREEN, "BVN code")):
            with self.subTest(payload=payload), \
                    patch.object(router, "flows_live", return_value=True), \
                    patch.object(router, "send_flow", return_value={"success": True}) as form:
                pa = self.open("kyc", FLOW_ID_STATE, dict(payload))
                out = self.say("link has expired")
                self.assertEqual(form.call_count, 1)
                sent = form.call_args.kwargs
                self.assertEqual((sent["screen"], sent["screen_data"]["label"]), (screen, label))
                self.assertEqual(out, "")
                pa.refresh_from_db()
                self.assertEqual(pa.state, FLOW_ID_STATE)
                self.assertEqual(pa.payload["id_kind"], payload["id_kind"])
                self.assertEqual(pa.payload["flow_screen"], screen)

    def test_a_code_page_that_cannot_be_sent_still_takes_the_code_here(self):
        for payload in ({"id_kind": ACCOUNT_OTP, "using_bvn": True},
                        {"id_kind": "email", "id_step": "code"},
                        {"id_kind": "bvn", "id_otp_hash": "x", "id_otp_kind": "bvn"}):
            with self.subTest(payload=payload), \
                    patch.object(router, "flows_live", return_value=True), \
                    patch.object(router, "send_flow", return_value={"success": False}):
                pa = self.open("kyc", FLOW_ID_STATE, dict(payload))
                out = self.say("link has expired")
                self.assertTrue(self.is_open(pa))
                self.assertEqual(out, "Type the 6-digit code from your message here.")


class Tier2LinkTests(Tier2Base):

    def sent(self, tier, minutes=30, state="web_pin"):
        now = timezone.now()
        pa = PendingAction.objects.create(
            user=self.user, msisdn=self.link_number, action_type="verification_web", state=state,
            payload={"tier": tier}, expires_at=now - timedelta(minutes=minutes - 15))
        PendingAction.objects.filter(pk=pa.pk).update(created=now - timedelta(minutes=minutes))

    link_number = "2348030000772"

    def at(self, tier):
        User.objects.filter(pk=self.user.pk).update(tier=tier)
        self.user.refresh_from_db()

    def test_the_tier_2_link_is_sent_again_below_tier_2(self):
        for text in ("The link expire", "e no gree open", "send me another link"):
            with self.subTest(text=text):
                PendingAction.objects.all().delete()
                self.sent(2)
                self.say(text)
                self.assertEqual(self.cta.call_args.kwargs["cta"], "Verify face")

    def test_someone_who_never_started_tier_2_is_not_sent_to_it(self):
        self.say("Link has expired")
        self.cta.assert_not_called()
        self.assertEqual(self.buttons.call_args.args[1], NONE_OPEN)

    def test_from_tier_2_up_no_link_goes_out(self):
        for tier in (2, 3):
            with self.subTest(tier=tier):
                PendingAction.objects.all().delete()
                self.sent(2)
                self.at(tier)
                self.say("Link has expired")
                self.cta.assert_not_called()
                self.reply.assert_called_once_with(self.link_number, f"✅ You're already Tier {tier}.")

    def test_a_check_the_bank_has_is_ongoing_and_opens_no_second_page(self):
        self.sent(2)
        self.review("pending", hours=2)
        self.say("Link has expired")
        self.reply.assert_called_once_with(self.link_number, ONGOING)
        self.cta.assert_not_called()

    def test_a_refused_check_gets_a_link_without_an_old_one(self):
        self.review("rejected", hours=2)
        self.say("Link has expired")
        self.assertEqual(self.cta.call_args.kwargs["cta"], "Verify face")

    def test_the_address_page_only_when_that_was_the_last_link(self):
        self.at(2)
        self.sent(3)
        with patch("whatsapp.verification_web.send_address_page") as page, \
                patch("accounts.views.send_tier3_address") as submitted:
            self.say("link don expire")
        page.assert_called_once()
        submitted.assert_not_called()

    def test_an_address_the_bank_has_is_pending(self):
        self.at(2)
        self.sent(3)
        User.objects.filter(pk=self.user.pk).update(
            tier3_review="pending", tier3_review_at=timezone.now(), address_verification_pending=True)
        with patch("whatsapp.verification_web.send_address_page") as page:
            self.say("link don expire")
        page.assert_not_called()
        self.assertIn("Tier 3 is pending", self.reply.call_args.args[1])

    def test_a_link_from_last_week_is_not_the_one_meant(self):
        self.sent(2, minutes=60 * 24 * 7)
        self.say("Link has expired")
        self.assertEqual(self.buttons.call_args.args[1], NONE_OPEN)


class SigningUpTests(_LinkBase):

    def test_the_same_open_page_is_sent_again(self):
        first = PendingAction.objects.get(action_type="signup_web").pk
        for text in ("Link has expired", "the link don expire", "e no gree open",
                     "page not opening", "showing error", "send link again"):
            with self.subTest(text=text):
                self.cta.reset_mock()
                router.handle_inbound(SIGNING_UP, text)
                self.assertEqual(self.cta.call_args.args[1], signup_web.NUDGE_TEXT["trouble"])
                self.assertEqual(PendingAction.objects.get(action_type="signup_web").pk, first)


class NotSignedInTests(SignInEntryBase):

    def test_with_nothing_open_one_short_line_and_the_two_choices(self):
        with patch("whatsapp.how_to_video.claim_for_first_reply") as video:
            self.say("Link has expired")
        video.assert_not_called()
        [(body, buttons, _kw)] = self.buttons
        self.assertTrue(body.startswith("That link is closed."))
        self.assertEqual([title for _id, title in buttons], ["Create account", "I have an account"])

    def test_the_sign_in_form_is_sent_again_with_the_same_code(self):
        self.account()
        self.say("2")
        for text in ("link expired", "the page no gree open"):
            with self.subTest(text=text):
                self.say(text)
                self.assertEqual(len(self.cards), 1)
                self.assertEqual(self.sms, [])
        self.assertEqual(router._current_onboarding(NEW_NUMBER).step, CODE_STATE)
