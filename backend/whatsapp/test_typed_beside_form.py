"""5 Dec 2026 audit: answers typed in the chat while a form is open, a reply
button tapped after its card is gone, and courtesies ("ok", "hello there")."""
from django.test import override_settings

from transfers.models import Bank, Beneficiary

from . import flows, router
from .models import PendingAction
from .test_release2 import MSISDN
from .test_release3 import OWN, SEND_ON, VTU_ON, _SendBase, _VtuBase


def _said(sent):
    return "\n".join(str(s) for s in sent)


@override_settings(WHATSAPP_FLOW=VTU_ON)
class TypedBesideVtuFormTests(_VtuBase):

    def test_an_amount_alone_buys_airtime_for_the_number_on_the_form(self):
        self.open()
        sent, flow = self.say("500")
        self.assertNotIn("didn't get that", _said(sent))
        pa = PendingAction.objects.get(msisdn=MSISDN)
        self.assertEqual((pa.action_type, pa.state), ("airtime", flows.FLOW_PIN_STATE))
        self.assertEqual((pa.payload["amount"], pa.payload["phone"]), ("500.00", OWN))
        self.assertEqual(flow.call_args.kwargs["screen"], "PIN_SCREEN")

    def test_a_number_then_an_amount_buys_for_that_number(self):
        self.open()
        sent, _ = self.say("08051234567")
        self.assertIn("Got it", _said(sent))
        self.assertEqual(PendingAction.objects.get(msisdn=MSISDN).state, flows.FLOW_VTU_STATE)
        self.say("1k")
        pa = PendingAction.objects.get(msisdn=MSISDN)
        self.assertEqual((pa.state, pa.payload["amount"], pa.payload["phone"]),
                         (flows.FLOW_PIN_STATE, "1000.00", "08051234567"))

    def test_a_network_name_is_part_of_the_answer_not_a_new_request(self):
        self.open()
        sent, _ = self.say("mtn")
        self.assertNotIn("leaving", _said(sent))
        self.assertEqual(PendingAction.objects.get(msisdn=MSISDN).state, flows.FLOW_VTU_STATE)

    def test_another_request_still_leaves_the_form(self):
        self.open()
        sent, _ = self.say("check my balance")
        self.assertIn("leaving that purchase", _said(sent))


@override_settings(WHATSAPP_FLOW=SEND_ON)
class TypedBesideSendFormTests(_SendBase):

    def test_amount_account_and_bank_in_three_messages_start_the_transfer(self):
        self.open()
        sent, _ = self.say("5000")
        self.assertIn("account number", _said(sent))
        sent, _ = self.say("0123456789")
        self.assertIn("bank", _said(sent))
        sent, _ = self.say("gtb")
        self.assertNotIn("didn't get that", _said(sent))
        self.assertNotIn("leaving", _said(sent))
        pa = PendingAction.objects.get(msisdn=MSISDN)
        self.assertNotEqual(pa.state, flows.FLOW_FORM_STATE)
        self.assertEqual((pa.state, pa.payload["account"], pa.payload["bank_code"], pa.payload["amount"]),
                         (flows.FLOW_PIN_STATE, "0123456789", "058", "5000"))


@override_settings(WHATSAPP_FLOW=SEND_ON)
class NamedBesideSendFormTests(_SendBase):
    """The Send money card says to type "send 5k to Ada". Under the card that was
    answered with "Now send the 10-digit account number", though the same words
    paid Ada when the card was not open."""

    def setUp(self):
        super().setUp()
        self.ada = self.paid("ADA OBI", "0142867395")
        Bank.objects.get_or_create(code="100004", defaults={
            "name": "OPay", "bank_code": "100004", "color": "#1dcf9f", "active": True})

    def paid(self, name, account, bank="GTBank", code="058"):
        return Beneficiary.objects.create(user=self.user, name=name, account_number=account,
                                          bank_name=bank, bank_code=code)

    def typed(self, *messages):
        """What the bot said to the last of these, and the action left open."""
        PendingAction.objects.filter(msisdn=MSISDN).delete()
        self.open()
        for text in messages:
            sent, flow = self.say(text)
        return _said(sent), flow, PendingAction.objects.filter(msisdn=MSISDN).first()

    def assertPaysAda(self, *messages):
        said, flow, pa = self.typed(*messages)
        self.assertNotIn("account number", said)
        self.assertEqual((pa.action_type, pa.state, pa.payload["account"], pa.payload["amount"]),
                         ("transfer", flows.FLOW_PIN_STATE, self.ada.account_number, "5000"))
        self.assertEqual(flow.call_args.kwargs["screen"], "PIN_SCREEN")
        return pa

    def test_the_cards_own_example_pays_someone_paid_before(self):
        for text in ("send 5k to Ada", "Send 5000 to ada obi", "5k to ada", "pay ada 5k",
                     "abeg send me 5k to ada", "transfer N5,000 naira to Ada please",
                     "send 5k to ada gtbank"):
            with self.subTest(text=text):
                self.assertPaysAda(text)

    def test_an_amount_then_a_name_in_two_messages(self):
        for messages in (("5000", "ada"), ("5k", "to Ada"), ("ada", "5000"), ("send to ada", "5k")):
            with self.subTest(messages=messages):
                self.assertPaysAda(*messages)

    def test_what_the_money_is_for_goes_with_it(self):
        self.assertEqual(self.assertPaysAda("send 5k to Ada for rent").payload["narration"], "rent")

    def test_only_one_action_is_left_open(self):
        self.assertPaysAda("send 5k to Ada")
        self.assertEqual(PendingAction.objects.filter(msisdn=MSISDN).count(), 1)

    def test_two_people_of_that_name_are_asked_about(self):
        self.paid("ADA BELLO", "0211908745")
        said, _, pa = self.typed("send 5k to ada")
        self.assertIn("Which account should I send ₦5,000.00 to?", said)
        self.assertEqual((pa.state, pa.payload["amount"]), (router.RECIPIENT_STATE, "5000"))

    def test_someone_never_paid_is_named_and_their_account_completes_it(self):
        said, _, pa = self.typed("send 5k to Bola")
        self.assertIn("Bola", said)
        self.assertIn("account number", said)
        self.assertIn("bank", said)
        self.assertEqual(pa.state, flows.FLOW_FORM_STATE)
        self.say("0123456789 gtb")
        pa = PendingAction.objects.get(msisdn=MSISDN)
        self.assertEqual((pa.state, pa.payload["account"], pa.payload["bank_code"], pa.payload["amount"]),
                         (flows.FLOW_PIN_STATE, "0123456789", "058", "5000"))

    def test_a_bank_on_its_own_is_a_piece_of_the_answer_not_a_person(self):
        self.paid("OPAYEMI ALABI", "0302117786")
        for messages in (("send 5k to opay",), ("5000", "opay"), ("opay", "5000")):
            with self.subTest(messages=messages):
                said, _, pa = self.typed(*messages)
                self.assertIn("account number", said)
                self.assertEqual(pa.state, flows.FLOW_FORM_STATE)

    def test_a_relation_is_called_yours_not_mine(self):
        said, _, _ = self.typed("send 5k to my brother")
        self.assertIn("*your brother*", said)

    def test_your_own_account_elsewhere_asks_only_for_its_number(self):
        said, _, pa = self.typed("send 5k to my opay")
        self.assertIn("You haven't sent to your OPay account", said)
        self.assertEqual((pa.state, pa.payload["amount"]), ("account", "5000"))

    def test_a_question_is_not_a_name(self):
        said, _, pa = self.typed("how do i send 5k")
        self.assertNotIn("How Do", said)
        self.assertEqual(pa.state, flows.FLOW_FORM_STATE)

    def test_a_second_whole_instruction_replaces_the_first(self):
        said, _, pa = self.typed("send 2k to Bola", "send 5k to Ada")
        self.assertEqual((pa.state, pa.payload["account"], pa.payload["amount"]),
                         (flows.FLOW_PIN_STATE, self.ada.account_number, "5000"))
        said, _, pa = self.typed("send 2k to Bola", "send 3k to Chidi")
        self.assertIn("Chidi", said)
        self.assertEqual(pa.payload["typed"], ["send 3k to Chidi"])

    def test_a_name_without_an_amount_still_asks_for_what_is_missing(self):
        said, _, pa = self.typed("ada")
        self.assertIn("the amount", said)
        self.assertEqual(pa.state, flows.FLOW_FORM_STATE)

    def test_an_account_number_beats_a_name(self):
        said, _, pa = self.typed("send 5k to ada 0123456789 gtb")
        self.assertEqual((pa.state, pa.payload["account"]), (flows.FLOW_PIN_STATE, "0123456789"))


class CardGoneAndCourtesyTests(_VtuBase):

    def test_tier_buttons_still_work_after_the_card_is_gone(self):
        for tap in ("tier2", "tier3"):
            with self.subTest(tap=tap):
                sent, _ = self.say(tap)
                self.assertNotIn("didn't get that", _said(sent))
                self.assertTrue(sent)

    def test_later_and_courtesies_get_a_short_answer(self):
        for text in ("later", "ok", "thanks", "👍", "hello there", "good morning"):
            with self.subTest(text=text):
                sent, _ = self.say(text)
                self.assertNotIn("didn't get that", _said(sent))
                self.assertTrue(sent)
