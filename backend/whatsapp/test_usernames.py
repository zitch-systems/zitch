"""A customer with a WhatsApp username is answered, and what they share is not trusted."""
import hashlib
import hmac
import json
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from whatsapp import usernames
from whatsapp.models import ConversationState, WaMessageLog, WebhookEvent, WhatsAppLink
from whatsapp.test_webhook_body import LIVE

USER_ID = "NG.13491208655302741918"
NUMBER = "2348030000123"


def shared(origin, wa_id=NUMBER):
    return {"type": "contacts", "contacts": [
        {"origin": origin, "phones": [{"phone": f"+{wa_id}", "wa_id": wa_id, "type": "CELL"}]}]}


@override_settings(WHATSAPP=LIVE, WHATSAPP_PROCESS_INLINE=True)
class UsernameTests(TestCase):
    def setUp(self):
        cache.clear()
        self.sent = []
        graph = mock.Mock()
        graph.post.side_effect = lambda url, json, **_kw: self.sent.append(json) or mock.Mock(
            ok=True, status_code=200, content=b"{}", json=lambda: {"messages": [{"id": "wamid.out"}]})
        self.enterContext(mock.patch("whatsapp.providers._graph", return_value=graph))

    def arrives(self, *messages):
        body = json.dumps({"entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": "phone-1"},
            "contacts": [{"profile": {"name": "Ada", "username": "@ada"}, "user_id": USER_ID}],
            "messages": [{"id": f"wamid.{n}", "from_user_id": USER_ID, "timestamp": "1", **m}
                         for n, m in enumerate(messages)]}}]}]}).encode()
        signature = hmac.new(b"shh", body, hashlib.sha256).hexdigest()
        answer = self.client.post("/webhooks/whatsapp", data=body, content_type="application/json",
                                  HTTP_X_HUB_SIGNATURE_256=f"sha256={signature}")
        self.assertEqual(answer.status_code, 200)

    def test_the_customer_is_asked_for_the_number_once(self):
        for _ in range(3):
            self.arrives({"type": "text", "text": {"body": "send 5000 to Ada"}})
        # Word for word the request on Meta's page; `to` must be left out.
        self.assertEqual(self.sent, [{
            "messaging_product": "whatsapp", "recipient_type": "individual", "recipient": USER_ID,
            "type": "interactive", "interactive": {
                "type": "request_contact_info", "body": {"text": usernames.ASK},
                "action": {"name": "request_contact_info"}}}])
        self.assertEqual(WebhookEvent.objects.latest("pk").action,
                         "messages:0 statuses:0 without_number:1")

    def test_the_shared_number_is_only_written_to(self):
        self.arrives(shared("contact_request"))
        self.assertEqual([(m["to"], m["text"]["body"]) for m in self.sent], [(NUMBER, usernames.THANKS)])
        for model in (WhatsAppLink, ConversationState, WaMessageLog):
            self.assertFalse(model.objects.exists(), f"{model.__name__} trusted a shared number")

    def test_a_contact_from_the_address_book_is_never_written_to(self):
        self.arrives(shared("other"))
        self.assertEqual([m.get("recipient") for m in self.sent], [USER_ID])
        self.assertNotIn(NUMBER, json.dumps(self.sent))

    def test_what_is_no_message_or_no_sender_is_left_alone(self):
        self.arrives({"type": "reaction", "reaction": {"emoji": "+1"}}, {"type": "system"},
                     *({"type": "text", "from_user_id": wrong} for wrong in (
                         "", None, 5, ["NG.1"], "NG.", "ng.12", "NG.1 2", "NG." + "9" * 200, "2348030000123")))
        self.assertEqual(self.sent, [])

    def test_a_shared_contact_of_the_wrong_shape_does_no_harm(self):
        for contacts in (None, {}, [1], [{"origin": "contact_request"}],
                         [{"origin": "contact_request", "phones": [None, {"wa_id": 5}, {"wa_id": "9" * 40}]}]):
            cache.clear()
            self.arrives({"type": "contacts", "contacts": contacts})
        self.assertEqual({m.get("recipient") for m in self.sent}, {USER_ID})

    def test_only_our_own_words_reach_the_log(self):
        with self.assertLogs("whatsapp", "WARNING") as logged:
            self.arrives({"type": "image"}, {"type": "text\nERROR all is lost"}, {"type": ["text"]})
        self.assertEqual([m for m in (r.getMessage() for r in logged.records) if "without_number" in m],
                         [f"wa_sender_without_number type={kind} number_shared=False" for kind in ("image", "other", "other")])

    def test_a_failed_send_does_not_fail_the_webhook(self):
        with mock.patch("whatsapp.providers._send_chat", side_effect=ValueError("boom")), \
                self.assertLogs("whatsapp", "ERROR"):
            self.arrives({"type": "text", "text": {"body": "Hi"}})
