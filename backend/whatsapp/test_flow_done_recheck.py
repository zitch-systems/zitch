"""Done on a Pending outcome page waits briefly for the bank before answering.

Live trace, 19 Dec: a transfer's confirm exchange gave up at 09:45:15 and Wema's
success callback landed at 09:45:21. Three Done taps in between each answered in
under 10 ms with "Still processing"; only a fourth, after the callback, showed
the success.
"""
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings

from wallet.models import ReversalEvidence, Transaction
from whatsapp import flows
from whatsapp.test_flows import _make_user, _transfer_action

PENDING = "⏳ Pending"
PROCESSING = "⏳ Processing your payment…"
SUCCESS = "✅ Successful"
FAILED = "❌ Not completed"


@override_settings(WHATSAPP_FLOW={"RESULT_SCREEN": True}, WHATSAPP_FLOW_SETTLE_WAIT=6,
                   WHATSAPP_FLOW_RESPONSE_BUDGET=7.5)
class DoneRecheckTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _make_user()
        self.pa = _transfer_action(self.user)
        self.txn = Transaction.objects.create(
            user=self.user, amount=Decimal("5000"), direction=Transaction.OUT,
            service="Transfer", reference="wa-done-recheck",
            idempotency_key=f"wa-{self.pa.pk}", transaction_status=Transaction.PENDING)
        self.token = flows.sign_flow_token(self.pa)
        flows.remember_pending(self.pa, self.user)

    def done(self, settle_after=None, settle_to=Transaction.SUCCESS):
        """Tap Done with a controlled clock. The bank answers on the
        `settle_after`-th re-read wait, or never when it is None."""
        clock = {"now": 100.0, "sleeps": 0}

        def sleep(delay):
            clock["now"] += delay
            clock["sleeps"] += 1
            if settle_after is not None and clock["sleeps"] == settle_after:
                self.txn.transaction_status = settle_to
                self.txn.save(update_fields=["transaction_status"])

        with patch.object(flows, "time") as fake:
            fake.monotonic.side_effect = lambda: clock["now"]
            fake.sleep.side_effect = sleep
            response = flows.handle_flow_request(
                {"action": "data_exchange", "flow_token": self.token, "data": {"close": True}})
        return response, clock["now"] - 100.0, clock["sleeps"]

    @override_settings(WHATSAPP_FLOW_SETTLE_WAIT=settings.FLOW_SETTLE_LIMIT_SECONDS)
    def test_quick_done_does_not_lose_the_late_result(self):
        pending, waited, _ = self.done()
        self.assertLessEqual(waited, 0.25)
        self.assertEqual(pending["data"]["status"], PROCESSING)
        self.assertIn("Do not pay again", pending["data"]["message"])
        self.txn.transaction_status = Transaction.SUCCESS
        self.txn.save(update_fields=["transaction_status"])
        settled, waited, _ = self.done()
        self.assertEqual(settled["data"]["status"], SUCCESS)
        self.assertEqual(waited, 0)

    @override_settings(WHATSAPP_FLOW_SETTLE_WAIT=8, WHATSAPP_FLOW_RESPONSE_BUDGET=None)
    def test_done_waits_up_to_eight_seconds_under_the_default_budget(self):
        # Seven seconds of re-reads at 0.25 s each: past the old 6 s cap.
        response, waited, _ = self.done(settle_after=28)
        self.assertEqual(response["data"]["status"], SUCCESS)
        self.assertAlmostEqual(waited, 7.0)

    def test_done_shows_success_when_the_bank_confirms_during_the_wait(self):
        response, waited, _ = self.done(settle_after=16)
        self.assertEqual(response["data"]["status"], SUCCESS)
        self.assertAlmostEqual(waited, 4.0)

    def test_done_shows_a_failure_that_lands_during_the_wait(self):
        response, _, _ = self.done(settle_after=3, settle_to=Transaction.FAILED)
        self.assertEqual(response["data"]["status"], FAILED)

    def test_done_stays_pending_once_the_wait_runs_out(self):
        response, waited, _ = self.done()
        self.assertEqual(response["data"]["status"], PROCESSING)
        self.assertEqual(response["data"]["message"], flows.STILL_PROCESSING)
        self.assertAlmostEqual(waited, 6.0)
        # And the next Done after the bank answers still shows the outcome.
        self.txn.transaction_status = Transaction.SUCCESS
        self.txn.save(update_fields=["transaction_status"])
        response, waited, _ = self.done()
        self.assertEqual(response["data"]["status"], SUCCESS)
        self.assertEqual(waited, 0)

    @override_settings(WHATSAPP_FLOW_RESPONSE_BUDGET=3)
    def test_wait_never_passes_the_exchange_deadline(self):
        _, waited, _ = self.done()
        self.assertAlmostEqual(waited, 2.5)

    @override_settings(WHATSAPP_FLOW_SETTLE_WAIT=0)
    def test_zero_wait_answers_at_once(self):
        response, waited, sleeps = self.done()
        self.assertEqual(response["data"]["status"], PROCESSING)
        self.assertEqual((waited, sleeps), (0, 0))

    def test_settled_payment_answers_without_waiting(self):
        self.txn.transaction_status = Transaction.SUCCESS
        self.txn.save(update_fields=["transaction_status"])
        response, waited, sleeps = self.done()
        self.assertEqual(response["data"]["status"], SUCCESS)
        self.assertEqual((waited, sleeps), (0, 0))

    def test_payment_under_review_does_not_wait(self):
        self.txn.transaction_status = Transaction.SUCCESS
        self.txn.save(update_fields=["transaction_status"])
        ReversalEvidence.objects.create(
            user=self.user, payout=self.txn, amount=Decimal("5000"),
            provider_reference="provider-done-recheck", provider_reference_hash="d" * 64,
            initial_reason="conflicting_outcome", reason="conflicting_outcome",
            state=ReversalEvidence.CONFLICT)
        response, waited, sleeps = self.done()
        self.assertEqual(response["data"]["status"], PENDING)
        self.assertIn("under review", response["data"]["message"])
        self.assertEqual((waited, sleeps), (0, 0))
