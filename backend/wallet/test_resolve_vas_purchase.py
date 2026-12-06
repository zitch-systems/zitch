"""resolve_vas_purchase: a purchase whose bank callback was lost settles on the bank's balance.

What happened, on 2 December 2026. A customer bought ₦500 of MTN airtime. The
bank authorised it, then sent its transaction callback from a new gateway
address seven minutes before that address was allowed. The callback was refused,
the bank does not resend, and nothing else settles a Single Account purchase:
the row stayed Pending and reconcile_wema reported it every run, with no tool
for an operator to end it.

The ledger counts a Pending debit as spent, so the customer's live bank balance
shows where the money is: equal to the ledger, the bank kept it; the ledger plus
the amount, it did not. The command settles only on that proof.
"""
import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from wallet.models import Transaction, Wallet
from wallet.services import wallet_expected_balance
from wallet.tests import make_transaction_at, make_user
from whatsapp.models import AuditLog, WebhookEvent

NUBAN = "0155500070"
REFERENCE = "ZTCHB98D79847563"
NOTE = "customer confirmed the airtime arrived, approved by ops"


def bank(amount):
    return {"success": True, "balance_naira": Decimal(amount)}


def refused_callback_at(created, ip="51.124.2.107"):
    """A transaction callback refused at the allowlist, as the decorator records it."""
    field = WebhookEvent._meta.get_field("created")
    auto_now_add, field.auto_now_add = field.auto_now_add, False
    try:
        return WebhookEvent.objects.create(source="wema.txn", outcome=WebhookEvent.REJECTED_IP,
                                           http_status=403, remote_ip=ip, created=created)
    finally:
        field.auto_now_add = auto_now_add


class ResolveVasPurchaseTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08044440071", "resolve@zitch.test", balance="1000")
        self.made_at = timezone.now() - timedelta(hours=3)
        self.purchase = self.make_purchase()
        Wallet.objects.filter(user=self.user).update(account_number=NUBAN,
                                                     balance=Decimal("500.00"))
        live = patch("utility.wema.wema_live", return_value=True)
        live.start()
        self.addCleanup(live.stop)

    def make_purchase(self, *, reference=REFERENCE, amount="500", made_at=None, meta=None):
        return make_transaction_at(
            self.user, created=made_at or self.made_at, amount=amount,
            service="Airtime MTN 500", reference=reference,
            meta=meta or {"provider_purchase": True, "reconcile": True, "vas_rail": "wema",
                          "vas_type": "airtime", "wema_auth": {"authorized": True}})

    def run_command(self, *, outcome=None, balance="500.00", apply=False, note=NOTE,
                    reference=REFERENCE):
        args = ["resolve_vas_purchase", "--reference", reference]
        if outcome:
            args += ["--outcome", outcome]
        if note is not None:
            args += ["--operator-reference", note]
        if apply:
            args.append("--apply")
        out = StringIO()
        read = balance if isinstance(balance, dict) else bank(balance)
        with patch("utility.wema.get_balance", return_value=read):
            call_command(*args, stdout=out)
        return json.loads(out.getvalue())

    def stored_balance(self):
        return Wallet.objects.get(user=self.user).balance

    def assert_unchanged(self):
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.transaction_status, Transaction.PENDING)
        self.assertEqual(self.stored_balance(), Decimal("500.00"))
        self.assertFalse(AuditLog.objects.filter(action="wallet.vas_purchase_resolved").exists())

    def test_a_dry_run_shows_the_evidence_and_changes_nothing(self):
        refused_callback_at(self.made_at + timedelta(seconds=6))
        refused_callback_at(self.made_at + timedelta(hours=2), ip="41.58.1.9")  # another purchase's
        report = self.run_command()
        self.assertTrue(report["dry_run"])
        self.assertTrue(report["authorised_by_bank"])
        self.assertEqual(report["callbacks_recorded"], [])
        self.assertEqual(report["callbacks_refused_near_purchase"], [
            {"source": "wema.txn", "outcome": WebhookEvent.REJECTED_IP, "ip": "51.124.2.107",
             "seconds_after_purchase": 6}])
        evidence = report["bank_evidence"]
        self.assertEqual((evidence["bank"], evidence["ledger"], evidence["bank_minus_ledger"]),
                         ("500.00", "500.00", "0.00"))
        self.assertEqual(evidence["balance_shows"], "delivered")
        self.assertEqual(evidence["account_suffix"], NUBAN[-4:])
        self.assertNotIn(NUBAN, json.dumps(report))
        self.assert_unchanged()

    def test_delivered_settles_when_the_bank_kept_the_money(self):
        report = self.run_command(outcome="delivered", apply=True)
        self.assertEqual((report["settled"], report["status"]), ("delivered", Transaction.SUCCESS))
        self.assertTrue(report["ledger_matches_bank"])
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.transaction_status, Transaction.SUCCESS)
        self.assertEqual(self.purchase.meta["status"], "OPERATOR_CONFIRMED_DELIVERED")
        self.assertEqual(self.purchase.meta["operator_resolution"]["operator_reference"], NOTE)
        self.assertNotIn("reconcile", self.purchase.meta)
        self.assertEqual(self.stored_balance(), Decimal("500.00"))  # no money moved
        audit = AuditLog.objects.get(action="wallet.vas_purchase_resolved")
        self.assertEqual(audit.target, f"user:{self.user.pk}")
        self.assertEqual(audit.after["outcome"], "delivered")
        self.assertEqual(audit.before["bank"], "500.00")

    def test_failed_refunds_when_the_bank_does_not_hold_the_money(self):
        report = self.run_command(outcome="failed", balance="1000.00", apply=True)
        self.assertEqual((report["settled"], report["status"]), ("failed", Transaction.FAILED))
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.transaction_status, Transaction.FAILED)
        self.assertEqual(self.purchase.meta["failure_status"], "OPERATOR_CONFIRMED_FAILED")
        self.assertEqual(self.stored_balance(), Decimal("1000.00"))
        self.assertEqual(wallet_expected_balance(self.user.pk), Decimal("1000.00"))
        self.assertTrue(report["ledger_matches_bank"])

    def test_an_outcome_the_balance_does_not_prove_is_refused(self):
        cases = (("failed", "500.00"),       # the bank kept it: a refund would be unbacked
                 ("delivered", "1000.00"),   # the bank does not hold it: the customer is owed
                 ("delivered", "482.00"))    # some other difference first
        for outcome, balance in cases:
            with self.subTest(outcome=outcome, balance=balance), \
                    self.assertRaisesMessage(CommandError, "does not prove this outcome"):
                self.run_command(outcome=outcome, balance=balance, apply=True)
        self.assert_unchanged()

    def test_no_live_bank_balance_is_refused(self):
        for read in ({"success": False, "balance_naira": None},
                     {"success": True, "mock": True, "balance_naira": Decimal("500.00")}):
            with self.subTest(read=read), \
                    self.assertRaisesMessage(CommandError, "did not return a live balance"):
                self.run_command(outcome="delivered", balance=read, apply=True)
        self.assert_unchanged()

    def test_another_pending_debit_is_refused(self):
        # A second Pending debit the bank has not taken yet would make the balance
        # read as this purchase having failed.
        self.make_purchase(reference="ZTCH-OTHER-PENDING", amount="200")
        Wallet.objects.filter(user=self.user).update(balance=Decimal("300.00"))
        with self.assertRaisesMessage(CommandError, "another debit is Pending"):
            self.run_command(outcome="failed", balance="1000.00", apply=True)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.transaction_status, Transaction.PENDING)

    def test_a_stored_balance_off_the_ledger_is_refused(self):
        Wallet.objects.filter(user=self.user).update(balance=Decimal("520.00"))
        with self.assertRaisesMessage(CommandError, "run integrity_check"):
            self.run_command(outcome="delivered", apply=True)

    def test_a_purchase_whose_callback_may_still_come_is_refused(self):
        self.make_purchase(reference="ZTCH-RECENT-1", made_at=timezone.now() - timedelta(minutes=20))
        with self.assertRaisesMessage(CommandError, "callback may still come"):
            self.run_command(reference="ZTCH-RECENT-1")

    def test_a_recorded_callback_is_left_to_reconcile(self):
        recorded = {"success": True, "pending": False, "status": "RECORDED_CALLBACK_SUCCESS"}
        with patch("wallet.management.commands.resolve_vas_purchase.recorded_vas_outcome",
                   return_value=recorded), \
                self.assertRaisesMessage(CommandError, "reconcile_wema applies it"):
            self.run_command(outcome="delivered", apply=True)
        self.assert_unchanged()

    def test_only_bank_airtime_data_and_bill_purchases_qualify(self):
        self.make_purchase(reference="ZTCH-VTPASS-1",
                           meta={"provider_purchase": True, "reconcile": True, "vas_rail": "vtpass"})
        with self.assertRaisesMessage(CommandError, "VTpass"):
            self.run_command(reference="ZTCH-VTPASS-1")
        make_transaction_at(self.user, created=self.made_at, amount="300",
                            service="Transfer to GTBank", reference="ZTCH-PAYOUT-1",
                            meta={"reconcile": True, "bank": {"code": "058"}})
        with self.assertRaisesMessage(CommandError, "Only an airtime, data or bill purchase"):
            self.run_command(reference="ZTCH-PAYOUT-1")

    def test_apply_needs_an_outcome_and_an_operator_reference(self):
        with self.assertRaisesMessage(CommandError, "--outcome is required"):
            self.run_command(apply=True)
        with self.assertRaisesMessage(CommandError, "operator-reference"):
            self.run_command(outcome="delivered", note="  ", apply=True)
        self.assert_unchanged()

    def test_a_settled_purchase_is_reported_not_settled_again(self):
        self.run_command(outcome="delivered", apply=True)
        report = self.run_command(outcome="delivered", apply=True)
        self.assertEqual(report, {"reference": REFERENCE, "already_settled": Transaction.SUCCESS})
        self.assertEqual(AuditLog.objects.filter(action="wallet.vas_purchase_resolved").count(), 1)
