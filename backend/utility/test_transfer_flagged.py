"""Wema's real-time screening refusal (2 Dec 2026): a flagged transfer must be
treated as declined, refunded, and never retried."""
from django.test import SimpleTestCase

from utility import wema

FLAGGED = {"code": "403", "message": "Transaction not permitted to sender",
           "PaymentReference": "ZTCHREF1", "SessionId": "000017261130175755901182192702"}


class FlaggedTransferTests(SimpleTestCase):
    def test_flagged_for_this_transfer_is_a_terminal_decline(self):
        for status in (200, 403):
            with self.subTest(http_status=status):
                out = wema._parse_transfer(FLAGGED, "ZTCHREF1", http_status=status)
                self.assertFalse(out["success"])
                self.assertFalse(out["pending"])
                self.assertTrue(out["no_retry"])
                self.assertEqual(out["platform_reference"], FLAGGED["SessionId"])

    def test_flagged_without_a_reference_is_the_answer_to_our_post(self):
        body = {k: v for k, v in FLAGGED.items() if k != "PaymentReference"}
        out = wema._parse_transfer(body, "ZTCHREF1", http_status=200)
        self.assertFalse(out["pending"])
        self.assertTrue(out.get("flagged"))

    def test_flagged_naming_another_transfer_is_not_refunded(self):
        out = wema._parse_transfer({**FLAGGED, "PaymentReference": "OTHER"}, "ZTCHREF1",
                                   http_status=200)
        self.assertFalse(out.get("flagged"))
        self.assertTrue(out["pending"])
