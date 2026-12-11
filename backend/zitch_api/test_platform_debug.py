"""Regression tests for the platform-wide debug pass (Dec 2026).

Each test pins one bug that was reproduced before the fix.
"""
import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
# Modules, not classes: a test class imported by name is collected here as well.
from admin_api import test_operator_controls as operator_tests
from admin_api import tests as admin_tests
from utility import test_reconciliation_exit as reconcile_tests


def _only(cls):
    """Inherit a fixture class's setUp without re-running its inherited tests."""
    for name in [n for n in dir(cls) if n.startswith("test_") and n not in vars(cls)]:
        setattr(cls, name, None)
    return cls


class SigninAcceptsEveryPhoneFormat(TestCase):
    password = "Str0ng!Passw0rd#"

    def setUp(self):
        self.user = User.objects.create_user(username="08031234567", phone="08031234567",
                                             password=self.password, email="a@b.test")

    def test_international_and_spaced_forms_find_the_local_number(self):
        for ident in ("08031234567", "+2348031234567", "2348031234567", "0803 123 4567"):
            res = self.client.post("/api/sigin/", data=json.dumps(
                {"email_or_phone": ident, "password": self.password}),
                content_type="application/json")
            self.assertEqual(res.status_code, 200, (ident, res.content))

    def test_forgot_password_sends_a_code_for_the_international_form(self):
        with mock.patch("accounts.views.send_sms") as sms:
            res = self.client.post("/api/password/forgot/", data=json.dumps(
                {"email_or_phone": "+2348031234567"}), content_type="application/json")
        self.assertEqual(res.status_code, 200, res.content)
        sms.assert_called_once()
        self.assertEqual(sms.call_args.args[0], "08031234567")


class InboundQueueIsNotStalledByOneSender(TestCase):
    def test_other_senders_are_processed_behind_a_deferred_backlog(self):
        from whatsapp import jobs
        from whatsapp.models import WaMessageLog

        enc = jobs._encrypt({"is_text": True, "body": "", "silent": True})
        WaMessageLog.objects.create(
            wa_message_id="A0", msisdn="2348000000001", direction=WaMessageLog.IN, text="x",
            processing_payload=enc, processing_attempts=2,
            next_attempt_at=timezone.now() + timedelta(seconds=60))
        for i in range(1, 21):
            WaMessageLog.objects.create(wa_message_id=f"A{i}", msisdn="2348000000001",
                                        direction=WaMessageLog.IN, text="x", processing_payload=enc)
        other = WaMessageLog.objects.create(wa_message_id="B0", msisdn="2348000000002",
                                            direction=WaMessageLog.IN, text="x",
                                            processing_payload=enc)
        self.assertEqual(jobs.process_inbound_batch(20), 1)
        other.refresh_from_db()
        self.assertIsNotNone(other.processed_at)


class StructuringIsOneCasePerPattern(TestCase):
    def test_the_same_rows_do_not_open_a_new_case_each_day(self):
        from compliance import services
        from compliance.models import AmlCase
        from wallet.models import Transaction

        user = User.objects.create_user(username="u1", phone="08030000001", password="x")
        for i in range(3):
            Transaction.objects.create(user=user, service="Transfer to X", amount=Decimal("2600000"),
                                       direction=Transaction.OUT,
                                       transaction_status=Transaction.SUCCESS, reference=f"R{i}")
        start = timezone.now()
        opened = []
        for day in range(4):
            with mock.patch("django.utils.timezone.now", return_value=start + timedelta(days=day)):
                opened.append(services.scan_transactions()["structuring"])
        self.assertEqual(AmlCase.objects.filter(trigger="structuring").count(), 1)
        self.assertEqual(opened, [1, 0, 0, 0])


@_only
class FullWemaOutageRespectsFailIncomplete(reconcile_tests.UnconfiguredCronNamesTheCauseTests):
    @override_settings(WEMA_RECONCILE_FAIL_INCOMPLETE=False, WEMA=reconcile_tests._LIVE_WEMA)
    def test_paged_outage_does_not_also_fail_the_run(self):
        failed = dict(credited=0, windows=1, error_code="history_fetch_failed",
                      fetch_failed=True, backlog=False, diagnostic={})
        module = "utility.management.commands.reconcile_wema."
        with mock.patch(module + "wema_provisioned_wallets", return_value=[self.wallet]), \
             mock.patch(module + "reconcile_account_history", return_value=failed), \
             mock.patch("utility.alerts.alert") as page:
            call_command("reconcile_wema", account_recovery_limit=0, fail_incomplete=False,
                         stdout=StringIO(), stderr=StringIO())
        self.assertTrue(any("history fetches failed" in c.args[0] for c in page.call_args_list))

    @override_settings(WEMA_RECONCILE_FAIL_INCOMPLETE=True, WEMA=reconcile_tests._LIVE_WEMA)
    def test_outage_still_fails_when_no_channel_would_carry_it(self):
        failed = dict(credited=0, windows=1, error_code="history_fetch_failed",
                      fetch_failed=True, backlog=False, diagnostic={})
        module = "utility.management.commands.reconcile_wema."
        with mock.patch(module + "wema_provisioned_wallets", return_value=[self.wallet]), \
             mock.patch(module + "reconcile_account_history", return_value=failed), \
             mock.patch("utility.alerts.alert"), self.assertRaises(SystemExit):
            call_command("reconcile_wema", account_recovery_limit=0, fail_incomplete=True,
                         stdout=StringIO(), stderr=StringIO())


class JobFailureAlertsDedupeByKind(TestCase):
    def test_a_timeout_after_a_plain_failure_is_a_new_alert(self):
        from utility.alerts import _digest

        plain = _digest("Scheduled job reconcile_wema did not finish cleanly",
                        {"job": "reconcile_wema", "exit_code": 1, "dedupe": "1:False"})
        hung = _digest("Scheduled job reconcile_wema did not finish cleanly",
                       {"job": "reconcile_wema", "exit_code": 124, "dedupe": "124:True"})
        self.assertNotEqual(plain, hung)


@_only
class MaturitiesRunWhenSavingsIsUnavailable(admin_tests.AdminApiTests):
    def test_operator_gets_503_not_500(self):
        from savings.models import FixedSave

        FixedSave.objects.create(user=self.customer, principal=Decimal("1000"),
                                 interest=Decimal("10"), rate=Decimal("0.10"), duration_days=30,
                                 reference="FS-1", matures_at=timezone.now() - timedelta(days=1))
        with mock.patch("common.products.product_available", return_value=False):
            res, body = self.post("ops/maturities", self.finance_token)
        self.assertEqual(res.status_code, 503, body)
        self.assertEqual(body["code"], "product_unavailable")


@_only
class FeeFollowsATransferConfirmedAfterRefund(operator_tests.ReversalResolutionTests):
    def test_confirm_provider_success_takes_the_released_fee_again(self):
        from unittest.mock import patch

        from wallet.models import Transaction, Wallet
        from wallet.services import apply_wema_credit, debit, settle_or_refund
        from wallet.tests import make_user
        from wallet.transfer_fees import debit_transfer_fee, fee_reference
        from whatsapp.models import ApprovalRequest

        customer, _ = make_user("08077770019", "fee-race@zitch.app", balance="5000")
        payout = debit(customer, Decimal("1000"), "Transfer to X",
                       meta={"bank": "GTB", "recipient_account": "0123456789",
                             "transfer_fee": "10.75"},
                       reference="ZTRFFEERACE1")
        debit_transfer_fee(customer, payout, Decimal("10.75"))
        row = {"referenceId": "ALAT-FEE-RACE", "amount": "1000.00", "creditType": "Credit",
               "status": "Successfull", "narration": f"REFUND {payout.reference}"}
        with patch("utility.alerts.alert"):
            apply_wema_credit(Wallet.objects.get(user=customer), row, [payout.reference])
        self.assertEqual(Wallet.objects.get(user=customer).balance, Decimal("5000.00"))
        payout.refresh_from_db()
        self.assertEqual(settle_or_refund(payout, {"success": True, "status": "SUCCESSFUL"}),
                         "quarantined")
        requested = self.client.post(
            "/api/admin/txn/reversal-resolution",
            data=json.dumps({"reference": payout.reference, "evidence_reference": "ALAT-FEE-RACE",
                             "disposition": "confirm_provider_success",
                             "confirmed_amount": "1000.00",
                             "reason": "Provider trace confirms beneficiary received funds"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {operator_tests._admin_token(self.maker)}")
        self.assertEqual(requested.status_code, 200, requested.content)
        decided = self._decide(self.checker, requested.json()["approval_id"])
        self.assertEqual(decided.json()["status"], ApprovalRequest.EXECUTED)
        fee = Transaction.objects.get(reference=fee_reference(payout.reference))
        self.assertEqual(fee.transaction_status, Transaction.SUCCESS)
        self.assertEqual(Wallet.objects.get(user=customer).balance, Decimal("3989.25"))
