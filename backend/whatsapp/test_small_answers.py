"""Small questions with one true answer, and the last of three follow-up questions
(28 Dec 2026). Each used to end at the menu, or to drop what was open."""
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from django.test import SimpleTestCase

from . import ai, router, signup_web, understanding
from .flows import FLOW_ID_STATE, FLOW_SIGNUP_STATE
from .models import PendingAction, WaOnboarding
from .pin_words import PIN_IN_CHAT
from .test_flows import MSISDN
from .test_short_messages import ShortMessageCase
from .test_sign_in_entry import MSISDN as NEW_NUMBER, SignInEntryBase
from .test_signup_web import MSISDN as SIGNING_UP, _LinkBase

PRIVATE = ("You're right to be careful. Never type your BVN in this chat. Enter it only on the "
           "secure page, so your bank can confirm it's you.")
BOTH = "You need both your BVN and NIN to finish. Enter them only on the secure page."
LOST = "The bank sends the code to the phone number on your BVN. If you no longer have that number, "
REFERRAL = ("There is no referral offer I can confirm right now. If you saw one, our support team "
            "can help.")
APP = ("📱 Yes, Zitch has a mobile app. It shows the same balance and uses the same PIN. You don't "
       "need it to use Zitch here on WhatsApp.")
CONNECTED = "✅ Your Zitch account is already connected here."
ASKED = (("I no want send BVN for chat", PRIVATE), ("Can I use just NIN?", BOTH),
         ("I don't have a BVN", BOTH), ("I lost access to my old number", LOST),
         ("Any referral bonus?", REFERRAL))


class SigningUpTests(_LinkBase):

    def test_each_is_answered_over_the_same_button(self):
        for text, said in ASKED:
            with self.subTest(text=text):
                self.cta.reset_mock()
                router.handle_inbound(SIGNING_UP, text)
                body = self.cta.call_args.args[1]
                self.assertTrue(body.startswith(said), body)
                self.assertTrue(body.endswith("Tap Continue to finish signing up."), body)
                self.assertNotIn("Tier 2", body)

    def test_the_app_is_answered_over_the_same_button(self):
        router.handle_inbound(SIGNING_UP, "do you have an app?")
        self.assertEqual(self.cta.call_args.args[1], APP + "\n\nTap Continue to finish signing up.")

    def test_i_have_an_account_is_told_it_is_connected(self):
        router.handle_inbound(SIGNING_UP, "I already have an account")
        self.assertEqual(self.cta.call_args.args[1],
                         CONNECTED + "\n\nTap Continue to finish signing up.")

    def test_a_pin_they_say_they_typed_gets_the_warning(self):
        router.handle_inbound(SIGNING_UP, "I typed my details and PIN here. What now?")
        self.assertTrue(self.cta.call_args.args[1].startswith(signup_web.NUDGE_CODE))

    def test_the_face_check_is_offered_first_when_it_is_on(self):
        for on, said in ((True, "use the face check on the same page instead, or message our "
                                "support team."),
                         (False, "message our support team.")):
            with self.subTest(on=on), patch.object(router, "_face_step_available", return_value=on):
                router.handle_inbound(SIGNING_UP, "I lost access to my old number")
                self.assertIn(LOST + said, self.cta.call_args.args[1])


class NotConnectedTests(SignInEntryBase):

    def test_each_is_answered_over_the_two_choices(self):
        for text, said in (*ASKED, ("I typed my pin here", PIN_IN_CHAT),
                           ("do you have an app?", APP)):
            with self.subTest(text=text):
                self.buttons.clear()
                self.say(text)
                [(body, buttons, _kw)] = self.buttons
                self.assertTrue(body.startswith(said), body)
                self.assertEqual([title for _, title in buttons], ["Create account", "I have an account"])

    def test_beside_the_sign_up_form_the_form_is_sent_again_with_the_answer(self):
        WaOnboarding.objects.create(msisdn=NEW_NUMBER, step=FLOW_SIGNUP_STATE, payload={},
                                    expires_at=timezone.now() + timedelta(minutes=20))
        with patch.object(router, "send_signup_resume", return_value=True) as form:
            self.say("I no want send BVN for chat")
        form.assert_called_once()
        self.assertEqual(form.call_args.args[1], PRIVATE)


class ConnectedTests(ShortMessageCase):

    def test_someone_verified_is_not_asked_for_a_bvn(self):
        for text, said in ASKED[:4]:
            with self.subTest(text=text):
                self.assertNotIn(said, self.say(text))

    def test_an_offer_goes_to_support_with_no_promise(self):
        with self.settings(ZITCH_LINKS={"SUPPORT_WA": "2340000000000"}):
            self.assertTrue(self.say("Any referral bonus?").startswith(REFERRAL))

    def test_an_email_already_proven_is_not_put_through_the_check_again(self):
        self.assertTrue(self.user.email_verified)

        out = self.say("How do I confirm my email?")

        self.assertIn("already confirmed", out)
        self.assertNotIn("support", out.lower())

    def test_the_app_when_it_is_asked_about(self):
        with self.settings(ZITCH_LINKS={"APP": "https://zitch.test/app", "SUPPORT_WA": "2340000000000"}):
            self.assertEqual(self.say("Do you have any app"), APP)
            how = self.say("how do I download the app")
        self.assertTrue(how.startswith(APP + "\n\nOur support team can help you get it."), how)
        self.assertIn("wa.me/2340000000000", how)
        # There is no store page to send anyone to yet.
        self.assertNotIn("zitch.test/app", how)

    def test_the_app_is_not_mentioned_unasked(self):
        for text in ("hello", "menu", "help", "what can you do", "thanks", "Any referral bonus?"):
            with self.subTest(text=text):
                self.assertNotRegex(self.say(text), r"(?i)\bapp\b")

    def test_i_have_an_account(self):
        for text in ("i have an account", "I already have a Zitch account", "log in",
                     "link my account", "I have already registered"):
            with self.subTest(text=text):
                self.assertTrue(self.say(text).startswith(CONNECTED))
        for text in ("I have an account with GTBank", "I have an account with 5000 in it"):
            with self.subTest(text=text):
                self.assertNotIn(CONNECTED, self.say(text))

    def test_a_pin_they_say_they_typed_can_be_reset(self):
        with patch.object(router, "reply_buttons") as buttons:
            router.handle_inbound(MSISDN, "I typed my details and PIN here. What now?")
        [body, choice] = buttons.call_args.args[1:3]
        self.assertTrue(body.startswith(PIN_IN_CHAT))
        self.assertEqual(choice, [("reset pin", "Reset PIN")])

    def test_what_is_open_stays_open(self):
        for step, text, said in (
                ((), "Any referral bonus?", REFERRAL),
                (("kyc", FLOW_ID_STATE, {"id_kind": "bvn"}), "I no want send BVN for chat", PRIVATE)):
            with self.subTest(text=text):
                pa = self.open(*step)
                self.assertTrue(self.say(text).startswith(said))
                self.assertTrue(self.is_open(pa))


class LastQuestionTests(ShortMessageCase):

    LAST = ("Sorry, I still don't understand. Choose from the menu below, or message our support "
            "team.")

    def ask(self, asked):
        return self.open("clarify", "answer", {"text": "abeg help me", "question": "With what?",
                                               "rounds": asked})

    def reply_to(self, asked, support=True):
        self.ask(asked)
        links = {"SUPPORT_WA": "2340000000000"} if support else {}
        with patch.object(router, "ai_active", return_value=True), self.settings(ZITCH_LINKS=links), \
                patch.object(ai, "extract_intent", return_value={
                    "name": "clarify", "input": {"reason": "What would you like to do?"}}):
            out = self.say("that one")
            return out, router.menu_text()

    def test_after_three_questions_it_stops_asking(self):
        for asked in (1, 2):
            with self.subTest(asked=asked):
                self.assertIn("🤔 What would you like to do?", self.reply_to(asked)[0])
        out, menu = self.reply_to(3)
        self.assertEqual(out, f"{self.LAST}\n\n{menu}")
        self.assertEqual(out.count("wa.me"), 1)
        self.assertFalse(PendingAction.objects.exists())

    def test_with_no_support_contact_it_names_none(self):
        out, menu = self.reply_to(3, support=False)
        self.assertEqual(out, f"Sorry, I still don't understand. Choose from the menu below.\n\n{menu}")


class FixedRequestTests(SimpleTestCase):

    def test_only_a_short_whole_message_is_one(self):
        wanted = {"urgent": ("they stole my phone", "my account has been hacked", "report a fraud"),
                  "support": ("I need an agent", "customer service", "let me speak with customer care"),
                  "thanks": ("thanks very much o",), "verify": ("I wan verify my account",)}
        for kind, messages in wanted.items():
            for text in messages:
                with self.subTest(text=text):
                    self.assertEqual(understanding.fixed_request(text), kind)
        for text in ("agent 47 send 5k", "is this fraud", "how do I block a card", "upgrade",
                     "verify", "thanks, now send 2k", "I don't want to complain",
                     "talk to Ada", "0123456789", "my account"):
            with self.subTest(text=text):
                self.assertEqual(understanding.fixed_request(text), "")
