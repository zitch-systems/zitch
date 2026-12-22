"""Wrong codes get the same answers whether or not the account exists.

Asking for a sign-up or reset code already answers every number the same way.
The step after it did not: only a number that had really been sent a code could
run out of guesses, so six wrong codes told anyone who has a Zitch account.
"""
import json
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase
from django.utils import timezone

from accounts.models import OTP, User

CUSTOMER, STRANGER = "08031112222", "08033334444"


class CodeAnswerTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.customer = User.objects.create(username=CUSTOMER, phone=CUSTOMER, phone_verified=True,
                                            email="customer@zitch.test", email_verified=True)
        self.customer.set_password("Correct#pass1")
        self.customer.save()
        for target in ("accounts.views.send_sms", "accounts.views.send_email"):
            patcher = patch(target, return_value={"success": True})
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, path, body):
        response = self.client.post(path, data=json.dumps(body), content_type="application/json")
        return response.status_code, response.json()

    def wrong_code(self, phone, tries=7):
        """A code that is never the live one, so no guess can succeed."""
        live = OTP.objects.filter(phone=phone, used=False).order_by("-created").first()
        for candidate in ("000000", "111111"):
            if live is None or not live.verify_code(candidate):
                return candidate
        raise AssertionError("both candidates matched")

    def reset_answers(self, ident, phone, tries=7):
        first = self.post("/api/password/forgot/", {"email_or_phone": ident})
        code = self.wrong_code(phone)
        return [first] + [self.post("/api/password/reset/", {
            "email_or_phone": ident, "otp": code, "password": "Another#pass1"}) for _ in range(tries)]

    def signup_answers(self, phone, tries=7):
        first = self.post("/api/phone_verification/", {"phone": phone})
        code = self.wrong_code(phone)
        return [first] + [self.post("/api/verify_otp/", {"phone": phone, "otp": code})
                          for _ in range(tries)]

    def test_reset_guesses_by_phone_answer_alike(self):
        self.assertEqual(self.reset_answers(CUSTOMER, CUSTOMER), self.reset_answers(STRANGER, STRANGER))

    def test_reset_guesses_by_email_answer_alike(self):
        self.assertEqual(self.reset_answers("customer@zitch.test", CUSTOMER),
                         self.reset_answers("stranger@zitch.test", STRANGER))

    def test_signup_guesses_answer_alike(self):
        self.assertEqual(self.signup_answers(CUSTOMER), self.signup_answers(STRANGER))

    def test_an_expired_code_answers_alike(self):
        self.reset_answers(CUSTOMER, CUSTOMER, tries=0)
        self.signup_answers(STRANGER, tries=0)
        OTP.objects.update(created=timezone.now() - timedelta(minutes=11))
        body = {"otp": "000000", "password": "Another#pass1"}
        self.assertEqual(self.post("/api/password/reset/", {"email_or_phone": CUSTOMER, **body}),
                         self.post("/api/password/reset/", {"email_or_phone": STRANGER, **body}))
        self.assertEqual(self.post("/api/verify_otp/", {"phone": STRANGER, "otp": "000000"}),
                         self.post("/api/verify_otp/", {"phone": CUSTOMER, "otp": "000000"}))
