"""Meta's signed webhook bodies are read even when the strict JSON reader refuses
them, and one that cannot be read at all is acknowledged, not refused.

Production logged Meta's signed events answered 400 "Invalid payload" again and
again: a refused event is retried by Meta for days with the same bytes, and the
endpoint is backed off, delaying live customer messages.
"""
import hashlib
import hmac
import json
from unittest import mock

from django.test import TestCase, override_settings

from whatsapp.views import _parse_meta_body

LIVE = {"MODE": "live", "VERIFY_TOKEN": "v", "TOKEN": "t", "APP_SECRET": "shh",
        "BASE_URL": "x", "PHONE_NUMBER_ID": "phone-1", "BUSINESS_NUMBER": "2348000000000"}


def _event(text):
    return {"entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "phone-1"},
        "messages": [{"id": "wamid.body-1", "from": "2348011111111",
                      "type": "text", "text": {"body": text}}]}}]}]}


class ParseTests(TestCase):
    def test_a_raw_control_character_in_a_message_is_read(self):
        body = json.dumps(_event("PLACEHOLDER")).replace("PLACEHOLDER", "send 500\x08").encode()
        with self.assertRaises(ValueError):
            json.loads(body)                       # the strict reader refuses it
        event, problem = _parse_meta_body(body)
        self.assertEqual(problem, "")
        self.assertEqual(event["entry"][0]["changes"][0]["value"]["messages"][0]["text"]["body"],
                         "send 500\x08")

    def test_a_byte_order_mark_is_read(self):
        event, problem = _parse_meta_body(b"\xef\xbb\xbf" + json.dumps(_event("hi")).encode())
        self.assertEqual((problem, bool(event)), ("", True))

    def test_a_byte_that_is_not_utf8_is_replaced_not_refused(self):
        body = json.dumps(_event("PLACEHOLDER")).encode().replace(b"PLACEHOLDER", b"caf\xe9")
        event, problem = _parse_meta_body(body)
        self.assertEqual(problem, "")

    def test_an_unreadable_body_says_where_without_quoting_it(self):
        event, problem = _parse_meta_body(b'{"entry": [1, 2,, 3]}')
        self.assertIsNone(event)
        self.assertIn("at character", problem)
        self.assertNotIn("entry", problem)

    def test_a_list_is_not_an_event(self):
        self.assertEqual(_parse_meta_body(b"[]")[1], "body is a JSON list, not an object")


@override_settings(WHATSAPP=LIVE)
class WebhookTests(TestCase):
    def post(self, body):
        signature = hmac.new(b"shh", body, hashlib.sha256).hexdigest()
        return self.client.post("/webhooks/whatsapp", data=body, content_type="application/json",
                                HTTP_X_HUB_SIGNATURE_256=f"sha256={signature}")

    def test_a_message_with_a_control_character_reaches_the_router(self):
        body = json.dumps(_event("PLACEHOLDER")).replace("PLACEHOLDER", "balance\x1b").encode()
        with mock.patch("whatsapp.views._process") as process:
            response = self.post(body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(process.call_args.args[0]["id"], "wamid.body-1")

    def test_a_signed_body_that_cannot_be_read_is_acknowledged_and_reported(self):
        with mock.patch("utility.alerts.alert") as alert:
            response = self.post(b'{"entry": [1, 2,, 3]}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(alert.call_args.kwargs["level"], "error")
        self.assertIn("at character", alert.call_args.kwargs["problem"])

    def test_mixed_signed_batch_routes_only_our_messages_and_receipts(self):
        event = _event("menu")
        changes = event["entry"][0]["changes"]
        changes[0]["value"]["statuses"] = [{"id": "ours", "status": "read"}]
        changes.insert(0, {"value": {"metadata": {"phone_number_id": "other"},
                                    "messages": [{"id": "other", "from": "2348011111111", "type": "text"}],
                                    "statuses": [{"id": "foreign", "status": "failed"}]}})
        changes.append({"value": {"metadata": 4}})
        event["entry"].append({"changes": [{"value": {"messages": [{"id": "unscoped"}]}}]})
        with mock.patch("whatsapp.views._process") as process, mock.patch(
                "whatsapp.views._apply_status") as apply:
            self.assertEqual(self.post(json.dumps(event).encode()).status_code, 200)
        process.assert_called_once()
        self.assertEqual(process.call_args.args[0]["id"], "wamid.body-1")
        apply.assert_called_once_with({"id": "ours", "status": "read"})

    def test_bad_siblings_do_not_block_the_worker_or_get_logged(self):
        event = _event("menu")
        value = event["entry"][0]["changes"][0]["value"]
        base = {"id": "bad", "from": "2348011111111"}
        value["messages"][:0] = [
            {**base, "type": "interactive", "interactive": {"list_reply": ["bad"]}},
            {**base, "type": "image", "image": True},
            {**base, "id": "a" * 129}, {**base, "from": ["bad"]},
        ]
        value["statuses"] = [{"id": [], "status": "failed"}]
        with mock.patch("whatsapp.views._process") as process, mock.patch(
                "whatsapp.views._apply_status") as apply:
            self.assertEqual(self.post(json.dumps(event).encode()).status_code, 200)
        process.assert_called_once()
        self.assertEqual(process.call_args.args[0]["id"], "wamid.body-1")
        apply.assert_not_called()

    def test_bare_codes_are_masked_in_caption_log_too(self):
        from whatsapp.views import _redact_chat_log

        for caption in ("1234", " 123 456 ", "123-456"):
            self.assertEqual(_redact_chat_log(caption), "[PIN]")

    def test_malformed_graph_ack_is_uncertain(self):
        from whatsapp.providers import _message_result

        response = mock.Mock(ok=True, status_code=200, content=b"response")
        for messages in (None, [], ["bad"], {"id": "invalid"}, [{"id": "  "}], [{"id": "x" * 129}]):
            response.json.return_value = {"messages": messages}
            result = _message_result(response)
            self.assertFalse(result["success"])
            self.assertTrue(result["uncertain"])
        response.json.return_value = {"messages": [{"id": "wamid.ok"}]}
        self.assertTrue(_message_result(response)["success"])

    def test_an_unsigned_body_is_still_refused(self):
        response = self.client.post("/webhooks/whatsapp", data=b"not json",
                                    content_type="application/json",
                                    HTTP_X_HUB_SIGNATURE_256="sha256=deadbeef")
        self.assertEqual(response.status_code, 401)


@override_settings(WHATSAPP=LIVE, WHATSAPP_PROCESS_INLINE=False)
class UnstorableMessageTests(TestCase):
    """Text the database or the queue's encryption refuses (a NUL, half an emoji)
    made the webhook answer 500 to a batch Meta then sent again for days, and the
    messages behind it in the batch were never queued."""

    def post(self, first):
        event = _event("PLACEHOLDER")
        messages = event["entry"][0]["changes"][0]["value"]["messages"]
        messages.append({"id": "wamid.body-2", "from": "2348022222222",
                         "type": "text", "text": {"body": "balance"}})
        body = json.dumps(event).replace("PLACEHOLDER", first).encode()
        signature = hmac.new(b"shh", body, hashlib.sha256).hexdigest()
        self.client.raise_request_exception = False
        with mock.patch("whatsapp.jobs.drain_in_background"), \
                mock.patch("whatsapp.jobs.dispatch_message", return_value=True):
            return self.client.post("/webhooks/whatsapp", data=body, content_type="application/json",
                                    HTTP_X_HUB_SIGNATURE_256=f"sha256={signature}")

    def test_a_nul_or_half_an_emoji_is_dropped_and_the_message_is_queued(self):
        from whatsapp.jobs import _decrypt
        from whatsapp.models import WaMessageLog

        for escaped in (r"\u0000", r"\ud83d"):
            with self.subTest(escaped=escaped):
                WaMessageLog.objects.all().delete()
                self.assertEqual(self.post(f"hel{escaped}lo").status_code, 200)
                bodies = [_decrypt(row.processing_payload)["body"]
                          for row in WaMessageLog.objects.order_by("wa_message_id")]
                self.assertEqual(bodies, ["hello", "balance"])

    def test_a_message_that_cannot_be_queued_does_not_take_the_rest_with_it(self):
        from whatsapp import jobs
        from whatsapp.models import WaMessageLog

        queue = jobs.enqueue_inbound

        def refuse_the_first(**kwargs):
            if kwargs["message_id"] == "wamid.body-1":
                raise RuntimeError("cannot be stored")
            return queue(**kwargs)

        with mock.patch("whatsapp.jobs.enqueue_inbound", side_effect=refuse_the_first):
            response = self.post("menu")
        self.assertEqual(response.status_code, 500)       # Meta sends the batch again
        self.assertEqual(list(WaMessageLog.objects.values_list("wa_message_id", flat=True)),
                         ["wamid.body-2"])
