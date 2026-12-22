"""A failed staff sign-in must always leave its audit row.

The masked identifier kept the whole email domain, so an identifier such as
"a@" and 200 letters was longer than the audit column. PostgreSQL refuses that:
the sign-in answered 500 and no row was written. SQLite does not enforce the
length, so the length itself is checked here.
"""
import json

from django.core.cache import cache
from django.test import Client, TestCase

from common.http import mask_pii
from whatsapp.models import AuditLog

LONG = "a@" + "b" * 200


class LongIdentifierTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()

    def assert_audited(self, action):
        row = AuditLog.objects.get(action=action)
        self.assertTrue(row.target.startswith("a***@b"))
        self.assertLessEqual(len(row.target), AuditLog._meta.get_field("target").max_length)

    def test_operator_portal(self):
        response = self.client.post("/api/ops/login/", data=json.dumps(
            {"identifier": LONG, "password": "Wrong#pass1"}), content_type="application/json")
        self.assertEqual(response.status_code, 401)
        self.assert_audited("ops.login_failed")

    def test_admin_console(self):
        response = self.client.post("/api/admin/login", data=json.dumps(
            {"email": LONG, "password": "Wrong#pass1"}), content_type="application/json")
        self.assertEqual(response.status_code, 401)
        self.assert_audited("admin.login_failed")

    def test_django_admin(self):
        self.client.post("/admin/login/", {"username": LONG, "password": "Wrong#pass1"})
        self.assert_audited("django_admin.login_failed")

    def test_an_ordinary_address_keeps_its_whole_domain(self):
        self.assertEqual(mask_pii("jane@zitch.ng"), "j***@zitch.ng")
