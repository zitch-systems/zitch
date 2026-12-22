"""Finding someone the customer has dealt with, by name (20 Dec 2026).

"send 3k to queen danjuma", "get queen danjuma account" and "search for queen
dajuma" were answered with "I can't search for people" or "I couldn't find
transaction to queen dajuma", although the customer had paid her minutes
before. Only the customer's own records are read, a misspelt word still
matches, and a name that fits two accounts opens nothing.
"""
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from transfers.models import Bank, Beneficiary
from wallet.models import Transaction

from . import router
from .people import find_recipients, name_score, narrow_recipients
from . import tests as base
from .tests import MSISDN, make_user
from .models import WhatsAppLink


class NameScoreTests(SimpleTestCase):
    def test_a_misspelt_word_still_matches(self):
        self.assertTrue(name_score("queen dajuma", "Transfer to QUEEN DANJUMA"))

    def test_word_order_and_a_first_name_alone_match(self):
        self.assertTrue(name_score("danjuma queen", "QUEEN DANJUMA"))
        self.assertTrue(name_score("queen", "QUEEN DANJUMA"))

    def test_every_word_must_match(self):
        self.assertFalse(name_score("queen okafor", "QUEEN DANJUMA"))

    def test_too_short_or_too_far_matches_nobody(self):
        self.assertFalse(name_score("jo", "JOHN DOE"))
        self.assertFalse(name_score("mtn", "MUTUMIN ABUBAKAR"))
        self.assertFalse(name_score("my account", "JOHN DOE"))


class PeopleByNameTests(TestCase):
    inbound = base.SavedPeopleTests.inbound
    replies = base.SavedPeopleTests.replies
    last_reply = base.SavedPeopleTests.last_reply

    def setUp(self):
        from django.test import Client
        from django.core.cache import cache

        self.client = Client()
        self.user, self.token = make_user()
        Bank.objects.create(code="wema", name="Wema Bank", bank_code="035", active=True)
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058", active=True)
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        cache.clear()
        # Reading someone's account is gated like history; these tests are
        # about what is found, not the unlock.
        self.enterContext(patch.object(router, "_needs_reauth", return_value=False))

    def queen(self, **kw):
        base = {"user": self.user, "name": "QUEEN DANJUMA", "account_number": "0459917849",
                "bank_name": "Wema Bank", "bank_code": "035"}
        return Beneficiary.objects.create(**{**base, **kw})

    def txn(self, ref, service, direction=Transaction.OUT, meta=None):
        return Transaction.objects.create(
            user=self.user, service=service, amount=Decimal("5000"), direction=direction,
            transaction_status=Transaction.SUCCESS, reference=ref, meta=meta or {})

    # --- paying by name -------------------------------------------------- #
    def test_a_misspelt_name_pays_the_one_account_it_fits(self):
        self.queen()
        with patch.object(router, "payout_resolve_account",
                          return_value={"success": True, "name": "QUEEN DANJUMA"}):
            self.inbound("send 3k to queen dajuma", "s1")
        joined = " ".join(self.replies())
        self.assertIn("QUEEN DANJUMA", joined)
        self.assertIn("0459917849", joined)

    def test_a_name_that_fits_two_accounts_asks_and_arms_nothing(self):
        self.queen()
        self.queen(account_number="0123456789", bank_name="GTBank", bank_code="058")
        self.inbound("send 3k to queen danjuma", "s2")
        answer = self.last_reply()
        self.assertIn("Which account", answer)
        self.assertNotIn("0459917849", answer)      # masked: a choice, not a directory
        self.assertIn("7849", answer)
        # The question is remembered; no payment is armed until it is answered.
        self.assertEqual([a.state for a in router.PendingAction.objects.filter(msisdn=MSISDN)],
                         [router.RECIPIENT_STATE])

    def test_naming_the_bank_picks_between_them(self):
        self.queen()
        self.queen(account_number="0123456789", bank_name="GTBank", bank_code="058")
        self.inbound("send 3k to queen danjuma wema", "s3")
        self.assertIn("0459917849", " ".join(self.replies()))

    def test_a_bank_name_alone_is_not_a_person(self):
        self.queen(name="JOHN DOE", bank_name="GTBank", account_number="0123456789")
        self.inbound("send 3k to gtbank", "s4")
        self.assertNotIn("0123456789", " ".join(self.replies()))

    # --- looking someone up --------------------------------------------- #
    def test_get_someones_account(self):
        self.queen()
        self.inbound("send me queen danjuma account details", "g1")
        answer = self.last_reply()
        self.assertIn("0459917849", answer)
        self.assertIn("Wema Bank", answer)

    def test_search_finds_the_payments_with_a_misspelt_name(self):
        self.queen()
        self.txn("ZT-Q1", "Transfer to QUEEN DANJUMA", meta={"recipient_name": "QUEEN DANJUMA"})
        self.inbound("Can you search for queen dajuma", "g2")
        answer = self.last_reply()
        self.assertIn("0459917849", answer)
        self.assertIn("Transfer to QUEEN DANJUMA", answer)

    def test_someone_who_only_paid_you_has_no_account_to_give(self):
        self.txn("ZT-IN1", "Transfer from ADETAYO BELLO", direction=Transaction.IN,
                 meta={"counterparty": "ADETAYO BELLO"})
        self.inbound("get adetayo account", "g3")
        answer = self.last_reply()
        self.assertIn("only keep account numbers for people you've paid", answer)
        self.assertIn("ADETAYO BELLO", answer)

    def test_an_explicit_ask_for_nobody_says_so(self):
        self.inbound("get tunde account", "g4")
        self.assertIn("couldn't find anyone called", self.last_reply())

    def test_find_without_a_match_is_left_to_the_rest_of_the_router(self):
        self.assertIsNone(router.person_lookup_intent(self.user, "find my balance"))
        self.assertIsNone(router.person_lookup_intent(self.user, "search for data plans"))
        self.assertIsNone(router.person_lookup_intent(self.user, "get my account number"))
        self.assertIsNone(router.person_lookup_intent(
            self.user, "please send money to my gtbank account"))

    def test_another_customers_recipients_are_never_searched(self):
        other, _ = make_user(phone="08010000099", email="other@zitch.test")
        self.queen(user=other)
        self.inbound("get queen danjuma account", "g5")
        self.assertNotIn("0459917849", self.last_reply())

    # --- history ------------------------------------------------------- #
    def test_history_finds_a_misspelt_recipient(self):
        self.txn("ZT-Q2", "Transfer to QUEEN DANJUMA")
        rows = router._find_txns(self.user, recipient="queen dajuma")
        self.assertEqual([t.reference for t in rows], ["ZT-Q2"])

    def test_history_finds_money_received_by_the_payers_name(self):
        self.txn("ZT-IN2", "Wallet funding", direction=Transaction.IN,
                 meta={"counterparty": "QUEEN DANJUMA"})
        rows = router._find_txns(self.user, recipient="queen danjuma")
        self.assertEqual([t.reference for t in rows], ["ZT-IN2"])

    def test_the_model_can_ask_for_a_person(self):
        self.queen()
        self.assertTrue(router.dispatch_intent(
            self.user, MSISDN, {"name": "find_person", "input": {"name": "queen danjuma"}}))
        self.assertIn("0459917849", self.last_reply())

    def test_the_models_transfer_to_a_name_pays_that_account(self):
        self.queen()
        router.dispatch_intent(self.user, MSISDN, {"name": "transfer", "input": {
            "amount": 3000, "beneficiary_ref": "queen danjuma"}})
        self.assertIn("0459917849", " ".join(self.replies()))


class PinTipTests(SimpleTestCase):
    def test_the_tip_says_how_to_pin(self):
        self.assertIn("Pin", router.PIN_TIP)


class WhichBankAndWhichRowTests(TestCase):
    """The bank or the place in the list is part of the instruction."""

    def setUp(self):
        self.user, _ = make_user()
        for code, name, bank_code in (
                ("opay", "OPay", "100004"), ("firstbank", "First Bank", "011"),
                ("gtb", "GTBank", "058"), ("kuda", "Kuda MFB", "090267"),
                ("access", "Access Bank", "044"), ("aella", "Aella MFB", "090614")):
            Bank.objects.create(code=code, name=name, bank_code=bank_code, active=True)

    def paid(self, bank, code, number="0123456789", name="ADA OBI", **kw):
        return Beneficiary.objects.create(
            user=self.user, name=name, bank_name=bank, bank_code=code,
            account_number=number, **kw)

    def test_a_banks_long_name_is_that_bank(self):
        self.paid("GTBank", "058")
        kuda = self.paid("Kuda MFB", "090267", "2012345678")
        for said in ("Kuda Microfinance Bank", "Kuda", "kuda mfb"):
            found = find_recipients(self.user, "ada", said)
            self.assertEqual((found.rows, found.other_banks), ([kuda], False), said)

    def test_a_bank_we_cannot_place_is_asked_about_never_ignored(self):
        self.paid("GTBank", "058")
        for said in ("Grooming MFB", "Aella", "First Bank Nigeria", "Access Microfinance Bank",
                     "Kuda Microfinance Bank"):
            found = find_recipients(self.user, "ada", said)
            self.assertTrue(found.other_banks, said)
            self.assertTrue(found.bank, said)

    def test_an_unlisted_bank_still_matches_its_own_saved_row(self):
        self.paid("GTBank", "058")
        row = self.paid("Grooming Microfinance Bank", "090195", "1112223334")
        found = find_recipients(self.user, "ada", "Grooming MFB")
        self.assertEqual((found.rows, found.other_banks), ([row], False))

    def test_words_that_name_no_bank_are_not_one(self):
        row = self.paid("GTBank", "058")
        found = find_recipients(self.user, "ada", "bank")
        self.assertEqual((found.rows, found.other_banks), ([row], False))

    def test_an_ordinal_is_a_place_in_the_list(self):
        rows = [self.paid("OPay", "100004", "8012345678"), self.paid("First Bank", "011", "3012345678"),
                self.paid("GTBank", "058")]
        for said, place in (("the first one", 0), ("first one", 0), ("second", 1),
                            ("the second one", 1), ("2nd", 1), ("the last one", 2), ("3", 2)):
            self.assertEqual(narrow_recipients(rows, said), [rows[place]], said)
        self.assertEqual(narrow_recipients(rows, "first bank"), [rows[1]])
        # "First" alone could be either, so it is not chosen between.
        self.assertEqual(narrow_recipients(rows, "first"), rows[:2])
        self.assertEqual(narrow_recipients(rows, "9"), [])

    def test_my_and_a_person_is_the_person(self):
        mum = self.paid("GTBank", "058", nickname="Mum", saved=True)
        self.assertEqual(find_recipients(self.user, "my mum").rows, [mum])
        self.assertEqual(find_recipients(self.user, "my ada").rows, [mum])
        self.assertEqual(find_recipients(self.user, "my landlord").rows, [])

    def test_a_retired_bank_row_is_paid_at_the_bank_it_became(self):
        Bank.objects.create(code="nombank", name="NOMBANK MFB", bank_code="090645", active=True)
        Bank.objects.create(code="fsdhx", name="FSDH MERCHANT BANK LIMIT", bank_code="400001", active=True)
        old = self.paid("Amucha Microfinance Bank", "090645")
        self.assertEqual(router._bank_on_file(old).name, "NOMBANK MFB")
        old = self.paid("FSDH Merchant Bank", "601", "1112223334")
        self.assertEqual(router._bank_on_file(old).name, "FSDH MERCHANT BANK LIMIT")
        same = self.paid("GTBank", "058", "9998887776")
        self.assertEqual(router._bank_on_file(same).name, "GTBank")
