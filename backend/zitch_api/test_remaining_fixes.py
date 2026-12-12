"""Regression tests for the follow-up platform fixes.

Each test pins one defect: a refused VTpass refund that never retried, a
settlement report that missed most of the trading day, an admin FX margin
default that disagreed with real quotes, 14-day charts bucketed by UTC day,
and partial bank-read failures that raised no alert of their own.
"""
import json
from datetime import datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, TestCase
from django.utils import timezone

from accounts.models import AccessToken
from utility import vtpass_checkout
from wallet.models import BillFundingBinding, SettlementFunding, Transaction, Wallet
from wallet.services import wema_account_reference
from wallet.tests import make_user

REFUSED = {"success": False, "pending": False, "status": "FAILED", "message": "declined"}


def _create_at(when, **fields):
    """Insert a ledger row stamped ``when``. The ledger's Postgres guard makes
    ``created`` immutable, so the clock is set before the insert."""
    with mock.patch("django.utils.timezone.now", return_value=when):
        return Transaction.objects.create(**fields)


class RefusedVTpassRefundTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08010000031", "refund@zitch.test", balance="19000")
        Wallet.objects.filter(user=self.user).update(account_number="0120000031")
        self.txn = Transaction.objects.create(
            user=self.user, amount=Decimal("1000"), service="Airtime — MTN",
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHVTREFUSE1", currency="NGN",
            meta={"vas_rail": "vtpass", "vtpass_mode": "live", "reconcile": True},
        )
        BillFundingBinding.objects.create(transaction=self.txn, source_account="0120000031")
        self.body = {"serviceID": "mtn", "phone": "08011111111", "amount": "1000"}

    def _state(self):
        self.txn.refresh_from_db()
        return self.txn.meta["vtpass_checkout"]

    def _start_to_refunding(self, credit):
        with mock.patch("utility.vtpass_checkout.live_funding_ready", return_value=True), \
             mock.patch("wallet.services.biller_source_for_transaction", return_value="0120000031"), \
             mock.patch("utility.vtpass_checkout.wema.transfer", return_value={"success": True}), \
             mock.patch("utility.vtpass.submit", return_value={"success": False, "status": "FAILED"}), \
             mock.patch("utility.vtpass_checkout.wema.credit_wallet", return_value=credit):
            return vtpass_checkout.start(self.txn, self.body)

    def test_a_refused_refund_is_retried_under_a_new_reference(self):
        self.assertTrue(self._start_to_refunding(REFUSED)["pending"])
        state = self._state()
        self.assertEqual(state["stage"], "refund_due")
        self.assertEqual(state["refund_attempts"], 1)
        first = vtpass_checkout.refund_reference_for(self.txn.reference, 0)
        self.assertEqual(state["refused_refunds"][0]["reference"], first)
        self.assertEqual(SettlementFunding.objects.get().status, SettlementFunding.CANCELLED)

        with mock.patch("utility.vtpass_checkout.wema.credit_wallet",
                        return_value={"success": True}) as credit:
            result = vtpass_checkout.reconcile(self.txn.reference)
        second = credit.call_args.args[1]
        self.assertNotEqual(second, first)
        self.assertEqual(second, vtpass_checkout.refund_reference_for(self.txn.reference, 1))
        self.assertFalse(result.get("pending"))
        self.assertEqual(self._state()["stage"], "finished")

    def test_a_lookup_that_names_the_refund_failed_also_retries(self):
        self._start_to_refunding({"pending": True})
        self.assertEqual(self._state()["stage"], "refunding")
        with mock.patch("utility.vtpass_checkout.wema.confirm_credit_status", return_value=REFUSED):
            vtpass_checkout.reconcile(self.txn.reference)
        self.assertEqual(self._state()["stage"], "refund_due")

    def test_an_unknown_lookup_keeps_waiting_and_never_sends_a_second_refund(self):
        self._start_to_refunding({"pending": True})
        with mock.patch("utility.vtpass_checkout.wema.confirm_credit_status",
                        return_value={"success": False, "pending": True}), \
             mock.patch("utility.vtpass_checkout.wema.credit_wallet") as credit:
            vtpass_checkout.reconcile(self.txn.reference)
        credit.assert_not_called()
        self.assertEqual(self._state()["stage"], "refunding")
        self.assertEqual(SettlementFunding.objects.get().status, SettlementFunding.PENDING)

    def test_a_matched_reservation_is_never_retired(self):
        self._start_to_refunding({"pending": True})
        SettlementFunding.objects.update(status=SettlementFunding.MATCHED)
        state = self._state()
        vtpass_checkout._refund_refused(self.txn, state["refund_reference"], REFUSED)
        self.assertEqual(self._state()["stage"], "refunding")

    def test_retries_stop_and_alert_after_the_cap(self):
        with mock.patch("utility.alerts.alert") as alert:
            self._start_to_refunding(REFUSED)
            with mock.patch("utility.vtpass_checkout.wema.credit_wallet",
                            return_value=REFUSED) as credit:
                for _ in range(vtpass_checkout.MAX_REFUND_ATTEMPTS + 2):
                    vtpass_checkout.reconcile(self.txn.reference)
        self.assertEqual(credit.call_count, vtpass_checkout.MAX_REFUND_ATTEMPTS - 1)
        self.assertEqual(self._state()["refund_attempts"], vtpass_checkout.MAX_REFUND_ATTEMPTS)
        alert.assert_called_once()
        self.assertIn("every attempt", alert.call_args.args[0])


class SettlementReportWindowTests(TestCase):
    def test_the_movement_covers_the_last_24_hours_not_since_midnight(self):
        from wallet.management.commands.settlement_report import Command

        user, _ = make_user("08010000032", "window@zitch.test")
        fixed_now = timezone.make_aware(datetime(2026, 12, 12, 6, 15))
        # 20:00 the previous evening (Lagos): outside "since midnight", inside 24h.
        # Written at that time, not moved there: Postgres refuses to edit a
        # ledger row's timestamp after insert.
        _create_at(fixed_now - timedelta(hours=10, minutes=15),
                   user=user, amount=Decimal("700"), service="Airtime — MTN",
                   direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
                   reference="ZTCHWINDOW1", currency="NGN")
        with mock.patch("django.utils.timezone.now", return_value=fixed_now):
            movement = Command()._day_movement()
        self.assertEqual(movement["vas_out"], Decimal("700"))


def _staff(username):
    from django.contrib.auth import get_user_model
    user = get_user_model().objects.create(username=username, email=f"{username}@zitch.test",
                                           is_staff=True, is_superuser=True)
    return AccessToken.issue(user, scope=AccessToken.ADMIN).key


class AdminFxMarginDefaultTests(TestCase):
    def test_the_console_reports_the_margin_quotes_actually_use(self):
        token = _staff("fxroot")
        with mock.patch("utility.providers.fx_quote",
                        return_value={"success": True, "rate": "1500"}):
            body = Client().get("/api/admin/bootstrap", HTTP_AUTHORIZATION=f"Bearer {token}").json()
        usd = next(r for r in body["rates"] if r["pair"] == "NGN/USD")
        self.assertEqual(usd["margin"], 0)
        setting = next(r for r in body["settings"] if r["key"] == "fx_margin_bps")
        self.assertEqual(setting["value"], "0")


class LagosDayChartTests(TestCase):
    def _row_at(self, created):
        user, _ = make_user("08010000033", "chart@zitch.test")
        return _create_at(created, user=user, amount=Decimal("2500000"),
                          service="Transfer to bank", direction=Transaction.OUT,
                          transaction_status=Transaction.SUCCESS,
                          reference="ZTCHCHART1", currency="NGN")

    def _late_evening_row(self, now):
        # 00:30 Lagos is still 23:30 UTC the previous day.
        return self._row_at(now - timedelta(minutes=10))

    def test_portal_buckets_by_the_lagos_day(self):
        now = timezone.make_aware(datetime.combine(timezone.localdate(), time(0, 40))).astimezone(dt_timezone.utc)
        self._late_evening_row(now)
        token = _staff("chartops")
        with mock.patch("django.utils.timezone.now", return_value=now):
            body = Client().post("/api/ops/summary/", data=json.dumps({}),
                                 content_type="application/json",
                                 HTTP_AUTHORIZATION=f"Bearer {token}").json()
        self.assertEqual(body["volume_14d"][-1], 2500000.0)

    def test_admin_buckets_by_the_lagos_day(self):
        now = timezone.make_aware(datetime.combine(timezone.localdate(), time(0, 40))).astimezone(dt_timezone.utc)
        # 23:30 Lagos yesterday (22:30 UTC) belongs to yesterday's bar, not
        # today's — a UTC-midnight bucket put it in today's.
        self._row_at(now - timedelta(hours=1, minutes=10))
        token = _staff("chartadmin")
        with mock.patch("django.utils.timezone.now", return_value=now), \
             mock.patch("utility.providers.fx_quote", return_value={"success": False}):
            body = Client().get("/api/admin/bootstrap", HTTP_AUTHORIZATION=f"Bearer {token}").json()
        self.assertEqual(body["volume_14d"][-1], 0)
        self.assertGreater(body["volume_14d"][-2], 0)


class PartialBankReadTests(TestCase):
    def setUp(self):
        cache.clear()
        self.users = []
        for i in range(2):
            user, _ = make_user(f"0803333010{i}", f"partial{i}@zitch.app", balance="5000")
            Wallet.objects.filter(user=user).update(
                account_reference=wema_account_reference(user), account_number=f"012345678{i}")
            self.users.append(user)

    def test_a_partial_read_failure_alerts_and_names_the_wallets(self):
        def balance(account):
            if account.endswith("0"):
                return {"success": False}
            return {"success": True, "balance_naira": Decimal("5000")}

        with mock.patch("utility.wema.wema_live", return_value=True), \
             mock.patch("utility.wema.get_balance", side_effect=balance), \
             mock.patch("utility.alerts.alert") as alert:
            call_command("reconcile_balances", stdout=StringIO(), stderr=StringIO())
        alert.assert_called_once()
        self.assertIn("1 of 2", alert.call_args.args[0])
        self.assertEqual(alert.call_args.kwargs["sample"], [self.users[0].id])
