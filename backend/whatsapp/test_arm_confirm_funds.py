"""A payment cleared for low funds while its PIN card was going out stays cleared."""
from unittest.mock import patch

from django.test import TestCase

from whatsapp import router
from whatsapp.models import PendingAction
from whatsapp.test_flows import MSISDN, _make_user, _transfer_action


class ArmConfirmAfterFundsDropTests(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.pa = _transfer_action(self.user, state="confirm")
        self.balances = iter(["50000", "10"])   # enough before the card, too little after

    def _arm(self):
        from decimal import Decimal

        with patch.object(router, "_fresh_wallet_balance", side_effect=lambda u: Decimal(next(self.balances))), \
                patch.object(router, "flows_live", return_value=True), \
                patch.object(router, "send_flow", return_value={"success": True}), \
                patch.object(router, "_pin_in_chat_allowed", return_value=False), \
                patch.object(router, "_approve_url", return_value="https://example.test/a/code"), \
                patch.object(router, "reply") as reply:
            armed = router._arm_confirm(self.pa, self.user)
        return armed, [c.args[1] for c in reply.call_args_list]

    def test_cleared_payment_is_not_revived_under_an_approval_link(self):
        armed, said = self._arm()
        self.assertFalse(armed)
        self.assertFalse(PendingAction.objects.filter(pk=self.pa.pk).exists())
        self.assertEqual(len(said), 1)
        self.assertIn("You were not charged", said[0])
        self.assertNotIn("Open the Zitch app", " ".join(said))


class DaysAgoBoundTests(TestCase):
    def test_a_huge_days_ago_finds_nothing_instead_of_raising(self):
        user = _make_user()
        self.assertEqual(router._find_txns(user, days_ago=999999), [])
        self.assertEqual(router._find_txns(user, days_ago=10 ** 30), [])
