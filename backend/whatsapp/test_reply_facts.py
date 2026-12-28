"""What each handled message records for the staff console: who answered it, the
waits, and the one timing line. Nothing here may add a query or a write."""
import io
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import User

from . import jobs, providers, router
from .models import PendingAction, WaMessageLog, WhatsAppLink

NUMBER = "2348030000001"


class Facts(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = User.objects.create(username="ada", first_name="Ada", phone="08030000001",
                                        email="ada@example.test", transaction_pin="x")
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=NUMBER,
                                    status=WhatsAppLink.ACTIVE, ai_enabled=False)
        self.n = 0

    def say(self, body, msisdn=NUMBER, **payload):
        self.n += 1
        row, _ = jobs.enqueue_inbound(
            message_id=f"wamid.{self.n}", msisdn=msisdn, logged_text=body,
            payload={"is_text": True, "body": body, **payload})
        jobs.process_inbound_message(row.pk, raise_errors=True)
        row.refresh_from_db()
        return row


class RouteTests(Facts):
    def test_job_records_route_model_time_and_queue_time_in_its_one_final_update(self):
        WhatsAppLink.objects.update(ai_enabled=True)
        with patch.object(router, "ai_active", return_value=True), \
                patch("whatsapp.ai.extract_intent", return_value={"name": "check_balance", "input": {}}):
            with CaptureQueriesContext(connection) as queries:
                row = self.say("how far my money")
        self.assertEqual(row.route, "model")
        self.assertIsNotNone(row.queue_ms)
        final = [q["sql"] for q in queries
                 if q["sql"].startswith("UPDATE") and "queue_ms" in q["sql"]]
        self.assertEqual(len(final), 1)
        self.assertIn("processed_at", final[0])

    def test_a_menu_word_is_the_menu_route_and_is_not_flagged(self):
        row = self.say("menu")
        self.assertEqual((row.route, row.flagged), ("menu", False))

    def test_nothing_sent_is_route_none(self):
        with patch.object(router, "send_text", return_value={"success": False}):
            row = self.say("help")
        self.assertEqual(row.route, "none")

    def test_a_chat_with_staff_is_the_staff_route(self):
        from .models import ConversationState

        ConversationState.objects.create(msisdn=NUMBER, status=ConversationState.HUMAN)
        self.assertEqual(self.say("hello").route, "staff")

    def test_form_and_reaction_rows_have_no_route(self):
        row = self.say("[reaction]", is_text=False, silent=True)
        self.assertEqual((row.route, row.queue_ms), ("", None))

    def test_a_model_that_did_not_answer_is_not_a_misunderstanding(self):
        with patch.object(router, "ai_active", return_value=True), \
                patch("whatsapp.ai.extract_intent", return_value=None):
            row = self.say("zzz qqq")
        self.assertEqual((row.route, row.flagged), ("model_failed", False))


class UnclearTests(Facts):
    def test_unclear_reply_flags_the_customer_message(self):
        self.assertTrue(self.say("zzz qqq").flagged)

    def test_unclear_reply_flags_the_message_answered_with_the_sign_up_button(self):
        with patch("whatsapp.signup_web.nudge",
                   side_effect=lambda user, msisdn, reason, said="": reason == "unclear"
                   and bool(router.reply(msisdn, "Tap Continue."))):
            self.assertTrue(self.say("zzz qqq").flagged)

    def test_a_question_back_is_flagged_only_when_the_assistant_gives_up(self):
        def ask(rounds):
            providers.note(unclear=False)
            router._ask_back(self.user, NUMBER, "buy", "Which network is it for?", rounds=rounds)
            return providers.noted().get("unclear")

        with providers.measuring():
            self.assertFalse(ask(1))
            self.assertFalse(ask(2))
            self.assertTrue(ask(router._MAX_FOLLOW_UPS))

    def test_a_refusal_with_no_question_is_declined_not_unclear(self):
        with patch.object(router, "ai_active", return_value=True), \
                patch("whatsapp.ai.extract_intent", return_value={
                    "name": "clarify", "input": {"reason": "I can only help with Zitch account actions."}}):
            row = self.say("sing for me")
        self.assertEqual((row.route, row.flagged), ("declined", False))

    def beside_form(self):
        router._new_flow(self.user, NUMBER, "transfer", "flow_form", {})
        pa = PendingAction.objects.get(msisdn=NUMBER)

        def flagged(said):
            with providers.measuring() as notes:
                router._typed_beside_form(pa, self.user, NUMBER, said)
            return bool(notes.get("unclear"))

        return flagged

    def test_meni_beside_an_open_transfer_form_is_flagged_the_second_time_running(self):
        from transfers.models import Bank

        Bank.objects.get_or_create(bank_code="058", defaults={"name": "GTBank", "active": True})
        flagged = self.beside_form()
        self.assertEqual([flagged(said) for said in ("Meni", "Meni", "gtb")], [False, True, False])

    def test_a_name_beside_the_form_is_not_flagged_on_its_own(self):
        flagged = self.beside_form()
        self.assertEqual([flagged(said) for said in ("Ada", "5000", "mum", "Chinedu Okeke")],
                         [False, False, False, True])

    def test_second_welcome_to_an_unread_question_is_flagged(self):
        other = "2348030000002"
        self.assertFalse(self.say("abeg which thing be this", msisdn=other).flagged)
        self.assertFalse(self.say("good morning", msisdn=other).flagged)
        row = self.say("abeg which thing be this", msisdn=other)
        self.assertEqual((row.route, row.flagged), ("signup", True))


class OutboundTests(Facts):
    def test_error_reply_is_flagged_but_a_staff_message_is_not(self):
        texts = ["⚠️ Something went wrong. Please try again later.", jobs.DEAD_EXECUTION_MESSAGE,
                 "We couldn't open your sign-up page just now."]
        for text in texts:
            router.reply(NUMBER, text)
        router.reply(NUMBER, "Your PIN is locked. Try again later.")
        router.reply(NUMBER, "Something went wrong on our side.", agent=True)
        self.assertEqual(list(WaMessageLog.objects.order_by("pk").values_list("flagged", flat=True)),
                         [True, True, True, False, False])

    def test_statement_pdf_is_in_the_chat_log(self):
        from wallet.models import Transaction

        Transaction.objects.create(user=self.user, reference="R1", amount=5, service="Transfer")
        with patch("whatsapp.providers.wa_live", return_value=True), \
                patch("whatsapp.receipt.render_statement_pdf", return_value=b"%PDF"), \
                patch("whatsapp.providers.upload_media", return_value="media1"), \
                patch("whatsapp.providers.send_document", return_value={"success": True}):
            router._do_history(self.user, NUMBER, as_document=True)
        self.assertTrue(WaMessageLog.objects.filter(
            direction=WaMessageLog.OUT, text="[statement sent]").exists())


class IntentTests(Facts):
    def test_intent_is_stored_on_the_message_that_was_read(self):
        def slow_model(*args, **kwargs):
            WaMessageLog.objects.create(msisdn=NUMBER, direction=WaMessageLog.IN, text="ok",
                                        processed_at=timezone.now())
            return {"name": "contact_support", "input": {}}

        with patch.object(router, "ai_active", return_value=True), \
                patch("whatsapp.ai.extract_intent", side_effect=slow_model):
            row = self.say("I need help from a person")
        self.assertEqual(row.intent_json.get("name"), "contact_support")
        self.assertEqual(WaMessageLog.objects.get(text="ok", direction="in").intent_json, {})

    def test_typing_support_is_recorded_like_asking_for_it(self):
        self.assertEqual(self.say("support").intent_json.get("name"), "contact_support")


class TimingLineTests(Facts):
    def lines(self, cm):
        return [line for line in cm.output if "wa_reply " in line]

    def test_every_message_logs_one_timing_line_without_customer_data(self):
        with self.assertLogs("whatsapp.worker", "INFO") as cm:
            self.say("zzz qqq")
        (line,) = self.lines(cm)
        for key in ("kind=text", "queue_ms=", "total_ms=", "model_ms=", "bank_ms=",
                    "send_ms=", "sends=", "attempt=1", "outcome=processed"):
            self.assertIn(key, line)
        self.assertNotIn(NUMBER, line)
        self.assertNotIn("zzz", line)

    def test_a_failed_message_logs_the_line_with_its_outcome(self):
        with patch.object(jobs, "handle_inbound", side_effect=ValueError("boom")), \
                self.assertLogs("whatsapp.worker", "INFO") as cm:
            row, _ = jobs.enqueue_inbound(message_id="wamid.x", msisdn=NUMBER, logged_text="hi",
                                          payload={"is_text": True, "body": "hi"})
            jobs.process_inbound_message(row.pk)
        self.assertIn("outcome=retry", self.lines(cm)[0])

    @override_settings(WHATSAPP={"MODE": "live", "TOKEN": "t", "PHONE_NUMBER_ID": "1",
                                 "BASE_URL": "https://graph.invalid"})
    def test_the_timing_line_adds_up_model_and_sends(self):
        with providers.measuring() as notes, patch.object(providers, "_graph") as graph:
            graph.return_value.post.return_value.status_code = 200
            graph.return_value.post.return_value.ok = True
            graph.return_value.post.return_value.content = b"{}"
            graph.return_value.post.return_value.json.return_value = {"messages": [{"id": "w"}]}
            providers.send_text(NUMBER, "one")
            providers.send_text(NUMBER, "two")
        self.assertEqual(notes["sends"], 2)
        self.assertIn("send_ms", notes)
        with providers.measuring() as again:
            pass
        self.assertEqual(again, {})


class BackfillTests(TestCase):
    def test_backfill_flags_the_message_before_each_unclear_reply(self):
        def row(direction, text, age, **extra):
            made = WaMessageLog.objects.create(msisdn=NUMBER, direction=direction, text=text, **extra)
            WaMessageLog.objects.filter(pk=made.pk).update(created=timezone.now() - age)
            return made.pk

        hour = timedelta(hours=1)
        asked = row("in", "meni", 3 * hour)
        row("out", "Sorry, I didn't get that.\n\nMenu", 3 * hour - timedelta(seconds=2))
        error = row("out", "Something went wrong.", 2 * hour)
        row("out", "Something went wrong.", 2 * hour, sent_by_agent=True)
        old = row("out", "Something went wrong.", timedelta(days=40))
        new = row("out", "Something went wrong.", timedelta(seconds=5))

        def flagged():
            return set(WaMessageLog.objects.filter(flagged=True).values_list("pk", flat=True))

        said = io.StringIO()
        call_command("flag_old_chat_rows", stdout=said)
        self.assertIn("1 customer message, 1 error reply.", said.getvalue())
        self.assertEqual(flagged(), set())
        call_command("flag_old_chat_rows", "--apply", stdout=io.StringIO())
        self.assertEqual(flagged(), {asked, error})
        self.assertNotIn(old, flagged())
        self.assertNotIn(new, flagged())
