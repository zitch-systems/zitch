"""The reconcile cron must not refund a payout that settled after it looked.

The cron reads a pending payout's status from the bank, then locks the row and
acts. A verified success callback can settle the row in between; refunding it
then would pay the customer back for money that did reach the recipient.
"""
from decimal import Decimal

from django.test import TestCase

from wallet.models import Transaction, Wallet
from wallet.services import reverse_transfer
from wallet.tests import make_user


class ReverseTransferOnlyIfPendingTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08044440777", "race@zitch.app", tier=2)
        Wallet.objects.filter(user=self.user).update(balance=Decimal("1000"))

    def _payout(self, status):
        return Transaction.objects.create(
            user=self.user, service="Transfer to Ada Obi", amount=Decimal("500"),
            direction=Transaction.OUT, transaction_status=status,
            reference=f"WEMA-RACE-{status}")

    def _balance(self):
        return Wallet.objects.get(user=self.user).balance

    def test_a_payout_settled_since_the_status_read_is_not_refunded(self):
        txn = self._payout(Transaction.SUCCESS)
        with self.assertLogs("wallet", level="WARNING") as logs:
            self.assertIsNone(reverse_transfer(txn.reference, only_if_pending=True))
        self.assertIn("payout_failure_after_settlement_held", logs.output[0])
        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, Transaction.SUCCESS)
        self.assertEqual(self._balance(), Decimal("1000"))

    def test_a_still_pending_payout_is_refunded_once(self):
        txn = self._payout(Transaction.PENDING)
        self.assertIsNotNone(reverse_transfer(txn.reference, only_if_pending=True))
        self.assertIsNone(reverse_transfer(txn.reference, only_if_pending=True))
        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, Transaction.FAILED)
        self.assertEqual(self._balance(), Decimal("1500"))

    def test_without_the_flag_a_later_bank_reversal_still_refunds_a_settled_payout(self):
        txn = self._payout(Transaction.SUCCESS)
        self.assertIsNotNone(reverse_transfer(txn.reference, only_if_pending=False))
        self.assertEqual(self._balance(), Decimal("1500"))
