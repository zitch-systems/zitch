"""History rows and WhatsApp receipts read in Lagos time, not UTC.

Times are stored in UTC. History formatted them raw, so every row read an hour
early: a transfer at 9:37 pm in Lagos showed 8:37 pm in the app, while its own
receipt said 9:37 pm.
"""
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from wallet.models import Transaction
from wallet.tests import make_user
from wallet.views import _txn_row


class HistoryLocalTimeTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08015550002", "localtime@zitch.test")

    def txn(self, at):
        # Ledger rows are immutable on PostgreSQL (a trigger refuses updates to
        # `created`), so the row is written with the clock set to `at`.
        with patch("django.utils.timezone.now", return_value=at):
            txn = Transaction.objects.create(
                user=self.user, service="Transfer to ADA EZE", amount=Decimal("289.00"),
                direction=Transaction.OUT, transaction_status=Transaction.SUCCESS, reference="ZTCHTIME1")
        txn.refresh_from_db()
        self.assertEqual(txn.created, at)
        return txn

    def test_an_evening_transfer_reads_lagos_time(self):
        txn = self.txn(datetime(2026, 12, 5, 20, 37, 4, tzinfo=dt_timezone.utc))
        self.assertEqual(_txn_row(txn, review_kind="")["date"], "2026-12-05 21:37")

    def test_just_before_midnight_utc_is_the_next_day_in_lagos(self):
        txn = self.txn(datetime(2026, 12, 5, 23, 30, tzinfo=dt_timezone.utc))
        self.assertEqual(_txn_row(txn, review_kind="")["date"], "2026-12-06 00:30")
