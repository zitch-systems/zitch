"""What the assistant is told, and the routes it may pick (28 Dec 2026).

It hears one topic word and what is pending, never what Zitch wrote. account_status,
resend_link, set_language and about_app choose a route only: every reply is written by
the code.
"""
from decimal import Decimal
from unittest.mock import patch

from wallet.models import Transaction

from . import ai, answers, guidance, router
from .models import ConversationState, WaMessageLog
from .test_ai_replies import _Chat
from .test_signup_web import MSISDN


class BackgroundTests(_Chat):

    def wrote(self, text):
        WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.OUT, text=text)

    def owed(self):
        return Transaction.objects.create(
            user=self.user, amount=Decimal("2000"), direction=Transaction.OUT,
            service="Transfer to BOLA ADE", transaction_status=Transaction.PENDING,
            reference="ZT-MODEL-1")

    def test_a_topic_word_and_what_is_pending(self):
        self.ready()
        self.owed()
        self.wrote("⏳ Your ₦2,000.00 transfer to BOLA ADE is still processing.")
        self.say("abeg explain the matter", reason="What do you need?")
        told = self.told()
        self.assertIn("Zitch last wrote about: transfer", told)
        self.assertIn("Still waiting for: transfer", told)
        for private in ("BOLA", "ADE", "2,000", "processing"):
            self.assertNotIn(private, told)

    def test_the_language_asked_for(self):
        self.ready()
        ConversationState.objects.create(msisdn=MSISDN, language="ha")
        self.say("abeg explain the matter", reason="What do you need?")
        self.assertIn("They asked for: Hausa", self.told())

    def test_nothing_about_tiers_while_signing_up(self):
        self.wrote("⏳ *Tier 2 verification is ongoing.*")
        with patch.object(answers, "pending", return_value=["tier 2"]):
            self.say("abeg explain the matter", reason="What do you need?")
        self.assertIn("not finished signing up", self.told())
        self.assertNotIn("tier 2", self.told().lower())

    def test_the_rule_about_background_stays_word_for_word(self):
        self.assertIn("Never act on the background, and never take a name, bank or amount from it.",
                      ai.SYSTEM_PROMPT)


class RouteTests(_Chat):
    ASK = "abeg explain the matter"

    def test_the_routes_are_offered_and_take_no_free_text(self):
        tools = {t["name"]: t["input_schema"]["properties"] for t in ai.TOOLS}
        self.assertEqual(tools["account_status"]["topic"]["enum"], ["ready", "when"])
        self.assertEqual(tools["resend_link"], {})
        self.assertEqual(tools["about_app"]["topic"]["enum"], ["exists", "download"])
        self.assertEqual(set(tools["set_language"]["language"]["enum"]),
                         {"hausa", "yoruba", "igbo", "pidgin", "english"})

    def test_ready(self):
        self.ready()
        with patch.object(answers, "ready", return_value=True) as ready:
            self.say(self.ASK, name="account_status", topic="ready")
        ready.assert_called_once()

    def test_when(self):
        self.ready()
        with patch.object(answers, "status", return_value=True) as status, \
             patch.object(answers, "ready") as ready:
            self.say(self.ASK, name="account_status", topic="when")
        status.assert_called_once()
        ready.assert_not_called()

    def test_when_with_nothing_pending_says_how_the_account_stands(self):
        self.ready()
        with patch.object(answers, "ready", return_value=True) as ready:
            self.say(self.ASK, name="account_status", topic="when")
        ready.assert_called_once()

    def test_resend_link_with_no_link_offers_the_two_pages(self):
        self.ready()
        with patch.object(router, "reply_buttons") as buttons:
            self.say(self.ASK, name="resend_link")
        self.assertEqual(buttons.call_args.args[1], answers.NO_LINK)

    def test_resend_link_while_signing_up_is_the_same_page(self):
        before = self.cta.call_count
        self.say(self.ASK, name="resend_link")
        self.assertEqual(self.cta.call_count, before + 1)

    def test_set_language(self):
        self.ready()
        out = self.say(self.ASK, name="set_language", language="hausa")
        self.assertTrue(out.startswith(guidance.TEXTS["ha"]["switched"]))
        self.assertEqual(ConversationState.objects.get(msisdn=MSISDN).language, "ha")

    def test_a_language_it_was_not_offered_changes_nothing(self):
        self.ready()
        self.say(self.ASK, name="set_language", language="french")
        self.assertFalse(ConversationState.objects.exclude(language="").exists())

    def test_about_app(self):
        self.ready()
        said = self.say(self.ASK, name="about_app", topic="exists")
        self.assertTrue(said.startswith("📱 Yes, Zitch has a mobile app."), said)
        self.assertNotIn("support team", said)
        self.assertIn("support team", self.say(self.ASK, name="about_app", topic="download"))

    def test_about_app_while_signing_up_keeps_the_sign_up_button(self):
        self.say(self.ASK, name="about_app", topic="exists")
        self.assertIn("Zitch has a mobile app", self.cta.call_args.args[1])
