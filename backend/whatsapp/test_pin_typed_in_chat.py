"""A PIN typed in the chat: one short warning, then the step that needed it.

It used to be answered with a paragraph and no way on, "pin 482915" under a payment
card dropped the payment, and "my pin is 482915" went on to the assistant as a
sentence.
"""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from . import router
from .auth_proof import hash_chat_code
from .flows import CODE_SCREEN, FLOW_FORM_STATE, FLOW_ID_STATE, FLOW_PIN_STATE, PIN_SCREEN
from .models import ConversationState, PendingAction
from .pin_words import PIN_IN_CHAT, PIN_OR_CODE_IN_CHAT
from .test_flows import MSISDN, _make_user

BOLA = {"amount": "2800", "account": "9727326728", "bank_code": "100039",
        "bank_name": "Paystack-Titan", "name": "BOLA ADE", "pin_attempts": 0}


class _Chat(TestCase):

    def setUp(self):
        cache.clear()
        self.user = _make_user()
        self.replies, self.cards = [], []
        self.enterContext(patch("whatsapp.router.reply",
                                side_effect=lambda m, text, **k: self.replies.append(text)))
        self.card_ok = True
        self.enterContext(patch("whatsapp.router.send_flow", side_effect=self._card))
        self.enterContext(patch("whatsapp.router.flows_live", return_value=True))
        self.free = self.enterContext(patch("whatsapp.router._route_free_text"))

    def _card(self, msisdn, token, **kw):
        self.cards.append(kw)
        return {"success": self.card_ok}

    def _open(self, action="transfer", state=FLOW_PIN_STATE, payload=None, **kw):
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type=action, state=state,
            payload=dict(BOLA if payload is None else payload),
            expires_at=kw.pop("expires_at", timezone.now() + timedelta(minutes=5)), **kw)

    def _say(self, text, **kw):
        self.replies.clear()
        self.cards.clear()
        self.free.reset_mock()
        router.handle_inbound(MSISDN, text, **kw)

    def _warnings(self):
        said = self.replies + [card["body"] for card in self.cards]
        return sum(text.count("Please don't type your") for text in said)


class UnderAPaymentCardTests(_Chat):

    def test_the_warning_and_the_payment_come_as_one_card(self):
        for said in ("482915", "482 915", "pin 482915", "pin482915", "my pin is 482915", "482915 abeg",
                     "ok\n482915", "yes my pin is 482915", "go ahead, pin 482915"):
            with self.subTest(said=said):
                cache.clear()
                PendingAction.objects.all().delete()
                pa = self._open()
                self._say(said)
                self.assertEqual(self.replies, [])
                [card] = self.cards
                self.assertTrue(card["body"].startswith(PIN_IN_CHAT + "\n\nSend ₦2,800.00 to"))
                self.assertEqual((card["cta"], card["screen"]), ("Use PIN", PIN_SCREEN))
                pa.refresh_from_db()
                self.assertEqual(pa.state, FLOW_PIN_STATE)
                self.free.assert_not_called()

    def test_a_second_pin_straight_after_points_at_the_card_just_sent(self):
        self._open()
        self._say("482915")
        self._say("482915")
        self.assertEqual(self.cards, [])
        self.assertEqual(self.replies, [PIN_IN_CHAT + "\n\nTap *Use PIN* on the card above."])

    def test_a_card_that_did_not_go_does_not_count_as_sent(self):
        self._open()
        self.card_ok = False
        self._say("482915")
        [said] = self.replies
        self.assertTrue(said.startswith(PIN_IN_CHAT + "\n\n🔐 Tap *Use PIN*"))
        self.card_ok = True
        self._say("482915")
        self.assertEqual(len(self.cards), 1)

    def test_a_broken_cache_still_sends_the_card(self):
        self._open()
        with patch("whatsapp.router.cache.add", side_effect=ConnectionError):
            self._say("482915")
        self.assertEqual(len(self.cards), 1)

    def test_a_cancel_beside_the_pin_cancels(self):
        self._open()
        self._say("cancel it, pin 482915")
        self.assertEqual(self.replies[0], PIN_IN_CHAT)
        self.assertIn("I've cancelled that payment", self.replies[-1])
        self.assertEqual(self.cards, [])
        self.assertFalse(PendingAction.objects.exists())

    def test_a_new_payee_beside_the_pin_never_gets_the_old_card(self):
        self._open()
        self._say("send 5000 to Ada pin 482915")
        self.assertEqual(self.replies[0], PIN_IN_CHAT)
        self.assertEqual(self._warnings(), 1)
        self.assertFalse(any("BOLA" in card["body"] for card in self.cards))
        self.assertEqual(self.free.call_args.args[2], "send 5000 to Ada")
        self.assertFalse(PendingAction.objects.exists())

    def test_pasted_details_are_a_new_payment_not_a_pin(self):
        self._open()
        self._say("0123456789\nGTBank\n5000")
        self.assertEqual(self._warnings(), 0)
        self.assertFalse(any("BOLA" in card["body"] for card in self.cards))

    def test_a_payment_whose_pin_has_passed_is_left_alone(self):
        pa = self._open()
        with patch("whatsapp.router._current_action", return_value=pa):
            PendingAction.objects.filter(pk=pa.pk).update(state=router.EXECUTING_STATE)
            self._say("482915")
        self.assertEqual(self.cards, [])
        self.assertEqual(self.replies, [PIN_IN_CHAT + "\n\n" + router.PAYMENT_GOING_THROUGH])
        pa.refresh_from_db()
        self.assertEqual(pa.state, router.EXECUTING_STATE)

    def test_the_identity_card_comes_back_the_same_way(self):
        self._open("unlock", payload={"pin_attempts": 0})
        self._say("my pin is 482915")
        [card] = self.cards
        self.assertTrue(card["body"].startswith(PIN_IN_CHAT + "\n\nEnter your existing PIN"))
        self.assertEqual(card["cta"], "Verify identity")
        self._say("482915")
        self.assertEqual(self.replies, [PIN_IN_CHAT + "\n\nTap *Verify identity* on the card above."])

    def test_approval_by_link_is_shown_again(self):
        self._open(state="pin", payload={**BOLA, "app_approval_only": True})
        self._say("482915")
        [said] = self.replies
        self.assertTrue(said.startswith(PIN_IN_CHAT + "\n\n"))
        self.assertIn('Or reply "cancel"', said)
        self.assertTrue(PendingAction.objects.exists())


class UnderAPinResetTests(_Chat):

    def test_the_same_reset_card_comes_back_and_no_new_sms(self):
        self._open("setpin", payload={"pin_reset_otp_hash": hash_chat_code("135790")})
        with patch("whatsapp.router._start_pin_reset") as start:
            self._say("my new pin is 482915")
        start.assert_not_called()
        [card] = self.cards
        self.assertTrue(card["body"].startswith(PIN_OR_CODE_IN_CHAT + "\n\n"))
        self.assertEqual((card["screen"], card["cta"]), (CODE_SCREEN, "Reset PIN"))
        self._say("135790")
        self.assertEqual(self.replies,
                         [PIN_OR_CODE_IN_CHAT + "\n\nTap *Reset PIN* on the card above."])

    def test_once_the_code_is_proven_only_the_pin_is_named(self):
        self._open("setpin", payload={})
        self._say("482915")
        [card] = self.cards
        self.assertTrue(card["body"].startswith(PIN_IN_CHAT + "\n\n"))
        self.assertEqual(card["cta"], "Set PIN")


class WithNothingWaitingTests(_Chat):

    def test_a_short_warning_and_the_menu_word(self):
        for said in ("482915", "4 8 2 9 1 5", "my pin is 482915", "this is my pin 482915"):
            with self.subTest(said=said):
                self._say(said)
                self.assertEqual(self.replies,
                                 [PIN_IN_CHAT + "\n\nReply *menu* to see what you can do."])
                self.free.assert_not_called()

    def test_a_request_beside_the_pin_goes_on_without_it(self):
        self._say("send Ada 5000 pin 482915")
        self.assertEqual(self.replies, [PIN_IN_CHAT])
        self.assertEqual(self.free.call_args.args[2], "send Ada 5000")

    def test_changing_the_pin_by_typing_it_warns_and_starts_the_reset(self):
        with patch("whatsapp.router._start_pin_reset") as start:
            self._say("change my pin to 482915")
        self.assertEqual(self.replies, [PIN_IN_CHAT])
        start.assert_called_once()

    def test_an_expired_payment_is_one_message_and_stays_expired(self):
        for said in ("482915", "pin 482915"):
            with self.subTest(said=said):
                self._open(expires_at=timezone.now() - timedelta(minutes=2))
                self._say(said)
                [text] = self.replies
                self.assertTrue(text.startswith(PIN_IN_CHAT + "\n\n⌛ That payment wasn't confirmed"))
                self.assertEqual(self.cards, [])
                self.assertFalse(PendingAction.objects.exists())

    def test_amounts_and_exam_pins_are_not_warned(self):
        for said in ("send 5000 to Ada", "0123456789\nGTBank\n5000", "buy 2 waec pin 5000",
                     "bank code 100013"):
            with self.subTest(said=said):
                self._say(said)
                self.assertEqual(self._warnings(), 0)

    def test_a_chat_with_an_agent_stays_silent(self):
        convo = ConversationState.for_msisdn(MSISDN)
        convo.status = ConversationState.HUMAN
        convo.save()
        self._say("my pin is 482915")
        self.assertEqual(self.replies, [])


class BesideOtherStepsTests(_Chat):

    def test_a_form_never_keeps_the_pin(self):
        pa = self._open(state=FLOW_FORM_STATE, payload={})
        self._say("5000 pin 482915")
        self.assertEqual(self.replies[0], PIN_IN_CHAT)
        self.assertEqual(self._warnings(), 1)
        pa.refresh_from_db()
        self.assertEqual(pa.payload["typed"], ["5000"])

    def test_a_pin_alone_beside_a_form_keeps_the_form(self):
        pa = self._open(state=FLOW_FORM_STATE, payload={"typed": ["5000"]})
        self._say("pin 482915")
        [said] = self.replies
        self.assertEqual(said, PIN_IN_CHAT + "\n\nPlease carry on from the last step, or reply "
                                             "*cancel* to stop.")
        pa.refresh_from_db()
        self.assertEqual(pa.payload["typed"], ["5000"])

    def test_a_bare_number_there_is_an_answer(self):
        self._open(state=FLOW_FORM_STATE, payload={})
        self._say("5000")
        self.assertEqual(self._warnings(), 0)

    def test_steps_that_ask_for_a_code_in_the_chat_read_it(self):
        for action, state in (("kyc", "phone"), ("kyc", "email"), ("add_account", "otp")):
            with self.subTest(action=action, state=state):
                PendingAction.objects.all().delete()
                self._open(action, state, payload={})
                handler = "whatsapp.router._advance_" + action
                with patch(handler) as step:
                    self._say("otp is 482915")
                self.assertEqual(step.call_args.args[3], "482915")
                self.assertEqual(self._warnings(), 0)

    def test_a_code_said_in_words_under_an_identity_form_is_read(self):
        self._open("kyc", FLOW_ID_STATE, payload={"id_kind": "bvn", "id_otp_hash": "x"})
        with patch("whatsapp.router._accept_identity_in_chat") as read:
            self._say("the code is 482915")
        self.assertEqual(read.call_args.args[3], "482915")
        self.assertEqual(self._warnings(), 0)
