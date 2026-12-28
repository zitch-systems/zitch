"""Replies under an open payment card, and payment screenshots (17 Nov 2026).

1. A checkout screenshot became a confirm card. The customer replied "Send the
   money" - and the card was dropped ("leaving that payment unconfirmed") and
   they were asked for the details they had just sent. Asking for THIS payment
   to go ahead must keep it; only a cancel or a correction, or a different
   payment, replaces it.
2. The customer then forwarded a screenshot of that chat (the checkout page and
   the confirm card inside it). The photo reader described a chat, the model
   answered "you've shared a screenshot description rather than a request", and
   nothing happened twice. A picture of payment details is the request.
"""
import time
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, SimpleTestCase
from django.utils import timezone

from . import media, router
from .flows import FLOW_PIN_STATE
from .models import PendingAction
from .test_audit_regressions import _out
from .test_flows import MSISDN, _make_user


class PendingReplyKindTests(SimpleTestCase):

    def test_asking_for_the_payment_to_go_ahead_is_proceed(self):
        for said in ("Send the money", "send it", "please send", "go ahead", "proceed",
                     "process it", "pay now", "Continue", "send the money to them",
                     "confirm the transfer", "send the money to the account", "do it"):
            with self.subTest(said=said):
                self.assertEqual(router._pending_reply_kind(said), "proceed")

    def test_stopping_or_a_correction_is_cancel(self):
        for said in ("cancel", "stop", "don't send it", "do not process", "wrong account",
                     "that's a mistake", "no", "not this one", "never mind", "abort"):
            with self.subTest(said=said):
                self.assertEqual(router._pending_reply_kind(said), "cancel")

    def test_someone_else_is_a_new_payment(self):
        self.assertEqual(router._pending_reply_kind("send money to Ada"), "new")

    def test_new_details_and_other_requests_are_left_to_the_caller(self):
        for said in ("send 3k to 0123456789", "9727326728 opay 2800", "balance",
                     "what is my balance", "menu"):
            with self.subTest(said=said):
                self.assertEqual(router._pending_reply_kind(said), "")


class OpenCardReplyTests(TestCase):

    def setUp(self):
        self.user = _make_user()

    def _armed(self):
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state=FLOW_PIN_STATE,
            payload={"amount": "2800", "account": "9727326728", "bank_code": "100039",
                     "bank_name": "Paystack-Titan", "name": "PAYSTACK CHECKOUT",
                     "pin_attempts": 0},
            expires_at=timezone.now() + timedelta(minutes=5))

    def test_send_the_money_keeps_the_payment_and_sends_the_card_again(self):
        pa = self._armed()
        with patch("whatsapp.router._send_pin_flow", return_value=True) as card:
            router.handle_inbound(MSISDN, "Send the money")
        card.assert_called_once()
        self.assertEqual(card.call_args.args[0].pk, pa.pk)
        self.assertTrue(PendingAction.objects.filter(pk=pa.pk).exists())
        self.assertFalse(any("leaving that payment" in t for t in _out()))

    def test_send_the_money_without_a_card_still_keeps_the_payment(self):
        pa = self._armed()
        with patch("whatsapp.router._send_pin_flow", return_value=False):
            router.handle_inbound(MSISDN, "go ahead")
        self.assertTrue(PendingAction.objects.filter(pk=pa.pk).exists())
        self.assertIn("Use PIN", _out()[-1])

    def test_a_correction_cancels_and_says_nothing_was_sent(self):
        pa = self._armed()
        router.handle_inbound(MSISDN, "wrong account, don't send")
        self.assertFalse(PendingAction.objects.filter(pk=pa.pk).exists())
        self.assertIn("Nothing was sent", _out()[-1])

    def test_new_account_details_replace_the_card(self):
        pa = self._armed()
        with patch("whatsapp.router.handle_inbound", wraps=router.handle_inbound) as again:
            router.handle_inbound(MSISDN, "send 3k to 0123456789 opay")
        self.assertFalse(PendingAction.objects.filter(pk=pa.pk).exists())
        self.assertGreaterEqual(again.call_count, 2)       # re-routed as the new payment

    def test_a_stray_code_keeps_the_card(self):
        # The card itself comes back, with one short warning (28 Dec 2026).
        cache.clear()
        pa = self._armed()
        router.handle_inbound(MSISDN, "123456")
        self.assertTrue(PendingAction.objects.filter(pk=pa.pk).exists())
        self.assertIn("Please don't type your PIN here", _out()[-1])
        self.assertIn("[button: Use PIN]", _out()[-1])


class PassedPinIsNeverPutBackTests(TestCase):
    """The PIN can pass on another card, or in another worker, while a message is
    being read. Re-sending the card from the copy that message holds put the
    payment back to waiting for a PIN; "cancel" then deleted it and said nothing
    was sent, for money already on its way."""

    def setUp(self):
        self.user = _make_user()
        self.pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state=FLOW_PIN_STATE,
            payload={"amount": "2800", "account": "9727326728", "bank_code": "100039",
                     "bank_name": "Paystack-Titan", "name": "PAYSTACK CHECKOUT",
                     "pin_attempts": 0},
            expires_at=timezone.now() + timedelta(minutes=5))
        # self.pa is now the stale copy: the row itself has moved on.
        PendingAction.objects.filter(pk=self.pa.pk).update(state=router.EXECUTING_STATE)

    def _state(self):
        return PendingAction.objects.values_list("state", flat=True).get(pk=self.pa.pk)

    def test_asking_again_sends_no_card_and_leaves_the_payment_running(self):
        with patch("whatsapp.router.send_flow", return_value={"success": True}) as card:
            router._advance(self.pa, self.user, MSISDN, "go ahead")
        card.assert_not_called()
        self.assertEqual(self._state(), router.EXECUTING_STATE)
        self.assertEqual(_out(), [router.PAYMENT_GOING_THROUGH])
        router.handle_inbound(MSISDN, "cancel")
        self.assertEqual(self._state(), router.EXECUTING_STATE)
        self.assertIn("cannot be cancelled", _out()[-1])

    def test_no_sender_can_write_over_it(self):
        self.assertFalse(router._touch(self.pa, state=FLOW_PIN_STATE, payload={"amount": "1"}))
        self.pa.refresh_from_db()
        self.assertEqual((self.pa.state, self.pa.payload["amount"]),
                         (router.EXECUTING_STATE, "2800"))
        self.pa.state = FLOW_PIN_STATE
        with patch("whatsapp.router.send_flow", return_value={"success": True}) as card:
            self.assertFalse(router._send_pin_flow(self.pa, self.user))
        card.assert_not_called()
        self.assertEqual(self._state(), router.EXECUTING_STATE)

    def test_it_is_never_called_unaffordable_once_its_own_money_has_left(self):
        with patch("whatsapp.router._fresh_wallet_balance", return_value=Decimal("0")):
            router._advance(self.pa, self.user, MSISDN, "go ahead")
            self.assertFalse(router._has_live_funds(self.pa, self.user))
        self.assertEqual(_out(), [router.PAYMENT_GOING_THROUGH])

    def test_a_cancel_or_a_new_request_never_says_it_was_dropped(self):
        for said in ("wrong account, don't send", "send 3k to 0123456789 opay"):
            with self.subTest(said=said):
                router._advance(self.pa, self.user, MSISDN, said)
                self.assertEqual(_out()[-1], router.PAYMENT_GOING_THROUGH)
                self.assertEqual(self._state(), router.EXECUTING_STATE)


class ScreenshotIsTheRequestTests(SimpleTestCase):

    READ = ("PAYMENT: account=9727326728 bank=Paystack-Titan amount=2800 name=PAYSTACK CHECKOUT\n"
            "A screenshot of a WhatsApp chat showing a Paystack checkout page and a "
            "Confirm payment card.")

    def _interpret(self, described, caption=""):
        with patch("whatsapp.llm.configured", return_value=True), \
             patch("whatsapp.providers.download_media", return_value=(b"jpg", "image/jpeg")), \
             patch("utility.qr.decode_image", return_value=""), \
             patch("whatsapp.llm.describe_image", return_value=described):
            return media.interpret("image", "mid-1", caption=caption)

    def test_a_forwarded_chat_screenshot_becomes_the_transfer(self):
        said, instead, scanned = self._interpret(self.READ)
        self.assertEqual(said, "send 2800 to 9727326728 Paystack-Titan")
        self.assertEqual(instead, "")
        self.assertIsNone(scanned)

    def test_the_caption_still_leads(self):
        said, _instead, _scanned = self._interpret(self.READ, caption="Send the money")
        self.assertEqual(said, "Send the money\nsend 2800 to 9727326728 Paystack-Titan")

    def test_amount_formats_and_a_missing_amount(self):
        cases = {
            "PAYMENT: account=9727326728 bank=Opay amount=NGN 2,800.00 name=none": "send 2800 to 9727326728 Opay",
            "**PAYMENT:** account=9727326728 bank=none amount=none name=none": "send to 9727326728",
        }
        for line, expected in cases.items():
            with self.subTest(line=line):
                self.assertEqual(media.payment_request(line)[0], expected)

    def test_no_account_leaves_the_description(self):
        said, _instead, _scanned = self._interpret(
            "PAYMENT: none\nA photo of a cat on a sofa.")
        self.assertEqual(said, media.PLAIN_PICTURE.format("A photo of a cat on a sofa."))

    def test_an_older_reply_without_the_line_is_unchanged(self):
        said, _instead, _scanned = self._interpret("A slip: GTBank 0123456789")
        self.assertEqual(said, "A slip: GTBank 0123456789")


class EveryKindOfPaymentScreenshotTests(SimpleTestCase):
    """Not only transfers: a screenshot can be airtime, data, an electricity
    token or a TV subscription. Each becomes the message the customer would
    have typed for it, and that message must reach the right product through
    the same readers typed text uses."""

    def test_airtime(self):
        from .router import vas_text_intent

        said, _ = media.payment_request(
            "PAYMENT: type=airtime phone=+234 803 000 0123 network=MTN amount=500")
        self.assertEqual(said, "airtime 500 08030000123 MTN")
        intent = vas_text_intent(said)
        self.assertEqual(intent["name"], "buy_airtime")
        self.assertEqual(Decimal(intent["input"]["amount"]), 500)
        self.assertEqual(intent["input"]["phone"], "08030000123")

    def test_data(self):
        from .router import vas_text_intent

        said, _ = media.payment_request(
            "PAYMENT: type=data phone=08030000123 network=Airtel plan=2GB amount=1000")
        self.assertEqual(said, "2GB data 08030000123 Airtel")
        self.assertEqual(vas_text_intent(said)["name"], "buy_data")

    def test_electricity_opens_the_disco_bill(self):
        from .router import bill_text_intent

        said, _ = media.payment_request(
            "PAYMENT: type=electricity meter=45058723664 disco=Ikeja Electric "
            "meter_type=prepaid amount=1,050")
        self.assertEqual(said, "Ikeja Electric prepaid meter 45058723664 1050")
        intent = bill_text_intent(said)
        self.assertIsNotNone(intent)
        self.assertEqual(intent["input"]["customer_id"], "45058723664")
        self.assertEqual(Decimal(intent["input"]["amount"]), 1050)
        self.assertEqual(intent["input"]["variation"], "prepaid")

    def test_a_disco_by_its_short_name(self):
        from .router import bill_text_intent

        said, _ = media.payment_request("PAYMENT: type=electricity meter=0101234567 disco=EKEDC amount=2000")
        self.assertIsNotNone(bill_text_intent(said))

    def test_cable(self):
        said, _ = media.payment_request(
            "PAYMENT: type=cable smartcard=7023 4567 89 provider=DStv plan=Compact")
        self.assertEqual(said, "pay DStv Compact smartcard 7023456789")

    def test_too_little_to_act_on_keeps_the_description(self):
        for line in ("PAYMENT: type=airtime phone=none amount=500\nAn MTN recharge screen.",
                     "PAYMENT: type=electricity meter=45058723664 disco=none\nA meter.",
                     "PAYMENT: none\nA cat."):
            with self.subTest(line=line):
                said, rest = media.payment_request(line)
                self.assertEqual(said, "")
                self.assertNotIn("PAYMENT", rest)


class TouchDoesNotResurrectTests(TestCase):
    """A flow cancelled or finished by another request is deleted. Saving the
    stale copy this request still holds must not insert it again."""

    def setUp(self):
        self.user = _make_user()

    def test_a_deleted_flow_stays_deleted(self):
        pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state="amount",
            payload={}, expires_at=timezone.now() + timedelta(minutes=5))
        PendingAction.objects.filter(pk=pa.pk).delete()
        router._touch(pa, state=FLOW_PIN_STATE)
        self.assertFalse(PendingAction.objects.exists())

    def test_a_live_flow_is_updated(self):
        pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state="amount",
            payload={}, expires_at=timezone.now() + timedelta(minutes=5))
        router._touch(pa, state="account")
        self.assertEqual(PendingAction.objects.get(pk=pa.pk).state, "account")


class ArmAfterFundsGoneTests(TestCase):
    """The PIN card went out, then the re-check found the money gone: the
    action is cleared and the customer told. Arming must stop there."""

    def setUp(self):
        self.user = _make_user()

    def test_a_cleared_payment_is_not_reported_armed(self):
        pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state="confirm",
            payload={"amount": "2800"}, expires_at=timezone.now() + timedelta(minutes=5))

        def sent_then_short(action, user):
            PendingAction.objects.filter(pk=action.pk).delete()
            return False

        with patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router._send_pin_flow", side_effect=sent_then_short), \
             patch("whatsapp.router._has_live_funds", return_value=True), \
             patch("whatsapp.router._pin_in_chat_allowed", return_value=False), \
             patch("whatsapp.router._approve_url", return_value="https://zitch.example/a"):
            armed = router._arm_confirm(pa, self.user)
        self.assertFalse(armed)
        self.assertFalse(PendingAction.objects.exists())


CARDTONIC = (
    "PAYMENT: type=transfer account=several bank=none amount=none name=none\n"
    "ACCOUNT: account=6620240247 bank=PalmPay name=CARDTONIC(ADETAYO OGUNTIMEHIN)\n"
    "ACCOUNT: account=7258846202 bank=Nombank MFB name=Adetayo Oguntimehin\n"
    "A screenshot of a page listing two accounts to pay into.")


class SeveralAccountsInOnePictureTests(SimpleTestCase):
    """A picture listing two accounts (19 Dec 2026): the reader kept only the
    first, PalmPay, and the chat sent there although the customer had asked for
    the Nombank one."""

    def test_every_account_is_kept(self):
        said, rest = media.payment_request(CARDTONIC)
        self.assertIn("6620240247 PalmPay", said)
        self.assertIn("7258846202 Nombank MFB", said)
        self.assertTrue(said.startswith("send to one of the accounts in the picture"))
        self.assertNotIn("ACCOUNT:", rest)
        self.assertEqual(rest, "A screenshot of a page listing two accounts to pay into.")

    def test_the_amount_is_kept(self):
        said, _ = media.payment_request(CARDTONIC.replace("amount=none", "amount=5,000"))
        self.assertTrue(said.startswith("send 5000 to one of the accounts in the picture"))

    def test_one_account_line_is_that_account(self):
        said, _ = media.payment_request(
            "PAYMENT: account=several bank=none\n"
            "ACCOUNT: account=7258846202 bank=Nombank MFB name=none\nA page.")
        self.assertEqual(said, "send to 7258846202 Nombank MFB")

    def test_one_number_at_two_banks_is_two_accounts(self):
        said, _ = media.payment_request(
            "PAYMENT: account=several amount=5000\n"
            "ACCOUNT: account=8012345678 bank=OPay name=none\n"
            "ACCOUNT: account=8012345678 bank=PalmPay name=none\nA page.")
        self.assertIn("8012345678 OPay; 8012345678 PalmPay", said)

    def test_a_wallet_number_shown_as_a_phone_number_is_kept(self):
        said, _ = media.payment_request(
            "PAYMENT: account=several amount=5000\n"
            "ACCOUNT: account=08012345678 bank=OPay name=none\n"
            "ACCOUNT: account=0123456789 bank=GTBank name=none\nA page.")
        self.assertIn("8012345678 OPay; 0123456789 GTBank", said)

    def test_an_account_that_cannot_be_read_is_still_a_choice(self):
        said, _ = media.payment_request(
            "PAYMENT: account=several amount=5000\n"
            "ACCOUNT: account=01234567 bank=Access Bank name=none\n"
            "ACCOUNT: account=0123456789 bank=GTBank name=none\nA page.")
        self.assertIn("one of the accounts in the picture", said)
        self.assertNotIn("send 5000 to 0123456789", said)

    def test_the_same_account_twice_is_one(self):
        said, _ = media.payment_request(
            "PAYMENT: account=several amount=5000\n"
            "ACCOUNT: account=8012345678 bank=OPay name=none\n"
            "ACCOUNT: account=8012345678 bank=none name=none\nA page.")
        self.assertEqual(said, "send 5000 to 8012345678 OPay")

    def test_a_wall_of_blanks_is_refused_at_once(self):
        # What the reader returns is steered by whatever the picture says. 1,600
        # blanks took seconds to refuse, with the whole process waiting.
        for blank in (" ", "\n"):
            with self.subTest(blank=blank):
                started = time.process_time()
                self.assertEqual(media.payment_request(blank * 1600 + "x")[0], "")
                self.assertLess(time.process_time() - started, 0.5)

    def test_a_sentence_starting_with_account_is_not_an_account_line(self):
        said, rest = media.payment_request(
            "PAYMENT: account=9727326728 bank=Opay amount=2800 name=none\n"
            "Account details for a checkout.")
        self.assertEqual(said, "send 2800 to 9727326728 Opay")
        self.assertEqual(rest, "Account details for a checkout.")


class PickingFromThePictureTests(TestCase):

    def setUp(self):
        from transfers.models import Bank

        self.user = _make_user()
        for code, name, bank_code in (("palmpay", "PalmPay", "100033"),
                                      ("nombank", "NOMBANK MFB", "090194"),
                                      ("gtb", "Guaranty Trust Bank", "058")):
            Bank.objects.create(code=code, name=name, bank_code=bank_code, active=True,
                                color="#000")
        self.listed, _ = media.payment_request(CARDTONIC)

    def test_naming_the_bank_picks_its_account(self):
        picked, listed = router.listed_accounts(f"{self.listed} Send 5k to the nombank mfb")
        self.assertEqual(len(listed), 2)
        self.assertIn("7258846202", picked)
        self.assertNotIn("6620240247", picked)
        self.assertNotIn("[", picked)

    def test_the_number_in_the_list_or_the_account_number_picks_it(self):
        for answer in ("2", "7258846202"):
            with self.subTest(answer=answer):
                picked, _ = router.listed_accounts(f"{self.listed} {answer}")
                self.assertIn("7258846202", picked)
                self.assertNotIn("6620240247", picked)

    def test_the_place_in_the_list_is_never_read_as_the_amount(self):
        for amount, start in (("none", "send "), ("5,000", "send 5000 ")):
            listed, _ = media.payment_request(CARDTONIC.replace("amount=none", f"amount={amount}", 1))
            for answer in ("2", "the second one", "number 2", "last one"):
                picked, _rows = router.listed_accounts(f"{listed} {answer}", answer)
                self.assertEqual(picked, f"{start}7258846202 Nombank MFB", answer)
            # After an answer that named no account, the next one still counts.
            picked, _rows = router.listed_accounts(f"{listed} the blue one 2", "2")
            self.assertEqual(picked, f"{start}the blue one 7258846202 Nombank MFB")

    def test_first_alone_is_asked_about_when_first_bank_is_further_down(self):
        from transfers.models import Bank

        Bank.objects.create(code="firstbank", name="First Bank", bank_code="011", active=True)
        listed, _ = media.payment_request(
            "PAYMENT: account=several amount=5000\n"
            "ACCOUNT: account=8012345678 bank=OPay name=none\n"
            "ACCOUNT: account=3012345678 bank=First Bank name=none\nA page.")
        for answer, account in (("first", None), ("the first one", "8012345678 OPay"),
                                ("1", "8012345678 OPay"), ("first bank", "3012345678 First Bank")):
            picked, _rows = router.listed_accounts(f"{listed} {answer}", answer)
            if account is None:
                self.assertFalse(picked, answer)
            else:
                self.assertTrue(picked.endswith(account), (answer, picked))

    def test_an_account_number_beside_an_amount_is_read_whole(self):
        listed, _ = media.payment_request(CARDTONIC.replace("amount=none", "amount=5,000", 1))
        picked, _rows = router.listed_accounts(f"{listed} 7258846202", "7258846202")
        self.assertEqual(picked, "send 5000 7258846202 Nombank MFB")

    def test_no_bank_or_both_banks_is_not_a_pick(self):
        for answer in ("", "send 5k", "palmpay or nombank"):
            with self.subTest(answer=answer):
                picked, listed = router.listed_accounts(f"{self.listed} {answer}".strip())
                self.assertEqual(picked, None)
                self.assertEqual(len(listed), 2)

    def test_a_message_without_a_list_is_unchanged(self):
        self.assertEqual(router.listed_accounts("send 5k to 0123456789 gtb"),
                         ("send 5k to 0123456789 gtb", []))

    def _chat(self, *messages):
        before = len(_out())
        with patch.object(router, "payout_resolve_account",
                          return_value={"success": True, "name": "ADETAYO OGUNTIMEHIN"}) as enquiry, \
                patch("whatsapp.ai.llm_available", return_value=False):
            for text in messages:
                router.handle_inbound(MSISDN, text)
        return "\n".join(_out()[before:]), enquiry

    def test_the_picture_asks_which_and_the_bank_named_after_it_is_used(self):
        asked, enquiry = self._chat(self.listed)
        self.assertIn("The picture shows 2 accounts", asked)
        self.assertIn("1. PalmPay 6620240247", asked)
        self.assertIn("2. Nombank MFB 7258846202", asked)
        enquiry.assert_not_called()

        answered, enquiry = self._chat("Send 5k to the nombank mfb")
        self.assertNotIn("Which bank is 6620240247", answered)
        enquiry.assert_called_once_with("7258846202", "090194")

    def test_a_caption_naming_the_bank_goes_straight_to_that_account(self):
        _, enquiry = self._chat(f"Send 5k to the nombank mfb\n{self.listed}")
        enquiry.assert_called_once_with("7258846202", "090194")

    def test_the_account_number_answers_the_question(self):
        self._chat(self.listed)
        answered, _ = self._chat("7258846202")
        self.assertIn("How much would you like to send to NOMBANK MFB 7258846202?", answered)


class NotUnderstoodUnderACardTests(TestCase):
    """"I don't understand" under a card is not a cancel."""

    def setUp(self):
        self.user = _make_user()

    def test_the_card_is_kept_and_the_waiting_line_sent(self):
        for action, state in (("transfer", FLOW_PIN_STATE), ("unlock", FLOW_PIN_STATE),
                              ("setpin", FLOW_PIN_STATE), ("transfer", "pin")):
            for text in ("I don't understand", "I don't get it", "don't understand this",
                         "abeg i no understand", "Sorry, I didn't get that"):
                with self.subTest(action=action, state=state, text=text):
                    PendingAction.objects.all().delete()
                    pa = PendingAction.objects.create(
                        user=self.user, msisdn=MSISDN, action_type=action, state=state,
                        payload={"pin_attempts": 0, "app_approval_only": state == "pin"},
                        expires_at=timezone.now() + timedelta(minutes=5))
                    with patch.object(router, "reply") as reply:
                        router.handle_inbound(MSISDN, text)
                    self.assertTrue(PendingAction.objects.filter(pk=pa.pk).exists())
                    said = reply.call_args.args[1]
                    self.assertNotIn("cancel that", said.lower())
                    self.assertNotIn("cancelled", said.lower())

    def test_a_cancel_is_still_a_cancel(self):
        for text in ("cancel", "I don't understand, cancel it", "no", "don't send it",
                     "i don't want it"):
            with self.subTest(text=text):
                self.assertEqual(router._pending_reply_kind(text), "cancel")
