"""Regression tests for the fourth audit round (12 Dec 2026).

Each test names the request that used to fail and what it answers now.
"""
import importlib.util
import json
import re
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase, override_settings

from accounts.models import AccessToken
from common.http import parse_amount
from wallet.models import SettlementFunding, Transaction, Wallet
from wallet.tests import make_user

ROW = {"title": "Transfer", "when": "12 Dec 2026, 10:00", "sign": "-", "amount": "1,000.00",
       "status": "Successful", "reference": "ZTCH000000000001"}


def _statement(count):
    from whatsapp.receipt import render_statement_pdf
    return render_statement_pdf(
        [ROW] * count, balance="5,000.00", generated="12 Dec 2026", heading="",
        holder="A B", account="0123456789", period="Nov 2026", address="")


def _page_count(pdf):
    return int(re.findall(rb"/Count (\d+)", pdf)[-1])


class StatementPdfPagesTests(SimpleTestCase):
    def test_a_short_statement_is_one_page(self):
        self.assertEqual(_page_count(_statement(20)), 1)

    def test_a_long_statement_continues_on_further_pages(self):
        self.assertEqual(_page_count(_statement(45)), 3)

    def test_no_page_is_taller_than_its_row_limit(self):
        from whatsapp import receipt

        heights = []
        original = receipt._statement_page

        def spy(*args, **kwargs):
            image = original(*args, **kwargs)
            heights.append(image.size[1])
            return image

        with mock.patch.object(receipt, "_statement_page", spy):
            _statement(61)
        # 61 rows used to be one image 61 rows tall; the tallest page now holds 20.
        self.assertEqual(len(heights), 4)
        self.assertEqual(max(heights), heights[0])
        self.assertLess(heights[-1], heights[0])

    def test_an_empty_statement_still_renders(self):
        self.assertEqual(_page_count(_statement(0)), 1)


class ParseAmountTests(SimpleTestCase):
    def test_an_amount_that_rounds_down_to_nothing_is_refused(self):
        self.assertIsNone(parse_amount("0.004"))
        self.assertEqual(parse_amount("0.019"), Decimal("0.01"))

    def test_an_amount_too_large_for_the_ledger_is_refused(self):
        self.assertIsNone(parse_amount("1000000000000"))
        self.assertIsNone(parse_amount("1e25"))
        self.assertEqual(parse_amount("999999999999.99"), Decimal("999999999999.99"))


class TypedBodyTests(TestCase):
    def setUp(self):
        users = get_user_model()
        self.user = users.objects.create_user(
            username="08019990001", phone="08019990001", email="a@zitch.test")
        self.user.set_transaction_pin("482917")
        self.user.save()
        users.objects.create_user(username="08019990002", phone="08019990002")
        self.token = AccessToken.issue(self.user).key
        self.wallet, _ = Wallet.objects.get_or_create(user=self.user)
        self.client = Client(raise_request_exception=False)

    def post(self, url, raw=None, **body):
        return self.client.post(
            url, data=raw if raw is not None else json.dumps(body),
            content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {self.token}")

    def test_a_recipient_that_is_not_text_is_not_a_server_error(self):
        self.assertLess(self.post("/api/transfer/resolve/", identifier=8019990002).status_code, 500)
        self.assertLess(self.post("/api/transfer/resolve/", identifier=["x"]).status_code, 500)
        response = self.post("/api/transfer/send/", identifier=8019990002, amount="100",
                             idempotency_key="k1", transaction_pin="482917")
        self.assertLess(response.status_code, 500)

    def test_an_enormous_funding_amount_is_refused(self):
        for index, amount in enumerate(("1000000000000000", "1e25")):
            response = self.post("/api/fund/initialize/", amount=amount, idempotency_key=f"f{index}")
            self.assertEqual(response.status_code, 400, amount)

    def test_a_recipient_id_that_is_not_a_number_is_not_found(self):
        for raw in ('{"beneficiary_id": Infinity}', '{"beneficiary_id": 1e400}',
                    '{"beneficiary_id": 1.5}', '{"beneficiary_id": true}'):
            response = self.post("/api/transfers/beneficiaries/delete/", raw=raw)
            self.assertEqual(response.status_code, 404, raw)

    def test_the_bank_statement_ignores_a_date_that_is_not_one(self):
        Wallet.objects.filter(pk=self.wallet.pk).update(account_number="0123456789")
        with mock.patch("utility.wema.get_transactions",
                        return_value={"success": True, "transactions": []}) as fetch:
            self.assertEqual(self.post("/api/wallet/statement/", **{"from": 20260101}).status_code, 200)
            self.assertEqual(self.post("/api/wallet/statement/", to="2026-99-99").status_code, 200)
        for call in fetch.call_args_list:
            for value in call.args[1:3]:
                self.assertRegex(value, r"^\d{4}-(0\d|1[0-2])-([0-2]\d|3[01])$")


class StatementLimitTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="08019990003", phone="08019990003", email="s@zitch.test")
        Wallet.objects.get_or_create(user=self.user)
        self.token = AccessToken.issue(self.user).key

    def add(self, count):
        Transaction.objects.bulk_create([Transaction(
            user=self.user, service="Airtime MTN", amount=Decimal("100"),
            direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
            reference=f"T{index:06d}") for index in range(count)])

    def request(self, file_type):
        return self.client.post(
            "/api/wallet/statement/request/", data=json.dumps({"file_type": file_type}),
            content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {self.token}")

    @mock.patch("utility.providers.send_email", return_value={"success": True})
    def test_a_period_past_the_limit_is_refused_not_cut_short(self, send_email):
        self.add(1001)
        response = self.request("excel")
        self.assertEqual(response.status_code, 400)
        self.assertIn("shorter date range", response.json()["message"])
        send_email.assert_not_called()

    @mock.patch("utility.providers.send_email", return_value={"success": True})
    def test_a_period_at_the_limit_is_sent_whole(self, send_email):
        self.add(1000)
        response = self.request("excel")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 1000)

    @mock.patch("utility.providers.send_email", return_value={"success": True})
    def test_a_pdf_too_long_to_attach_points_to_excel(self, send_email):
        self.add(301)
        response = self.request("pdf")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Excel", response.json()["message"])
        send_email.assert_not_called()
        self.assertEqual(self.request("excel").status_code, 200)


class SignatureHeaderTests(TestCase):
    """A header that is not ASCII used to raise inside the comparison."""

    def setUp(self):
        self.client = Client(raise_request_exception=False)

    def test_whatsapp_refuses_it(self):
        live = {**settings.WHATSAPP, "MODE": "live", "TOKEN": "t", "PHONE_NUMBER_ID": "1",
                "APP_SECRET": "appvalue"}
        with override_settings(WHATSAPP=live):
            for url in ("/webhooks/whatsapp", "/webhooks/whatsapp/flow"):
                response = self.client.post(url, data="{}", content_type="application/json",
                                            HTTP_X_HUB_SIGNATURE_256="sha256=\xe9")
                self.assertLess(response.status_code, 500, url)
                self.assertGreaterEqual(response.status_code, 400, url)

    def test_the_bank_link_webhook_refuses_it(self):
        with override_settings(MONO={**settings.MONO, "WEBHOOK_SECRET": "monovalue"}):
            response = self.client.post("/api/banklink/webhook/", data="{}",
                                        content_type="application/json",
                                        HTTP_MONO_WEBHOOK_SECRET="\xe9")
        self.assertIn(response.status_code, (400, 401, 403))


class WhatsAppShapeTests(SimpleTestCase):
    def test_parts_that_are_not_lists_yield_nothing(self):
        from whatsapp import views

        for event in ({"entry": 1}, {"entry": [{"changes": 1}]},
                      {"entry": [{"changes": [{"value": {"messages": 1, "statuses": "x"}}]}]}):
            self.assertEqual(list(views._iter_messages(event)), [])
            self.assertEqual(list(views._iter_statuses(event)), [])

    @override_settings(WHATSAPP={**settings.WHATSAPP, "MODE": "live", "PHONE_NUMBER_ID": "1"})
    def test_metadata_that_is_not_an_object_is_not_ours(self):
        from whatsapp import views

        with mock.patch.object(views, "wa_live", return_value=True):
            self.assertFalse(views._live_metadata_valid(
                {"entry": [{"changes": [{"value": {"metadata": 1}}]}]}))


TOKEN = "s3cr3t-callback-value"
WEMA_CALLBACKS = {
    "BASE_URL": "https://apiplayground.alat.ng", "CHANNEL_ID": "chan-1",
    "KEYS": {"wallet": "subkey"}, "SECURITY_INFO": "", "SIMULATION": False,
    "CALLBACK_TOKEN": TOKEN, "CALLBACK_TOKEN_PREV": "", "CALLBACK_ENFORCE_IPS": False,
    "CALLBACK_IPS": ["135.236.18.76"], "AUTH_MAX_AGE": 900, "AUTH_REQUIRE_SECURITY_INFO": False,
}


@override_settings(WEMA=WEMA_CALLBACKS)
class CallbackValueNotLoggedTests(TestCase):
    def setUp(self):
        self.client = Client(raise_request_exception=False)

    def test_a_handler_error_does_not_log_the_path(self):
        body = json.dumps({"requestType": 2, "data": {
            "nuban": "0123456789", "type": 1, "nubanStatus": "Active",
            "phoneNumber": "08011112222"}})
        with self.assertLogs("zitch.security", level="ERROR") as logs, \
                mock.patch("wallet.wema_callbacks._resolve_user", side_effect=RuntimeError("boom")):
            response = self.client.post(f"/webhooks/wema/account/{TOKEN}", data=body,
                                        content_type="application/json")
        self.assertEqual(response.status_code, 500)
        self.assertTrue(logs.records)
        for record in logs.records:
            self.assertNotIn(TOKEN, record.getMessage())

    def test_the_formatter_removes_it_from_any_line(self):
        import logging

        from common.logging import RedactingFormatter

        record = logging.LogRecord(
            "django.request", logging.ERROR, __file__, 1,
            "Internal Server Error: %s", (f"/webhooks/wema/address/{TOKEN}",), None)
        self.assertNotIn(TOKEN, RedactingFormatter("%(message)s").format(record))

    def test_the_access_log_drops_the_last_segment(self):
        spec = importlib.util.spec_from_file_location(
            "gunicorn_conf_under_test", str(settings.BASE_DIR / "gunicorn.conf.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for path in ("/webhooks/wema/authorize/VALUE9", "/webhooks/wema/address/VALUE9",
                     "/webhooks/wema/face/VALUE9", "/wa/face/VALUE9", "/a/VALUE9", "/s/VALUE9"):
            line = module._CREDENTIAL_PATH.sub(r"\1[redacted]", f"POST {path} HTTP/1.1")
            self.assertNotIn("VALUE9", line, path)
        # An ordinary route that merely ends the same way is left alone.
        line = module._CREDENTIAL_PATH.sub(r"\1[redacted]", "GET /api/s/keep HTTP/1.1")
        self.assertIn("keep", line)

    def test_an_impossible_notification_date_is_still_answered(self):
        user, _ = make_user("08010000009", "n@zitch.test")
        Wallet.objects.filter(user=user).update(account_number="0123456789",
                                                account_reference="ZW-x")
        for value in ("2026-02-30", "0001-01-01", "2026-13-01T00:00:00", "9999-12-31"):
            with mock.patch("wallet.services.wema_provisioned_wallets",
                            return_value=Wallet.objects.all()), \
                    mock.patch("wallet.reconciliation.reconcile_recent_credits",
                               return_value=(0, "")) as reconcile:
                response = self.client.post(
                    f"/webhooks/wema/notification/{TOKEN}",
                    data=json.dumps({"accountNumber": "0123456789", "transactionType": "Credit",
                                     "transactionDate": value}),
                    content_type="application/json")
            self.assertEqual(response.status_code, 200, value)
            if reconcile.called:
                start, end = reconcile.call_args.args[1:3]
                self.assertLessEqual(end - start, timedelta(days=3))

    def test_a_body_nested_past_the_parser_is_a_bad_body(self):
        response = self.client.post(f"/webhooks/wema/notification/{TOKEN}", data="[" * 50000,
                                    content_type="application/json")
        self.assertLess(response.status_code, 500)


class PausedRefundTests(TestCase):
    """A refund of money already collected is not new business."""

    def setUp(self):
        from utility.test_vtpass import CREDENTIALS

        self.vtpass = {**CREDENTIALS, "MODE": "live", "SETTLEMENT_ACCOUNT": "0120000001",
                       "SETTLEMENT_ACCOUNT_NAME": "Zitch Test", "SETTLEMENT_BANK_CODE": "000017",
                       "WEMA_APPROVAL_REFERENCE": "test-approval"}
        self.wema = {**settings.WEMA, "SOURCE_ACCOUNT": "0120000001"}
        self.user, _ = make_user("08010000003", "vtpasspause@zitch.test", balance="19000")
        Wallet.objects.filter(user=self.user).update(account_number="0120000002")
        state = {"stage": "refund_due", "request_id": "202612121200abc", "source": "0120000002",
                 "destination": "0120000001", "approval": "test-approval",
                 "body": {"serviceID": "mtn", "phone": "08011111111", "amount": "1000"}}
        self.txn = Transaction.objects.create(
            user=self.user, amount=Decimal("1000"), service="Airtime - MTN",
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHVTPASS789", currency="NGN",
            meta={"vas_rail": "vtpass", "vtpass_mode": "live", "reconcile": True,
                  "vtpass_checkout": state})

    def state(self):
        return Transaction.objects.get(pk=self.txn.pk).meta["vtpass_checkout"]

    def test_the_refund_is_sent_to_the_bank_while_paused(self):
        from utility import vtpass_checkout

        with self.settings(VAS_PROVIDER="vtpass", VTPASS=self.vtpass, WEMA=self.wema,
                           WEMA_PARTNERSHIP_MODE="paused"), \
                mock.patch("utility.wema.wema_live", return_value=True), \
                mock.patch("utility.wema.refund_collected_order",
                           return_value={"success": False, "pending": True}) as refund, \
                mock.patch("utility.wema.confirm_credit_status",
                           return_value={"success": False, "pending": True}), \
                mock.patch("utility.wema.credit_wallet") as guarded:
            for _ in range(7):
                vtpass_checkout.reconcile(self.txn.reference)
        refund.assert_called_once()
        guarded.assert_not_called()
        self.assertEqual(self.state()["stage"], "refunding")
        self.assertFalse(self.state().get("refund_attempts"))
        self.assertEqual(list(SettlementFunding.objects.values_list("status", flat=True)),
                         [SettlementFunding.PENDING])

    def test_our_own_pause_answer_is_not_counted_as_a_bank_refusal(self):
        from utility import vtpass_checkout, wema

        with self.settings(WEMA_PARTNERSHIP_MODE="paused"):
            blocked = wema._partnership_archive_result()
        self.assertEqual(blocked["code"], "partnership_archived")
        with mock.patch.object(vtpass_checkout, "_refund_refused") as refused:
            vtpass_checkout._after_refund(self.txn, blocked, "ZVRFABC")
        refused.assert_not_called()

    def test_the_guarded_call_still_stops_new_credits_while_paused(self):
        from utility import wema

        with self.settings(WEMA_PARTNERSHIP_MODE="paused"), \
                mock.patch("utility.wema._post") as post:
            result = wema.credit_wallet(Decimal("10"), "REF1", "note",
                                        destination_account="0120000002")
        self.assertEqual(result["code"], "partnership_archived")
        post.assert_not_called()
