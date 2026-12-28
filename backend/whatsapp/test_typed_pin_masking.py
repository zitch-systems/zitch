"""A PIN typed in the chat stays out of the support log and the model's text, and
the amount beside it stays in.

"pin482915" and, at sign-up, "abeg 48 29 15" were stored as typed; "my code is
482915" reached the model. In the other direction "send 5000 to Ada pin 482915" lost
its amount, and while a payment waited every message was stored as "[PIN]", so nobody
reading the chat could tell what the customer had asked for.
"""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from . import flows, login_flow, router
from .ai import sanitize_for_model
from .models import WaMessageLog, WaOnboarding, WhatsAppLink
from .tests import MSISDN, make_user
from .views import _redact_chat_log

STRANGER = "2348099990021"


class LogTests(TestCase):
    """Nothing open."""

    def test_the_pin_goes_and_the_amount_stays(self):
        for said, kept in (
                ("send 5000 to Ada pin 482915", "send 5000 to Ada pin [code redacted]"),
                ("send Ada 5000 pin482915", "send Ada 5000 pin[code redacted]"),
                ("my pin is 482915, send 150000 to Bola",
                 "my pin is [code redacted], send 150000 to Bola"),
                ("482915 is my pin send 2,500 to Ada", "[code redacted] is my pin send 2,500 to Ada"),
                ("my pin is 1234", "my pin is [code redacted]"),
                ("my code is 482 915", "my code is [code redacted]"),
                ("send 5000 to mama", "send 5000 to mama"),
                ("pin482915", "pin[code redacted]")):
            with self.subTest(said=said):
                self.assertEqual(_redact_chat_log(said), kept)

    def test_a_second_code_is_not_taken_for_an_amount(self):
        for said in ("my pin is 482915 not 638291", "pin 482915 cvv 123", "482915 482915",
                     "my pin is 482915 my secret 9876"):
            with self.subTest(said=said):
                self.assertNotRegex(_redact_chat_log(said), r"\d")

    def test_an_account_keeps_its_last_digits(self):
        self.assertEqual(_redact_chat_log("send 5000 to 0123456789 pin 482915"),
                         "send 5000 to [identifier …6789] pin [code redacted]")

    def test_a_six_digit_amount_under_an_account_is_only_a_code_when_one_is_awaited(self):
        said = "Ada Obi ada@example.test 482915"
        self.assertIn("482915", _redact_chat_log(said))
        self.assertEqual(_redact_chat_log(said, waiting=True),
                         "Ada Obi [email redacted] [code redacted]")


class LogWhileACodeIsAwaitedTests(TestCase):

    def test_no_digit_of_the_code_is_kept(self):
        for said in ("482915", "abeg 48 29 15", "48.29.15", "4/8/2/9/1/5", "it is 482915", "48\n29\n15",
                     "482915 for the payment", "use 482915 to pay", "i send 482915", "482,915 abeg",
                     "Ada Obi\n482915", "482 and 915", "4829155", "482915 482915", "ok 48291",
                     "my pin is 482915", "pin482915"):
            with self.subTest(said=said):
                self.assertNotRegex(_redact_chat_log(said, waiting=True), r"\d")

    def test_a_phone_or_account_beside_it_keeps_only_its_own_digits(self):
        for said, kept in (
                ("08030000123 482915", "[identifier …0123] [code redacted]"),
                ("0803 000 0123 482 915", "[identifier …0123] [code redacted]"),
                ("0123456789\n482915", "[identifier …6789]\n[code redacted]"),
                ("482915 08030000123", "[code redacted]")):
            with self.subTest(said=said):
                self.assertEqual(_redact_chat_log(said, waiting=True), kept)

    def test_a_pin_spelled_out(self):
        for said in ("four eight two nine one five", "my pin is Four, Eight, Two, Nine, One, Five"):
            with self.subTest(said=said):
                self.assertNotRegex(_redact_chat_log(said, waiting=True).lower(), "eight|nine|five")

    def test_an_instruction_can_be_read(self):
        for said in ("cancel", "what is this", "send 5000 to Ada instead", "send Ada 5000", "make it 3000",
                     "buy 1,500 airtime", "₦2550 abeg", "send 150k to Bola", "one minute please", "I want 500mb for 200 naira"):
            with self.subTest(said=said):
                self.assertEqual(_redact_chat_log(said, waiting=True), said)


class ModelTextTests(TestCase):

    def test_a_code_never_reaches_the_model(self):
        for said in ("my code is 482915", "code 482915", "pin482915", "my otp na 482 915",
                     "08030000000 my code is 482915", "482915 is my code"):
            with self.subTest(said=said):
                text, _ = sanitize_for_model(said)
                self.assertIn("[code removed]", text)
                self.assertNotRegex(text.replace("num_ref_1", ""), r"\d")

    def test_amounts_and_other_codes_do(self):
        for said, kept in (
                ("send 5000 to Ada pin 482915", "send 5000 to Ada pin [code removed]"),
                ("0123456789 5000", "num_ref_1 5000"),
                ("promo code 482915", "promo code 482915"),
                ("bank code 044 send 5000", "bank code 044 send 5000"),
                ("dial code *737*482915#", "dial code *737*482915#"),
                ("my code is 482915 send 150000 to Ada", "my code is [code removed] send 150000 to Ada")):
            with self.subTest(said=said):
                self.assertEqual(sanitize_for_model(said)[0], kept)

    def test_with_a_secret_word_and_no_digits_of_its_own_every_short_number_goes(self):
        for said in ("send 5000 to Ada with my secret 4829", "cvv 123 amount 5000"):
            with self.subTest(said=said):
                self.assertNotRegex(sanitize_for_model(said)[0], r"\d")


@override_settings(WHATSAPP_PROCESS_INLINE=False)
class WebhookLogTests(TestCase):
    """Which steps count as waiting for a code."""

    def setUp(self):
        cache.clear()
        self.n = 0

    def logged(self, said, msisdn=STRANGER):
        from .views import _process

        self.n += 1
        mid = f"wamid.mask-{self.n}"
        with patch("whatsapp.jobs.process_inbound_message"):
            _process({"from": msisdn, "id": mid, "type": "text", "text": {"body": said},
                      "timestamp": str(int(timezone.now().timestamp()))})
        return WaMessageLog.objects.get(wa_message_id=mid).text

    def _row(self, step):
        WaOnboarding.objects.all().delete()
        WaOnboarding.objects.create(
            msisdn=STRANGER, step=step, payload={"phone": "08077770009"},
            expires_at=timezone.now() + timedelta(minutes=15))

    def test_sign_up_and_sign_in(self):
        for step in (flows.FLOW_PRIVACY_STATE, flows.FLOW_SIGNUP_STATE, flows.FLOW_PHONE_STATE,
                     flows.FLOW_PHONE_CODE_STATE, flows.FLOW_VERIFY_PW_STATE, flows.FLOW_PASSWORD_STATE,
                     flows.FLOW_PIN_STATE, flows.FLOW_SIGNUP_PIN_STATE, *login_flow.STATES):
            with self.subTest(step=step):
                self._row(step)
                self.assertEqual(self.logged("482915"), "[PIN]")
                self.assertEqual(self.logged("abeg 48 29 15"), "[PIN]")
                self.assertEqual(self.logged("why 48 29 15 no dey work"),
                                 "why [code redacted] no dey work")
                self.assertEqual(self.logged("what is this"), "what is this")

    def test_a_bvn_at_the_sign_up_bvn_step(self):
        self._row(flows.FLOW_BVN_STATE)
        self.assertEqual(self.logged("my bvn is 222 1234 5678"), "[BVN]")
        self.assertEqual(self.logged("why do you need it"), "why do you need it")

    def test_an_address_can_be_read(self):
        self._row(flows.FLOW_ADDRESS_STATE)
        self.assertEqual(self.logged("12 Adeola Street, Ikeja 100001"), "12 Adeola Street, Ikeja 100001")

    def test_under_a_payment_card(self):
        user, _ = make_user()
        WhatsAppLink.objects.create(user=user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        router._new_flow(user, MSISDN, "transfer", flows.FLOW_PIN_STATE, {"amount": "200"})
        self.assertEqual(self.logged("482915", MSISDN), "[PIN]")
        self.assertEqual(self.logged("it is 482915", MSISDN), "[PIN]")
        self.assertEqual(self.logged("i put 482915 e no work", MSISDN),
                         "i put [code redacted] e no work")
        self.assertEqual(self.logged("no, cancel it", MSISDN), "no, cancel it")
