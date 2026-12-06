"""Reads the app waits on `success` for must send it.

`common.http.ok()` deliberately does not default `success: True` (a queued
transfer answers 200 without it, so the app says "processing"). The cost of that
rule is that a handler which does mean success has to say so, and these did not:

  * Loans and Get loan reported "could not load your loan details" on every visit;
  * My Fixed Saves and Fixed Save reported they could not load;
  * a verified meter or smartcard showed "Could not verify ..." in red, and the
    Electricity and Cable TV screens could not be paid at all.

The app tests mocked these replies WITH `success: true`, so both sides passed
their own suites while disagreeing. These tests pin the server side.
"""
import io
import json
from unittest import mock

from django.core.management import call_command
from django.test import Client, TestCase

from accounts.models import AccessToken, KnownDevice
from wallet.tests import make_user


class AppSuccessContractTests(TestCase):
    DEVICE = "dev-contract-known"

    def setUp(self):
        self.client = Client()
        self.user, _ = make_user("08015550001", "contract@zitch.test", balance="0", tier=2)
        self.token = AccessToken.issue(self.user).key
        KnownDevice.objects.create(user=self.user, device_id=self.DEVICE, model="Pixel 7")

    def post(self, path, payload=None):
        res = self.client.post(path, data=json.dumps({"access_token": self.token, **(payload or {})}),
                               content_type="application/json",
                               HTTP_AUTHORIZATION=f"Bearer {self.token}",
                               HTTP_X_ZITCH_DEVICE=self.DEVICE)
        return res, res.json()

    def assert_success(self, path, payload=None):
        res, body = self.post(path, payload)
        self.assertEqual(res.status_code, 200, (path, body))
        self.assertIs(body.get("success"), True, (path, body))
        return body

    def test_loans_status_and_quote(self):
        body = self.assert_success("/api/loans/status/")
        self.assertIn("product_available", body)
        if body["product_available"]:
            self.assert_success("/api/loans/quote/", {"amount": "10000", "tenure_days": 30})

    def test_savings_rates_list_and_quote(self):
        rates = self.assert_success("/api/savings/rates/")
        list_body = self.assert_success("/api/savings/list/")
        self.assertIsInstance(list_body["plans"], list)
        if rates["product_available"]:
            self.assert_success("/api/savings/quote/", {"amount": "10000", "days": 30})

    def test_cards_list(self):
        body = self.assert_success("/api/cards/list/")
        self.assertIsInstance(body["cards"], list)

    @mock.patch("utility.views.vtu_verify_customer",
                return_value={"success": True, "customer_name": "ADA EZE", "customer_address": "12 Allen Ave"})
    def test_a_verified_meter_says_success(self, _verify):
        body = self.assert_success("/api/utility/validate_meter/",
                                   {"disco": "1", "meter": "45067102154", "meter_type": "prepaid"})
        self.assertEqual(body["customer_name"], "ADA EZE")

    @mock.patch("utility.views.vtu_verify_customer",
                return_value={"success": True, "customer_name": "ADA EZE"})
    def test_a_verified_smartcard_says_success(self, _verify):
        body = self.assert_success("/api/utility/validate_iuc/", {"cablenetwork": "1", "iuc": "7032054653"})
        self.assertEqual(body["customer_name"], "ADA EZE")

    @mock.patch("exams.views.vtu_verify_customer",
                return_value={"success": True, "customer_name": "ADA EZE"})
    def test_a_verified_jamb_profile_says_success(self, _verify):
        call_command("seed_plans", stdout=io.StringIO())
        from exams.models import ExamProduct

        jamb = next((p for p in ExamProduct.objects.filter(active=True) if "jamb" in p.code.lower()), None)
        if jamb is None:
            self.skipTest("no JAMB product seeded")
        self.assert_success("/api/exams/verify/", {"exam": jamb.code, "profile_id": "1234567890"})

    @mock.patch("utility.views.vtu_verify_customer",
                return_value={"success": False, "message": "Meter not found"})
    def test_a_refused_meter_still_fails(self, _verify):
        res, body = self.post("/api/utility/validate_meter/",
                              {"disco": "1", "meter": "45067102154", "meter_type": "prepaid"})
        self.assertEqual(res.status_code, 400)
        self.assertNotEqual(body.get("success"), True)
