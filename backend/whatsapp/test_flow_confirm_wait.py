"""The confirm exchange waits long enough for Wema's usual transfer answer.

Live traces, 19 Dec, after Done learned to wait: two transfers still opened on
"Pending", and each one's success callback arrived just after the confirm
exchange had stopped waiting (seconds from the exchange's start):

    pa 583   PIN checked +0.65   gave up +6.68   Wema success +7.21
    pa 586   PIN checked +0.67   gave up +6.85   Wema success +7.01

The wait was capped at 6 s inside a 7.5 s exchange budget. Meta allows the
exchange 10 s ("timeout_error: It took more than 10 seconds to process the
endpoint request"), so the wait can run to 8 s and still answer well inside it.
"""
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from wallet.models import Transaction
from . import flows, router

PIN_CHECK = 0.65
META_TIMEOUT = 10.0


def exchange_budget():
    """The deadline a real exchange runs under, read from inside one."""
    seen = {}

    def handler(payload):
        seen["left"] = flows.flow_time_left()
        return {"data": {"status": "active"}}

    with patch.object(flows, "_handle_flow_request", side_effect=handler):
        flows.handle_flow_request({"action": "ping"})
    return seen["left"]


@override_settings(WHATSAPP_FLOW_SETTLE_WAIT=8)
class ConfirmWaitTests(SimpleTestCase):
    def confirm(self, settles_at=None):
        """The PIN exchange's wait, after the PIN check has used PIN_CHECK of the
        exchange. Wema's answer lands `settles_at` seconds into the exchange, or
        never. Returns the outcome and when the exchange stopped waiting."""
        budget = exchange_budget()
        now = PIN_CHECK

        def advance(delay):
            nonlocal now
            now += delay

        def row():
            if settles_at is not None and now >= settles_at:
                return SimpleNamespace(transaction_status=Transaction.SUCCESS, pk=17)
            return None

        with patch.object(router, "time") as clock, \
             patch.object(Transaction.objects, "filter") as query, \
             patch("whatsapp.flows.flow_time_left", side_effect=lambda: budget - now), \
             patch("whatsapp.flows.unsent_outcome", return_value=None), \
             patch("wallet.review_state.transaction_review_map", return_value={}):
            query.return_value.only.return_value.first.side_effect = row
            clock.monotonic.side_effect = lambda: now
            clock.sleep.side_effect = advance
            result = router._await_settlement(17, object(), "transfer")
        return result, now

    def test_transfers_confirmed_just_after_six_seconds_show_success(self):
        for name, settles_at in (("pa 583", 7.21), ("pa 586", 7.01)):
            with self.subTest(name):
                result, stopped = self.confirm(settles_at)
                self.assertIsNotNone(result)
                self.assertEqual(result.status, router.OUTCOME_SUCCESS)
                self.assertLess(stopped, settles_at + 0.2)

    def test_a_payment_still_processing_answers_well_inside_meta_timeout(self):
        result, stopped = self.confirm(settles_at=None)
        self.assertIsNone(result)
        # Half a second for encryption and the reply; the rest of Meta's ten
        # seconds is for the network on both legs.
        # exchange_budget() reads the real clock, so this second reading is a
        # few microseconds behind the one the wait ran under; a nanosecond
        # tolerance failed whenever the suite was busy. A millisecond does not
        # weaken the claim, which is about half a second.
        self.assertLessEqual(stopped, exchange_budget() - 0.5 + 1e-3)
        self.assertLessEqual(exchange_budget(), META_TIMEOUT - 1.5)

    def test_the_exchange_budget_covers_the_full_wait(self):
        self.assertGreaterEqual(exchange_budget() - 0.5 - PIN_CHECK, 7.0)
