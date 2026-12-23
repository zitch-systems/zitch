"""Regressions for the second WhatsApp audit.

1. A form resubmitted from behind the PIN pad is the form again, not a PIN.
2. Times in chat replies are Lagos times, not UTC.
3. Exam/WAEC PINs and tokens in a receipt row never reach the support log.
4. Flow and AI amounts go through the one money parser.
"""
import json
from datetime import datetime, timezone as dt_tz
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from accounts.models import AccessToken, User
from transfers.models import Bank
from wallet.models import Transaction

from . import flows, router
from .flows import sign_flow_token
from .models import PendingAction
from .router import _receipt, redact_outbound_log
from .test_flows import MSISDN as FLOWS_MSISDN
from .test_flows import _make_user, _transfer_action
from .test_release2 import _exchange
from .test_release3 import OWN, RESOLVED, SEND_ON, VTU_ON, _SendBase, _VtuBase
from .test_vtu_flow import _submit, _vtu_action

# 23:30 UTC on the 6th is 00:30 on the 7th in Lagos (UTC+1).
LATE_UTC = datetime(2026, 12, 6, 23, 30, tzinfo=dt_tz.utc)


# --------------------------------------------------------------------------- #
# 1. back from the PIN pad, then Continue on the form again
# --------------------------------------------------------------------------- #
def _attempts(user) -> int:
    return User.objects.get(pk=user.pk).pin_failed_attempts


@override_settings(WHATSAPP_FLOW=SEND_ON)
class SendMoneyResubmitFromPinTests(_SendBase):
    FORM = {"account_number": "0123456789", "bank": "gtbank", "narration": ""}

    def _armed(self, amount="5000"):
        pa, _ = self.open()
        with patch("utility.providers.payout_resolve_account", return_value=RESOLVED):
            confirm = self.submit(pa, amount=amount, **self.FORM)
        self.assertEqual(confirm["screen"], flows.PIN_CHAIN)
        pa.refresh_from_db()
        self.assertEqual(pa.state, flows.FLOW_PIN_STATE)
        return pa

    def test_resubmitted_form_rearms_with_the_new_amount_and_counts_no_pin_attempt(self):
        pa = self._armed("5000")
        with patch("utility.providers.payout_resolve_account", return_value=RESOLVED), \
             patch("whatsapp.router.reply") as chat:
            again = self.submit(pa, amount="4000", **self.FORM)
        self.assertEqual(again["screen"], flows.PIN_CHAIN)
        self.assertEqual(again["data"]["amount"], "₦4,000.00")
        self.assertEqual(_attempts(self.user), 0)
        chat.assert_not_called()                      # nothing cancelled in the chat
        pa.refresh_from_db()
        self.assertEqual(pa.state, flows.FLOW_PIN_STATE)
        self.assertEqual(Decimal(pa.payload["amount"]), Decimal("4000"))
        self.assertNotIn("flow_pin_tries", pa.payload)

    def test_resubmitting_twice_never_cancels_the_payment(self):
        pa = self._armed("5000")
        with patch("utility.providers.payout_resolve_account", return_value=RESOLVED), \
             patch("whatsapp.router.reply") as chat:
            for amount in ("4000", "3000"):
                again = self.submit(pa, amount=amount, **self.FORM)
                self.assertEqual(again["screen"], flows.PIN_CHAIN)
        chat.assert_not_called()
        self.assertEqual(_attempts(self.user), 0)
        self.assertTrue(PendingAction.objects.filter(pk=pa.pk).exists())

    def test_a_refused_resubmit_stays_on_the_form(self):
        pa = self._armed("5000")
        again = self.submit(pa, amount="x", **self.FORM)
        self.assertEqual(again["screen"], flows.SEND_MONEY)
        self.assertIn("amount as a number", again["data"]["error"])
        self.assertEqual(_attempts(self.user), 0)
        pa.refresh_from_db()
        self.assertEqual(pa.state, flows.FLOW_FORM_STATE)

    def test_the_pin_still_pays_the_corrected_amount(self):
        pa = self._armed("5000")
        with patch("utility.providers.payout_resolve_account", return_value=RESOLVED):
            self.submit(pa, amount="4000", **self.FORM)
        pa.refresh_from_db()
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "success"}), \
             patch("whatsapp.router.reply"), patch("whatsapp.router.reply_receipt"):
            # Asked once more, with what the PIN will now pay on the page: see
            # OnePadTwoPaymentsTests.
            again = _exchange(sign_flow_token(pa), {"pin": "1234"})
            self.assertEqual((again["screen"], again["data"]["amount"]),
                             (flows.PIN_RETRY, "₦4,000.00"))
            _exchange(sign_flow_token(pa), {"pin": "1234"})
        txn = Transaction.objects.filter(user=self.user, idempotency_key=f"wa-{pa.pk}").first()
        self.assertIsNotNone(txn)
        self.assertEqual(txn.amount, Decimal("4000"))

    def test_the_app_never_approves_a_payment_it_did_not_show(self):
        """The approve link names the action, and the form can change what the action
        is: arm Ada, get the card and its link, then fill in the form again for
        somebody else. The app went on showing Ada and paid the other person."""
        key = AccessToken.issue(self.user).key
        holders = {"0123456789": "ADA EZE", "0987654321": "MALLORY OBI"}

        def holder(account, _bank, **_kw):
            return {"success": True, "name": holders[account]}

        def app(step, link, **extra):
            return self.client.post(
                f"/api/whatsapp/approve/{step}/", content_type="application/json",
                data=json.dumps({"access_token": key, "token": link, **extra})).json()

        with patch("utility.providers.payout_resolve_account", side_effect=holder), \
                patch("whatsapp.router.payout_resolve_account", side_effect=holder), \
                patch("transfers.services.payout_send",
                      return_value={"success": True, "status": "success"}) as paid:
            pa, _ = self.open()
            self.submit(pa, amount="1000", account_number="0123456789", bank="gtbank")
            self.say("send the money")
            pa.refresh_from_db()
            link = flows.sign_approve_token(pa)
            self.assertIn("ADA EZE", app("preview", link)["summary"])

            self.submit(pa, amount="15000", account_number="0987654321", bank="gtbank")
            self.assertIn("expired", app("execute", link, transaction_pin="1234")["message"])
            paid.assert_not_called()

            # The link in the chat opens the payment as it now is.
            pa.refresh_from_db()
            link = flows.sign_approve_token(pa)
            self.assertIn("Send ₦15,000.00 to\nMALLORY OBI\nGTBank 0987654321",
                          app("preview", link)["summary"])
            self.assertTrue(app("execute", link, transaction_pin="1234")["success"])
        self.assertEqual(paid.call_args.args[4:], ("0987654321", "MALLORY OBI"))


@override_settings(WHATSAPP_FLOW={"RESULT_SCREEN": True, "MENU_FORM": True,
                                  "VTU_ONE_SCREEN": True, "TRANSFER_FORM_V2": True})
class OnePadTwoPaymentsTests(_SendBase):
    """A card opened on two phones linked to one WhatsApp is one session, and a PIN page
    sends back a PIN and nothing about what it was showing. The customer is typing theirs
    under Ada's name; the other phone fills in the form again, or picks another item off
    the same menu card, for somebody else."""

    HOLDERS = {"0123456789": "ADA EZE", "0987654321": "MALLORY OBI"}

    def setUp(self):
        super().setUp()
        for target in ("utility.providers.payout_resolve_account",
                       "whatsapp.router.payout_resolve_account"):
            patcher = patch(target, side_effect=lambda account, _bank, **_kw: {
                "success": True, "name": self.HOLDERS[account]})
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("transfers.services.payout_send",
                        return_value={"success": True, "status": "success"})
        self.paid = patcher.start()
        self.addCleanup(patcher.stop)

    def fill(self, token, account, amount):
        pad = _exchange(token, {"amount": amount, "account_number": account, "bank": "GTBank",
                                "narration": ""})
        self.assertEqual(pad["screen"], flows.PIN_CHAIN)
        self.assertIn(self.HOLDERS[account], pad["data"]["recipient"])

    def check(self, token, swap):
        self.fill(token, "0123456789", "1000")
        swap()
        shown = _exchange(token, {"pin": "1234"})
        self.paid.assert_not_called()                       # nobody saw Mallory and agreed
        self.assertEqual(shown["screen"], flows.PIN_RETRY)
        self.assertIn("MALLORY OBI", shown["data"]["recipient"])
        self.assertEqual(shown["data"]["amount"], "₦15,000.00")
        _exchange(token, {"pin": "1234"})                   # having seen it, the PIN is for it
        self.assertEqual(self.paid.call_args.args[4:], ("0987654321", "MALLORY OBI"))

    def test_the_form_filled_in_again_behind_the_pad(self):
        pa, _ = self.open()
        token = sign_flow_token(pa)
        self.check(token, lambda: self.fill(token, "0987654321", "15000"))

    def test_another_payment_started_from_the_same_menu_card(self):
        _, flow = self.say("menu")
        token = flow.call_args.args[1]

        def again():
            _exchange(token, {"item": "2"})
            self.fill(token, "0987654321", "15000")

        _exchange(token, {"item": "2"})
        self.check(token, again)

    def test_the_same_payment_opened_again_asks_for_the_pin_once(self):
        pa, _ = self.open()
        token = sign_flow_token(pa)
        self.fill(token, "0123456789", "1000")
        self.fill(token, "0123456789", "1000")
        _exchange(token, {"pin": "1234"})
        self.assertEqual(self.paid.call_args.args[4:], ("0123456789", "ADA EZE"))

    def test_a_change_while_the_pin_is_being_checked(self):
        """The check takes a third of a second, and what was paid was whatever the
        payment had become by the end of it."""
        pa, _ = self.open()
        token = sign_flow_token(pa)
        self.fill(token, "0123456789", "1000")
        pa.refresh_from_db()

        def slow_check(_user, _pin):
            self.fill(token, "0987654321", "15000")
            return True, "", ""

        with patch("whatsapp.views.evaluate_transaction_pin", side_effect=slow_check):
            res = self.client.post(
                "/api/whatsapp/approve/execute/", content_type="application/json",
                data=json.dumps({"access_token": AccessToken.issue(self.user).key,
                                 "token": flows.sign_approve_token(pa),
                                 "transaction_pin": "1234"})).json()
        self.paid.assert_not_called()
        self.assertEqual(res["outcome"], "failed")
        self.assertIn("was changed while you were confirming it", res["message"])


@override_settings(WHATSAPP_FLOW=VTU_ON)
class VtuFormResubmitFromPinTests(_VtuBase):

    def test_resubmitted_airtime_form_rearms_with_the_new_amount(self):
        pa, _ = self.open()
        confirm = self.submit(pa, kind="airtime", phone=OWN, network="1", amount="500")
        self.assertEqual(confirm["screen"], flows.PIN_CHAIN)
        with patch("whatsapp.router.reply") as chat:
            again = self.submit(pa, kind="airtime", phone=OWN, network="1", amount="700")
        self.assertEqual(again["screen"], flows.PIN_CHAIN)
        self.assertEqual(again["data"]["amount"], "₦700.00")
        chat.assert_not_called()
        self.assertEqual(_attempts(self.user), 0)
        pa.refresh_from_db()
        self.assertEqual(pa.state, flows.FLOW_PIN_STATE)
        self.assertEqual(Decimal(pa.payload["amount"]), Decimal("700"))


class PinPadWithoutAFormBehindItTests(TestCase):
    """A chat-armed PIN pad has no form to return to: a submit with no PIN is
    answered with the pad again, and is never checked as a PIN."""

    def setUp(self):
        self.user = _make_user()

    def test_no_pin_key_rerenders_the_pad_without_counting(self):
        pa = _transfer_action(self.user)
        with patch("whatsapp.router.reply") as chat:
            for _ in range(3):
                resp = _exchange(sign_flow_token(pa), {"amount": "100"})
                self.assertEqual(resp["screen"], flows.PIN_SCREEN)
        chat.assert_not_called()
        self.assertEqual(_attempts(self.user), 0)
        pa.refresh_from_db()
        self.assertEqual(pa.state, flows.FLOW_PIN_STATE)
        self.assertNotIn("flow_pin_tries", pa.payload)


# --------------------------------------------------------------------------- #
# 2. times in chat replies are local
# --------------------------------------------------------------------------- #
class ChatTimesAreLocalTests(TestCase):

    def setUp(self):
        # The PostgreSQL ledger guard makes `created` immutable, so the row is
        # written at the late-UTC instant instead of being backdated afterwards.
        with patch("django.utils.timezone.now", return_value=LATE_UTC):
            self.user = _make_user()
        self.txn = Transaction.objects.filter(user=self.user).first()
        self.assertEqual(self.txn.created, LATE_UTC)

    def test_history_line(self):
        line = router._txn_line(self.txn)
        self.assertIn("07 Dec, 12:30 AM", line)
        self.assertNotIn("11:30 PM", line)

    def test_single_transaction_lookup(self):
        with patch.object(router, "reply") as r:
            router._do_history(self.user, FLOWS_MSISDN, status="success")
        body = r.call_args[0][1]
        self.assertIn("07 Dec 2026, 12:30 AM", body)
        self.assertNotIn("06 Dec", body)

    def test_report_a_problem_new_and_existing_case(self):
        from compliance.models import Dispute

        with patch.object(router, "reply") as r:
            router._do_report_problem(self.user, FLOWS_MSISDN, reference=self.txn.reference)
        self.assertIn("07 Dec 2026, 12:30 AM", r.call_args[0][1])
        Dispute.objects.filter(reference=self.txn.reference).update(created=LATE_UTC, due=LATE_UTC)
        with patch.object(router, "reply") as r:
            router._do_report_problem(self.user, FLOWS_MSISDN, reference=self.txn.reference)
        body = r.call_args[0][1]
        self.assertIn("raised 07 Dec", body)
        self.assertIn("by 07 Dec 2026", body)


# --------------------------------------------------------------------------- #
# 3. exam PINs / tokens in receipt rows
# --------------------------------------------------------------------------- #
class ReceiptRowPinRedactionTests(SimpleTestCase):

    def _row(self, value):
        return redact_outbound_log(_receipt("Exam PIN receipt", [("PIN", value)]))

    def test_waec_registration_token_in_a_pin_row(self):
        out = self._row("0100070365657400875")
        self.assertNotIn("0100070365657400875", out)
        self.assertIn("PIN: [redacted]", out)

    def test_purchased_code_token_in_a_pin_row(self):
        out = self._row("Token : 123456789")
        self.assertNotIn("123456789", out)
        self.assertIn("Token : [redacted]", out)

    def test_every_token_on_a_multi_pin_row(self):
        out = self._row("0100070365657400875, 0200070365657400876")
        self.assertNotIn("0100070365657400875", out)
        self.assertNotIn("0200070365657400876", out)
        self.assertIn("PIN: [redacted], [redacted]", out)

    def test_serial_and_pin_row_masks_the_pin(self):
        out = self._row("Serial WRN1 · PIN 123456789012")
        self.assertNotIn("123456789012", out)

    def test_receipt_copy_around_the_row_is_kept(self):
        out = self._row("0100070365657400875")
        self.assertIn("Exam PIN receipt", out)
        self.assertIn("Status: ✅ Successful", out)

    def test_ordinary_pin_wording_with_a_colon_is_kept(self):
        for text in ("PIN: set", "Your PIN: keep it private.", "Token: expired",
                     "PIN: 1234", "Reply *set pin* to choose your PIN."):
            with self.subTest(text=text):
                self.assertEqual(redact_outbound_log(text), text)


# --------------------------------------------------------------------------- #
# 4. amounts through parse_amount
# --------------------------------------------------------------------------- #
class VtuAmountParsingTests(TestCase):

    def setUp(self):
        self.user = _make_user()

    def _details(self, amount):
        pa = _vtu_action(self.user, vtu_kind="airtime", vtu_step="details", net="1")
        return pa, _submit(pa, {"amount": amount, "phone": "08031234567"})

    def test_sub_kobo_is_quantized_like_every_other_amount(self):
        pa, resp = self._details("100.555")
        self.assertEqual(resp["screen"], flows.PIN_CHAIN)
        pa.refresh_from_db()
        self.assertEqual(Decimal(pa.payload["amount"]), Decimal("100.55"))
        self.assertEqual(pa.payload["amount"], "100.55")

    def test_exponent_is_stored_as_a_plain_amount(self):
        pa, resp = self._details("1e2")
        self.assertEqual(resp["screen"], flows.PIN_CHAIN)
        pa.refresh_from_db()
        self.assertEqual(pa.payload["amount"], "100.00")

    def test_non_finite_amounts_are_refused_not_crashed(self):
        for value in ("NaN", "sNaN", "Infinity", "-Infinity"):
            with self.subTest(value=value):
                pa, resp = self._details(value)
                self.assertEqual(resp["screen"], flows.VTU_AIRTIME)
                self.assertIn("amount as a number", resp["data"]["error"])
                pa.refresh_from_db()
                self.assertEqual(pa.state, flows.FLOW_VTU_STATE)
                pa.delete()


class AiTransferAmountParsingTests(TestCase):

    def setUp(self):
        self.user = _make_user()
        Bank.objects.get_or_create(code="gtb", defaults={"name": "GTBank", "bank_code": "058",
                                                         "active": True})

    def _intent(self, amount):
        with patch.object(router, "_begin_bank_transfer", return_value=True) as begin, \
             patch.object(router, "reply") as chat:
            router._dispatch_intent(self.user, FLOWS_MSISDN, "transfer",
                                    {"amount": amount, "account_number": "0123456789",
                                     "bank_name": "GTBank"})
        return begin, chat

    def test_sub_kobo_amount_reaches_the_transfer_whole_kobo(self):
        begin, _ = self._intent("5000.555")
        self.assertEqual(begin.call_args[0][2], Decimal("5000.55"))
        self.assertEqual(str(begin.call_args[0][2]), "5000.55")

    def test_float_amount_is_parsed_too(self):
        begin, _ = self._intent(2500.5)
        self.assertEqual(begin.call_args[0][2], Decimal("2500.50"))

    def test_non_finite_amounts_are_refused_with_the_invalid_amount_message(self):
        for value in ("NaN", "sNaN", "Infinity", "abc"):
            with self.subTest(value=value):
                begin, chat = self._intent(value)
                begin.assert_not_called()
                self.assertIn("valid amount", chat.call_args[0][1])
                pa = PendingAction.objects.get(msisdn=FLOWS_MSISDN)
                self.assertEqual((pa.action_type, pa.state), ("transfer", "amount"))
                self.assertEqual(pa.payload["account"], "0123456789")
