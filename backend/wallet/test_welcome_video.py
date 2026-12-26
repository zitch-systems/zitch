"""The how-to video owed to customers who joined before it existed (migration
0040). It rides the customer-notice outbox: one per customer, free-form inside the
24-hour window, else as the approved template once there is one. Everyone else gets
it from ``whatsapp.how_to_video``."""
from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from wallet.alerts import _dispatch_alert, whatsapp_alert_failed
from wallet.models import CustomerNotice, TransactionAlertDelivery as Delivery
from wallet.notices import WELCOME_VIDEO_PATH, queue_notice
from wallet.services import provision_wema_account
from wallet.tests import make_user
from whatsapp.models import HowToVideo, WaMessageLog, WhatsAppLink

from .test_customer_notices import wrote_today
from .test_wema_callbacks import WEMA_CB

PHONE, MSISDN, NUBAN = "08030000771", "2348030000771", "0155500071"
WHATSAPP = {"MODE": "live", "BASE_URL": "https://graph.test/v1", "TOKEN": "t",
            "PHONE_NUMBER_ID": "123", "TXN_ALERT_TEMPLATE": "txn_alert",
            "TXN_ALERT_TEMPLATE_LANG": "en_US", "HOW_TO_TEMPLATE": ""}


class FakeGraph:
    """Meta's Graph API at the HTTP boundary: records what we post to it."""

    def __init__(self):
        self.uploads, self.messages = [], []
        self.media_ok, self.refuse = True, None

    def post(self, url, json=None, data=None, files=None, **_kwargs):
        if url.endswith("/media"):
            self.uploads.append(files["file"])
            return self._answer({"id": f"media-{len(self.uploads)}"} if self.media_ok
                                else {"error": {"code": 131000}}, ok=self.media_ok)
        self.messages.append(json)
        if json["type"] == "video" and self.refuse:
            return self._answer({"error": {"code": self.refuse}}, ok=False)
        return self._answer({"messages": [{"id": f"wamid.{len(self.messages)}"}]})

    @staticmethod
    def _answer(body, ok=True):
        return Mock(ok=ok, status_code=200 if ok else 400, content=b"{}", json=lambda: body)

    @property
    def videos(self):
        return [m for m in self.messages if m["type"] == "video"]


@override_settings(WEMA=WEMA_CB, PAYMENT_PROVIDER="wema", WHATSAPP=WHATSAPP)
class WelcomeVideoTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.graph = FakeGraph()
        self.enterContext(patch("whatsapp.providers._graph", return_value=self.graph))
        self.user = self.customer(PHONE, MSISDN)

    def customer(self, phone, msisdn):
        user, _ = make_user(phone, f"{phone}@zitch.app")
        WhatsAppLink.objects.create(user=user, wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE)
        return user

    def owe(self, user=None):
        return queue_notice(user or self.user, CustomerNotice.WELCOME_VIDEO, "how-to")

    def row(self, user=None):
        return Delivery.objects.get(notice__user=user or self.user,
                                    notice__kind=CustomerNotice.WELCOME_VIDEO)

    def sweep(self, user=None):
        """The worker's next look at the row, a minute or more later."""
        row = self.row(user)
        Delivery.objects.filter(pk=row.pk).exclude(state=Delivery.ACCEPTED).update(
            next_attempt_at=timezone.now() - timedelta(seconds=1))
        return _dispatch_alert(row.pk)

    def test_the_customer_gets_the_video_and_its_caption(self):
        wrote_today(MSISDN)
        self.owe()
        self.assertTrue(self.sweep())
        video = self.graph.videos[0]
        self.assertEqual((video["to"], video["video"]["id"]), (MSISDN, "media-1"))
        self.assertIn("How to use Zitch on WhatsApp", video["video"]["caption"])
        self.assertNotIn("Wema", video["video"]["caption"])
        self.assertEqual(self.row().state, Delivery.ACCEPTED)
        self.assertTrue(WaMessageLog.objects.filter(
            msisdn=MSISDN, direction=WaMessageLog.OUT, processing_error="",
            text__startswith="[video]").exists())

    def test_a_new_account_number_queues_no_video(self):
        """They get it when they write (``whatsapp.how_to_video``)."""
        wrote_today(MSISDN)
        provision_wema_account(self.user, account_number=NUBAN, account_name="ADA EZE",
                               source="callback")
        self.assertFalse(CustomerNotice.objects.filter(kind=CustomerNotice.WELCOME_VIDEO).exists())

    def test_one_who_got_it_by_writing_is_not_sent_it_again(self):
        wrote_today(MSISDN)
        self.owe()
        HowToVideo.objects.create(msisdn=MSISDN)
        self.assertFalse(self.sweep())
        self.assertEqual((self.graph.videos, self.row().state), ([], Delivery.SKIPPED))

    @override_settings(WHATSAPP={**WHATSAPP, "HOW_TO_TEMPLATE": "zitch_how_to"})
    def test_with_an_approved_template_nobody_has_to_write_first(self):
        self.owe()
        self.assertTrue(self.sweep())
        template = self.graph.messages[0]["template"]
        self.assertEqual((template["name"], template["language"]["code"]), ("zitch_how_to", "en_US"))
        self.assertEqual(template["components"], [{"type": "header", "parameters": [
            {"type": "video", "video": {"id": "media-1"}}]}])

    @override_settings(WHATSAPP={**WHATSAPP, "HOW_TO_TEMPLATE": "zitch_how_to"})
    def test_inside_the_window_the_free_message_is_still_used(self):
        wrote_today(MSISDN)
        self.owe()
        self.sweep()
        self.assertEqual([m["type"] for m in self.graph.messages], ["video"])

    def test_the_file_sent_is_the_mp4_in_the_project(self):
        wrote_today(MSISDN)
        self.owe()
        self.sweep()
        name, data, mime = self.graph.uploads[0]
        self.assertEqual((name, mime), (WELCOME_VIDEO_PATH.name, "video/mp4"))
        self.assertEqual(data, WELCOME_VIDEO_PATH.read_bytes())

    def test_outside_the_24_hour_window_it_waits_for_the_customer_to_write(self):
        """No template carries a video, and a text saying there is one is no use."""
        self.owe()
        self.assertFalse(self.sweep())
        self.assertEqual((self.row().state, self.row().error_code),
                         (Delivery.READY, "chat_window_closed"))
        self.assertEqual(self.graph.messages, [])
        wrote_today(MSISDN)
        self.assertTrue(self.sweep())
        self.assertEqual(len(self.graph.videos), 1)

    def test_a_video_nobody_could_be_sent_for_a_month_is_dropped(self):
        self.owe()
        CustomerNotice.objects.update(created=timezone.now() - timedelta(days=30, minutes=1))
        self.assertFalse(self.sweep())
        self.assertEqual((self.row().state, self.row().error_code),
                         (Delivery.SKIPPED, "no_longer_owed"))

    def test_a_video_meta_fails_later_for_the_window_never_becomes_the_template(self):
        wrote_today(MSISDN)
        self.owe()
        self.sweep()
        self.assertTrue(whatsapp_alert_failed(self.row().provider_reference, 131047))
        WaMessageLog.objects.filter(direction=WaMessageLog.IN).delete()
        self.assertFalse(self.sweep())
        self.assertNotIn("template", [m["type"] for m in self.graph.messages])
        wrote_today(MSISDN)
        self.assertTrue(self.sweep())
        self.assertEqual(len(self.graph.videos), 2)

    def test_the_file_is_uploaded_once_and_used_for_every_customer(self):
        other = self.customer("08030000772", "2348030000772")
        for user, msisdn in ((self.user, MSISDN), (other, "2348030000772")):
            wrote_today(msisdn)
            self.owe(user)
            self.assertTrue(self.sweep(user))
        self.assertEqual(len(self.graph.uploads), 1)
        self.assertEqual([m["video"]["id"] for m in self.graph.videos], ["media-1", "media-1"])

    def test_a_refused_video_is_uploaded_afresh_on_the_next_try(self):
        """Meta drops an uploaded file after 30 days, or sooner: its id is refused."""
        wrote_today(MSISDN)
        self.owe()
        self.graph.refuse = 131053
        self.assertFalse(self.sweep())
        self.assertEqual(self.row().state, Delivery.RETRY)
        self.graph.refuse = None
        self.assertTrue(self.sweep())
        self.assertEqual([m["video"]["id"] for m in self.graph.videos], ["media-1", "media-2"])

    def test_a_video_meta_could_not_deliver_is_uploaded_afresh_too(self):
        wrote_today(MSISDN)
        self.owe()
        self.sweep()
        self.assertTrue(whatsapp_alert_failed(self.row().provider_reference, 131053))
        self.assertTrue(self.sweep())
        self.assertEqual([m["video"]["id"] for m in self.graph.videos], ["media-1", "media-2"])

    def test_a_failed_upload_is_tried_again_and_sends_nothing(self):
        wrote_today(MSISDN)
        self.owe()
        self.graph.media_ok = False
        self.assertFalse(self.sweep())
        self.assertEqual(self.graph.videos, [])
        self.assertEqual(self.row().state, Delivery.RETRY)
        self.graph.media_ok = True
        self.assertTrue(self.sweep())


class WelcomeVideoFileTests(TestCase):
    """What WhatsApp plays: MP4 under 16 MB, H.264 without the High profile or
    B-frames (Android refuses both), and the index first so it starts at once."""

    def test_the_file_is_one_whatsapp_accepts(self):
        data = WELCOME_VIDEO_PATH.read_bytes()
        self.assertEqual(data[4:8], b"ftyp")
        self.assertLess(len(data), 16 * 1024 * 1024)
        index = data[data.index(b"moov"):data.index(b"mdat")]     # raises if mdat is first
        self.assertIn(b"mp4a", index)
        profile = index[index.index(b"avcC") + 5]
        self.assertIn(profile, (66, 77))                          # Baseline or Main
        self.assertNotIn(b"ctts", index)                          # frame reordering: B-frames
