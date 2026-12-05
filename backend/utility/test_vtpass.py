from datetime import datetime, timedelta, timezone as utc
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from utility import providers, vtpass, vtpass_checkout
from utility.management.commands.sync_vtpass_catalogue import sync_service
from utility.models import CablePlan, DataPlan
from wallet.models import BillFundingBinding, SettlementFunding, Transaction, Wallet
from wallet.services import settle_or_refund
from wallet.tests import make_user

CREDENTIALS = {"API_KEY": "test", "SECRET_KEY": "test", "PUBLIC_KEY": "test", "MODE": "sandbox"}
SUCCESS = {"code": "000", "content": {"transactions": {"status": "delivered"}}}


@override_settings(VAS_PROVIDER="vtpass", VTPASS=CREDENTIALS)
class VTpassTests(TestCase):
    def test_all_twelve_electricity_providers_are_routable(self):
        expected = {
            "ikeja-electric", "eko-electric", "abuja-electric", "kano-electric",
            "portharcourt-electric", "jos-electric", "kaduna-electric", "enugu-electric",
            "ibadan-electric", "aba-electric", "benin-electric", "yola-electric",
        }
        actual = {vtpass.provider_id(service) for service in vtpass.ELECTRICITY}
        self.assertEqual(actual, expected)
        self.assertTrue(all(vtpass.supported(service) for service in vtpass.ELECTRICITY))

    def test_electricity_meter_can_verify_when_provider_omits_customer_name(self):
        response = {"code": "000", "content": {
            "Customer_Name": "", "MeterNumber": "1111111111111", "Meter_Type": "prepaid",
        }}
        with patch("utility.vtpass._request", return_value=response):
            result = vtpass.verify("jos-electric", "1111111111111", "prepaid")
        self.assertTrue(result["success"])
        self.assertEqual(result["customer_name"], "")


    @override_settings(DEBUG=False, TESTING=False, ALLOW_PRODUCTION_SIMULATION=True)
    def test_hosted_sandbox_requires_simulation_and_never_uses_live_wema(self):
        with patch("utility.wema.wema_simulation", return_value=False), patch(
            "utility.wema.wema_live", return_value=False
        ):
            self.assertFalse(vtpass.ready())
            self.assertEqual(providers.vas_provider(), "wema")
        with patch("utility.wema.wema_simulation", return_value=True), patch(
            "utility.wema.wema_live", return_value=False
        ):
            self.assertTrue(vtpass.ready())
            with self.settings(ALLOW_PRODUCTION_SIMULATION=False):
                self.assertFalse(vtpass.ready())
        with patch("utility.wema.wema_simulation", return_value=True), patch(
            "utility.wema.wema_live", return_value=True
        ):
            self.assertFalse(vtpass.ready())

    def test_pending_and_unknown_are_not_refunded(self):
        for data in ({}, {"code": "099"}, {"code": "015"},
                     {"code": "000", "content": {"transactions": {"status": "pending"}}}):
            self.assertTrue(vtpass._outcome(data, "ref", requery=True)["pending"])
        self.assertFalse(vtpass._outcome({"code": "040"}, "ref")["pending"])

    def test_unwhitelisted_airtime_purchase_refunds_but_requery_does_not(self):
        user, token = make_user("08010000001", "vtpass@zitch.test", balance="20000")
        refusal = {"code": "028", "response_description": "PRODUCT IS NOT WHITELISTED"}
        with patch("utility.vtpass._request", return_value=refusal):
            result = self.client.post("/api/utility/buyairtime/", {
                "access_token": token, "amount": "100", "network": "2", "phone": "08011111111",
                "transaction_pin": "1234", "idempotency_key": "vtpass-glo-unwhitelisted",
            }, content_type="application/json")
        self.assertEqual(result.status_code, 422, result.content)
        self.assertTrue(result.json()["refunded"])
        txn = Transaction.objects.get(user=user, direction=Transaction.OUT)
        self.assertEqual(txn.transaction_status, Transaction.FAILED)
        self.assertEqual(Wallet.objects.get(user=user).balance, Decimal("20000"))
        self.assertTrue(vtpass._outcome(refusal, "ref", requery=True)["pending"])

    def test_rapid_duplicate_refunds_new_purchase_but_not_requery(self):
        refusal = {"code": "019", "response_description": "LIKELY DUPLICATE TRANSACTION"}
        purchase = vtpass._outcome(refusal, "ref")
        self.assertFalse(purchase["pending"])
        self.assertEqual(purchase["status"], "FAILED")
        self.assertTrue(vtpass._outcome(refusal, "ref", requery=True)["pending"])

    def test_old_sandbox_request_missing_at_provider_is_terminal(self):
        refusal = {"code": "015", "response_description": "INVALID REQUEST ID"}
        with patch("utility.vtpass._request", return_value=refusal):
            fresh = vtpass.status("ref", created=datetime.now(utc.utc))
            old = vtpass.status("ref", created=datetime.now(utc.utc) - timedelta(minutes=3))
        self.assertTrue(fresh["pending"])
        self.assertFalse(old["pending"])
        self.assertEqual(old["status"], "FAILED")

    def test_hosted_sandbox_refunds_stale_exam_and_refills_wallet(self):
        from zitch_api.hosted_sandbox import refresh_sandbox_wallet

        user, _ = make_user("08010000003", "hosted-vtpass@zitch.test", balance="3435.03")
        stale = Transaction.objects.create(
            user=user, amount=Decimal("14450"), service="Exam PIN · WAEC Registration",
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHSTALEWAEC", currency="NGN",
            meta={"vas_rail": "vtpass", "sandbox_exam": "waec-registration"},
        )
        Transaction.objects.filter(pk=stale.pk).update(
            created=timezone.now() - timedelta(minutes=6))
        recent = Transaction.objects.create(
            user=user, amount=Decimal("5000"), service="Exam PIN · JAMB",
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHRECENTJAMB", currency="NGN",
            meta={"vas_rail": "vtpass", "sandbox_exam": "jamb"},
        )

        refresh_sandbox_wallet(user)

        stale.refresh_from_db()
        recent.refresh_from_db()
        self.assertEqual(stale.transaction_status, Transaction.FAILED)
        self.assertEqual(stale.meta["failure_status"], "SANDBOX_REQUEST_EXPIRED")
        self.assertEqual(recent.transaction_status, Transaction.PENDING)
        self.assertEqual(Wallet.objects.get(user=user).balance, Decimal("100000.00"))

    def test_prepaid_requires_utility_token_not_reference(self):
        self.assertTrue(vtpass._outcome(SUCCESS, "ref", prepaid=True)["pending"])
        data = {**SUCCESS, "purchased_code": "Token : 1234-1234-1234-1234-1234"}
        self.assertEqual(vtpass._outcome(data, "ref", prepaid=True)["token"], "12341234123412341234")
        self.assertNotIn("token", vtpass._outcome(data, "ref"))

    def test_request_id_is_unique_stable_and_uses_lagos_date(self):
        when = datetime(2026, 12, 3, 23, 15, tzinfo=utc.utc)
        ref = vtpass.request_id("A", when)
        self.assertTrue(ref.startswith("202612040015"))
        self.assertEqual(ref, vtpass.request_id("A", when))
        self.assertNotEqual(ref, vtpass.request_id("B", when))

    def test_catalogue_keeps_bank_plans_separate(self):
        DataPlan.objects.create(network="1", plan_type="1", plan_code="wema-mtn",
                                name="Old plan", validity="30 days", price=1200)
        CablePlan.objects.create(provider="2", cable_plan_code="wema-dstv",
                                 name="Old bouquet", price=4000, wema_code="42")
        sync_service("mtn-data", "1", [{"variation_code": "mtn-one", "name": "1 GB",
                                        "variation_amount": "500"}])
        sync_service("dstv", "2", [{"variation_code": "compact", "name": "Compact",
                                    "variation_amount": "19000"}])
        self.assertEqual(list(DataPlan.available().values_list("plan_code", flat=True)),
                         ["vtpass:1:mtn-one"])
        self.assertEqual(list(CablePlan.available().values_list("cable_plan_code", flat=True)),
                         ["vtpass:2:compact"])
        with self.settings(VAS_PROVIDER="wema"):
            self.assertEqual(list(DataPlan.available().values_list("plan_code", flat=True)), ["wema-mtn"])
            self.assertEqual(list(CablePlan.available().values_list("cable_plan_code", flat=True)), ["wema-dstv"])
        with self.assertRaises(ValueError):
            sync_service("dstv", "2", [])
        self.assertEqual(CablePlan.available().count(), 1)

    def test_app_airtime_dispatches_and_uses_same_id_for_requery(self):
        user, token = make_user("08010000001", "vtpass@zitch.test", balance="20000")
        with patch("utility.vtpass._request", return_value={"code": "099"}) as request:
            result = self.client.post("/api/utility/buyairtime/", {
                "access_token": token, "amount": "1000", "network": "4", "phone": "08011111111",
                "transaction_pin": "1234", "idempotency_key": "vtpass-airtime",
            }, content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        self.assertTrue(result.json()["pending"])
        txn = Transaction.objects.get(user=user, direction=Transaction.OUT)
        submitted = request.call_args.kwargs["json"]
        self.assertEqual(submitted["serviceID"], "etisalat")
        self.assertEqual(txn.meta["vas_rail"], "vtpass")
        with patch("utility.vtpass._request", return_value=SUCCESS) as request:
            self.assertTrue(providers.vas_requery(txn.reference, txn.meta, created=txn.created)["success"])
            request.assert_called_once_with("POST", "requery", json={"request_id": submitted["request_id"]})


    def test_app_purchases_use_catalogue_and_return_real_token(self):
        _, token = make_user("08010000002", "vtpassbills@zitch.test", balance="20000")
        sync_service("9mobile-data", "4", [{"variation_code": "one", "name": "1 GB",
                                           "variation_amount": "500"}])
        sync_service("dstv", "2", [{"variation_code": "compact", "name": "Compact",
                                    "variation_amount": "1000"}])
        provider_results = {
            "merchant-verify": {"code": "000", "content": {"Customer_Name": "Test Customer"}},
            "pay": {**SUCCESS, "purchased_code": "Token : 12341234123412341234"},
        }
        request_data = (
            ("buydata", {"datanetwork": "4", "selectedDataPlan": "vtpass:4:one",
                         "phone": "08011111111", "expected_amount": "500"},
             "etisalat-data"),
            ("buycable", {"cablenetwork": "2", "selectedcablePlan": "vtpass:2:compact",
                          "iuc": "1234567890", "expected_amount": "1000", "expected_total": "1000"},
             "dstv"),
            ("buyelectricity", {"disco": "5", "meter": "1234567890", "meter_type": "prepaid",
                                "amount": "1000", "expected_total": "1000"},
             "portharcourt-electric"),
        )
        for endpoint, payload, service_id in request_data:
            with self.subTest(service_id=service_id):
                with patch("utility.vtpass._request",
                           side_effect=lambda method, route, **kw: provider_results[route]) as request:
                    result = self.client.post(f"/api/utility/{endpoint}/", {
                        **payload, "access_token": token, "transaction_pin": "1234",
                        "idempotency_key": service_id,
                    }, content_type="application/json")
                self.assertEqual(result.status_code, 200, result.content)
                self.assertTrue(result.json()["success"])
                sent = request.call_args.kwargs["json"]
                self.assertEqual(sent["serviceID"], service_id)
                if service_id == "dstv":
                    self.assertEqual(sent["subscription_type"], "change")
                if service_id == "portharcourt-electric":
                    self.assertEqual(result.json()["token"], "12341234123412341234")


@override_settings(VAS_PROVIDER="vtpass", VTPASS={
    **CREDENTIALS, "MODE": "live", "SETTLEMENT_ACCOUNT": "0120000001",
    "SETTLEMENT_ACCOUNT_NAME": "Zitch Test", "SETTLEMENT_BANK_CODE": "000017",
    "WEMA_APPROVAL_REFERENCE": "test-approval",
})
class VTpassCheckoutTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08010000001", "livevtpass@zitch.test", balance="19000")
        Wallet.objects.filter(user=self.user).update(account_number="0120000002")
        self.txn = Transaction.objects.create(
            user=self.user, amount=Decimal("1000"), service="Airtime — MTN",
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHVTPASS123", currency="NGN",
            meta={"vas_rail": "vtpass", "vtpass_mode": "live", "reconcile": True},
        )
        BillFundingBinding.objects.create(transaction=self.txn, source_account="0120000002")
        self.body = {"serviceID": "mtn", "phone": "08011111111", "amount": "1000"}

    @patch("utility.vtpass_checkout.live_funding_ready", return_value=True)
    @patch("wallet.services.biller_source_for_transaction", return_value="0120000002")
    @patch("utility.vtpass_checkout.wema.transfer", return_value={"pending": True, "platform_reference": "BANKREF"})
    @patch("utility.vtpass_checkout.wema.confirm_transfer_status", return_value={"success": True})
    @patch("utility.vtpass.submit", return_value={"success": True, "status": "SUCCESS"})
    def test_pending_collection_is_requeried_before_fulfilment(self, submit, status, transfer, source, ready):
        self.assertTrue(vtpass_checkout.start(self.txn, self.body)["pending"])
        # A replay cannot send either leg again.
        self.assertTrue(vtpass_checkout.start(self.txn, self.body)["pending"])
        transfer.assert_called_once()
        submit.assert_not_called()
        self.assertTrue(vtpass_checkout.reconcile(self.txn.reference)["success"])
        status.assert_called_once_with(self.txn.reference, platform_reference="BANKREF")
        self.assertTrue(vtpass_checkout.reconcile(self.txn.reference)["success"])
        submit.assert_called_once()

    @patch("utility.vtpass_checkout.live_funding_ready", return_value=True)
    @patch("wallet.services.biller_source_for_transaction", return_value="0120000002")
    @patch("utility.vtpass_checkout.wema.transfer", return_value={"success": True})
    @patch("utility.vtpass.submit", return_value={"success": False, "status": "FAILED"})
    @patch("utility.vtpass_checkout.wema.credit_wallet", return_value={"pending": True})
    @patch("utility.vtpass_checkout.wema.confirm_credit_status", return_value={"success": True})
    def test_bank_refund_precedes_local_release(self, lookup, refund, submit, transfer, source, ready):
        self.assertTrue(vtpass_checkout.start(self.txn, self.body)["pending"])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 19000)
        marker = SettlementFunding.objects.get(wallet__user=self.user)
        self.assertTrue(marker.token.startswith("ZSET"))
        result = vtpass_checkout.reconcile(self.txn.reference)
        self.assertEqual(settle_or_refund(self.txn, result), "failed")
        self.assertEqual(settle_or_refund(self.txn, result), "failed")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 20000)
        refund.assert_called_once()
        lookup.assert_called_once()
