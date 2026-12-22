import time

from django.test import SimpleTestCase

from common.logging import redact_log_text


class LogRedactionTests(SimpleTestCase):
    def test_redacts_email_phone_account_and_security_value(self):
        rendered = redact_log_text(
            "email=ada@example.com phone=08012345678 account=0123456789 "
            "securityInfo=private-payout-secret"
        )
        for secret in ("ada@example.com", "08012345678", "0123456789",
                       "private-payout-secret"):
            self.assertNotIn(secret, rendered)
        self.assertIn("a***@example.com", rendered)
        self.assertIn("account=[redacted]", rendered)

    def test_preserves_non_sensitive_reference_and_event_name(self):
        rendered = redact_log_text("wema_txn_cb ref=ZTCHABC123 outcome=pending")
        self.assertEqual(rendered, "wema_txn_cb ref=ZTCHABC123 outcome=pending")

    def test_an_address_is_masked_wherever_it_starts(self):
        for text in ("ada@example.com", "to=ada@example.com", "<ada@example.com>",
                     "-ada@example.com", "\u00e9ada@example.com", "x ada.obi+1@mail.example.com."):
            self.assertNotIn("ada", redact_log_text(text), text)
        self.assertEqual(redact_log_text("from ada@example.com to bola@example.ng"),
                         "from a***@example.com to b***@example.ng")
        self.assertEqual(redact_log_text("ada@example.com-bola@example.ng"), "a***@example.com-***@example.ng")

    def test_a_long_field_does_not_hold_the_service(self):
        # Every line the server logs comes through here. Each of these took half a
        # minute or more when a match was tried from every letter.
        for unit in ("a.", "0-", "a@", "@.", "a", "a.b@"):
            started = time.process_time()
            redact_log_text(unit * (60_000 // len(unit)))
            self.assertLess(time.process_time() - started, 2, unit)
