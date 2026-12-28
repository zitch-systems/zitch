"""Chats that need a person, resolving them, and the full chat history."""
from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import AccessToken, User
from compliance.services import erase_user_data
from whatsapp.models import (AuditLog, ConversationState, WaMessageLog, WaOnboarding,
                             WhatsAppLink)

from . import attention
from .tests import PortalTestCase, make_staff

ADA, BOLA = "2348030000001", "2348030000002"
NOW = datetime(2027, 1, 10, 12, tzinfo=tz.utc)


class ChatCase(PortalTestCase):
    def setUp(self):
        super().setUp()
        clock = patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.key = AccessToken.issue(make_staff("tunde", superuser=True), scope=AccessToken.ADMIN).key

    def row(self, ago=10, msisdn=ADA, direction="in", text="hello there", **extra):
        """A log row `ago` minutes old, answered by the menu unless said otherwise."""
        if direction == "in":
            extra.setdefault("route", "menu")
            extra.setdefault("processed_at", NOW)
        made = WaMessageLog.objects.create(msisdn=msisdn, direction=direction, text=text, **extra)
        WaMessageLog.objects.filter(pk=made.pk).update(created=NOW - timedelta(minutes=ago))
        return made.pk

    def read(self, endpoint="inbox", token=None, status=200, **body):
        res = self.post(endpoint, body, token=token or self.key)
        self.assertEqual(res.status_code, status, res.content[:200])
        return res.json()

    def reason(self, msisdn=ADA):
        chat = next(r for r in self.read()["rows"] if r["msisdn"] == msisdn)
        return chat["reason"] and chat["reason"]["code"]

    def listed(self, choice="unresolved"):
        return [r["msisdn"] for r in self.read(attention=choice)["rows"]]


class ReasonTests(ChatCase):
    def test_waiting_for_staff_until_an_agent_replies(self):
        ConversationState.objects.create(msisdn=ADA, status="human")
        self.row(10, route="staff")
        self.assertEqual(self.reason(), "staff")
        self.row(5, direction="out", sent_by_agent=True)
        self.assertIsNone(self.reason())

    def test_asking_for_support_waits_for_staff(self):
        self.row(10, intent_json={"name": "contact_support", "input": {}})
        self.assertEqual(self.reason(), "staff")
        self.row(5, direction="out", sent_by_agent=True)
        self.assertIsNone(self.reason())

    def test_flagged_customer_message_reads_didnt_understand(self):
        self.row(10, flagged=True)
        self.assertEqual(self.reason(), "unclear")
        self.row(5)
        self.assertIsNone(self.reason())

    def test_no_reply_is_the_latest_message_nothing_answered(self):
        self.row(10, route="none")
        self.assertEqual(self.reason(), "no_reply")
        self.row(5)
        self.assertIsNone(self.reason())

    def test_a_message_still_unprocessed_after_two_minutes_has_no_reply(self):
        self.row(1, route="", processed_at=None)
        self.assertIsNone(self.reason())
        self.row(3, msisdn=BOLA, route="", processed_at=None)
        self.assertEqual(self.reason(BOLA), "no_reply")

    def test_no_reply_ignores_reactions_finished_forms_payment_jobs_and_throttled_messages(self):
        self.row(20)
        self.row(9, text="[reaction]", route="")
        self.row(8, text="[flow completed]", route="")
        self.row(7, text="[flow] execute transfer", route="", wa_message_id="flowexec-1")
        self.row(6, route="", processing_error="throttled")
        self.assertIsNone(self.reason())

    def test_how_to_video_does_not_count_as_an_answer(self):
        self.row(10, route="none")
        self.row(9, direction="out", text="[video] How to use Zitch")
        self.assertEqual(self.reason(), "no_reply")
        # A row from before replies were noted is read from what followed it.
        self.row(10, msisdn=BOLA, route="")
        self.row(9, msisdn=BOLA, direction="out", text="[video] How to use Zitch")
        self.row(8, msisdn=BOLA, direction="out", text="[template] receipt")
        self.assertEqual(self.reason(BOLA), "no_reply")
        self.row(7, msisdn=BOLA, direction="out", text="Menu")
        self.assertIsNone(self.reason(BOLA))

    def test_a_reply_whatsapp_refused_counts_as_no_reply(self):
        self.row(10, route="")
        self.row(9, direction="out", text="Menu", processing_error="131047")
        self.assertEqual(self.reason(), "no_reply")

    def test_no_reply_is_not_reported_before_buttons_were_logged(self):
        days = (NOW - attention.REPLIES_LOGGED_FROM).days + 2
        self.row(days * 24 * 60, route="")
        self.assertIsNone(self.reason())

    def test_error_reply_newer_than_the_message(self):
        self.row(10)
        self.row(9, direction="out", text="Something went wrong.", flagged=True)
        self.assertEqual(self.reason(), "error")

    def test_abandoned_payment_is_listed_even_though_the_customer_was_messaged(self):
        self.row(20, text="[flow] execute transfer", route="", wa_message_id="flowexec-7",
                 processing_error="dead_letter:Timeout")
        self.row(10, direction="out", text="We couldn't confirm your payment.")
        self.row(5)
        chat = self.read()["rows"][0]
        self.assertEqual(chat["reason"], {"code": "error", "label": "Payment result unknown"})
        self.row(4, direction="out", sent_by_agent=True)
        self.assertIsNone(self.reason())

    def test_stopped_sign_up_is_listed_after_an_hour_and_not_once_the_pin_works(self):
        user = User.objects.create(username="ada", phone="08030000001",
                                   onboarded_via_whatsapp=True)
        WhatsAppLink.objects.create(user=user, wa_msisdn=ADA, status=WhatsAppLink.ACTIVE)
        WaOnboarding.objects.create(msisdn=BOLA, step="flow_signup",
                                    expires_at=NOW + timedelta(hours=1))
        self.row(30)
        self.assertIsNone(self.reason())
        WaMessageLog.objects.all().delete()
        self.row(90)
        self.row(90, msisdn=BOLA)
        self.assertEqual((self.reason(), self.reason(BOLA)), ("signup", "signup"))
        self.assertEqual(sorted(self.listed("signup")), [ADA, BOLA])
        self.assertEqual(self.listed("unresolved"), [])
        user.transaction_pin = "hash"
        user.save(update_fields=["transaction_pin"])
        self.assertIsNone(self.reason())

    def test_stopped_number_is_not_listed_as_unfinished_sign_up(self):
        WaOnboarding.objects.create(msisdn=ADA, step="flow_signup", expires_at=NOW)
        self.row(90, text="STOP")
        self.assertIsNone(self.reason())
        self.assertEqual(self.listed("signup"), [])
        self.assertTrue(self.read("thread", msisdn=ADA)["chat"]["stopped"])

    def test_each_filter_choice_returns_only_chats_with_that_reason_badge(self):
        numbers = [f"23480300001{i:02d}" for i in range(4)]
        ConversationState.objects.create(msisdn=numbers[0], status="human")
        self.row(10, msisdn=numbers[0], route="staff")
        self.row(10, msisdn=numbers[1])
        self.row(9, msisdn=numbers[1], direction="out", flagged=True)
        self.row(10, msisdn=numbers[2], flagged=True)
        self.row(10, msisdn=numbers[3], route="none")
        self.row(10, msisdn=ADA)
        self.row(40 * 24 * 60, msisdn=BOLA, flagged=True)
        rows = {r["msisdn"]: r["reason"] and r["reason"]["code"] for r in self.read()["rows"]}
        self.assertIsNone(rows[BOLA])       # outside the window the filter covers
        for choice in ("staff", "error", "unclear", "no_reply"):
            self.assertEqual(self.listed(choice), [m for m, code in rows.items() if code == choice])
        self.assertEqual(sorted(self.listed()), numbers)
        self.assertEqual(self.read()["window_days"], 30)

    def test_unresolved_filter_uses_constant_queries(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.read(attention="unresolved")
            return len(queries)

        self.row(route="none")
        one = count()
        for i in range(30):
            self.row(msisdn=f"2348030001{i:03d}", route="none")
        self.assertEqual(count(), one)


class ResolveTests(ChatCase):
    def resolve(self, seen, resolved=True, **kwargs):
        return self.read("conv-resolve", msisdn=ADA, resolved=resolved, seen=seen, **kwargs)

    def test_resolved_chat_leaves_the_list_and_returns_when_the_customer_writes_again(self):
        seen = self.row(10, route="none")
        self.assertEqual(self.resolve(seen), {"success": True, "resolved": True})
        self.assertEqual(self.listed(), [])
        chat = self.read()["rows"][0]
        self.assertEqual((chat["reason"], chat["resolved"]), (None, True))
        self.row(5, route="none")
        self.assertEqual(self.listed(), [ADA])
        self.assertFalse(self.read()["rows"][0]["resolved"])

    def test_message_that_arrived_before_the_click_keeps_the_chat_open(self):
        seen = self.row(10, route="none")
        self.row(1, route="none")
        self.resolve(seen)
        self.assertEqual(self.listed(), [ADA])

    def test_an_error_after_resolving_opens_it_again(self):
        self.resolve(self.row(10, route="none"))
        self.row(5, direction="out", text="Something went wrong.", flagged=True)
        self.assertEqual(self.reason(), "error")

    def test_resolve_waits_while_a_message_is_still_being_answered(self):
        pk = self.row(1, route="", processed_at=None)
        self.assertEqual(self.resolve(pk, status=409)["message"],
                         "We're still answering this customer. Try again shortly.")
        self.assertFalse(ConversationState.objects.exists())

    def test_a_later_or_long_stuck_message_does_not_block_resolving(self):
        seen = self.row(20)
        self.row(1, route="", processed_at=None)
        self.assertTrue(self.resolve(seen)["success"])
        self.assertTrue(self.resolve(self.row(16, route="", processed_at=None))["success"])

    def test_a_resolved_dead_letter_stays_resolved_until_a_new_failure(self):
        self.resolve(self.row(20, route="", processing_error="dead_letter:Timeout"))
        self.row(10)
        self.assertIsNone(self.reason())
        self.row(5, route="", processing_error="dead_letter:Timeout")
        self.assertEqual(self.reason(), "error")

    def test_reopen(self):
        self.resolve(self.row(10, route="none"))
        self.assertEqual(self.resolve(None, resolved=False), {"success": True, "resolved": False})
        self.assertEqual(self.listed(), [ADA])

    def test_resolve_needs_wa_capability_and_is_audit_logged(self):
        seen = self.row(10)
        for role in ("finance", None):
            key = AccessToken.issue(make_staff(f"staff-{role}", role), scope=AccessToken.ADMIN).key
            self.resolve(seen, token=key, status=403)
        self.resolve(seen)
        self.resolve(seen, resolved=False)
        self.assertEqual(list(AuditLog.objects.order_by("pk").values_list("action", "target")),
                         [("conversation.resolved", f"wa:{ADA}"),
                          ("conversation.reopened", f"wa:{ADA}")])

    def test_resolve_refuses_a_number_with_no_messages_and_creates_no_state(self):
        body = self.resolve(1, status=400)
        self.assertEqual(body["message"], "No messages from this number.")
        self.assertFalse(ConversationState.objects.exists())

    def test_resolve_refuses_a_message_that_is_not_in_the_chat(self):
        self.row(10)
        other = self.row(10, msisdn=BOLA)
        for seen in (other, None, "x"):
            self.assertEqual(self.resolve(seen, status=400)["message"],
                             "Could not find that message. Reload the chat.")


class HistoryTests(ChatCase):
    def test_the_reply_window_counts_forms_and_throttled_messages_not_payment_jobs(self):
        self.row(30 * 60)
        self.row(60, text="[flow completed]", route="")
        self.row(30, processing_error="throttled", route="")
        self.row(5, text="[flow] execute transfer", route="", wa_message_id="flowexec-1")
        self.assertEqual(self.read("thread", msisdn=ADA)["chat"]["last_in"],
                         (NOW - timedelta(minutes=30)).isoformat())

    def test_the_erasure_note_is_not_a_message_on_these_screens(self):
        for i, msisdn in enumerate((ADA, BOLA)):
            user = User.objects.create(username=f"gone{i}", phone=f"0803000000{i}")
            WhatsAppLink.objects.create(user=user, wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE)
        self.row(10, route="")
        for user in User.objects.filter(username__startswith="gone"):
            erase_user_data(user)
        self.assertEqual(WaMessageLog.objects.filter(
            direction="out", text="[account erased]").count(), 2)
        rows = self.read()["rows"]     # BOLA never wrote: no chat
        self.assertEqual([(r["msisdn"], r["last"]) for r in rows],
                         [(ADA, (NOW - timedelta(minutes=10)).isoformat())])
        self.assertEqual(rows[0]["reason"]["code"], "no_reply")
        thread = self.read("thread", msisdn=ADA)
        self.assertEqual(([m["text"] for m in thread["msgs"]], thread["total"]), (["hello there"], 1))

    def test_thread_returns_older_messages_by_cursor_without_gaps_or_repeats(self):
        made = [self.row(1000 - i // 3, text=f"m{i:03d}") for i in range(405)]
        seen, before, pages = [], None, 0
        while True:
            body = self.read("thread", msisdn=ADA, **({"before": before} if before else {}))
            seen = [m["id"] for m in body["msgs"]] + seen
            pages += 1
            if not body["has_more"]:
                break
            before = body["msgs"][0]["id"]
        self.assertEqual((pages, seen, body["total"]), (3, made, 405))

    def test_thread_reports_total_and_has_more_with_and_without_a_search(self):
        for i in range(201):
            self.row(300 - i, text="airtime" if i % 2 else "data")
        body = self.read("thread", msisdn=ADA)
        self.assertEqual((len(body["msgs"]), body["total"], body["has_more"]), (200, 201, True))
        body = self.read("thread", msisdn=ADA, q="airtime")
        self.assertEqual((len(body["msgs"]), body["total"], body["has_more"]), (100, 100, False))

    def test_thread_cursor_from_another_number_is_refused(self):
        self.row(10)
        other = self.row(10, msisdn=BOLA)
        body = self.read("thread", msisdn=ADA, before=other, status=400)
        self.assertEqual(body["message"], "Could not find that message. Reload the chat.")

    def test_thread_text_is_the_masked_text_from_the_log_and_marks_media_and_refusals(self):
        self.row(10, text="[audio]")
        self.row(9, text="[image] [PIN]")
        self.row(8, direction="out", text="Menu", processing_error="131047")
        body = self.read("thread", msisdn=ADA)
        self.assertEqual([(m["text"], m["media"], m["delivered"]) for m in body["msgs"]],
                         [("[audio]", "Voice note", True), ("[image] [PIN]", "Photo", True),
                          ("Menu", None, False)])

    def test_thread_returns_the_chat_row(self):
        user = User.objects.create(username="ada", first_name="Ada", phone="08030000001",
                                   transaction_pin="x")
        WhatsAppLink.objects.create(user=user, wa_msisdn=ADA, status=WhatsAppLink.ACTIVE)
        self.row(10, route="none")
        chat = self.read("thread", msisdn=ADA)["chat"]
        self.assertEqual(chat, {
            "msisdn": ADA, "user": "Ada", "status": "bot", "aiEnabled": True, "agent": None,
            "reason": {"code": "no_reply", "label": "No reply"}, "resolved": False,
            "stopped": False, "last_in": (NOW - timedelta(minutes=10)).isoformat()})
