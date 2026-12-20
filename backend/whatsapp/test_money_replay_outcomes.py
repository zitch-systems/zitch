"""Regression tests for duplicate WhatsApp money submissions.

An idempotency collision says only that an earlier request exists.  The customer
message must come from that request's ledger state; treating every duplicate as
"already processed" either claims an unsettled payment succeeded or calls a
failed/refunded payment successful.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from transfers.models import Bank
from transfers.services import PayoutError
from wallet.models import Transaction
from wallet.services import DuplicateTransaction, get_or_create_wallet

from . import router
from .flows import FLOW_PIN_STATE
from .models import PendingAction


User = get_user_model()
MSISDN = "2348099991111"


class DuplicateMoneyOutcomeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(
            username="08099991111", phone="08099991111",
            email="replay@zitch.test", first_name="Replay", last_name="Tester",
            tier=1, email_verified=True, phone_verified=True, bvn_verified=True,
        )
        get_or_create_wallet(self.user)
        self.bank = Bank.objects.create(
            code="gtb-replay", name="GTBank", bank_code="058", active=True,
        )

    def _transfer_action(self):
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state=FLOW_PIN_STATE,
            payload={
                "amount": "5000", "account": "0123456789", "bank_code": "058",
                "bank_name": "GTBank", "name": "JOHN DOE", "pin_attempts": 0,
            },
            expires_at=timezone.now() + timedelta(minutes=5),
        )

    def _vtu_action(self):
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="airtime", state=FLOW_PIN_STATE,
            payload={
                "amount": "500", "phone": "08030000000", "pin_attempts": 0,
                "meta": {"phone": "08030000000", "network": "mtn"},
            },
            expires_at=timezone.now() + timedelta(minutes=5),
        )

    def _ledger(self, pa, status, *, service="Transfer", meta=None):
        return Transaction.objects.create(
            user=self.user, service=service, amount=Decimal(pa.payload["amount"]),
            direction=Transaction.OUT, transaction_status=status,
            reference=f"ZWAREPLAY{pa.pk:08d}", idempotency_key=f"wa-{pa.pk}",
            meta=meta or {},
        )

    def test_bank_account_type_limit_refusal_is_concise(self):
        pa = self._transfer_action()
        txn = self._ledger(pa, Transaction.FAILED,
                           meta={"failure": "Transfer limit for this account Type exceeded."})
        with patch.object(router, "reply") as reply:
            outcome = router._transfer_outcome(pa, self.user, MSISDN, txn)
        self.assertEqual(outcome.status, router.OUTCOME_FAILED)
        reply.assert_called_once_with(MSISDN, "Limit exceeded.")

    def test_immediate_limit_refusals_are_concise(self):
        for kind, message in (("provider", "Transfer limit for this account Type exceeded."),
                              ("limit_exceeded", "Limit exceeded.")):
            with self.subTest(kind=kind):
                pa = self._transfer_action()
                with patch.object(router, "payout_resolve_account",
                                  return_value={"success": True, "name": "JOHN DOE"}), \
                     patch.object(router, "execute_payout", side_effect=PayoutError(kind, message)), \
                     patch.object(router, "reply") as reply:
                    outcome = router._exec_transfer(pa, self.user, MSISDN)
                self.assertEqual(outcome.status, router.OUTCOME_FAILED)
                reply.assert_called_once_with(MSISDN, "Limit exceeded.")

    def test_transfer_duplicate_reports_each_durable_state_without_repaying(self):
        cases = (
            (Transaction.SUCCESS, router.OUTCOME_SUCCESS, "already completed", True),
            (Transaction.PENDING, router.OUTCOME_PENDING, "still processing", False),
            (Transaction.FAILED, router.OUTCOME_FAILED, "failed", False),
        )
        for index, (ledger_status, outcome_status, phrase, has_receipt) in enumerate(cases):
            with self.subTest(status=ledger_status):
                pa = self._transfer_action()
                pa.msisdn = f"{MSISDN[:-1]}{index}"
                pa.save(update_fields=["msisdn"])
                self._ledger(pa, ledger_status, meta={"failure": "Bank declined it"})
                with patch.object(
                    router, "payout_resolve_account", return_value={"success": False}
                ), patch.object(
                    router, "execute_payout",
                    side_effect=PayoutError("duplicate", "Already submitted"),
                ) as execute, patch.object(router, "reply_receipt") as receipt:
                    outcome = router._exec_transfer(pa, self.user, pa.msisdn)

                self.assertEqual(outcome.status, outcome_status)
                self.assertIn(phrase, outcome.lower())
                self.assertEqual(receipt.called, has_receipt)
                execute.assert_not_called()
                self.assertEqual(
                    Transaction.objects.filter(idempotency_key=f"wa-{pa.pk}").count(), 1)

    def test_one_blank_name_enquiry_does_not_cancel_an_authorised_transfer(self):
        """27 Nov 2026: the bank answered one enquiry with no name, then named
        the same account again. The first blank cancelled the payment."""
        pa = self._transfer_action()
        # The row the payout returns; not yet keyed to this action, so the
        # executor reaches the enquiry instead of replaying a prior outcome.
        txn = Transaction.objects.create(
            user=self.user, service="Transfer", amount=Decimal("5000"),
            direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
            reference="ZWARETRY00000001", idempotency_key="retry-test", meta={})
        answers = [{"success": False, "name": ""}, {"success": True, "name": "JOHN DOE"}]
        with patch.object(router, "_ENQUIRY_RETRY_WAIT", 0), \
                patch.object(router, "payout_resolve_account", side_effect=answers) as enquiry, \
                patch.object(router, "execute_payout", return_value=txn) as execute, \
                patch.object(router, "reply_receipt"), patch.object(router, "reply"):
            outcome = router._exec_transfer(pa, self.user, pa.msisdn)
        self.assertEqual(enquiry.call_count, 2)
        execute.assert_called_once()
        self.assertEqual(outcome.status, router.OUTCOME_SUCCESS)

    def test_a_recipient_the_bank_twice_cannot_name_is_not_paid(self):
        pa = self._transfer_action()
        with patch.object(router, "_ENQUIRY_RETRY_WAIT", 0), \
                patch.object(router, "payout_resolve_account",
                             return_value={"success": False}) as enquiry, \
                patch.object(router, "execute_payout") as execute, patch.object(router, "reply"):
            outcome = router._exec_transfer(pa, self.user, pa.msisdn)
        self.assertEqual(enquiry.call_count, 2)
        execute.assert_not_called()
        self.assertEqual(outcome.status, router.OUTCOME_FAILED)
        self.assertIn("not sent", outcome)

    def test_vtu_duplicate_reports_each_durable_state_without_rebuying(self):
        cases = (
            (Transaction.SUCCESS, router.OUTCOME_SUCCESS, "already completed", True),
            (Transaction.PENDING, router.OUTCOME_PENDING, "still processing", False),
            (Transaction.FAILED, router.OUTCOME_FAILED, "invalid phone number", False),
        )
        for index, (ledger_status, outcome_status, phrase, has_receipt) in enumerate(cases):
            with self.subTest(status=ledger_status):
                pa = self._vtu_action()
                pa.msisdn = f"{MSISDN[:-1]}{index + 3}"
                pa.save(update_fields=["msisdn"])
                meta = {
                    "phone": "08030000000", "failure": "invalid phone number",
                    "token": "1234-5678-9012", "reconcile": ledger_status == Transaction.PENDING,
                }
                self._ledger(pa, ledger_status, service="Airtime - MTN", meta=meta)
                provider_call = Mock()
                receipt_builder = Mock(return_value=("Airtime receipt", [("Amount", "₦500")]))
                with patch.object(
                    router, "run_provider_purchase",
                    side_effect=DuplicateTransaction(f"wa-{pa.pk}"),
                ), patch.object(router, "reply_receipt") as receipt:
                    outcome = router._run_vtu(
                        pa, self.user, pa.msisdn, Decimal("500"), "Airtime - MTN",
                        provider_call, receipt_builder,
                    )

                self.assertEqual(outcome.status, outcome_status)
                self.assertIn(phrase, outcome.lower())
                self.assertEqual(receipt.called, has_receipt)
                provider_call.assert_not_called()
                self.assertEqual(
                    Transaction.objects.filter(idempotency_key=f"wa-{pa.pk}").count(), 1)
                if ledger_status == Transaction.SUCCESS:
                    # The replay receipt is rebuilt from stored provider output,
                    # not from a second purchase response.
                    self.assertEqual(receipt_builder.call_args.args[1]["token"],
                                     "1234-5678-9012")

    def test_purchase_under_review_never_sends_a_terminal_receipt_or_refund_claim(self):
        for status in (Transaction.SUCCESS, Transaction.FAILED):
            with self.subTest(status=status):
                pa = self._vtu_action()
                self._ledger(pa, status, service="Airtime - MTN",
                             meta={"wema_reversal_quarantine": {"active": True}})
                provider, build = Mock(), Mock()
                with patch.object(router, "reply"), patch.object(router, "reply_receipt") as receipt:
                    result = router._run_vtu(pa, self.user, MSISDN, Decimal("500"), "Airtime", provider, build)
                self.assertEqual(result.status, router.OUTCOME_PENDING)
                self.assertIn("under review", result)
                provider.assert_not_called()
                build.assert_not_called()
                receipt.assert_not_called()

    def test_duplicate_without_a_visible_ledger_row_is_not_called_success(self):
        pa = self._vtu_action()
        provider_call = Mock()
        with patch.object(
            router, "run_provider_purchase",
            side_effect=DuplicateTransaction(f"wa-{pa.pk}"),
        ), patch.object(router, "reply_receipt") as receipt:
            outcome = router._run_vtu(
                pa, self.user, MSISDN, Decimal("500"), "Airtime - MTN",
                provider_call, Mock(),
            )

        self.assertEqual(outcome.status, router.OUTCOME_PENDING)
        self.assertIn("status is not available", outcome)
        self.assertIn("do not pay again", outcome.lower())
        provider_call.assert_not_called()
        receipt.assert_not_called()

    def test_a_retried_vtu_job_replays_its_purchase_before_any_limit_check(self):
        """5 Dec 2026 audit: the worker retries a job whose purchase completed
        but whose action was not retired (a crash before the receipt). The
        purchase itself now counts toward the daily cap and the velocity brake,
        so re-checking those first answered "limit exceeded" - a failure, for
        airtime the customer had already received and paid for."""
        gates = (
            ("send_limit_error", "Above your per-transaction limit"),
            ("daily_limit_error", "Daily bill limit reached"),
            ("velocity_exceeded", True),
        )
        for index, (gate, refusal) in enumerate(gates):
            with self.subTest(gate=gate):
                pa = self._vtu_action()
                pa.msisdn = f"{MSISDN[:-1]}{index + 6}"
                pa.save(update_fields=["msisdn"])
                self._ledger(pa, Transaction.SUCCESS, service="Airtime - MTN",
                             meta={"phone": "08030000000"})
                provider_call = Mock()
                with patch.object(router, gate, return_value=refusal), \
                        patch.object(router, "reply"), patch.object(router, "_limit_reply"), \
                        patch.object(router, "reply_receipt") as receipt:
                    outcome = router._run_vtu(
                        pa, self.user, pa.msisdn, Decimal("500"), "Airtime - MTN",
                        provider_call, Mock(return_value=("Airtime receipt", [])))
                self.assertEqual(outcome.status, router.OUTCOME_SUCCESS)
                self.assertIn("already completed", outcome.lower())
                receipt.assert_called_once()
                provider_call.assert_not_called()
