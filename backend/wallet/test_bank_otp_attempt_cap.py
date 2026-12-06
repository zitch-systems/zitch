"""A bank account-opening attempt closes after too many rejected codes."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from accounts.models import hash_identifier
from wallet.models import WemaProvisioningAttempt
from wallet.tests import make_user
from wallet.views import BANK_OTP_MAX_REJECTIONS, complete_wema_provisioning

REJECTED = {"success": False, "message": "Invalid OTP", "raw": {"message": "Invalid OTP"}}
OUTAGE = {"success": False, "pending": False, "message": "Bank gateway is temporarily unavailable",
          "diagnostic": {"error_type": "ConnectTimeout"}}


class BankOtpAttemptCapTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, _ = make_user("08010000674", "otpcap@zitch.test", identity_verified=False, tier=0)
        self.attempt = WemaProvisioningAttempt.objects.create(
            user=self.user, tracking_id="CAP-1", identity_type="bvn",
            identity_hash=hash_identifier("22222222222"), identity_last4="2222",
            expires_at=timezone.now() + timedelta(minutes=10))

    def _submit(self, code="000000"):
        return complete_wema_provisioning(self.user, code, "CAP-1")

    def test_attempt_closes_on_the_last_allowed_rejection(self):
        with patch("utility.wema.validate_wallet_otp", return_value=REJECTED) as bank:
            for _ in range(BANK_OTP_MAX_REJECTIONS - 1):
                _, status = self._submit()
                self.assertEqual(status, 502)
            payload, status = self._submit()
            self.assertEqual(status, 400)
            self.assertIn("Too many incorrect codes", payload["message"])
            # Closed: the next code never reaches the bank.
            payload, status = self._submit("123456")
        self.assertEqual(status, 400)
        self.assertIn("expired", payload["message"])
        self.assertEqual(bank.call_count, BANK_OTP_MAX_REJECTIONS)

    def test_gateway_outages_do_not_count_as_wrong_codes(self):
        with patch("utility.wema.validate_wallet_otp", return_value=OUTAGE):
            for _ in range(BANK_OTP_MAX_REJECTIONS + 2):
                _, status = self._submit()
                self.assertEqual(status, 502)
        self.attempt.refresh_from_db()
        self.assertGreater(self.attempt.expires_at, timezone.now())

    def test_a_restart_with_the_same_tracking_id_gets_a_fresh_count(self):
        with patch("utility.wema.validate_wallet_otp", return_value=REJECTED):
            for _ in range(BANK_OTP_MAX_REJECTIONS - 1):
                self._submit()
        # Initiation again: same row, new expiry (see _record_wema_attempt).
        WemaProvisioningAttempt.objects.filter(pk=self.attempt.pk).update(
            expires_at=timezone.now() + timedelta(minutes=11))
        with patch("utility.wema.validate_wallet_otp", return_value=REJECTED):
            _, status = self._submit()
        self.assertEqual(status, 502)
