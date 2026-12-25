"""A failed transfer coming back to the sender's account under an unusual reference.

The ledger refunds a failed transfer itself, so the bank's returned credit must
be recognised as that transfer and not booked as a new deposit as well.
"""
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from wallet.models import ReversalEvidence, Transaction, Wallet
from wallet.services import (
    _active_reversal_quarantine, apply_wema_credit, unmatched_reversal_evidence,
    wema_account_reference,
)
from wallet.tests import make_user
from wallet.transfer_fees import debit_transfer_fee

REF = "ZTCH0A1B2C3D4E5F"
BANK_REF = "000017261222093011874402915530"


def _credit(ref, amount, narration="Transfer in", **extra):
    return {"referenceId": ref, "tranId": "S4202606", "rrn": ref, "amount": str(amount),
            "balance": "1", "date": timezone.now().isoformat(), "creditType": "Credit",
            "status": "Successfull", "narration": narration, **extra}


@override_settings(PAYMENT_PROVIDER="wema", PAYOUT_PROVIDER="wema")
class PayoutReturnCase(TestCase):
    """₦5,000, then a ₦1,000 transfer the bank took and has not confirmed."""

    def setUp(self):
        self.user, self.wallet = self._customer("08030000991", "0155500991", "4000")
        self.payout = Transaction.objects.create(
            user=self.user, service="Transfer to ADA", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING, reference=REF,
            meta={"reconcile": True, "bank": "GTBank", "account": "0123456789",
                  "wema_auth": {"at": timezone.now().isoformat(), "count": 1},
                  "wema_transfer": {"platform_reference": BANK_REF, "status": "PENDING"}})

    def _customer(self, phone, account, balance):
        user, _ = make_user(phone, f"{account}@zitch.app", balance=balance)
        Wallet.objects.filter(user=user).update(
            account_number=account, account_reference=wema_account_reference(user),
            bank_name="Wema Bank")
        return user, Wallet.objects.get(user=user)

    def balance(self, user=None):
        return Wallet.objects.get(user=user or self.user).balance

    def sweep(self, *rows, status="FAILED"):
        """The reconcile job: the statement first, then the transfer's status."""
        with patch("utility.wema.get_transactions",
                   return_value={"success": True, "complete": True, "transactions": list(rows)}), \
             patch("utility.wema.confirm_transfer_status",
                   return_value={"success": False, "pending": status == "PENDING",
                                 "status": status, "reference": REF}), \
             patch("utility.alerts.alert"):
            call_command("reconcile_wema", "--payout-older-than-minutes=0")
        self.payout.refresh_from_db()


class BankReferenceReturnTests(PayoutReturnCase):
    """The bank names a transfer by its own reference (``platform_reference``)."""

    def test_a_return_naming_only_the_banks_reference_is_refunded_once(self):
        self.sweep(_credit("BANKRET-1", 1000, f"NIP/{BANK_REF}/ADA OBI"))
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        self.assertEqual(self.balance(), Decimal("5000.00"))

    def test_a_label_glued_to_the_banks_reference_is_read_past(self):
        self.sweep(_credit("BANKRET-1", 1000, f"RVSL-{BANK_REF}"))
        self.assertEqual(self.balance(), Decimal("5000.00"))

    def test_a_return_after_the_refund_is_not_a_second_one(self):
        self.sweep()
        self.assertEqual(self.balance(), Decimal("5000.00"))
        self.sweep(_credit("BANKRET-2", 1000, "NIP ADVICE", originalReference=BANK_REF))
        self.assertEqual(self.balance(), Decimal("5000.00"))
        self.assertEqual(ReversalEvidence.objects.get(payout=self.payout).reason,
                         "payout_already_reversed")

    def test_quoted_only_by_a_sender_it_does_not_undo_a_delivered_transfer(self):
        Transaction.objects.filter(pk=self.payout.pk).update(
            transaction_status=Transaction.SUCCESS)
        with patch("utility.alerts.alert"):
            self.assertIsNone(apply_wema_credit(
                self.wallet, _credit("BANKRET-3", 1000, f"refund {BANK_REF}")))
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.SUCCESS)
        self.assertEqual(self.balance(), Decimal("4000.00"))

    def test_the_same_transfer_arriving_at_another_customer_still_credits(self):
        friend, friend_wallet = self._customer("08030000992", "0155500992", "0")
        self.assertIsNotNone(apply_wema_credit(
            friend_wallet, _credit(BANK_REF, 1000, f"NIP/{BANK_REF}/FROM RET")))
        self.assertEqual(self.balance(friend), Decimal("1000.00"))


class ReturnedFeeTests(PayoutReturnCase):
    """The bank takes its fee as a separate posting and can give it back as one."""

    def setUp(self):
        super().setUp()
        self.fee = self.charge_fee(self.payout)
        self.assertEqual(self.balance(), Decimal("3989.25"))
        self.fee_return = _credit("BANKRET-FEE", "10.75", f"REV NIP CHARGE {REF}")
        self.principal = _credit("BANKRET-SUM", 1000, f"REV {REF}")

    def charge_fee(self, payout):
        """What execute_payout writes for a fee: the row, and its amount on the transfer."""
        payout.meta = {**payout.meta, "transfer_fee": "10.75"}
        payout.save(update_fields=["meta"])
        return debit_transfer_fee(self.user, payout, Decimal("10.75"))

    def assert_refunded_in_full(self):
        self.fee.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        self.assertEqual(self.fee.transaction_status, Transaction.FAILED)
        self.assertEqual(self.balance(), Decimal("5000.00"))
        self.assertFalse(_active_reversal_quarantine(self.payout))
        self.assertEqual([case.amount for case in unmatched_reversal_evidence()],
                         [Decimal("10.75")])

    def test_a_fee_returned_first_does_not_hold_the_refund_back(self):
        self.sweep(self.fee_return, self.principal)
        self.assert_refunded_in_full()

    def test_a_fee_returned_last_leaves_no_hold_on_the_transfer(self):
        self.sweep(self.principal, self.fee_return)
        self.assert_refunded_in_full()

    def test_a_fee_returned_alone_does_not_stop_the_status_refund(self):
        self.sweep(self.fee_return)
        self.assert_refunded_in_full()

    def test_a_larger_part_of_the_transfer_is_still_held_against_it(self):
        self.sweep(_credit("BANKRET-PART", 400, f"REV {REF}"))
        self.assertEqual(self.payout.transaction_status, Transaction.PENDING)
        self.assertTrue(_active_reversal_quarantine(self.payout))
        self.assertEqual(self.balance(), Decimal("3989.25"))

    def test_a_transfer_smaller_than_its_fee_still_comes_back_whole(self):
        small = Transaction.objects.create(
            user=self.user, service="Transfer to ADA", amount=Decimal("10"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCH0A1B2C3D4E60", meta={"bank": "GTBank", "account": "0123456789"})
        Wallet.objects.filter(user=self.user).update(balance=Decimal("3979.25"))
        self.charge_fee(small)
        apply_wema_credit(self.wallet, _credit("BANKRET-TEN", 10, f"REV {small.reference}"))
        small.refresh_from_db()
        self.assertEqual(small.transaction_status, Transaction.FAILED)
        self.assertEqual(self.balance(), Decimal("3989.25"))


class UnreferencedPayoutReturnTests(PayoutReturnCase):
    """A return that names neither the transfer nor a reversal.

    Bills and airtime already had this hold (test_purchase_return_unreferenced);
    a transfer did not, so its return was credited and the transfer refunded too.
    """

    def setUp(self):
        super().setUp()
        # Dated here and not on the class. A class is read when the run starts, so
        # in a run that crossed midnight this credit was older than the account,
        # and the bank's money from before an account existed goes to review.
        self.back = _credit("BANKRET-0", 1000, "NIP TRANSFER ADA OBI")

    def held(self):
        return [(case.amount,
                 case.ledger_transaction.meta["wema_reversal_evidence"]["purchase_reference"])
                for case in unmatched_reversal_evidence()]

    def test_a_return_seen_before_the_refund_is_not_paid_twice(self):
        self.sweep(self.back)
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        self.assertEqual(self.balance(), Decimal("5000.00"))
        self.assertEqual(self.held(), [(Decimal("1000.00"), REF)])

    def test_a_return_seen_after_the_refund_is_not_paid_twice(self):
        self.sweep()
        self.sweep(self.back)
        self.sweep(self.back)
        self.assertEqual(self.balance(), Decimal("5000.00"))
        self.assertEqual(self.held(), [(Decimal("1000.00"), REF)])

    def test_one_transfer_holds_one_credit(self):
        self.sweep(self.back)
        self.sweep(self.back, _credit("DEPOSIT-1", 1000, "FROM A FRIEND"))
        self.assertEqual(self.balance(), Decimal("6000.00"))
        self.assertEqual(len(self.held()), 1)

    def test_a_deposit_after_a_quoted_return_still_credits(self):
        self.sweep(_credit("BANKRET-1", 1000, f"REV {REF}"))
        self.assertEqual(self.balance(), Decimal("5000.00"))
        self.sweep(_credit("DEPOSIT-2", 1000, "FROM A FRIEND"))
        self.assertEqual(self.balance(), Decimal("6000.00"))
        self.assertEqual(self.held(), [])

    def test_what_is_not_a_return_still_credits(self):
        for change in ({"transaction_status": Transaction.SUCCESS},
                       {"meta": {"bank": "GTBank", "account": "0123456789"}}):
            with self.subTest(change=sorted(change)):
                Transaction.objects.filter(pk=self.payout.pk).update(**change)
                before = self.balance()
                self.assertIsNotNone(apply_wema_credit(
                    self.wallet, _credit(f"DEPOSIT-{sorted(change)[0]}", 1000, "FROM A FRIEND")))
                self.assertEqual(self.balance(), before + Decimal("1000.00"))
                Transaction.objects.filter(pk=self.payout.pk).update(
                    transaction_status=Transaction.FAILED)
