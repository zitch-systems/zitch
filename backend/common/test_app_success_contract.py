"""Every endpoint whose app screen proceeds only on `success: true` must send it.

`common.http.ok` deliberately adds no `success` flag (a queued payment answers 200
without it), so a handler that means success has to say so. The meter and
smartcard checks did not: the backend confirmed the customer's name with HTTP 200,
the app (buyelectricity.tsx, buycable.tsx) requires `result.success === true`,
and so every electricity and cable purchase from the app stopped at "Could not
verify". Loans, savings and cards had the same gap on the screens that load them.
"""
import json
from unittest.mock import patch

from django.test import Client, TestCase

from utility.catalogue_fixtures import map_billers, map_cable
from wallet.services import get_or_create_wallet
from wallet.tests import make_user


class AppSuccessContractTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000071", "contract@zitch.test", balance="20000")
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0100000071"
        wallet.save(update_fields=["account_number"])
        map_billers()
        map_cable()

    def post(self, path, payload=None):
        body = {"access_token": self.token, **(payload or {})}
        res = self.client.post(path, data=json.dumps(body), content_type="application/json")
        self.assertEqual(res.status_code, 200, (path, res.content[:300]))
        return res.json()

    def test_meter_check_says_success(self):
        with patch("utility.views.vtu_verify_customer", return_value={
                "success": True, "customer_name": "ADA EZE", "customer_address": "1 Marina"}):
            body = self.post("/api/utility/validate_meter/",
                             {"disco": "1", "meter": "1234567890", "meter_type": "prepaid"})
        self.assertIs(body["success"], True)
        self.assertEqual(body["customer_name"], "ADA EZE")

    def test_smartcard_check_says_success(self):
        with patch("utility.views.vtu_verify_customer", return_value={
                "success": True, "customer_name": "ADA EZE"}):
            body = self.post("/api/utility/validate_iuc/", {"cablenetwork": "1", "iuc": "1234567890"})
        self.assertIs(body["success"], True)

    def test_loan_status_says_success(self):
        self.assertIs(self.post("/api/loans/status/")["success"], True)

    def test_savings_rates_and_list_say_success(self):
        self.assertIs(self.post("/api/savings/rates/")["success"], True)
        self.assertIs(self.post("/api/savings/list/")["success"], True)

    def test_card_list_says_success(self):
        self.assertIs(self.post("/api/cards/list/")["success"], True)
