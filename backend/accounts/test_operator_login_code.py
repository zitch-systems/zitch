"""Operator sign-in needs a 6-digit code emailed to the operator.

After a correct password, the operator console (/api/ops/login/), the admin
API (/api/admin/login) and the Django admin (/admin/login/) email a code to the
address on the operator's account and finish only with that code. An operator
with an authenticator app uses that instead.
"""
import json
import re
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.admin_site import SESSION_PROOF_KEY
from accounts.models import OperatorLoginCode, OperatorTotp, User
from accounts.totp import code_for, current_step, new_secret
from portal.tests import make_staff
from whatsapp.models import AuditLog

PASSWORD = "op-pass-123"
SEND = "utility.providers.send_email"


def sent_ok(*_args, **_kwargs):
    return {"success": True, "raw": {"id": "email-1"}}


@override_settings(OPS_LOGIN_EMAIL_CODE=True, OPS_REQUIRE_MFA=False)
class ConsoleLoginCodeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.staff = make_staff("code-op", role="finance")

    def login(self, code="", ident="code-op", password=PASSWORD, path="/api/ops/login/"):
        body = ({"username": ident, "password": password, "code": code}
                if "admin" in path else {"identifier": ident, "password": password, "code": code})
        return self.client.post(path, data=json.dumps(body), content_type="application/json")

    def request_code(self, path="/api/ops/login/"):
        with patch(SEND, side_effect=sent_ok) as send:
            response = self.login(path=path)
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["code"], "email_code_required")
        self.assertEqual(send.call_count, 1)
        to, subject, text = send.call_args.args[:3]
        self.assertEqual(to, "code-op@zitch.test")
        code = re.search(r"\b(\d{6})\b", subject).group(1)
        self.assertIn(code, text)
        self.assertIn(code, send.call_args.kwargs["html"])
        return code

    def test_password_then_emailed_code_signs_in(self):
        code = self.request_code()
        row = OperatorLoginCode.objects.get(user=self.staff)
        self.assertNotIn(code, row.code_hash)  # only a keyed hash is stored
        response = self.login(code)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["token"])
        self.assertTrue(AuditLog.objects.filter(action="ops.login_code_sent").exists())
        self.assertTrue(AuditLog.objects.filter(action="ops.login").exists())
        # The code works once.
        again = self.login(code)
        self.assertEqual(again.status_code, 401)
        self.assertEqual(again.json()["code"], "email_code_expired")

    def test_the_reply_names_only_a_masked_address(self):
        with patch(SEND, side_effect=sent_ok):
            body = self.login().json()
        self.assertEqual(body["sent_to"], "c•••@zitch.test")
        self.assertNotIn("code-op@", json.dumps(body))
        self.assertNotIn("token", body)

    def test_a_wrong_password_or_a_customer_never_gets_an_email(self):
        customer = User.objects.create(username="code-customer", email="c@zitch.test")
        customer.set_password(PASSWORD)
        customer.save()
        with patch(SEND, side_effect=sent_ok) as send:
            self.assertEqual(self.login(password="wrong-pass").status_code, 401)
            self.assertEqual(self.login(ident="code-customer").status_code, 401)
        send.assert_not_called()
        self.assertFalse(OperatorLoginCode.objects.exists())

    def test_wrong_codes_count_and_the_fifth_cancels_the_code(self):
        code = self.request_code()
        wrong = f"{(int(code) + 1) % 1000000:06d}"
        for attempt in range(1, 5):
            response = self.login(wrong)
            self.assertEqual(response.json()["code"], "email_code_invalid", attempt)
            self.assertNotIn(wrong, response.content.decode())
        fifth = self.login(wrong)
        self.assertEqual(fifth.json()["code"], "email_code_expired")
        # Even the right code is refused once the code is cancelled.
        self.assertEqual(self.login(code).json()["code"], "email_code_expired")
        self.assertTrue(AuditLog.objects.filter(action="ops.login_mfa_failed").exists())

    def test_a_code_expires_after_ten_minutes(self):
        code = self.request_code()
        OperatorLoginCode.objects.update(created=timezone.now() - timedelta(minutes=11))
        self.assertEqual(self.login(code).json()["code"], "email_code_expired")

    def test_signing_in_again_within_a_minute_reuses_the_code_then_a_new_one_replaces_it(self):
        first = self.request_code()
        with patch(SEND, side_effect=sent_ok) as send:
            self.assertEqual(self.login().json()["code"], "email_code_required")
        send.assert_not_called()
        OperatorLoginCode.objects.update(created=timezone.now() - timedelta(seconds=61))
        second = self.request_code()
        if second != first:
            self.assertEqual(self.login(first).json()["code"], "email_code_invalid")
        self.assertEqual(self.login(second).status_code, 200)

    def test_codes_per_hour_are_capped(self):
        for _ in range(OperatorLoginCode.MAX_PER_HOUR):
            OperatorLoginCode.objects.create(user=self.staff, code_hash="x", used=True)
        with patch(SEND, side_effect=sent_ok) as send:
            response = self.login()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["code"], "email_code_limit")
        send.assert_not_called()

    def test_a_failed_email_says_so_and_stores_no_code(self):
        with patch(SEND, return_value={"success": False, "http_status": 500}):
            response = self.login()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "email_code_unavailable")
        self.assertFalse(OperatorLoginCode.objects.exists())
        with patch(SEND, side_effect=RuntimeError("https://mail.example/secret?key=abc")):
            response = self.login()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("secret", response.content.decode())

    @override_settings(DEBUG=False)
    def test_unconfigured_email_fails_closed_outside_development(self):
        with patch(SEND, return_value={"success": True, "mock": True}):
            response = self.login()
        self.assertEqual(response.status_code, 503)
        self.assertFalse(OperatorLoginCode.objects.exists())

    def test_an_operator_with_no_email_cannot_get_a_code(self):
        User.objects.filter(pk=self.staff.pk).update(email="")
        with patch(SEND, side_effect=sent_ok) as send:
            response = self.login()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "email_code_unavailable")
        send.assert_not_called()

    def test_an_authenticator_replaces_the_email(self):
        secret = new_secret()
        OperatorTotp.objects.create(user=self.staff, secret=secret, confirmed=True,
                                    confirmed_at=timezone.now())
        with patch(SEND, side_effect=sent_ok) as send:
            self.assertEqual(self.login().json()["code"], "mfa_required")
            self.assertEqual(self.login(code_for(secret, current_step())).status_code, 200)
        send.assert_not_called()

    @override_settings(RATELIMIT_ENABLE=True)
    def test_sending_a_code_is_not_a_failed_sign_in_but_wrong_codes_are(self):
        from common.ratelimit import operator_login_locked

        # Under the per-address limit of ten sign-in requests per five minutes.
        for _ in range(4):
            OperatorLoginCode.objects.update(created=timezone.now() - timedelta(seconds=61))
            self.request_code()
        self.assertFalse(operator_login_locked(self.staff))
        for _ in range(5):
            self.login("000000")
            OperatorLoginCode.objects.filter(used=False).update(attempts=0)
        self.assertTrue(operator_login_locked(self.staff))

    def test_the_admin_api_sign_in_asks_for_the_same_code(self):
        code = self.request_code(path="/api/admin/login")
        response = self.login(code, path="/api/admin/login")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["token"])

    def test_mfa_status_reports_the_email_code(self):
        from accounts.models import AccessToken

        token = AccessToken.issue(self.staff, scope=AccessToken.ADMIN).key
        body = self.client.post("/api/ops/mfa/", data="{}", content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {token}").json()
        self.assertTrue(body["email_code"])
        self.assertEqual(body["email_to"], "c•••@zitch.test")

    @override_settings(OPS_LOGIN_EMAIL_CODE=False)
    def test_the_switch_turns_it_off(self):
        with patch(SEND, side_effect=sent_ok) as send:
            self.assertEqual(self.login().status_code, 200)
        send.assert_not_called()


@override_settings(OPS_LOGIN_EMAIL_CODE=True, OPS_REQUIRE_MFA=False)
class DjangoAdminLoginCodeTests(TestCase):
    password = "Admin-Code-Secret-54!"

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_superuser(
            "code-admin", "code-admin@example.test", self.password, phone=None)

    def login(self, code="", client=None):
        return (client or self.client).post("/admin/login/", {
            "username": self.user.username, "password": self.password, "code": code,
            "next": "/admin/"})

    def test_password_then_emailed_code_opens_the_admin(self):
        with patch(SEND, side_effect=sent_ok) as send:
            first = self.login()
        self.assertEqual(first.status_code, 200)
        self.assertContains(first, "We emailed a 6-digit sign-in code to c•••@example.test")
        self.assertNotIn("_auth_user_id", self.client.session)
        code = re.search(r"\b(\d{6})\b", send.call_args.args[1]).group(1)
        self.assertEqual(self.login(code).status_code, 302)
        self.assertIn(SESSION_PROOF_KEY, self.client.session)
        self.assertEqual(self.client.get("/admin/").status_code, 200)

    def test_a_session_from_before_the_codes_is_signed_out(self):
        self.client.force_login(self.user)
        response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response.url)
