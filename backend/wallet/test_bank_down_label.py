"""A page can tell "the bank is down" from "the bank turned this BVN down"."""
import json
from unittest.mock import patch

from django.test import TestCase, override_settings

from wallet.tests import make_user
from wallet.views import start_wema_identity


@override_settings(BANK_ACCOUNT_PROVIDER="partnership", WEMA_PARTNERSHIP_MODE="active")
class BankDownLabelTests(TestCase):
    def start(self, answer):
        user, _ = make_user("08030000051", "down@example.test", identity_verified=False)
        with patch("wallet.views._wema_funding_enabled", return_value=True), \
                patch("wallet.views.wema_provider.create_wallet_request", return_value=answer), \
                patch("wallet.views._adopt_existing_wema_account", return_value=None), \
                patch("wallet.views._account_from_an_earlier_try", return_value=None):
            response = start_wema_identity(user, bvn="22222222222")
        return response.status_code, json.loads(response.content)

    def test_no_answer_from_the_bank_is_labelled(self):
        status, body = self.start({"success": False, "transient": True, "message": "Down"})
        self.assertEqual((status, body), (502, {"message": "Down", "code": "bank_unavailable"}))

    def test_a_refusal_is_not(self):
        status, body = self.start({"success": False, "transient": False, "message": "Invalid BVN"})
        self.assertEqual((status, body), (502, {"message": "Invalid BVN"}))
