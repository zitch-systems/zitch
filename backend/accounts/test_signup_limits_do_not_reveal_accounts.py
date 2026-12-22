"""The limits on asking for a sign-up code are the same for every number.

A number that already has an account is sent no code, so nothing put it on the
cooldown, the daily allowance or the hourly budget that a new number meets. Each
gap answered "is this person a customer?" to anyone who asked.
"""
import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from accounts.models import OTP, User

PASSWORD_ACCOUNT, CHAT_ACCOUNT, STRANGER = "08031112222", "08032223333", "08033334444"
FIRST, RESEND, FORGOT = "/api/phone_verification/", "/api/resend_verify_otp/", "/api/password/forgot/"


class SignupLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        customer = User.objects.create(username=PASSWORD_ACCOUNT, phone=PASSWORD_ACCOUNT, phone_verified=True)
        customer.set_password("Correct#pass1")
        customer.save()
        # Opened on WhatsApp: a real account that has never set a password.
        chat = User.objects.create(username=CHAT_ACCOUNT, phone=CHAT_ACCOUNT, phone_verified=True)
        chat.set_unusable_password()
        chat.save()
        for target in ("accounts.views.send_sms", "accounts.views.send_email"):
            patcher = patch(target, return_value={"success": True})
            patcher.start()
            self.addCleanup(patcher.stop)

    def answers(self, phone, *paths):
        out = []
        for path in paths:
            body = {"email_or_phone": phone} if path == FORGOT else {"phone": phone}
            response = self.client.post(path, data=json.dumps(body), content_type="application/json")
            out.append((response.status_code, response.json()))
        return out

    def assert_alike(self, *paths):
        new = self.answers(STRANGER, *paths)
        for phone in (PASSWORD_ACCOUNT, CHAT_ACCOUNT):
            with self.subTest(phone=phone):
                self.assertEqual(self.answers(phone, *paths), new)

    def test_a_resend_right_after_the_first_request(self):
        self.assert_alike(FIRST, RESEND)

    def test_a_resend_right_after_a_reset_code(self):
        self.assert_alike(FORGOT, RESEND)

    @override_settings(OTP_DAILY_CODE_LIMIT=3)
    def test_the_daily_allowance(self):
        with patch.object(OTP, "RESEND_COOLDOWN_SECONDS", 0):
            self.assert_alike(RESEND, RESEND, RESEND, RESEND)

    @override_settings(OTP_DAILY_CODE_LIMIT=3)
    def test_the_daily_allowance_counts_both_requests(self):
        with patch.object(OTP, "RESEND_COOLDOWN_SECONDS", 0):
            self.assert_alike(FIRST, FIRST, RESEND, RESEND)

    @override_settings(SIGNUP_SMS_HOURLY_LIMIT=1)
    def test_the_hourly_budget(self):
        self.answers("08039990000", FIRST)
        self.assert_alike(FIRST, RESEND)
        self.assert_alike(RESEND, FIRST)
