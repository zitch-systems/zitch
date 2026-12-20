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

    def test_documented_response_codes(self):
        # 014 (request id reused) may hide a delivered purchase: requery, never refund.
        self.assertTrue(vtpass._outcome({"code": "014"}, "ref")["pending"])
        self.assertTrue(vtpass._outcome({"code": "019"}, "ref")["pending"])
        for code in ("091", "016"):
            self.assertFalse(vtpass._outcome({"code": code}, "ref", requery=True)["pending"])
        for code in ("018", "027", "028", "030", "013"):
            self.assertFalse(vtpass._outcome({"code": code}, "ref")["pending"])
            self.assertTrue(vtpass._outcome({"code": code}, "ref", requery=True)["pending"])
        reversed_ = {"code": "000", "content": {"transactions": {"status": "reversed"}}}
        self.assertFalse(vtpass._outcome(reversed_, "ref", requery=True)["pending"])

    def test_unknown_request_id_fails_only_after_grace(self):
        now = datetime.now(utc.utc)
        fresh = vtpass.request_id("A", now)
        stale = vtpass.request_id("A", now - vtpass.UNKNOWN_REQUEST_GRACE - timedelta(minutes=2))
        self.assertTrue(vtpass._outcome({"code": "015"}, fresh, requery=True)["pending"])
        self.assertFalse(vtpass._outcome({"code": "015"}, stale, requery=True)["pending"])
        self.assertTrue(vtpass._outcome({"code": "015"}, stale)["pending"])

    def test_meter_token_formats_from_every_disco(self):
        samples = (
            {"token": "Token : 26362054405982757802"},
            {"Token": "token: 47133158230925458394", "purchased_code": "Token : token: 47133158230925458394"},
            {"mainToken": "16739183028312083948"},
            {"Token": "2821 4114 2307 6578 1220"},
            {"Token": "3737-6908-5582-9000-2367"},
            {"Token": "Token : 210921796415", "purchased_code": "Token : 54930129384756123456"},
            {"content": {"transactions": {"status": "delivered", "extras": "Token: 35415287261928374650"}}},
        )
        for extra in samples:
            with self.subTest(extra=extra):
                data = {**SUCCESS, **extra}
                token = vtpass._outcome(data, "ref", prepaid=True)["token"]
                self.assertEqual(len(token), 20)
                self.assertTrue(token.isdigit())

    def test_exam_pins_are_returned(self):
        waec = {**SUCCESS, "cards": [{"Serial": "WRN1", "Pin": "111"}, {"Serial": "WRN2", "Pin": "222"}]}
        self.assertEqual(vtpass._outcome(waec, "ref", exam="waec")["pins"],
                         ["Serial WRN1 · PIN 111", "Serial WRN2 · PIN 222"])
        reg = {**SUCCESS, "tokens": ["0100070365657400875"]}
        self.assertEqual(vtpass._outcome(reg, "ref", exam="waec-registration")["pins"], ["0100070365657400875"])
        jamb = {**SUCCESS, "Pin": "Pin : 3678251321392432"}
        self.assertEqual(vtpass._outcome(jamb, "ref", exam="jamb")["pins"], ["PIN 3678251321392432"])
        self.assertTrue(vtpass._outcome(SUCCESS, "ref", exam="jamb")["pending"])

    def test_app_exam_purchases(self):
        from exams.models import ExamProduct

        _, token = make_user("08010000003", "vtpassexam@zitch.test", balance="50000")
        ExamProduct.objects.create(code="waec", name="WAEC", description="Result checker",
                                   price=Decimal("3900"), service_id="waec")
        ExamProduct.objects.create(code="jamb", name="JAMB", description="UTME",
                                   price=Decimal("7700"), service_id="jamb")
        listing = self.client.post("/api/exams/list/", {}, content_type="application/json").json()
        jamb_row = next(e for e in listing["exams"] if e["code"] == "jamb")
        self.assertTrue(jamb_row["needs_profile_id"])
        self.assertEqual(jamb_row["max_quantity"], 1)
        results = {
            "merchant-verify": {"code": "000", "content": {"Customer_Name": "Ada Candidate"}},
            "pay": {**SUCCESS, "cards": [{"Serial": "S1", "Pin": "P1"}, {"Serial": "S2", "Pin": "P2"}],
                    "Pin": "Pin : 3678251321392432"},
        }
        with patch("utility.vtpass._request",
                   side_effect=lambda method, route, **kw: results[route]) as request:
            waec = self.client.post("/api/exams/buy/", {
                "access_token": token, "exam": "waec", "quantity": 2, "phone": "08011111111",
                "transaction_pin": "1234", "idempotency_key": "exam-waec",
            }, content_type="application/json")
            self.assertEqual(waec.status_code, 200, waec.content)
            self.assertEqual(len(waec.json()["pins"]), 2)
            sent = request.call_args.kwargs["json"]
            self.assertEqual((sent["serviceID"], sent["variation_code"], sent["quantity"]),
                             ("waec", "waecdirect", 2))
            missing = self.client.post("/api/exams/buy/", {
                "access_token": token, "exam": "jamb", "phone": "08011111111",
                "transaction_pin": "1234", "idempotency_key": "exam-jamb-missing",
            }, content_type="application/json")
            self.assertEqual(missing.json()["code"], "profile_id_required")
            verify = self.client.post("/api/exams/verify/", {
                "access_token": token, "exam": "jamb", "profile_id": "0123456789",
            }, content_type="application/json")
            self.assertEqual(verify.json()["customer_name"], "Ada Candidate")
            jamb = self.client.post("/api/exams/buy/", {
                "access_token": token, "exam": "jamb", "phone": "08011111111", "profile_id": "0123456789",
                "transaction_pin": "1234", "idempotency_key": "exam-jamb",
            }, content_type="application/json")
            self.assertEqual(jamb.status_code, 200, jamb.content)
            self.assertEqual(jamb.json()["pins"], ["PIN 3678251321392432"])
            sent = request.call_args.kwargs["json"]
            self.assertEqual((sent["serviceID"], sent["variation_code"], sent["billersCode"]),
                             ("jamb", "utme-no-mock", "0123456789"))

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
                                name="Old plan", validity="30 days", price=1200, wema_code="7")
        DataPlan.objects.create(network="1", plan_type="1", plan_code="wema-uncoded",
                                name="No bank code", validity="30 days", price=900)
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


    def test_verify_says_when_vtpass_was_not_reached(self):
        # No answer is an outage, not a refused number: the chat words the two
        # differently ("checks are unavailable" vs "check the number").
        with patch("utility.vtpass._request", return_value={}):
            down = vtpass.verify("dstv", "1234567890")
        self.assertFalse(down["success"])
        self.assertTrue(down["unreachable"])
        with patch("utility.vtpass._request", return_value={"code": "011", "content": {}}):
            refused = vtpass.verify("dstv", "1234567890")
        self.assertFalse(refused["success"])
        self.assertNotIn("unreachable", refused)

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

    @patch("utility.vtpass_checkout.live_funding_ready", return_value=True)
    @patch("wallet.services.biller_source_for_transaction", return_value="0120000002")
    @patch("utility.vtpass_checkout.wema.transfer", return_value={"pending": True})
    def test_a_fresh_unstarted_order_is_left_to_its_request(self, transfer, source, ready):
        """The cron reaches rows ten seconds old. An order whose request has not
        yet started collecting is not failed under it; one still unstarted
        after a minute was interrupted."""
        self.assertTrue(vtpass_checkout.reconcile(self.txn.reference)["pending"])
        self.assertTrue(vtpass_checkout.start(self.txn, self.body)["pending"])
        transfer.assert_called_once()

        later = timezone.now() + vtpass_checkout.UNSTARTED_GRACE + timedelta(seconds=5)
        other = Transaction.objects.create(
            user=self.user, amount=Decimal("500"), service="Airtime — MTN",
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHVTPASS124", currency="NGN",
            meta={"vas_rail": "vtpass", "vtpass_mode": "live", "reconcile": True},
        )
        with patch("django.utils.timezone.now", return_value=later):
            result = vtpass_checkout.reconcile(other.reference)
        self.assertFalse(result["success"])
        self.assertFalse(result.get("pending"))


@override_settings(VAS_PROVIDER="vtpass", VTPASS={
    **CREDENTIALS, "MODE": "live", "SETTLEMENT_ACCOUNT": "0120000001",
    "SETTLEMENT_ACCOUNT_NAME": "Zitch Test", "SETTLEMENT_BANK_CODE": "000017",
    "WEMA_APPROVAL_REFERENCE": "test-approval",
})
class VTpassCollectionOutcomeTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08010000002", "vtpasscollect@zitch.test", balance="19000")
        Wallet.objects.filter(user=self.user).update(account_number="0120000002")
        self.txn = Transaction.objects.create(
            user=self.user, amount=Decimal("1000"), service="Airtime — MTN",
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHVTPASS456", currency="NGN",
            meta={"vas_rail": "vtpass", "vtpass_mode": "live", "reconcile": True,
                  providers.BANK_AUTH_WINDOW_KEY: 900},
        )
        BillFundingBinding.objects.create(transaction=self.txn, source_account="0120000002")
        self.body = {"serviceID": "mtn", "phone": "08011111111", "amount": "1000"}

    def _stage(self):
        return Transaction.objects.get(pk=self.txn.pk).meta["vtpass_checkout"]["stage"]

    @patch("utility.vtpass_checkout.live_funding_ready", return_value=True)
    @patch("wallet.services.biller_source_for_transaction", return_value="0120000002")
    @patch("utility.vtpass.submit")
    def test_definitive_wema_refusal_without_status_is_declined(self, submit, *_):
        from utility import wema

        refused = wema._parse_transfer({"hasError": True, "errorMessage": "Account is restricted"},
                                       self.txn.reference, http_status=400)
        self.assertIs(refused["pending"], False)
        self.assertFalse(refused.get("status"))
        with patch("utility.vtpass_checkout.wema.transfer", return_value=refused):
            result = vtpass_checkout.start(self.txn, self.body)
        self.assertFalse(result["pending"])
        self.assertFalse(result["success"])
        self.assertEqual(self._stage(), "finished")
        self.assertEqual(settle_or_refund(self.txn, result), "failed")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 20000)
        submit.assert_not_called()

    @patch("utility.vtpass_checkout.live_funding_ready", return_value=True)
    @patch("wallet.services.biller_source_for_transaction", return_value="0120000002")
    def test_unknown_collection_result_stays_pending(self, *_):
        with patch("utility.vtpass_checkout.wema.transfer",
                   return_value={"success": False, "message": "timeout"}):
            self.assertTrue(vtpass_checkout.start(self.txn, self.body)["pending"])
        self.assertEqual(self._stage(), "collecting")

    @patch("utility.vtpass_checkout.live_funding_ready", return_value=True)
    @patch("wallet.services.biller_source_for_transaction", return_value="0120000002")
    @patch("utility.vtpass_checkout.wema.transfer", return_value={"pending": True})
    @patch("utility.vtpass_checkout.wema.confirm_transfer_status",
           return_value={"success": False, "pending": True, "lookup_error": True, "status": ""})
    @patch("utility.vtpass.submit")
    def test_collection_never_authorised_by_bank_is_released(self, submit, *_):
        self.assertTrue(vtpass_checkout.start(self.txn, self.body)["pending"])
        # Inside the bank's authorisation window it stays pending.
        self.assertTrue(vtpass_checkout.reconcile(self.txn.reference)["pending"])
        # Past the window by moving the clock, not the row: the PostgreSQL
        # ledger guard makes a transaction's created time immutable.
        later = datetime.now(utc.utc) + timedelta(seconds=900 + 301)
        with patch("django.utils.timezone.now", return_value=later):
            result = vtpass_checkout.reconcile(self.txn.reference)
        self.assertFalse(result["pending"])
        self.assertFalse(result["success"])
        self.assertEqual(self._stage(), "finished")
        txn = Transaction.objects.get(pk=self.txn.pk)
        self.assertEqual(settle_or_refund(txn, result), "failed")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 20000)
        submit.assert_not_called()

    @patch("utility.vtpass_checkout.live_funding_ready", return_value=True)
    @patch("wallet.services.biller_source_for_transaction", return_value="0120000002")
    @patch("utility.vtpass_checkout.wema.transfer", return_value={"pending": True})
    @patch("utility.vtpass_checkout.wema.confirm_transfer_status",
           return_value={"success": False, "pending": True, "status": ""})
    def test_collection_the_bank_authorised_is_not_released(self, *_):
        self.assertTrue(vtpass_checkout.start(self.txn, self.body)["pending"])
        Transaction.objects.filter(pk=self.txn.pk).update(
            meta={**Transaction.objects.get(pk=self.txn.pk).meta, "wema_auth": {"approved": True}})
        later = datetime.now(utc.utc) + timedelta(seconds=900 + 301)
        with patch("django.utils.timezone.now", return_value=later):
            self.assertTrue(vtpass_checkout.reconcile(self.txn.reference)["pending"])
        self.assertEqual(self._stage(), "collecting")


@override_settings(VAS_PROVIDER="vtpass", VTPASS={
    **CREDENTIALS, "MODE": "live", "SETTLEMENT_ACCOUNT": "0120000001",
    "SETTLEMENT_ACCOUNT_NAME": "Zitch Test", "SETTLEMENT_BANK_CODE": "000017",
    "WEMA_APPROVAL_REFERENCE": "test-approval",
})
class VTpassPartnershipPauseTests(TestCase):
    def setUp(self):
        from django.conf import settings

        self.wema = {**settings.WEMA, "SOURCE_ACCOUNT": "0120000001"}
        self.user, _ = make_user("08010000003", "vtpasspause@zitch.test", balance="19000")
        Wallet.objects.filter(user=self.user).update(account_number="0120000002")
        state = {"stage": "fulfilling", "request_id": "202612121200abc", "source": "0120000002",
                 "destination": "0120000001", "approval": "test-approval",
                 "body": {"serviceID": "mtn", "phone": "08011111111", "amount": "1000"}}
        self.txn = Transaction.objects.create(
            user=self.user, amount=Decimal("1000"), service="Airtime — MTN",
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHVTPASS789", currency="NGN",
            meta={"vas_rail": "vtpass", "vtpass_mode": "live", "reconcile": True,
                  "vtpass_checkout": state})

    @patch("utility.wema.wema_live", return_value=True)
    @patch("utility.providers._callbacks_authenticated", return_value=True)
    @patch("utility.vtpass.status", return_value={"success": True, "status": "SUCCESS"})
    def test_paused_partnership_still_reconciles_inflight_orders(self, status, *_):
        with self.settings(WEMA=self.wema, WEMA_PARTNERSHIP_MODE="paused"):
            # New purchases are refused while paused...
            self.assertFalse(vtpass_checkout.live_funding_ready())
            self.assertFalse(vtpass.ready())
            # ...but in-flight orders are still read back and settled.
            self.assertTrue(vtpass_checkout.live_funding_ready(reconciliation=True))
            self.assertTrue(vtpass.ready(reconciliation=True))
            txn = Transaction.objects.get(pk=self.txn.pk)
            result = providers.vas_requery(txn.reference, txn.meta, service=txn.service,
                                           created=txn.created)
        self.assertTrue(result["success"])
        status.assert_called_once()
        with self.settings(WEMA=self.wema, WEMA_PARTNERSHIP_MODE="active"):
            self.assertTrue(vtpass_checkout.live_funding_ready())


class VTpassReplayTokenTests(TestCase):
    """A replayed electricity purchase never shows VTpass's request id as a meter token."""

    @staticmethod
    def _replay(meta):
        import json
        from types import SimpleNamespace

        from common.http import idempotent_replay

        response = idempotent_replay(SimpleNamespace(
            transaction_status=Transaction.SUCCESS, reference="ZTCHVTPASSREPLAY",
            service="Electricity — Ikeja", meta=meta))
        return json.loads(response.content)

    def test_vtpass_request_id_is_not_replayed_as_a_token(self):
        body = self._replay({"vas_rail": "vtpass", "provider_reference": "202612121200abcdef"})
        self.assertTrue(body["success"])
        self.assertNotIn("token", body)

    def test_vtpass_real_token_is_still_replayed(self):
        body = self._replay({"vas_rail": "vtpass", "token": "12341234123412341234",
                             "provider_reference": "202612121200abcdef"})
        self.assertEqual(body["token"], "12341234123412341234")

    def test_postpaid_never_replays_a_token_or_bank_reference(self):
        for kind in ("postpaid", " PostPaid "):
            body = self._replay({"meter_type": kind, "token": "wrong", "provider_reference": "ref"})
            self.assertNotIn("token", body)
        self.assertNotIn("token", self._replay({"vas_rail": "VTpass", "provider_reference": "id"}))

    def test_bank_rail_provider_reference_fallback_is_kept(self):
        body = self._replay({"provider_reference": "WEMA-TOKEN-1"})
        self.assertEqual(body["token"], "WEMA-TOKEN-1")
