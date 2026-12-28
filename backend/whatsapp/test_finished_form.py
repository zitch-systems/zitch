"""A finished form tapped again says so (28 Dec 2026).

Production: a customer finished a form and tapped its button three more times. The
endpoint answered with the outcome page, WhatsApp opens a form only on a page no
other page leads to, and each tap ended on its own "Something went wrong".

Meta's answer for this is HTTP 427 with `error_msg`: the sentence is shown and the
button is switched off for good. So it is only for a button that can never work
again, and a card sent later must not carry the same token.
"""
import base64
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from . import flows, router
from .models import PendingAction, WaOnboarding, WhatsAppLink
from .test_flow_e2e import FlowContractMixin

MSISDN = "2348099990003"
KEY, IV = b"k" * 16, b"i" * 12
FLAGS = {"RESULT_SCREEN": True, "DETAILS_SCREEN": True, "VERIFY_PASSWORD_SCREEN": True,
         "VERIFY_RESUME_SCREEN": True}


@override_settings(WHATSAPP_FLOW=FLAGS, WHATSAPP={"MODE": "sandbox", "TOKEN": "", "PHONE_NUMBER_ID": ""})
class FinishedFormTests(FlowContractMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="08099990003", phone="08099990003", email="ada@example.test",
            first_name="Ada")
        self.balance = Decimal("50000")
        self.enterContext(patch("whatsapp.router._fresh_wallet_balance",
                                side_effect=lambda user: self.balance))
        self.link = WhatsAppLink.objects.create(
            user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)

    def post(self, token, action="INIT", data=None):
        """What Meta gets back: the HTTP status and the decrypted reply."""
        payload = {"action": action, "screen": "", "data": data or {}, "flow_token": token}
        with patch("whatsapp.flows_crypto.decrypt_request", return_value=(payload, KEY, IV)):
            resp = self.client.post("/webhooks/whatsapp/flow", data="{}",
                                    content_type="application/json")
        self.assertEqual(resp["Content-Type"], "text/plain")
        flipped = bytes(b ^ 0xFF for b in IV)
        plain = AESGCM(KEY).decrypt(flipped, base64.b64decode(resp.content), None)
        return resp.status_code, json.loads(plain)

    def assertSwitchedOff(self, token):
        status, body = self.post(token)
        self.assertEqual(status, 427, body)
        self.assertEqual(set(body), {"error_msg"})
        self.assertTrue(body["error_msg"])
        self.assertNotIn("*", body["error_msg"])
        return body["error_msg"]

    def assertStaysOn(self, token):
        status, body = self.post(token)
        self.assertEqual(status, 200, body)
        self.assertNotIn("error_msg", body)
        return body

    def sign_up(self, step=flows.FLOW_PIN_STATE, minutes=15, **payload):
        return WaOnboarding.objects.create(
            msisdn="2348099990004", step=step, payload=payload,
            expires_at=timezone.now() + timedelta(minutes=minutes))

    def action(self, state=flows.FLOW_PIN_STATE, action_type="transfer", minutes=5, **payload):
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type=action_type, state=state,
            payload={"amount": "1000", "pin_attempts": 0, **payload},
            expires_at=timezone.now() + timedelta(minutes=minutes))

    # --- forms that are over ------------------------------------------------ #
    def test_a_finished_sign_up_form_says_it_is_finished(self):
        ob = self.sign_up()
        token = flows.sign_onboarding_token(ob)
        ob.delete()                                 # what finishing the sign-up does
        text = self.assertSwitchedOff(token)
        self.assertIn("finished", text)
        self.assertIn("chat", text)
        self.assertNotIn("start again", text)       # their sign-up is done

    def test_a_finished_verification_form_says_it_is_finished(self):
        pa = self.action(flows.FLOW_ID_STATE, "kyc", id_kind="BVN")
        token = flows.sign_identity_token(pa)
        pa.delete()
        self.assertIn("finished", self.assertSwitchedOff(token))

    def test_a_finished_payment_shows_how_it_ended(self):
        pa = self.action()
        token = flows.sign_flow_token(pa)
        pa.delete()
        self.assertIn("request has ended", self.assertSwitchedOff(token))
        with patch("whatsapp.flows._refresh_recorded_result",
                   return_value=flows._result_screen("*Payment successful*", status="success")):
            self.assertEqual(self.assertSwitchedOff(token), "Payment successful")

    def test_a_payment_already_approved_is_switched_off(self):
        pa = self.action()
        token = flows.sign_flow_token(pa)
        PendingAction.objects.filter(pk=pa.pk).update(state=router.EXECUTING_STATE)
        self.assertSwitchedOff(token)

    def test_a_payment_the_balance_no_longer_covers_says_so(self):
        """Opening the card clears the payment, so there is nothing left to tap for."""
        token = flows.sign_flow_token(self.action())
        self.balance = Decimal("10")
        text = self.assertSwitchedOff(token)
        self.assertIn("Insufficient balance", text)
        self.assertIn("You were not charged", text)

    def test_an_ended_sign_in_is_switched_off(self):
        from .login_flow import CODE_STATE, _token

        ob = self.sign_up(CODE_STATE, user_id=self.user.pk, credentials="c" * 64, nonce="n1")
        old = _token(ob)
        ob.payload["nonce"] = "n2"                  # a newer sign-in on the same record
        ob.save(update_fields=["payload"])
        self.assertIn("finished", self.assertSwitchedOff(old))

    # --- buttons that must keep working -------------------------------------- #
    def test_a_live_payment_still_opens_its_pin_page(self):
        body = self.assertStaysOn(flows.sign_flow_token(self.action()))
        self.assertEqual(body["screen"], flows.PIN_SCREEN)

    def test_a_record_that_can_be_used_again_is_never_switched_off(self):
        """A later card for the same record carries the same token."""
        ob = self.sign_up("first_name")
        self.assertStaysOn(flows.sign_onboarding_token(ob))
        self.assertStaysOn(flows.sign_flow_token(self.action("amount")))

    def test_an_expired_sign_up_starts_again_on_a_new_token(self):
        ob = self.sign_up(minutes=-1)
        old = flows.sign_onboarding_token(ob)
        self.assertSwitchedOff(old)
        with patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.send_flow", return_value={"success": True}) as send, \
             patch("whatsapp.router.reply"), \
             patch("whatsapp.providers._send_payload", return_value={"success": True}):
            router.handle_inbound("2348099990004", "create account")
        self.assertTrue(send.called)
        self.assertNotEqual(send.call_args.args[1], old)

    def test_an_expired_payment_starts_again_on_a_new_token(self):
        old = self.action(minutes=-1)
        token = flows.sign_flow_token(old)
        self.assertSwitchedOff(token)
        fresh = router._new_flow(self.user, MSISDN, "transfer", flows.FLOW_FORM_STATE)
        self.assertNotEqual(flows.sign_flow_token(fresh), token)

    def test_our_own_fault_leaves_the_button_working(self):
        token = flows.sign_flow_token(self.action())
        with patch("whatsapp.flows.handle_flow_request", side_effect=RuntimeError("boom")):
            self.assertStaysOn(token)

    def test_a_form_being_filled_in_still_gets_its_page(self):
        pa = self.action()
        token = flows.sign_flow_token(pa)
        pa.delete()
        status, body = self.post(token, "data_exchange", {"pin": "1234"})
        self.assertEqual((status, body["screen"]), (200, flows.RESULT_SCREEN))

    def test_a_token_that_is_not_ours_is_left_alone(self):
        for token in ("", "nonsense", "mn1xabc.def"):
            with self.subTest(token=token):
                self.assertStaysOn(token)

    def test_the_health_check_is_answered_as_before(self):
        self.assertEqual(self.post("", "ping"), (200, {"data": {"status": "active"}}))

    # --- the menu card ------------------------------------------------------- #
    def test_a_menu_card_shows_the_menu_again_after_a_payment(self):
        """A menu card works for as long as the chat link does."""
        from .release2 import _bind, _session_key, sign_menu_token

        token = sign_menu_token(self.link)
        session = _session_key(token)
        pa = self.action(menu_session=session)
        _bind(pa, session)
        self.assertEqual(self.assertStaysOn(token)["screen"], flows.PIN_SCREEN)
        PendingAction.objects.filter(pk=pa.pk).update(state=router.EXECUTING_STATE)
        self.assertEqual(self.assertStaysOn(token)["screen"], "MENU")
        pa.delete()
        self.assertEqual(self.assertStaysOn(token)["screen"], "MENU")

    def test_a_menu_card_says_why_its_payment_did_not_go(self):
        from .release2 import _bind, _session_key, sign_menu_token

        token = sign_menu_token(self.link)
        session = _session_key(token)
        _bind(self.action(menu_session=session), session)
        self.balance = Decimal("10")
        body = self.assertStaysOn(token)
        self.assertEqual(body["screen"], "MENU")
        self.assertIn("Insufficient balance", body["data"]["error"])
