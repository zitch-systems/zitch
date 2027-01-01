"""A name the bank pads is still that person's name, printed once, spaced once.

The rail returned "TUNDE  EXAMPLE" with two spaces on 31 December 2026 and we
rendered it as given, on the confirm card the customer approves and again in the
failure line afterwards. The padding is how the bank stores a fixed-width field,
not part of anyone's name, and a customer checking the name before sending their
money should not have to wonder whether the gap means something.

Only runs of blanks collapse. Nothing is re-cased, re-ordered or trimmed of its
parts: a name we were given is the name we show.
"""
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from utility import wema
from utility.test_wema import WEMA_LIVE, _resp


def _enquiry(account_name: str) -> dict:
    return {"successful": True, "message": "Successful!", "result": {
        "accountName": account_name, "accountNumber": "0123456789", "bankCode": "100004"}}


@override_settings(WEMA=WEMA_LIVE)
class AccountNameSpacingTests(SimpleTestCase):
    def _resolved(self, account_name: str) -> dict:
        with patch("utility.wema.requests.get", return_value=_resp(_enquiry(account_name))):
            return wema.resolve_account("0123456789", "100004")

    def test_a_doubled_space_is_closed_up(self):
        got = self._resolved("TUNDE  EXAMPLE")
        self.assertTrue(got["success"])
        self.assertEqual(got["name"], "TUNDE EXAMPLE")

    def test_a_tab_or_newline_inside_a_name_becomes_one_space(self):
        for padded in ("ADANNA\tEZE", "ADANNA\nEZE", "ADANNA \t EZE"):
            with self.subTest(padded=padded):
                self.assertEqual(self._resolved(padded)["name"], "ADANNA EZE")

    def test_three_names_keep_all_three(self):
        got = self._resolved("  OLUWATOSIN   ADE   BAKARE ")
        self.assertEqual(got["name"], "OLUWATOSIN ADE BAKARE")

    def test_an_ordinary_name_is_untouched(self):
        self.assertEqual(self._resolved("ADEYEMI WILLIAM")["name"], "ADEYEMI WILLIAM")

    def test_a_hyphenated_or_apostrophed_name_is_untouched(self):
        for name in ("NGOZI OKON-EZE", "SEGUN O'BRIEN", "MARY-JANE ADE"):
            with self.subTest(name=name):
                self.assertEqual(self._resolved(name)["name"], name)

    def test_a_blank_name_is_still_no_name(self):
        # Whitespace is not a name: the enquiry must still count as unresolved,
        # or a transfer would be confirmed against an empty card.
        got = self._resolved("   ")
        self.assertFalse(got["success"])
        self.assertEqual(got["name"], "")
