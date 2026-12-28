"""Customer problems reach the operator: crashes at once, everything else in a digest."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.signals import got_request_exception
from django.test import RequestFactory, TestCase

from common.http import id_type
from utility import customer_issues
from utility.models import CustomerIssue
from utility.schedule import job_named
from wallet.models import Transaction


class RecordTests(TestCase):
    def test_record_stores_after_commit(self):
        with self.captureOnCommitCallbacks(execute=True):
            customer_issues.record("chat_error", user_id=7, reference="R1", summary="x  y")
        issue = CustomerIssue.objects.get()
        self.assertEqual((issue.kind, issue.user_id, issue.summary), ("chat_error", 7, "x y"))

    def test_a_long_number_is_cut_to_its_last_four_and_the_log_has_no_summary(self):
        with self.captureOnCommitCallbacks(execute=True), self.assertLogs("zitch", "WARNING") as logs:
            customer_issues.record("chat_error", user_id=7, reference="ZT-9",
                                   summary="0123456789 and 08030000771 failed, NGN 1500000.00 to ADA")
        self.assertEqual(CustomerIssue.objects.get().summary,
                         "…6789 and …0771 failed, NGN 1500000.00 to ADA")
        self.assertEqual(logs.records[0].getMessage(),
                         "customer_issue kind=chat_error user_id=7 reference=ZT-9")

    def test_an_identity_log_line_holds_one_of_three_words(self):
        self.assertEqual([id_type(k) for k in ("bvn", "nin", "22200000001", "", None)],
                         ["bvn", "nin", "other", "other", "other"])

    def test_record_never_raises(self):
        with mock.patch("django.db.transaction.on_commit", side_effect=RuntimeError("db")):
            customer_issues.record("chat_error")  # must not raise

    def test_only_error_wording_is_recorded(self):
        with self.captureOnCommitCallbacks(execute=True):
            customer_issues.record_error_text("chat_error", "Your transfer was sent ✅")
            customer_issues.record_error_text("chat_error", "Something went wrong. Try again.")
        self.assertEqual(CustomerIssue.objects.count(), 1)


class FailedPaymentTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="issue-user")

    def _txn(self, reference, status=Transaction.PENDING):
        return Transaction.objects.create(user=self.user, service="Electricity",
                                          amount=Decimal("1500.00"), reference=reference,
                                          transaction_status=status)

    def test_a_payment_marked_failed_is_recorded(self):
        txn = self._txn("ZT-1")
        with self.captureOnCommitCallbacks(execute=True):
            txn.transaction_status = Transaction.FAILED
            txn.meta = {"failure": "Authentication Failed"}
            txn.save(update_fields=["transaction_status", "meta"])
        issue = CustomerIssue.objects.get()
        self.assertEqual(issue.kind, "payment_failed")
        self.assertEqual(issue.user_id, self.user.pk)
        self.assertEqual(issue.reference, "ZT-1")
        self.assertIn("Authentication Failed", issue.summary)

    def test_success_and_fee_rows_are_not_recorded(self):
        with self.captureOnCommitCallbacks(execute=True):
            txn = self._txn("ZT-2")
            txn.transaction_status = Transaction.SUCCESS
            txn.save(update_fields=["transaction_status"])
            self._txn("ZT-3-FEE", status=Transaction.FAILED)
        self.assertFalse(CustomerIssue.objects.exists())


class RequestCrashTests(TestCase):
    def test_a_crash_is_alerted_at_once_and_recorded(self):
        request = RequestFactory().get("/api/wallet/42/")
        with mock.patch("utility.alerts.alert") as alert, \
                self.captureOnCommitCallbacks(execute=True):
            try:
                raise KeyError("boom")
            except KeyError:
                got_request_exception.send(sender=None, request=request)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.kwargs["route"], "GET /api/wallet/#/")
        self.assertEqual(alert.call_args.kwargs["error"], "KeyError")
        self.assertEqual(CustomerIssue.objects.get().kind, "request_crash")


class DigestTests(TestCase):
    def test_new_issues_are_emailed_once(self):
        CustomerIssue.objects.create(kind="payment_failed", user_id=3, reference="ZT-9",
                                     summary="Electricity failed")
        CustomerIssue.objects.create(kind="chat_error", summary="chat: Something went wrong")
        with mock.patch("utility.management.commands.customer_issue_digest.alert") as alert:
            call_command("customer_issue_digest", stdout=mock.Mock())
            call_command("customer_issue_digest", stdout=mock.Mock())
        alert.assert_called_once()
        context = alert.call_args.kwargs
        self.assertEqual(context["issues"], 2)
        self.assertEqual(context["customers"], 1)
        self.assertIn("ZT-9", context["issue_1"])
        self.assertFalse(CustomerIssue.objects.filter(notified_at__isnull=True).exists())

    def test_nothing_new_sends_nothing(self):
        with mock.patch("utility.management.commands.customer_issue_digest.alert") as alert:
            call_command("customer_issue_digest", stdout=mock.Mock())
        alert.assert_not_called()

    def test_digest_is_scheduled(self):
        self.assertEqual(job_named("customer_issue_digest").every_minutes, 15)
