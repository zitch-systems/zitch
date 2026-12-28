"""Changing only the amount keeps the person (28 Dec 2026).

"Insufficient balance" ended the transfer, so "try 2k instead" was read as a new
request with nobody in it. The account is kept now, and every changed amount ends in a
new confirm card. A plain number under a card may be a PIN and is never an amount.
"""
from decimal import Decimal
from unittest.mock import patch

from wallet.models import Transaction

from . import router
from .models import ConversationState, PendingAction
from .test_chat_followups import ACCOUNT, _out
from .test_flows import MSISDN
from .test_short_messages import BOLA, ShortMessageCase

CARD = {**BOLA, "amount": "5000", "account": ACCOUNT, "narration": "rent"}


class LowBalanceTests(ShortMessageCase):

    def has(self, amount):
        patched = patch.object(router, "_fresh_wallet_balance", return_value=Decimal(amount))
        patched.start()
        self.addCleanup(patched.stop)

    def test_the_account_is_kept_and_a_lower_amount_opens_a_new_card(self):
        self.has("3000")
        out = self.say(f"send 5000 to {ACCOUNT} access")
        self.assertEqual(
            out, "Insufficient balance. You have ₦3,000.00, but this payment needs ₦5,010.75. "
                 "You were not charged.\n\nEnter a lower amount to send to Access Bank "
                 f'{ACCOUNT}, or reply "cancel".')
        self.enquiry.assert_not_called()
        for text in ("try 2,000 instead", "make it 2k", "2000", "let's do 2k"):
            with self.subTest(text=text):
                pa = PendingAction.objects.get()
                PendingAction.objects.filter(pk=pa.pk).update(state="amount")
                out = self.say(text)
                self.assertIn("Confirm transfer", out)
                self.assertIn("₦2,000.00 -> BRIGHTWAY ENTERPRISE", out)
                self.assertFalse(Transaction.objects.filter(direction=Transaction.OUT).exists())

    def test_after_the_name_check_the_person_is_named(self):
        # Enough for the amount, not for the bank's fee on top of it.
        self.has("5005")
        out = self.say(f"send 5000 to {ACCOUNT} access")
        self.assertIn("You have ₦5,005.00, but this payment needs ₦5,010.75. You were not charged.",
                      out)
        self.assertIn('Enter a lower amount to send to BRIGHTWAY ENTERPRISE (Access Bank), or reply '
                      '"cancel".', out)
        self.assertEqual(PendingAction.objects.get().state, "amount")

    def test_the_note_moves_to_the_new_amount(self):
        self.has("3000")
        self.assertFalse(router._has_live_funds(self.open(payload=CARD), self.user))
        self.assertEqual(PendingAction.objects.get().payload["narration"], "rent")
        self.say("2k")
        kept = PendingAction.objects.get().payload
        self.assertEqual((kept["amount"], kept["narration"]), ("2000", "rent"))

    def test_with_too_little_for_any_transfer_it_offers_add_money(self):
        self.has("20")
        for start in (lambda: self.say(f"send 5000 to {ACCOUNT} access"),
                      lambda: router._has_live_funds(self.open(payload=CARD), self.user)):
            start()
            self.assertIn("Insufficient balance. You have ₦20.00, but this payment needs ₦5,0",
                          _out()[-1])
            self.assertTrue(_out()[-1].endswith("You were not charged.\n\nReply *6* to add money."))
            self.assertFalse(PendingAction.objects.exists())

    def test_a_silent_check_opens_nothing(self):
        self.has("3000")
        self.assertFalse(router._has_live_funds(self.open(payload=CARD), self.user, notify=False))
        self.assertFalse(PendingAction.objects.exists())
        self.assertEqual(_out(), [])

    def test_cancel_and_the_menu_still_leave_it(self):
        self.has("3000")
        for text in ("cancel", "Meni"):
            with self.subTest(text=text):
                self.say(f"send 5000 to {ACCOUNT} access")
                self.say(text)
                self.assertFalse(PendingAction.objects.exists())

    def test_other_purchases_keep_their_own_message(self):
        self.has("100")
        pa = self.open("airtime", payload={"amount": "500", "phone": "08030000001"})
        self.assertFalse(router._has_live_funds(pa, self.user))
        self.assertEqual(_out(), ["Insufficient balance. You have ₦100.00, but this payment needs "
                                  "₦500.00. You were not charged."])


class ChangedAmountUnderACardTests(ShortMessageCase):

    def test_a_changed_amount_gets_a_new_card_for_the_same_person(self):
        for text in ("make it 3k", "3k", "₦3,000", "3000 naira", "try 3k instead", "no, make it 3k",
                     "change it to 3k", "just send 3k instead", "N3000"):
            with self.subTest(text=text):
                old = self.open(payload=CARD)
                out = self.say(text)
                self.assertFalse(self.is_open(old))
                self.assertIn("₦3,000.00 -> BRIGHTWAY ENTERPRISE", out)
                new = PendingAction.objects.get()
                self.assertEqual((new.payload["amount"], new.payload["account"],
                                  new.payload["bank_code"], new.payload["narration"]),
                                 ("3000", ACCOUNT, "044", "rent"))

    def test_a_plain_number_is_never_an_amount(self):
        for text in ("3000", "123", "it is 1234", "make it 3000", "12", "5000 pls", "482915"):
            with self.subTest(text=text):
                pa = self.open(payload=CARD)
                self.say(text)
                self.assertEqual(PendingAction.objects.get(pk=pa.pk).payload["amount"], "5000")
                self.assertEqual(PendingAction.objects.count(), 1)
        self.open(payload=CARD)
        self.assertEqual(self.say("make it 3000"),
                         "🔐 Your payment is still waiting. To change the amount, type it like *3k* "
                         "or *₦3,000*.")

    def test_send_3k_alone_may_be_for_someone_else(self):
        pa = self.open(payload=CARD)
        with patch.object(router, "_reopen_transfer") as again:
            self.say("send 3k")
        again.assert_not_called()
        self.assertFalse(self.is_open(pa))

    def test_the_same_amount_again_is_the_same_payment(self):
        pa = self.open(payload=CARD)
        with patch.object(router, "_send_pin_flow", return_value=True) as card:
            self.say("make it 5k")
        card.assert_called_once()
        self.assertTrue(self.is_open(pa))

    def test_a_payment_whose_pin_just_passed_is_not_paid_twice(self):
        pa = self.open(payload=CARD)
        PendingAction.objects.filter(pk=pa.pk).update(state=router.EXECUTING_STATE)
        with patch.object(router, "_current_action", return_value=pa):
            out = self.say("make it 3k")
        self.assertEqual(out, router.PAYMENT_GOING_THROUGH)
        self.assertEqual(PendingAction.objects.get().pk, pa.pk)

    def test_a_payment_that_is_already_over_opens_nothing_new(self):
        pa = self.open(payload=CARD)
        PendingAction.objects.all().delete()
        with patch.object(router, "_current_action", return_value=pa):
            self.say("make it 3k")
        self.assertFalse(PendingAction.objects.exists())

    def test_only_a_transfer_has_an_amount_to_change(self):
        self.open("airtime", payload={"amount": "500", "phone": "08030000001"})
        with patch.object(router, "_reopen_transfer") as again:
            self.say("make it 1k")
        again.assert_not_called()


class SamePersonTests(ShortMessageCase):

    def last(self, **over):
        Transaction.objects.create(**{
            "user": self.user, "service": "Transfer to BRIGHTWAY ENTERPRISE", "amount": Decimal("5000"),
            "direction": Transaction.OUT, "transaction_status": Transaction.SUCCESS,
            "reference": "TRF-1", "meta": {"account": ACCOUNT, "bank": "Access Bank"}, **over})
        ConversationState.for_msisdn(MSISDN).remember_txn("TRF-1")

    def test_the_same_person_is_the_last_one_paid_here(self):
        self.last()
        for text in ("send 2k to the same person", "send the same person 2k",
                     "send another 2k to same account"):
            with self.subTest(text=text):
                PendingAction.objects.all().delete()
                out = self.say(text)
                self.assertIn("Confirm transfer", out)
                self.assertIn("₦2,000.00 -> BRIGHTWAY ENTERPRISE", out)
                self.assertEqual(PendingAction.objects.get().state, "pin")

    def test_with_no_recent_transfer_out_nobody_is_guessed(self):
        self.assertNotIn("Confirm transfer", self.say("send 2k to the same person"))
        self.last(service="Airtime purchase", meta={})
        self.assertNotIn("Confirm transfer", self.say("send 2k to the same person"))

    def test_money_that_came_in_is_not_someone_paid(self):
        self.last(direction=Transaction.IN)
        self.assertNotIn("Confirm transfer", self.say("send 2k to the same person"))
