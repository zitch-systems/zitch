"""A bank return of a bill/airtime purchase is never credited as a fresh deposit.

The purchase is refunded through its own callback/requery path (settle_or_refund).
Before this fix the statement sweep matched returns only against bank TRANSFER
references, so a return quoting a purchase reference without a reversal keyword
("REV-ZTCH...", "RVSL/ZTCH...") was credited as funding too: one N1,000 return
paid the customer N2,000.
"""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from wallet.models import ReversalEvidence, Transaction, Wallet
from wallet.services import apply_wema_credit, settle_or_refund, wema_account_reference
from wallet.tests import make_user

REF = "ZTCHABCDEF012345"


def _row(provider_ref, amount, narration):
    return {"referenceId": provider_ref, "amount": amount, "date": timezone.now().isoformat(),
            "creditType": "Credit", "status": "Successfull", "narration": narration,
            "sender": "WEMA BANK"}


class VasReturnIsNotFundingTests(TestCase):
    def setUp(self):
        # The ledger already took N1,000 for the airtime: 5,000 -> 4,000.
        self.user, _ = make_user("08030009991", "vasrev@zitch.app", balance="4000")
        self.wallet = Wallet.objects.get(user=self.user)
        self.wallet.account_number = "0155509991"
        self.wallet.account_reference = wema_account_reference(self.user)
        self.wallet.save(update_fields=["account_number", "account_reference"])
        self.purchase = Transaction.objects.create(
            user=self.user, service="Airtime — MTN", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference=REF,
            meta={"reconcile": True, "provider_purchase": True, "vas_rail": "wema",
                  "vas_type": "airtime", "phone": "08031234567", "network": "1"})

    def balance(self):
        return Wallet.objects.get(user=self.user).balance

    def refund_by_callback(self):
        return settle_or_refund(self.purchase, {
            "success": False, "pending": False, "status": "CALLBACK_FAILED",
            "reference": REF, "message": "Reversed"})

    def test_return_after_the_callback_refund_is_held_not_credited(self):
        self.assertEqual(self.refund_by_callback(), "failed")
        self.assertEqual(self.balance(), Decimal("5000.00"))
        with patch("utility.alerts.alert") as alert:
            credited = apply_wema_credit(self.wallet, _row("ALAT-RV-1", 1000, f"REV-{REF} MTN VTU"))
        self.assertIsNone(credited)
        self.assertEqual(self.balance(), Decimal("5000.00"))
        self.assertTrue(ReversalEvidence.objects.filter(user=self.user).exists())
        self.assertIn("purchase_return_held", alert.call_args[0][0])

    def test_return_before_the_callback_refund_is_held_then_refunded_once(self):
        with patch("utility.alerts.alert"):
            credited = apply_wema_credit(self.wallet, _row("ALAT-RV-2", 1000, f"RVSL/{REF}"))
        self.assertIsNone(credited)
        self.assertEqual(self.balance(), Decimal("4000.00"))
        self.assertEqual(self.refund_by_callback(), "failed")
        self.assertEqual(self.balance(), Decimal("5000.00"))

    def test_a_repoll_does_not_alert_again(self):
        self.refund_by_callback()
        row = _row("ALAT-RV-3", 1000, f"REV-{REF}")
        with patch("utility.alerts.alert") as alert:
            apply_wema_credit(self.wallet, row)
            apply_wema_credit(self.wallet, row)
        self.assertEqual(alert.call_count, 1)
        self.assertEqual(self.balance(), Decimal("5000.00"))

    def test_another_customers_purchase_reference_is_still_a_deposit(self):
        # The ledger's owner is immutable (a Postgres trigger refuses the
        # change), so the other customer gets a purchase of their own.
        other, _ = make_user("08030009992", "other@zitch.app", balance="0")
        other_ref = "ZTCHFEDCBA543210"
        Transaction.objects.create(
            user=other, service="Airtime — MTN", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference=other_ref,
            meta={"reconcile": True, "provider_purchase": True, "vas_rail": "wema",
                  "vas_type": "airtime", "phone": "08031234568", "network": "1"})
        with patch("utility.alerts.alert"):
            credited = apply_wema_credit(self.wallet, _row("ALAT-DEP-1", 1000, f"REV-{other_ref}"))
        self.assertIsNotNone(credited)
        self.assertEqual(self.balance(), Decimal("5000.00"))

    def test_ordinary_deposit_is_unchanged(self):
        with patch("utility.alerts.alert"):
            credited = apply_wema_credit(self.wallet, _row("ALAT-DEP-2", 2500, "NIP TRANSFER FROM ADA"))
        self.assertIsNotNone(credited)
        self.assertEqual(self.balance(), Decimal("6500.00"))
