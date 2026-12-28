"""Which digits in a message are a typed PIN, and what is left once they are out."""
import time

from django.test import SimpleTestCase

from .pin_words import carries_code, code_alone, mask_codes, without_code


class CarriesCodeTests(SimpleTestCase):

    def _is(self, kind, *said, **kw):
        for text in said:
            with self.subTest(said=text):
                self.assertEqual(carries_code(text, **kw), kind)

    def test_nothing_but_a_code(self):
        self._is("bare", "482915", "482 915", "4-8-2-9-1-5", " *482915* ", "1234")

    def test_a_code_beside_its_word(self):
        self._is("worded", "pin 482915", "pin482915", "PIN: 482915", "my pin is 482915",
                 "my pin na 482915", "my pin be 482 915", "482915 is my pin", "482915 my pin",
                 "pin code 482915", "otp=482915", "passcode - 482915", "my pin is 1234",
                 "abeg my pin is 482915 sir", "send Ada 5000 pin 482915",
                 "send 5000 to Ada pin 482915", "482915 is my pin send 5000 to Ada",
                 "change my pin to 482915", "my code is 482915", "code 482915",
                 "someone knows my pin 482915", "the otp i got is 482915",
                 "482915 na im be my pin", "my pin no dey work 482915", "buy waec 5000 my pin is 482915",
                 "Zitch: 482915 is your BVN verification code. It expires in 10 minutes. "
                 "Never share it.")

    def test_messages_that_hold_no_code(self):
        self._is("", "", "hello", "send 5000 to Ada", "reset my pin", "I forgot my pin",
                 "buy 2 waec pin 5000", "2 neco pin 3500", "bank code 100013", "gtbank code 000013",
                 "promo code 482915", "code 5000", "ussd code *901*482915#", "code *482915#",
                 "i have set my pin, send 5000 to Ada", "I don set my pin. 5000 to Ada",
                 "send 5000 pin", "pin 5000 naira", "use pin 5000 to Ada", "pin 08030000000",
                 "my pin 080 300 00000", "0123456789 5000", "opinion 482915", "spinning 482915",
                 "send 482915 to Ada", "5k to Ada",
                 "recharge pin 5000 mtn", "airtel recharge pin 1000", "recharge pin 500 9mobile",
                 "I got my pin 250000 to ada", "i have set my pin, 250000 to ada",
                 "i don set my pin. 250000 to Ada", "code no work 250000 to ada",
                 "I got my pin 250000 to 0142867395")
        # The same words with a PIN in them.
        self._is("worded", "recharge 200 mtn pin 4829", "recharge mtn 200 my pin 4829",
                 "recharge 500 mtn pin 482915", "I got my pin 482915 to ada",
                 "my pin 250000 to login", "my pin is 250000 to ada", "my pin 250000 send 5000 to ada",
                 "use my pin 482915 to pay Ada")

    def test_a_line_of_digits_counts_only_beside_an_open_secure_page(self):
        pasted = "0123456789\nGTBank\n5000"
        self._is("", pasted, "Send to Ada\n150000", "Ada ada@example.test 482915", "abeg 482915")
        self._is("line", pasted, "Ada\n482915", "Ada ada@example.test 482915", form_open=True)
        self._is("bare", "abeg 482915", "it is 48 29 15", form_open=True)
        self._is("", "send 5000 to Ada", "abeg 5000", "Ada Obi", form_open=True)


    def test_a_very_long_message_is_read_quickly(self):
        for piece in ("a@", "482915 ", "482915 my ", "code: ", "pin 482915 or ", "1 ", "pin is na be ",
                      "482915 is your ", "with my ", "\n482915"):
            for text in ((piece * 4000)[:4000], (piece * 4000)[:3990] + " pin 482915"):
                with self.subTest(piece=piece):
                    started = time.monotonic()
                    carries_code(text, form_open=True)
                    without_code(text, form_open=True)
                    self.assertLess(time.monotonic() - started, 1)


class WithoutCodeTests(SimpleTestCase):

    def _leaves(self, *pairs, **kw):
        for said, left in pairs:
            with self.subTest(said=said):
                self.assertEqual(without_code(said, **kw), left)

    def test_the_amount_stays_and_the_pin_goes(self):
        self._leaves(
            ("send Ada 5000 pin 482915", "send Ada 5000"),
            ("send 5000 to Ada pin 482915", "send 5000 to Ada"),
            ("send 5000 to Ada with my pin 482915", "send 5000 to Ada"),
            ("send 5000 to Ada. My pin is 482915.", "send 5000 to Ada"),
            ("my pin is 482915 send 5000 to Ada", "send 5000 to Ada"),
            ("pin 482915 5000 to Ada", "5000 to Ada"),
            ("my pin is 482915 and 5000 to Ada", "5000 to Ada"),
            ("pin 48 29 15 5000 to Ada", "5000 to Ada"),
            ("482915 is my pin send 5000 to Ada", "send 5000 to Ada"),
            ("send 150000 to Ada pin 482915", "send 150000 to Ada"),
            ("0123456789 gtb 5000 pin482915", "0123456789 gtb 5000"),
            ("send 5000 to Ada pin 482915 or 482916", "send 5000 to Ada"),
            ("482915 pin 482915 airtime 200", "airtime 200"),
            ("482915 pin, 5000 to Ada", "5000 to Ada"),
            ("0123456789\nGTBank\n5000\npin 482915", "0123456789\nGTBank\n5000"),
            ("cancel it, pin 482915", "cancel it"))

    def test_words_around_a_pin_are_not_a_request(self):
        self._leaves(*[(said, "") for said in (
            "482915", "pin 482915", "my pin is 482915", "this is my pin 482915",
            "here is my pin: 482915", "abeg na my pin be 482915", "the pin is 482915 please",
            "ok my pin is 482915", "482915 my pin", "482915 na my pin o",
            "Zitch: 482915 is your PIN reset code. It expires in 10 minutes. Never share it.")])

    def test_trouble_with_a_pin_keeps_the_word(self):
        self._leaves(("someone knows my pin 482915", "someone knows my pin"),
                     ("my pin no dey work 482915", "my pin no dey work"),
                     ("482915 is my pin, someone knows it", "is my pin, someone knows it"))

    def test_a_message_without_a_code_is_untouched(self):
        self._leaves(("send 5000 to Ada", "send 5000 to Ada"),
                     ("0123456789\nGTBank\n5000", "0123456789\nGTBank\n5000"))
        self._leaves(("Ada\n482915", "Ada"), ("abeg 482915", ""), form_open=True)


class NoPinIsLeftBehindTests(SimpleTestCase):

    def test_every_way_of_saying_it_with_every_request(self):
        pins = ("pin 482915", "pin482915", "my pin is 482915", "my pin na 482 915", "482915 is my pin",
                "PIN: 48 29 15", "with my pin 482915", "my pin no dey work 482915")
        asks = ("send 5000 to Ada", "someone knows it", "0123456789 gtb 5000", "cancel", "airtime 500")
        for pin in pins:
            for ask in asks:
                for said in (f"{ask}, {pin}", f"{pin}. {ask}", f"{ask}\n{pin}"):
                    with self.subTest(said=said):
                        left = without_code(said)
                        self.assertNotRegex(left.replace(" ", ""), "482915")
                        self.assertIn(ask, left)
                        self.assertNotRegex(mask_codes(said, "[x]").replace(" ", ""), "482915")


class CodeAloneTests(SimpleTestCase):
    """The steps that do ask for a code in the chat."""

    def test_the_code_said_in_a_sentence(self):
        for said in ("482915", "482 915", "otp is 482915", "the code is 482915",
                     "my otp na 482 915", "code 482915",
                     "Zitch: 482915 is your verification code. It expires in 10 minutes. "
                     "Never share it."):
            with self.subTest(said=said):
                self.assertEqual(code_alone(said), "482915")

    def test_anything_else_is_not_one(self):
        for said in ("resend", "send 5000 to Ada pin 482915", "otp", "cancel", "otp 4829"):
            with self.subTest(said=said):
                self.assertEqual(code_alone(said), "")


class MaskCodesTests(SimpleTestCase):

    def test_only_the_code_is_masked(self):
        for said, kept in (
                ("send 5000 to Ada pin 482915", "send 5000 to Ada pin [x]"),
                ("pin482915", "pin[x]"),
                ("482 915 is my pin", "[x] is my pin"),
                ("pin 482915 or 482916", "pin [x] or [x]"),
                ("send 5000 to Ada", "send 5000 to Ada")):
            with self.subTest(said=said):
                self.assertEqual(mask_codes(said, "[x]"), kept)
