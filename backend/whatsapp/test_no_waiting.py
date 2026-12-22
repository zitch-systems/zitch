"""Nobody's message waits for somebody else's (22 Dec 2026).

Typed messages other than "hi" shared one drain with payments and voice notes,
the worker finished a whole batch and then sent broadcasts one by one before it
looked again, and every message for the assistant opened a new connection.
"""
import json
import threading
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from common import http_pool

from . import jobs, llm, providers
from .models import WaMessageLog

LIVE = {"MODE": "live", "TOKEN": "t", "PHONE_NUMBER_ID": "1", "BASE_URL": "https://graph.test/v1"}


def queued(sender, mid):
    return WaMessageLog.objects.create(
        msisdn=sender, wa_message_id=mid, direction=WaMessageLog.IN, text="x",
        processing_payload=jobs._encrypt({"is_text": True, "body": "x"}))


@override_settings(WHATSAPP_PROCESS_INLINE=False, WHATSAPP_WEB_DRAIN=True)
class DispatchTests(TestCase):
    def post(self, *messages):
        event = {"entry": [{"changes": [{"value": {"messages": list(messages)}}]}]}
        self.assertEqual(200, self.client.post(
            "/webhooks/whatsapp", data=json.dumps(event),
            content_type="application/json").status_code)

    def text(self, body, mid):
        return {"from": "2348010000001", "id": mid, "type": "text", "text": {"body": body}}

    def test_a_typed_message_is_answered_while_the_drain_is_busy(self):
        with jobs._DRAIN_LOCK, patch.object(jobs, "dispatch_message", return_value=True) as go, \
                patch.object(jobs, "drain_in_background") as drain:
            self.post(self.text("send 2k to ada", "a1"))
            go.assert_called_once_with(WaMessageLog.objects.get(wa_message_id="a1").pk)
            drain.assert_not_called()

    def test_a_tap_is_dispatched_and_a_reaction_or_photo_is_left_to_the_queue(self):
        tap = {"from": "2348010000001", "id": "t1", "type": "interactive", "interactive": {
            "type": "button_reply", "button_reply": {"id": "1", "title": "OPay"}}}
        react = {"from": "2348010000001", "id": "r1", "type": "reaction", "reaction": {"emoji": "x"}}
        photo = {"from": "2348010000001", "id": "p1", "type": "image", "image": {"id": "99"}}
        with patch.object(jobs, "dispatch_message", return_value=True) as go, \
                patch.object(jobs, "drain_in_background") as drain:
            self.post(tap)
            self.assertEqual(go.call_count, 1)
            self.post(react)
            self.post(photo)
            self.assertEqual((go.call_count, drain.call_count), (1, 2))

    def test_no_free_slot_or_a_redelivery_falls_back_to_the_drain(self):
        with patch.object(jobs, "dispatch_message", return_value=False), \
                patch.object(jobs, "drain_in_background") as drain:
            self.post(self.text("balance", "b1"))
            self.post(self.text("balance", "b1"))
            self.assertEqual(drain.call_count, 2)

    def test_slots_are_bounded_and_released_even_when_the_work_fails(self):
        with patch.object(jobs.threading, "Thread") as thread:
            taken = [jobs.dispatch_message(i) for i in range(jobs.DISPATCH_SLOTS + 1)]
            self.assertEqual(taken, [True] * jobs.DISPATCH_SLOTS + [False])
            with patch.object(jobs, "process_inbound_message", side_effect=RuntimeError("boom")), \
                    patch.object(jobs.connections, "close_all"), self.assertLogs(jobs.log, "ERROR"):
                for call in thread.call_args_list:
                    call.kwargs["target"](*call.kwargs["args"])
            self.assertTrue(jobs.dispatch_message(1))
        jobs._MESSAGE_SLOTS.release()

    def test_an_authorised_payment_is_started_by_its_own_job(self):
        self.assertFalse(jobs.dispatch_flow_execution(77))
        row = queued("2348010000001", "flowexec-77")
        with patch.object(jobs, "dispatch_message", return_value=True) as go:
            self.assertTrue(jobs.dispatch_flow_execution(77))
            go.assert_called_once_with(row.pk)


class RollingWorkTests(TestCase):
    def work(self, workers=2):
        with patch.object(jobs, "_inbound_concurrency", return_value=workers):
            work = jobs.RollingWork()
        self.addCleanup(work.close)
        return work

    def test_a_slow_message_does_not_hold_the_next_senders(self):
        slow, quick = queued("1", "s"), queued("2", "q")
        release, answered = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def process(pk):
            (release.wait(10) if pk == slow.pk else answered.set())

        with patch.object(jobs, "process_inbound_message", side_effect=process), \
                patch.object(jobs.connections, "close_all"):
            work = self.work()
            self.assertEqual(work.step(20), (2, 0))
            self.assertTrue(answered.wait(5))
            WaMessageLog.objects.filter(pk=quick.pk).update(processed_at=timezone.now())
            later = queued("3", "l")
            for _ in range(100):            # the quick one's thread comes free
                if work.step(20)[0]:
                    break
                threading.Event().wait(0.02)
            self.assertIn(later.pk, work._running)
            self.assertIn(slow.pk, work._running)
            release.set()
            work.close()

    def test_one_message_is_never_started_twice(self):
        queued("1", "s")
        release = threading.Event()
        self.addCleanup(release.set)
        with patch.object(jobs, "process_inbound_message", side_effect=lambda pk: release.wait(10)) as go, \
                patch.object(jobs.connections, "close_all"):
            work = self.work()
            self.assertEqual([work.step(20)[0] for _ in range(3)], [1, 0, 0])
            release.set()
            work.close()
            self.assertEqual(go.call_count, 1)

    def test_a_campaign_does_not_hold_messages(self):
        release = threading.Event()
        self.addCleanup(release.set)
        with patch.object(jobs, "_outbound_ready", return_value=True), \
                patch.object(jobs, "process_outbound_batch",
                             side_effect=lambda n: release.wait(10) and 0) as send, \
                patch.object(jobs, "process_inbound_message"), \
                patch.object(jobs.connections, "close_all"):
            work = self.work()
            work.step(20)
            queued("1", "m")
            self.assertEqual(work.step(20)[0], 1)
            self.assertEqual(send.call_count, 1)        # one campaign batch at a time
            release.set()
            work.close()

    def test_a_database_failure_reaches_the_worker_that_rides_it_out(self):
        from django.db import OperationalError

        queued("1", "s")
        with patch.object(jobs, "process_inbound_message", side_effect=OperationalError("down")), \
                patch.object(jobs.connections, "close_all"):
            work = self.work()
            work.step(20)
            work._inbound.shutdown(wait=True)
            with self.assertRaises(OperationalError):
                work.step(20)


class TypingTests(SimpleTestCase):
    def start(self, message_id="wamid.1", live=True, **settings):
        with override_settings(WHATSAPP=LIVE if live else {}, **settings), \
                patch.object(providers.threading, "Thread") as thread:
            with providers.answering(message_id):
                providers.typing_while_waiting()
                providers.typing_while_waiting()
            providers.typing_while_waiting()
        return thread

    def test_shown_once_and_only_for_a_live_message(self):
        self.assertEqual(self.start().call_count, 1)
        self.assertEqual(self.start(message_id="").call_count, 0)
        self.assertEqual(self.start(live=False).call_count, 0)
        self.assertEqual(self.start(WHATSAPP_TYPING_INDICATOR=False).call_count, 0)

    @override_settings(WHATSAPP=LIVE)
    def test_a_failure_is_swallowed(self):
        with patch.object(providers.requests, "post",
                          side_effect=providers.requests.ConnectionError("x")) as post:
            self.assertFalse(providers.show_typing("wamid.1"))
        self.assertEqual(post.call_args.kwargs["json"]["typing_indicator"], {"type": "text"})


class ModelConnectionTests(SimpleTestCase):
    def test_the_client_is_kept_until_the_key_changes(self):
        cfg = {"api_key": "one", "base_url": "", "timeout": 8}
        with patch.object(http_pool, "_UNDER_TEST_RUNNER", False), \
                patch.dict(llm._clients, clear=True), \
                patch("anthropic.Anthropic", side_effect=lambda **kw: MagicMock()) as make:
            first = llm._anthropic_client(cfg)
            self.assertIs(llm._anthropic_client(cfg), first)
            self.assertIsNot(llm._anthropic_client({**cfg, "api_key": "two"}), first)
            self.assertEqual(make.call_count, 2)
            self.assertNotIn("two", "".join(llm._clients))
