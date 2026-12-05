"""5 Dec 2026 audit: answers typed in the chat while a form is open, a reply
button tapped after its card is gone, and courtesies ("ok", "hello there")."""
from django.test import override_settings

from . import flows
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
