"""A customer who leaves mid-signup and comes back can finish it (6 Dec 2026).

Production: a new customer passed the Privacy Notice and reached the SMS code +
password page, left, and came back. The chat pointed them at the form above -
the original card, which WhatsApp always reopens on its FIRST page (it was sent
with flow_action=navigate). Tapping Continue answered PRIVACY_NOTICE with
VERIFY_PASSWORD, a route the published Flow refuses, and every tap showed
"Something went wrong. Try again later." (`wa_flow_off_route` in the logs).
Separately, a message typed at the password/BVN/address/PIN steps had no chat
branch and deleted the signup.
"""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from . import flows
from .flows import handle_flow_request, sign_onboarding_token
from .models import WaOnboarding
from .test_flow_e2e import FlowContractMixin

NEW_MSISDN = "2348099990001"
FLAGS = {"RESULT_SCREEN": True, "PRIVACY_SCREEN": True, "DETAILS_SCREEN": True,
         "VERIFY_PASSWORD_SCREEN": True}


def _ob(step, **payload):
    return WaOnboarding.objects.create(
        msisdn=NEW_MSISDN, step=step,
        payload={"details_form": True, "phone": "08077770009", **payload},
        expires_at=timezone.now() + timedelta(minutes=15))


@override_settings(WHATSAPP_FLOW=FLAGS)
class ReopenedSignupCardTests(FlowContractMixin, TestCase):
    def setUp(self):
        cache.clear()

    def submit_from(self, ob, screen, data=None):
        return handle_flow_request({"action": "data_exchange", "screen": screen,
                                    "flow_token": sign_onboarding_token(ob),
                                    "data": data or {}})

    def test_the_first_card_reopened_at_the_code_page_answers_a_routable_screen(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE, flow_screen=flows.VERIFY_PASSWORD)
        with patch("whatsapp.router.send_flow", return_value={"success": True}) as send, \
                self.assertNoLogs("whatsapp", level="ERROR"):
            resp = self.submit_from(ob, flows.PRIVACY_NOTICE)
        self.assertScreen(resp, standing_on=flows.PRIVACY_NOTICE)
        self.assertIn("Continue sign-up", str(resp))
        # A fresh card that asks the endpoint which page to open on.
        self.assertEqual(send.call_args.kwargs["on_open"], "data_exchange")
        ob.refresh_from_db()
        self.assertEqual(ob.step, flows.FLOW_VERIFY_PW_STATE)   # nothing lost
        # ...and opening it lands on the code + password page's opening twin:
        # WhatsApp refuses to open a form on VERIFY_PASSWORD itself (26 Dec 2026).
        with override_settings(WHATSAPP_FLOW={**FLAGS, "VERIFY_RESUME_SCREEN": True}):
            init = handle_flow_request({"action": "INIT", "flow_token": sign_onboarding_token(ob)})
        self.assertEqual(init["screen"], flows.VERIFY_RESUME)

    def test_the_first_card_reopened_before_the_form_was_filled_carries_on(self):
        ob = _ob(flows.FLOW_SIGNUP_STATE, flow_screen=flows.DETAILS_CHAIN)
        with patch("whatsapp.router.send_flow") as send:
            resp = self.submit_from(ob, flows.PRIVACY_NOTICE)
        self.assertScreen(resp, standing_on=flows.PRIVACY_NOTICE)
        self.assertEqual(resp["screen"], flows.DETAILS_CHAIN)
        send.assert_not_called()

    def test_an_ordinary_submit_is_untouched(self):
        ob = _ob(flows.FLOW_PRIVACY_STATE)
        resp = self.submit_from(ob, flows.PRIVACY_NOTICE)
        self.assertScreen(resp, standing_on=flows.PRIVACY_NOTICE)
        ob.refresh_from_db()
        self.assertEqual(ob.step, flows.FLOW_SIGNUP_STATE)


@override_settings(WHATSAPP_FLOW=FLAGS)
class ComingBackInTheChatTests(TestCase):
    def say(self, text):
        from .router import handle_inbound

        with patch("whatsapp.router.send_flow", return_value={"success": True}) as send, \
                patch("whatsapp.router.reply") as reply:
            handle_inbound(NEW_MSISDN, text)
        return send, "\n".join(str(c.args[1]) for c in reply.call_args_list)

    def test_a_returning_customer_gets_a_card_that_opens_where_they_were(self):
        _ob(flows.FLOW_VERIFY_PW_STATE, flow_screen=flows.VERIFY_PASSWORD)
        send, said = self.say("hi I want to continue")
        self.assertEqual(send.call_args.kwargs["on_open"], "data_exchange")
        self.assertIn("Continue sign-up", said)
        self.assertTrue(WaOnboarding.objects.filter(step=flows.FLOW_VERIFY_PW_STATE).exists())

    def test_a_message_at_a_later_step_no_longer_deletes_the_signup(self):
        for step in (flows.FLOW_PASSWORD_STATE, flows.FLOW_BVN_STATE,
                     flows.FLOW_ADDRESS_STATE, flows.FLOW_SIGNUP_PIN_STATE):
            with self.subTest(step=step):
                WaOnboarding.objects.all().delete()
                _ob(step)
                send, said = self.say("hello")
                self.assertTrue(WaOnboarding.objects.filter(step=step).exists())
                self.assertIn("Continue sign-up", said)
                self.assertNotIn("Reply *1* to create a new account", said)
