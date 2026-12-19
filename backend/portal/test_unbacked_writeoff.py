"""Console write-off of a test/staff balance with no bank account, and the
read-only bank-versus-ledger evidence lookup.

The write-off used to exist only as a management command, which needs a shell on
the server. The console offers the same thing, through the same function, held
for a second finance operator.
"""
from decimal import Decimal
from unittest.mock import patch

from accounts.models import AccessToken
from portal.tests import PortalTestCase, User, make_staff
from wallet.models import Transaction, Wallet
from wallet.services import credit, get_or_create_wallet
from whatsapp.models import ApprovalRequest, AuditLog

ACTION = "wallet.unbacked_balance_writeoff"


class UnbackedWriteOffConsoleTests(PortalTestCase):
    def setUp(self):
        super().setUp()
        self.maker_user = make_staff("wo-maker", role="finance")
        self.checker_user = make_staff("wo-checker", role="finance")
        self.support_user = make_staff("wo-support", role="support")
        self.maker = AccessToken.issue(self.maker_user, scope=AccessToken.ADMIN).key
        self.checker = AccessToken.issue(self.checker_user, scope=AccessToken.ADMIN).key
        self.support = AccessToken.issue(self.support_user, scope=AccessToken.ADMIN).key
        self.customer = User.objects.create(username="wo-staff-test", phone="08012340031",
                                            email="wo-staff-test@zitch.test")
        get_or_create_wallet(self.customer)
        credit(self.customer, Decimal("494.00"), "Wallet funding", reference="OLD-RAIL-CR-31")
        # Detached from its old provider: money on the ledger, no bank account behind it.
        Wallet.objects.filter(user=self.customer).update(account_number="")

    def _balance(self):
        return Wallet.objects.get(user=self.customer).balance

    def _request(self, token=None, **overrides):
        body = {"user_id": self.customer.pk, "amount": "494.00",
                "reason": "staff test account, confirmed by ops lead",
                "confirm_test_account": True, **overrides}
        return self.post("txn/unbacked-writeoff", body, token=token or self.maker)

    def _decide(self, approval_id, token, approve=True):
        return self.post("approvals-decide", {"id": approval_id, "approve": approve,
                                              "note": "checked"}, token=token)

    def test_finance_sees_the_balance_and_what_built_it(self):
        response = self.post("txn/unbacked-balances", token=self.maker)
        self.assertEqual(response.status_code, 200, response.content)
        case = next(c for c in response.json()["cases"] if c["user_id"] == self.customer.pk)
        self.assertEqual(case["balance"], "494.00")
        self.assertEqual(case["origins"], {"other": "494.00"})
        self.assertTrue(case["ledger_agrees"])
        self.assertFalse(case["pending_transaction"])
        self.assertIsNone(case["pending_approval_id"])

    def test_only_money_roles_can_list_request_or_read_evidence(self):
        self.assertEqual(self.post("txn/unbacked-balances", token=self.support).status_code, 403)
        self.assertEqual(self._request(token=self.support).status_code, 403)
        self.assertEqual(self.post("recon/evidence", {"user_id": self.customer.pk},
                                   token=self.support).status_code, 403)
        self.assertEqual(self.post("txn/unbacked-balances").status_code, 401)

    def test_a_request_moves_nothing_until_a_second_operator_approves(self):
        response = self._request()
        self.assertEqual(response.status_code, 200, response.content)
        approval_id = response.json()["approval_id"]
        self.assertEqual(self._balance(), Decimal("494.00"))
        self.assertFalse(Transaction.objects.filter(service="Test balance written off").exists())
        self.assertTrue(AuditLog.objects.filter(action="wallet.unbacked_writeoff_requested").exists())

        listed = self.post("txn/unbacked-balances", token=self.maker).json()["cases"]
        self.assertEqual(listed[0]["pending_approval_id"], approval_id)
        queue = self.post("approvals", token=self.checker).json()["rows"]
        row = next(r for r in queue if r["id"] == approval_id)
        self.assertEqual(row["action"], ACTION)
        self.assertEqual(row["payload"]["amount"], "494.00")
        self.assertEqual(row["payload"]["user_id"], self.customer.pk)
        self.assertEqual(row["payload"]["origins"], {"other": "494.00"})

        # The maker cannot approve their own write-off.
        self.assertEqual(self._decide(approval_id, self.maker).status_code, 409)
        self.assertEqual(self._balance(), Decimal("494.00"))

        decided = self._decide(approval_id, self.checker)
        self.assertEqual(decided.status_code, 200, decided.content)
        self.assertEqual(decided.json()["status"], ApprovalRequest.EXECUTED)
        self.assertEqual(self._balance(), Decimal("0.00"))
        row = Transaction.objects.get(service="Test balance written off")
        self.assertEqual((row.direction, row.transaction_status, row.amount),
                         (Transaction.OUT, Transaction.SUCCESS, Decimal("494.00")))
        self.assertEqual(row.meta["approval_id"], approval_id)
        self.assertEqual(row.meta["requested_by"], self.maker_user.pk)
        self.assertEqual(row.meta["approved_by"], self.checker_user.pk)
        self.assertEqual(row.meta["operator_reference"], "staff test account, confirmed by ops lead")
        audit = AuditLog.objects.get(action="wallet.unbacked_balance_written_off")
        self.assertEqual(audit.actor_id, str(self.checker_user.pk))
        # It no longer appears as a shortfall.
        cases = self.post("txn/unbacked-balances", token=self.maker).json()["cases"]
        self.assertNotIn(self.customer.pk, [c["user_id"] for c in cases])

    def test_a_rejected_request_writes_off_nothing(self):
        approval_id = self._request().json()["approval_id"]
        self.assertEqual(self._decide(approval_id, self.checker, approve=False).json()["status"],
                         ApprovalRequest.REJECTED)
        self.assertEqual(self._balance(), Decimal("494.00"))

    def test_the_maker_must_confirm_and_explain(self):
        self.assertEqual(self._request(confirm_test_account=False).status_code, 400)
        self.assertEqual(self._request(confirm_test_account="true").status_code, 400)
        self.assertEqual(self._request(reason="test").status_code, 400)
        self.assertEqual(self._request(reason="x" * 161).status_code, 400)
        self.assertEqual(self._request(user_id=True).status_code, 400)
        self.assertFalse(ApprovalRequest.objects.filter(action=ACTION).exists())

    def test_a_reason_over_two_lines_is_kept_as_one_line(self):
        response = self._request(reason="staff test account,\n\tconfirmed by ops lead")
        self.assertEqual(response.status_code, 200, response.content)
        request = ApprovalRequest.objects.get(pk=response.json()["approval_id"])
        self.assertEqual(request.payload["operator_reference"],
                         "staff test account, confirmed by ops lead")

    def test_the_amount_must_be_the_balance_now(self):
        response = self._request(amount="400.00")
        self.assertEqual(response.status_code, 409)
        self.assertIn("494.00", response.json()["message"])
        self.assertFalse(ApprovalRequest.objects.filter(action=ACTION).exists())

    def test_a_wallet_with_a_bank_account_is_not_written_off(self):
        Wallet.objects.filter(user=self.customer).update(account_number="0123456789")
        self.assertEqual(self._request().status_code, 409)
        self.assertEqual(self._balance(), Decimal("494.00"))

    def test_a_balance_that_moves_after_the_request_is_refused_at_approval(self):
        approval_id = self._request().json()["approval_id"]
        credit(self.customer, Decimal("6.00"), "Wallet funding", reference="LATE-CR-31")
        decided = self._decide(approval_id, self.checker).json()
        self.assertEqual(decided["status"], ApprovalRequest.FAILED)
        self.assertIn("500.00", decided["result"]["error"])
        self.assertEqual(self._balance(), Decimal("500.00"))
        self.assertFalse(Transaction.objects.filter(service="Test balance written off").exists())

    def test_a_pending_transaction_blocks_approval(self):
        approval_id = self._request().json()["approval_id"]
        Transaction.objects.create(user=self.customer, amount=Decimal("0.01"),
                                   direction=Transaction.OUT, service="Airtime",
                                   reference="PEND-WO-31", transaction_status=Transaction.PENDING)
        decided = self._decide(approval_id, self.checker).json()
        self.assertEqual(decided["status"], ApprovalRequest.FAILED)
        self.assertEqual(self._balance(), Decimal("494.00"))

    def test_resubmitting_the_same_request_does_not_queue_it_twice(self):
        first = self._request().json()["approval_id"]
        again = self._request()
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["approval_id"], first)
        different = self._request(reason="another reason for the same wallet")
        self.assertEqual(different.status_code, 409)
        self.assertEqual(ApprovalRequest.objects.filter(action=ACTION).count(), 1)

    def test_the_console_and_the_command_post_the_same_single_write_off(self):
        from io import StringIO

        from django.core.management import call_command

        approval_id = self._request().json()["approval_id"]
        self._decide(approval_id, self.checker)
        out = StringIO()
        call_command("write_off_unbacked_balance", "--user-id", str(self.customer.pk),
                     "--amount", "494.00", "--operator-reference",
                     "staff test account, confirmed by ops lead", "--apply", stdout=out)
        self.assertIn('"already_posted": true', out.getvalue())
        self.assertEqual(Transaction.objects.filter(service="Test balance written off").count(), 1)


class ReconciliationEvidenceConsoleTests(PortalTestCase):
    def setUp(self):
        super().setUp()
        self.staff = make_staff("ev-finance", role="finance")
        self.token = AccessToken.issue(self.staff, scope=AccessToken.ADMIN).key
        self.customer = User.objects.create(username="ev-customer", phone="08012340029",
                                            email="Ev.Customer@zitch.test")
        get_or_create_wallet(self.customer)
        Wallet.objects.filter(user=self.customer).update(account_number="")

    def _evidence(self, customer, **body):
        return self.post("recon/evidence", {"customer": customer, **body}, token=self.token)

    def test_a_wallet_without_a_bank_account_reports_so_and_is_audited(self):
        response = self.post("recon/evidence", {"user_id": self.customer.pk, "days": 7},
                             token=self.token)
        self.assertEqual(response.status_code, 200, response.content)
        report = response.json()["report"]
        self.assertEqual(report["status"], "no_bank_account")
        self.assertEqual(report["matched_by"], "user_id")
        self.assertTrue(report["read_only"])
        audit = AuditLog.objects.get(action="wallet.reconciliation_evidence_viewed")
        self.assertEqual(audit.after, {"days": 7, "matched_by": "user_id",
                                       "status": "no_bank_account"})

    def test_a_customer_is_found_by_user_id_phone_or_email(self):
        for typed, matched_by in ((str(self.customer.pk), "user_id"),
                                  ("08012340029", "phone"), ("2348012340029", "phone"),
                                  ("+234 801 234 0029", "phone"), ("8012340029", "phone"),
                                  ("(0801) 234-0029", "phone"),
                                  ("ev.customer@ZITCH.test", "email")):
            response = self._evidence(typed, days=7)
            self.assertEqual(response.status_code, 200, (typed, response.content))
            report = response.json()["report"]
            self.assertEqual(report["user_id"], self.customer.pk, typed)
            self.assertEqual(report["matched_by"], matched_by, typed)
        # The audit names the user, never what the operator typed.
        for row in AuditLog.objects.filter(action="wallet.reconciliation_evidence_viewed"):
            self.assertNotIn("0029", str(row.after))
            self.assertNotIn("zitch.test", str(row.after).lower())

    def test_no_match_two_matches_and_bad_input_are_refused(self):
        self.assertEqual(self._evidence("987654").status_code, 404)
        self.assertEqual(self._evidence("08099999999").status_code, 404)
        self.assertEqual(self._evidence("nobody@zitch.test").status_code, 404)
        twin = User.objects.create(username="ev-twin", phone="2348055550001")
        get_or_create_wallet(twin)
        other = User.objects.create(username="ev-other", phone="08055550001")
        get_or_create_wallet(other)
        ambiguous = self._evidence("08055550001")
        self.assertEqual(ambiguous.status_code, 409)
        self.assertIn("user id", ambiguous.json()["message"].lower())
        for bad in ("", "abc", "0123", "12345678901234567", "080-ABC", True, None, 7.5,
                    "a\x00b@zitch.test"):
            response = self.post("recon/evidence", {"customer": bad}, token=self.token)
            self.assertEqual(response.status_code, 400, bad)

    def test_up_to_ninety_days(self):
        self.assertEqual(self._evidence(str(self.customer.pk), days=90).status_code, 200)
        self.assertEqual(self._evidence(str(self.customer.pk)).json()["report"]["status"],
                         "no_bank_account")
        for days in (0, 91, "30", True, 7.5):
            response = self._evidence(str(self.customer.pk), days=days)
            self.assertEqual(response.status_code, 400, days)

    def test_the_customers_ledger_entries_for_the_same_days_are_listed(self):
        from datetime import timedelta

        from django.utils import timezone

        from wallet.services import debit

        Wallet.objects.filter(user=self.customer).update(
            created=timezone.now() - timedelta(days=200))
        credit(self.customer, Decimal("300.00"), "Wallet funding", reference="EV-CR-1")
        debit(self.customer, Decimal("55.00"), "MTN Airtime", reference="ZTCHEV55AIRTIME",
              enforce_limits=False)
        # Ledger rows cannot be edited after the fact (PostgreSQL enforces it),
        # so the older entry is written as if 40 days ago.
        with patch("django.utils.timezone.now",
                   return_value=timezone.now() - timedelta(days=40)):
            credit(self.customer, Decimal("10.00"), "Wallet funding", reference="EV-CR-OLD")
        report = self._evidence("08012340029", days=30).json()["report"]
        entries = report["ledger_entries"]
        self.assertEqual([e["reference"] for e in entries], ["ZTCHEV55AIRTIME", "EV-CR-1"])
        airtime = entries[0]
        self.assertEqual((airtime["direction"], airtime["amount"], airtime["category"]),
                         ("out", "55.00", "airtime"))
        self.assertEqual(airtime["date"], timezone.localdate().isoformat())
        self.assertFalse(report["ledger_entries_truncated"])
        self.assertNotIn("meta", airtime)
        wider = self._evidence("08012340029", days=90).json()["report"]["ledger_entries"]
        self.assertIn("EV-CR-OLD", [e["reference"] for e in wider])

    def test_a_failure_is_reported_without_its_text(self):
        with patch("wallet.management.commands.reconciliation_evidence.build_evidence",
                   side_effect=RuntimeError("https://bank.example/secret-path?acct=0123")):
            response = self.post("recon/evidence", {"user_id": self.customer.pk},
                                 token=self.token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["report"]["status"], "evidence_collection_failed")
        self.assertNotIn(b"secret-path", response.content)
