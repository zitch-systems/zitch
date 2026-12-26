"""The statement-coverage alert must say who is held and how to clear it.

It used to carry only a count (wallets=1) and repeated every six hours for days:
the email gave no wallet, no customer and no command, so nobody could act on it.
"""
from io import StringIO
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from utility.management.commands.reconcile_wema import coverage_review_context
from wallet.models import Wallet
from wallet.tests import make_user


@override_settings(WEMA_RECONCILE_FAIL_INCOMPLETE=False)
class CoverageAlertTests(TestCase):
    def setUp(self):
        cache.clear()
        user, _ = make_user("08033331777", "coverage-alert@example.test")
        self.wallet = Wallet.objects.get(user=user)
        self.wallet.pnd_lifted = True
        self.wallet.save(update_fields=["pnd_lifted"])

    def coverage_alerts(self, error_code):
        report = dict(credited=0, windows=1, error_code=error_code, fetch_failed=False,
                      backlog=False, diagnostic={})
        with patch("utility.management.commands.reconcile_wema.wema_provisioned_wallets",
                   return_value=[self.wallet]), \
             patch("utility.management.commands.reconcile_wema.reconcile_account_history",
                   return_value=report), \
             patch("utility.alerts.alert") as alert:
            call_command("reconcile_wema", account_recovery_limit=0,
                         stdout=StringIO(), stderr=StringIO())
        return [c for c in alert.call_args_list if "statement coverage" in c.args[0]]

    def test_opening_review_names_the_customer_and_the_approval_command(self):
        sent = self.coverage_alerts("history_opening_review")
        self.assertEqual(len(sent), 1)
        context = sent[0].kwargs
        self.assertEqual(context["wallets"], 1)
        self.assertEqual(context["blocked"],
                         f"wallet {self.wallet.pk} (user {self.wallet.user_id}): "
                         "history_opening_review")
        self.assertIn(f"approve_opening_balance --user-id {self.wallet.user_id} ",
                      context["next_step"])
        self.assertIn("--apply only when", context["next_step"])
        self.assertEqual(context["dedupe"], f"statement-coverage:{self.wallet.pk}")

    def test_other_coverage_failures_point_to_the_evidence_report(self):
        context = self.coverage_alerts("history_credit_not_accounted")[0].kwargs
        self.assertIn(f"reconciliation_evidence --user-ids {self.wallet.user_id}",
                      context["next_step"])
        self.assertNotIn("approve_opening_balance", context["next_step"])

    def test_a_known_account_waiting_for_its_opening_review_is_quiet(self):
        with override_settings(KNOWN_BALANCE_DIFFERENCES=f"{self.wallet.user_id}:-86.00"):
            self.assertEqual(self.coverage_alerts("history_opening_review"), [])
            self.assertEqual(len(self.coverage_alerts("history_credit_not_accounted")), 1)

    def test_no_alert_when_nothing_is_blocked(self):
        self.assertEqual(self.coverage_alerts(""), [])


class CoverageContextTests(SimpleTestCase):
    def test_mixed_reasons_get_their_own_step_and_a_stable_identity(self):
        rows = [(40, 31, "history_credit_not_accounted"), (27, 29, "history_opening_review"),
                (12, 30, "retired_funding_account"), (27, 29, "history_opening_review")]
        context = coverage_review_context(rows)
        self.assertEqual(context["blocked"],
                         "wallet 12 (user 30): retired_funding_account; "
                         "wallet 27 (user 29): history_opening_review; "
                         "wallet 40 (user 31): history_credit_not_accounted")
        self.assertIn("approve_opening_balance --user-id 29 ", context["next_step"])
        self.assertIn("reconciliation_evidence --user-ids 30,31", context["next_step"])
        # The same wallets in any order are the same incident; a new one is not.
        self.assertEqual(context["dedupe"], "statement-coverage:12,27,40")
        self.assertEqual(coverage_review_context(list(reversed(rows)))["dedupe"],
                         context["dedupe"])
        self.assertNotEqual(coverage_review_context(rows[:2])["dedupe"], context["dedupe"])

    def test_the_evidence_command_stays_within_its_twenty_user_limit(self):
        rows = [(n, 1000 + n, "history_apply_failed") for n in range(30)]
        step = coverage_review_context(rows)["next_step"]
        ids = step.split("--user-ids ")[1].split("`")[0]
        self.assertEqual(len(ids.split(",")), 20)
