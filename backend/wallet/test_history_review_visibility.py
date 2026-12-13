"""Both channels must show existing opening-balance holds before payment entry."""
import json
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from wallet.models import BankHistoryCheckpoint, Transaction, Wallet
from wallet.services import (
    BANK_HISTORY_REVIEW_MESSAGE, LimitExceeded, bank_spend_error,
    credit, customer_funding_account, debit, wallet_balance_payload,
    wallet_expected_balance,
)
from wallet.tests import make_user


@override_settings(BANK_ACCOUNT_PROVIDER="partnership", WEMA_PARTNERSHIP_MODE="active",
                   WEMA_BILLER_MODE="active")
@patch("utility.wema.wema_live", return_value=True)
class BankHistoryReviewVisibilityTests(TestCase):
    def setUp(self):
        self.user, self.token = make_user(
            "08099990216", "history-review@example.test", balance="1000", tier=3)
        self.wallet = Wallet.objects.get(user=self.user)
        self.wallet.account_number = "0459999216"
        self.wallet.account_name = "Ada Eze"
        self.wallet.bank_name = "Wema Bank"
        self.wallet.bank_tier = 3
        self.wallet.pnd_lifted = True
        self.wallet.save()

    def assert_held_payload(self):
        funding = customer_funding_account(self.user)
        self.assertEqual(funding["account_setup_state"], "bank_history_review")
        self.assertEqual(funding["account_number"], self.wallet.account_number)
        self.assertTrue(funding["has_account"])
        self.assertTrue(funding["available"])
        for field in ("spending_available", "transfers_available", "bill_payments_available"):
            self.assertFalse(funding[field])
        self.assertEqual(funding["migration_message"], BANK_HISTORY_REVIEW_MESSAGE)
        balances = wallet_balance_payload(self.user)
        self.assertEqual(balances["balance"], Decimal("1000"))
        self.assertEqual(balances["available_balance"], Decimal("0"))
        self.assertEqual(balances["historical_balance"], Decimal("1000"))

    def test_missing_checkpoint_is_shown_as_review_without_creating_evidence(self, _live):
        self.assert_held_payload()
        self.assertFalse(BankHistoryCheckpoint.objects.exists())
        self.assertEqual(wallet_expected_balance(self.user.pk), Decimal("1000"))

    def test_existing_review_keeps_funding_but_hides_spendability(self, _live):
        checkpoint = BankHistoryCheckpoint.objects.create(
            wallet=self.wallet, account_number=self.wallet.account_number)
        self.assert_held_payload()
        checkpoint.refresh_from_db()
        self.assertTrue(checkpoint.opening_review_required)
        for path in ("/api/wallet/account/", "/api/wallet_balance/"):
            with self.subTest(path=path):
                response = self.client.post(path, json.dumps({"access_token": self.token}),
                                            content_type="application/json")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["account_setup_state"], "bank_history_review")
                self.assertEqual(response.json()["account_number"], self.wallet.account_number)
                self.assertFalse(response.json()["transfers_available"])

    def test_receipts_remain_visible_and_debits_remain_blocked(self, _live):
        BankHistoryCheckpoint.objects.create(
            wallet=self.wallet, account_number=self.wallet.account_number)
        credit(self.user, Decimal("50"), "Incoming bank credit")
        balances = wallet_balance_payload(self.user)
        self.assertEqual(balances["balance"], Decimal("1050"))
        self.assertEqual(balances["available_balance"], Decimal("0"))
        self.assertEqual(balances["historical_balance"], Decimal("1050"))
        self.assertIn("needs review", bank_spend_error(self.user, Decimal("1")))
        for service in ("Transfer to Ada", "Airtime — MTN"):
            with self.subTest(service=service), self.assertRaises(LimitExceeded):
                debit(self.user, Decimal("1"), service)
        self.assertFalse(Transaction.objects.filter(user=self.user, direction=Transaction.OUT).exists())
        self.assertEqual(wallet_expected_balance(self.user.pk), Decimal("1050"))

    def test_receipt_alerts_explain_bank_review_without_vas_bill_labels(self, _live):
        from wallet.alerts import _describe, _sms_alert, _whatsapp_template_summary

        BankHistoryCheckpoint.objects.create(
            wallet=self.wallet, account_number=self.wallet.account_number)
        receipt = credit(self.user, Decimal("50"), "Incoming bank credit")
        _subject, body = _describe(receipt)
        for text in (body, _whatsapp_template_summary(receipt, reversal=False)):
            self.assertIn("Total NGN wallet balance: ₦1,050.00", text)
            self.assertIn("Available balance: ₦0.00", text)
            self.assertIn("Funds under review: ₦1,050.00", text)
            self.assertNotIn("for bills", text)
        sms = _sms_alert(receipt)
        self.assertIn("Avail :NGN 0.00", sms)
        self.assertNotIn("Avail bills", sms)
        self.assertLessEqual(len(sms), 160)

    def test_certified_current_account_ignores_old_account_review(self, _live):
        BankHistoryCheckpoint.objects.create(
            wallet=self.wallet, account_number="0459999999")
        BankHistoryCheckpoint.objects.create(
            wallet=self.wallet, account_number=self.wallet.account_number,
            opening_review_required=False)
        funding = customer_funding_account(self.user)
        self.assertTrue(funding["spending_available"])
        self.assertTrue(funding["transfers_available"])
        self.assertTrue(funding["bill_payments_available"])
        self.assertEqual(funding["account_setup_state"], "ready")
        self.assertEqual(wallet_balance_payload(self.user)["available_balance"], Decimal("1000"))


    def test_missing_account_keeps_normal_onboarding(self, _live):
        self.wallet.account_number = ""
        self.wallet.save(update_fields=["account_number"])
        funding = customer_funding_account(self.user)
        self.assertNotIn("account_setup_state", funding)
        self.assertFalse(funding["has_account"])

    def test_no_bank_or_demo_balance_is_not_live_money(self, _live):
        for number, bank in (("", ""), ("0459999216", "Wema Bank (demo)")):
            with self.subTest(bank=bank):
                self.wallet.account_number = number
                self.wallet.bank_name = bank
                self.wallet.save(update_fields=["account_number", "bank_name"])
                funding = customer_funding_account(self.user)
                for key in ("has_account", "can_fund", "spending_available",
                            "transfers_available", "bill_payments_available"):
                    self.assertFalse(funding[key], key)
                balances = wallet_balance_payload(self.user)
                self.assertEqual(balances["available_balance"], 0)
                self.assertEqual(balances["historical_balance"], 0)
                self.assertEqual(balances["balance"], 0)
                with self.assertRaises(LimitExceeded):
                    debit(self.user, Decimal("5"), "Transfer")
                with self.assertRaises(LimitExceeded):
                    debit(self.user, Decimal("5"), "Airtime")
                self.assertEqual(wallet_expected_balance(self.user.pk), Decimal("1000"))

    def test_whatsapp_separates_unverified_money_from_spendable_balance(self, _live):
        from whatsapp import router

        Wallet.objects.filter(user=self.user).update(account_number="")
        with patch("wallet.deposit_sync.refresh_deposits_briefly"), patch.object(router, "reply") as reply:
            router._do_balance(self.user, "test")
        message = reply.call_args.args[1]
        self.assertIn("₦0.00", message)
        self.assertNotIn("1,000", message)
        self.assertIn("cannot be spent", message)

    def test_locked_fx_move_cannot_spend_a_test_balance(self, _live):
        from wallet.forex import _move, all_balances, FxError

        Wallet.objects.filter(user=self.user).update(account_number="")
        self.assertEqual(all_balances(self.user)["NGN"], 0)
        with self.assertRaises(FxError):
            _move(self.user, "NGN", Decimal("-10"))
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("1000"))

    def test_old_app_wallet_field_does_not_advertise_unbacked_funds(self, _live):
        Wallet.objects.filter(user=self.user).update(account_number="")
        response = self.client.post("/api/wallet_balance/", json.dumps({"access_token": self.token}),
                                    content_type="application/json").json()
        self.assertEqual(Decimal(response["wallet"]), 0)
        self.assertEqual(Decimal(response["available_balance"]), 0)
        self.assertEqual(Decimal(response["balance"]), 0)

    def test_isolated_simulation_does_not_manufacture_bank_review(self, live):
        live.return_value = False
        self.assertEqual(customer_funding_account(self.user)["account_setup_state"], "ready")
        self.assertEqual(wallet_balance_payload(self.user)["available_balance"], Decimal("1000"))
