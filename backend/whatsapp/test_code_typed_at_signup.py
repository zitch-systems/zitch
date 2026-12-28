"""A PIN, code or BVN typed in the chat during sign-up: one card, with a short
warning on top and the button that reopens the page they were on."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from . import flows, router
from .models import WaOnboarding
from .pin_words import BVN_IN_CHAT, PIN_IN_CHAT, PIN_OR_CODE_IN_CHAT

NEW_MSISDN = "2348099990003"
RESUME = "Pick up where you left off - what you have entered so far is saved."
FLAGS = {"RESULT_SCREEN": True, "PRIVACY_SCREEN": True, "DETAILS_SCREEN": True,
         "VERIFY_PASSWORD_SCREEN": True}


@override_settings(WHATSAPP_FLOW=FLAGS)
class CodeTypedAtSignUpTests(TestCase):

    def setUp(self):
        cache.clear()
        self.card_ok = True
        self.cards = []

    def _card(self, msisdn, token, **kw):
        self.cards.append(kw)
        return {"success": self.card_ok}

    def _at(self, step, **payload):
        WaOnboarding.objects.all().delete()
        cache.clear()
        return WaOnboarding.objects.create(
            msisdn=NEW_MSISDN, step=step,
            payload={"details_form": True, "phone": "08077770009", "first_name": "Ada",
                     "last_name": "Obi", **payload},
            expires_at=timezone.now() + timedelta(minutes=15))

    def _say(self, text):
        self.cards.clear()
        with patch("whatsapp.router.send_flow", side_effect=self._card), \
                patch("whatsapp.router.reply") as reply:
            router.handle_inbound(NEW_MSISDN, text)
        return [c.args[1] for c in reply.call_args_list]

    def test_every_page_answers_with_one_card(self):
        for step, warning in ((flows.FLOW_PRIVACY_STATE, PIN_IN_CHAT),
                              (flows.FLOW_SIGNUP_STATE, PIN_IN_CHAT),
                              (flows.FLOW_PHONE_STATE, PIN_IN_CHAT),
                              (flows.FLOW_PHONE_CODE_STATE, PIN_OR_CODE_IN_CHAT),
                              (flows.FLOW_VERIFY_PW_STATE, PIN_OR_CODE_IN_CHAT),
                              (flows.FLOW_PASSWORD_STATE, PIN_IN_CHAT),
                              (flows.FLOW_PIN_STATE, PIN_IN_CHAT),
                              (flows.FLOW_BVN_STATE, PIN_IN_CHAT),
                              (flows.FLOW_ADDRESS_STATE, PIN_IN_CHAT),
                              (flows.FLOW_SIGNUP_PIN_STATE, PIN_IN_CHAT)):
            for said in ("482915", "my pin is 482915", "pin482915", "48291"):
                with self.subTest(step=step, said=said):
                    self._at(step)
                    self.assertEqual(self._say(said), [])
                    [card] = self.cards
                    self.assertEqual(card["body"], f"{warning}\n\n{RESUME}")
                    self.assertEqual((card["cta"], card["on_open"]),
                                     ("Continue sign-up", "data_exchange"))
                    self.assertEqual(WaOnboarding.objects.get().step, step)

    def test_details_sent_with_the_code_are_warned_too(self):
        for said in ("Ada Obi\nada@example.test\n482915", "Ada ada@example.test 482915"):
            with self.subTest(said=said):
                self._at(flows.FLOW_SIGNUP_STATE)
                self.assertEqual(self._say(said), [])
                self.assertTrue(self.cards[0]["body"].startswith(PIN_IN_CHAT))

    def test_the_phone_number_we_asked_for_is_not_called_a_pin(self):
        for step in (flows.FLOW_SIGNUP_STATE, flows.FLOW_PHONE_STATE):
            for said in ("08030000000", "0803 000 0000"):
                with self.subTest(step=step, said=said):
                    self._at(step)
                    [text] = self._say(said)
                    self.assertEqual(len(self.cards), 1)
                    self.assertEqual(self.cards[0]["body"], RESUME)
                    self.assertIn("Tap *Continue sign-up* above", text)
                    self.assertNotIn("Delete", text)

    def test_a_bvn_gets_its_own_words(self):
        for step, said in ((flows.FLOW_BVN_STATE, "22212345678"),
                           (flows.FLOW_BVN_STATE, "my bvn is 222 1234 5678"),
                           (flows.FLOW_ADDRESS_STATE, "22212345678")):
            with self.subTest(step=step, said=said):
                self._at(step)
                self.assertEqual(self._say(said), [])
                self.assertEqual(self.cards[0]["body"], f"{BVN_IN_CHAT}\n\n{RESUME}")

    def test_an_address_is_not_a_code(self):
        self._at(flows.FLOW_ADDRESS_STATE)
        [text] = self._say("12 Adeola Street\n100001\nIkeja")
        self.assertNotIn("type your PIN", text + self.cards[0]["body"])

    def test_typed_again_straight_after_points_at_the_card(self):
        self._at(flows.FLOW_VERIFY_PW_STATE)
        self._say("482915")
        self.assertEqual(self._say("482915"),
                         [PIN_OR_CODE_IN_CHAT + "\n\nTap *Continue sign-up* on the card above."])
        self.assertEqual(self.cards, [])

    def test_a_card_that_cannot_go_still_warns_and_says_how_to_go_on(self):
        self._at(flows.FLOW_VERIFY_PW_STATE)
        self.card_ok = False
        [text] = self._say("482915")
        self.assertTrue(text.startswith(PIN_OR_CODE_IN_CHAT + "\n\nWe couldn't open your sign-up form"))

    def test_words_keep_the_ordinary_reply(self):
        self._at(flows.FLOW_VERIFY_PW_STATE)
        [text] = self._say("what is this")
        self.assertIn("Tap *Continue sign-up* above to enter the SMS code", text)


class CodeFromAStrangerTests(TestCase):
    """No account here and nothing open."""

    def _say(self, text):
        with patch("whatsapp.router.reply") as reply, \
                patch("whatsapp.router.reply_buttons") as buttons, \
                patch("whatsapp.router._start_onboarding") as start:
            router.handle_inbound(NEW_MSISDN, text)
        return [c.args[1] for c in reply.call_args_list], buttons, start

    def test_a_code_alone_is_warned_and_the_welcome_follows(self):
        for said in ("482915", "my pin is 482915"):
            with self.subTest(said=said):
                texts, buttons, _ = self._say(said)
                self.assertEqual(texts, [PIN_IN_CHAT])
                buttons.assert_called_once()

    def test_what_they_asked_for_still_happens(self):
        texts, buttons, start = self._say("create account pin 482915")
        self.assertEqual(texts, [PIN_IN_CHAT])
        start.assert_called_once()
        buttons.assert_not_called()

    def test_ordinary_first_messages_are_not_warned(self):
        texts, buttons, _ = self._say("hello")
        self.assertEqual(texts, [])
        buttons.assert_called_once()
