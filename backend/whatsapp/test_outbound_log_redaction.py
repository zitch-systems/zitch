"""What we send a customer is not what the support log keeps."""
from unittest.mock import patch

from django.test import TestCase

from whatsapp.models import WaMessageLog
from whatsapp.router import redact_outbound_log, reply

MSISDN = "2348010000999"


class OutboundLogRedactionTests(TestCase):
    def test_capability_links_lose_their_last_segment(self):
        for url in ("https://zitch.ng/a/Xk7pQ2", "https://api.zitch.ng/wa/approve/eyJhbGc.abc.def",
                    "https://api.zitch.ng/s/Zr8mN3", "https://api.zitch.ng/scan/tok123",
                    "https://api.zitch.ng/wa/verify/abc", "https://api.zitch.ng/wa/face/abc"):
            out = redact_outbound_log(f"🔐 Open the Zitch app to confirm securely:\n{url}\n\nThanks")
            self.assertIn("/[link]", out, url)
            self.assertNotIn(url.rsplit("/", 1)[1], out, url)

    def test_ordinary_links_survive(self):
        text = "Logo https://zitch.ng/assets/providers/mtn-wa.png and https://zitch.ng/app"
        self.assertEqual(redact_outbound_log(text), text)

    def test_electricity_token_keeps_only_its_last_four(self):
        out = redact_outbound_log("✅ *Electricity paid*\n\n🔑 *Token:* 1234-5678-9012-3456-7890\n12.5 kWh")
        self.assertNotIn("1234-5678", out)
        self.assertIn("[token …7890]", out)
        self.assertIn("12.5 kWh", out)

    def test_exam_pins_are_masked(self):
        out = redact_outbound_log("Serial WRN123456 · PIN 482910375612\nPIN 7731-9902-11")
        self.assertNotIn("482910375612", out)
        self.assertNotIn("7731-9902", out)
        self.assertEqual(out.count("PIN [redacted]"), 2)

    def test_plain_replies_are_unchanged(self):
        text = "💰 Your Zitch balance is now ₦5,000.00. Reply *menu* for options."
        self.assertEqual(redact_outbound_log(text), text)

    def test_words_after_pin_are_not_mistaken_for_an_exam_pin(self):
        text = "🔐 Set your transaction PIN whenever you like. Your PIN protects payments."
        self.assertEqual(redact_outbound_log(text), text)

    def test_inbound_split_codes_and_code_sentences_are_masked(self):
        from whatsapp.views import _PIN_RE, _redact_chat_log

        self.assertTrue(_PIN_RE.match("123 456"))
        self.assertTrue(_PIN_RE.match("123-456"))
        self.assertFalse(_PIN_RE.match("send 5000"))
        out = _redact_chat_log("the code is 482910")
        self.assertNotIn("482910", out)
        self.assertIn("5000", _redact_chat_log("send 5000 to mama"))

    def test_a_pin_is_kept_out_however_it_is_typed(self):
        # "246810" was masked in the log and never left the building; the same PIN with
        # a full stop, in pairs or digit by digit was stored and sent to the model.
        from whatsapp.models import SystemSetting, WhatsAppLink
        from whatsapp.tests import MSISDN as CUSTOMER, SavedPeopleTests, make_user

        user, _ = make_user()
        WhatsAppLink.objects.create(user=user, wa_msisdn=CUSTOMER, status=WhatsAppLink.ACTIVE)
        SystemSetting.set("ai_enabled_global", "true")
        for i, typed in enumerate((
                "246810", "246810.", "*246810*", "246 810", "24 68 10", "2-4-6-8-1-0", "2468.",
                "24 68", "my pin is 24 68 10", "pin: 2 4 6 8 1 0", "2 4 6 8 1 0 is my pin")):
            with self.subTest(typed=typed), \
                    patch("whatsapp.ai.llm_available", return_value=True), \
                    patch("whatsapp.llm.call_tools", return_value=None) as model:
                SavedPeopleTests.inbound(self, typed, f"wamid.pin-{i}")
                kept = WaMessageLog.objects.filter(
                    msisdn=CUSTOMER, direction=WaMessageLog.IN).latest("pk").text
                self.assertNotRegex(kept, r"\d")
                self.assertNotRegex(" ".join(c.args[1] for c in model.call_args_list), r"\d")

    def test_amounts_and_accounts_are_not_mistaken_for_a_pin(self):
        from whatsapp.ai import BARE_CODE, sanitize_for_model

        for said in ("4,500", "12,000", "₦5000", "50.00", "send 4500 to ada", "*901#", "12"):
            self.assertIsNone(BARE_CODE.fullmatch(said), said)
            self.assertEqual(sanitize_for_model(said)[0], said)
        self.assertEqual(sanitize_for_model("0123456789 1234 is my pin"),
                         ("num_ref_1 [code removed] is my pin", {"num_ref_1": "0123456789"}))
        self.assertTrue(BARE_CODE.fullmatch("2, 4, 6, 8, 1, 0."))      # as a voice note is written out

    def test_the_customer_still_gets_the_real_text(self):
        url = "https://zitch.ng/a/Xk7pQ2"
        with patch("whatsapp.router.send_text", return_value={"success": True}) as send:
            reply(MSISDN, f"Approve here: {url}")
        self.assertIn(url, send.call_args.args[1])
        row = WaMessageLog.objects.get(msisdn=MSISDN, direction=WaMessageLog.OUT)
        self.assertNotIn("Xk7pQ2", row.text)
