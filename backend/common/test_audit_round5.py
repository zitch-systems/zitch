"""Regression tests for the fifth audit round that have no better home."""
import json

from django.contrib import admin
from django.core.cache import cache
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings

from accounts.models import User

from cards.models import VirtualCard
from loans.models import Loan
from savings.models import FixedSave


class ProductAdminIsReadOnlyForMoneyTests(SimpleTestCase):
    """Django admin could edit money and state on loans, savings plans and cards
    with no ledger row and no audit record: a repaid amount, a maturity date
    (moved to today, the plan was paid early with full interest), a card balance
    or a card status that never reached the issuer."""

    MONEY = {
        Loan: ("user", "principal", "interest", "tenure_days", "amount_repaid",
               "status", "due_date"),
        FixedSave: ("user", "principal", "interest", "rate", "duration_days",
                    "status", "paid_out", "matures_at"),
        VirtualCard: ("user", "card_token", "last4", "expiry", "balance", "status"),
    }

    def test_money_and_state_fields_cannot_be_edited(self):
        for model, fields in self.MONEY.items():
            readonly = set(admin.site._registry[model].readonly_fields)
            for field in fields:
                self.assertIn(field, readonly, f"{model.__name__}.{field}")

    def test_rows_cannot_be_added_or_deleted_by_hand(self):
        request = RequestFactory().get("/admin/")
        for model in self.MONEY:
            model_admin = admin.site._registry[model]
            self.assertFalse(model_admin.has_add_permission(request), model.__name__)
            self.assertFalse(model_admin.has_delete_permission(request), model.__name__)


@override_settings(RATELIMIT_ENABLE=True, ADMIN_LOGIN_MAX_FAILS=4, USER_LOGIN_MAX_FAILS=8)
class OperatorLockoutIsOneAllowancePerAccountTests(TestCase):
    """The failed sign-in allowance was kept per form and per identifier typed.
    One operator account answers to a username, an email and a phone on the
    Django admin, the admin API, the operator portal and the customer sign-in,
    so the setting's five tries were about 38 from rotating addresses."""

    PASSWORD = "Right#Horse9"

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = Client()
        self.staff = User.objects.create(
            username="opsadmin", email="opsadmin@zitch.test", phone="08031112222",
            is_staff=True, is_superuser=True)
        self.staff.set_password(self.PASSWORD)
        self.staff.save()

    def post(self, path, body):
        return self.client.post(path, data=json.dumps(body), content_type="application/json")

    def admin_api(self, identifier, password):
        return self.post("/api/admin/login", {"username": identifier, "password": password}).status_code

    def portal(self, identifier, password):
        return self.post("/api/ops/login/", {"identifier": identifier, "password": password}).status_code

    def customer(self, identifier, password):
        return self.post("/api/sigin/", {"email_or_phone": identifier, "password": password}).status_code

    def django_admin(self, identifier, password):
        return self.client.post("/admin/login/", {
            "username": identifier, "password": password, "code": "", "next": "/admin/"})

    def test_guesses_spread_over_forms_and_spellings_share_one_allowance(self):
        self.assertEqual(self.admin_api("opsadmin", "guess-1"), 401)
        self.assertEqual(self.admin_api("opsadmin@zitch.test", "guess-2"), 401)
        self.assertEqual(self.portal("08031112222", "guess-3"), 401)
        self.assertNotContains(self.django_admin("opsadmin", "guess-4"), "Too many failed attempts")
        # Four tries are spent. Every form now refuses, the right password included.
        self.assertEqual(self.admin_api("opsadmin", self.PASSWORD), 429)
        self.assertEqual(self.portal("opsadmin@zitch.test", self.PASSWORD), 429)
        self.assertEqual(self.customer("08031112222", self.PASSWORD), 429)
        response = self.django_admin("opsadmin@zitch.test", self.PASSWORD)
        self.assertContains(response, "Too many failed attempts")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_guesses_on_the_customer_form_count_against_the_operator_account(self):
        for attempt in range(4):
            self.assertEqual(self.customer("08031112222", f"guess-{attempt}"), 401)
        self.assertEqual(self.admin_api("opsadmin", self.PASSWORD), 429)
        self.assertEqual(self.portal("opsadmin", self.PASSWORD), 429)

    def test_a_full_operator_sign_in_resets_the_shared_allowance(self):
        for attempt in range(3):
            self.assertEqual(self.admin_api("opsadmin", f"guess-{attempt}"), 401)
        self.assertEqual(self.portal("opsadmin", self.PASSWORD), 200)
        self.assertEqual(self.admin_api("opsadmin@zitch.test", "guess-a"), 401)
        self.assertEqual(self.admin_api("opsadmin@zitch.test", "guess-b"), 401)

    def test_a_customer_sign_in_does_not_reset_it(self):
        """It proves the password alone. Resetting on it would hand someone who
        holds the password a fresh run at the second factor every time."""
        for attempt in range(3):
            self.assertEqual(self.admin_api("opsadmin", f"guess-{attempt}"), 401)
        self.assertNotIn(self.customer("08031112222", self.PASSWORD), (401, 429))
        self.assertEqual(self.admin_api("opsadmin@zitch.test", "guess-a"), 401)
        self.assertEqual(self.portal("opsadmin", self.PASSWORD), 429)

    def test_a_customer_account_has_no_operator_allowance(self):
        from common.ratelimit import note_operator_login_failure, operator_login_locked

        customer = User.objects.create(username="ada", phone="08035556666")
        for _ in range(10):
            note_operator_login_failure(customer)
            note_operator_login_failure(None)
        self.assertFalse(operator_login_locked(customer))
        self.assertFalse(operator_login_locked(None))
