"""Tests for the enterprise-hardening controls: ledger<->balance reconciliation
(integrity_check) and the fraud velocity guard (common.http.check_velocity)."""
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings

from common.http import check_velocity
from wallet.models import Transaction, Wallet
from wallet.services import credit, debit, refund, settle_or_refund
from wallet.tests import make_user


class IntegrityCheckTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08031110001", "ic@zitch.app", balance="5000")

    def _run(self):
        out, err = StringIO(), StringIO()
        call_command("integrity_check", stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_clean_ledger_reconciles(self):
        # Seed credit (5000) + a normal debit and credit keep ledger == balance.
        debit(self.user, Decimal("1200"), "Airtime — MTN")
        credit(self.user, Decimal("300"), "Wallet top-up")
        out, err = self._run()
        self.assertIn("0 mismatch(es)", out)
        self.assertEqual(err, "")

    def test_detects_balance_drift(self):
        # Corrupt the stored balance without a ledger row — must be flagged.
        Wallet.objects.filter(user=self.user).update(balance=Decimal("9999.99"))
        out, err = self._run()
        self.assertIn("1 mismatch(es)", out)
        self.assertIn("MISMATCH", err)

    def test_failed_debit_refund_still_reconciles(self):
        txn = debit(self.user, Decimal("1000"), "Transfer to ADA")
        refund(txn)  # money returned, row FAILED — excluded from the OUT sum
        out, _ = self._run()
        self.assertIn("0 mismatch(es)", out)

    def test_duplicate_refund_credits_the_wallet_only_once(self):
        txn = debit(self.user, Decimal("1000"), "Transfer to ADA")
        self.assertTrue(refund(txn))
        self.assertFalse(refund(txn))
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000"))

    def test_stale_failure_cannot_refund_a_transaction_already_settled(self):
        txn = debit(self.user, Decimal("1000"), "Transfer to ADA")
        self.assertEqual(settle_or_refund(txn, {"success": True}), "success")
        self.assertFalse(refund(txn))
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("4000"))


class VelocityGuardTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08031110002", "vg@zitch.app", balance="100000")

    @override_settings(VELOCITY_MAX_OUT_10MIN=3)
    def test_blocks_at_cap(self):
        for _ in range(3):
            debit(self.user, Decimal("100"), "Airtime — MTN")
        resp = check_velocity(self.user)
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, 429)

    @override_settings(VELOCITY_MAX_OUT_10MIN=3)
    def test_allows_under_cap(self):
        debit(self.user, Decimal("100"), "Airtime — MTN")
        self.assertIsNone(check_velocity(self.user))

    @override_settings(VELOCITY_MAX_OUT_10MIN=1)
    def test_internal_adjustment_does_not_trip_customer_velocity(self):
        Transaction.objects.create(
            user=self.user,
            amount=Decimal("100"),
            direction=Transaction.OUT,
            transaction_status=Transaction.SUCCESS,
            reference="INTERNAL-REVERSAL-1",
            service="Duplicate payout-refund correction",
            meta={"internal_movement": True, "reversal_resolution": True},
        )
        self.assertIsNone(check_velocity(self.user))

    @override_settings(VELOCITY_MAX_OUT_10MIN=2)
    def test_a_transfer_fee_row_is_not_a_second_outgoing_payment(self):
        # One transfer to another bank = the transfer row + its fee row.
        debit(self.user, Decimal("1000"), "Transfer to JOHN DOE")
        debit(self.user, Decimal("76.88"), "Transfer fee",
              meta={"transfer_fee_for": "ZTCHX1"}, enforce_limits=False)
        self.assertIsNone(check_velocity(self.user))
        debit(self.user, Decimal("1000"), "Transfer to JOHN DOE")
        self.assertIsNotNone(check_velocity(self.user))

    @override_settings(VELOCITY_MAX_OUT_10MIN=0)
    def test_disabled_when_zero(self):
        for _ in range(5):
            debit(self.user, Decimal("100"), "Airtime — MTN")
        self.assertIsNone(check_velocity(self.user))
