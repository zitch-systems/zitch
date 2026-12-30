"""A number that tapped Create account and left before finishing the form.

30 Dec 2026: "continue" and "I'm stuck" were answered with "fill the form above", which
points at a card that reopens on its first page or, after 15 minutes, not at all. And
only a customer who already had an account was ever reminded.
"""
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import flows, router, signup_reminder, understanding
from .models import (ConversationState, SignupFormStart, WaMessageLog, WaOnboarding,
                     WhatsAppLink)

User = get_user_model()
NUMBER = "2348099990011"
NOON = datetime(2026, 12, 28, 12, 0, tzinfo=ZoneInfo("Africa/Lagos"))
FLAGS = {"RESULT_SCREEN": True, "PRIVACY_SCREEN": True, "DETAILS_SCREEN": True,
         "VERIFY_PASSWORD_SCREEN": True}


class GoOnWordsTests(SimpleTestCase):

    def test_what_people_type_when_they_want_to_go_on(self):
        for said in ("continue", "Continue please", "resume", "I want to continue", "hi I want to continue",
                     "how do I continue", "continue my registration", "let me finish my sign up",
                     "I'm stuck", "Im stuck", "am stuck", "I dey stuck", "stuck", "where did I stop?",
                     "where I stop", "what next?", "what's next", "wetin next", "next step", "proceed", "what should I do now"):
            with self.subTest(said=said):
                self.assertTrue(understanding.wants_to_go_on(said))

    def test_other_messages_are_left_alone(self):
        for said in ("", "hi", "menu", "send 5k to Ada", "my money is stuck", "transfer stuck",
                     "continue the transfer to Ada", "next week", "what next for my 5k", "stop"):
            with self.subTest(said=said):
                self.assertFalse(understanding.wants_to_go_on(said))


@override_settings(WHATSAPP_FLOW=FLAGS)
class _Base(TestCase):

    def setUp(self):
        cache.clear()
        self.enterContext(patch("whatsapp.router.flows_live", return_value=True))
        self.form = self.enterContext(patch("whatsapp.router.send_flow", return_value={"success": True}))
        self.reply = self.enterContext(patch("whatsapp.router.reply"))
        self.buttons = self.enterContext(patch("whatsapp.router.reply_buttons"))

    def say(self, text):
        for sent in (self.form, self.reply, self.buttons):
            sent.reset_mock()
        router.handle_inbound(NUMBER, text)
        return "\n".join(str(c.args[1]) for c in self.reply.call_args_list)

    def at(self, step, minutes=15, **payload):
        WaOnboarding.objects.all().delete()
        return WaOnboarding.objects.create(msisdn=NUMBER, step=step, payload=payload,
                                           expires_at=timezone.now() + timedelta(minutes=minutes))


class FormStillOpenTests(_Base):

    def test_any_message_brings_a_fresh_button(self):
        for step in (flows.FLOW_PRIVACY_STATE, flows.FLOW_SIGNUP_STATE):
            for text in ("continue", "I'm stuck", "hello?", "Link has expired"):
                with self.subTest(step=step, text=text):
                    self.at(step)
                    said = self.say(text)
                    self.form.assert_called_once()
                    self.assertEqual(self.form.call_args.kwargs["on_open"], "data_exchange")
                    self.assertIn("Tap *Continue sign-up*", said)
                    self.assertNotIn("form above", said)
                    self.assertEqual(WaOnboarding.objects.get().step, step)

    def test_the_fresh_button_opens_the_page_they_were_on(self):
        for step, page in ((flows.FLOW_PRIVACY_STATE, flows.PRIVACY_NOTICE),
                           (flows.FLOW_SIGNUP_STATE, flows.SIGNUP_DETAILS)):
            with self.subTest(step=step):
                ob = self.at(step, **({"details_form": True} if step == flows.FLOW_SIGNUP_STATE else {}))
                opened = flows.handle_flow_request(
                    {"action": "INIT", "flow_token": flows.sign_onboarding_token(ob)})
                self.assertEqual(opened["screen"], page)

    def test_nothing_is_called_saved_when_nothing_was_entered(self):
        self.at(flows.FLOW_SIGNUP_STATE)
        said = self.say("continue")
        self.assertNotIn("saved", self.form.call_args.kwargs["body"])
        self.assertNotIn("Where you are", said)
        self.at(flows.FLOW_PHONE_STATE, first_name="Ada", last_name="Obi", email="ada@example.test")
        said = self.say("continue")
        self.assertIn("saved", self.form.call_args.kwargs["body"])
        self.assertIn("✅ Your name", said)


class FormClosedTests(_Base):
    """The form works for 15 minutes. After that its button is dead."""

    def left(self, **ago):
        SignupFormStart.objects.update_or_create(
            msisdn=NUMBER, defaults={"opened_at": timezone.now() - timedelta(**(ago or {"hours": 2}))})
        self.at(flows.FLOW_SIGNUP_STATE, minutes=-60)

    def test_opening_the_form_is_remembered(self):
        self.say("create account")
        self.assertAlmostEqual(SignupFormStart.objects.get(msisdn=NUMBER).opened_at, timezone.now(),
                               delta=timedelta(seconds=30))

    def test_a_form_that_could_not_be_sent_is_not(self):
        self.form.return_value = {"success": False}
        self.say("create account")
        self.assertFalse(SignupFormStart.objects.exists())

    def test_continue_opens_a_new_form_straight_away(self):
        for text in ("continue", "I'm stuck", "Link has expired", "e no gree open"):
            with self.subTest(text=text):
                self.left()
                self.say(text)
                self.form.assert_called_once()
                self.buttons.assert_not_called()

    def test_it_still_does_after_another_message_in_between(self):
        self.left()
        self.say("hi")
        self.form.assert_not_called()
        self.say("continue")
        self.form.assert_called_once()

    def test_not_for_a_number_that_never_opened_one_or_did_long_ago(self):
        self.say("continue")
        self.form.assert_not_called()
        self.left(hours=25)
        self.say("continue")
        self.form.assert_not_called()

    def test_every_message_is_answered_when_the_record_cannot_be_read_or_kept(self):
        from django.db import DatabaseError

        with patch.object(SignupFormStart.objects, "filter", side_effect=DatabaseError), \
                patch.object(SignupFormStart.objects, "update_or_create", side_effect=DatabaseError):
            self.say("continue")
            self.buttons.assert_called_once()
            self.say("cancel")
            self.buttons.assert_called_once()
            self.at(flows.FLOW_SIGNUP_STATE)
            self.assertIn("cancelled", self.say("cancel"))
            self.say("create account")
            self.form.assert_called_once()

    def test_not_while_support_has_the_chat(self):
        self.left()
        ConversationState.objects.create(msisdn=NUMBER, status=ConversationState.HUMAN)
        self.say("continue")
        self.form.assert_not_called()


class FormReminderTests(TestCase):

    def setUp(self):
        cache.clear()
        self.enterContext(patch("whatsapp.router.flows_live", return_value=True))
        self.send = self.enterContext(patch("whatsapp.providers.send_buttons",
                                            return_value={"success": True}))
        SignupFormStart.objects.create(msisdn=NUMBER, opened_at=NOON)
        self.wrote(NOON)

    def wrote(self, at, text="create account"):
        row = WaMessageLog.objects.create(msisdn=NUMBER, direction=WaMessageLog.IN, text=text,
                                          processed_at=at)
        WaMessageLog.objects.filter(pk=row.pk).update(created=at)

    def run_at(self, **after):
        with patch("django.utils.timezone.now", return_value=NOON + timedelta(**after)):
            return signup_reminder.send_forms_due()

    def test_one_goes_an_hour_after_they_stop_with_the_create_account_button(self):
        self.assertEqual(self.run_at(minutes=59), 0)
        self.assertEqual(self.run_at(minutes=61), 1)
        msisdn, body, buttons = self.send.call_args.args
        self.assertEqual((msisdn, buttons), (NUMBER, [("create account", "Create account")]))
        self.assertEqual(body, "You started opening your Zitch account. Tap Create account to finish.")
        self.assertIn("[button: Create account]",
                      WaMessageLog.objects.get(direction=WaMessageLog.OUT).text)

    def test_never_a_second_one(self):
        self.run_at(minutes=61)
        SignupFormStart.objects.update(opened_at=NOON + timedelta(hours=2))
        self.assertEqual(self.run_at(hours=5), 0)
        self.assertEqual(self.send.call_count, 1)

    def test_someone_still_chatting_or_filling_it_in_is_not_interrupted(self):
        self.wrote(NOON + timedelta(minutes=50), "hi")
        self.assertEqual(self.run_at(minutes=61), 0)
        ob = WaOnboarding.objects.create(msisdn=NUMBER, step=flows.FLOW_SIGNUP_STATE,
                                         expires_at=NOON + timedelta(minutes=125))
        self.assertEqual(self.run_at(minutes=115), 0)
        ob.delete()
        self.assertEqual(self.run_at(minutes=115), 1)

    def test_not_to_a_number_that_has_an_account(self):
        user = User.objects.create(username="u", phone="08099990011")
        self.assertEqual(self.run_at(minutes=61), 0)
        User.objects.update(phone="08030000000")
        WhatsAppLink.objects.create(user=user, wa_msisdn=NUMBER, status=WhatsAppLink.ACTIVE)
        self.assertEqual(self.run_at(minutes=61), 0)

    def test_not_to_someone_who_chose_to_sign_in_instead(self):
        from .login_flow import STATES

        WaOnboarding.objects.create(msisdn=NUMBER, step=STATES[0], expires_at=NOON)
        self.assertEqual(self.run_at(minutes=61), 0)

    def test_not_after_cancel(self):
        with patch("whatsapp.router.reply"):
            for live in (True, False):
                with self.subTest(form_still_open=live):
                    SignupFormStart.objects.update(opened_at=NOON)
                    WaOnboarding.objects.all().delete()
                    if live:
                        WaOnboarding.objects.create(msisdn=NUMBER, step=flows.FLOW_SIGNUP_STATE,
                                                    expires_at=timezone.now() + timedelta(minutes=5))
                    with patch("whatsapp.router._send_welcome"):
                        router.handle_inbound(NUMBER, "cancel")
                    self.assertIsNone(SignupFormStart.objects.get().opened_at)
                    self.assertEqual(self.run_at(minutes=90), 0)

    def test_not_to_someone_who_ever_said_stop_nor_while_support_has_the_chat(self):
        self.wrote(NOON - timedelta(days=9), "Stop.")
        self.assertEqual(self.run_at(minutes=61), 0)
        WaMessageLog.objects.filter(text="Stop.").delete()
        ConversationState.objects.create(msisdn=NUMBER, status=ConversationState.HUMAN)
        self.assertEqual(self.run_at(minutes=61), 0)

    def test_not_at_night_nor_after_whatsapps_24_hours(self):
        SignupFormStart.objects.update(opened_at=NOON + timedelta(hours=9, minutes=30))
        self.wrote(NOON + timedelta(hours=9, minutes=30), "hi")
        self.assertEqual(self.run_at(hours=10, minutes=31), 0)      # 22:31
        self.assertEqual(self.run_at(hours=19, minutes=5), 1)       # 07:05
        SignupFormStart.objects.update(attempts=0, sent_at=None)
        self.assertEqual(self.run_at(hours=33, minutes=30), 0)

    def test_a_clear_refusal_is_tried_again_and_an_unclear_one_is_not(self):
        self.send.return_value = {"success": False, "uncertain": False, "error_code": 131000}
        self.assertEqual(self.run_at(minutes=61), 0)
        self.assertEqual(self.run_at(minutes=62), 0)
        self.assertEqual(self.send.call_count, 1)
        self.send.return_value = {"success": False, "uncertain": True}
        self.assertEqual(self.run_at(minutes=67), 0)
        self.assertEqual(self.run_at(minutes=90), 0)
        self.assertEqual(self.send.call_count, 2)

    def test_erasing_the_customer_erases_the_row(self):
        from compliance.services import erase_user_data

        user = User.objects.create(username="gone", phone="08030000001")
        WhatsAppLink.objects.create(user=user, wa_msisdn=NUMBER, status=WhatsAppLink.ACTIVE)
        erase_user_data(user)
        self.assertFalse(SignupFormStart.objects.exists())
