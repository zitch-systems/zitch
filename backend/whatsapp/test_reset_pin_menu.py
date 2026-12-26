"""Reset PIN on the WhatsApp menu, and asking for it in the customer's own words
(26 Dec 2026)."""
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from . import release2, router
from .models import PendingAction, WaMessageLog, WhatsAppLink
from .pin_words import asks_pin_reset
from .tests import MSISDN, make_user


class WordsTests(SimpleTestCase):

    def test_ways_people_ask(self):
        for text in ("reset pin", "Reset PIN.", "PIN reset", "reset my pin", "pls reset my pin",
                     "I want to reset my pin", "how do I change my transaction pin?",
                     "forgot pin", "I forgot my pin", "i forget my PIN", "I've forgotten my pin",
                     "i don't remember my pin", "I don’t know my pin", "cant remember my pin",
                     "I no remember my pin", "I lost my pin", "my pin is locked", "pin blocked",
                     "new pin", "I need a new pin", "i want to create a new pin", "set pin",
                     "change my 6 digit pin", "rest my pin", "unlock my pin"):
            with self.subTest(text=text):
                self.assertTrue(asks_pin_reset(text))

    def test_messages_about_something_else(self):
        for text in ("", "pin", "exam pin", "buy waec pin", "I need a new waec pin", "neco pin",
                     "reset my card pin", "change atm pin", "don't reset my pin",
                     "do not change my pin", "I didn't change my pin", "someone changed my pin",
                     "somebody reset my pin", "send 5k to Ada", "change my number", "reset",
                     "is my pin safe", "send 2000 to Pinnick", "my opinion changed",
                     "send 5k to 0123456789 GTBank for new pin"):
            with self.subTest(text=text):
                self.assertFalse(asks_pin_reset(text))


class ResetPinTests(TestCase):

    def setUp(self):
        self.user, _ = make_user()
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)

    def _say(self, text):
        with patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.send_flow", return_value={"success": True}) as sent:
            router.handle_inbound(MSISDN, text)
        return sent

    def _texts(self):
        return "\n".join(WaMessageLog.objects.filter(
            msisdn=MSISDN, direction=WaMessageLog.OUT).values_list("text", flat=True))

    def _reset_open(self):
        return PendingAction.objects.filter(msisdn=MSISDN, action_type="setpin").exists()

    def test_the_menu_lists_it_without_moving_the_other_numbers(self):
        self.assertIn("*12.*  🔐  Reset PIN", router.menu_text())
        self.assertEqual(router.menu_keyword("8"), "verify")
        self.assertEqual(router.menu_keyword("11"), "saved people")
        self.assertEqual(router.menu_keyword("12"), "reset pin")

    def test_the_menu_form_lists_it(self):
        with patch("whatsapp.flows.design_v5_live", return_value=True):
            item = next(i for i in release2.menu_items() if i["id"] == "12")
        self.assertEqual(item["title"], "🔐 Reset PIN")
        self.assertTrue(item["description"])

    def test_the_menu_number_opens_the_secure_screen(self):
        self._say("12").assert_called_once()
        self.assertTrue(self._reset_open())

    def test_a_sentence_opens_the_secure_screen(self):
        self._say("Please I don't remember my PIN").assert_called_once()
        self.assertTrue(self._reset_open())

    def test_it_works_with_any_step_open(self):
        for action, state in (("transfer", router.FLOW_PIN_STATE), ("unlock", router.FLOW_PIN_STATE),
                              ("transfer", router.FLOW_FORM_STATE), ("airtime", router.FLOW_VTU_STATE),
                              ("transfer", "account"), ("airtime", "amount")):
            with self.subTest(action=action, state=state):
                PendingAction.objects.all().delete()
                router._new_flow(self.user, MSISDN, action, state, {"pin_attempts": 0})
                self._say("I don't remember my pin")
                self.assertTrue(self._reset_open())
                self.assertFalse(PendingAction.objects.filter(action_type=action).exists())

    def test_a_payment_already_going_through_is_left_alone(self):
        pa = router._new_flow(self.user, MSISDN, "transfer", router.EXECUTING_STATE, {})
        self._say("reset my pin").assert_not_called()
        self.assertTrue(PendingAction.objects.filter(pk=pa.pk).exists())
        self.assertFalse(self._reset_open())

    def test_asking_again_sends_a_new_screen(self):
        self._say("reset pin")
        self._say("i forgot my pin").assert_called_once()
        self.assertEqual(PendingAction.objects.filter(action_type="setpin").count(), 1)

    def test_an_unverified_account_is_still_sent_to_verification(self):
        self.user.bvn_verified = self.user.nin_verified = False
        self.user.save(update_fields=["bvn_verified", "nin_verified"])
        self._say("12").assert_not_called()
        self.assertIn("BVN or NIN", self._texts())
        self.assertFalse(self._reset_open())

    def test_an_unconfirmed_email_does_not_stop_a_reset(self):
        # Sign-up asks for an email and never confirms it (26 Dec 2026).
        self.user.email, self.user.email_verified = "ada@example.test", False
        self.user.set_transaction_pin("246813")
        self.user.save()
        self._say("reset pin").assert_called_once()
        self.assertTrue(self._reset_open())

    def test_a_live_reset_opens_on_the_sms_code(self):
        self.user.email, self.user.email_verified = "ada@example.test", False
        self.user.set_transaction_pin("246813")
        self.user.save()
        with self.settings(TESTING=False, DEBUG=False), \
             patch("whatsapp.router._kyc_test_code", return_value=""), \
             patch("whatsapp.router.sms_live", return_value=True), \
             patch("whatsapp.router.send_sms", return_value={"success": True}) as sms:
            sent = self._say("reset pin")
        self.assertEqual(sms.call_args.args[0], self.user.phone)
        self.assertEqual(sent.call_args.kwargs["screen"], router.CODE_SCREEN)

    def test_an_unverified_phone_still_stops_a_reset(self):
        self.user.set_transaction_pin("246813")
        self.user.phone_verified = False
        self.user.save()
        self._say("reset pin").assert_not_called()
        self.assertIn("phone number", self._texts())
