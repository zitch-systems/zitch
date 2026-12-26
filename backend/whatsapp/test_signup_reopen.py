"""Coming back to finish sign-up opens a page WhatsApp accepts (26 Dec 2026).

Production: "Continue sign-up" asked the endpoint which page to open on and was
answered VERIFY_PASSWORD. A form may only open on a page no other page leads to,
so WhatsApp refused it and reported the error, which the endpoint acknowledged
and never logged. On the same page, a refused password was explained only at the
very top, above the boxes, and one customer pressed Continue 19 times in a minute.
"""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from . import flows, providers
from .flows import handle_flow_request, sign_onboarding_token
from .models import WaMessageLog, WaOnboarding
from .test_flow_e2e import FlowContractMixin

NEW_MSISDN = "2348099990002"
FLAGS = {"RESULT_SCREEN": True, "PRIVACY_SCREEN": True, "DETAILS_SCREEN": True,
         "VERIFY_PASSWORD_SCREEN": True}
RESUME = {**FLAGS, "VERIFY_RESUME_SCREEN": True}
GOOD = "Sunny-day-42"


def _ob(step, **payload):
    return WaOnboarding.objects.create(
        msisdn=NEW_MSISDN, step=step,
        payload={"details_form": True, "phone": "08077770009", "first_name": "Ada",
                 "last_name": "Obi", "email": "ada@example.test", **payload},
        expires_at=timezone.now() + timedelta(minutes=15))


def _call(ob, action="INIT", screen="", data=None):
    return handle_flow_request({"action": action, "screen": screen, "data": data or {},
                                "flow_token": sign_onboarding_token(ob)})


def _roots():
    routes = flows._screen_routes()
    return set(routes) - {t for ts in routes.values() for t in ts}


class ReopenTests(FlowContractMixin, TestCase):
    def setUp(self):
        cache.clear()

    @override_settings(WHATSAPP_FLOW=RESUME)
    def test_the_code_page_opens_on_its_own_opening_page(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE, flow_screen=flows.VERIFY_PASSWORD)
        page = _call(ob)
        self.assertEqual(page["screen"], flows.VERIFY_RESUME)
        self.assertIn(flows.VERIFY_RESUME, _roots())
        self.assertScreen(page)

    @override_settings(WHATSAPP_FLOW=RESUME)
    def test_a_refusal_stays_on_the_page_it_was_sent_from(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE, flow_screen=flows.VERIFY_PASSWORD)
        _call(ob)
        for page in (flows.VERIFY_RESUME, flows.VERIFY_PASSWORD):
            with self.subTest(page=page):
                resp = _call(ob, "data_exchange", page,
                             {"phone_code": "123456", "password": "short", "confirm_password": "short"})
                self.assertEqual(resp["screen"], page)

    @override_settings(WHATSAPP_FLOW=RESUME)
    def test_the_reopened_page_goes_on_with_the_right_code(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE, flow_screen=flows.VERIFY_PASSWORD,
                 phone_code_hash=make_password("123456"), phone_code_attempts=0,
                 phone_code_exp=(timezone.now() + timedelta(minutes=10)).isoformat())
        _call(ob)
        with self.assertNoLogs("whatsapp", level="ERROR"):
            resp = _call(ob, "data_exchange", flows.VERIFY_RESUME,
                         {"phone_code": "123456", "password": GOOD, "confirm_password": GOOD})
        self.assertScreen(resp, standing_on=flows.VERIFY_RESUME)
        self.assertEqual(resp["screen"], flows.PIN_CHAIN)

    @override_settings(WHATSAPP_FLOW=FLAGS)
    def test_until_the_page_is_published_it_opens_on_the_details_form(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE, flow_screen=flows.VERIFY_PASSWORD,
                 phone_verified_flow=True)
        page = _call(ob)
        self.assertEqual(page["screen"], flows.SIGNUP_DETAILS)
        self.assertIn("new code", page["data"]["error"])
        ob.refresh_from_db()
        # A different number may be typed now, so the old proof is gone.
        self.assertNotIn("phone_verified_flow", ob.payload)
        with patch("whatsapp.router.send_onboarding_phone_code", return_value=True):
            resp = _call(ob, "data_exchange", flows.SIGNUP_DETAILS,
                         {"first_name": "Ada", "last_name": "Obi", "phone": "08077770009",
                          "email": "ada@example.test"})
        self.assertScreen(resp, standing_on=flows.SIGNUP_DETAILS)
        self.assertEqual(resp["screen"], flows.VERIFY_PASSWORD)

    @override_settings(WHATSAPP_FLOW=FLAGS)
    def test_every_early_step_opens_on_a_page_whatsapp_accepts(self):
        for step, standing in ((flows.FLOW_PRIVACY_STATE, ""),
                               (flows.FLOW_SIGNUP_STATE, flows.DETAILS_CHAIN),
                               (flows.FLOW_SIGNUP_STATE, flows.SIGNUP_CHAIN),
                               (flows.FLOW_PHONE_STATE, flows.SIGNUP_PHONE),
                               (flows.FLOW_PHONE_CODE_STATE, flows.SIGNUP_PHONE_CODE),
                               (flows.FLOW_VERIFY_PW_STATE, flows.VERIFY_PASSWORD),
                               (flows.FLOW_PASSWORD_STATE, flows.SIGNUP_PASSWORD),
                               (flows.FLOW_PIN_STATE, flows.PIN_CHAIN),
                               (flows.FLOW_PIN_STATE, flows.PIN_RETRY)):
            with self.subTest(step=step, standing=standing):
                WaOnboarding.objects.all().delete()
                ob = _ob(step, flow_screen=standing)
                page = _call(ob)
                self.assertIn(page["screen"], _roots())
                self.assertScreen(page)
                ob.refresh_from_db()
                if page["screen"] != flows.PRIVACY_NOTICE:
                    self.assertEqual(ob.payload["flow_screen"], page["screen"])

    @override_settings(WHATSAPP_FLOW=FLAGS)
    def test_a_half_confirmed_pin_starts_again(self):
        ob = _ob(flows.FLOW_PIN_STATE, flow_screen=flows.PIN_CHAIN,
                 flow_pin_hash=make_password("482915"))
        self.assertEqual(_call(ob)["screen"], flows.PIN_SCREEN)
        ob.refresh_from_db()
        self.assertNotIn("flow_pin_hash", ob.payload)

    @override_settings(WHATSAPP_FLOW=FLAGS)
    def test_a_refusal_also_pops_up_where_the_customer_is(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE, flow_screen=flows.VERIFY_PASSWORD)
        resp = _call(ob, "data_exchange", flows.VERIFY_PASSWORD,
                     {"phone_code": "123456", "password": "sunshine!", "confirm_password": "sunshine!"})
        self.assertEqual(resp["data"]["error_message"], "Your password must include a number")
        self.assertIn("must include a number", resp["data"]["error"])
        resp = _call(ob, "data_exchange", flows.VERIFY_PASSWORD, {"resend": True})
        if not resp["data"]["error"]:
            self.assertNotIn("error_message", resp["data"])

    @override_settings(WHATSAPP_FLOW=FLAGS)
    def test_an_error_whatsapp_reports_is_logged_without_its_text(self):
        with self.assertLogs("whatsapp", level="ERROR") as logs:
            resp = handle_flow_request({
                "action": "INIT", "screen": "VERIFY_PASSWORD", "flow_token": "x",
                "data": {"error": "invalid-screen-transition", "error_message": "secret words"}})
        self.assertEqual(resp, {"data": {"acknowledged": True}})
        self.assertIn("invalid-screen-transition", "\n".join(logs.output))
        self.assertNotIn("secret words", "\n".join(logs.output))


class ConsoleShowsButtonsTests(TestCase):
    def out(self):
        return list(WaMessageLog.objects.filter(direction=WaMessageLog.OUT)
                    .values_list("text", "processing_error"))

    def test_a_link_button_is_recorded_without_its_link(self):
        with patch("whatsapp.providers._send_payload", return_value={"success": True}):
            providers.send_cta_url(NEW_MSISDN, "Next, verify your identity.",
                                   "https://api.example.test/s/abc123secret", cta="Continue")
        [(text, error)] = self.out()
        self.assertIn("Next, verify your identity.", text)
        self.assertIn("[button: Continue]", text)
        self.assertNotIn("abc123secret", text)
        self.assertEqual(error, "")

    def test_a_form_card_is_recorded_and_a_failed_one_says_so(self):
        for ok in (True, False):
            with patch("whatsapp.providers._send_payload",
                       return_value={"success": ok, **({} if ok else {"error_code": "131009"})}):
                providers.send_flow(NEW_MSISDN, "tok-secret", "Continue sign-up", "Pick up.",
                                    flows.PIN_SCREEN, {}, cta="Continue sign-up")
        rows = self.out()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("[button: Continue sign-up]" in t and "tok-secret" not in t for t, _ in rows))
        self.assertEqual(sorted(e for _, e in rows), ["", "131009"])
