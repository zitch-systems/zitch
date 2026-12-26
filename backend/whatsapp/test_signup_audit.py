"""Onboarding audit, 26 Dec 2026: steps that stranded or misled a new customer."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.test import TestCase
from django.utils import timezone

from wallet import views as wallet_views
from wallet.services import get_or_create_wallet

from . import router
from .models import AuditLog
from .test_signup_web import BVN, _LinkBase

User = get_user_model()


def _held(user, bvn=""):
    return JsonResponse({"message": "Contact Zitch support.", "code": "existing_customer"}, status=409)


class SignupPageTests(_LinkBase):

    def test_a_bvn_the_bank_holds_is_recorded_once_for_the_chat(self):
        self.start_bvn.side_effect = _held
        self.post("bvn_start", bvn=BVN, via="sms")
        self.post("bvn_start", bvn=BVN, via="sms")
        rows = AuditLog.objects.filter(action=router._EXISTING_CUSTOMER_REVIEW,
                                       target=f"user:{self.user.pk}")
        self.assertEqual([row.after for row in rows], [{"identity_type": "bvn"}])

    def test_the_same_bvn_again_asks_the_bank_to_send_the_code_again(self):
        self._bank_sends_code()
        self.start_bvn.side_effect = lambda user, bvn="": JsonResponse(
            {"success": True, "otp_required": True, "tracking_id": "T-1", "reused": True})
        with patch("whatsapp.router.wema_provider.resend_wallet_otp",
                   return_value={"success": True}) as resend:
            answer = self.post("bvn_start", bvn=BVN, via="sms").json()
        resend.assert_called_once_with(self.user.phone, "T-1", bvn=True)
        self.assertEqual((answer["ok"], answer["state"]["bvn"]), (True, "code"))

    def test_an_outage_while_checking_the_code_is_not_a_wrong_code(self):
        self.post("bvn_start", bvn=BVN, via="sms")
        self.code.side_effect = None
        self.code.return_value = ({"success": False, "code": "bank_unavailable"}, 502)
        answer = self.post("bvn_code", code="123456")
        self.assertEqual(answer.status_code, 503)
        self.assertIn("couldn't reach your bank", answer.json()["message"])
        self.assertEqual(self.action().payload.get("codes"), 0)

    def test_an_account_that_needs_a_person_is_not_shown_as_a_wrong_code(self):
        self.post("bvn_start", bvn=BVN, via="sms")
        self.code.side_effect = None
        self.code.return_value = ({"success": False, "message": "Contact support."}, 409)
        answer = self.post("bvn_code", code="123456").json()
        self.assertEqual((answer["field"], answer["state"]["bvn"]), ("bvn", "form"))

    def test_resend_can_be_tapped_after_the_page_is_reloaded(self):
        self.post("bvn_start", bvn=BVN, via="sms")
        self.assertIn("if (st.stage === 'identity' && st.bvn === 'code') startCountdown();",
                      self.tap().content.decode())


class BankAnswerTests(TestCase):

    def setUp(self):
        self.user = User.objects.create(username="au", phone="08010000039", email="au@example.test",
                                        first_name="Ada", last_name="Eze", phone_verified=True)
        self.wallet = get_or_create_wallet(self.user)

    def test_no_reference_from_the_bank_means_it_already_has_the_customer(self):
        with patch.object(wallet_views, "_start_wema_attempt", return_value=(
                {"success": False, "code": "existing_customer", "message": "x"}, None)), \
             patch.object(wallet_views, "_wema_funding_enabled", return_value=True), \
             patch.object(wallet_views, "_account_from_an_earlier_try", return_value=None):
            response = wallet_views.start_wema_identity(self.user, bvn=BVN)
        self.assertEqual(response.status_code, 409)
        self.assertIn(b'"existing_customer"', response.content)

    def test_a_name_that_differs_at_the_bank_is_reviewed_not_sent_again(self):
        review = JsonResponse({"success": False, "code": "identity_review_required"}, status=409)
        self.wallet.account_number = "0123456789"
        self.wallet.save()

        class Photo:
            def bank_base64(self):
                return "x"
        with patch.object(wallet_views, "confirm_wema_tier2", return_value=review), \
             patch.object(wallet_views, "_wema_funding_enabled", return_value=True), \
             patch.object(wallet_views.wema_provider, "upgrade_tier2",
                          return_value={"success": True, "raw": {}}), \
             patch("utility.alerts.alert") as alert:
            response = wallet_views.upgrade_wema_identity(
                self.user, {"bvn": BVN, "nin": "71234567890", "at_signup": True}, checked=Photo())
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual((self.user.tier2_review, self.user.face_verified), ("pending", False))
        alert.assert_called_once()


class AccountCreationTests(TestCase):

    def test_a_failure_half_way_leaves_no_half_made_account(self):
        from .models import WaOnboarding
        ob = WaOnboarding.objects.create(msisdn="2348010000059", expires_at=timezone.now(), payload={
            "first_name": "Ada", "last_name": "Eze", "phone": "08010000059"})
        with patch("whatsapp.router.get_or_create_wallet", side_effect=RuntimeError("db")), \
             self.assertRaises(RuntimeError):
            router._create_onboarded_user(ob, ob.msisdn, "")
        self.assertFalse(User.objects.filter(phone="08010000059").exists())
