"""The bank's own face page is broken (26 Dec 2026): the option stays, and
choosing it says it is temporarily not available instead of opening that page."""
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.test import TestCase, override_settings
from django.utils import timezone

from wallet.models import WemaFaceSession
from wallet.services import get_or_create_wallet

from . import router
from .models import PendingAction, WhatsAppLink
from .test_face_kyc import FACE_ON, MSISDN
from .test_signup_web import BVN, _LinkBase

User = get_user_model()
PAUSED = {**FACE_ON, "FACE_PAUSED": True}


@override_settings(WEMA={**settings.WEMA, "FACE_PAUSED": True})
class SignupPageTests(_LinkBase):

    def test_the_option_stays_and_says_it_is_not_available(self):
        self.assertTrue(self.post("status").json()["state"]["face_offered"])
        answer = self.post("bvn_start", bvn=BVN, via="face")
        body = answer.json()
        self.assertEqual((answer.status_code, body["title"]), (409, "Face check not available"))
        self.assertIn("temporarily not available", body["message"])
        self.assertIn("SMS code", body["message"])
        self.assertEqual((body["via"], body["state"]["bvn"]), ("sms", "form"))
        self.assertFalse(WemaFaceSession.objects.exists())

    def test_tapping_it_does_not_use_up_a_try(self):
        for _ in range(12):
            self.assertEqual(self.post("bvn_start", bvn=BVN, via="face").status_code, 409)
        self.assertTrue(self.post("bvn_start", bvn=BVN, via="sms").json()["ok"])

    def test_a_page_already_waiting_on_the_bank_goes_back_to_the_sms_code(self):
        session = WemaFaceSession.objects.create(
            user=self.user, state="s" * 40, identity_type="bvn", identity_hash="h" * 64,
            expires_at=timezone.now() + timedelta(minutes=15))
        self.post("status")
        pa = self.action()
        pa.payload["face_session"] = session.state
        pa.save(update_fields=["payload"])
        with override_settings(WEMA={**settings.WEMA, "FACE_PAUSED": False}):
            self.assertEqual(self.post("bvn_change").json()["state"]["bvn"], "form")
        pa.refresh_from_db()
        pa.payload["face_session"] = session.state
        pa.save(update_fields=["payload"])
        state = self.post("status").json()["state"]
        self.assertEqual(state["bvn"], "form")
        self.assertIn("temporarily not available", state["notice"])

    def test_a_bvn_the_bank_already_holds_is_not_sent_to_the_broken_page(self):
        self.start_bvn.side_effect = lambda user, bvn="": JsonResponse(
            {"message": "Your bank says these details are already registered. Contact Zitch support."},
            status=409)
        with patch("whatsapp.router._page_existing_customer") as page:
            body = self.post("bvn_start", bvn=BVN, via="sms").json()
        self.assertNotIn("via", body)
        self.assertIn("already has an account", body["message"])
        self.assertIn("temporarily not available", body["message"])
        page.assert_called_once_with(self.user, "bvn")


@override_settings(WEMA=PAUSED)
class ChatTests(TestCase):

    def setUp(self):
        self.user = User.objects.create(username="fp", phone="08010000019", email="fp@example.test",
                                        first_name="Ada", last_name="Eze", phone_verified=True)
        self.wallet = get_or_create_wallet(self.user)
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        self.reply = self.enterContext(patch.object(router, "reply"))
        self.buttons = self.enterContext(patch.object(router, "reply_buttons"))
        self.flow = self.enterContext(patch.object(router, "_send_identity_flow", return_value=True))
        self.cta = self.enterContext(patch.object(router, "send_cta_url",
                                                  return_value={"success": True}))

    def action(self, **fields):
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, expires_at=timezone.now() + timedelta(minutes=10), **fields)

    def said(self):
        return " ".join(call.args[1] for call in self.reply.call_args_list)

    def test_the_button_says_it_is_not_available(self):
        pa = self.action(action_type="kyc", state=router.BVN_METHOD_STATE, payload={"id_kind": "bvn"})
        router._advance_kyc(pa, self.user, MSISDN, "bvn_face")
        self.assertIn("temporarily not available", self.said())
        self.flow.assert_not_called()
        self.assertIn(("bvn_sms", "SMS OTP"), self.buttons.call_args.args[2])

    def test_the_face_step_does_not_ask_for_the_number_first(self):
        router._kyc_start_face_step(self.action(action_type="kyc", state="idle", payload={}),
                                    self.user, MSISDN)
        self.assertIn("temporarily not available", self.said())
        self.flow.assert_not_called()

    def test_no_link_to_the_broken_page_is_ever_sent(self):
        pa = self.action(action_type="add_account", state="bvn", payload={"id_type": "bvn"})
        self.assertFalse(router._send_identity_face_option(pa, self.user, MSISDN, "bvn", BVN))
        router._kyc_send_face_link(pa, self.user, MSISDN, "bvn", BVN)
        self.assertIn("temporarily not available", self.said())
        self.cta.assert_not_called()
        self.assertFalse(WemaFaceSession.objects.exists())

    def test_a_failed_try_is_not_told_to_open_the_same_link(self):
        from wallet.notices import face_failed_text, face_retry_text

        for text in (face_failed_text(self.user, "bvn", page_fault=True), face_retry_text("bvn")):
            self.assertIn("temporarily not available", text)
            self.assertNotIn("same", text)


@override_settings(WEMA=PAUSED)
class AppTests(TestCase):

    def test_the_app_is_told_and_no_session_is_opened(self):
        from accounts.models import AccessToken

        user = User.objects.create(username="fa", phone="08010000029", email="fa@example.test",
                                   phone_verified=True, email_verified=True)
        response = self.client.post(
            "/api/kyc/face/start/", {"access_token": AccessToken.issue(user).key, "bvn": BVN},
            content_type="application/json")
        self.assertEqual(response.status_code, 503)
        self.assertIn("temporarily not available", response.json()["message"])
        self.assertFalse(WemaFaceSession.objects.exists())
