"""Tests for the Wema / ALAT client (utility.wema), no real credentials needed:
- MOCK mode (no keys): funding/enquiry/transfer return success stubs offline.
- SIMULATION: mock served even in prod (WEMA_SIMULATION); fails closed without it.
- Simulated LIVE: utility.wema.requests patched to build the real request and parse
  ALAT's two envelope shapes ({status,...} and {result,hasError,...}).
"""
import json
import os
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from django.test import Client, SimpleTestCase, TestCase, override_settings

from utility import wema

WEMA_LIVE = {"BASE_URL": "https://apiplayground.alat.ng", "CHANNEL_ID": "chan-1",
             "KEYS": {"wallet": "subkey", "card": "", "airtime": "", "bills": "",
                      "upgrade": "upgradekey", "kyc": "", "remita": "", "bnpl": ""},
             "SECURITY_INFO": "sec", "SIMULATION": False}
WEMA_NOKEY = {**WEMA_LIVE, "CHANNEL_ID": "", "KEYS": {"wallet": ""}, "SECURITY_INFO": ""}
WEMA_VAS = {**WEMA_LIVE, "KEYS": {"wallet": "subkey", "airtime": "airkey", "bills": "billkey"},
            "SOURCE_ACCOUNT": "0100000001"}
WEMA_REMITA = {
    **WEMA_LIVE,
    "KEYS": {"wallet": "subkey", "remita": "remita-key"},
    "SOURCE_ACCOUNT": "0100000001",
}


def _resp(body, status=200):
    # A REAL int status_code, not a MagicMock attribute: _raise_if_ambiguous
    # compares it numerically, and money paths turn on the answer. A mock that
    # silently isn't a number would make every one of these tests exercise a
    # code path the gateway never takes.
    m = MagicMock()
    m.json.return_value = body
    m.status_code = status
    return m


class BillerTransportSourceMixin:
    """Wire/parser tests receive a source already approved by the wallet layer."""
    def setUp(self):
        super().setUp()
        resolver = patch("wallet.services.biller_source_for_transaction",
            side_effect=lambda reference, *, amount, source_account="": source_account)
        resolver.start()
        self.addCleanup(resolver.stop)


class WemaMockTests(BillerTransportSourceMixin, SimpleTestCase):
    def test_mock_mode_active(self):
        self.assertFalse(wema.wema_live())

    def test_funding_and_enquiry_mock(self):
        r = wema.create_wallet_request("08030000000", "a@b.com", bvn="22222222222")
        self.assertTrue(r["success"])
        self.assertTrue(r["tracking_id"])
        self.assertTrue(wema.validate_wallet_otp("08030000000", "123456", r["tracking_id"], bvn=True)["success"])
        acct = wema.get_account_details("08030000000", bvn=True)
        self.assertTrue(acct["success"])
        self.assertTrue(acct["account_number"])
        self.assertTrue(wema.resolve_account("0123456789", "035")["success"])
        self.assertTrue(wema.get_banks()["success"])

    def test_transfer_and_credit_mock(self):
        self.assertTrue(wema.transfer(1000, "REF-1", "test", source_account="01", destination_account="02",
                                      destination_bank_code="035", destination_bank_name="Wema",
                                      destination_name="ADA")["success"])
        self.assertTrue(wema.credit_wallet(1000, "REF-2", "test", destination_account="01")["success"])

    def test_vas_mock(self):
        self.assertTrue(wema.purchase_airtime(500, "R", "08030000000", "MTN", source_account="01")["success"])
        self.assertTrue(wema.purchase_data(500, "R2", "08030000000", "MTN", "PKG", source_account="01")["success"])
        self.assertTrue(wema.get_data_plans("MTN")["success"])
        self.assertTrue(wema.get_bills()["success"])
        self.assertTrue(wema.validate_bill_customer("1234567890", "PKG")["success"])
        self.assertTrue(wema.pay_bill(2000, "R3", package_id="PKG", identifier="1234567890",
                                      source_account="01")["success"])


@override_settings(DEBUG=False, TESTING=False)
class WemaSimulationTests(SimpleTestCase):
    def test_prod_without_keys_fails_closed(self):
        with override_settings(WEMA={**WEMA_NOKEY, "SIMULATION": False}):
            self.assertFalse(wema.wema_simulation())
            self.assertFalse(wema.create_wallet_request("080", "a@b.com", nin="1")["success"])
            self.assertFalse(wema.resolve_account("0123456789", "035")["success"])
            self.assertFalse(wema.transfer(1000, "R", "n", source_account="1", destination_account="2",
                                           destination_bank_code="035", destination_bank_name="W",
                                           destination_name="X")["success"])

    def test_simulation_serves_mock_in_prod(self):
        with override_settings(WEMA={**WEMA_NOKEY, "SIMULATION": True}):
            self.assertTrue(wema.wema_simulation())
            self.assertTrue(wema.get_account_details("080")["account_number"])
            self.assertEqual(wema.wema_diagnostics()["status"], "simulation")


class WemaRenderBlueprintTests(SimpleTestCase):
    def test_wema_crons_share_the_web_simulation_safety_switches(self):
        blueprint = (Path(__file__).resolve().parents[2] / "render.yaml").read_text(encoding="utf-8")
        # These are the crons that TALK TO A RAIL, and so must know whether the
        # deploy is simulated — otherwise a cron makes real calls while the web
        # service believes nothing can move money. zitch-integrity-check is absent
        # on purpose: it compares the ledger to our own stored balances and reaches
        # no provider at all. zitch-reconcile-vtu is absent because it no longer
        # exists — VAS settlement moved into reconcile_wema when the retired rail was
        # removed, and the cron was deleted with it.
        # The scheduler cron (zitch-reconcile-wema-ry6y) runs every job that does,
        # reconcile_balances and settlement_report included.
        for service in ("zitch-reconcile-wema-ry6y",):
            marker = f"name: {service}\n"
            self.assertIn(marker, blueprint)
            block = blueprint.split(marker, 1)[1].split("\n  - type:", 1)[0]
            for key in ("WEMA_SIMULATION", "ALLOW_PRODUCTION_SIMULATION"):
                self.assertIn(f"- key: {key}", block, f"{service} is missing {key}")
                self.assertIn(
                    f"envVarKey: {key}",
                    block,
                    f"{service} must source {key} from the web service",
                )


@override_settings(WEMA=WEMA_LIVE)
class WemaLiveTests(SimpleTestCase):
    def test_wema_live_true(self):
        self.assertTrue(wema.wema_live())

    @override_settings(WEMA={
        **WEMA_LIVE,
        "BASE_URLS": {"face_account": "https://lagos-alat-blueapi.azure-api.net"},
        "KEYS": {**WEMA_LIVE["KEYS"], "face_account": "face-sub-key"},
    })
    @patch("utility.wema.requests.post")
    def test_face_correlation_creates_bvn_wallet_on_the_face_product(self, mock_post):
        mock_post.return_value = _resp({"status": True, "message": "Processing",
                                        "data": {"accountGenerationStatus": "Pending"}})
        result = wema.create_wallet_with_face(
            "08030000000", "ada@example.com", identity_type="bvn",
            identity_value="22222222222", correlation_id="COR-123",
        )
        self.assertTrue(result["success"])
        self.assertEqual(
            mock_post.call_args.args[0],
            "https://lagos-alat-blueapi.azure-api.net/create-account-face/"
            "api/partnership/tier1-bvn-withoutOtp-v2",
        )
        self.assertEqual(mock_post.call_args.kwargs["json"], {
            "phoneNumber": "08030000000",
            "email": "ada@example.com",
            "bvn": "22222222222",
            "correlationId": "COR-123",
        })
        headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-api-key"], "chan-1")
        self.assertEqual(headers["Ocp-Apim-Subscription-Key"], "face-sub-key")

    @override_settings(WEMA={
        **WEMA_LIVE,
        "KEYS": {**WEMA_LIVE["KEYS"], "face_account": "face-sub-key"},
    })
    @patch("utility.wema.requests.post")
    def test_face_correlation_selects_the_nin_without_otp_endpoint(self, mock_post):
        mock_post.return_value = _resp({"status": True, "data": {}})
        wema.create_wallet_with_face(
            "08030000000", "ada@example.com", identity_type="nin",
            identity_value="12345678901", correlation_id="COR-456",
        )
        self.assertTrue(mock_post.call_args.args[0].endswith(
            "/create-account-face/api/partnership/tier1-nin-withoutOtp-v2"))
        self.assertEqual(mock_post.call_args.kwargs["json"]["nin"], "12345678901")

    @patch("utility.wema.requests.get", side_effect=requests.ReadTimeout)
    def test_interactive_name_enquiry_uses_supplied_timeout(self, mock_get):
        result = wema.resolve_account("0123456789", "035", timeout=(2, 4))
        self.assertFalse(result["success"])
        self.assertTrue(result["unreachable"])
        self.assertEqual(mock_get.call_args.kwargs["timeout"], (2, 4))

    @patch("utility.wema.time.sleep")
    @patch("utility.wema.requests.get")
    def test_name_enquiry_asks_again_after_a_gateway_502(self, mock_get, mock_sleep):
        # 3 Dec 2026: the bank answered the name check with HTTP 502 and the
        # transfer ended there. It is a read, so it is asked again.
        mock_get.side_effect = [
            _resp({}, status=502),
            _resp({"result": {"accountName": "ADA EZE", "bankCode": "100004"},
                   "hasError": False}),
        ]
        r = wema.resolve_account("0123456789", "100004")
        self.assertTrue(r["success"])
        self.assertEqual(r["name"], "ADA EZE")
        self.assertEqual(mock_get.call_count, 2)
        mock_sleep.assert_called_once()

    @patch("utility.wema.time.sleep")
    @patch("utility.wema.requests.get")
    def test_name_enquiry_gives_up_after_three_gateway_failures(self, mock_get, mock_sleep):
        mock_get.return_value = _resp({}, status=502)
        with self.assertLogs("zitch", level="WARNING") as logs:
            r = wema.resolve_account("0123456789", "100004")
        self.assertFalse(r["success"])
        self.assertTrue(r["unreachable"])
        self.assertEqual(mock_get.call_count, 3)
        self.assertTrue(any("wema_name_enquiry_unanswered" in line and "http_status=502" in line
                            for line in logs.output))

    @patch("utility.wema.time.sleep")
    @patch("utility.wema.requests.get")
    def test_name_enquiry_does_not_repeat_a_read_timeout_or_a_refusal(self, mock_get, mock_sleep):
        mock_get.side_effect = requests.ReadTimeout
        self.assertTrue(wema.resolve_account("0123456789", "035")["unreachable"])
        self.assertEqual(mock_get.call_count, 1)
        mock_get.reset_mock(side_effect=True)
        mock_get.return_value = _resp({}, status=409)
        self.assertTrue(wema.resolve_account("0123456789", "035")["unreachable"])
        self.assertEqual(mock_get.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("utility.wema.time.sleep")
    @patch("utility.wema.time.monotonic")
    @patch("utility.wema.requests.get")
    def test_name_enquiry_retry_stops_at_the_callers_time_budget(self, mock_get, mock_clock,
                                                                 mock_sleep):
        # A WhatsApp form waits (2, 4): a 502 that took 5.8s leaves no room.
        mock_clock.side_effect = [0.0, 5.8]
        mock_get.return_value = _resp({}, status=502)
        self.assertTrue(wema.resolve_account("0123456789", "035", timeout=(2, 4))["unreachable"])
        self.assertEqual(mock_get.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("utility.wema.requests.get")
    def test_name_enquiry_live(self, mock_get):
        mock_get.return_value = _resp({"result": {"accountName": "ADA EZE", "bankCode": "035"},
                                       "hasError": False})
        r = wema.resolve_account("0123456789", "035")
        self.assertTrue(r["success"])
        self.assertEqual(r["name"], "ADA EZE")
        # correct headers: subscription key + channel id (access on debit product)
        headers = mock_get.call_args[1]["headers"]
        self.assertEqual(headers["Ocp-Apim-Subscription-Key"], "subkey")
        self.assertEqual(headers["access"], "chan-1")
        self.assertTrue(mock_get.call_args[0][0].endswith("/debit-wallet/api/Shared/AccountNameEnquiry/035/0123456789"))

    @patch("utility.wema.requests.get")
    def test_balance_live(self, mock_get):
        # GetAccountV2 envelope is {result, successful, message} — no status/hasError.
        mock_get.return_value = _resp({"result": {"availableBalance": "8420.10", "walletStatus": "Active"},
                                       "successful": True})
        r = wema.get_balance("0123456789")
        self.assertTrue(r["success"])          # must not be dropped by the envelope mismatch
        self.assertEqual(r["balance_naira"], Decimal("8420.10"))
        self.assertEqual(mock_get.call_args[1]["headers"]["x-api-key"], "chan-1")  # acct-mgt uses x-api-key

    @override_settings(WEMA=WEMA_VAS)
    @patch("utility.wema.requests.get")
    def test_dedicated_pool_balance_uses_bills_credentials_and_matches_the_source(self, mock_get):
        mock_get.side_effect = [
            _resp({"successful": False, "message": "Account is not linked"}, status=400),
            _resp({"successful": True, "result": {
                "poolAccountNumber": "0100000001", "availableBalance": "420.10"}}),
        ]
        result = wema.get_source_account_balance("0100000001")
        self.assertEqual(result["balance_naira"], Decimal("420.10"))
        url = mock_get.call_args.args[0]
        self.assertTrue(url.endswith("/bills-payment/api/PartnerPayment/CheckPoolAccountBalance"))
        self.assertEqual(mock_get.call_args.kwargs["params"], {})
        self.assertEqual(mock_get.call_args.kwargs["headers"]["access"], "chan-1")
        self.assertEqual(mock_get.call_args.kwargs["headers"]["Ocp-Apim-Subscription-Key"], "billkey")

    @override_settings(WEMA=WEMA_VAS)
    @patch("utility.wema.requests.get")
    def test_dedicated_pool_does_not_count_unattributed_or_different_balance(self, mock_get):
        for account in (None, "0100000002"):
            with self.subTest(account=account):
                mock_get.return_value = _resp({"successful": True, "result": {
                    "poolAccountNumber": account, "availableBalance": "420.10"}})
                result = wema.check_pool_account_balance("0100000001")
                self.assertFalse(result["success"])
                self.assertIsNone(result["balance_naira"])
                self.assertFalse(result["account_matches"])

    @patch("utility.wema.requests.get")
    def test_balance_rejects_malformed_or_missing_balance_without_raising(self, mock_get):
        for body in ([], None, "upstream error", {"successful": True, "result": []},
                     {"successful": True, "result": ["invalid"]},
                     {"successful": True, "result": "invalid"},
                     {"successful": True, "result": {"availableBalance": "NaN"}},
                     {"successful": True, "result": {}}):
            with self.subTest(body=body):
                mock_get.return_value = _resp(body)
                result = wema.get_balance("0123456789")
                self.assertFalse(result["success"])
                self.assertIsNone(result["balance_naira"])

    @patch("utility.wema.requests.get")
    def test_balance_invalid_json_is_unreadable_with_http_diagnostic(self, mock_get):
        mock_get.return_value = _resp(None, status=400)
        mock_get.return_value.json.side_effect = ValueError("upstream HTML page")
        result = wema.get_balance("0123456789")
        self.assertFalse(result["success"])
        self.assertIsNone(result["balance_naira"])
        self.assertEqual(result["diagnostic"]["http_status"], 400)

    @patch("utility.wema.requests.get")
    def test_balance_rejects_success_body_on_http_error(self, mock_get):
        mock_get.return_value = _resp({
            "successful": True, "result": {"availableBalance": "5000"}}, status=400)
        result = wema.get_balance("0123456789")
        self.assertFalse(result["success"])
        self.assertIsNone(result["balance_naira"])
        self.assertEqual(result["diagnostic"]["http_status"], 400)

    @patch("utility.wema.requests.get")
    def test_zero_available_balance_is_valid_and_never_replaced_with_ledger_balance(self, mock_get):
        mock_get.return_value = _resp({
            "successful": True, "result": {"availableBalance": "0.00", "ledgerBalance": "99.00"}})
        result = wema.get_balance("0123456789")
        self.assertTrue(result["success"])
        self.assertEqual(result["balance_naira"], Decimal("0.00"))

    @patch("utility.wema.requests.post")
    def test_transaction_history_uses_wema_documented_payload(self, mock_post):
        mock_post.return_value = _resp({
            "result": [{"referenceId": "338135484403", "amount": 100,
                        "creditType": "Credit", "status": "Default"}],
            "successful": True,
            "message": "Successful!",
        })

        result = wema.get_transactions(
            "0410530975", "2026-07-01", "2026-08-20", keyword="payment"
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["transactions"][0]["referenceId"], "338135484403")
        self.assertTrue(mock_post.call_args.args[0].endswith(
            "/ws-acct-mgt/api/AccountMaintenance/CustomerAccount/transhistoryV2"
        ))
        self.assertEqual(mock_post.call_args.kwargs["json"], {
            "accountNumber": "0410530975",
            "from": "2026-07-01",
            # A week after: `to` is an instant, the statement must include the
            # whole of 20 August, and the bank dates a weekend transaction on
            # its next business day (utility/test_history_window.py).
            "to": "2026-08-27",
            "keyWord": "payment",
        })
        headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-api-key"], "chan-1")
        self.assertEqual(headers["Ocp-Apim-Subscription-Key"], "subkey")

    @patch("utility.wema.requests.get")
    @patch("utility.wema.requests.post")
    def test_transaction_history_no_record_found_is_empty_history(self, mock_post, mock_get):
        mock_post.return_value = _resp({"message": "No record found."}, status=400)
        mock_get.return_value = _resp({"successful": True, "result": {"availableBalance": "100.00"}})

        result = wema.get_transactions("0410530975", "2026-07-01", "2026-08-20")

        self.assertNotIn("keyWord", mock_post.call_args.kwargs["json"])
        self.assertTrue(result["success"])
        self.assertEqual(result["transactions"], [])
        self.assertTrue(result["empty"])

    @patch("utility.wema.requests.post")
    def test_transaction_history_http_error_cannot_authorize_credits(self, mock_post):
        mock_post.return_value = _resp({
            "successful": True,
            "result": [{"referenceId": "REJECTED-REFERENCE", "amount": 100,
                        "creditType": "Credit", "status": "Successful"}],
        }, status=403)
        result = wema.get_transactions("0410530975", "2026-07-01", "2026-08-20")
        self.assertFalse(result["success"])
        self.assertFalse(result["complete"])

    @staticmethod
    def _edge_page():
        # What the bank's edge sent on 16 Nov 2026 21:21 UTC: HTML, 403, no
        # API-gateway request id.
        m = _resp(None, status=403)
        m.content = b"<html><head><title>403 Forbidden</title></head><body></body></html>"
        m.headers = {"Content-Type": "text/html"}
        m.json.side_effect = ValueError("not json")
        return m

    @patch("utility.wema.time.sleep")
    @patch("utility.wema.requests.post")
    def test_statement_read_survives_one_edge_block_page(self, mock_post, mock_sleep):
        ok = _resp({"result": [{"referenceId": "R1", "amount": 100, "creditType": "Credit"}],
                    "successful": True})
        ok.content = b"{}"
        mock_post.side_effect = [self._edge_page(), ok]
        result = wema.get_transactions("0410530975", "2026-07-01", "2026-08-20")
        self.assertTrue(result["success"])
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once()

    @patch("utility.wema.time.sleep")
    @patch("utility.wema.requests.post")
    def test_statement_read_still_fails_when_the_edge_keeps_blocking(self, mock_post, mock_sleep):
        mock_post.side_effect = lambda *a, **k: self._edge_page()
        result = wema.get_transactions("0410530975", "2026-07-01", "2026-08-20")
        self.assertFalse(result["success"])
        self.assertEqual(mock_post.call_count, 1 + len(wema._EDGE_RETRY_DELAYS))

    @patch("utility.wema.time.sleep")
    @patch("utility.wema.requests.post")
    def test_a_gateway_json_403_is_not_retried(self, mock_post, mock_sleep):
        refused = _resp({"successful": False, "message": "Forbidden"}, status=403)
        refused.content = b'{"successful": false}'
        mock_post.return_value = refused
        wema.get_transactions("0410530975", "2026-07-01", "2026-08-20")
        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()

    def test_naira_tolerates_formatting(self):
        self.assertEqual(wema._naira("1,000.50"), Decimal("1000.50"))
        self.assertEqual(wema._naira("₦2,500"), Decimal("2500.00"))
        self.assertEqual(wema._naira("3000"), Decimal("3000.00"))
        self.assertIsNone(wema._naira("N/A"))
        self.assertIsNone(wema._naira(None))

    def test_normalize_transaction_credit(self):
        n = wema.normalize_transaction({"referenceId": "R1", "amount": "1,200.00",
                                        "creditType": "Credit", "narration": "in"})
        self.assertTrue(n["is_credit"])
        self.assertEqual(n["reference"], "R1")
        self.assertEqual(n["amount_naira"], Decimal("1200.00"))

    @patch("utility.wema.requests.get")
    def test_failed_name_enquiry_carries_the_gateway_reason(self, mock_get):
        # Without this the caller falls back to a bare "Could not verify this account
        # number", which hides whether the account or our bank_code is the problem.
        mock_get.return_value = _resp(
            {"result": {}, "hasError": True,
             "errorMessage": "Account enquiry failed, confirm that the account number is valid"})
        r = wema.resolve_account("0123456789", "058")
        self.assertFalse(r["success"])
        self.assertEqual(r["message"],
                         "Account enquiry failed, confirm that the account number is valid")

    @patch("utility.wema.requests.get")
    def test_a_refused_enquiry_names_the_check_that_refused_it(self, mock_get):
        # 16 Nov 2026: a Moniepoint enquiry came back WITH an accountName and was
        # refused; the log could not say why.
        mock_get.return_value = _resp(
            {"result": {"accountName": "ADA EZE", "accountNumber": "5486951723",
                        "bankCode": None}, "hasError": True, "errorMessage": "x"})
        with self.assertLogs("zitch", level="WARNING") as logs:
            r = wema.resolve_account("5486951723", "090405")
        self.assertFalse(r["success"])
        line = "\n".join(logs.output)
        self.assertIn("failed=envelope_ok", line)
        self.assertNotIn("has_name", line)

    @patch("utility.wema.requests.get")
    def test_a_provider_branded_enquiry_reason_is_not_leaked(self, mock_get):
        mock_get.return_value = _resp({"result": {}, "hasError": True,
                                       "errorMessage": "Kindly download ALAT to continue"})
        self.assertEqual(wema.resolve_account("0123456789", "058")["message"], "Request failed")

    @patch("utility.wema.requests.post")
    def test_transfer_live_sends_securityinfo(self, mock_post):
        mock_post.return_value = _resp({"result": {"status": "SUCCESS", "transactionReference": "REF-1",
                                                    "platformTransactionReference": "WEMA-9"}, "hasError": False})
        r = wema.transfer(1000, "REF-1", "test", source_account="01", destination_account="02",
                          destination_bank_code="035", destination_bank_name="Wema", destination_name="ADA")
        self.assertTrue(r["success"])
        self.assertEqual(r["platform_reference"], "WEMA-9")
        body = mock_post.call_args[1]["json"]
        self.assertEqual(
            body["securityInfo"], wema.security_info_for_reference("REF-1")
        )
        self.assertNotEqual(body["securityInfo"], "sec")  # the private seed is never sent
        self.assertEqual(body["transactionReference"], "REF-1")
        self.assertEqual(body["destinationAccountNumber"], "02")

    @override_settings(WEMA={**WEMA_LIVE, "SECURITY_INFO": ""})
    @patch("utility.wema.requests.post")
    def test_transfer_never_sends_a_blank_securityinfo(self, mock_post):
        # ALAT rejects a money-movement call carrying an empty securityInfo
        # ("Security Info must not be empty"), so an environment with keys but no
        # WEMA_SECURITY_INFO falls back to a stable SECRET_KEY-derived value.
        mock_post.return_value = _resp({"result": {"status": "SUCCESS", "transactionReference": "REF-2"},
                                        "hasError": False})
        wema.transfer(1000, "REF-2", "test", source_account="01", destination_account="02",
                      destination_bank_code="035", destination_bank_name="Wema", destination_name="ADA")
        sent = mock_post.call_args[1]["json"]["securityInfo"]
        self.assertTrue(sent)
        # Stable for one reference, unique across references, and identical to what
        # the authorization callback recomputes.
        self.assertEqual(sent, wema.security_info_for_reference("REF-2"))
        self.assertNotEqual(sent, wema.security_info_for_reference("REF-OTHER"))
        self.assertNotEqual(sent, wema.security_info_value())

    @override_settings(WEMA={**WEMA_LIVE, "SECURITY_INFO": "  sec  "})
    def test_configured_security_info_wins_and_is_trimmed(self):
        self.assertEqual(wema.security_info_value(), "sec")

    @patch("utility.wema.requests.post", side_effect=requests.Timeout("socket timed out"))
    def test_transfer_timeout_is_ambiguous_and_never_refundable(self, _mock_post):
        result = wema.transfer(
            1000, "REF-TIMEOUT", "test", source_account="01",
            destination_account="02", destination_bank_code="035",
            destination_bank_name="Wema", destination_name="ADA",
        )
        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])
        self.assertNotIn("socket timed out", result["message"])

    @patch("utility.wema.requests.post", side_effect=requests.Timeout("socket timed out"))
    def test_credit_timeout_is_ambiguous_and_never_retryable(self, _mock_post):
        result = wema.credit_wallet(
            1000, "REF-CREDIT-TIMEOUT", "test", destination_account="01",
        )
        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])
        self.assertNotIn("socket timed out", result["message"])

    @patch("utility.wema.requests.post")
    def test_credit_non_json_response_stays_pending(self, mock_post):
        # HTTP 200 carrying an HTML error page: the status code is fine, the BODY
        # is unparseable, so this must exercise the ValueError path (not the
        # ambiguous-status one) and still hold the credit as pending.
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.side_effect = ValueError("gateway returned HTML")
        result = wema.credit_wallet(
            1000, "REF-CREDIT-HTML", "test", destination_account="01",
        )
        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])
        self.assertNotIn("gateway returned HTML", result["message"])

    @patch("utility.wema.requests.get")
    def test_credit_status_uses_authenticated_credit_endpoint(self, mock_get):
        mock_get.return_value = _resp(
            {"result": {"data": {"status": "SUCCESS",
                                  "transactionReference": "REF-CREDIT-OK",
                                  "platformTransactionReference": "WEMA-CREDIT-9"}},
             "hasError": False}
        )
        result = wema.confirm_credit_status("REF-CREDIT-OK")
        self.assertTrue(result["success"])
        self.assertEqual(result["platform_reference"], "WEMA-CREDIT-9")
        self.assertEqual(mock_get.call_args[1]["headers"]["access"], "chan-1")
        self.assertEqual(mock_get.call_args[1]["headers"]["Ocp-Apim-Subscription-Key"], "subkey")
        self.assertTrue(
            mock_get.call_args[0][0].endswith(
                "/credit-wallet/api/IntraBankTransfer/"
                "ConfirmClientTransferStatus/REF-CREDIT-OK"
            )
        )

    @patch("utility.wema.requests.post")
    def test_transfer_envelope_success_does_not_override_failed_status(self, mock_post):
        mock_post.return_value = _resp(
            {"result": {"status": "DECLINED", "transactionReference": "REF-BAD"},
             "hasError": False}
        )
        result = wema.transfer(
            1000, "REF-BAD", "test", source_account="01",
            destination_account="02", destination_bank_code="035",
            destination_bank_name="Wema", destination_name="ADA",
        )
        self.assertFalse(result["success"])
        self.assertFalse(result["pending"])

    @patch("utility.wema.requests.post")
    def test_transfer_unknown_accepted_status_remains_pending(self, mock_post):
        mock_post.return_value = _resp(
            {"result": {"status": "QUEUED_AT_SWITCH", "transactionReference": "REF-WAIT"},
             "hasError": False}
        )
        result = wema.transfer(
            1000, "REF-WAIT", "test", source_account="01",
            destination_account="02", destination_bank_code="035",
            destination_bank_name="Wema", destination_name="ADA",
        )
        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])

    @patch("utility.wema.requests.post")
    def test_direct_transfer_numeric_401_is_terminal_auth_failure(self, mock_post):
        mock_post.return_value = _resp(
            {"result": {"transactionStatus": 401,
                        "transactionReference": "REF-DIRECT-401"},
             "hasError": False}
        )
        result = wema.transfer(
            1000, "REF-DIRECT-401", "test", source_account="01",
            destination_account="02", destination_bank_code="035",
            destination_bank_name="Wema", destination_name="ADA",
        )
        self.assertFalse(result["success"])
        self.assertFalse(result["pending"])

    @patch("utility.wema.requests.get")
    def test_status_requery_accepts_direct_result_shape(self, mock_get):
        mock_get.return_value = _resp(
            {"result": {"transactionStatus": "Successful",
                        "transactionReference": "REF-DIRECT"},
             "hasError": False}
        )
        result = wema.confirm_transfer_status("REF-DIRECT")
        self.assertTrue(result["success"])
        self.assertFalse(result["pending"])
        self.assertEqual(result["status"], "SUCCESSFUL")

    @patch("utility.wema.requests.get")
    def test_status_requery_numeric_200_is_payment_success(self, mock_get):
        mock_get.return_value = _resp(
            {"result": {"transactionStatus": 200,
                        "transactionReference": "REF-200"},
             "hasError": False}
        )
        result = wema.confirm_transfer_status("REF-200")
        self.assertTrue(result["success"])
        self.assertFalse(result["pending"])
        self.assertEqual(result["status"], "200")

    @patch("utility.wema.requests.get")
    def test_status_requery_numeric_400_is_payment_failure(self, mock_get):
        mock_get.return_value = _resp(
            {"result": {"transactionStatus": 400,
                        "transactionReference": "REF-400"},
             "hasError": False}
        )
        result = wema.confirm_transfer_status("REF-400")
        self.assertFalse(result["success"])
        self.assertFalse(result["pending"])
        self.assertEqual(result["status"], "400")

    @patch("utility.wema.requests.get")
    def test_status_requery_numeric_401_stays_pending(self, mock_get):
        mock_get.return_value = _resp(
            {"result": {"transactionStatus": 401,
                        "transactionReference": "REF-401"},
             "hasError": False}
        )
        result = wema.confirm_transfer_status("REF-401")
        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])
        self.assertEqual(result["status"], "401")

    @patch("utility.wema.requests.get")
    def test_numeric_401_lookup_does_not_conflict_with_successful_fallback(self, mock_get):
        mock_get.side_effect = [
            _resp({"result": {"transactionStatus": 401,
                              "transactionReference": "CLIENT-401"},
                   "hasError": False}),
            _resp({"result": {"transactionStatus": 200,
                              "transactionReference": "PLATFORM-OK"},
                   "hasError": False}),
        ]
        result = wema.confirm_transfer_status(
            "CLIENT-401", platform_reference="PLATFORM-OK")
        self.assertTrue(result["success"])
        self.assertFalse(result["pending"])
        self.assertEqual(result["lookup_reference"], "PLATFORM-OK")
        self.assertNotIn("conflict", result)

    @patch("utility.wema.requests.get")
    def test_status_requery_pending_is_not_delivery_success(self, mock_get):
        mock_get.return_value = _resp(
            {"result": {"data": {"status": "PENDING",
                                    "transactionReference": "REF-WAIT"}},
             "hasError": False}
        )
        result = wema.confirm_transfer_status("REF-WAIT")
        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])

    @patch("utility.wema.requests.get")
    def test_status_requery_falls_back_to_platform_reference(self, mock_get):
        mock_get.side_effect = [
            _resp({"result": None, "hasError": True,
                   "errorMessage": "Transaction not found"}),
            _resp({"result": {"status": "Successful",
                              "transactionReference": "PLATFORM-123"},
                   "hasError": False}),
        ]

        result = wema.confirm_transfer_status(
            "CLIENT-123", platform_reference="PLATFORM-123")

        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "SUCCESSFUL")
        self.assertEqual(result["lookup_reference"], "PLATFORM-123")
        self.assertEqual(mock_get.call_count, 2)
        self.assertTrue(mock_get.call_args_list[0].args[0].endswith("/CLIENT-123"))
        self.assertTrue(mock_get.call_args_list[1].args[0].endswith("/PLATFORM-123"))

    @patch("utility.wema.requests.get")
    def test_status_requery_checks_every_distinct_reference_after_terminal_answer(self, mock_get):
        mock_get.side_effect = [
            _resp({"result": {"status": "Successful",
                              "transactionReference": "CLIENT-ALL"},
                   "hasError": False}),
            _resp({"result": {"status": "Completed",
                              "transactionReference": "PLATFORM-ALL"},
                   "hasError": False}),
        ]

        result = wema.confirm_transfer_status(
            "CLIENT-ALL", platform_reference="PLATFORM-ALL")

        self.assertTrue(result["success"])
        self.assertFalse(result["pending"])
        self.assertEqual(mock_get.call_count, 2)
        self.assertTrue(mock_get.call_args_list[0].args[0].endswith("/CLIENT-ALL"))
        self.assertTrue(mock_get.call_args_list[1].args[0].endswith("/PLATFORM-ALL"))

    @patch("utility.wema.requests.get")
    def test_conflicting_terminal_statuses_from_known_references_stay_pending(self, mock_get):
        mock_get.side_effect = [
            _resp({"result": {"transactionStatus": 200,
                              "transactionReference": "CLIENT-CONFLICT"},
                   "hasError": False}),
            _resp({"result": {"transactionStatus": 400,
                              "transactionReference": "PLATFORM-CONFLICT"},
                   "hasError": False}),
        ]

        with self.assertLogs("zitch", level="ERROR") as captured:
            result = wema.confirm_transfer_status(
                "CLIENT-CONFLICT", platform_reference="PLATFORM-CONFLICT")

        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])
        self.assertEqual(result["status"], "CONFLICT")
        self.assertTrue(result["conflict"])
        self.assertEqual(result["conflict_type"], "transfer_status")
        self.assertEqual(
            [item["outcome"] for item in result["lookup_results"]],
            ["success", "failed"],
        )
        self.assertEqual(mock_get.call_count, 2)
        self.assertIn("wema_transfer_status_conflict", " ".join(captured.output))

    @patch("utility.wema.requests.get")
    def test_unbound_terminal_answer_cannot_override_bound_fallback(self, mock_get):
        mock_get.side_effect = [
            _resp({"result": {"status": "Successful",
                              "transactionReference": "SOMEONE-ELSE"},
                   "hasError": False}),
            _resp({"result": {"status": "Failed",
                              "transactionReference": "PLATFORM-BOUND"},
                   "hasError": False}),
        ]

        result = wema.confirm_transfer_status(
            "CLIENT-BOUND", platform_reference="PLATFORM-BOUND")

        self.assertFalse(result["success"])
        self.assertFalse(result["pending"])
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["lookup_reference"], "PLATFORM-BOUND")
        self.assertEqual(mock_get.call_count, 2)

    @patch("utility.wema.requests.get")
    def test_error_envelope_with_terminal_text_does_not_suppress_fallback(self, mock_get):
        mock_get.side_effect = [
            _resp({"result": {"status": "Failed",
                              "transactionReference": "CLIENT-ERROR"},
                   "hasError": True, "errorMessage": "Status lookup rejected"}),
            _resp({"result": {"status": "Successful",
                              "transactionReference": "PLATFORM-OK"},
                   "hasError": False}),
        ]

        result = wema.confirm_transfer_status(
            "CLIENT-ERROR", platform_reference="PLATFORM-OK")

        self.assertTrue(result["success"])
        self.assertFalse(result["pending"])
        self.assertEqual(result["lookup_reference"], "PLATFORM-OK")
        self.assertEqual(mock_get.call_count, 2)

    @patch("utility.wema.requests.get")
    def test_http_error_with_positive_envelope_does_not_suppress_fallback(self, mock_get):
        mock_get.side_effect = [
            _resp({"result": {"status": "Failed",
                              "transactionReference": "CLIENT-HTTP-ERROR"},
                   "hasError": False}, status=401),
            _resp({"result": {"status": "Successful",
                              "transactionReference": "PLATFORM-HTTP-OK"},
                   "hasError": False}),
        ]

        result = wema.confirm_transfer_status(
            "CLIENT-HTTP-ERROR", platform_reference="PLATFORM-HTTP-OK")

        self.assertTrue(result["success"])
        self.assertFalse(result["pending"])
        self.assertEqual(result["lookup_reference"], "PLATFORM-HTTP-OK")
        self.assertEqual(mock_get.call_count, 2)

    @patch("utility.wema.requests.get")
    def test_error_envelope_does_not_hide_an_identified_pending_fallback(self, mock_get):
        mock_get.side_effect = [
            _resp({"result": {"status": "Failed",
                              "transactionReference": "CLIENT-ERROR-PENDING"},
                   "hasError": True, "errorMessage": "Status lookup rejected"}),
            _resp({"result": {"status": "Processing",
                              "transactionReference": "PLATFORM-PENDING"},
                   "hasError": False}),
        ]

        result = wema.confirm_transfer_status(
            "CLIENT-ERROR-PENDING", platform_reference="PLATFORM-PENDING")

        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])
        self.assertEqual(result["status"], "PROCESSING")
        self.assertEqual(result["lookup_reference"], "PLATFORM-PENDING")
        self.assertNotIn("lookup_error", result)
        self.assertEqual(mock_get.call_count, 2)

    @patch("utility.wema.requests.get")
    def test_terminal_answer_without_a_known_response_reference_stays_pending(self, mock_get):
        mock_get.return_value = _resp(
            {"result": {"status": "Successful"}, "hasError": False})

        result = wema.confirm_transfer_status("CLIENT-UNBOUND")

        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])
        self.assertTrue(result["reference_mismatch"])


@override_settings(WEMA=WEMA_LIVE)
class TransferAmbiguityTests(BillerTransportSourceMixin, SimpleTestCase):
    """A refund is irreversible in practice — the recipient has already been paid over
    NIP and the row goes terminal, so nothing re-sweeps it. These lock in the rule that
    only POSITIVE evidence of failure may refund a sender."""

    @patch("utility.wema.requests.get")
    def test_apim_rate_limit_on_status_query_stays_pending(self, mock_get):
        # APIM's own error body, not ALAT's envelope: `_ok()` reads it as negative.
        # Before the fix this classified as a definitive failure and refunded a
        # transfer the bank may already have paid out.
        mock_get.return_value = _resp(
            {"statusCode": 429, "message": "Rate limit is exceeded. Try again in 12 seconds."},
            status=429)
        result = wema.confirm_transfer_status("REF-429")
        self.assertFalse(result["success"])
        self.assertTrue(result["pending"], "a throttled status query is not a failed transfer")

    @patch("utility.wema.requests.get")
    def test_gateway_500_on_status_query_stays_pending(self, mock_get):
        mock_get.return_value = _resp({"statusCode": 504, "message": "Gateway timeout"}, status=504)
        result = wema.confirm_transfer_status("REF-504")
        self.assertTrue(result["pending"])

    @patch("utility.wema.requests.get")
    def test_reference_not_yet_indexed_stays_pending(self, mock_get):
        # ALAT answers hasError for a reference its status store hasn't picked up
        # yet — routine in the seconds after send, which is exactly when the
        # bank's own requestType-3 callback arrives and triggers this query.
        mock_get.return_value = _resp(
            {"result": None, "hasError": True, "errorMessage": "Transaction not found"})
        result = wema.confirm_transfer_status("REF-UNKNOWN")
        self.assertFalse(result["success"])
        self.assertTrue(result["pending"], "an unindexed reference is not a failed transfer")

    @patch("utility.wema.requests.get")
    def test_an_explicit_terminal_failure_is_still_refundable(self, mock_get):
        # The other half of the contract: when the bank DOES name a terminal
        # failure, this must remain a definitive failure so the sender is refunded.
        mock_get.return_value = _resp(
            {"result": {"data": {"status": "FAILED", "transactionReference": "REF-BAD"}},
             "hasError": False})
        result = wema.confirm_transfer_status("REF-BAD")
        self.assertFalse(result["success"])
        self.assertFalse(result["pending"], "a named terminal failure must still refund")
        self.assertEqual(result["status"], "FAILED")

    @patch("utility.wema.requests.post")
    def test_gateway_503_on_the_transfer_post_stays_pending(self, mock_post):
        # The POST is non-idempotent: a 503 from the gateway does not prove the
        # bank never executed it, so this must hold the debit rather than refund.
        mock_post.return_value = _resp({"statusCode": 503, "message": "Service unavailable"},
                                       status=503)
        result = wema.transfer(
            1000, "REF-503", "test", source_account="01",
            destination_account="02", destination_bank_code="035",
            destination_bank_name="Wema", destination_name="ADA",
        )
        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])

    @patch("utility.wema.requests.post")
    def test_ambiguous_transfer_post_statuses_stay_pending(self, mock_post):
        for status in (409, 425):
            with self.subTest(status=status):
                mock_post.return_value = _resp(
                    {"statusCode": status, "message": "Request outcome unknown"},
                    status=status,
                )
                result = wema.transfer(
                    1000, f"REF-{status}", "test", source_account="01",
                    destination_account="02", destination_bank_code="035",
                    destination_bank_name="Wema", destination_name="ADA",
                )
                self.assertFalse(result["success"])
                self.assertTrue(result["pending"])

    @patch("utility.wema.requests.post")
    def test_ambiguous_vas_post_statuses_stay_pending(self, mock_post):
        for status in (409, 425):
            with self.subTest(status=status):
                mock_post.return_value = _resp(
                    {"statusCode": status, "message": "Request outcome unknown"},
                    status=status,
                )
                result = wema.purchase_airtime(
                    500, f"VAS-{status}", "08030000000", "MTN",
                    source_account="01",
                )
                self.assertFalse(result["success"])
                self.assertTrue(result["pending"])

    @patch("utility.wema.requests.post")
    def test_a_business_rejection_on_the_transfer_post_is_definitive(self, mock_post):
        # A readable ALAT rejection (HTTP 200, hasError) IS a verdict on the
        # transfer — nothing was executed, so refunding is correct.
        mock_post.return_value = _resp(
            {"result": {}, "hasError": True, "errorMessage": "Insufficient funds"})
        result = wema.transfer(
            1000, "REF-NSF", "test", source_account="01",
            destination_account="02", destination_bank_code="035",
            destination_bank_name="Wema", destination_name="ADA",
        )
        self.assertFalse(result["success"])
        self.assertFalse(result["pending"], "a read-and-refused instruction must refund")


class WemaKycTests(SimpleTestCase):
    """ALAT has NO standalone BVN/NIN/vNIN lookup — identity is verified by the
    name-matched NUBAN account-creation flow (see wallet.views.wema_wallet_verify_otp
    + the provisioning test). holder_name_mismatch is that name-match control; the
    verify_* entry points only format-check and (in production) redirect the caller to
    account setup. Identity never mock-passes in production."""

    def test_holder_name_match_is_order_tolerant(self):
        # Same person, order + extra middle name -> NOT a mismatch.
        self.assertFalse(wema.holder_name_mismatch("Eze Ada Chidinma", "ADA EZE"))

    def test_holder_name_clear_mismatch(self):
        # No shared tokens -> a clear mismatch (blocks the provisioning tier lift).
        self.assertTrue(wema.holder_name_mismatch("Ada Eze", "JOHN DOE"))

    def test_holder_name_missing_side_fails_closed(self):
        self.assertTrue(wema.holder_name_mismatch("", "JOHN DOE"))
        self.assertTrue(wema.holder_name_mismatch("Ada Eze", ""))

    def test_one_shared_token_is_not_enough_for_kyc(self):
        self.assertTrue(wema.holder_name_mismatch("Ada Eze", "Ada Johnson"))

    def test_verify_format_checks(self):
        self.assertFalse(wema.verify_bvn("123")["success"])            # not 11 digits
        self.assertFalse(wema.verify_nin("12ab5678901")["success"])   # non-digit
        self.assertFalse(wema.verify_vnin("short")["success"])        # not 16 chars

    def test_verify_mock_passes_in_dev(self):
        # dev/tests keep the mock so the offline KYC flow still exercises.
        self.assertTrue(wema.verify_bvn("22222222222")["success"])
        self.assertTrue(wema.verify_nin("12345678901")["success"])
        self.assertTrue(wema.verify_vnin("1234567890123456")["success"])

    @override_settings(DEBUG=False, TESTING=False)
    def test_verify_redirects_to_account_setup_in_prod(self):
        # No standalone lookup on ALAT: production routes the user to account setup
        # (otp_required) instead of hitting a non-existent verify endpoint.
        r = wema.verify_bvn("22222222222", name="Ada Eze")
        self.assertFalse(r["success"])
        self.assertTrue(r["otp_required"])
        self.assertFalse(wema.verify_nin("12345678901")["success"])
        self.assertFalse(wema.verify_vnin("1234567890123456")["success"])


# TestCase, not SimpleTestCase: the probe reads our Bank rows to compare payout
# codes against the rail's list, so it needs the DB.
class WemaProbeTests(TestCase):
    def test_probe_without_keys_makes_no_live_call(self):
        # No keys configured -> config + hint only, never raises.
        r = wema.wema_probe()
        self.assertIn("config", r)
        self.assertIn("hint", r)
        self.assertNotIn("banks", r)

    @override_settings(WEMA=WEMA_VAS)
    @patch("utility.wema.requests.get")
    def test_probe_runs_auth_checks_with_keys(self, mock_get):
        # GetAllBanks (debit product) uses the {result, hasError} envelope.
        mock_get.return_value = _resp({"result": [{"bankName": "Wema Bank", "bankCode": "035"}],
                                       "hasError": False})
        r = wema.wema_probe()
        self.assertIn("banks", r)
        self.assertTrue(r["banks"]["ok"])
        self.assertIn("airtime_product", r)


class WemaDiagnoseViewTests(SimpleTestCase):
    """Mutating diagnostics use authenticated POST; no secrets/PII in URLs."""

    def setUp(self):
        self.client = Client()
        self._patch = patch.dict(os.environ, {"WEMA_DIAG_TOKEN": "test-token-0123456789abcdef0123456789"})
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_forwards_otp_and_tracking_id_to_probe(self):
        with patch("utility.wema.wema_probe", return_value={}) as mock_probe:
            self.client.post("/wema-diagnose", data=json.dumps({
                "phone": "08030000000", "otp": "123456", "tracking_id": "WEMA-TRK-1",
            }), content_type="application/json", HTTP_AUTHORIZATION="Bearer test-token-0123456789abcdef0123456789")
        mock_probe.assert_called_once_with("", "", "08030000000", bvn="", nin="",
                                           otp="123456", tracking_id="WEMA-TRK-1")

    def test_head_is_refused_so_a_prefetch_cannot_spend_the_otp(self):
        # Django runs a function view for HEAD exactly as for GET, and this endpoint
        # starts account creation, sends an OTP and validates one. An OTP is
        # single-use, so an automatic HEAD (browser prefetch, Slack unfurl) would
        # consume it and the operator would see a failure for a step that already
        # succeeded. Observed in production 2026-07-28.
        with patch("utility.wema.wema_probe", return_value={}) as mock_probe:
            r = self.client.head("/wema-diagnose", HTTP_AUTHORIZATION="Bearer test-token-0123456789abcdef0123456789")
        self.assertEqual(r.status_code, 405)
        mock_probe.assert_not_called()          # no live bank call was made

    def test_get_is_refused_and_query_token_is_never_accepted(self):
        self.assertEqual(self.client.get("/wema-diagnose", {"token": "test-token-0123456789abcdef0123456789"}).status_code, 405)

    def test_diag_token_also_opens_it(self):
        # It used to read WEMA_DIAG_TOKEN alone, so a deploy that set only DIAG_TOKEN
        # got a 404 here while the other three probes worked — indistinguishable from
        # "the route isn't deployed", which is what these endpoints exist to answer.
        with patch.dict(os.environ, {"WEMA_DIAG_TOKEN": "", "DIAG_TOKEN": "shared-0123456789abcdef0123456789"}), \
                patch("utility.wema.wema_probe", return_value={}):
            r = self.client.post("/wema-diagnose", data=b"{}", content_type="application/json",
                                 HTTP_AUTHORIZATION="Bearer shared-0123456789abcdef0123456789")
        self.assertEqual(r.status_code, 200)

    def test_disabled_only_when_neither_token_is_set(self):
        with patch.dict(os.environ, {"WEMA_DIAG_TOKEN": "", "DIAG_TOKEN": ""}):
            self.assertEqual(self.client.post("/wema-diagnose", data=b"{}",
                                              content_type="application/json").status_code, 404)

    def test_trailing_slash_also_resolves(self):
        with patch("utility.wema.wema_probe", return_value={}):
            r = self.client.post("/wema-diagnose/", data=b"{}", content_type="application/json",
                                 HTTP_AUTHORIZATION="Bearer test-token-0123456789abcdef0123456789")
        self.assertEqual(r.status_code, 200)

    def test_missing_bvn_or_phone_skips_wallet_create(self):
        # Mirrors the real report: hitting the URL without both phone and bvn must
        # not silently attempt wallet creation (wema_probe itself already guards
        # this — asserted here at the view boundary too).
        with patch("utility.wema.wema_probe", return_value={}) as mock_probe:
            self.client.post("/wema-diagnose", data=b"{}", content_type="application/json",
                             HTTP_AUTHORIZATION="Bearer test-token-0123456789abcdef0123456789")
        mock_probe.assert_called_once_with("", "", "", bvn="", nin="", otp="", tracking_id="")


@override_settings(WEMA=WEMA_VAS)
class WemaVasLiveTests(BillerTransportSourceMixin, SimpleTestCase):
    @patch("utility.wema.requests.post")
    def test_airtime_live_sends_nuban_and_securityinfo(self, mock_post):
        mock_post.return_value = _resp({"result": {"status": "SUCCESS", "transactionReference": "R"},
                                        "hasError": False})
        r = wema.purchase_airtime(500, "R", "08030000000", "MTN", source_account="0155500011")
        self.assertTrue(r["success"])
        body = mock_post.call_args[1]["json"]
        self.assertEqual(body["accountNumber"], "0155500011")   # debits the user's own NUBAN
        self.assertEqual(body["securityInfo"], wema.security_info_for_reference("R"))
        self.assertEqual(mock_post.call_args[1]["headers"]["access"], "chan-1")   # VAS uses `access`
        self.assertEqual(mock_post.call_args[1]["headers"]["Ocp-Apim-Subscription-Key"], "airkey")
        self.assertTrue(mock_post.call_args[0][0].endswith("/airtime-data/api/Airtime/Client/PurchaseAirtime"))

    @patch("utility.wema.requests.post")
    def test_airtime_pending_status_maps_to_pending(self, mock_post):
        mock_post.return_value = _resp({"result": {"status": "PROCESSING"}, "hasError": False})
        r = wema.purchase_airtime(500, "R", "08030000000", "MTN", source_account="0155500011")
        self.assertFalse(r["success"])
        self.assertTrue(r["pending"])       # never refund a maybe-delivered buy

    @patch("utility.wema.requests.post")
    def test_vas_status_integer_code_stays_pending(self, mock_post):
        # The PartnerPayment status-check returns an INTEGER transactionStatus whose
        # legend ALAT doesn't publish -> pending (never auto-settle/refund). The
        # requery also sends transactionType as an integer (1 = airtime).
        mock_post.return_value = _resp({"result": {"transactionReference": "R", "transactionStatus": 3},
                                        "hasError": False})
        r = wema.vas_status("R", "airtime")
        self.assertFalse(r["success"])
        self.assertTrue(r["pending"])
        self.assertEqual(mock_post.call_args[1]["json"]["transactionType"], 1)

    @patch("utility.wema.requests.post")
    def test_vas_status_string_success_settles(self, mock_post):
        mock_post.return_value = _resp({"result": {"status": "SUCCESS", "transactionReference": "R"},
                                        "hasError": False})
        self.assertTrue(wema.vas_status("R", "airtime")["success"])


class WemaCatalogueTests(SimpleTestCase):
    """The ALAT data/bills catalogues are nested; the client flattens them to rows
    keyed by the id PurchaseData / PayBill expect."""

    def test_flatten_data_plans_nested(self):
        result = [{"networkProvider": "MTN", "dataPackages": [
            {"id": 101, "name": "1GB Daily", "amount": 350, "validity_Period": "1 day"},
            {"id": 102, "name": "2GB", "amount": 600}]},
            {"networkProvider": "Glo", "dataPackages": [{"id": 201, "name": "1.5GB", "amount": 500}]}]
        rows = wema._flatten_data_plans(result)
        self.assertEqual(len(rows), 3)
        mtn = [r for r in rows if r["network"] == "MTN"][0]
        self.assertEqual(mtn["code"], "101")            # code = dataPackage id
        self.assertEqual(mtn["amount"], 350)
        self.assertEqual(len(wema._flatten_data_plans(result, "glo")), 1)   # network filter

    def test_flatten_bills_nested(self):
        result = [{"id": 1, "name": "Cable TV", "billers": [
            {"id": 10, "name": "DStv", "identifier": "smartcard", "requiredValidation": True,
             "charge": 100, "packages": [
                 {"id": 1001, "name": "DStv Compact", "amount": 10500},
                 {"id": 1002, "name": "DStv Premium", "amount": 24500}]},
            {"id": 11, "name": "Ikeja Electric", "packages": []}]}]
        rows = wema._flatten_bills(result)
        self.assertEqual(len(rows), 2)                  # only actual packages
        compact = [r for r in rows if r["name"] == "DStv Compact"][0]
        self.assertEqual(compact["code"], "1001")       # code = package id
        self.assertEqual(compact["biller"], "DStv")
        self.assertEqual(compact["category"], "Cable TV")
        self.assertFalse(any(r["biller"] == "Ikeja Electric" for r in rows))
        self.assertEqual(compact["amount"], 10500)

    @override_settings(WEMA=WEMA_VAS)
    @patch("utility.wema.requests.get")
    def test_get_bills_rejects_http_errors_and_invalid_catalogue_shape(self, mock_get):
        for body, status in (({"hasError": False, "result": []}, 403),
                             ({"hasError": False, "result": {}}, 200),
                             (["unexpected"], 200)):
            with self.subTest(status=status, body=body):
                mock_get.return_value = _resp(body, status=status)
                self.assertFalse(wema.get_bills()["success"])

    @override_settings(WEMA=WEMA_VAS)
    @patch("utility.wema.requests.get")
    def test_get_bills_uses_read_only_catalogue_route(self, mock_get):
        mock_get.return_value = _resp({"hasError": False, "result": []})
        self.assertTrue(wema.get_bills()["success"])
        self.assertTrue(mock_get.call_args.args[0].endswith("/bills-payment/api/BillsPayment/GetAllBills"))
        self.assertEqual(mock_get.call_args.kwargs["params"], {})
        self.assertEqual(mock_get.call_args.kwargs["headers"]["access"], "chan-1")

    @override_settings(WEMA=WEMA_VAS)
    @patch("utility.wema.requests.get")
    def test_get_data_plans_flattens_live_and_sends_no_network_param(self, mock_get):
        mock_get.return_value = _resp({"result": [
            {"networkProvider": "MTN", "dataPackages": [{"id": 101, "name": "1GB", "amount": 350}]}],
            "hasError": False})
        r = wema.get_data_plans("MTN")
        self.assertTrue(r["success"])
        self.assertEqual(r["plans"][0]["code"], "101")
        # GetDataPlans takes no network query param (all networks come back nested).
        self.assertTrue(mock_get.call_args[0][0].endswith("/airtime-data/api/Data/GetDataPlans"))
        self.assertFalse(mock_get.call_args[1].get("params"))


class WemaStrictEnvelopeTests(SimpleTestCase):
    def test_only_literal_booleans_can_confirm_envelope_success(self):
        for data in (
            {"status": "true"},
            {"successful": "true"},
            {"hasError": "false"},
            {"status": True, "successful": "false"},
            {"status": True, "hasError": True},
        ):
            with self.subTest(data=data):
                self.assertIsNone(wema._envelope_outcome(data))
                self.assertFalse(wema._ok(data))

        self.assertTrue(wema._ok({"status": True}))
        self.assertTrue(wema._ok({"successful": True}))
        self.assertTrue(wema._ok({"hasError": False}))
        self.assertFalse(wema._ok({"successful": False}))

    def test_kyc_envelopes_reject_non_boolean_and_conflicting_flags(self):
        for data in (
            {"status": "true"},
            {"successful": "true"},
            {"status": True, "successful": False},
            {"status": True, "code": "InvalidBvn"},
            {"status": True, "code": "ForeignNumber"},
            {"status": True, "statusCode": "InternalServerError"},
            {"status": True, "data": {"statusCode": 400}},
        ):
            with self.subTest(data=data):
                self.assertFalse(wema._kyc_ok(data))

    @override_settings(WEMA=WEMA_LIVE)
    @patch("utility.wema.requests.get")
    def test_account_balance_rejects_string_false_success(self, mock_get):
        mock_get.return_value = _resp({
            "successful": "false",
            "result": {"availableBalance": "5000"},
        })

        self.assertFalse(wema.get_balance("0155500011")["success"])

    @override_settings(WEMA=WEMA_VAS)
    @patch("utility.wema.requests.post")
    def test_bill_validation_rejects_contradictory_non_boolean_success(self, mock_post):
        mock_post.return_value = _resp({
            "status": True,
            "successful": "false",
            "result": {"customerName": "ADA EZE"},
        })

        self.assertFalse(
            wema.validate_bill_customer("1234567890", "101")["success"]
        )

    @override_settings(WEMA=WEMA_REMITA)
    @patch("utility.wema.requests.get")
    def test_rrr_validation_rejects_non_boolean_or_conflicting_flags(self, mock_get):
        cases = (
            {"status": True, "result": {"isValidated": "false", "amount": "5000"}},
            {"successful": "false", "result": {"isValidated": True, "amount": "5000"}},
            {"successful": False, "result": {"isValidated": True, "amount": "5000"}},
        )
        for data in cases:
            with self.subTest(data=data):
                mock_get.return_value = _resp(data)
                self.assertFalse(wema.validate_rrr("120000000001")["success"])

    def test_vas_settlement_holds_non_boolean_or_conflicting_envelopes(self):
        cases = (
            {"successful": "false", "result": {"status": "SUCCESS"}},
            {"status": True, "successful": False,
             "result": {"status": "SUCCESS"}},
            {"hasError": False, "successful": "false",
             "result": {"transactionStatus": 200}},
        )
        for data in cases:
            with self.subTest(data=data), patch.dict(
                    wema.settings.WEMA,
                    {"VAS_STATUS_LEGEND": "200=success 400=failed"}):
                result = wema._parse_vas(data, "REF1")
                self.assertFalse(result["success"])
                self.assertTrue(result["pending"])

    def test_explicit_boolean_failure_and_failed_status_remain_terminal(self):
        result = wema._parse_vas(
            {"successful": False, "result": {"status": "FAILED"}},
            "REF1",
        )
        self.assertFalse(result["success"])
        self.assertFalse(result["pending"])

    def test_transfer_success_with_invalid_or_negative_envelope_stays_pending(self):
        for data in (
            {"hasError": False, "successful": "false",
             "result": {"status": "SUCCESS", "transactionReference": "REF1"}},
            {"successful": False,
             "result": {"status": "SUCCESS", "transactionReference": "REF1"}},
        ):
            with self.subTest(data=data):
                result = wema._parse_transfer(data, "REF1")
                self.assertFalse(result["success"])
                self.assertTrue(result["pending"])


class WemaStatusLegendTests(SimpleTestCase):
    def test_only_explicit_documented_success_is_settled(self):
        for st in ("Successfull", " successFULL ", "Successful", " successful "):
            n = wema.normalize_transaction({"referenceId": "R", "amount": "100",
                                            "creditType": "Credit", "status": st})
            self.assertTrue(n["settled"], repr(st))

    def test_non_success_statuses_are_unsettled(self):
        for st in ("Failed", "Pending", "Reversed", "Declined", "Default", "", None,
                   "Success", "Completed", "FutureProviderStatus"):
            n = wema.normalize_transaction({"referenceId": "R", "amount": "100",
                                            "creditType": "Credit", "status": st})
            self.assertFalse(n["settled"], repr(st))

    def test_wema_posted_default_credit_is_settled_only_with_complete_bank_record(self):
        row = {"referenceId": "338135484403", "tranId": "S42026066",
               "rrn": " 338135484403", "amount": 100, "balance": "100.00",
               "creditType": "Credit", "status": "Default"}
        self.assertTrue(wema.normalize_transaction(row)["settled"])
        for field, value in (("tranId", ""), ("rrn", "other"),
                             ("balance", "N/A"), ("referenceId", ""),
                             ("creditType", "Debit")):
            with self.subTest(field=field):
                self.assertFalse(wema.normalize_transaction({**row, field: value})["settled"])


WEMA_CARD = {**WEMA_LIVE, "KEYS": {"wallet": "subkey", "card": "cardkey"},
             "CARD_PRODUCT_KEY": "cardprod"}


@override_settings(WEMA=WEMA_CARD)
class WemaCardTests(SimpleTestCase):
    """The virtual card is keyed by the NUBAN and lives on the real card-management
    product; reversible freeze / incremental top-up aren't offered by ALAT."""

    @patch("utility.wema.requests.post")
    def test_issue_uses_partnercard_endpoint_and_nuban(self, mock_post):
        mock_post.return_value = _resp({"status": True, "message": "ok",
                                        "data": {"maskedPan": "506100******1234", "expiry": "01/29"}})
        r = wema.card_issue("ADA EZE", "42", account_number="0155500011", email="a@b.com")
        self.assertTrue(r["success"])
        self.assertEqual(r["card_token"], "0155500011")     # keyed by NUBAN
        self.assertEqual(r["last4"], "1234")
        body = mock_post.call_args[1]["json"]
        self.assertEqual(body["accountNo"], "0155500011")
        self.assertEqual(body["cardKey"], "cardprod")
        self.assertEqual(mock_post.call_args[1]["headers"]["x-api-key"], "chan-1")   # card uses x-api-key
        self.assertTrue(mock_post.call_args[0][0].endswith(
            "/card-management/api/Partner/partnerCard/virtualCard"))

    def test_issue_requires_account_number(self):
        self.assertFalse(wema.card_issue("ADA EZE", "42")["success"])   # no NUBAN -> fail closed

    @patch("utility.wema.requests.post")
    def test_issue_requires_card_product_id(self, mock_post):
        with override_settings(WEMA={**WEMA_CARD, "CARD_PRODUCT_KEY": ""}):
            result = wema.card_issue("ADA EZE", "42", account_number="0155500011")
        self.assertFalse(result["success"])
        mock_post.assert_not_called()

    @patch("utility.wema.requests.post")
    def test_issue_rejects_truthy_failure_status_strings(self, mock_post):
        for status in ("false", "failed"):
            with self.subTest(status=status):
                mock_post.return_value = _resp({
                    "status": status,
                    "data": {"maskedPan": "506100******1234", "expiry": "01/29"},
                })
                result = wema.card_issue(
                    "ADA EZE", "42", account_number="0155500011",
                )
                self.assertFalse(result["success"])

    @patch("utility.wema.requests.post")
    def test_issue_rejects_contradictory_boolean_envelope(self, mock_post):
        mock_post.return_value = _resp({
            "successful": True,
            "hasError": True,
            "data": {"maskedPan": "506100******1234", "expiry": "01/29"},
        })

        result = wema.card_issue(
            "ADA EZE", "42", account_number="0155500011",
        )

        self.assertFalse(result["success"])

    @patch("utility.wema.requests.get")
    def test_reveal_uses_account_details_endpoint(self, mock_get):
        mock_get.return_value = _resp({"status": True,
                                       "data": {"cardPan": "5061000000001234", "cvv": "123"}})
        r = wema.card_reveal("0155500011")
        self.assertTrue(r["success"])
        self.assertEqual(r["cvv"], "123")
        self.assertTrue(mock_get.call_args[0][0].endswith(
            "/api/Partner/partnerCard/virtual-card-details/0155500011"))

    @patch("utility.wema.requests.get")
    def test_reveal_rejects_truthy_failure_status_strings(self, mock_get):
        for field, value in (("status", "failed"), ("successful", "false")):
            with self.subTest(field=field, value=value):
                mock_get.return_value = _resp({
                    field: value,
                    "data": {"cardPan": "5061000000001234", "cvv": "123"},
                })
                self.assertFalse(wema.card_reveal("0155500011")["success"])

    @patch("utility.wema.requests.get")
    def test_reveal_rejects_contradictory_boolean_envelope(self, mock_get):
        mock_get.return_value = _resp({
            "successful": True,
            "status": False,
            "data": {"cardPan": "5061000000001234", "cvv": "123"},
        })

        self.assertFalse(wema.card_reveal("0155500011")["success"])

    @patch("utility.wema.requests.post")
    def test_block_hotlists_by_account(self, mock_post):
        mock_post.return_value = _resp({"successful": True, "message": "blocked"})
        r = wema.card_set_status("0155500011", active=False, masked_pan="506100******1234")
        self.assertTrue(r["success"])
        self.assertEqual(mock_post.call_args[1]["params"]["accountNumber"], "0155500011")
        self.assertTrue(mock_post.call_args[0][0].endswith("/api/Partner/partnerCard/hotlistCard"))

    @patch("utility.wema.requests.post")
    def test_block_rejects_truthy_failure_status_strings(self, mock_post):
        for field, value in (("status", "failed"), ("successful", "false")):
            with self.subTest(field=field, value=value):
                mock_post.return_value = _resp({field: value, "message": "not blocked"})
                self.assertFalse(
                    wema.card_set_status("0155500011", active=False)["success"]
                )

    @patch("utility.wema.requests.post")
    def test_block_ambiguous_response_stays_pending(self, mock_post):
        mock_post.return_value = _resp({"successful": "false", "message": "unknown"})

        result = wema.card_set_status("0155500011", active=False)

        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])
        self.assertTrue(result["permanent_block"])

    @patch("utility.wema.requests.post", side_effect=requests.Timeout("timed out"))
    def test_block_timeout_stays_pending(self, _mock_post):
        result = wema.card_set_status("0155500011", active=False)

        self.assertFalse(result["success"])
        self.assertTrue(result["pending"])
        self.assertTrue(result["permanent_block"])

    def test_unfreeze_and_topup_report_unsupported(self):
        # ALAT virtual cards have no reversible freeze / incremental top-up.
        self.assertFalse(wema.card_set_status("0155500011", active=True)["success"])
        self.assertFalse(wema.card_fund("0155500011", 5000)["success"])

    def test_unfreeze_and_topup_remain_unsupported_without_live_credentials(self):
        # Product capabilities must not change between simulation and live: a mock
        # success here would let direct/admin integrations ship impossible actions.
        with override_settings(WEMA={**WEMA_CARD, "KEYS": {"card": ""}}):
            unfreeze = wema.card_set_status("0155500011", active=True)
            topup = wema.card_fund("0155500011", 5000)

        self.assertFalse(unfreeze["success"])
        self.assertTrue(unfreeze["unsupported"])
        self.assertTrue(unfreeze["permanent_block"])
        self.assertFalse(topup["success"])
        self.assertTrue(topup["unsupported"])


@override_settings(WEMA=WEMA_LIVE)
class WemaAccountLifecycleTests(SimpleTestCase):
    @patch("utility.wema.requests.post")
    def test_lift_debit_restriction(self, mock_post):
        mock_post.return_value = _resp({"status": True, "message": "PND lifted"})
        r = wema.lift_debit_restriction("0155500011", bvn=True)
        self.assertTrue(r["success"])
        body = mock_post.call_args[1]["json"]
        self.assertEqual(body["pndType"], "LiftPnd")
        self.assertEqual(body["accountNumber"], "0155500011")
        self.assertTrue(mock_post.call_args[0][0].endswith(
            "/account-creation/api/CustomerAccount/PartnerDebitRestrictionManagement"))

    @patch("utility.wema.requests.post")
    def test_lift_debit_restriction_unknown_rail_falls_back_to_nin(self, mock_post):
        mock_post.side_effect = [
            _resp({"status": False, "message": "Resource not found"}),
            _resp({"status": True, "message": "PND lifted"}),
        ]
        result = wema.lift_debit_restriction("0155500011")
        self.assertTrue(result["success"])
        self.assertEqual(result["product"], "wallet_nin")
        self.assertEqual(mock_post.call_count, 2)
        self.assertIn("/account-creation/", mock_post.call_args_list[0][0][0])
        self.assertIn("/wallet-creation/", mock_post.call_args_list[1][0][0])

    @patch("utility.wema.requests.get")
    def test_get_kyc_status(self, mock_get):
        mock_get.return_value = _resp({"status": True, "data": {
            "accountTier": "Tier 1", "accountStatus": "Active", "restrictionStatus": "None",
            "addressVerificationStatus": "Pending", "accountName": "ADA EZE"}})
        r = wema.get_kyc_status("0155500011")
        self.assertTrue(r["success"])
        self.assertEqual(r["tier"], "Tier 1")
        self.assertEqual(r["restriction_status"], "None")
        self.assertTrue(mock_get.call_args[0][0].endswith(
            "/account-upgrade/api/partnership/partner-account-kyc-status"))

    @patch("utility.wema.requests.post")
    def test_upgrade_tier2_sends_identity(self, mock_post):
        mock_post.return_value = _resp({"status": True, "message": "ok"})
        r = wema.upgrade_tier2("0155500011", bvn="22222222222", nin="12345678901", live_image="b64")
        self.assertTrue(r["success"])
        body = mock_post.call_args[1]["json"]
        self.assertEqual(body["accountNumber"], "0155500011")
        self.assertEqual(body["bvn"], "22222222222")
        self.assertTrue(mock_post.call_args[0][0].endswith(
            "/account-upgrade/api/partnership/partner-account-upgrade-tier2"))

    @patch("utility.wema.requests.post")
    def test_upgrade_tier3_maps_residential_address(self, mock_post):
        mock_post.return_value = _resp({"status": True})
        r = wema.upgrade_tier3("0155500011", {"fullAddress": "1 Marina, Lagos", "state": "Lagos"})
        self.assertTrue(r["success"])
        addr = mock_post.call_args[1]["json"]["residentialAddress"]
        self.assertEqual(addr["fullAddress"], "1 Marina, Lagos")
        self.assertEqual(addr["country"], "Nigeria")   # defaulted


@override_settings(WEMA=WEMA_LIVE)
class WemaNipChargesTests(SimpleTestCase):
    @patch("utility.wema.requests.get")
    def test_charges_and_fee_bands(self, mock_get):
        mock_get.return_value = _resp({"result": {"chargeFees": [
            {"chargeFeeName": "<=5000", "transactionType": 1, "charge": 10, "lower": 0, "upper": 5000},
            {"chargeFeeName": "5001-50000", "transactionType": 1, "charge": 25, "lower": 5001, "upper": 50000},
            {"chargeFeeName": ">50000", "transactionType": 1, "charge": 50, "lower": 50001, "upper": 0}]},
            "hasError": False})
        r = wema.get_nip_charges()
        self.assertTrue(r["success"])
        charges = r["charges"]
        self.assertEqual(wema.nip_fee_for(3000, charges), Decimal("10.00"))
        self.assertEqual(wema.nip_fee_for(20000, charges), Decimal("25.00"))
        self.assertEqual(wema.nip_fee_for(100000, charges), Decimal("50.00"))  # open-ended upper
        self.assertTrue(mock_get.call_args[0][0].endswith("/debit-wallet/api/Shared/GetNIPCharges"))

    def test_nip_fee_no_band_returns_none(self):
        bands = [{"lower": Decimal("500"), "upper": Decimal("1000"), "charge": Decimal("5")}]
        self.assertIsNone(wema.nip_fee_for(100, bands))


WEMA_REMITA = {**WEMA_LIVE, "KEYS": {"wallet": "subkey", "remita": "remitakey"},
               "SOURCE_ACCOUNT": "0100000001"}


@override_settings(WEMA=WEMA_REMITA)
class WemaRemitaTests(BillerTransportSourceMixin, SimpleTestCase):
    @patch("utility.wema.requests.get")
    def test_validate_rrr(self, mock_get):
        mock_get.return_value = _resp({"result": {"isValidated": True, "name": "ADA EZE",
                                                  "amount": "5000"}, "hasError": False})
        r = wema.validate_rrr("120000000001")
        self.assertTrue(r["success"])
        self.assertEqual(r["amount"], Decimal("5000.00"))
        self.assertTrue(mock_get.call_args[0][0].endswith(
            "/remita-payment/api/RemitaPayment/ValidateRrr/120000000001/chan-1"))

    @patch("utility.wema.requests.post")
    def test_pay_remita_sends_rrr_securityinfo_nuban(self, mock_post):
        mock_post.return_value = _resp({"result": {"status": "SUCCESS", "transactionReference": "R"},
                                        "hasError": False})
        r = wema.pay_remita(5000, "R", rrr="120000000001", source_account="0155500011", name="ADA")
        self.assertTrue(r["success"])
        body = mock_post.call_args[1]["json"]
        self.assertEqual(body["rrr"], "120000000001")
        self.assertEqual(body["customerAccount"], "0155500011")   # debits the user's NUBAN
        self.assertEqual(body["securityInfo"], wema.security_info_for_reference("R"))
        self.assertEqual(mock_post.call_args[1]["headers"]["access"], "chan-1")   # remita uses `access`
        self.assertTrue(mock_post.call_args[0][0].endswith(
            "/remita-payment/api/RemitaPayment/ProcessRemitaPayment"))

    def test_vas_status_remita_stays_pending(self):
        # No Remita status endpoint on ALAT -> a timed-out payment stays pending
        # (never mis-routed to the airtime status endpoint / auto-settled).
        r = wema.vas_status("R", "remita")
        self.assertFalse(r["success"])
        self.assertTrue(r["pending"])


WEMA_BNPL = {**WEMA_LIVE, "KEYS": {"wallet": "subkey", "bnpl": "bnplkey"},
             "BNPL_MERCHANT_ID": "merch-1", "BNPL_AUTH_KEY": "merch-auth"}


@override_settings(WEMA=WEMA_BNPL)
class WemaBnplTests(SimpleTestCase):
    @patch("utility.wema.requests.get")
    def test_offers_uses_merchant_auth(self, mock_get):
        mock_get.return_value = _resp([{"productId": 1, "productName": "BNPL 30d", "maximumTenor": 30}])
        r = wema.bnpl_offers()
        self.assertTrue(r["success"])
        self.assertEqual(r["offers"][0]["productName"], "BNPL 30d")
        h = mock_get.call_args[1]["headers"]
        self.assertEqual(h["x-merchant-id"], "merch-1")
        self.assertEqual(h["x-merchant-authorization-key"], "merch-auth")
        self.assertEqual(h["Ocp-Apim-Subscription-Key"], "bnplkey")
        self.assertNotIn("access", h)      # BNPL does NOT use the channel header
        self.assertTrue(mock_get.call_args[0][0].endswith("/alat-bnpl/api/Eligibility/productoffers"))

    @patch("utility.wema.requests.post")
    def test_consent_returns_eligibility_id(self, mock_post):
        mock_post.return_value = _resp({"successful": True, "message": "ok",
                                        "response": {"accountName": "ADA", "eligibilityId": "E-1"}})
        r = wema.bnpl_consent("0155500011", 20000, 30, "CUST-1")
        self.assertTrue(r["success"])
        self.assertEqual(r["eligibility_id"], "E-1")
        body = mock_post.call_args[1]["json"]
        self.assertEqual(body["productAmount"], 20000.0)
        self.assertEqual(body["tenor"], 30)
        self.assertTrue(mock_post.call_args[0][0].endswith("/alat-bnpl/api/Eligibility/ConsentRequest"))

    def test_bnpl_live_requires_every_credential(self):
        self.assertTrue(wema._bnpl_live())
        for override in (
            {"BNPL_MERCHANT_ID": ""},
            {"BNPL_AUTH_KEY": ""},
            {"KEYS": {**WEMA_BNPL["KEYS"], "bnpl": ""}},
        ):
            with self.subTest(override=next(iter(override))):
                with override_settings(WEMA={**WEMA_BNPL, **override}):
                    self.assertFalse(wema._bnpl_live())

    @patch("utility.wema.requests.get")
    def test_simulation_blocks_real_bnpl_calls(self, mock_get):
        with override_settings(WEMA={**WEMA_BNPL, "SIMULATION": True}):
            result = wema.bnpl_offers()
        self.assertTrue(result["mock"])
        mock_get.assert_not_called()


class WemaSubscriptionKeyTests(SimpleTestCase):
    """Wallet Services covers only what this tenant's subscription actually includes.

    Airtime and Data are in it, so they may borrow the wallet key. Products sold as
    separate ALAT subscriptions must not: borrowing there would send a key APIM
    rejects and debit customers for calls that were never going to run.
    """

    @override_settings(WEMA=WEMA_LIVE)
    def test_wallet_services_coverage_includes_airtime_and_bills(self):
        for product in ("wallet_nin", "wallet_bvn", "acct_mgt", "credit", "debit",
                        "airtime", "bills"):
            self.assertEqual(wema._sub_key(product), "subkey", product)

    @override_settings(WEMA=WEMA_LIVE)
    def test_separate_products_never_borrow_wallet_key(self):
        """Airtime is deliberately absent here — it IS wallet-covered for this tenant.

        The rest are sold as their own subscriptions, so a missing key must stay
        missing rather than silently falling back to one APIM will refuse.
        """
        keys = {**WEMA_LIVE["KEYS"], "upgrade": ""}
        with override_settings(WEMA={**WEMA_LIVE, "KEYS": keys}):
            for product in ("upgrade", "remita", "kyc", "card", "bnpl"):
                self.assertEqual(wema._sub_key(product), "", product)

    @override_settings(WEMA=WEMA_VAS)
    def test_dedicated_key_wins_and_bills_can_override_wallet(self):
        self.assertEqual(wema._sub_key("airtime"), "airkey")
        self.assertEqual(wema._sub_key("bills"), "billkey")

    @override_settings(WEMA=WEMA_LIVE)
    def test_wallet_key_alone_enables_airtime_and_bills_not_remita(self):
        """Data rides the same product key as airtime, so this covers both."""
        self.assertTrue(wema._vas_live("bills"))
        self.assertTrue(wema._vas_live("airtime"))
        self.assertFalse(wema._vas_live("remita"))

    @override_settings(WEMA=WEMA_LIVE)
    def test_wallet_key_does_not_enable_cards(self):
        self.assertFalse(wema._card_live())
        self.assertFalse(wema.card_opted_in())

    @override_settings(WEMA=WEMA_CARD)
    def test_dedicated_card_key_opts_in(self):
        self.assertTrue(wema._card_live())
        self.assertTrue(wema.card_opted_in())


@override_settings(WEMA=WEMA_LIVE)
class WemaWalletCreateEnvelopeTests(SimpleTestCase):
    """ALAT answers wallet creation with status=True even when it provisions nothing
    and returns no OTP tracking id. Without that id the OTP round-trip cannot be
    completed, so such a response must not be reported as success."""

    @patch("utility.wema.requests.post")
    def test_bank_internal_error_is_not_sent_to_customer_as_is(self, mock_post):
        mock_post.return_value = _resp({"message": "Internal Server Error",
                                        "status": False, "statusCode": 500}, status=400)
        with self.assertLogs("zitch", level="INFO") as logs:
            result = wema.create_wallet_request("08030000000", "a@b.com", bvn="12345678901")
        self.assertFalse(result["success"])
        self.assertNotIn("Internal Server Error", result["message"])
        self.assertIn("category=gateway_unavailable", " ".join(logs.output))

    @patch("utility.wema.requests.post")
    def test_the_banks_own_error_code_is_logged_but_never_free_text(self, mock_post):
        mock_post.return_value = _resp({"message": "Phone 08030000000 is foreign",
                                        "status": False, "code": "ForeignNumber",
                                        "statusCode": "BadRequest"}, status=400)
        with self.assertLogs("zitch", level="INFO") as logs:
            wema.create_wallet_request("08030000000", "a@b.com", bvn="12345678901")
        line = " ".join(logs.output)
        self.assertIn("bank_code=ForeignNumber bank_status=BadRequest", line)
        self.assertNotIn("08030000000", line)
        self.assertEqual(wema._bank_enum({"code": "has spaces 080"}, "code"), "-")

    @patch("utility.wema.requests.post")
    def test_bank_internal_error_is_marked_transient(self, mock_post):
        mock_post.return_value = _resp({"message": "Internal Server Error",
                                        "status": False, "statusCode": 500}, status=400)
        self.assertTrue(wema.create_wallet_request("08030000000", "a@b.com", bvn="12345678901")["transient"])

    @patch("utility.wema.requests.post")
    def test_a_real_refusal_is_not_transient(self, mock_post):
        mock_post.return_value = _resp({"message": "BVN is invalid", "status": False}, status=400)
        result = wema.create_wallet_request("08030000000", "a@b.com", bvn="12345678901")
        self.assertFalse(result["transient"])
        self.assertEqual(result["message"], "BVN is invalid")

    @patch("utility.wema.time.sleep")
    @patch("utility.wema.requests.post")
    def test_account_request_survives_one_edge_block_page(self, mock_post, mock_sleep):
        page = _resp(None, status=403)
        page.content = b"<html><title>403 Forbidden</title></html>"
        page.headers = {"Content-Type": "text/html"}
        page.json.side_effect = ValueError("not json")
        ok = _resp({"status": True, "data": {"trackingId": "TRK-1"}})
        ok.content = b"{}"
        mock_post.side_effect = [page, ok]
        result = wema.create_wallet_request("08030000000", "a@b.com", bvn="12345678901")
        self.assertTrue(result["success"])
        self.assertEqual(result["tracking_id"], "TRK-1")
        self.assertEqual(mock_post.call_count, 2)

    @patch("utility.wema.time.sleep")
    @patch("utility.wema.requests.post")
    def test_account_request_edge_block_that_persists_is_transient(self, mock_post, mock_sleep):
        def page(*a, **k):
            m = _resp(None, status=403)
            m.content = b"<html><title>403 Forbidden</title></html>"
            m.headers = {"Content-Type": "text/html"}
            m.json.side_effect = ValueError("not json")
            return m
        mock_post.side_effect = page
        result = wema.create_wallet_request("08030000000", "a@b.com", bvn="12345678901")
        self.assertFalse(result["success"])
        self.assertTrue(result["transient"])
        self.assertEqual(mock_post.call_count, 1 + len(wema._EDGE_RETRY_DELAYS))

    @patch("utility.wema.requests.post")
    def test_ok_without_tracking_id_is_not_success(self, mock_post):
        # Verbatim sandbox response for an identity that already has an ALAT account.
        mock_post.return_value = _resp({
            "data": None,
            "message": "Hi, Kindly download ALAT and sign in to see Wema Bank account details.",
            "status": True, "code": 0, "statusCode": 200, "errors": None,
        })
        r = wema.create_wallet_request("08030000000", "a@b.com", nin="12345678901")
        self.assertFalse(r["success"])
        self.assertEqual(r["tracking_id"], "")
        # White-label: our own wording, never the gateway's — which names the provider
        # and tells the customer to go and use the bank's app instead.
        self.assertNotIn("ALAT", r["message"].upper())
        self.assertIn("contact support", r["message"])
        # the untouched envelope is still available for logs / support
        self.assertIn("download ALAT", r["raw"]["message"])

    @patch("utility.wema.requests.post")
    def test_tracking_id_under_data_envelope_succeeds(self, mock_post):
        mock_post.return_value = _resp({
            "data": {"otpTrackingID": "TRK-1", "otpDestination": "0803*****00"},
            "message": "OTP sent", "status": True, "statusCode": 200,
        })
        r = wema.create_wallet_request("08030000000", "a@b.com", nin="12345678901")
        self.assertTrue(r["success"])
        self.assertEqual(r["tracking_id"], "TRK-1")


class WemaMessageWhiteLabelTests(SimpleTestCase):
    """Zitch never shows the upstream bank's brand to customers, so any gateway
    message naming the provider is replaced with a neutral string before it can
    reach a client. ~19 view call sites pass this message straight through, so the
    guard lives at the single extraction point rather than at each of them."""

    def test_provider_named_message_is_replaced(self):
        for text in ("Hi, Kindly download ALAT and sign in to see Wema Bank account details.",
                     "Please visit any WEMA BANK branch",
                     "Your ALATbyWEMA profile is incomplete"):
            self.assertEqual(wema._msg({"message": text}), "Request failed", text)

    def test_neutral_message_passes_through(self):
        # Genuinely useful gateway text must survive — it is what the customer needs.
        for text in ("Insufficient funds", "Invalid account number",
                     "Transaction has been escalated"):  # 'escalated' contains 'alat'
            self.assertEqual(wema._msg({"message": text}), text)

    def test_error_message_fields_are_also_scrubbed(self):
        self.assertEqual(wema._msg({"errorMessage": "Download the ALAT app"}), "Request failed")
        self.assertEqual(wema._msg({"errorMessages": ["Wema could not process this"]}),
                         "Request failed")

    def test_empty_envelope_still_defaults(self):
        self.assertEqual(wema._msg({}), "Request failed")


@override_settings(WEMA=WEMA_VAS)
class WemaConformanceFixTests(BillerTransportSourceMixin, SimpleTestCase):
    """Fixes from the 2026-07-27 portal-conformance audit."""

    # --- bills packageId must go out as an int32, not a JSON string ---
    @patch("utility.wema.requests.post")
    def test_validate_customer_sends_integer_packageid(self, mock_post):
        mock_post.return_value = _resp({"result": {"customerName": "ADA"}, "hasError": False})
        wema.validate_bill_customer("1234567890", "42")   # code stored as a string
        self.assertEqual(mock_post.call_args[1]["json"]["packageId"], 42)  # int, not "42"

    @patch("utility.wema.requests.post")
    def test_bill_validation_rejects_negative_customer_outcome_and_http_error(self, mock_post):
        for validation, status, expected in ((False, 200, False), ("false", 200, False),
                                             (True, 400, False), (True, 200, True)):
            with self.subTest(validation=validation, status=status):
                mock_post.return_value = _resp({"hasError": False, "result": {
                    "isValidated": validation, "customerName": "ADA",
                }}, status=status)
                self.assertIs(wema.validate_bill_customer("1234567890", "42")["success"], expected)

    @patch("utility.wema.requests.post")
    def test_bill_validation_handles_unreadable_result(self, mock_post):
        mock_post.return_value = _resp({"hasError": False, "result": ["unexpected"]})
        self.assertFalse(wema.validate_bill_customer("1234567890", "42")["success"])
        mock_post.return_value.json.side_effect = ValueError("unreadable")
        self.assertFalse(wema.validate_bill_customer("1234567890", "42")["success"])

    @patch("utility.wema.requests.post")
    def test_bill_validation_says_when_the_bank_was_not_reached(self, mock_post):
        # The chat says "meter checks are unavailable" for an outage and "check
        # the number" only for a refusal, so the two must be told apart here.
        mock_post.return_value = _resp({"hasError": False, "result": {
            "isValidated": False, "customerName": ""}})
        refused = wema.validate_bill_customer("1234567890", "42")
        self.assertFalse(refused["success"])
        self.assertNotIn("unreachable", refused)
        for failure in (requests.ConnectionError("down"), requests.Timeout("slow")):
            with self.subTest(failure=type(failure).__name__):
                mock_post.side_effect = failure
                down = wema.validate_bill_customer("1234567890", "42")
                self.assertFalse(down["success"])
                self.assertTrue(down["unreachable"])
        mock_post.side_effect = None
        mock_post.return_value = _resp({})
        mock_post.return_value.json.side_effect = ValueError("gateway error page")
        self.assertTrue(wema.validate_bill_customer("1234567890", "42")["unreachable"])

    @patch("utility.wema.requests.post")
    def test_invalid_bill_package_never_reaches_bank(self, mock_post):
        for code in ("", "abc", "0", "-1", "2147483648", True):
            with self.subTest(code=code):
                self.assertFalse(wema.validate_bill_customer("12345678", code)["success"])
                self.assertFalse(wema.pay_bill(2000, "R", package_id=code,
                    identifier="12345678", source_account="01")["success"])
        mock_post.assert_not_called()

    @patch("utility.wema.requests.post")
    def test_pay_bill_sends_integer_packageid(self, mock_post):
        mock_post.return_value = _resp({"result": {"status": "SUCCESS"}, "hasError": False})
        wema.pay_bill(2000, "R", package_id="7", identifier="1234567890", source_account="01")
        self.assertEqual(mock_post.call_args[1]["json"]["packageId"], 7)

    @patch("utility.wema.requests.post")
    def test_pay_bill_uses_client_account_schema_not_pool(self, mock_post):
        mock_post.return_value = _resp({"result": {"status": "SUCCESS"}, "hasError": False})
        wema.pay_bill(2000, "R", package_id="7", identifier="1234567890",
                      source_account="0155500011", phone="08030000000",
                      email="test@example.com", name="Test Customer", charge=100)
        self.assertTrue(mock_post.call_args.args[0].endswith("/bills-payment/api/Shared/PayBill"))
        body = mock_post.call_args.kwargs["json"]
        self.assertEqual(body["customerAccount"], "0155500011")
        self.assertNotEqual(body["customerAccount"], WEMA_VAS["SOURCE_ACCOUNT"])
        self.assertEqual(set(body), {"clientId", "customerAccount", "amount", "charge",
            "transactionReference", "packageId", "customerIdentifier", "customerEmail",
            "customerPhoneNumber", "customerName", "securityInfo"})
        self.assertEqual(body["charge"], 100.0)

    @patch("utility.wema.requests.post")
    def test_bills_send_the_channel_id_as_access_and_x_api_key(self, mock_post):
        """17 Nov 2026: PayBill refused "Authentication Failed" with `access` alone;
        bills now carry the channel id under both names. Airtime is unchanged."""
        mock_post.return_value = _resp({"result": {"status": "SUCCESS"}, "hasError": False})
        wema.pay_bill(2000, "R", package_id="7", identifier="1234567890", source_account="01")
        headers = mock_post.call_args[1]["headers"]
        self.assertEqual(headers["access"], headers["x-api-key"])
        self.assertTrue(headers["access"])
        self.assertNotIn("x-api-key", wema._headers("airtime"))
        self.assertIn("access", wema._headers("airtime"))

    def test_as_int_leaves_non_numeric_visible(self):
        # A blank/garbage wema_code must not be coerced to 0 — fail visibly instead.
        self.assertEqual(wema._as_int(""), "")
        self.assertEqual(wema._as_int("abc"), "abc")
        self.assertEqual(wema._as_int("15"), 15)

    # --- _parse_vas must not settle without a positive signal ---
    @patch("utility.wema.requests.post")
    def test_paybill_empty_result_stays_pending(self, mock_post):
        # hasError=false with no result payload is NOT a delivery confirmation.
        mock_post.return_value = _resp({"hasError": False, "result": None})
        r = wema.pay_bill(2000, "R", package_id="7", identifier="1", source_account="01")
        self.assertFalse(r["success"])
        self.assertTrue(r["pending"])       # re-queried, never auto-settled

    @patch("utility.wema.requests.post")
    def test_airtime_failed_status_refunds(self, mock_post):
        # A FAILED buy must refund (success=False, pending=False), not settle.
        mock_post.return_value = _resp({"result": {"status": "FAILED"}, "hasError": False})
        r = wema.purchase_airtime(500, "R", "08030000000", "MTN", source_account="01")
        self.assertFalse(r["success"])
        self.assertFalse(r["pending"])

    @patch("utility.wema.requests.post")
    def test_airtime_success_still_settles(self, mock_post):
        # Regression guard: a real success is unchanged.
        mock_post.return_value = _resp({"result": {"status": "SUCCESS"}, "hasError": False})
        self.assertTrue(wema.purchase_airtime(500, "R", "0803", "MTN", source_account="01")["success"])

    # --- _msg reads the account-creation errors[] array ---
    def test_msg_reads_errors_array(self):
        self.assertEqual(wema._msg({"message": None, "errors": ["Invalid OTP supplied"]}),
                         "Invalid OTP supplied")
        # message still wins when present
        self.assertEqual(wema._msg({"message": "Enter the OTP", "errors": ["x"]}), "Enter the OTP")

    def test_msg_survives_dotnet_validation_error_object(self):
        """ALAT is .NET: a 400 answers with ValidationProblemDetails, where `errors`
        is an object keyed by field, not an array. Indexing [0] raised KeyError: 0
        and 500'd the account callback in production on 2026-07-29."""
        data = {"errors": {"accountNumber": ["The accountNumber field is required."]},
                "title": "One or more validation errors occurred.", "status": 400}
        self.assertEqual(wema._msg(data), "The accountNumber field is required.")

    def test_msg_normalises_every_error_field_shape(self):
        """Whatever the gateway types these as, _msg returns a string and never raises
        — a message helper must not be able to take down a money path."""
        for field in ("message", "errorMessage", "errorMessages", "errors"):
            for value, expected in (
                ("Insufficient funds", "Insufficient funds"),       # bare string
                (["Insufficient funds"], "Insufficient funds"),     # array
                ({"amount": ["Insufficient funds"]}, "Insufficient funds"),  # .NET object
                ({"amount": "Insufficient funds"}, "Insufficient funds"),    # object of strings
                ([], "Request failed"),                             # empty
                ({}, "Request failed"),
                (None, "Request failed"),
            ):
                with self.subTest(field=field, value=value):
                    self.assertEqual(wema._msg({field: value}), expected)

    def test_msg_rejects_a_non_dict_envelope(self):
        """_ok already guards this; _msg did not, so a bare list or string body would
        AttributeError instead of degrading to the neutral message."""
        for body in ([], "", "boom", ["boom"], None, 0):
            with self.subTest(body=body):
                self.assertEqual(wema._msg(body), "Request failed")

    def test_msg_still_strips_the_provider_brand_from_nested_shapes(self):
        """White-labelling must survive normalisation: a branded string reached
        through a dict or array is dropped exactly as a top-level one is."""
        self.assertEqual(wema._msg({"errors": {"acct": ["Download the ALAT app"]}}),
                         "Request failed")
        self.assertEqual(wema._msg({"errorMessages": ["Wema could not process this"]}),
                         "Request failed")


class CatalogueSyncFromAdminTests(TestCase):
    """Data and cable purchases stay on VTU.ng until a plan carries the rail's own
    packageCode, and that mapping only existed as a management command — unreachable on
    a deploy with no shell, which is exactly where it is needed."""

    def setUp(self):
        from django.contrib.admin.sites import AdminSite

        from utility.admin import CablePlanAdmin, DataPlanAdmin
        from utility.models import CablePlan, DataPlan

        self.data_admin = DataPlanAdmin(DataPlan, AdminSite())
        self.cable_admin = CablePlanAdmin(CablePlan, AdminSite())
        self.messages = []
        for adm in (self.data_admin, self.cable_admin):
            adm.message_user = lambda req, msg, level=None: self.messages.append(msg)

    def test_preview_runs_the_command_dry_and_scoped_to_data(self):
        with patch("utility.admin.call_command") as run:
            self.data_admin.preview_wema_codes(None, None)
        self.assertEqual(run.call_args[0][0], "seed_wema_plans")
        self.assertTrue(run.call_args[1]["dry_run"])      # writes nothing…
        self.assertEqual(run.call_args[1]["only"], "data")  # …and only these rows
        self.assertIn("DRY RUN", " ".join(self.messages))

    def test_apply_is_not_a_dry_run_and_cable_scopes_itself(self):
        with patch("utility.admin.call_command") as run:
            self.cable_admin.apply_wema_codes(None, None)
        self.assertFalse(run.call_args[1]["dry_run"])
        self.assertEqual(run.call_args[1]["only"], "cable")
        self.assertNotIn("DRY RUN", " ".join(self.messages))

    def test_a_failing_command_is_reported_not_swallowed(self):
        with patch("utility.admin.call_command", side_effect=RuntimeError("catalogue down")):
            self.data_admin.preview_wema_codes(None, None)
        self.assertIn("catalogue down", " ".join(self.messages))

    def test_silence_is_reported_as_silence(self):
        # "No output" reads as success otherwise, and an operator would believe the
        # catalogue synced when nothing matched at all.
        with patch("utility.admin.call_command"):
            self.data_admin.preview_wema_codes(None, None)
        self.assertIn("nothing matched", " ".join(self.messages))


@override_settings(WEMA=WEMA_LIVE)
class WemaResendOtpTests(SimpleTestCase):
    """6 Dec 2026: a BVN resend came back as the gateway's 404 "Resource not
    found", which the sign-up page showed the customer as the reason."""

    def test_a_bvn_resend_the_account_api_does_not_serve_is_asked_of_the_wallet_api(self):
        with patch("utility.wema._post", side_effect=[
                _resp({"statusCode": 404, "message": "Resource not found"}, status=404),
                _resp({"status": True, "message": "OTP resent", "code": "00"})]) as post:
            res = wema.resend_wallet_otp("08000000000", "track-1", bvn=True)
        self.assertEqual([c.args[0] for c in post.call_args_list], ["wallet_bvn", "wallet_nin"])
        self.assertEqual(post.call_args_list[1].args[2], {"trackingId": "track-1",
                                                          "phoneNumber": "08000000000"})
        self.assertTrue(res["success"])

    def test_a_resend_no_api_serves_says_what_to_do_not_resource_not_found(self):
        missing = {"statusCode": 404, "message": "Resource not found"}
        with patch("utility.wema._post", side_effect=[_resp(missing, 404), _resp(missing, 404)]):
            res = wema.resend_wallet_otp("08000000000", "track-1", bvn=True)
        self.assertFalse(res["success"])
        self.assertEqual(res["code"], "resend_unavailable")
        self.assertNotIn("Resource not found", res["message"])
        self.assertIn("Face check", res["message"])

    def test_a_nin_resend_is_asked_once(self):
        with patch("utility.wema._post",
                   return_value=_resp({"message": "Resource not found"}, 404)) as post:
            wema.resend_wallet_otp("08000000000", "track-1", bvn=False)
        post.assert_called_once()


class TrimRedactsNamesTests(SimpleTestCase):
    def test_echoed_recipient_name_and_note_stay_out_of_log_text(self):
        out = wema._trim({"status": "Pending", "narration": "Transfer to Ada Okon",
                          "destinationAccountName": "Ada Okon",
                          "data": {"beneficiary_name": "Ada Okon", "reference": "ZT-1"}})
        self.assertNotIn("Ada", out)
        self.assertIn("Pending", out)
        self.assertIn("ZT-1", out)
