"""Tests for betting wallet funding."""
import json
from decimal import Decimal

from django.test import Client, TestCase

from wallet.models import BankHistoryCheckpoint
from wallet.services import get_or_create_wallet
from wallet.tests import make_user

from utility.catalogue_fixtures import map_billers
from utility.models import WemaBiller

from .models import BettingPlatform


class BettingTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08030000001", "uche@zitch.test", balance="10000")
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0453000001"
        wallet.save(update_fields=["account_number"])
        BankHistoryCheckpoint.objects.create(wallet=wallet, account_number=wallet.account_number,
                                             opening_review_required=False)
        map_billers("bet9ja-betting")
        BettingPlatform.objects.create(code="bet9ja", name="Bet9ja", color="#0B7A3B",
                                       service_id="bet9ja-betting")
        self._key_seq = 0

    def post(self, path, payload):
        payload = dict(payload)
        if path == "/api/betting/fund/" and "idempotency_key" not in payload:
            self._key_seq += 1
            payload["idempotency_key"] = f"betting-test-{self._key_seq}"
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def balance(self):
        return get_or_create_wallet(self.user).balance

    def test_platforms_listed(self):
        res, body = self.post("/api/betting/list/", {})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["platforms"][0]["code"], "bet9ja")

    def test_fund_debits_wallet(self):
        res, body = self.post("/api/betting/fund/", {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
            "amount": "2000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["success"])
        self.assertEqual(self.balance(), Decimal("8000"))

    def test_fund_reserves_only_the_total_the_customer_approved(self):
        WemaBiller.objects.filter(service_id="bet9ja-betting").update(charge=Decimal("125.50"))
        _, listing = self.post("/api/betting/list/", {})
        self.assertEqual(listing["platforms"][0]["bank_fee"], "125.50")
        payload = {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
            "amount": "2000", "transaction_pin": "1234", "idempotency_key": "bet-fee",
        }
        path = "/api/betting/fund/"
        for quote in ({}, {"expected_total": "2100"}):
            response, body = self.post(path, {**payload, **quote})
            self.assertEqual(response.status_code, 409, response.content)
            self.assertEqual(body["current_price"], "2125.50")
            self.assertEqual(self.balance(), Decimal("10000"))
        response, body = self.post(path, {**payload, "expected_total": "2125.50"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.balance(), Decimal("7874.50"))
        WemaBiller.objects.filter(service_id="bet9ja-betting").update(charge=Decimal("200"))
        response, replay = self.post(path, {**payload, "expected_total": "2125.50"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(replay["reference"], body["reference"])
        self.assertEqual(self.balance(), Decimal("7874.50"))

    def test_fund_rejects_malformed_user_ids(self):
        for user_id in (123456, ["123456"], "9" * 41):
            with self.subTest(user_id=user_id):
                response, _ = self.post("/api/betting/fund/", {
                    "access_token": self.token, "platform": "bet9ja", "user_id": user_id,
                    "amount": "2000", "transaction_pin": "1234",
                })
                self.assertEqual(response.status_code, 400)

    def test_fund_rejects_wrong_pin(self):
        res, _ = self.post("/api/betting/fund/", {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
            "amount": "2000", "transaction_pin": "0000",
        })
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.balance(), Decimal("10000"))

    def test_fund_rejects_insufficient(self):
        # Within the tier-1 cap (₦50k) but above the ₦10k balance -> insufficient.
        res, _ = self.post("/api/betting/fund/", {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
            "amount": "20000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 402)
        self.assertEqual(self.balance(), Decimal("10000"))

    def test_fund_rejects_over_tier_limit(self):
        # Funding above the KYC tier cap (₦50k for tier 1) is refused by the
        # tier/AML gate before any debit — the same control as the transfer flow.
        res, body = self.post("/api/betting/fund/", {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
            "amount": "60000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 403)
        self.assertEqual(body.get("code"), "limit_exceeded")
        self.assertEqual(self.balance(), Decimal("10000"))

    def test_fund_rejects_short_user_id(self):
        res, _ = self.post("/api/betting/fund/", {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ab",
            "amount": "2000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 400)

    def test_fund_unknown_platform(self):
        res, _ = self.post("/api/betting/fund/", {
            "access_token": self.token, "platform": "nope", "user_id": "ZB12345",
            "amount": "2000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 404)

    def test_fund_idempotent(self):
        payload = {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
            "amount": "2000", "transaction_pin": "1234", "idempotency_key": "bet-key-1",
        }
        res1, _ = self.post("/api/betting/fund/", payload)
        res2, body2 = self.post("/api/betting/fund/", payload)
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(body2.get("duplicate"))
        # Debited exactly once despite the retry.
        self.assertEqual(self.balance(), Decimal("8000"))

    def test_fund_requires_a_client_idempotency_key(self):
        res, body = self.post("/api/betting/fund/", {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
            "amount": "2000", "transaction_pin": "1234", "idempotency_key": None,
        })
        self.assertEqual(res.status_code, 400)
        self.assertEqual(body.get("code"), "idempotency_key_required")
        self.assertEqual(self.balance(), Decimal("10000"))

    def test_retry_replays_after_platform_is_deactivated(self):
        payload = {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
            "amount": "2000", "transaction_pin": "1234",
            "idempotency_key": "betting-retired-platform-1",
        }
        first, first_body = self.post("/api/betting/fund/", payload)
        BettingPlatform.objects.filter(code="bet9ja").update(active=False)
        retry, retry_body = self.post("/api/betting/fund/", {
            **payload, "transaction_pin": "0000",
        })
        self.assertEqual(first.status_code, 200)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry_body["duplicate"])
        self.assertEqual(retry_body["reference"], first_body["reference"])
        self.assertEqual(self.balance(), Decimal("8000"))

    def test_vtpass_rail_refuses_betting_before_any_debit(self):
        from unittest.mock import patch

        from wallet.models import Transaction

        payload = {"access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
                   "amount": "2000", "transaction_pin": "1234", "idempotency_key": "bet-vtpass-1"}
        with patch("utility.vtpass.selected", return_value=True), \
             patch("utility.vtpass.ready", return_value=True), \
             patch("utility.vtpass.mode", return_value="sandbox"):
            listing, listing_body = self.post("/api/betting/list/", {})
            res, body = self.post("/api/betting/fund/", payload)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing_body["platforms"], [])
        self.assertEqual(res.status_code, 503)
        self.assertEqual(body.get("code"), "product_unavailable")
        self.assertEqual(self.balance(), Decimal("10000"))
        self.assertFalse(Transaction.objects.filter(user=self.user, service__startswith="Betting").exists())

    def test_vtpass_rail_still_replays_an_earlier_funding(self):
        from unittest.mock import patch

        payload = {"access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
                   "amount": "2000", "transaction_pin": "1234", "idempotency_key": "bet-vtpass-2"}
        first, first_body = self.post("/api/betting/fund/", payload)
        with patch("utility.vtpass.selected", return_value=True):
            retry, retry_body = self.post("/api/betting/fund/", payload)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry_body["duplicate"])
        self.assertEqual(retry_body["reference"], first_body["reference"])

    def test_a_platform_the_bank_cannot_fund_is_hidden_and_refused_before_any_debit(self):
        from wallet.models import Transaction

        BettingPlatform.objects.create(code="sportybet", name="SportyBet", color="#E41827",
                                       service_id="sportybet-betting")
        _, listing = self.post("/api/betting/list/", {})
        self.assertEqual([p["code"] for p in listing["platforms"]], ["bet9ja"])
        res, body = self.post("/api/betting/fund/", {
            "access_token": self.token, "platform": "sportybet", "user_id": "ZB12345",
            "amount": "2000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 503)
        self.assertEqual(body.get("code"), "product_unavailable")
        self.assertEqual(self.balance(), Decimal("10000"))
        self.assertFalse(Transaction.objects.filter(user=self.user, service__startswith="Betting").exists())

    def test_a_seeded_bare_service_id_still_reaches_the_bank(self):
        # seed_plans used to store the bare code; the bank needs "<code>-betting".
        BettingPlatform.objects.filter(code="bet9ja").update(service_id="bet9ja")
        _, listing = self.post("/api/betting/list/", {})
        self.assertEqual([p["code"] for p in listing["platforms"]], ["bet9ja"])
        res, body = self.post("/api/betting/fund/", {
            "access_token": self.token, "platform": "bet9ja", "user_id": "ZB12345",
            "amount": "2000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 200, body)
        self.assertEqual(self.balance(), Decimal("8000"))
