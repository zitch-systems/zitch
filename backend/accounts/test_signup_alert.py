"""The team gets one short email when a new customer signs up."""
import json
from datetime import timedelta
from unittest import mock

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts import signup_alert
from accounts.models import OTP, User
from whatsapp.models import WaOnboarding
from whatsapp.router import _create_onboarded_user

TEAM = ["team@example.test"]


class Inline:
    """threading.Thread, run on the spot."""

    def __init__(self, target, args=(), **_kwargs):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@override_settings(SIGNUP_ALERT_EMAILS=TEAM)
class SignupAlertTests(TestCase):
    def setUp(self):
        for name, new in (("threading.Thread", Inline), ("time.sleep", lambda _s: None)):
            patcher = mock.patch(f"accounts.signup_alert.{name}", new)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("utility.providers.send_email", return_value={"success": True})
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def new_user(self, **fields):
        fields = {"username": "08030001234", "phone": "08030001234", "first_name": "Ngozi",
                  "last_name": "Bello", "email": "ngozi@example.test", **fields}
        return User.objects.create(**fields)

    def test_a_whatsapp_sign_up_emails_the_team(self):
        ob = WaOnboarding.objects.create(
            msisdn="2348030001234", expires_at=timezone.now() + timedelta(hours=1), payload={
            "phone": "08030001234", "first_name": "Ngozi", "last_name": "Bello",
            "email": "ngozi@example.test"})
        with self.captureOnCommitCallbacks(execute=True):
            _create_onboarded_user(ob, ob.msisdn, "")
        self.send.assert_called_once()
        to, subject, body = self.send.call_args.args[:3]
        self.assertEqual(to, TEAM[0])
        self.assertEqual(subject, "New Zitch sign-up: Ngozi Bello")
        self.assertIn("Signed up on: WhatsApp", body)

    def test_an_app_sign_up_emails_the_team_once(self):
        OTP.issue(phone="08030001234", code="123456", email="ngozi@example.test")
        body = json.dumps({"phone": "08030001234", "otp": "123456", "first_name": "Ngozi",
                           "last_name": "Bello", "password": "Str0ng-Pass-77"})
        with self.captureOnCommitCallbacks(execute=True):
            answer = self.client.post("/api/verify_otp/", body, content_type="application/json")
        self.assertEqual(answer.status_code, 200, answer.content)
        self.send.assert_called_once()
        self.assertIn("Signed up on: Zitch app", self.send.call_args.args[2])

    def test_the_email_leaves_out_the_full_phone_and_the_customers_email(self):
        with self.captureOnCommitCallbacks(execute=True):
            signup_alert.announce(self.new_user())
        body = self.send.call_args.args[2]
        self.assertIn("0803***34", body)
        self.assertNotIn("08030001234", body)
        self.assertNotIn("ngozi@example.test", body)

    def test_a_name_cannot_add_lines_to_the_email(self):
        with self.captureOnCommitCallbacks(execute=True):
            signup_alert.announce(self.new_user(first_name="Ngozi\r\nBcc: x", last_name=""))
        self.assertEqual(self.send.call_args.args[1], "New Zitch sign-up: Ngozi Bcc: x")

    def test_a_sign_up_that_is_rolled_back_sends_nothing(self):
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(ValueError), transaction.atomic():
                signup_alert.announce(self.new_user())
                raise ValueError
        self.send.assert_not_called()

    @override_settings(SIGNUP_ALERT_EMAILS=[])
    def test_no_address_means_no_email(self):
        with self.captureOnCommitCallbacks(execute=True):
            signup_alert.announce(self.new_user())
        self.send.assert_not_called()

    def test_a_failing_email_is_tried_again_and_never_reaches_the_sign_up(self):
        self.send.side_effect = [RuntimeError("down"), {"success": False, "retryable": True},
                                 {"success": True}]
        with self.captureOnCommitCallbacks(execute=True):
            signup_alert.announce(self.new_user())
        self.assertEqual(self.send.call_count, 3)

    def test_no_thread_to_send_on_never_reaches_the_sign_up(self):
        with mock.patch("accounts.signup_alert.threading.Thread", side_effect=RuntimeError), \
                self.captureOnCommitCallbacks(execute=True):
            signup_alert.announce(self.new_user())
        self.send.assert_not_called()
