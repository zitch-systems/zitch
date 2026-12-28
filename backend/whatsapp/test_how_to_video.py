"""The how-to video goes to everyone who writes to Zitch, once per number, right
after their message is answered: no account, number or PIN needed."""
from datetime import timedelta
from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from wallet.models import CustomerNotice, TransactionAlertDelivery
from wallet.notices import queue_notice
from wallet.test_welcome_video import WHATSAPP, FakeGraph
from wallet.tests import make_user
from whatsapp import guidance, jobs, media, router
from whatsapp.how_to_video import send_due
from whatsapp.models import (ConversationState, HowToVideo, SystemSetting, WaMessageLog,
                             WaOnboarding, WhatsAppLink)
from whatsapp.router import handle_inbound
from whatsapp.views import _apply_status

NEW = "2348030000881"


@override_settings(WHATSAPP=WHATSAPP)
class HowToVideoTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.graph = FakeGraph()
        self.enterContext(patch("whatsapp.providers._graph", return_value=self.graph))

    def writes(self, msisdn=NEW, text="hi", answered=True, ago=timedelta(0)):
        now = timezone.now()
        row = WaMessageLog.objects.create(msisdn=msisdn, direction=WaMessageLog.IN, text=text,
                                          processed_at=now if answered else None)
        WaMessageLog.objects.filter(pk=row.pk).update(created=now - ago)

    def joined(self, msisdn=NEW, **fields):
        user, _ = make_user("0" + msisdn[3:], f"{msisdn}@zitch.app")
        type(user).objects.filter(pk=user.pk).update(**fields) if fields else None
        WhatsAppLink.objects.create(user=user, wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE)
        return user

    def got(self):
        return [m["to"] for m in self.graph.videos]

    def test_someone_with_no_account_gets_it_after_their_first_message(self):
        self.writes()
        self.assertEqual(send_due(), 1)
        self.assertEqual(self.got(), [NEW])

    def test_a_customer_with_no_account_number_or_pin_gets_it(self):
        self.joined(transaction_pin="")
        self.writes()
        send_due()
        self.assertEqual(self.got(), [NEW])

    def test_it_is_sent_once_however_much_they_write(self):
        for _ in range(3):
            self.writes()
            send_due()
        self.assertEqual(self.got(), [NEW])

    def test_it_waits_for_the_reply_to_go_first(self):
        self.writes(answered=False)
        self.assertEqual(send_due(), 0)
        WaMessageLog.objects.update(processed_at=timezone.now())
        self.assertEqual(send_due(), 1)

    def test_a_message_that_was_never_answered_does_not_hold_it_for_long(self):
        self.writes(answered=False, ago=timedelta(minutes=2))
        self.assertEqual(send_due(), 1)

    def test_someone_who_wrote_more_than_a_day_ago_is_not_tried(self):
        """WhatsApp refuses it until they write again."""
        self.writes(ago=timedelta(hours=24, minutes=1))
        self.assertEqual(send_due(), 0)

    def test_a_customer_already_owed_or_sent_the_first_one_gets_no_second(self):
        queue_notice(self.joined(), CustomerNotice.WELCOME_VIDEO, "how-to")
        self.writes()
        self.assertEqual(send_due(), 0)

    def test_a_suspended_customer_does_not_get_it(self):
        self.joined(is_active=False)
        self.writes()
        self.assertEqual(send_due(), 0)

    def test_someone_who_says_stop_does_not_get_it(self):
        self.writes(text="STOP")
        self.assertEqual(send_due(), 0)

    def test_someone_who_said_stop_before_does_not_get_it_when_they_write_again(self):
        """WhatsApp's policy: a request to stop is kept, not forgotten."""
        self.writes(text=" Unsubscribe ", ago=timedelta(days=40))
        self.writes(text="menu")
        self.assertEqual(send_due(), 0)

    def test_stop_with_a_full_stop_counts_and_a_sentence_does_not(self):
        self.writes(text="Stop.", ago=timedelta(days=3))
        self.writes(text="hi")
        self.assertEqual(send_due(), 0)
        WaMessageLog.objects.filter(text="Stop.").update(text="stop my card")
        self.assertEqual(send_due(), 1)

    def test_a_customer_whose_first_one_was_dropped_unsent_gets_it_when_they_write(self):
        queue_notice(self.joined(), CustomerNotice.WELCOME_VIDEO, "how-to")
        TransactionAlertDelivery.objects.update(state=TransactionAlertDelivery.SKIPPED)
        self.writes()
        send_due()
        self.assertEqual(self.got(), [NEW])

    def test_it_does_not_interrupt_a_person_from_support(self):
        self.writes()
        ConversationState.objects.create(msisdn=NEW, status=ConversationState.HUMAN)
        self.assertEqual(send_due(), 0)

    def test_a_refused_video_is_tried_again_later_and_only_three_times(self):
        self.writes()
        self.graph.refuse = 131053
        send_due()
        self.assertEqual(send_due(), 0)      # not at once
        for _ in range(4):
            HowToVideo.objects.exclude(next_attempt_at=None).update(next_attempt_at=timezone.now())
            send_due()
        self.assertEqual(len(self.graph.videos), 3)

    def test_a_send_with_no_clear_answer_is_never_repeated(self):
        self.writes()
        with patch("wallet.notices.send_how_to_video", side_effect=requests.Timeout):
            send_due()
        self.assertEqual(send_due(), 0)


class HeaderGraph(FakeGraph):
    """Meta's API, able to refuse (or not answer) a message with a video header."""

    def __init__(self):
        super().__init__()
        self.header_code, self.header_timeout = None, False

    def post(self, url, json=None, **kwargs):
        if json and (json.get("interactive") or {}).get("header"):
            if self.header_timeout:
                self.messages.append(json)
                raise requests.ConnectionError
            if self.header_code:
                self.messages.append(json)
                return self._answer({"error": {"code": self.header_code}}, ok=False)
        return super().post(url, json=json, **kwargs)

    @property
    def cards(self):
        return [m for m in self.messages if m["type"] == "interactive"]


@override_settings(WHATSAPP=WHATSAPP)
class FirstReplyTests(TestCase):
    """The first reply is one message: the video, the welcome and both buttons."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.graph = HeaderGraph()
        self.enterContext(patch("whatsapp.providers._graph", return_value=self.graph))

    def ready(self):
        """The worker's pass, which keeps the upload ready."""
        send_due()

    def says(self, text="hi", msisdn=NEW):
        row = WaMessageLog.objects.create(msisdn=msisdn, direction=WaMessageLog.IN, text=text)
        handle_inbound(msisdn, text)
        WaMessageLog.objects.filter(pk=row.pk).update(processed_at=timezone.now())

    def sent_text(self):
        return WaMessageLog.objects.filter(direction=WaMessageLog.OUT).order_by("pk").last().text

    def with_video(self):
        return [m for m in self.graph.cards if m["interactive"].get("header")]

    def plain(self):
        return [m for m in self.graph.cards if not m["interactive"].get("header")]

    def later(self):
        HowToVideo.objects.exclude(next_attempt_at=None).update(next_attempt_at=timezone.now())
        return send_due()

    def assertPlain(self, message):
        body = message["interactive"]["body"]["text"]
        self.assertIn("pay bills in this chat.", body)
        self.assertNotIn("Watch the video", body)
        self.assertEqual([b["reply"]["id"] for b in message["interactive"]["action"]["buttons"]],
                         ["create account", "i have an account"])

    def job(self, msisdn=NEW, **payload):
        """One inbound message as the webhook queues it."""
        self.jobs = getattr(self, "jobs", 0) + 1
        payload = {"is_text": False, "body": "", "media_kind": "", "media_id": "", **payload}
        row, _ = jobs.enqueue_inbound(message_id=f"wamid.in{self.jobs}", msisdn=msisdn,
                                      logged_text=payload["body"] or "[media]", payload=payload)
        with patch("whatsapp.providers.show_typing", return_value=True), \
                self.captureOnCommitCallbacks(execute=True):
            jobs.process_inbound_message(row.pk, raise_errors=True)

    def texts(self):
        return [m["text"]["body"] for m in self.graph.messages if m["type"] == "text"]

    def test_media_first_gets_the_one_welcome_with_the_video(self):
        for payload, short in ((dict(media_kind="audio", media_id="a1"), media.UNLINKED),
                               (dict(media_kind="image", media_id="i1"), media.UNLINKED),
                               ({}, media.CANNOT_READ["other"])):
            with self.subTest(payload=payload):
                HowToVideo.objects.all().delete()
                WaMessageLog.objects.all().delete()
                self.graph.messages.clear()
                cache.clear()
                self.ready()
                self.job(**payload)
                self.assertEqual(len(self.graph.messages), 1)
                self.assertEqual(len(self.with_video()), 1)
                self.assertEqual(send_due(), 0)
                self.job(**payload)
                self.assertEqual(self.texts(), [short])
                self.assertEqual(len(self.graph.cards), 1)
                self.assertEqual(self.graph.videos, [])

    def test_a_first_link_or_language_message_is_one_message_with_the_video(self):
        for text, start in (("Link has expired", router.LINK_CLOSED),
                            ("I speak Hausa", guidance.TEXTS["ha"]["switched"])):
            with self.subTest(text=text):
                HowToVideo.objects.all().delete()
                WaMessageLog.objects.all().delete()
                self.graph.messages.clear()
                cache.clear()
                self.ready()
                self.says(text)
                [message] = self.graph.messages
                self.assertTrue(message["interactive"]["header"]["video"])
                self.assertTrue(message["interactive"]["body"]["text"].startswith(start))
                self.assertEqual(send_due(), 0)

    def test_the_first_reply_carries_the_video_and_both_buttons(self):
        self.ready()
        self.says()
        self.assertEqual(len(self.graph.messages), 1)
        inter = self.graph.messages[0]["interactive"]
        self.assertEqual(inter["header"], {"type": "video", "video": {"id": "media-1"}})
        self.assertTrue(inter["body"]["text"].startswith(
            "👋 Welcome to *Zitch* - banking right here on WhatsApp.\n\nSend money, buy airtime "
            "and data, and pay bills in this chat. Watch the video to see how it works."))
        self.assertNotIn("footer", inter)
        self.assertEqual([b["reply"]["id"] for b in inter["action"]["buttons"]],
                         ["create account", "i have an account"])
        self.assertTrue(self.sent_text().startswith("[video] "))
        self.assertIn("[button: I have an account]", self.sent_text())
        self.assertIsNotNone(HowToVideo.objects.get(msisdn=NEW).sent_at)

    def test_the_worker_sends_no_second_video_and_a_second_hello_is_plain(self):
        self.ready()
        self.says()
        self.assertEqual(send_due(), 0)
        self.says()
        self.assertEqual(self.graph.videos, [])
        self.assertEqual(len(self.with_video()), 1)
        self.assertPlain(self.plain()[0])

    def test_with_no_upload_ready_nothing_is_uploaded_on_the_reply(self):
        self.says()
        self.assertEqual(self.graph.uploads, [])
        self.assertPlain(self.graph.messages[0])
        self.assertEqual(send_due(), 1)

    def test_the_switch_turns_the_video_header_off(self):
        SystemSetting.set("wa_first_reply_video", "false")
        self.ready()
        self.says()
        self.assertPlain(self.graph.messages[0])
        self.assertEqual(send_due(), 1)

    def test_a_failed_upload_is_tried_again_only_later(self):
        self.graph.media_ok = False
        send_due()
        send_due()
        self.assertEqual(len(self.graph.uploads), 1)

    def test_a_refused_video_header_falls_back_and_the_video_follows(self):
        self.ready()
        self.graph.header_code = 131009
        self.says()
        self.assertPlain(self.plain()[0])
        self.assertEqual(send_due(), 1)
        self.assertEqual(len(self.graph.uploads), 1)        # not a media error

    def test_a_media_error_forgets_the_upload(self):
        self.ready()
        self.graph.header_code = 131053
        self.says()
        self.assertEqual(send_due(), 1)
        self.assertEqual(len(self.graph.uploads), 2)

    def test_a_rate_limited_video_is_not_uploaded_again(self):
        self.writes_and_is_refused(429)
        self.assertEqual(len(self.graph.uploads), 1)

    def writes_and_is_refused(self, code):
        self.graph.refuse = code
        WaMessageLog.objects.create(msisdn=NEW, direction=WaMessageLog.IN, text="hi",
                                    processed_at=timezone.now())
        send_due()
        self.later()

    def test_an_unclear_answer_sends_the_plain_welcome_and_never_repeats_the_video(self):
        self.ready()
        self.graph.header_timeout = True
        self.says()
        self.assertPlain(self.plain()[0])
        self.assertEqual(self.later(), 0)
        self.assertEqual(self.graph.videos, [])

    def test_stop_from_a_new_number_gets_one_line_and_no_video(self):
        self.ready()
        self.says("STOP")
        self.assertEqual(self.graph.cards, [])
        self.assertEqual(self.sent_text(), "Okay. We won't message you unless you write to us.")
        self.assertEqual(send_due(), 0)

    def test_a_chat_with_support_gets_neither_welcome_nor_video(self):
        self.ready()
        ConversationState.objects.create(msisdn=NEW, status=ConversationState.HUMAN)
        self.says()
        self.assertEqual(self.graph.messages, [])
        self.assertEqual(send_due(), 0)

    def rejected_later(self, code=131053):
        self.ready()
        self.says()
        status = {"id": "wamid.1", "status": "failed", "errors": [{"code": code}]}
        _apply_status(status)
        _apply_status(status)

    def test_a_video_rejected_later_is_recovered_by_the_worker_once(self):
        self.rejected_later()
        self.assertEqual(len(self.graph.messages), 1)       # nothing sent in the webhook
        send_due()
        self.assertEqual(len(self.plain()), 1)
        self.assertPlain(self.plain()[0])
        self.assertEqual(self.graph.videos, [])             # the welcome goes first
        self.assertEqual(self.later(), 1)
        self.assertEqual(self.later(), 0)
        self.assertEqual(len(self.plain()), 1)
        self.assertEqual(len(self.graph.uploads), 2)

    def test_other_failure_codes_recover_nothing(self):
        self.rejected_later(131026)
        self.assertEqual(self.later(), 0)
        self.assertEqual(self.plain(), [])

    def assertNoRecoveryWelcome(self):
        send_due()
        self.assertEqual(self.plain(), [])

    def test_no_recovery_welcome_once_the_number_said_stop(self):
        self.rejected_later()
        WaMessageLog.objects.create(msisdn=NEW, direction=WaMessageLog.IN, text="stop")
        self.assertNoRecoveryWelcome()

    def test_no_recovery_welcome_with_support_or_in_sign_up(self):
        self.rejected_later()
        WaOnboarding.objects.create(msisdn=NEW, step="x", payload={},
                                    expires_at=timezone.now() + timedelta(minutes=5))
        self.assertNoRecoveryWelcome()

    def test_no_recovery_welcome_once_linked(self):
        self.rejected_later()
        user, _ = make_user("0" + NEW[3:], "ada@example.test")
        WhatsAppLink.objects.create(user=user, wa_msisdn=NEW, status=WhatsAppLink.ACTIVE)
        self.assertNoRecoveryWelcome()
