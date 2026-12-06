"""A bank return of a failed bill/VAS debit that does not quote the purchase.

Bills and partner-bank airtime/data are paid from the customer's own Wema
account (the bank asks us to authorize each debit). When one fails, the ledger
refunds it once (settle_or_refund) and the bank may also return the money to the
account. #831 held returns that QUOTE the purchase reference; a return whose
narration names neither the purchase nor a reversal was still credited as a new
deposit, so the customer was refunded twice. Both the real-time notification
callback and the statement sweep reach apply_wema_credit, so both are covered.
"""
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from wallet.models import BankHistoryCheckpoint, ReversalEvidence, Transaction, Wallet
from wallet.reconciliation import reconcile_account_history
from wallet.services import (
    PURCHASE_RETURN_META_KEY, apply_wema_credit, refund, unmatched_reversal_evidence,
)
from wallet.test_wema_callbacks import TOKEN, WEMA_CB
from wallet.tests import make_user


def _row(ref, amount, narration="PAYBILL ELECTRICITY IKEJA"):
    return {"referenceId": ref, "tranId": ref, "rrn": ref, "amount": str(amount),
            "balance": "1", "creditType": "Credit", "status": "Successful",
            "narration": narration, "date": timezone.now().isoformat()}


@override_settings(WEMA=WEMA_CB)
class UnreferencedPurchaseReturnTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08011119101", "bill-return-unref@example.test", balance="500")
        Wallet.objects.filter(user=self.user).update(
            account_number="0451119101", account_reference="WEMA-WALLET-unref",
            bank_name="Wema Bank")
        self.wallet = Wallet.objects.get(user=self.user)

    # -- fixtures ----------------------------------------------------------
    def purchase(self, *, reference="ZTCH0F0E0D0C0B0A", amount="1000", authorized=True,
                 status_after="refunded", service="Electricity — Ikeja"):
        """A purchase the bank debited from the customer's account (it asked us)."""
        meta = {"provider_purchase": True, "vas_rail": "wema", "reconcile": True}
        if authorized:
            meta["wema_auth"] = {"at": timezone.now().isoformat(), "count": 1}
        txn = Transaction.objects.create(
            user=self.user, service=service, amount=Decimal(amount),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference=reference, meta=meta)
        if status_after == "refunded":
            self.assertTrue(refund(txn))
        elif status_after == "success":
            Transaction.objects.filter(pk=txn.pk).update(transaction_status=Transaction.SUCCESS)
        txn.refresh_from_db()
        return txn

    def balance(self):
        self.wallet.refresh_from_db()
        return self.wallet.balance

    def notify(self, rows):
        with patch("utility.wema.get_transactions",
                   return_value={"success": True, "complete": True, "transactions": rows}):
            response = self.client.post(
                f"/webhooks/wema/notification/{TOKEN}",
                data=json.dumps({"accountNumber": self.wallet.account_number,
                                 "transactionType": "Credit"}),
                content_type="application/json")
        self.assertEqual(response.status_code, 200)

    def sweep(self, rows):
        today = timezone.localdate()
        BankHistoryCheckpoint.objects.update_or_create(
            wallet=self.wallet, account_number=self.wallet.account_number,
            defaults={"opening_review_required": False,
                      "covered_through": today - timedelta(days=1)})
        with patch("utility.wema.get_transactions",
                   return_value={"success": True, "complete": True, "transactions": rows}):
            return reconcile_account_history(self.wallet, today=today)

    def held_cases(self):
        return ReversalEvidence.objects.filter(user=self.user, payout__isnull=True)

    # -- the real-time notification callback ---------------------------------
    def test_callback_holds_an_unreferenced_return_of_a_refunded_bill_once(self):
        bill = self.purchase()
        before = self.balance()
        with patch("utility.alerts.alert") as page:
            self.notify([_row("WEMA-RET-U1", 1000)])
            self.notify([_row("WEMA-RET-U1", 1000)])  # the bank notifies again
        self.assertEqual(self.balance(), before)
        page.assert_called_once()
        case = self.held_cases().get()
        self.assertEqual(case.state, ReversalEvidence.ACTIVE)
        self.assertIn(case, list(unmatched_reversal_evidence()))
        self.assertEqual(case.amount, Decimal("1000"))
        self.assertEqual(case.ledger_transaction.meta["wema_reversal_evidence"]["purchase_reference"],
                         bill.reference)
        bill.refresh_from_db()
        self.assertEqual(bill.meta[PURCHASE_RETURN_META_KEY]["inbound_reference"], "WEMA-RET-U1")
        self.assertEqual(bill.meta[PURCHASE_RETURN_META_KEY]["basis"], "amount")
        self.assertFalse(Transaction.objects.filter(
            user=self.user, direction=Transaction.IN, amount=Decimal("1000"),
            transaction_status=Transaction.SUCCESS).exists())

    def test_callback_still_credits_an_unrelated_deposit_of_another_amount(self):
        self.purchase()
        before = self.balance()
        self.notify([_row("WEMA-DEP-U1", 2500, "TRANSFER FROM ADA OBI")])
        self.assertEqual(self.balance(), before + Decimal("2500"))
        self.assertFalse(self.held_cases().exists())

    def test_callback_holds_a_return_that_beats_the_ledger_refund(self):
        # The bank can return the money before our requery marks the purchase
        # failed. The credit is held; the later refund is the customer's one refund.
        bill = self.purchase(status_after="pending")
        before = self.balance()
        with patch("utility.alerts.alert"):
            self.notify([_row("WEMA-RET-U2", 1000)])
        self.assertEqual(self.balance(), before)
        self.assertTrue(refund(bill))
        self.assertEqual(self.balance(), before + Decimal("1000"))
        self.assertEqual(self.held_cases().count(), 1)

    # -- the statement sweep ---------------------------------------------------
    def test_sweep_holds_the_return_and_credits_a_later_deposit_of_the_same_amount(self):
        self.purchase()
        before = self.balance()
        with patch("utility.alerts.alert"):
            result = self.sweep([_row("WEMA-RET-S1", 1000)])
        self.assertEqual(result["credited"], 0)
        self.assertEqual(self.balance(), before)
        self.assertEqual(self.held_cases().count(), 1)
        # One purchase holds one return at most: a second ₦1,000 is real money in.
        result = self.sweep([_row("WEMA-RET-S1", 1000), _row("WEMA-DEP-S2", 1000, "FROM A FRIEND")])
        self.assertEqual(result["credited"], 1)
        self.assertEqual(self.balance(), before + Decimal("1000"))
        self.assertEqual(self.held_cases().count(), 1)

    def test_sweep_still_credits_an_unrelated_deposit_of_another_amount(self):
        self.purchase()
        before = self.balance()
        result = self.sweep([_row("WEMA-DEP-S3", 999, "FROM A FRIEND")])
        self.assertEqual(result["credited"], 1)
        self.assertEqual(self.balance(), before + Decimal("999"))

    # -- what is NOT a candidate ---------------------------------------------
    def test_a_purchase_the_bank_never_debited_holds_nothing(self):
        self.purchase(authorized=False)
        before = self.balance()
        apply_wema_credit(self.wallet, _row("WEMA-DEP-N1", 1000))
        self.assertEqual(self.balance(), before + Decimal("1000"))

    def test_a_delivered_purchase_holds_nothing(self):
        self.purchase(status_after="success")
        before = self.balance()
        apply_wema_credit(self.wallet, _row("WEMA-DEP-N2", 1000))
        self.assertEqual(self.balance(), before + Decimal("1000"))

    @override_settings(WEMA_PURCHASE_RETURN_LOOKBACK_DAYS=3)
    def test_an_old_purchase_holds_nothing(self):
        long_ago = timezone.now() - timedelta(days=4)
        with patch("django.utils.timezone.now", return_value=long_ago):
            self.purchase()
        before = self.balance()
        apply_wema_credit(self.wallet, _row("WEMA-DEP-N3", 1000))
        self.assertEqual(self.balance(), before + Decimal("1000"))

    def test_a_return_quoting_the_purchase_also_uses_up_its_match(self):
        bill = self.purchase()
        before = self.balance()
        with patch("utility.alerts.alert"):
            apply_wema_credit(self.wallet, _row("WEMA-RET-Q1", 1000, f"refund {bill.reference}"))
        bill.refresh_from_db()
        self.assertEqual(bill.meta[PURCHASE_RETURN_META_KEY]["basis"], "reference")
        apply_wema_credit(self.wallet, _row("WEMA-DEP-Q2", 1000, "FROM A FRIEND"))
        self.assertEqual(self.balance(), before + Decimal("1000"))
        self.assertEqual(self.held_cases().count(), 1)
