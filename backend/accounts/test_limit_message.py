"""A refused payment names the amount the customer can really send."""
from decimal import Decimal

from django.test import TestCase

from accounts.test_self_limit import _user
from common.http import send_limit_error
from wallet.models import Wallet


class LimitMessageTests(TestCase):

    def _banked(self, tier, bank_tier):
        user = _user(tier=tier)
        Wallet.objects.update_or_create(
            user=user, defaults={"account_number": "0123456789", "bank_tier": bank_tier})
        return user

    def test_tier_1_hears_the_banks_daily_total_not_a_higher_figure(self):
        message = send_limit_error(self._banked(1, 1), Decimal("60000"))
        self.assertEqual(message, "This exceeds your Tier 1 limit of ₦30,000. Upgrade your KYC to send more.")

    def test_without_a_bank_account_our_own_limit_is_the_one_named(self):
        self.assertIn("Tier 1 limit of ₦50,000", send_limit_error(_user(tier=1), Decimal("60000")))

    def test_a_bill_names_the_daily_bill_limit_when_that_is_lower(self):
        message = send_limit_error(self._banked(1, 1), Decimal("60000"), biller=True)
        self.assertIn("limit of ₦20,000", message)

    def test_your_own_lower_limit_is_called_your_own(self):
        user = self._banked(2, 2)
        user.self_txn_limit = Decimal("10000")
        message = send_limit_error(user, Decimal("15000"))
        self.assertIn("your own limit of ₦10,000", message)
        self.assertNotIn("KYC", message)

    def test_an_old_own_limit_above_the_tier_is_not_blamed(self):
        user = self._banked(1, 1)
        user.self_txn_limit = Decimal("500000")
        self.assertIn("Tier 1 limit of ₦30,000", send_limit_error(user, Decimal("60000")))

    def test_tier_3_is_not_told_to_upgrade(self):
        self.assertNotIn("Upgrade", send_limit_error(self._banked(3, 3), Decimal("6000000")))
