"""App onboarding audit, 26 Dec 2026: a lost or slow answer must not strand sign-up."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import AccessToken, hash_identifier
from accounts.views import send_tier3_address
from wallet import views as wallet_views
from wallet.models import WemaProvisioningAttempt
from wallet.services import get_or_create_wallet

User = get_user_model()
BVN, NIN = "22345678901", "71234567890"
NO_ANSWER = {"success": False, "pending": False, "message": "Bank gateway is temporarily unavailable",
             "diagnostic": {"error_type": "ConnectionError"}}


class OnboardingAuditTests(TestCase):

    def setUp(self):
        self.user = User.objects.create(
            username="oa", phone="08010000049", email="oa@example.test", first_name="Ada",
            last_name="Eze", phone_verified=True, email_verified=True, tier=1,
            bvn_verified=True, bvn_hash=hash_identifier(BVN), bvn_last4=BVN[-4:])
        self.wallet = get_or_create_wallet(self.user)
        self.wallet.account_number = "0123456789"
        self.wallet.save()
        self.token = AccessToken.issue(self.user).key
        self.enterContext(mock.patch("accounts.views._use_wema_identity_flow", return_value=True))
        self.enterContext(mock.patch("accounts.views._partnership_identity_gate", return_value=None))
        self.enterContext(mock.patch.object(wallet_views, "_wema_funding_enabled", return_value=True))

    def post(self, path, **body):
        return self.client.post(path, {"access_token": self.token, **body},
                                content_type="application/json")

    def attempt(self, status):
        return WemaProvisioningAttempt.objects.create(
            user=self.user, tracking_id="T-9", identity_type="bvn", identity_hash=hash_identifier(BVN),
            identity_last4=BVN[-4:], status=status, expires_at=timezone.now() + timedelta(minutes=5))

    def test_confirming_a_code_again_after_the_answer_was_lost_goes_on(self):
        self.attempt(WemaProvisioningAttempt.VERIFIED)
        response = self.post("/api/kyc/bvn/confirm/", tracking_id="T-9", otp="123456")
        self.assertEqual((response.status_code, response.json()["success"]), (200, True))
        self.assertTrue(response.json()["bvn_verified"])

    def test_sending_the_verified_bvn_again_goes_on_and_another_one_does_not(self):
        same = self.post("/api/kyc/bvn/start/", bvn=BVN)
        self.assertEqual((same.status_code, same.json()["success"]), (200, True))
        self.assertFalse(same.json().get("otp_required"))
        self.assertEqual(self.post("/api/kyc/bvn/start/", bvn="22345678902").status_code, 409)

    def test_the_same_open_request_asks_the_bank_for_the_code_again(self):
        answer = JsonResponse({"success": True, "otp_required": True, "tracking_id": "T-9", "reused": True})
        User.objects.filter(pk=self.user.pk).update(bvn_verified=False)
        with mock.patch.object(wallet_views, "start_wema_identity", return_value=answer), \
             mock.patch("whatsapp.router.bank_resend", return_value={"success": True}) as resend:
            self.post("/api/kyc/bvn/start/", bvn=BVN)
        resend.assert_called_once_with(mock.ANY, "T-9", bvn=True)

    def test_a_pin_already_saved_lets_the_app_go_on_without_changing_it(self):
        self.user.set_transaction_pin("482915")
        self.user.save()
        response = self.post("/api/set-transaction-pin/", pin="975310")
        self.assertEqual((response.status_code, response.json()["code"]), (403, "password_required"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_transaction_pin("482915"))

    def test_tier_2_is_never_sent_twice(self):
        User.objects.filter(pk=self.user.pk).update(face_verified=True, tier=2, nin_verified=True,
                                                    nin_hash=hash_identifier(NIN))
        self.wallet.bank_tier = 2
        self.wallet.save()
        self.user.refresh_from_db()
        with mock.patch.object(wallet_views.wema_provider, "upgrade_tier2") as send:
            response = wallet_views.upgrade_wema_identity(
                self.user, {"bvn": BVN, "nin": NIN, "at_signup": True})
        send.assert_not_called()
        self.assertIn(b'"confirmed"', response.content)

    def test_a_bank_that_cannot_be_reached_does_not_block_app_sign_up(self):
        photo = mock.Mock()
        photo.bank_base64.return_value = "x"
        with mock.patch.object(wallet_views, "_checked_selfie", return_value=(photo, None)), \
             mock.patch.object(wallet_views.wema_provider, "upgrade_tier2", return_value=NO_ANSWER):
            response = wallet_views.upgrade_wema_identity(
                self.user, {"bvn": BVN, "nin": NIN, "at_signup": True})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'"not_sent"', response.content)
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier2_review, "")

    def test_an_address_that_never_reached_the_bank_is_not_refused(self):
        with mock.patch("accounts.views.wema.upgrade_tier3", return_value=NO_ANSWER):
            sent, state, address = send_tier3_address(self.user, "12", "Allen Avenue", "Lagos", "Ikeja")
            answer = self.post("/api/kyc/tier3/send/", house_number="12", street="Allen Avenue", state="Lagos",
                               lga="Ikeja")
        self.assertEqual((sent, state), (False, "unreachable"))
        self.assertIn("Allen Avenue", address)
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier3_review, "")
        self.assertEqual(answer.json()["tier3_state"], "not_confirmed")

    @override_settings(WEMA={"FACE_PAUSED": True})
    def test_a_verified_customer_is_not_sent_to_an_sms_code(self):
        self.wallet.account_number = ""
        self.wallet.save()
        with mock.patch("wallet.services.attach_existing_bank_account", return_value=(None, "")), \
             mock.patch("accounts.views.attach_existing_bank_account", return_value=(None, ""), create=True):
            response = self.post("/api/kyc/face/start/", bvn=BVN)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SMS", response.json()["message"])
