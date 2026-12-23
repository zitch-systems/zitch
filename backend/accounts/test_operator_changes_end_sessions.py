"""A password set by an operator ends the account's sessions, as one set in the app does.

The app's reset and the portal's freeze both sign every phone out. Django admin
and `seed_ops` changed the same fields and left the sessions alone, so whoever
had stolen the account stayed in.
"""
import json
import os
from unittest import mock

from django.core.management import call_command
from django.test import Client, TestCase

from accounts.models import AccessToken, RefreshToken, User
from wallet.tests import make_user

NEW_PASSWORD = "Fresh#pass456"


class OperatorChangesEndSessionsTests(TestCase):
    def setUp(self):
        self.user, self.token = make_user("08088880071", "stolen@zitch.test")
        self.refresh = RefreshToken.issue(self.user, device_id="thiefs-phone").key
        self.owner = User.objects.create_superuser(username="owner", email="owner@zitch.test",
                                                   password="Op#pass123")
        self.admin = Client()
        self.admin.force_login(self.owner)

    def api(self, path, body, **headers):
        return Client().post(path, json.dumps(body), content_type="application/json", **headers).status_code

    def assert_signed_out(self):
        with self.subTest("access token"):
            self.assertEqual(self.api("/api/limits/", {}, HTTP_AUTHORIZATION=f"Bearer {self.token}"), 401)
        with self.subTest("refresh token"):
            self.assertEqual(self.api("/api/token/refresh/", {"refresh_token": self.refresh},
                                      HTTP_X_ZITCH_DEVICE="thiefs-phone"), 401)

    def save_in_admin(self, **changes):
        url = f"/admin/accounts/user/{self.user.pk}/change/"
        form = self.admin.get(url).context["adminform"].form
        data = {name: form[name].value() for name in form.fields if form[name].value() not in (None, False)}
        for name in ("last_login", "date_joined"):
            value = data.pop(name, None)
            if value:
                data[f"{name}_0"], data[f"{name}_1"] = value.strftime("%Y-%m-%d"), value.strftime("%H:%M:%S")
        data.update(changes)
        response = self.admin.post(url, {k: v for k, v in data.items() if v is not None})
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and
                         response.context["adminform"].form.errors)

    def test_the_sessions_work_until_then(self):
        self.assertEqual(self.api("/api/limits/", {}, HTTP_AUTHORIZATION=f"Bearer {self.token}"), 200)
        self.assertEqual(self.api("/api/token/refresh/", {"refresh_token": self.refresh},
                                  HTTP_X_ZITCH_DEVICE="thiefs-phone"), 200)

    def test_a_password_set_in_django_admin(self):
        response = self.admin.post(f"/admin/accounts/user/{self.user.pk}/password/", {
            "password1": NEW_PASSWORD, "password2": NEW_PASSWORD, "usable_password": "true"})
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(NEW_PASSWORD))
        self.assert_signed_out()

    def test_switching_an_account_off_and_on_again_in_django_admin(self):
        self.save_in_admin(is_active=None)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.save_in_admin(is_active="on")
        self.assert_signed_out()

    def test_any_other_edit_leaves_them_signed_in(self):
        self.save_in_admin(first_name="Renamed")
        self.assertEqual(self.api("/api/limits/", {}, HTTP_AUTHORIZATION=f"Bearer {self.token}"), 200)

    def test_an_operator_changing_their_own_password(self):
        console = AccessToken.issue(self.owner, scope=AccessToken.ADMIN).key
        bearer = {"HTTP_AUTHORIZATION": f"Bearer {console}"}
        self.assertEqual(Client().get("/api/admin/me", **bearer).status_code, 200)
        response = self.admin.post("/admin/password_change/", {
            "old_password": "Op#pass123", "new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Client().get("/api/admin/me", **bearer).status_code, 401)

    def seed(self, *flags):
        with mock.patch.dict(os.environ, {"DJANGO_SUPERUSER_PASSWORD": NEW_PASSWORD}):
            call_command("seed_ops", "--username", "owner", "--role", "super_admin",
                         "--password-env", "DJANGO_SUPERUSER_PASSWORD", *flags, stdout=mock.Mock())

    def test_the_recovery_reset_of_an_operator(self):
        console = {"HTTP_AUTHORIZATION": f"Bearer {AccessToken.issue(self.owner, scope=AccessToken.ADMIN).key}"}
        self.seed("--preserve-existing-password")       # every ordinary deploy
        self.assertEqual(Client().get("/api/admin/me", **console).status_code, 200)
        self.seed()                                     # DJANGO_SUPERUSER_RESET_PASSWORD=true
        self.assertEqual(Client().get("/api/admin/me", **console).status_code, 401)
