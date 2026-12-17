from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from wallet import deposit_sync as sync
from . import router


class ChatBalanceLatencyTests(SimpleTestCase):
    @override_settings(WEMA_DEPOSIT_SYNC_WAIT_SECONDS=5)
    def test_slow_read_remains_in_flight_and_chat_only_waits_200ms(self):
        wallet = SimpleNamespace(pk=17)
        event = Mock()
        pending = {"done": event, "credited": None}
        with patch.object(sync, "statement_live", return_value=True), \
             patch.object(sync, "_backing_off", return_value=False), \
             patch.object(sync, "_customer_account", return_value=wallet), \
             patch.dict(sync._inflight, {17: pending}):
            self.assertIsNone(sync.refresh_deposits_briefly(
                object(), wait_seconds=5, max_wait_seconds=0.2))
            event.wait.assert_called_once_with(0.2)
            self.assertIs(sync._inflight[17], pending)
            sync.refresh_deposits_briefly(object(), wait_seconds=0.05, max_wait_seconds=0.2)
            event.wait.assert_called_with(0.05)
            sync.refresh_deposits_briefly(object(), wait_seconds=5)
            event.wait.assert_called_with(5)

    @override_settings(WEMA_DEPOSIT_SYNC_WAIT_SECONDS=0)
    def test_disabled_sync_stays_disabled(self):
        with patch.object(sync, "statement_live") as live:
            self.assertIsNone(sync.refresh_deposits_briefly(object(), max_wait_seconds=0.2))
            live.assert_not_called()

    @override_settings(WEMA_DEPOSIT_SYNC_WAIT_SECONDS=5)
    def test_chat_discloses_pending_refresh_but_forms_do_not_wait(self):
        user = object()
        balances = {"balance": 125, "available_balance": 125, "historical_balance": 0}
        with patch.object(sync, "refresh_deposits_briefly", return_value=None) as refresh, \
             patch.object(router, "all_balances", return_value={"NGN": 125}), \
             patch.object(router, "wallet_balance_payload", return_value=balances), \
             patch.object(router, "customer_funding_account", return_value={}), \
             patch.object(router, "_funding_spending_notice", return_value=""), \
             patch.object(router, "reply") as reply:
            router._do_balance(user, "test")
            self.assertIn("Checking recent deposits", reply.call_args.args[1])
            self.assertIn("125", reply.call_args.args[1])
            router.capture_replies(router._do_balance, user, "test")
            refresh.assert_called_once_with(user, max_wait_seconds=0.2)
            self.assertNotIn("Checking recent deposits", reply.call_args.args[1])
            refresh.return_value = 0
            router._do_balance(user, "test")
            self.assertNotIn("Checking recent deposits", reply.call_args.args[1])
