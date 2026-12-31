"""A photo of payment details the reader could not pull an account out of.

A customer snapped a POS agent's sign — "610-720-9630 / LABULE AFRIKANA OGUDU"
on a laminated card, with OPay's logo on it — and typed "9k" under it. The
reader came back with nothing to pay, so the picture and the caption went to the
chat model as ordinary context, and it answered "I can see the photo of a
payment sign, but it doesn't show an account number or what you want to pay."

Two things were wrong with that. The picture plainly does show an account
number, so the sentence reads as the bot arguing with its own eyes; and it ends
with a request for details the customer believes they have already given,
without showing them what to send instead.

Snapping an agent's sign is a flagship use of this product, so what it does when
the number cannot be read has to be the next step, not a contradiction.
"""
from unittest.mock import patch

from django.test import TestCase

from whatsapp import media
from whatsapp.llm import IMAGE_PROMPT

#: What the reader returns when it has looked and found nothing to pay with.
SAW_A_SIGN = ("PAYMENT: type=other account=none bank=none phone=none network=none "
              "plan=none meter=none disco=none meter_type=none smartcard=none "
              "provider=none amount=none name=none\n"
              "A laminated payment sign on a counter.")


def _photo(caption: str, described: str = SAW_A_SIGN):
    with patch("whatsapp.llm.configured", return_value=True), \
         patch("whatsapp.providers.download_media", return_value=(b"jpg", "image/jpeg")), \
         patch("whatsapp.llm.describe_image", return_value=described):
        return media.interpret("image", "mid-1", caption=caption)


class UnreadablePaymentPhotoTests(TestCase):

    def test_an_amount_under_an_unreadable_picture_asks_for_the_number(self):
        """The one case where the customer has told us everything but the account."""
        said, instead, _scanned = _photo("9k")
        self.assertEqual(said, "")
        self.assertIn("couldn't read", instead)

    def test_it_shows_them_what_to_type(self):
        """A request for details without an example is what they just tried to give."""
        _said, instead, _scanned = _photo("9k")
        self.assertIn("9k", instead)
        self.assertRegex(instead, r"\b\d{10}\b")

    def test_it_does_not_claim_the_picture_showed_nothing(self):
        """We could not read it. That is not the same as it not being there."""
        _said, instead, _scanned = _photo("9k")
        for wrong in ("doesn't show", "does not show", "no account number in"):
            self.assertNotIn(wrong, instead.lower())

    def test_an_amount_written_in_full_counts(self):
        for caption in ("9000", "₦9,000", "9,000 naira", "N9000"):
            with self.subTest(caption=caption):
                said, instead, _scanned = _photo(caption)
                self.assertEqual(said, "", caption)
                self.assertIn("couldn't read", instead, caption)

    def test_a_caption_that_says_something_still_reaches_the_model(self):
        """Only a bare amount is unambiguous. Anything else is a message to answer."""
        said, instead, _scanned = _photo("is this the right person?")
        self.assertEqual(instead, "")
        self.assertIn("is this the right person?", said)

    def test_a_picture_with_no_caption_is_unchanged(self):
        said, instead, _scanned = _photo("")
        self.assertEqual(instead, "")
        self.assertTrue(media.is_plain_picture(said))

    def test_a_readable_sign_still_becomes_a_transfer(self):
        """The guard must not swallow the case this feature exists for."""
        read = ("PAYMENT: type=transfer account=610-720-9630 bank=OPay "
                "name=LABULE AFRIKANA OGUDU amount=none\nA payment sign.")
        said, instead, _scanned = _photo("9k", described=read)
        self.assertEqual(instead, "")
        self.assertIn("6107209630", said)
        self.assertIn("OPay", said)


class ImagePromptTests(TestCase):
    """The prompt is our contract with the reader, and it listed only screens.

    Every source it named was something displayed — a bank page, a receipt, an
    airtime screen, a chat screenshot. A photograph of a printed sign on a
    counter is the one kind it never mentioned, and it is the kind an agent's
    customer actually sends.
    """

    def test_it_names_a_photographed_sign(self):
        self.assertRegex(IMAGE_PROMPT.lower(), r"\bsign|poster\b")

    def test_it_says_grouped_digits_are_one_number(self):
        """610-720-9630 is an account number, not three."""
        self.assertRegex(IMAGE_PROMPT.lower(), r"hyphen|space")


MERCHANT_QR = {"kind": "emv", "payable": False, "merchant_name": "OPay Digital Services",
               "country": "Nigeria", "raw": "00020101..."}
PAYABLE_QR = {"kind": "account", "payable": True, "account": "0123456789",
              "merchant_name": "", "amount": None, "currency": "NGN", "raw": "0123456789"}
CORRUPT_QR = {"kind": "emv", "payable": False, "corrupt": True, "raw": "00020101..."}

#: The stand in the photo: a merchant QR above, the account number printed below.
SIGN_UNDER_THE_CODE = (
    "PAYMENT: type=transfer account=610-384-0312 bank=OPay name=THE PLACE OGUDU "
    "amount=none\nAn OPay stand with a QR code and account details printed below it.")


def _coded(caption: str, scanned: dict, described: str = SIGN_UNDER_THE_CODE):
    with patch("whatsapp.llm.configured", return_value=True), \
         patch("whatsapp.providers.download_media", return_value=(b"jpg", "image/jpeg")), \
         patch("utility.qr.decode_image", return_value="00020101..."), \
         patch("utility.qr.parse_payment", return_value=scanned), \
         patch("whatsapp.llm.describe_image", return_value=described) as reader:
        return media.interpret("image", "mid-1", caption=caption), reader


class MerchantCodeOverPrintedAccountTests(TestCase):
    """A QR we cannot pay must not end the reading of the picture.

    The stands these codes sit on print the account number underneath, in large
    type. The scan ran first, found a merchant code that settles through the QR
    scheme, and answered "ask for their account number" — under a photo of it
    (31 Dec 2026). The customer said "the account number is on the image", and
    was told we cannot read images at all.
    """

    def test_the_printed_account_is_read_and_becomes_a_transfer(self):
        (said, instead, scanned), reader = _coded("3k", MERCHANT_QR)
        reader.assert_called_once()
        self.assertIsNone(scanned)
        self.assertEqual(instead, "")
        self.assertIn("6103840312", said)
        self.assertIn("OPay", said)

    def test_an_unpayable_code_over_nothing_readable_still_reports_the_code(self):
        """Losing the honest merchant message would trade one wrong answer for another."""
        (said, instead, scanned), _reader = _coded("3k", MERCHANT_QR, described=SAW_A_SIGN)
        self.assertEqual(scanned, MERCHANT_QR)
        self.assertEqual(said, "")
        self.assertEqual(instead, "")

    def test_a_code_we_can_pay_is_still_the_whole_answer(self):
        """The scan is exact where a description is a guess: it must stay first."""
        (said, instead, scanned), reader = _coded("", PAYABLE_QR)
        reader.assert_not_called()
        self.assertEqual(scanned, PAYABLE_QR)
        self.assertEqual((said, instead), ("", ""))

    def test_a_damaged_code_is_still_the_whole_answer(self):
        """A failed checksum needs its own answer: take the photo again."""
        (_said, _instead, scanned), reader = _coded("", CORRUPT_QR)
        reader.assert_not_called()
        self.assertEqual(scanned, CORRUPT_QR)


class ChatPromptTests(TestCase):
    """The chat model told a customer "I can't read images here".

    It was not a template; it was the model answering from its own assumptions,
    because nothing in its instructions says Zitch reads photos at all. The
    sentence is false, and it is false about the feature the customer was in the
    middle of using (31 Dec 2026).
    """

    def test_the_model_is_told_zitch_reads_photos(self):
        from whatsapp.ai import SYSTEM_PROMPT
        self.assertRegex(SYSTEM_PROMPT.lower(), r"read(s)? photo|photos and voice")

    def test_it_is_told_what_to_say_about_a_picture_it_was_not_given(self):
        from whatsapp.ai import SYSTEM_PROMPT
        self.assertRegex(SYSTEM_PROMPT.lower(), r"send it again|send the photo again")


class CodeSurvivesWhenTheReaderIsOffTests(TestCase):
    """Falling through to the reader must not lose the code when there is no reader.

    Before the fall-through, an unpayable code was answered from the scan alone,
    which needs no model at all. A deployment with smart replies off, or a
    customer who has not consented to them, would otherwise have gone from an
    accurate "this is a merchant code" to "I couldn't read that image".
    """

    def _photo(self, **kw):
        with patch("whatsapp.providers.download_media", return_value=(b"jpg", "image/jpeg")), \
             patch("utility.qr.decode_image", return_value="00020101..."), \
             patch("utility.qr.parse_payment", return_value=MERCHANT_QR), \
             patch("whatsapp.llm.configured", return_value=kw.pop("configured", True)):
            return media.interpret("image", "mid-1", **kw)

    def test_no_model_configured_still_reports_the_code(self):
        said, instead, scanned = self._photo(configured=False)
        self.assertEqual(scanned, MERCHANT_QR)
        self.assertEqual((said, instead), ("", ""))

    def test_smart_replies_switched_off_still_reports_the_code(self):
        said, instead, scanned = self._photo(allow_model=False)
        self.assertEqual(scanned, MERCHANT_QR)
        self.assertEqual((said, instead), ("", ""))
