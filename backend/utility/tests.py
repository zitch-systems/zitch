"""Tests for VTU purchases: the debit -> provider -> settle/refund invariant
that protects users from losing money when an aggregator call fails."""
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase
from django.utils import timezone

from wallet.models import Transaction
from wallet.services import get_or_create_wallet
from wallet.tests import make_user

from .catalogue_fixtures import map_billers, map_cable
from .models import CablePlan, DataPlan


class UtilityTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000001", "ada@zitch.test", balance="20000")
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0100000001"
        wallet.save(update_fields=["account_number"])
        map_billers()
        map_cable()
        self._key_seq = 0

    def post(self, path, payload):
        payload = dict(payload)
        money_paths = {
            "/api/utility/buyairtime/",
            "/api/utility/buydata/",
            "/api/utility/buycable/",
            "/api/utility/buyelectricity/",
            "/api/utility/payremita/",
        }
        if path in money_paths and "idempotency_key" not in payload:
            self._key_seq += 1
            payload["idempotency_key"] = f"utility-test-{self._key_seq}"
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def balance(self):
        return get_or_create_wallet(self.user).balance

    # --- airtime ---
    def test_airtime_success_debits_once(self):
        res, body = self.post("/api/utility/buyairtime/", {
            "access_token": self.token, "amount": "1000", "network": "1",
            "phone": "08010000001", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.balance(), Decimal("19000"))
        self.assertEqual(Transaction.objects.get(reference=body["reference"]).transaction_status, Transaction.SUCCESS)

    def test_airtime_refunds_when_provider_fails(self):
        """If the aggregator declines, the debit must be reversed — the user
        keeps their money and the ledger row is marked Failed."""
        with patch("utility.views.vtu_purchase", return_value={"success": False, "message": "declined"}):
            res, body = self.post("/api/utility/buyairtime/", {
                "access_token": self.token, "amount": "1000", "network": "1",
                "phone": "08010000001", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 422)
        self.assertEqual(body.get("code"), "purchase_failed")
        self.assertTrue(body.get("refunded"))
        self.assertTrue(body.get("reference"))
        self.assertEqual(self.balance(), Decimal("20000"))  # fully refunded
        self.assertTrue(Transaction.objects.filter(user=self.user, transaction_status=Transaction.FAILED).exists())

    def test_airtime_is_velocity_limited(self):
        # VTU must run the SAME fraud velocity brake as transfers — previously it
        # skipped check_send_limits, so airtime was the one un-throttled cash-out.
        from django.test import override_settings
        Transaction.objects.create(user=self.user, amount=Decimal("100"), direction=Transaction.OUT,
                                   service="Airtime — MTN", transaction_status=Transaction.SUCCESS,
                                   reference="ZTC-VEL1")
        with override_settings(VELOCITY_MAX_OUT_10MIN=1):
            res, body = self.post("/api/utility/buyairtime/", {
                "access_token": self.token, "amount": "1000", "network": "1",
                "phone": "08010000001", "transaction_pin": "1234"})
        self.assertEqual(res.status_code, 429)
        self.assertEqual(body.get("code"), "velocity")
        self.assertEqual(self.balance(), Decimal("20000"))   # no debit

    # --- remita ---
    def test_validate_rrr(self):
        with patch("utility.views.remita_validate",
                   return_value={"success": True, "name": "ADA EZE", "amount": Decimal("5000.00")}):
            res, body = self.post("/api/utility/validate_rrr/",
                                  {"access_token": self.token, "rrr": "120000000001"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["name"], "ADA EZE")
        self.assertEqual(body["amount"], "5000.00")

    def test_remita_rejects_non_string_references_before_provider_calls(self):
        with patch("utility.views.remita_validate") as validate, \
                patch("utility.views.remita_pay") as pay:
            for path in ("/api/utility/validate_rrr/", "/api/utility/payremita/"):
                for rrr in (120000000001, {"rrr": "120000000001"}, ["120000000001"]):
                    with self.subTest(path=path, rrr=rrr):
                        res, _ = self.post(path, {"access_token": self.token, "rrr": rrr,
                                                  "amount": "5000", "transaction_pin": "1234"})
                        self.assertEqual(res.status_code, 400)
            validate.assert_not_called()
            pay.assert_not_called()
        self.assertEqual(self.balance(), Decimal("20000"))

    def test_payremita_success_debits_once(self):
        with patch("utility.views.remita_pay", return_value={"success": True, "status": "SUCCESS"}):
            res, body = self.post("/api/utility/payremita/", {
                "access_token": self.token, "rrr": "120000000001", "amount": "5000",
                "transaction_pin": "1234"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.balance(), Decimal("15000"))
        self.assertEqual(Transaction.objects.get(reference=body["reference"]).transaction_status,
                         Transaction.SUCCESS)

    def test_payremita_refunds_on_failure(self):
        with patch("utility.views.remita_pay",
                   return_value={"success": False, "message": "invalid rrr"}):
            res, body = self.post("/api/utility/payremita/", {
                "access_token": self.token, "rrr": "BAD", "amount": "5000", "transaction_pin": "1234"})
        self.assertEqual(res.status_code, 422)
        self.assertEqual(body.get("code"), "purchase_failed")
        self.assertTrue(body.get("refunded"))
        self.assertTrue(body.get("reference"))
        self.assertEqual(self.balance(), Decimal("20000"))   # fully refunded

    @patch("utility.views.vas_can_settle", return_value=(False, "manual-only"))
    @patch("utility.views.remita_validate")
    @patch("utility.views.remita_pay")
    def test_payremita_unsettleable_rail_is_blocked_before_debit(
            self, pay, validate, _can_settle):
        res, body = self.post("/api/utility/payremita/", {
            "access_token": self.token,
            "rrr": "120000000001",
            "amount": "5000",
            "transaction_pin": "1234",
        })

        self.assertEqual(res.status_code, 422)
        self.assertEqual(body.get("code"), "remita_unavailable")
        self.assertTrue(body.get("not_charged"))
        validate.assert_not_called()
        pay.assert_not_called()
        self.assertEqual(self.balance(), Decimal("20000"))
        self.assertFalse(Transaction.objects.filter(
            user=self.user, direction=Transaction.OUT,
        ).exists())

    def test_payremita_pending_retry_never_becomes_a_success_receipt(self):
        payload = {
            "access_token": self.token,
            "rrr": "120000000001",
            "amount": "5000",
            "transaction_pin": "1234",
            "idempotency_key": "remita-pending-retry-1",
        }
        with patch("utility.views.remita_pay", return_value={
            "success": False,
            "pending": True,
            "status": "PROCESSING",
        }) as pay:
            first, first_body = self.post("/api/utility/payremita/", payload)

        self.assertEqual(first.status_code, 200)
        self.assertTrue(first_body["pending"])
        self.assertNotIn("success", first_body)
        self.assertEqual(self.balance(), Decimal("15000"))
        pay.assert_called_once()

        # A client retry must replay the PENDING ledger row without debiting or
        # contacting Remita again, and without upgrading the receipt to success.
        with patch("utility.views.remita_pay",
                   side_effect=AssertionError("pending replay called Remita twice")) as retry_pay:
            retry, retry_body = self.post("/api/utility/payremita/", payload)

        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry_body["pending"])
        self.assertTrue(retry_body["duplicate"])
        self.assertNotIn("success", retry_body)
        self.assertEqual(retry_body["reference"], first_body["reference"])
        self.assertEqual(self.balance(), Decimal("15000"))
        retry_pay.assert_not_called()
        txn = Transaction.objects.get(reference=first_body["reference"])
        self.assertEqual(txn.transaction_status, Transaction.PENDING)

    def test_airtime_rejects_wrong_pin_without_debit(self):
        res, _ = self.post("/api/utility/buyairtime/", {
            "access_token": self.token, "amount": "1000", "network": "1",
            "phone": "08010000001", "transaction_pin": "0000",
        })
        # Wrong PIN -> rejected before any wallet movement.
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.balance(), Decimal("20000"))

    def test_money_purchases_require_a_client_idempotency_key(self):
        cases = [
            ("/api/utility/buyairtime/", {
                "access_token": self.token, "amount": "1000", "network": "1",
                "phone": "08010000001", "transaction_pin": "1234",
                "idempotency_key": None,
            }),
            ("/api/utility/buyelectricity/", {
                "access_token": self.token, "amount": "1000", "disco": "1",
                "meter": "1023542134", "meter_type": "prepaid",
                "transaction_pin": "1234", "idempotency_key": None,
            }),
            ("/api/utility/payremita/", {
                "access_token": self.token, "rrr": "120000000001", "amount": "5000",
                "transaction_pin": "1234", "idempotency_key": None,
            }),
        ]
        for path, payload in cases:
            with self.subTest(path=path):
                res, body = self.post(path, payload)
                self.assertEqual(res.status_code, 400)
                self.assertEqual(body.get("code"), "idempotency_key_required")
        self.assertEqual(self.balance(), Decimal("20000"))

    # --- data ---
    def test_data_plan_listing_and_purchase(self):
        # wema_code is what makes the plan buyable at all — the rail fulfils a bundle
        # against its own packageCode and a blank one is refused before any debit.
        DataPlan.objects.create(network="1", plan_type="1", name="1.5GB", validity="30 days",
                                plan_code="mtn-1500", price=Decimal("1200"),
                                wema_code="7001")
        _, plans = self.post("/api/utility/get_data_plans/", {"datanetwork": "1", "selectedPlanType": "1"})
        self.assertEqual(plans["data_plans"][0]["plan_code"], "mtn-1500")

        res, body = self.post("/api/utility/buydata/", {
            "access_token": self.token, "datanetwork": "1", "selectedDataPlan": "mtn-1500",
            "phone": "08010000001", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.balance(), Decimal("18800"))  # 20000 - 1200

    def test_data_retry_replays_after_plan_is_deactivated(self):
        plan = DataPlan.objects.create(
            network="1", plan_type="1", name="1.5GB", validity="30 days",
            plan_code="mtn-replay", price=Decimal("1200"), wema_code="7001",
        )
        payload = {
            "access_token": self.token, "datanetwork": "1",
            "selectedDataPlan": plan.plan_code, "phone": "08010000001",
            "transaction_pin": "1234", "idempotency_key": "data-retired-plan-1",
        }
        with patch("utility.views.vtu_purchase", return_value={
                "success": True, "status": "SUCCESS",
             }):
            first, first_body = self.post("/api/utility/buydata/", payload)
        plan.active = False
        plan.save(update_fields=["active"])
        with patch("utility.views.vtu_purchase",
                   side_effect=AssertionError("provider called on replay")) as purchase:
            retry, retry_body = self.post("/api/utility/buydata/", {
                **payload, "transaction_pin": "0000",
            })
        self.assertEqual(first.status_code, 200)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry_body["duplicate"])
        self.assertEqual(retry_body["reference"], first_body["reference"])
        purchase.assert_not_called()

    def test_cable_retry_replays_after_plan_is_deactivated(self):
        plan = CablePlan.objects.get(cable_plan_code="dstv-compact")
        payload = {
            "access_token": self.token, "cablenetwork": "2",
            "selectedcablePlan": plan.cable_plan_code, "iuc": "1234567890",
            "transaction_pin": "1234", "idempotency_key": "cable-retired-plan-1",
        }
        with patch("utility.views.vtu_verify_customer", return_value={
                "success": True, "customer_name": "ADA EZE",
             }), patch("utility.views.vtu_purchase", return_value={
                 "success": True, "status": "SUCCESS",
             }):
            first, first_body = self.post("/api/utility/buycable/", payload)
        plan.active = False
        plan.save(update_fields=["active"])
        with patch("utility.views.vtu_verify_customer",
                   side_effect=AssertionError("customer verified on replay")) as verify, \
             patch("utility.views.vtu_purchase",
                   side_effect=AssertionError("provider called on replay")) as purchase:
            retry, retry_body = self.post("/api/utility/buycable/", {
                **payload, "transaction_pin": "0000",
            })
        self.assertEqual(first.status_code, 200)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry_body["duplicate"])
        self.assertEqual(retry_body["reference"], first_body["reference"])
        verify.assert_not_called()
        purchase.assert_not_called()

    # --- electricity ---
    def test_electricity_enforces_minimum(self):
        res, _ = self.post("/api/utility/buyelectricity/", {
            "access_token": self.token, "amount": "100", "disco": "1",
            "meter": "1234567890", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 400)

    # --- customer-name lookups require auth (they return PII + hit a paid
    #     provider, like the bank/Zitch resolve endpoints) ---
    def test_validate_meter_requires_auth(self):
        res, _ = self.post("/api/utility/validate_meter/", {"disco": "1", "meter": "1234567890"})
        self.assertEqual(res.status_code, 401)
        res, body = self.post("/api/utility/validate_meter/",
                              {"access_token": self.token, "disco": "1", "meter": "1234567890"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["customer_name"])
        self.assertTrue(body["customer_address"])

    def test_electricity_purchase_returns_and_persists_the_verified_address(self):
        with patch("utility.views.vtu_verify_customer", return_value={
            "success": True, "customer_name": "ADEYEMI WILLIAM",
            "customer_address": "12 Marina Road, Lagos",
        }):
            res, body = self.post("/api/utility/buyelectricity/", {
                "access_token": self.token, "amount": "1000", "disco": "1",
                "meter": "1023542134", "meter_type": "prepaid",
                "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["customer_address"], "12 Marina Road, Lagos")
        txn = Transaction.objects.get(reference=body["reference"])
        self.assertEqual(txn.meta["customer_address"], "12 Marina Road, Lagos")
        self.assertEqual(txn.meta["channel"], "app")

    def test_electricity_retry_replays_before_calling_the_provider_again(self):
        payload = {
            "access_token": self.token, "amount": "1000", "disco": "1",
            "meter": "1023542134", "meter_type": "prepaid",
            "transaction_pin": "1234", "idempotency_key": "electricity-retry-1",
        }
        with patch("utility.views.vtu_verify_customer", return_value={
            "success": True, "customer_name": "ADEYEMI WILLIAM",
            "customer_address": "12 Marina Road, Lagos",
        }):
            first, first_body = self.post("/api/utility/buyelectricity/", payload)
        self.assertEqual(first.status_code, 200)

        with patch("utility.views.vtu_verify_customer",
                   side_effect=RuntimeError("verification provider offline")) as verify, \
             patch("utility.views.vtu_purchase",
                   side_effect=RuntimeError("purchase provider called twice")) as purchase:
            retry, retry_body = self.post("/api/utility/buyelectricity/", payload)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry_body["duplicate"])
        self.assertEqual(retry_body["reference"], first_body["reference"])
        verify.assert_not_called()
        purchase.assert_not_called()
        self.assertEqual(self.balance(), Decimal("19000"))

    def test_electricity_success_replay_preserves_the_prepaid_token(self):
        payload = {
            "access_token": self.token, "amount": "1000", "disco": "1",
            "meter": "1023542134", "meter_type": "prepaid",
            "transaction_pin": "1234", "idempotency_key": "electricity-token-1",
        }
        with patch("utility.views.vtu_verify_customer", return_value={
                "success": True, "customer_name": "ADEYEMI WILLIAM",
                "customer_address": "12 Marina Road, Lagos",
             }), patch("utility.views.vtu_purchase", return_value={
                 "success": True, "status": "SUCCESS", "token": "1234-5678-9012",
             }):
            first, first_body = self.post("/api/utility/buyelectricity/", payload)
        retry, retry_body = self.post("/api/utility/buyelectricity/", payload)

        self.assertEqual(first_body["token"], "1234-5678-9012")
        self.assertTrue(retry_body["duplicate"])
        self.assertEqual(retry_body["token"], "1234-5678-9012")
        self.assertEqual(self.balance(), Decimal("19000"))

    def test_validate_iuc_requires_auth(self):
        res, _ = self.post("/api/utility/validate_iuc/", {"cablenetwork": "2", "iuc": "1234567890"})
        self.assertEqual(res.status_code, 401)
        res, body = self.post("/api/utility/validate_iuc/",
                             {"access_token": self.token, "cablenetwork": "2", "iuc": "1234567890"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["customer_name"])


#: A DEFINITIVE provider failure, in the shape the partner-bank status check actually
#: returns one. The terminal ``status`` matters: reconcile_wema deliberately refuses to
#: refund on a result carrying neither ``pending`` nor a ``status``, because that shape
#: means the status QUERY failed rather than the purchase — and age is never evidence of
#: failure. These fixtures were previously written to the retired provider's looser
#: contract, so they described a refund the current rail would (correctly) not perform.
_DEFINITE_FAILURE = {"success": False, "pending": False, "status": "FAILED",
                     "provider_reference": "BX1", "message": "not found"}


class VtuReconciliationTests(TestCase):
    """A provider timeout must hold the purchase PENDING — never refund a
    possibly-delivered service. The reconcile job later requeries and settles.

    VAS settlement lives in ``reconcile_wema`` (it used to be its own
    ``reconcile_vtu`` command). That sweep only picks up rows older than
    ``WEMA_VAS_REQUERY_AFTER_SECONDS`` — a floor of 10s — so every test here ages its
    row past the cutoff before running the cron; otherwise the sweep skips it and the
    assertion passes without the settlement path ever executing.
    """

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000001", "ada@zitch.test", balance="20000")
        self._key_seq = 0

    def _reconcile(self, requery_result):
        """Run the VAS sweep for a fixture inserted past its age cutoff."""
        with patch("utility.management.commands.reconcile_wema.vas_requery",
                   return_value=requery_result), \
             patch("utility.management.commands.reconcile_wema.wema_provisioned_wallets",
                   return_value=[]):
            call_command("reconcile_wema", "--lookback-days=1")

    def post(self, path, payload):
        payload = dict(payload)
        if path == "/api/utility/buyairtime/" and "idempotency_key" not in payload:
            self._key_seq += 1
            payload["idempotency_key"] = f"vtu-reconcile-test-{self._key_seq}"
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def balance(self):
        return get_or_create_wallet(self.user).balance

    def _buy_airtime_timed_out(self, *, age=timedelta(minutes=1)):
        """Buy airtime where the provider call times out (pending). Returns the ref."""
        with patch("django.utils.timezone.now", return_value=timezone.now() - age), \
             patch("utility.views.vtu_purchase",
                   return_value={"success": False, "pending": True, "message": "Aggregator unreachable"}):
            res, body = self.post("/api/utility/buyairtime/", {
                "access_token": self.token, "amount": "1000", "network": "1",
                "phone": "08010000001", "transaction_pin": "1234",
            })
        return res, body

    def test_timeout_holds_pending_without_refunding(self):
        res, body = self._buy_airtime_timed_out()
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body.get("pending"))
        self.assertEqual(self.balance(), Decimal("19000"))  # money held, not refunded
        txn = Transaction.objects.get(reference=body["reference"])
        self.assertEqual(txn.transaction_status, Transaction.PENDING)
        self.assertTrue(txn.meta.get("reconcile"))

    def test_reconcile_marks_delivered_purchase_successful(self):
        _, body = self._buy_airtime_timed_out()
        self._reconcile({"success": True})
        self.assertEqual(Transaction.objects.get(reference=body["reference"]).transaction_status, Transaction.SUCCESS)
        self.assertEqual(self.balance(), Decimal("19000"))  # correctly spent

    def test_reconcile_refunds_definitively_failed_purchase(self):
        _, body = self._buy_airtime_timed_out()
        self._reconcile(_DEFINITE_FAILURE)
        self.assertEqual(Transaction.objects.get(reference=body["reference"]).transaction_status, Transaction.FAILED)
        self.assertEqual(self.balance(), Decimal("20000"))  # refunded

    def test_reconcile_leaves_still_unknown_pending(self):
        _, body = self._buy_airtime_timed_out()
        self._reconcile({"success": False, "pending": True})
        self.assertEqual(Transaction.objects.get(reference=body["reference"]).transaction_status, Transaction.PENDING)
        self.assertEqual(self.balance(), Decimal("19000"))

    def test_reconcile_settle_is_idempotent(self):
        _, body = self._buy_airtime_timed_out()
        self._reconcile(_DEFINITE_FAILURE)
        self._reconcile(_DEFINITE_FAILURE)   # a second run must not double-refund
        self.assertEqual(self.balance(), Decimal("20000"))

    def test_a_freshly_pending_purchase_does_not_page(self):
        """Minutes after a timeout, holding PENDING is the correct behaviour."""
        _, body = self._buy_airtime_timed_out()
        with patch("utility.alerts.alert") as alerted:
            self._reconcile({"success": False, "pending": True})
        self.assertFalse([c for c in alerted.call_args_list if "still PENDING" in str(c)])

    def test_a_purchase_stuck_for_hours_pages(self):
        """After hours the sweep will not resolve it on its own, and nothing else
        reports that the customer paid for a service never delivered."""
        _, body = self._buy_airtime_timed_out(age=timedelta(hours=6))
        with patch("utility.alerts.alert") as alerted:
            self._reconcile({"success": False, "pending": True})
        stuck = [c for c in alerted.call_args_list if "still PENDING" in str(c)]
        self.assertTrue(stuck, "a purchase stuck for hours must page")
        self.assertIn(body["reference"], str(stuck[0]))

    def test_crash_after_debit_leaves_a_reconcilable_row(self):
        """Worker dies mid-provider-call: the debit has committed but settle never
        runs. The committed PENDING row must still carry meta.reconcile so the
        sweep can recover it — otherwise the debit is orphaned forever (money gone,
        nothing ever settles or refunds it). Regression for the reconcile-flag gap:
        the flag is now written atomically with the debit, before the network call.
        """
        # vtu_purchase raising simulates the worker being killed during the
        # provider HTTP call — after run_provider_purchase's debit() has committed,
        # before settle_or_refund() can run.
        with patch("django.utils.timezone.now",
                   return_value=timezone.now() - timedelta(minutes=1)), \
             patch("utility.views.vtu_purchase", side_effect=RuntimeError("worker killed mid-call")):
            with self.assertRaises(RuntimeError):
                self.post("/api/utility/buyairtime/", {
                    "access_token": self.token, "amount": "1000", "network": "1",
                    "phone": "08010000001", "transaction_pin": "1234",
                })

        txn = Transaction.objects.get(user=self.user, direction=Transaction.OUT)
        self.assertEqual(txn.transaction_status, Transaction.PENDING)
        self.assertTrue(txn.meta.get("reconcile"))          # discoverable by the sweep
        self.assertEqual(self.balance(), Decimal("19000"))  # debited, awaiting recovery

        # The sweep now finds the orphan and refunds the definitively-failed purchase.
        self._reconcile(_DEFINITE_FAILURE)
        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, Transaction.FAILED)
        self.assertEqual(self.balance(), Decimal("20000"))  # money returned


class FxFailClosedTests(TestCase):
    """FX (Fincra) must fail closed in production like every other money provider
    — a mock rate settling the real ledger would book phantom liability."""

    def test_fx_mock_fails_closed_in_prod(self):
        from django.test import override_settings

        from .providers import fx_execute, fx_quote
        with override_settings(DEBUG=False, TESTING=False,
                               FINCRA={"SECRET_KEY": "", "BASE_URL": "https://x"}):
            self.assertFalse(fx_quote("NGN", "USD", "16000").get("success"))
            self.assertFalse(fx_execute("FXQ-TEST").get("success"))

    def test_fx_mock_still_works_in_dev(self):
        from django.test import override_settings

        from .providers import fx_quote
        with override_settings(DEBUG=True, FINCRA={"SECRET_KEY": "", "BASE_URL": "https://x"}):
            self.assertTrue(fx_quote("NGN", "USD", "16000").get("success"))
