"""Electricity, end to end, once Wema profiled bill payments (27 November 2026).

Until then every PayBill was refused at the bank's authentication step. With
that cleared, three gaps were left between "the bank accepted the bill" and
"the customer can use what they paid for":

* App electricity and cable sent PayBill a blank customer phone number and name.
  WhatsApp sent both. The bank refuses blank contact fields ("'Customer Email'
  must not be empty" was seen in production), and the biller sends the token to
  that phone.
* PayBill answers "pending" and the bank reports the outcome later, through the
  transaction callback. Nothing read a meter token from that callback, so a
  prepaid purchase settled with no token on the alert, the receipt or the app.
* Nobody was told when a paid prepaid meter had no token.
"""
import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from utility import wema
from utility.models import WemaBiller
from utility.providers import vtu_purchase
from utility.test_wema_billers import WEMA_ON
from wallet.models import BankHistoryCheckpoint, Transaction
from wallet.services import debit, get_or_create_wallet, prepaid_meters_without_token
from wallet.test_wema_callbacks import TOKEN, WEMA_CB
from wallet.tests import make_transaction_at, make_user

METER_TOKEN = "1234-5678-9012-3456-7890"


class MeterTokenParsingTests(SimpleTestCase):
    """Where a meter token can come back from the bank."""

    def test_a_named_token_field_is_read_as_before(self):
        self.assertEqual(wema._vas_token({"result": {"token": METER_TOKEN}}), METER_TOKEN)

    def test_a_token_in_the_results_value_field(self):
        # Live PayBill/transfer results carry a `value` field the published
        # schema does not list ("value": null on airtime and transfers).
        self.assertEqual(wema._vas_token({"result": {"status": "Successful",
                                                     "value": METER_TOKEN}}), METER_TOKEN)

    def test_a_token_in_the_callbacks_data_envelope(self):
        body = {"title": "Bills Payment", "message": "Successful",
                "data": {"status": "Successful", "value": "12345678901234567890"},
                "request": 3, "requestType": 3}
        self.assertEqual(wema._vas_token(body), "12345678901234567890")

    def test_a_token_written_into_the_message(self):
        body = {"data": {"status": "Successful",
                         "message": "Payment successful. Token: 1234 5678 9012 3456 7890 "
                                    "Units: 23.4kWh"}}
        self.assertEqual(wema._vas_token(body), "1234 5678 9012 3456 7890")

    def test_a_token_in_the_title(self):
        self.assertEqual(wema._vas_token({"title": f"Electricity token - {METER_TOKEN}"}),
                         METER_TOKEN)

    def test_numbers_that_are_not_tokens_are_ignored(self):
        for value in (None, "", "null", "1500.0", "200", "0453333009", "08031234567",
                      "Ref6393130829329135698-MTN-1500.0",
                      "000017261127070740826919210419"):
            with self.subTest(value=value):
                self.assertEqual(wema._vas_token({"result": {"value": value}}), "")
        self.assertEqual(wema._vas_token({"data": {
            "message": "Transaction Successful",
            "narration": "Electricity payment 45012345678 ref 000017261127070740826919210419"}}), "")


def _verified_user(phone, email, balance="50000"):
    user, access_token = make_user(phone, email, balance=balance)
    user.first_name, user.last_name = "Amina", "Bello"
    user.save(update_fields=["first_name", "last_name"])
    wallet = get_or_create_wallet(user)
    wallet.account_number = "045" + phone[-7:]
    wallet.save(update_fields=["account_number"])
    BankHistoryCheckpoint.objects.create(wallet=wallet, account_number=wallet.account_number,
                                         opening_review_required=False)
    return user, access_token


@override_settings(WEMA=WEMA_ON)
class BillContactDetailsTests(TestCase):
    """PayBill gets the paying customer's contact details from every channel."""

    def setUp(self):
        WemaBiller.objects.create(service_id="ikeja-electric", meter_type="prepaid",
                                  package_id="1043")
        self.user, _ = _verified_user("08033330101", "amina@example.com")
        self.txn = debit(self.user, Decimal("1500"), "Electricity — Ikeja",
                         meta={"meter": "45012345678", "meter_type": "prepaid"})

    def _pay(self, payload):
        with mock.patch("utility.wema.pay_bill", return_value={
                "success": False, "pending": True, "status": "PENDING"}) as pay, \
                mock.patch("utility.wema.vas_status_entitlement", return_value=(True, "")), \
                mock.patch("wallet.services.biller_source_for_transaction",
                           return_value="0453330101"):
            vtu_purchase("ikeja-electric", {"variation_code": "prepaid",
                                            "billersCode": "45012345678", "amount": "1500",
                                            **payload}, self.txn.reference)
        return pay.call_args.kwargs

    def test_an_app_bill_sends_the_customers_phone_email_and_name(self):
        sent = self._pay({})
        self.assertEqual(sent["phone"], "08033330101")
        self.assertEqual(sent["email"], "amina@example.com")
        self.assertEqual(sent["name"], "Amina Bello")

    def test_details_the_channel_sent_are_kept(self):
        sent = self._pay({"phone": "2348099990000", "email": "other@example.com",
                          "name": "Chat Name"})
        self.assertEqual(sent["phone"], "2348099990000")
        self.assertEqual(sent["email"], "other@example.com")
        self.assertEqual(sent["name"], "Chat Name")

    def test_a_customer_without_an_email_still_sends_one(self):
        self.user.email = ""
        self.user.save(update_fields=["email"])
        self.assertTrue(self._pay({})["email"])


@override_settings(WEMA=WEMA_CB)
class ElectricityCallbackTokenTests(TestCase):
    """The bank's final status for a bill can carry the token; it reaches the customer."""

    def setUp(self):
        self.user, self.access_token = _verified_user("08033330102", "meter@example.com")
        self.meter_type = "prepaid"

    def _bill(self, meter_type="prepaid"):
        return debit(self.user, Decimal("1500"), "Electricity - Ikeja", meta={
            "reconcile": True, "provider_purchase": True, "vas_type": "bill",
            "meter": "45012345678", "meter_type": meter_type, "disco": "ikeja",
            "customer_name": "AMINA BELLO"})

    def _final_status(self, txn, message=f"Token: {METER_TOKEN}"):
        body = {"title": "Bills Payment", "message": "Transaction successful",
                "data": {"status": "Successful", "message": message,
                         "narration": "Ikeja Electric", "transactionReference": txn.reference,
                         "platformTransactionReference": "P-1", "transactionStan": "",
                         "orinalTxnTransactionDate": "2026-11-27T18:00:00"},
                "request": 3, "requestType": 3}
        return self.client.post(f"/webhooks/wema/transaction/{TOKEN}", data=json.dumps(body),
                                content_type="application/json", REMOTE_ADDR="135.236.18.76")

    def test_the_token_is_kept_on_the_paid_purchase(self):
        txn = self._bill()
        self._final_status(txn)
        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, Transaction.SUCCESS)
        self.assertEqual(txn.meta["token"], METER_TOKEN)

    def test_the_alert_carries_the_token(self):
        from wallet.alerts import _describe, _email_alert_entries

        txn = self._bill()
        self._final_status(txn)
        txn.refresh_from_db()
        _subject, body = _describe(txn)
        self.assertIn(f"Token: {METER_TOKEN}", body)
        self.assertIn(("Token", METER_TOKEN, ""), _email_alert_entries(txn))

    def test_the_app_shows_the_token(self):
        txn = self._bill()
        self._final_status(txn)
        response = self.client.post("/api/transaction/status/", data=json.dumps({
            "access_token": self.access_token, "reference": txn.reference}),
            content_type="application/json")
        self.assertEqual(response.json()["transaction"]["token"], METER_TOKEN)

    def test_a_postpaid_bill_has_no_token_line(self):
        from wallet.alerts import _describe

        txn = self._bill("postpaid")
        self._final_status(txn, message="Transaction successful")
        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, Transaction.SUCCESS)
        self.assertNotIn("Token", _describe(txn)[1])

    def test_a_token_that_arrives_after_the_purchase_settled_is_kept(self):
        txn = self._bill()
        Transaction.objects.filter(pk=txn.pk).update(transaction_status=Transaction.SUCCESS)
        self._final_status(txn)
        txn.refresh_from_db()
        self.assertEqual(txn.meta["token"], METER_TOKEN)


class PrepaidMeterWithoutTokenTests(TestCase):
    """A paid prepaid meter with no token is found, so someone sends it."""

    def setUp(self):
        self.user, _ = _verified_user("08033330103", "notoken@example.com")

    def _paid(self, service="Electricity - Ikeja", minutes_ago=30, meter_type="prepaid", **meta):
        # Inserted at its final time and state: on PostgreSQL the ledger's
        # append-only trigger refuses to backdate a row that already exists.
        if meter_type is not None:
            meta["meter_type"] = meter_type
        return make_transaction_at(
            self.user, created=timezone.now() - timedelta(minutes=minutes_ago),
            amount="1000", service=service, status=Transaction.SUCCESS, meta=meta)

    def _found(self):
        now = timezone.now()
        return {t.reference for t in prepaid_meters_without_token(
            now - timedelta(minutes=10), since=now - timedelta(hours=24))}

    def test_limit_counts_missing_tokens_not_all_purchases(self):
        self._paid(minutes_ago=60, token=METER_TOKEN)
        self._paid(minutes_ago=50, meter_type=" Postpaid ")
        missing = self._paid(minutes_ago=40, token="  ")
        self._paid(minutes_ago=30)
        now = timezone.now()
        found = prepaid_meters_without_token(
            now - timedelta(minutes=10), since=now - timedelta(hours=24), limit=1)
        self.assertEqual([t.reference for t in found], [missing.reference])

    def test_a_paid_prepaid_meter_without_a_token_is_found(self):
        txn = self._paid()
        self.assertEqual(self._found(), {txn.reference})

    def test_a_purchase_that_never_named_its_meter_type_counts_as_prepaid(self):
        # The app and the receipt treat a missing meter type as prepaid. On
        # PostgreSQL, excluding "postpaid" must not also drop rows without the key.
        txn = self._paid(meter_type=None, meter="45012345678")
        self.assertEqual(self._found(), {txn.reference})

    def test_rows_that_need_nothing_are_left_out(self):
        self._paid(token=METER_TOKEN)
        self._paid(meter_type="postpaid")
        self._paid(service="Airtime - MTN")
        self._paid(minutes_ago=2)           # its callback may still be on the way
        self._paid(minutes_ago=60 * 30)     # older than the window
        self.assertEqual(self._found(), set())

    def test_the_wema_job_reports_it(self):
        from io import StringIO

        from django.core.cache import cache
        from django.core.management import call_command

        cache.clear()
        txn = self._paid()
        with mock.patch("utility.management.commands.reconcile_wema.wema_provisioned_wallets",
                        return_value=[]), \
                mock.patch("utility.alerts.alert") as alert:
            call_command("reconcile_wema", account_recovery_limit=0,
                         stdout=StringIO(), stderr=StringIO())
        reported = [call for call in alert.call_args_list
                    if "no meter token" in str(call.args[0] if call.args else "")]
        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0].kwargs["references"], [txn.reference])


@override_settings(WEMA=WEMA_CB)
class ElectricityCallbackShapeTests(TestCase):
    """The token is read whatever envelope the bank's callback uses, and only from the bank."""

    def setUp(self):
        self.user, _ = _verified_user("08033330104", "shape@example.com")
        self.txn = debit(self.user, Decimal("1500"), "Electricity - Ikeja", meta={
            "reconcile": True, "provider_purchase": True, "vas_type": "bill",
            "meter": "45012345678", "meter_type": "prepaid"})

    def _post(self, body, ip="135.236.18.76"):
        return self.client.post(f"/webhooks/wema/transaction/{TOKEN}", data=json.dumps(body),
                                content_type="application/json", REMOTE_ADDR=ip)

    def test_data_sent_as_a_json_string(self):
        self._post({"data": json.dumps({"status": "Successful", "value": METER_TOKEN,
                                        "transactionReference": self.txn.reference})})
        self.txn.refresh_from_db()
        self.assertEqual(self.txn.transaction_status, Transaction.SUCCESS)
        self.assertEqual(self.txn.meta["token"], METER_TOKEN)

    def test_a_token_from_anywhere_but_the_bank_is_ignored(self):
        with mock.patch("utility.providers.vtu_requery", return_value={"pending": True}):
            self._post({"data": {"status": "Successful", "value": METER_TOKEN,
                                 "transactionReference": self.txn.reference}}, ip="8.8.8.8")
        self.txn.refresh_from_db()
        self.assertEqual(self.txn.transaction_status, Transaction.PENDING)
        self.assertNotIn("token", self.txn.meta)
