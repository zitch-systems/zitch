"""Regression tests for the public-repo security review."""
import io
import json
import os
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings

from accounts.models import User
from zitch_api.settings import env_bool_secure


class EnvBoolSecureTests(SimpleTestCase):
    def check(self, raw, default):
        env = {} if raw is None else {"ZT_FLAG": raw}
        with patch.dict(os.environ, env, clear=False):
            if raw is None:
                os.environ.pop("ZT_FLAG", None)
            return env_bool_secure("ZT_FLAG", default)

    def test_blank_or_missing_keeps_the_secure_default(self):
        for raw in (None, "", "   "):
            self.assertTrue(self.check(raw, True), raw)

    def test_only_an_explicit_value_changes_it(self):
        self.assertFalse(self.check("false", True))
        self.assertFalse(self.check("0", True))
        self.assertTrue(self.check("true", False))


class CallbackTokenCompareTests(SimpleTestCase):
    @override_settings(WEMA={"CALLBACK_TOKEN": "abc123", "CALLBACK_TOKEN_PREV": ""})
    def test_non_ascii_token_is_rejected_not_raised(self):
        from wallet.wema_callbacks import _callback_token_match

        self.assertEqual(_callback_token_match("ünïcode"), "")
        self.assertEqual(_callback_token_match("abc123"), "current")


class QrSizeLimitTests(SimpleTestCase):
    def test_oversized_canvas_is_refused_before_conversion(self):
        from PIL import Image

        from utility.qr import decode_image

        buf = io.BytesIO()
        Image.new("1", (5000, 5000)).save(buf, format="PNG")
        with patch("PIL.Image.Image.convert") as convert:
            self.assertIsNone(decode_image(buf.getvalue()))
        convert.assert_not_called()


@override_settings(RATELIMIT_ENABLE=False)
class SignupReminderThrottleTests(TestCase):
    PHONE = "08031234567"

    def setUp(self):
        cache.clear()
        User.objects.create_user(username="owner", phone=self.PHONE, password="x-Password-1")

    def test_existing_owner_is_reminded_once_per_cooldown(self):
        client = Client()
        with patch("accounts.views.send_sms", return_value={"success": True}) as sms, \
                patch("accounts.views.send_email", return_value={"success": True}):
            for _ in range(5):
                res = client.post("/api/phone_verification/",
                                  data=json.dumps({"phone": self.PHONE, "email": ""}),
                                  content_type="application/json")
                self.assertEqual(res.status_code, 200)
        self.assertEqual(sms.call_count, 1)


@override_settings(RATELIMIT_ENABLE=False, SIGNUP_SMS_HOURLY_LIMIT=2)
class SignupSmsBudgetTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_new_number_codes_pause_once_the_hourly_budget_is_spent(self):
        client = Client()
        statuses = []
        with patch("accounts.views.send_sms", return_value={"success": True}) as sms:
            for n in range(3):
                res = client.post("/api/phone_verification/",
                                  data=json.dumps({"phone": f"0803000000{n}", "email": ""}),
                                  content_type="application/json")
                statuses.append(res.status_code)
        self.assertEqual(statuses, [200, 200, 503])
        self.assertEqual(sms.call_count, 2)


class DuplicateEmailTests(TestCase):
    EMAIL = "shared@zitch.test"

    def setUp(self):
        self.owner = User.objects.create_user(
            username="08031110000", phone="08031110000", email=self.EMAIL, password="Owner-Pass-123")

    def signin(self):
        return Client().post("/api/sigin/", data=json.dumps(
            {"email_or_phone": self.EMAIL, "password": "Owner-Pass-123"}),
            content_type="application/json")

    @override_settings(RATELIMIT_ENABLE=False)
    def test_signin_by_email_refuses_an_email_two_accounts_share(self):
        cache.clear()
        self.assertNotEqual(self.signin().status_code, 401)  # unique email: found
        User.objects.create_user(username="08032220000", phone="08032220000",
                                 email=self.EMAIL.upper(), password="Other-Pass-123")
        self.assertEqual(self.signin().status_code, 401)

    def test_signup_with_a_taken_email_creates_the_account_without_it(self):
        from accounts.models import OTP

        phone = "08033330000"
        OTP.issue(phone=phone, code="454545", email=self.EMAIL)
        res = Client().post("/api/verify_otp/", data=json.dumps(
            {"phone": phone, "otp": "454545", "first_name": "Ada", "last_name": "Obi"}),
            content_type="application/json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(User.objects.get(phone=phone).email, "")
        self.assertEqual(User.objects.filter(email__iexact=self.EMAIL).count(), 1)
