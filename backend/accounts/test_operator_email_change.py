"""An operator's email address is where their second factor goes, so the customer
app cannot change it.

The operator consoles email the 6-digit sign-in code to `user.email`. The app's
email change asks only for the password, which is what the code exists to back
up: whoever held an operator's password signed in to the app, moved the address
to their own inbox, and received the operator's next code there.
"""
import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from accounts.models import OTP, User
from portal.tests import make_staff

PASSWORD = "op-pass-123"
SEND = "utility.providers.send_email"


def sent_ok(*_args, **_kwargs):
    return {"success": True, "raw": {"id": "email-1"}}


@override_settings(OPS_LOGIN_EMAIL_CODE=True, OPS_REQUIRE_MFA=True)
class OperatorEmailChangeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.staff = make_staff("mail-op", role="finance")

    def post(self, path, body, token=""):
        headers = {"HTTP_X_ZITCH_DEVICE": "someone-elses-phone"}
        if token:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        return self.client.post(path, data=json.dumps(body), content_type="application/json",
                                **headers)

    def app_token(self, ident="mail-op"):
        response = self.post("/api/sigin/", {"email_or_phone": ident, "password": PASSWORD})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["access_token"]

    def assert_console_code_goes_to(self, address):
        with patch(SEND, side_effect=sent_ok) as send:
            response = self.post("/api/ops/login/", {"identifier": "mail-op", "password": PASSWORD})
        self.assertEqual(response.json()["code"], "email_code_required", response.content)
        self.assertEqual(send.call_args.args[0], address)

    def test_a_password_alone_cannot_redirect_the_console_code(self):
        response = self.post("/api/update_info/", {"email": "attacker@evil.test", "password": PASSWORD},
                             token=self.app_token())
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()["code"], "operator_email_locked")
        self.staff.refresh_from_db()
        self.assertEqual(self.staff.email, "mail-op@zitch.test")
        self.assert_console_code_goes_to("mail-op@zitch.test")

    def test_nor_can_the_email_verification_step(self):
        User.objects.filter(pk=self.staff.pk).update(phone="08031234567")
        token = self.app_token()
        with patch("accounts.views.send_email", side_effect=sent_ok) as send:
            response = self.post("/api/email/verify/start/",
                                 {"email": "attacker@evil.test", "password": PASSWORD}, token=token)
            self.assertEqual(response.status_code, 403, response.content)
            self.assertEqual(response.json()["code"], "operator_email_locked")
            send.assert_not_called()
            # Confirming the address already on file changes nothing, so it still works.
            response = self.post("/api/email/verify/start/", {}, token=token)
            self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(send.call_args.args[0], "mail-op@zitch.test")
        self.staff.refresh_from_db()
        self.assertEqual(self.staff.email, "mail-op@zitch.test")

    def test_an_operator_with_no_address_cannot_be_given_one_here(self):
        User.objects.filter(pk=self.staff.pk).update(email="")
        response = self.post("/api/update_info/", {"email": "attacker@evil.test", "password": PASSWORD},
                             token=self.app_token())
        self.assertEqual(response.json().get("code"), "operator_email_locked", response.content)
        self.staff.refresh_from_db()
        self.assertEqual(self.staff.email, "")

    def test_a_superuser_without_the_staff_flag_is_covered_too(self):
        User.objects.filter(pk=self.staff.pk).update(is_staff=False, is_superuser=True)
        response = self.post("/api/update_info/", {"email": "attacker@evil.test", "password": PASSWORD},
                             token=self.app_token())
        self.assertEqual(response.json().get("code"), "operator_email_locked", response.content)

    def test_a_customer_can_still_change_an_unverified_address(self):
        customer = User.objects.create(username="08039876543", phone="08039876543",
                                       phone_verified=True, email="typo@zitch.test")
        customer.set_password(PASSWORD)
        customer.save()
        token = self.app_token("08039876543")
        response = self.post("/api/update_info/", {"email": "right@zitch.test", "password": PASSWORD},
                             token=token)
        self.assertEqual(response.status_code, 200, response.content)
        with patch("accounts.views.send_email", side_effect=sent_ok):
            response = self.post("/api/email/verify/start/",
                                 {"email": "again@zitch.test", "password": PASSWORD}, token=token)
        self.assertEqual(response.status_code, 200, response.content)
        customer.refresh_from_db()
        self.assertEqual(customer.email, "again@zitch.test")
        self.assertTrue(OTP.objects.filter(phone=customer.phone, purpose=OTP.EMAIL).exists())
