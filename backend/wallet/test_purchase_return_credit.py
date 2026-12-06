"""A bank credit returning a bill or VAS debit is held, not paid out as funding.

Bills and partner-bank airtime/data are paid from the customer's own bank
account. When one fails, the ledger refunds it (settle_or_refund) and the bank
may return the same debit as a credit on the statement. The statement sweep
recognised returned *payouts* but not purchases, so it credited that row as a
new deposit: the same refund twice.
"""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from wallet.models import BillFundingBinding, Transaction, Wallet
from wallet.services import apply_wema_credit, refund
from wallet.tests import make_user

BILL_REF = "ZTCH0A1B2C3D4E5F"


def _row(ref, amount, narration):
    return {"referenceId": ref, "tranId": ref, "rrn": ref, "amount": str(amount),
            "balance": "1", "creditType": "Credit", "status": "Successful",
            "narration": narration, "date": "2026-12-06T00:00:00"}


class PurchaseReturnCreditTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08011119001", "bill-return@example.test", balance="500")
        Wallet.objects.filter(user=self.user).update(account_number="0123456781")
        self.wallet = Wallet.objects.get(user=self.user)

    def failed_bill(self, *, bound=True):
        """A ₦1,000 electricity bill the ledger already refunded."""
        txn = Transaction.objects.create(
            user=self.user, service="Electricity — Ikeja", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference=BILL_REF, meta={"provider_purchase": True, "vas_rail": "wema", "reconcile": True})
        Wallet.objects.filter(pk=self.wallet.pk).update(balance=Decimal("500") - Decimal("1000") + Decimal("1000"))
        if bound:
            BillFundingBinding.objects.create(transaction=txn, source_account="0123456781")
        self.assertTrue(refund(txn))
        return txn

    def balance(self):
        self.wallet.refresh_from_db()
        return self.wallet.balance

    def test_the_banks_return_of_a_refunded_bill_is_not_credited_again(self):
        self.failed_bill()
        before = self.balance()
        with patch("utility.alerts.alert") as page:
            self.assertIsNone(apply_wema_credit(self.wallet, _row("WEMA-RET-1", 1000, f"Reversal of {BILL_REF}")))
            self.assertIsNone(apply_wema_credit(self.wallet, _row("WEMA-RET-1", 1000, f"Reversal of {BILL_REF}")))
        self.assertEqual(self.balance(), before)
        page.assert_called_once()
        self.assertFalse(Transaction.objects.filter(
            user=self.user, direction=Transaction.IN, transaction_status=Transaction.SUCCESS,
            amount=Decimal("1000")).exists())

    def test_a_return_without_the_word_reversal_is_held_too(self):
        self.failed_bill()
        before = self.balance()
        with patch("utility.alerts.alert"):
            self.assertIsNone(apply_wema_credit(self.wallet, _row("WEMA-RET-2", 1000, f"PAYBILL REFUND {BILL_REF}")))
        self.assertEqual(self.balance(), before)

    def test_an_unbound_vas_purchase_is_recognised_by_its_service(self):
        self.failed_bill(bound=False)
        before = self.balance()
        with patch("utility.alerts.alert"):
            self.assertIsNone(apply_wema_credit(self.wallet, _row("WEMA-RET-3", 1000, f"refund {BILL_REF}")))
        self.assertEqual(self.balance(), before)

    def test_an_ordinary_deposit_is_still_credited(self):
        self.failed_bill()
        before = self.balance()
        apply_wema_credit(self.wallet, _row("WEMA-DEP-1", 2000, "transfer from a friend"))
        self.assertEqual(self.balance(), before + Decimal("2000"))

    def test_quoting_another_customers_purchase_is_ordinary_funding(self):
        other, _ = make_user("08011119002", "bill-return-other@example.test")
        Wallet.objects.filter(user=other).update(account_number="0123456782")
        other_wallet = Wallet.objects.get(user=other)
        self.failed_bill()
        apply_wema_credit(other_wallet, _row("WEMA-DEP-2", 1000, f"for {BILL_REF}"))
        other_wallet.refresh_from_db()
        self.assertEqual(other_wallet.balance, Decimal("1000"))
