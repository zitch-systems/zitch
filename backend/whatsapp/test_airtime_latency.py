from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from wallet.models import Transaction
from . import router


@override_settings(WHATSAPP_FLOW_SETTLE_WAIT=6)
class AirtimeScreenTests(SimpleTestCase):
    def check_screen(self, kind, row=None, left=None):
        elapsed = 0.0

        def advance(delay):
            nonlocal elapsed
            elapsed += delay

        with patch.object(router, "time") as clock, \
             patch.object(Transaction.objects, "filter") as query, \
             patch("whatsapp.flows.flow_time_left", return_value=left), \
             patch("whatsapp.flows.unsent_outcome", return_value=None), \
             patch("wallet.review_state.transaction_review_map", return_value={}):
            query.return_value.only.return_value.first.return_value = row
            clock.monotonic.side_effect = lambda: elapsed
            clock.sleep.side_effect = advance
            result = router._await_settlement(17, object(), kind)
        return result, elapsed

    def test_pending_airtime_returns_to_pending_screen_after_200ms(self):
        result, elapsed = self.check_screen("airtime")
        self.assertIsNone(result)
        self.assertAlmostEqual(elapsed, 0.2)

    def test_other_products_keep_configured_wait(self):
        self.assertAlmostEqual(self.check_screen("transfer")[1], 6)

    def test_short_exchange_deadline_wins(self):
        self.assertAlmostEqual(self.check_screen("airtime", left=0.55)[1], 0.05)

    @override_settings(WHATSAPP_FLOW_SETTLE_WAIT=0)
    def test_zero_budget_stays_disabled(self):
        self.assertEqual(self.check_screen("airtime"), (None, 0))

    def test_terminal_results_still_return_immediately(self):
        for state, expected in [(Transaction.SUCCESS, router.OUTCOME_SUCCESS),
                                (Transaction.FAILED, router.OUTCOME_FAILED)]:
            row = SimpleNamespace(transaction_status=state, pk=17)
            result, elapsed = self.check_screen("airtime", row)
            self.assertEqual(result.status, expected)
            self.assertEqual(elapsed, 0)
