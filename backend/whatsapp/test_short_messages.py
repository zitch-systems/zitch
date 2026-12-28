"""Short messages acted on without the model, whatever is open (28 Dec 2026).

"Mi AZA?" and "Meni" went to the model, or got "Sorry, I didn't get that". Beside
the open Send money form they were kept as one more piece of the payment.

The other half matters as much: a guess must never drop a payment without saying so,
save itself as somebody's name, or take the place of an answer.
"""
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from transfers.models import Beneficiary

from . import router
from .flows import FLOW_BILL_STATE, FLOW_FORM_STATE, FLOW_PIN_STATE, FLOW_VTU_STATE
from .models import ConversationState, PendingAction
from .test_chat_followups import ACCOUNT, ChatTestCase
from .test_flows import MSISDN
from .test_sign_in_entry import SignInEntryBase
from .tests import give_account

NUMBER = "0100000123"
BOLA = {"amount": "2800", "account": "9727326728", "bank_code": "044", "bank_name": "Access Bank",
        "name": "BOLA ADE", "pin_attempts": 0}
OWN = ("Mi AZA?", "my aza", "wetin be my acct no", "my acount number")


class ShortMessageCase(ChatTestCase):

    def setUp(self):
        super().setUp()
        give_account(self.user, NUMBER)

    def open(self, action="transfer", state=FLOW_PIN_STATE, payload=None):
        PendingAction.objects.all().delete()
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type=action, state=state,
            payload=dict(BOLA if payload is None else payload),
            expires_at=timezone.now() + timedelta(minutes=5))

    def paid(self, name, account="0142867395"):
        return Beneficiary.objects.create(user=self.user, name=name, account_number=account,
                                          bank_name="GTBank", bank_code="058")

    def is_open(self, pa):
        return PendingAction.objects.filter(pk=pa.pk).exists()


class OwnAccountTests(ShortMessageCase):

    def test_the_customers_own_number_is_shown(self):
        for text in (*OWN, "drop my aza abeg", "lambar asusuna", "account number"):
            with self.subTest(text=text):
                out = self.say(text)
                self.assertIn("🏦 *Your account number*", out)
                self.assertIn(NUMBER, out)
                self.assertNotIn("didn't get that", out)

    def test_it_needs_no_pin_after_a_quiet_spell(self):
        # The same as "account number" typed in full: Add money shows it to anyone.
        ConversationState.objects.update_or_create(msisdn=MSISDN, defaults={"last_verified": None})
        self.assertIn(NUMBER, self.say("Mi AZA?"))

    def test_beside_an_open_form_the_form_is_left_and_the_number_shown(self):
        for state, action, said in (
                (FLOW_FORM_STATE, "transfer", "Okay - leaving that transfer."),
                (FLOW_VTU_STATE, "airtime", "Okay - leaving that purchase.")):
            for text in (*OWN, "account number", "account details"):
                with self.subTest(state=state, text=text):
                    self.open(action, state, {"typed": ["5000"], "vtu_kind": "airtime"})
                    out = self.say(text)
                    self.assertTrue(out.startswith(said), out)
                    self.assertIn(NUMBER, out)
                    self.assertFalse(PendingAction.objects.exists())

    def test_at_every_step_of_a_payment(self):
        ids = [self.paid("ADA OBI").pk, self.paid("ADA BELLO", "0142867396").pk]
        for action, state, payload in (
                ("transfer", "amount", {}),
                ("transfer", "account", {"amount": "500"}),
                ("transfer", "bank", {"amount": "500", "account": ACCOUNT}),
                ("transfer", "bank_pick", {"amount": "500", "account": ACCOUNT,
                                           "bank_choices": ["access", "gtb"]}),
                ("transfer", router.RECIPIENT_STATE, {"amount": "500", "ids": ids}),
                ("transfer", router.NAME_RETRY_STATE, {**BOLA, "retry_bank": "access"}),
                ("transfer", FLOW_PIN_STATE, None), ("unlock", FLOW_PIN_STATE, {}),
                ("electricity", FLOW_BILL_STATE, {"bill_step": "details"}),
                ("clarify", "answer", {"text": "abeg help", "question": "What do you need?",
                                       "rounds": 1})):
            with self.subTest(action=action, state=state):
                pa = self.open(action, state, payload)
                out = self.say("Mi AZA?")
                self.assertIn(NUMBER, out)
                self.assertFalse(self.is_open(pa))

    def test_buying_airtime_step_by_step_is_not_dropped_for_it(self):
        pa = self.open("airtime", "amount", {"network": "1", "phone": "08010000001"})
        self.assertIn("valid amount", self.say("Mi AZA?"))
        self.assertTrue(self.is_open(pa))

    def test_a_payment_on_its_way_is_not_touched(self):
        pa = self.open(state=router.EXECUTING_STATE)
        self.assertIn("going through", self.say("Mi AZA?"))
        self.assertTrue(self.is_open(pa))

    def test_it_is_never_saved_as_somebodys_nickname(self):
        ada = self.paid("ADA OBI")
        self.open("beneficiary", router.BENEFICIARY_NAME_STATE, {"id": ada.pk})
        self.say("Mi AZA?")
        ada.refresh_from_db()
        self.assertNotIn("account", ada.nickname.lower())

    def test_somebody_elses_aza_is_still_a_payment_or_a_lookup(self):
        self.paid("BOLA ADE")
        self.assertIn("Confirm transfer", self.say("send 2k to Bola aza"))
        self.say("cancel")
        self.assertIn("BOLA ADE", self.say("what is Bola's aza"))
        self.say("cancel")
        self.assertNotIn(NUMBER, self.say("send 5k to my aza"))

    def test_a_chat_with_an_agent_stays_silent(self):
        ConversationState.objects.update_or_create(
            msisdn=MSISDN, defaults={"status": ConversationState.HUMAN})
        self.assertEqual(self.say("Mi AZA?"), "")


class MisspeltCommandTests(ShortMessageCase):

    def test_with_nothing_open(self):
        for text, shown in (("Meni", "Check balance"), ("menuu", "Check balance"),
                            ("Menu.", "Check balance"), ("balence", "Your Zitch balance"),
                            ("suport", "Zitch help"), ("cancle", "Okay, cancelled")):
            with self.subTest(text=text):
                out = self.say(text)
                self.assertIn(shown, out)
                self.assertNotIn("didn't get that", out)
                self.assertNotIn("leaving", out)

    def test_a_name_or_an_ordinary_word_is_not_a_command(self):
        for text in ("Mena", "Emeni", "mango", "money"):
            with self.subTest(text=text):
                self.assertIn("didn't get that", self.say(text))

    def test_a_guessed_menu_says_the_payment_was_left(self):
        for state in ("amount", "account", "bank", FLOW_FORM_STATE, FLOW_PIN_STATE):
            with self.subTest(state=state):
                pa = self.open(state=state)
                out = self.say("Meni")
                self.assertTrue(
                    out.startswith("Okay - leaving that transfer. Nothing was sent."), out)
                self.assertIn("Check balance", out)
                self.assertFalse(self.is_open(pa))

    def test_menu_spelt_right_is_as_quiet_as_before(self):
        self.open(state="amount")
        self.assertNotIn("leaving", self.say("menu"))

    def test_a_question_or_an_identity_card_has_nothing_to_report(self):
        self.open("clarify", "answer", {"text": "abeg", "question": "What do you need?", "rounds": 1})
        self.assertNotIn("leaving", self.say("Meni"))
        self.open("unlock")
        self.assertNotIn("Nothing was sent", self.say("Meni"))

    def test_a_guess_never_drops_a_payment_on_its_way(self):
        pa = self.open(state=router.EXECUTING_STATE)
        out = self.say("Meni")
        self.assertNotIn("Nothing was sent", out)
        self.assertTrue(self.is_open(pa))

    def test_a_misspelt_cancel_cancels(self):
        for state in ("amount", "account", "bank", FLOW_FORM_STATE, FLOW_PIN_STATE,
                      router.RECIPIENT_STATE, router.NAME_RETRY_STATE):
            with self.subTest(state=state):
                pa = self.open(state=state)
                self.assertIn("cancelled", self.say("cancle"))
                self.assertFalse(self.is_open(pa))

    def test_another_command_is_read_only_where_no_name_is_expected(self):
        self.open(state="amount", payload={})
        self.assertIn("Your Zitch balance", self.say("balence"))
        pa = self.open(state="bank", payload={"amount": "500", "account": ACCOUNT})
        self.assertIn("couldn't find that bank", self.say("balence"))
        self.assertTrue(self.is_open(pa))
        self.open(state=FLOW_FORM_STATE, payload={})
        self.assertIn("Your Zitch balance", self.say("balence"))

    def test_somebody_called_that_is_who_was_meant(self):
        rows = [self.paid("MENI OBI"), self.paid("ADA OBI", "0142867396")]
        self.open(state=router.RECIPIENT_STATE,
                  payload={"amount": "500", "ids": [r.pk for r in rows]})
        self.assertIn("Confirm transfer", self.say("Meni"))
        self.open(state=FLOW_FORM_STATE, payload={})
        self.assertNotIn("Check balance", self.say("Meni"))

    def test_a_nickname_is_saved_as_typed(self):
        ada = self.paid("ADA OBI")
        self.open("beneficiary", router.BENEFICIARY_NAME_STATE, {"id": ada.pk})
        self.assertIn("Saved as *Meni*", self.say("Meni"))

    def test_a_question_that_asks_who_takes_the_name(self):
        self.open("clarify", "answer",
                  {"text": "send 2k", "question": "Who would you like to send it to?", "rounds": 1})
        out = self.say("Manu")
        self.assertNotIn("Check balance", out.split("didn't get that")[0])
        self.assertNotIn("Okay - leaving", out)

    def test_steps_that_take_a_word_only_give_way_to_menu_help_and_cancel(self):
        self.open("electricity", "meter", {"disco": "1"})
        out = self.say("Meni")
        self.assertTrue(out.startswith("Okay - leaving that."), out)
        self.assertIn("Check balance", out)
        pa = self.open("airtime", "amount", {"network": "1"})
        self.assertNotIn("Your Zitch balance", self.say("balence"))
        self.assertTrue(self.is_open(pa))


class VoiceNoteTests(ShortMessageCase):
    """A transcript is a guess already: guessing again on top of it, with a payment
    open, must not lose the payment."""

    def hear(self, text):
        with router.spoken():
            return self.say(text)

    def test_a_misheard_note_keeps_the_payment(self):
        for text in ("Manu", "Mini.", "Cancle", "Many", "Ma new.", "Mena", "Hmm", "Come out"):
            with self.subTest(text=text):
                pa = self.open()
                out = self.hear(text)
                self.assertTrue(self.is_open(pa), out)
                self.assertIn("still waiting", out)

    def test_a_plain_menu_or_cancel_is_heard(self):
        for text, shown in (("Menu.", "Check balance"), ("Cancel.", "cancelled")):
            with self.subTest(text=text):
                pa = self.open()
                self.assertIn(shown, self.hear(text))
                self.assertFalse(self.is_open(pa))

    def test_a_clear_new_request_still_replaces_the_payment(self):
        pa = self.open()
        self.assertIn("Your Zitch balance", self.hear("What is my balance?") + self.say("balance"))
        self.assertFalse(self.is_open(pa))

    def test_with_nothing_open_a_note_is_read_like_a_message(self):
        self.assertIn(NUMBER, self.hear("My aza?"))


class GreetingTests(ShortMessageCase):

    def test_everyday_greetings_get_the_menu(self):
        for text in ("sannu", "ina kwana", "bawo ni", "e kaaro", "Ẹ káàárọ̀", "kedu", "how far", "wetin sup"):
            with self.subTest(text=text), patch.object(router, "send_menu") as menu:
                router.handle_inbound(MSISDN, text)
                menu.assert_called_once_with(MSISDN)


class NotConnectedTests(SignInEntryBase):

    def test_a_misspelt_create_account_starts_it(self):
        for text in ("creat account", "create an accouny"):
            with self.subTest(text=text), patch.object(router, "_start_onboarding") as start:
                self.say(text)
                start.assert_called_once()

    def test_a_greeting_gets_the_welcome(self):
        for text in ("sannu", "bawo ni", "kedu"):
            with self.subTest(text=text):
                self.say(text)
                [(body, _buttons, _kw)] = self.buttons
                self.assertTrue(body.startswith(router.WELCOME_INTRO))
