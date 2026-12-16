import json
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import jobs
from .models import WaMessageLog


@override_settings(WHATSAPP_PROCESS_INLINE=False, WHATSAPP_WEB_DRAIN=True)
class GreetingDispatchTests(TestCase):
    def post(self, mid):
        message = {"from": "2348010000001", "id": mid, "type": "text", "text": {"body": " Hi "}}
        event = {"entry": [{"changes": [{"value": {"messages": [message]}}]}]}
        response = self.client.post("/webhooks/whatsapp", data=json.dumps(event),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 200)
        return WaMessageLog.objects.get(wa_message_id=mid)

    def test_only_new_message_is_dispatched_and_claimed_once(self):
        with patch.object(jobs, "dispatch_greeting", return_value=True) as dispatch, \
             patch.object(jobs, "drain_in_background"):
            row = self.post("fast-1")
            self.post("fast-1")
            dispatch.assert_called_once_with(row.pk)
        with patch.object(jobs, "handle_inbound") as route, self.assertLogs(jobs.log, "INFO") as logs:
            self.assertEqual(jobs.process_inbound_message(row.pk), "processed")
            self.assertEqual(jobs.process_inbound_message(row.pk), "done")
            route.assert_called_once()
        self.assertIn("queue_ms=", " ".join(logs.output))
        self.assertNotIn(row.msisdn, " ".join(logs.output))

    def test_busy_slot_falls_back_and_newer_hi_cannot_overtake(self):
        with jobs._GREETING_SLOT, patch.object(jobs, "drain_in_background") as drain:
            self.post("first")
            second = self.post("second")
            self.assertEqual(drain.call_count, 2)
        self.assertEqual(jobs.process_inbound_message(second.pk), "sender_busy")

    def test_batch_busy_does_not_block_direct_dispatch_and_slot_is_released(self):
        with jobs._DRAIN_LOCK, patch.object(jobs.threading, "Thread") as thread:
            self.assertTrue(jobs.dispatch_greeting(42))
            with patch.object(jobs, "process_inbound_message", return_value="processed") as process, \
                 patch.object(jobs.connections, "close_all") as close:
                options = thread.call_args.kwargs
                options["target"](*options["args"])
                process.assert_called_once_with(42)
                close.assert_called_once()
        self.assertFalse(jobs._GREETING_SLOT.locked())
