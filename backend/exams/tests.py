"""Tests for exam PIN purchase."""
import json
from decimal import Decimal
from unittest.mock import patch

from django.test import Client, TestCase

from wallet.models import Transaction
from wallet.services import get_or_create_wallet, settle_or_refund
from wallet.tests import make_user

from .models import ExamProduct


class ExamTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08040000001", "bola@zitch.test", balance="10000")
        ExamProduct.objects.create(code="waec", name="WAEC", description="Result Checker PIN",
                                   price=Decimal("3500"), service_id="waec-registration")
        # Most tests exercise the purchase flow on a rail that can sell exam PINs.
        # The bank rail has no exam route; the tests at the bottom cover that.
        self.routable = patch("exams.views.vas_routable", return_value=True)
        self.routable.start()
        self.addCleanup(patch.stopall)

    def post(self, path, payload):
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def balance(self):
        return get_or_create_wallet(self.user).balance

    def test_history_recovers_late_pins_only_for_owner_on_explicit_request(self):
        txn = Transaction.objects.create(
            user=self.user, service="Exam PIN - WAEC x2", amount=Decimal("7000"),
            direction=Transaction.OUT, reference="EXAM-LATE", transaction_status=Transaction.PENDING,
            meta={"exam": "waec", "quantity": 2, "profile_id": "1234567890"})
        payload = {"access_token": self.token, "reference": txn.reference, "include_exam_pins": True}
        url = "/api/transaction/status/"
        self.assertNotIn("pins", self.post(url, payload)[1]["transaction"])
        codes = ["Serial 100 · PIN ABC", "Serial 101 · PIN DEF"]
        settle_or_refund(txn, {"success": True, "pins": codes})
        res, data = self.post(url, payload)
        self.assertEqual(res["Cache-Control"], "no-store")
        self.assertEqual(data["transaction"]["pins"], codes)
        self.assertNotIn("profile_id", data["transaction"])
        for flag in (False, "true"):
            self.assertNotIn("pins", self.post(url, {**payload, "include_exam_pins": flag})[1]["transaction"])
        _, bulk = self.post("/api/user-transaction-history/", {"access_token": self.token})
        self.assertNotIn("pins", bulk["all_site_transactions"][0])
        _, other = make_user("08040000002", "other@zitch.test")
        self.assertEqual(self.post(url, {**payload, "access_token": other})[0].status_code, 404)

    def test_only_settled_outgoing_exam_products_can_reveal_codes(self):
        for index, (service, direction, status, held) in enumerate([
            ("Exam PIN · WAEC x1", Transaction.OUT, Transaction.SUCCESS, True),
            ("Exam PIN · WAEC x1", Transaction.OUT, Transaction.FAILED, False),
            ("Exam PIN · WAEC x1", Transaction.IN, Transaction.SUCCESS, False),
            ("Airtime", Transaction.OUT, Transaction.SUCCESS, False),
        ]):
            txn = Transaction.objects.create(
                user=self.user, service=service, amount=Decimal("3500"), direction=direction,
                reference=f"EXAM-HIDDEN-{index}", transaction_status=status,
                meta={"Pin": "private-code", "wema_reversal_quarantine": {"active": held}})
            _, data = self.post("/api/transaction/status/", {
                "access_token": self.token, "reference": txn.reference, "include_exam_pins": True})
            self.assertNotIn("pins", data["transaction"])

    def test_list_exams(self):
        res, body = self.post("/api/exams/list/", {})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["exams"][0]["code"], "waec")
        self.assertEqual(body["exams"][0]["price"], "3500.00")

    def test_unmapped_exam_is_refused_without_debit(self):
        res, body = self.post("/api/exams/buy/", {
            "access_token": self.token, "exam": "waec", "quantity": 2,
            "phone": "08040000001", "transaction_pin": "1234",
            "idempotency_key": "exam-unmapped-1",
        })
        # If the route disappears between the check and the purchase, the
        # provider contract still refuses the unmapped service and the debit is
        # refunded by run_provider_purchase.
        self.assertEqual(res.status_code, 422)
        self.assertEqual(body.get("code"), "purchase_failed")
        self.assertTrue(body.get("refunded"))
        self.assertTrue(body.get("reference"))
        self.assertFalse(body.get("success"))
        self.assertEqual(self.balance(), Decimal("10000"))

    def test_buy_rejects_wrong_pin(self):
        res, _ = self.post("/api/exams/buy/", {
            "access_token": self.token, "exam": "waec", "quantity": 1,
            "phone": "08040000001", "transaction_pin": "0000",
            "idempotency_key": "exam-wrong-pin-1",
        })
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.balance(), Decimal("10000"))

    def test_buy_rejects_insufficient(self):
        res, _ = self.post("/api/exams/buy/", {
            "access_token": self.token, "exam": "waec", "quantity": 3,
            "phone": "08040000001", "transaction_pin": "1234",
            "idempotency_key": "exam-insufficient-1",
        })
        self.assertEqual(res.status_code, 402)  # 3*3500 > 10000
        self.assertEqual(self.balance(), Decimal("10000"))

    def test_buy_unknown_exam(self):
        res, _ = self.post("/api/exams/buy/", {
            "access_token": self.token, "exam": "nope", "quantity": 1,
            "phone": "08040000001", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 404)

    def test_buy_requires_a_client_idempotency_key(self):
        res, body = self.post("/api/exams/buy/", {
            "access_token": self.token, "exam": "waec", "quantity": 1,
            "phone": "08040000001", "transaction_pin": "1234",
        })

        self.assertEqual(res.status_code, 400)
        self.assertEqual(body.get("code"), "idempotency_key_required")
        self.assertEqual(self.balance(), Decimal("10000"))

    def test_refused_exam_retry_does_not_charge_twice(self):
        payload = {
            "access_token": self.token, "exam": "waec", "quantity": 1,
            "phone": "08040000001", "transaction_pin": "1234", "idempotency_key": "exam-key-1",
        }
        res1, _ = self.post("/api/exams/buy/", payload)
        res2, body2 = self.post("/api/exams/buy/", payload)
        self.assertEqual(res1.status_code, 422)
        self.assertEqual(res2.status_code, 422)
        self.assertEqual(body2.get("code"), "previous_attempt_failed")
        self.assertEqual(self.balance(), Decimal("10000"))

    def test_success_replay_preserves_purchased_pins(self):
        payload = {
            "access_token": self.token, "exam": "waec", "quantity": 1,
            "phone": "08040000001", "transaction_pin": "1234",
            "idempotency_key": "exam-pin-replay-1",
        }
        with patch("exams.views.vtu_purchase", return_value={
                "success": True, "status": "SUCCESS", "pins": ["PIN-123456"],
             }):
            first, first_body = self.post("/api/exams/buy/", payload)
        # Replay must happen before mutable authorization state. The original
        # purchase already owns this key, so a later wrong PIN cannot hide its
        # result, increment lockout counters, or make the client discard the key.
        retry, retry_body = self.post("/api/exams/buy/", {
            **payload,
            "transaction_pin": "0000",
        })

        self.assertEqual(first_body["pins"], ["PIN-123456"])
        self.assertTrue(retry_body["duplicate"])
        self.assertEqual(retry_body["pins"], ["PIN-123456"])
        self.assertEqual(self.balance(), Decimal("6500"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.pin_failed_attempts, 0)

    def test_success_replays_after_product_is_deactivated(self):
        payload = {
            "access_token": self.token, "exam": "waec", "quantity": 1,
            "phone": "08040000001", "transaction_pin": "1234",
            "idempotency_key": "exam-retired-product-1",
        }
        with patch("exams.views.vtu_purchase", return_value={
                "success": True, "status": "SUCCESS", "pins": ["PIN-REPLAY"],
             }):
            first, first_body = self.post("/api/exams/buy/", payload)
        ExamProduct.objects.filter(code="waec").update(active=False)
        retry, retry_body = self.post("/api/exams/buy/", {
            **payload, "transaction_pin": "0000",
        })
        self.assertEqual(first.status_code, 200)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry_body["duplicate"])
        self.assertEqual(retry_body["pins"], first_body["pins"])
        self.assertEqual(self.balance(), Decimal("6500"))

    def test_bank_rail_does_not_list_exams_it_cannot_sell(self):
        self.routable.stop()
        _, body = self.post("/api/exams/list/", {})
        self.assertEqual(body["exams"], [])
        with patch("utility.vtpass.selected", return_value=True):
            _, body = self.post("/api/exams/list/", {})
        self.assertEqual([e["code"] for e in body["exams"]], ["waec"])

    def test_bank_rail_refuses_an_exam_before_any_debit(self):
        self.routable.stop()
        res, body = self.post("/api/exams/buy/", {
            "access_token": self.token, "exam": "waec", "quantity": 1,
            "phone": "08040000001", "transaction_pin": "1234",
            "idempotency_key": "exam-bank-rail-1",
        })
        self.assertEqual(res.status_code, 503)
        self.assertEqual(body.get("code"), "product_unavailable")
        self.assertFalse(body.get("product_available"))
        self.assertEqual(self.balance(), Decimal("10000"))
        self.assertFalse(Transaction.objects.filter(user=self.user, service__startswith="Exam").exists())
        self.user.refresh_from_db()
        self.assertEqual(self.user.pin_failed_attempts, 0)

    def test_an_earlier_purchase_still_replays_once_the_rail_cannot_sell(self):
        payload = {
            "access_token": self.token, "exam": "waec", "quantity": 1,
            "phone": "08040000001", "transaction_pin": "1234",
            "idempotency_key": "exam-bank-rail-replay-1",
        }
        with patch("exams.views.vtu_purchase", return_value={
                "success": True, "status": "SUCCESS", "pins": ["PIN-KEPT"]}):
            self.post("/api/exams/buy/", payload)
        self.routable.stop()
        retry, retry_body = self.post("/api/exams/buy/", payload)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry_body["duplicate"])
        self.assertEqual(retry_body["pins"], ["PIN-KEPT"])


class VerifyExamRateLimitTests(TestCase):
    """The JAMB Profile ID lookup returns a candidate's name, so it must not be an
    unlimited enumeration oracle (as validate_meter and verify_betting are not)."""

    def test_lookup_is_rate_limited(self):
        from django.core.cache import cache
        from django.test import override_settings

        cache.clear()
        _, token = make_user("08040000009", "rl@zitch.test", balance="0")
        ExamProduct.objects.create(code="jamb", name="JAMB", description="UTME",
                                   price=Decimal("6200"), service_id="jamb")
        client = Client()
        body = {"access_token": token, "exam": "jamb", "profile_id": "1234567890"}
        with override_settings(RATELIMIT_ENABLE=True), \
                patch("exams.views.vtu_verify_customer", return_value={"success": True, "customer_name": "X"}):
            codes = [client.post("/api/exams/verify/", data=json.dumps(body),
                                 content_type="application/json").status_code for _ in range(21)]
        self.assertEqual(codes[:20], [200] * 20)
        self.assertEqual(codes[20], 429)
