"""Old balance differences that were checked and left as they are stop emailing.

Only the exact amount is quiet: one naira more or less and the alert is back.
"""
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from wallet.known_differences import known_differences
from wallet.models import Wallet
from wallet.services import credit, wema_account_reference
from wallet.tests import make_user

OVER = "reconcile_balances: ledger exceeds"
UNDER = "reconcile_balances: bank NUBAN balance exceeds"
SHORTFALL = "settlement_report: SHORTFALL"
UNBACKED = "settlement_report: test balances"


def known(text):
    return override_settings(KNOWN_BALANCE_DIFFERENCES=text)


class SettingTests(SimpleTestCase):
    def test_each_entry_is_a_user_and_an_exact_amount(self):
        with known(" 29:-86.00, 30:18 ,31:494.00,"):
            self.assertEqual(known_differences(),
                             {29: Decimal("-86"), 30: Decimal("18"), 31: Decimal("494")})

    def test_an_entry_that_cannot_be_read_mutes_nothing(self):
        with known("29,abc:5,30:NaN,31:0,32:Infinity,33:1.00:2,34:7.50"), \
                self.assertLogs("wallet", "WARNING"):
            self.assertEqual(known_differences(), {34: Decimal("7.50")})

    def test_blank_is_nothing(self):
        with known(""):
            self.assertEqual(known_differences(), {})


@override_settings(VELOCITY_MAX_OUT_10MIN=0)
class KnownDifferenceAlertTests(TestCase):
    """The December 2026 picture: 18 over, 86 under, and 494 with no bank account."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.over, _ = make_user("08055550020", "over@example.test", balance="850.50")
        self.under, _ = make_user("08055550021", "under@example.test", balance="198.50")
        self.orphan, _ = make_user("08055550022", "none@example.test")
        self.bank = {"0123456781": "832.50", "0123456782": "284.50"}
        for user, number in ((self.over, "0123456781"), (self.under, "0123456782")):
            Wallet.objects.filter(user=user).update(
                account_number=number, account_reference=wema_account_reference(user))
        with mock.patch("utility.wema.wema_live", return_value=False):
            credit(self.orphan, Decimal("494.00"), "Test credit", reference="KNOWN-1")
        self.setting = f"{self.over.pk}:18.00,{self.under.pk}:-86.00,{self.orphan.pk}:494.00"

    def run_check(self, name, *args):
        def balance(number):
            return {"success": True, "balance_naira": Decimal(self.bank[number])}

        out = StringIO()
        with mock.patch("utility.wema.wema_live", return_value=True), \
                mock.patch("utility.wema.get_balance", side_effect=balance), \
                mock.patch("utility.alerts.alert") as alert:
            call_command(name, *args, stdout=out, stderr=out)
        return out.getvalue(), {c.args[0]: c.kwargs for c in alert.call_args_list}

    def sent(self, alerts, start):
        return next((kwargs for message, kwargs in alerts.items() if message.startswith(start)), None)

    def test_without_the_setting_all_four_alerts_are_sent(self):
        _out, balances = self.run_check("reconcile_balances")
        self.assertTrue(self.sent(balances, OVER) and self.sent(balances, UNDER))
        _out, report = self.run_check("settlement_report")
        self.assertTrue(self.sent(report, SHORTFALL) and self.sent(report, UNBACKED))

    def test_the_known_amounts_are_quiet_but_still_in_the_report(self):
        with known(self.setting):
            out, balances = self.run_check("reconcile_balances")
            report_out, report = self.run_check("settlement_report")
        self.assertEqual((balances, report), ({}, {}))
        self.assertIn("1 over / 1 under", out)
        self.assertIn("known", out)
        self.assertIn("POSITION -₦426.00 (SHORTFALL)", report_out)
        self.assertIn("UNBACKED 1 wallet(s) hold ₦494.00", report_out)

    def test_a_known_difference_that_moves_is_emailed_again(self):
        self.bank["0123456781"] = "831.50"
        with known(self.setting):
            _out, balances = self.run_check("reconcile_balances")
            _out, report = self.run_check("settlement_report")
        self.assertEqual(self.sent(balances, OVER)["sample"][0]["user"], self.over.pk)
        self.assertIsNone(self.sent(balances, UNDER))
        self.assertIsNotNone(self.sent(report, SHORTFALL))

    def test_another_customer_is_still_reported_beside_the_known_ones(self):
        other, _ = make_user("08055550023", "other@example.test", balance="100")
        Wallet.objects.filter(user=other).update(
            account_number="0123456783", account_reference=wema_account_reference(other))
        self.bank["0123456783"] = "60"
        with known(self.setting):
            _out, balances = self.run_check("reconcile_balances")
            _out, report = self.run_check("settlement_report")
        self.assertEqual([row["user"] for row in self.sent(balances, OVER)["sample"]], [other.pk])
        self.assertEqual(self.sent(report, SHORTFALL)["shortfall"], "466.00")

    def test_a_different_unbacked_amount_is_still_reported(self):
        with known(f"{self.orphan.pk}:493.00"):
            _out, report = self.run_check("settlement_report")
        self.assertEqual(self.sent(report, UNBACKED)["wallets"], 1)

    def test_the_strict_audit_still_fails_on_a_known_difference(self):
        with known(self.setting), self.assertRaises(SystemExit):
            self.run_check("reconcile_balances", "--fail-nonzero")
