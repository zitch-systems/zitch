"""A purchase reported delivered after its refund leaves a record and reaches a person.

The provider call runs with no lock held. A failure for the same reference (the
bank's callback, a requery) can therefore refund the row while the call is still
in flight, and the call can then come back saying it delivered. The customer
holds the purchase and the refund. A bank payout in that position is quarantined;
a purchase used to answer "failed" and leave no trace anywhere.
"""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase

from wallet.models import Transaction, Wallet
from wallet.services import (credit, debit, get_or_create_wallet, refund,
                             run_provider_purchase, settle_or_refund)

User = get_user_model()
REFUSED = {"success": False, "pending": False, "status": "CALLBACK_FAILED",
           "message": "Failed"}
DELIVERED = {"success": True, "pending": False, "status": "DELIVERED",
             "reference": "PROV-1"}


class DeliveryAfterRefundTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create(
            username="late", phone="08011114450", email="late@zitch.test",
            first_name="Ada", last_name="Eze", tier=1, email_verified=True,
            phone_verified=True, bvn_verified=True, nin_verified=True)
        get_or_create_wallet(self.user)
        credit(self.user, Decimal("5000.00"), "test-topup")
        patcher = mock.patch("utility.alerts.alert")
        self.alert = patcher.start()
        self.addCleanup(patcher.stop)

    def _raised(self, reference):
        return [c for c in self.alert.call_args_list
                if c.kwargs.get("dedupe") == f"delivered-after-refund:{reference}"]

    def _balance(self):
        return Wallet.objects.get(user=self.user).balance

    def test_a_refund_that_lands_mid_call_then_a_delivery_is_recorded_and_raised(self):
        def provider(reference):
            # The bank's failure callback wins the row while our call is in flight.
            settle_or_refund(Transaction.objects.get(reference=reference), REFUSED)
            return DELIVERED

        with self.captureOnCommitCallbacks(execute=True):
            status, txn, _ = run_provider_purchase(
                self.user, Decimal("500.00"), "Airtime - MTN", {}, provider)

        txn.refresh_from_db()
        self.assertEqual(status, "failed")
        self.assertEqual(txn.transaction_status, Transaction.FAILED)
        self.assertEqual(self._balance(), Decimal("5000.00"))   # refunded once, not moved again
        note = txn.meta["delivered_after_refund"]
        self.assertEqual(note["status"], "DELIVERED")
        self.assertEqual(note["provider_reference"], "PROV-1")
        raised = self._raised(txn.reference)
        self.assertEqual(len(raised), 1)
        self.assertEqual(raised[0].kwargs["level"], "error")
        self.assertEqual(raised[0].kwargs["amount"], "500.00")

    def test_a_repeated_delivery_report_is_recorded_and_raised_once(self):
        txn = debit(self.user, Decimal("500.00"), "Airtime - MTN",
                    meta={"reconcile": True, "provider_purchase": True})
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(settle_or_refund(txn, REFUSED), "failed")
            self.assertEqual(settle_or_refund(txn, DELIVERED), "failed")
            first = Transaction.objects.get(pk=txn.pk).meta["delivered_after_refund"]
            self.assertEqual(settle_or_refund(txn, DELIVERED), "failed")

        txn.refresh_from_db()
        self.assertEqual(txn.meta["delivered_after_refund"], first)
        self.assertEqual(len(self._raised(txn.reference)), 1)
        self.assertEqual(self._balance(), Decimal("5000.00"))

    def test_a_second_failure_after_a_refund_is_not_a_delivery(self):
        txn = debit(self.user, Decimal("500.00"), "Airtime - MTN",
                    meta={"reconcile": True, "provider_purchase": True})
        with self.captureOnCommitCallbacks(execute=True):
            settle_or_refund(txn, REFUSED)
            settle_or_refund(txn, REFUSED)
            settle_or_refund(txn, {"success": False, "pending": True})

        txn.refresh_from_db()
        self.assertNotIn("delivered_after_refund", txn.meta)
        self.assertEqual(self._raised(txn.reference), [])


class RefundHonoursTheReversalHoldTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(
            username="held", phone="08011114451", email="held@zitch.test",
            first_name="Ada", last_name="Eze", tier=1, email_verified=True,
            phone_verified=True, bvn_verified=True, nin_verified=True)
        get_or_create_wallet(self.user)
        credit(self.user, Decimal("5000.00"), "test-topup")

    def test_refund_leaves_a_payout_under_a_reversal_hold_alone(self):
        txn = debit(self.user, Decimal("1000.00"), "Transfer to X",
                    meta={"bank": "Wema Bank", "account": "0155500011", "reconcile": True,
                          "wema_reversal_quarantine": {"active": True}})

        self.assertFalse(refund(txn))

        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, Transaction.PENDING)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("4000.00"))

    def test_refund_still_reverses_an_ordinary_pending_debit_once(self):
        txn = debit(self.user, Decimal("1000.00"), "Airtime - MTN", meta={"reconcile": True})

        self.assertTrue(refund(txn))
        self.assertFalse(refund(txn))

        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))
