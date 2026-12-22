"""Paying someone from history, as typed on 22 Dec 2026.

"Send 1k to my opay" was answered with the customer's own Zitch account details.
"Send me 1k to adetayo opay" was answered "I found more than one person by that
name... say the full name and the bank", though it named the bank, and listed one
account twice. "Opay" in reply was then read as a new message about nothing.
"""
import time
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from transfers.models import Bank, Beneficiary

from . import router
from . import tests as base
from .models import PendingAction, WhatsAppLink
from .tests import MSISDN, make_user

FULL = "ADETAYO ADEOLA BALOGUN"


class RecipientMemoryTests(TestCase):
    inbound = base.SavedPeopleTests.inbound
    replies = base.SavedPeopleTests.replies
    last_reply = base.SavedPeopleTests.last_reply

    def setUp(self):
        from django.core.cache import cache
        from django.test import Client

        self.client = Client()
        self.user, _ = make_user()
        for code, name, bank_code in (("opay", "OPay", "100004"), ("palmpay", "PalmPay", "100033"),
                                      ("wema", "Wema Bank", "035"), ("access", "Access Bank", "044"),
                                      ("gtb", "GTBank", "058")):
            Bank.objects.create(code=code, name=name, bank_code=bank_code, active=True)
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        cache.clear()
        self.enterContext(patch.object(router, "_needs_reauth", return_value=False))
        self.enquiry = self.enterContext(patch.object(
            router, "payout_resolve_account", return_value={"success": True, "name": FULL}))

    def paid(self, account, bank, code, name=FULL, **kw):
        return Beneficiary.objects.create(user=self.user, name=name, account_number=account,
                                          bank_name=bank, bank_code=code, **kw)

    def history(self):
        """One person at four banks, one account stored twice. All made up."""
        self.opay = self.paid("8100004410", "OPay", "100004")
        self.paid("6600000555", "PalmPay", "100033", name="Giftshop(Adetayo Balogun)")
        self.paid("0200006612", "Wema/ALAT", "035", nickname="Light money", saved=True)
        self.paid("0200006612", "Wema Bank", "035")
        self.paid("0100001290", "Access Bank", "044")

    def armed(self):
        return PendingAction.objects.filter(msisdn=MSISDN, state="pin").first()

    def assertPaying(self, account, amount):
        pa = self.armed()
        self.assertIsNotNone(pa, self.last_reply())
        self.assertEqual((pa.payload["account"], Decimal(pa.payload["amount"])),
                         (account, Decimal(amount)))

    # --- the name and the bank are enough ---------------------------------- #
    def test_name_and_bank_go_straight_to_the_confirm_card(self):
        self.history()
        for i, text in enumerate((
                "send 2k to adetayo opay", "Send me 2k to adetayo opay",
                "abeg send 2k to Adetayo's opay", "transfer ₦2,000 to adetayo on opay",
                "send adetayo opay 2k", "pay 2000 naira to adetayo balogun opay pls")):
            with self.subTest(text=text):
                self.inbound("cancel", f"c{i}")
                self.inbound(text, f"m{i}")
                self.assertPaying("8100004410", "2000")

    def test_a_wall_of_spaces_does_not_hold_up_everyone_else(self):
        # Several parts of the pattern could take the same spaces: this message held
        # the process, and every customer it serves, for over two seconds, and one of
        # WhatsApp's full length for hours.
        for text in ("send ada" + " " * 100 + "1" + " " * 100 + "x",
                     "send 1" + " \n" * 600 + "to ada" + "\t" * 1200 + "!x"):
            with self.subTest(text=text[:8]):
                started = time.process_time()
                self.assertFalse(router._start_transfer_to_saved(self.user, MSISDN, text))
                self.assertLess(time.process_time() - started, 0.5)
        self.history()
        self.inbound("send   2k \n to  adetayo\topay", "s1")    # untidy, not hostile
        self.assertPaying("8100004410", "2000")

    def test_the_models_bank_is_used_with_the_models_name(self):
        self.history()
        self.assertTrue(router.dispatch_intent(self.user, MSISDN, {"name": "transfer", "input": {
            "amount": 1000, "beneficiary_ref": "adetayo", "bank_name": "OPay"}}))
        self.assertPaying("8100004410", "1000")

    def test_a_named_bank_they_were_never_paid_at_is_never_swapped(self):
        # The model's bank used to be dropped, which paid the Wema account here.
        self.paid("0459917849", "Wema Bank", "035", name="QUEEN DANJUMA")
        for send in (lambda: self.inbound("send 3k to queen danjuma opay", "x1"),
                     lambda: router.dispatch_intent(self.user, MSISDN, {
                         "name": "transfer", "input": {"amount": 3000, "bank_name": "OPay",
                                                       "beneficiary_ref": "queen danjuma"}})):
            send()
            self.assertIsNone(self.armed())
            self.assertIn("haven't paid them at OPay", self.last_reply())
        self.enquiry.assert_not_called()

    def test_a_known_account_is_paid_at_the_bank_it_was_paid_at(self):
        # The rail lists FCMB and its microfinance arm, whose names read the same.
        # The bank of someone already paid was read back from its name, so this
        # money went to the microfinance bank, or the customer was asked which.
        for code, name, bank_code in (("fcmb", "FCMB", "000003"),
                                      ("nip090409", "FCMB MICROFINANCE BANK", "090409"),
                                      ("flutterwave", "Flutterwave MFB (Orokam)", "090567")):
            Bank.objects.create(code=code, name=name, bank_code=bank_code, active=True)
        for i, (person, account, bank, code, at) in enumerate((
                ("NGOZI EZE", "3319328210", "FCMB", "000003", "000003"),
                ("MUSA BELLO", "3012345678", "FCMB", "000003", "000003"),
                ("IFE ALABI", "3319328211", "FCMB MICROFINANCE BANK", "090409", "090409"),
                ("BOLA AINA", "3319328212", "FCMB", "214", "000003"),            # code since corrected
                ("UCHE NNA", "3319328213", "OROKAM MFB", "090567", "090567"))):  # bank since renamed
            self.paid(account, bank, code, name=person)
            for amount in ("2k", ""):
                with self.subTest(person=person, amount=amount):
                    router._clear_actions(MSISDN)
                    router._pay_named(self.user, MSISDN, router.parse_amount(amount), person)
                    if not amount:
                        self.inbound("2k", f"amount{i}")
                    self.assertPaying(account, "2000")
                    self.assertEqual(self.armed().payload["bank_code"], at)

    def test_a_known_account_that_has_changed_hands_is_pointed_out(self):
        # OPay and PalmPay accounts are phone numbers, and numbers get reissued.
        # "Paying Mum" was said over a card naming a stranger, and nothing more.
        mum = self.paid("8100004410", "OPay", "100004", nickname="Mum", saved=True)
        for i, (now, warned) in enumerate((("CHUKWUDI OKORO", True), ("BALOGUN ADETAYO", False))):
            for text in ("send 2k to mum", "2k 8100004410 opay"):
                with self.subTest(now=now, text=text):
                    self.enquiry.return_value = {"success": True, "name": now}
                    self.inbound("cancel", f"c{i}{text}")
                    before = len(self.replies())
                    self.inbound(text, f"m{i}{text}")
                    said = "\n".join(self.replies()[before:])
                    self.assertPaying("8100004410", "2000")
                    self.assertEqual("now belongs to CHUKWUDI OKORO, not " + mum.name in said, warned)

    def test_a_named_bank_is_never_read_past(self):
        # Each names a bank these people were never paid at, and each paid their one
        # account on file, at GTBank: "opay" passed for the start of "Opayemi", and
        # "uba" for the start of "Ubah".
        opayemi = self.paid("0123456789", "GTBank", "058", name="ADA OPAYEMI")
        self.paid("0123456780", "GTBank", "058", name="CHIDI UBAH")
        self.paid("0123456781", "GTBank", "058", name="GRACE HOPE")
        self.paid("0123456782", "AELLA MICROFINANCE BANK", "090614", name="BOLA AINA")
        for code, name, bank_code in (("uba", "UBA", "033"), ("hope", "Hope PSB", "120002"),
                                      ("nip090614", "AELLA MICROFINANCE BANK", "090614")):
            Bank.objects.create(code=code, name=name, bank_code=bank_code, active=True)

        def model(who, bank):
            router.dispatch_intent(self.user, MSISDN, {"name": "transfer", "input": {
                "amount": 3000, "beneficiary_ref": who, "bank_name": bank}})

        def typed(text):
            self.inbound(text, f"t{text}")

        for send, said, told in (
                (model, ("ada", "Paga"), "haven't paid them at Paga before"),
                (typed, ("send 3k to ada opay",), "haven't paid them at OPay before"),
                (typed, ("send 3k to chidi uba",), "haven't paid them at UBA before"),
                (model, ("chidi uba", None), "haven't paid them at UBA before")):
            with self.subTest(said=said):
                router._clear_actions(MSISDN)
                send(*said)
                self.assertIsNone(self.armed())
                self.assertIn(told, self.last_reply())
        # A surname that is also a bank is a surname, and a bank said another way is
        # still that bank.
        for send, said, account in (
                (typed, ("send 3k to grace hope",), "0123456781"),
                (typed, ("send 3k to ada opayemi",), "0123456789"),
                (typed, ("send 3k to ada opayemi gtb",), "0123456789"),
                (model, ("ada", "GTBank Nigeria Plc"), "0123456789"),
                (model, ("ada", "same bank"), "0123456789"),
                (model, ("bola", "Aella"), "0123456782")):
            with self.subTest(still=said):
                router._clear_actions(MSISDN)
                send(*said)
                self.assertPaying(account, "3000")
        # The other Ada is the one with an OPay account.
        self.paid("8100004410", "OPay", "100004", name="ADA EZE")
        for send, said in ((typed, ("send 3k  to ada opay",)), (model, ("ada opay", None)),
                           (model, ("ada opay", "OPay"))):
            with self.subTest(not_=opayemi.name, said=said):
                router._clear_actions(MSISDN)
                send(*said)
                self.assertPaying("8100004410", "3000")

    # --- asking, and hearing the answer ------------------------------------ #
    def test_one_account_under_two_bank_spellings_is_listed_once(self):
        self.history()
        self.inbound("send 1k to adetayo", "l1")
        self.assertEqual(self.last_reply().count("6612"), 1)
        self.assertEqual(self.last_reply().count("4410"), 1)

    def test_the_same_number_at_two_banks_is_two_accounts(self):
        self.paid("8100004410", "OPay", "100004")
        self.paid("8100004410", "PalmPay", "100033")
        self.inbound("send 1k to adetayo", "t1")
        self.assertEqual(self.last_reply().count("4410"), 2)

    def test_the_reply_answers_the_question(self):
        self.history()
        for i, answer in enumerate(("Opay", "opay please", "4410", "adetayo opay", "the opay one")):
            with self.subTest(answer=answer):
                self.inbound("cancel", f"c{i}")
                self.inbound("send 1k to adetayo", f"q{i}")
                self.assertIsNone(self.armed())
                self.inbound(answer, f"a{i}")
                self.assertPaying("8100004410", "1000")

    def test_a_number_picks_the_row_it_was_shown_beside(self):
        self.history()
        self.inbound("send 1k to adetayo", "n1")
        ids = PendingAction.objects.get(msisdn=MSISDN).payload["ids"]
        self.inbound("2", "n2")
        self.assertPaying(Beneficiary.objects.get(pk=ids[1]).account_number, "1000")

    def test_a_number_never_moves_to_the_next_person(self):
        # Someone on the list is removed in the app while it is open: "2" then meant
        # whoever had moved up into second place.
        for account, name in (("8100004410", "ADA EZE"), ("8100004411", "ADA OBI"),
                              ("8100004412", "ADA UDO")):
            self.paid(account, "OPay", "100004", name=name)
        self.inbound("send 1k to ada", "g1")
        first, second, third = PendingAction.objects.get(msisdn=MSISDN).payload["ids"]
        Beneficiary.objects.get(pk=first).delete()
        self.inbound("2", "g2")
        self.assertIsNone(self.armed())
        self.assertEqual(PendingAction.objects.get(msisdn=MSISDN).payload["ids"], [second, third])
        self.inbound("1", "g3")
        self.assertPaying(Beneficiary.objects.get(pk=second).account_number, "1000")

    def test_an_answer_that_fits_nothing_asks_again_and_pays_nobody(self):
        self.history()
        self.inbound("send 1k to adetayo", "r1")
        for i, text in enumerate(("9", "gtbank", "123456", "tunde")):
            self.inbound(text, f"r2{i}")
            self.assertIsNone(self.armed())
            self.assertIn("Tap an account", self.last_reply())

    def test_a_new_request_replaces_the_question(self):
        self.history()
        self.inbound("send 1k to adetayo", "w1")
        self.inbound("send 5k to adetayo access", "w2")
        self.assertPaying("0100001290", "5000")
        self.inbound("cancel", "w3")
        self.inbound("send 1k to adetayo", "w4")
        self.inbound("balance", "w5")
        self.assertIn("50,000", self.last_reply())

    def test_the_purpose_survives_the_question(self):
        self.history()
        router.dispatch_intent(self.user, MSISDN, {"name": "transfer", "input": {
            "amount": 1000, "beneficiary_ref": "adetayo", "narration": "rent"}})
        self.inbound("opay", "p1")
        self.assertPaying("8100004410", "1000")
        self.assertEqual(self.armed().payload.get("narration"), "rent")

    def test_a_known_person_without_an_amount_is_asked_only_for_it(self):
        self.history()
        router.dispatch_intent(self.user, MSISDN, {"name": "transfer", "input": {
            "amount": None, "beneficiary_ref": "adetayo", "bank_name": "opay"}})
        self.assertIn("How much", self.last_reply())
        self.inbound("2k", "h1")
        self.assertPaying("8100004410", "2000")

    # --- "my opay" --------------------------------------------------------- #
    def test_my_opay_is_the_customers_own_account_there(self):
        self.user.first_name, self.user.last_name = "Adetayo", "Balogun"
        self.user.save()
        self.history()
        self.paid("8199999999", "OPay", "100004", name="ADETAYO BELLO")   # someone else
        self.inbound("Send 1k to my opay", "o1")
        self.assertPaying("8100004410", "1000")

    def test_my_opay_never_paid_asks_for_its_number_and_keeps_the_bank(self):
        self.inbound("Send 1k to my opay", "o2")
        self.assertIn("OPay account", self.last_reply())
        self.inbound("8100004410", "o3")
        self.assertPaying("8100004410", "1000")
        self.assertEqual(self.armed().payload["bank_code"], "100004")

    def test_my_landlord_is_not_the_customers_own_account(self):
        self.user.first_name, self.user.last_name = "Adetayo", "Balogun"
        self.user.save()
        self.history()
        self.inbound("send 1k to my landlord", "o4")
        self.assertIsNone(self.armed())

    # --- boundaries -------------------------------------------------------- #
    def test_a_person_whose_name_is_also_a_bank_word_is_still_a_person(self):
        self.paid("0123456789", "GTBank", "058", name="ACCESS ADA")
        self.inbound("send 1k to ada access", "b1")
        self.assertPaying("0123456789", "1000")

    def test_nobody_elses_history_is_used(self):
        other, _ = make_user(phone="08010000099", email="other@zitch.test")
        Beneficiary.objects.create(user=other, name=FULL, account_number="8100004410",
                                   bank_name="OPay", bank_code="100004")
        self.inbound("send 2k to adetayo opay", "z1")
        self.assertIsNone(self.armed())
        self.assertNotIn("4410", " ".join(self.replies()))


    # --- one name check, not two ------------------------------------------- #
    def pay(self, stale=False):
        self.history()
        self.inbound("send 1k to adetayo opay", "e1")
        self.assertEqual(self.enquiry.call_count, 1)
        pa = self.armed()
        if stale:
            pa.payload["name_checked"]["at"] -= 600
        with patch.object(router, "execute_payout", side_effect=router.PayoutError(
                "provider", "stop here")) as payout:
            router._exec_transfer(pa, self.user, MSISDN)
        return payout

    def test_a_name_the_bank_just_gave_is_not_asked_for_again(self):
        with self.settings(WHATSAPP_NAME_CHECK_FRESH_SECONDS=90):
            payout = self.pay()
        self.assertEqual(self.enquiry.call_count, 1)
        self.assertEqual(payout.call_args.args[2:5:2], ("8100004410", FULL))

    def test_an_old_name_is_checked_again_and_a_changed_holder_is_refused(self):
        self.enquiry.side_effect = [{"success": True, "name": FULL},
                                    {"success": True, "name": "SOMEBODY ELSE"}]
        with self.settings(WHATSAPP_NAME_CHECK_FRESH_SECONDS=90):
            payout = self.pay(stale=True)
        payout.assert_not_called()
        self.assertIn("SOMEBODY ELSE", self.last_reply())


class NameCheckFreshnessTests(SimpleTestCase):
    def fresh(self, age=5, window=90, bank="058", **change):
        with patch.object(router.time, "time", return_value=1_000_000):
            stamp = router.name_check_stamp("0123456789", "058")
        payload = {"account": "0123456789", "name_checked": stamp, **change}
        with self.settings(WHATSAPP_NAME_CHECK_FRESH_SECONDS=window), \
                patch.object(router.time, "time", return_value=1_000_000 + age):
            return router.name_check_is_fresh(payload, bank)

    def test_only_a_recent_check_of_this_very_account_counts(self):
        self.assertTrue(self.fresh())
        self.assertFalse(self.fresh(age=91))
        self.assertFalse(self.fresh(age=-60))
        self.assertFalse(self.fresh(window=0))
        self.assertFalse(self.fresh(bank="044"))
        self.assertFalse(self.fresh(account="0123456780"))
        self.assertFalse(self.fresh(name_checked=None))
        self.assertFalse(self.fresh(name_checked={"at": "x", "for": "058:0123456789"}))
