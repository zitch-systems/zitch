""""I speak Hausa" is remembered, and the guiding lines follow (28 Dec 2026).

The owner approved all four languages, so they are on unless ``wa_guidance_languages`` says
otherwise. One that is off is answered honestly in English, and what a customer agrees to
stays in English either way.
"""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from accounts.models import User

from . import guidance, router
from .flows import FLOW_FORM_STATE, FLOW_SIGNUP_STATE
from .models import ConversationState, PendingAction, SystemSetting, WaOnboarding
from .test_flows import MSISDN
from .test_short_messages import ShortMessageCase
from .test_sign_in_entry import MSISDN as NEW_NUMBER, SignInEntryBase
from .test_signup_web import MSISDN as SIGNING_UP, _LinkBase

HONEST = "I can only reply in English for now."
WITH_CHOICES = HONEST + " Please choose an option below."
KEYS = {"switched", "welcome", "menu", "signup", "not_understood", "link", "waiting", "handover"}


def chosen(msisdn):
    return ConversationState.objects.get(msisdn=msisdn).language


class WordingTests(SimpleTestCase):

    def test_every_language_has_every_line(self):
        self.assertEqual(set(guidance.TEXTS), {"pcm", "ha", "yo", "ig"})
        for code, lines in guidance.TEXTS.items():
            with self.subTest(code=code):
                self.assertEqual(set(lines), KEYS)
                self.assertTrue(all(lines.values()))
                self.assertFalse([v for v in lines.values() if "₦" in v or "PIN" in v])


class OffMixin:
    """Every language off: the honest English answers."""

    def setUp(self):
        super().setUp()
        SystemSetting.set(guidance.SETTING, "off")


class AsReleasedTests(ShortMessageCase):

    def test_all_four_are_on_until_the_setting_says_otherwise(self):
        for text, code in (("I speak Hausa", "ha"), ("yoruba please", "yo"), ("Igbo", "ig"),
                           ("abeg use pidgin", "pcm")):
            with self.subTest(text=text):
                self.assertTrue(self.say(text).startswith(guidance.TEXTS[code]["switched"]))
                self.assertIn(guidance.TEXTS[code]["menu"], self.say("menu"))
        self.assertTrue(self.say("english please").startswith("Okay, we'll use English."))
        self.assertIn("what would you like to do?", self.say("menu"))


class ConnectedTests(OffMixin, ShortMessageCase):

    def test_the_choice_is_kept_and_the_answer_is_honest(self):
        for text, code in (("I speak Hausa", "ha"), ("yoruba please", "yo"), ("Igbo", "ig"),
                           ("abeg use pidgin", "pcm")):
            with self.subTest(text=text):
                out = self.say(text)
                self.assertEqual(out, f"{WITH_CHOICES}\n\n{router.menu_text(header=False)}")
                self.assertEqual(chosen(MSISDN), code)

    def test_no_english_is_answered_the_same_way(self):
        self.assertTrue(self.say("I no sabi english").startswith(WITH_CHOICES))

    def test_english_switches_back(self):
        self.say("I speak Hausa")
        self.assertTrue(self.say("english please").startswith("Okay, we'll use English."))
        self.assertEqual(chosen(MSISDN), "en")

    def test_an_open_payment_or_form_is_not_touched(self):
        for step in ((), ("transfer", FLOW_FORM_STATE, {"pin_attempts": 0}),
                     ("transfer", "amount", {"account": "9727326728"}),
                     ("clarify", "answer", {"text": "send 2k", "question": "Who to?", "rounds": 1})):
            with self.subTest(step=step):
                pa = self.open(*step)
                before = dict(pa.payload)
                self.assertEqual(self.say("I speak Hausa"), HONEST)
                self.assertEqual(PendingAction.objects.get(pk=pa.pk).payload, before)
                self.assertEqual(chosen(MSISDN), "ha")
                ConversationState.objects.all().delete()

    def test_a_language_name_alone_is_left_to_the_open_step(self):
        self.open("transfer", FLOW_FORM_STATE, {"pin_attempts": 0})
        self.assertNotIn(HONEST, self.say("Yoruba"))
        self.assertFalse(ConversationState.objects.filter(language="yo").exists())

    def test_an_approved_language_is_used_for_the_guiding_lines_only(self):
        SystemSetting.set(guidance.SETTING, "ha, xx")
        out = self.say("I speak Hausa")
        self.assertTrue(out.startswith(guidance.TEXTS["ha"]["switched"]))
        self.assertIn(guidance.TEXTS["ha"]["menu"], self.say("menu"))
        self.assertTrue(self.say("qwerty zxcv plm").startswith(guidance.TEXTS["ha"]["not_understood"]))
        pa = self.open()
        self.assertIn("Your payment is still waiting", self.say("when?"))
        self.assertTrue(self.is_open(pa))

    def test_no_english_lists_only_the_approved_languages(self):
        SystemSetting.set(guidance.SETTING, "ha pcm")
        self.assertTrue(self.say("I no sabi english").startswith(
            "Which language would you like? Reply *Pidgin* or *Hausa*."))

    def test_a_language_that_is_not_approved_stays_in_english(self):
        SystemSetting.set(guidance.SETTING, "ha")
        self.assertTrue(self.say("I speak Yoruba").startswith(WITH_CHOICES))
        self.assertIn("what would you like to do?", self.say("menu"))


SWITCH_BACK = "Reply *English* to switch back."
ENGLISH_AGAIN = ("English", "english please", "ENGLISH PLS", "return to english", "stop hausa",
                 "no hausa")


class SwitchBackTests(ShortMessageCase):

    def test_switching_a_language_on_says_how_to_switch_back(self):
        for code, text in (("ha", "I speak Hausa"), ("yo", "speak yoruba"), ("ig", "igbo"),
                           ("pcm", "abeg yarn pidgin")):
            with self.subTest(code=code):
                out = self.say(text)
                self.assertTrue(out.startswith(f"{guidance.TEXTS[code]['switched']}\n{SWITCH_BACK}"))

    def test_english_in_every_state_keeps_what_is_open(self):
        for step in ((), ("transfer", "pin", {"app_approval_only": True}),
                     ("transfer", router.FLOW_PIN_STATE, {"amount": "5000", "pin_attempts": 0}),
                     ("unlock", router.FLOW_PIN_STATE, {"resume": "balance", "pin_attempts": 0}),
                     ("setpin", router.FLOW_PIN_STATE, {"pin_attempts": 0}),
                     ("transfer", FLOW_FORM_STATE, {"pin_attempts": 0}),
                     ("transfer", "amount", {"account": "9727326728"}),
                     ("transfer", router.EXECUTING_STATE, {"amount": "5000"}),
                     ("beneficiary", router.BENEFICIARY_NAME_STATE, {"id": 1}),
                     ("clarify", "answer", {"text": "send 2k", "question": "Who to?", "rounds": 1})):
            for text in ENGLISH_AGAIN:
                with self.subTest(step=step[:2], text=text):
                    PendingAction.objects.all().delete()
                    pa = self.open(*step) if step else None
                    guidance.choose(MSISDN, "ha")
                    self.assertTrue(self.say(text).startswith(guidance.ENGLISH), text)
                    self.assertEqual(chosen(MSISDN), "en")
                    if pa:
                        self.assertEqual(PendingAction.objects.get(pk=pa.pk).payload, pa.payload)

    def test_the_translated_not_understood_line_has_no_english_heading(self):
        self.say("I speak Hausa")
        out = self.say("qwerty zxcv plm")
        self.assertEqual(out, f"{guidance.TEXTS['ha']['not_understood']}\n\n"
                              f"{router.menu_text(header=False)}")


class SwitchBackWhileSigningUpTests(_LinkBase):

    def test_english_is_heard_before_the_sign_up_reminder(self):
        User.objects.filter(pk=self.user.pk).update(transaction_pin="", bvn_verified=False)
        for text in ENGLISH_AGAIN:
            with self.subTest(text=text):
                cache.clear()
                guidance.choose(SIGNING_UP, "ha")
                router.handle_inbound(SIGNING_UP, text)
                self.assertEqual(chosen(SIGNING_UP), "en")


class SwitchBackWhileSigningInTests(SignInEntryBase):

    def test_english_does_not_end_a_sign_in(self):
        self.account()
        self.say("i have an account")
        ob = WaOnboarding.objects.get()
        for text in ENGLISH_AGAIN:
            with self.subTest(text=text):
                guidance.choose(NEW_NUMBER, "ha")
                self.say(text)
                self.assertIn(guidance.ENGLISH, str((self.texts, self.cards)))
                self.assertEqual(chosen(NEW_NUMBER), "en")
                self.assertEqual(WaOnboarding.objects.get().step, ob.step)


class NotConnectedTests(OffMixin, SignInEntryBase):

    def test_the_two_choices_come_with_the_honest_line(self):
        self.say("I speak Hausa")
        [(body, buttons, _kw)] = self.buttons
        self.assertEqual(body, WITH_CHOICES)
        self.assertEqual([title for _, title in buttons], ["Create account", "I have an account"])
        self.assertEqual(chosen(NEW_NUMBER), "ha")

    def test_an_approved_language_welcomes_in_it(self):
        SystemSetting.set(guidance.SETTING, "ha")
        self.say("I speak Hausa")
        self.assertTrue(self.buttons[0][0].startswith(guidance.TEXTS["ha"]["switched"]))
        self.say("Link has expired")
        self.assertEqual(self.buttons[0][0], guidance.TEXTS["ha"]["welcome"])
        self.say("hello")
        self.assertTrue(self.buttons[0][0].startswith(guidance.TEXTS["ha"]["welcome"]))

    def test_while_a_form_is_open_the_same_form_comes_back(self):
        ob = WaOnboarding.objects.create(msisdn=NEW_NUMBER, step=FLOW_SIGNUP_STATE, payload={"x": 1},
                                         expires_at=timezone.now() + timedelta(minutes=20))
        with patch.object(router, "send_signup_resume", return_value=True) as form:
            self.say("I speak Hausa")
        self.assertEqual(form.call_args.args[1], HONEST)
        ob.refresh_from_db()
        self.assertEqual((ob.step, ob.payload), (FLOW_SIGNUP_STATE, {"x": 1}))

    def test_while_signing_in_the_sign_in_form_comes_back(self):
        self.account()
        self.say("i have an account")
        step = WaOnboarding.objects.get().step
        cache.clear()                   # a minute later: the card may be sent again
        self.say("I speak Hausa")
        self.assertTrue(self.cards[0]["body"].startswith(HONEST))
        self.assertEqual(self.sms, [])
        self.assertEqual(WaOnboarding.objects.get().step, step)


class SigningUpTests(OffMixin, _LinkBase):

    def test_registering_goes_on_from_the_same_page(self):
        router.handle_inbound(SIGNING_UP, "I speak Hausa.")
        self.assertEqual(self.cta.call_args.args[1],
                         HONEST + "\n\nTap Continue to finish signing up.")
        self.assertEqual(chosen(SIGNING_UP), "ha")

    def test_an_approved_language_is_used_for_the_nudge(self):
        SystemSetting.set(guidance.SETTING, "ha")
        router.handle_inbound(SIGNING_UP, "I speak Hausa.")
        router.handle_inbound(SIGNING_UP, "can I use the bank now?")
        self.assertEqual(self.cta.call_args.args[1], guidance.TEXTS["ha"]["signup"])
