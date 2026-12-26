"""The how-to video a new customer gets on WhatsApp once their account number is
issued. It rides the customer-notice outbox: one per customer, after the account
number, only inside the 24-hour window (there is no template that carries it)."""
from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from wallet.alerts import _dispatch_alert, whatsapp_alert_failed
from wallet.models import CustomerNotice, Transaction, TransactionAlertDelivery as Delivery
from wallet.notices import WELCOME_VIDEO_PATH
from wallet.services import notify_funding_account_reconnected, provision_wema_account
from wallet.tests import make_user
from whatsapp.models import WaMessageLog, WhatsAppLink

from .test_customer_notices import wrote_today
from .test_wema_callbacks import WEMA_CB

PHONE, MSISDN, NUBAN = "08030000771", "2348030000771", "0155500071"
WHATSAPP = {"MODE": "live", "BASE_URL": "https://graph.test/v1", "TOKEN": "t",
            "PHONE_NUMBER_ID": "123", "TXN_ALERT_TEMPLATE": "txn_alert",
            "TXN_ALERT_TEMPLATE_LANG": "en_US"}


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

    def issue(self, user=None, number=NUBAN, source="callback"):
        """The bank issues the number and the chat tells the customer."""
        user = user or self.user
        with self.captureOnCommitCallbacks(execute=True):
            _wallet, outcome = provision_wema_account(
                user, account_number=number, account_name="ADA EZE", source=source)
            if outcome == "provisioned" and source == "callback":
                notify_funding_account_reconnected(user)
        return outcome

    def row(self, user=None):
        return Delivery.objects.get(notice__user=user or self.user,
                                    notice__kind=CustomerNotice.WELCOME_VIDEO)

    def sweep(self, user=None):
        """The worker's next look at the row, a minute or more later."""
        row = self.row(user)
        Delivery.objects.filter(pk=row.pk).exclude(state=Delivery.ACCEPTED).update(
            next_attempt_at=timezone.now() - timedelta(seconds=1))
        return _dispatch_alert(row.pk)

    def test_a_new_customer_gets_the_video_after_the_account_number(self):
        wrote_today(MSISDN)
        self.issue()
        self.assertTrue(self.sweep())
        self.assertEqual([m["type"] for m in self.graph.messages], ["text", "video"])
        self.assertIn(NUBAN, self.graph.messages[0]["text"]["body"])
        video = self.graph.messages[1]
        self.assertEqual((video["to"], video["video"]["id"]), (MSISDN, "media-1"))
        self.assertIn("How to use Zitch on WhatsApp", video["video"]["caption"])
        self.assertNotIn("Wema", video["video"]["caption"])
        self.assertEqual(self.row().state, Delivery.ACCEPTED)
        self.assertTrue(WaMessageLog.objects.filter(
            msisdn=MSISDN, direction=WaMessageLog.OUT, processing_error="",
            text__startswith="[video]").exists())

    def test_the_file_sent_is_the_mp4_in_the_project(self):
        wrote_today(MSISDN)
        self.issue()
        self.sweep()
        name, data, mime = self.graph.uploads[0]
        self.assertEqual((name, mime), (WELCOME_VIDEO_PATH.name, "video/mp4"))
        self.assertEqual(data, WELCOME_VIDEO_PATH.read_bytes())

    def test_it_is_sent_once_however_often_the_bank_repeats_itself(self):
        wrote_today(MSISDN)
        self.issue()
        self.sweep()
        self.assertEqual(self.issue(), "already")
        self.assertFalse(self.sweep())
        self.assertEqual(len(self.graph.videos), 1)

    def test_it_waits_until_sign_up_is_finished(self):
        """The bank often issues the number before the customer sets a PIN."""
        wrote_today(MSISDN)
        type(self.user).objects.filter(pk=self.user.pk).update(transaction_pin="")
        self.issue()
        self.assertFalse(self.sweep())
        self.assertEqual((self.row().state, self.row().error_code),
                         (Delivery.READY, "signup_in_progress"))
        self.assertEqual(self.graph.videos, [])
        self.user.set_transaction_pin("482913")
        self.user.save()
        self.assertTrue(self.sweep())
        self.assertEqual(len(self.graph.videos), 1)

    def test_it_waits_for_the_message_with_the_account_number(self):
        wrote_today(MSISDN)
        self.issue(source="otp")        # the chat shows the number itself, a moment later
        self.assertFalse(self.sweep())
        self.assertEqual(self.row().error_code, "account_number_first")
        WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.OUT,
                                    text=f"Your Zitch account number is ready. 🔢 *{NUBAN}*")
        self.assertTrue(self.sweep())

    def test_a_number_the_chat_never_showed_does_not_hold_it_for_long(self):
        """Sign-up finished in the app, which shows the number on its own screen."""
        wrote_today(MSISDN)
        self.issue(source="otp")
        CustomerNotice.objects.update(created=timezone.now() - timedelta(minutes=31))
        self.assertTrue(self.sweep())

    def test_a_customer_who_has_used_zitch_before_is_not_new(self):
        wrote_today(MSISDN)
        Transaction.objects.create(
            user=self.user, reference="OLD-1", service="airtime", amount="100",
            direction=Transaction.OUT, transaction_status=Transaction.SUCCESS)
        self.assertEqual(self.issue(), "provisioned")
        self.assertFalse(CustomerNotice.objects.filter(kind=CustomerNotice.WELCOME_VIDEO).exists())

    def test_a_customer_without_whatsapp_has_nothing_queued(self):
        WhatsAppLink.objects.all().delete()
        self.assertEqual(self.issue(), "provisioned")
        self.assertFalse(CustomerNotice.objects.filter(kind=CustomerNotice.WELCOME_VIDEO).exists())

    def test_outside_the_24_hour_window_it_waits_for_the_customer_to_write(self):
        """No template carries a video, and a text saying there is one is no use."""
        self.issue()
        self.assertFalse(self.sweep())
        self.assertEqual((self.row().state, self.row().error_code),
                         (Delivery.READY, "chat_window_closed"))
        self.assertEqual([m["type"] for m in self.graph.messages], ["template"])  # the number
        wrote_today(MSISDN)
        CustomerNotice.objects.update(created=timezone.now() - timedelta(hours=3))
        self.assertTrue(self.sweep())
        self.assertEqual(len(self.graph.videos), 1)

    def test_a_video_nobody_could_be_sent_for_a_week_is_dropped(self):
        self.issue()
        CustomerNotice.objects.update(created=timezone.now() - timedelta(days=7, minutes=1))
        self.assertFalse(self.sweep())
        self.assertEqual((self.row().state, self.row().error_code),
                         (Delivery.SKIPPED, "no_longer_owed"))

    def test_a_video_meta_fails_later_for_the_window_never_becomes_the_template(self):
        wrote_today(MSISDN)
        self.issue()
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
        for user, msisdn, number in ((self.user, MSISDN, NUBAN),
                                     (other, "2348030000772", "0155500072")):
            wrote_today(msisdn)
            self.issue(user, number)
            self.assertTrue(self.sweep(user))
        self.assertEqual(len(self.graph.uploads), 1)
        self.assertEqual([m["video"]["id"] for m in self.graph.videos], ["media-1", "media-1"])

    def test_a_refused_video_is_uploaded_afresh_on_the_next_try(self):
        """Meta drops an uploaded file after 30 days, or sooner: its id is refused."""
        wrote_today(MSISDN)
        self.issue()
        self.graph.refuse = 131053
        self.assertFalse(self.sweep())
        self.assertEqual(self.row().state, Delivery.RETRY)
        self.graph.refuse = None
        self.assertTrue(self.sweep())
        self.assertEqual([m["video"]["id"] for m in self.graph.videos], ["media-1", "media-2"])

    def test_a_video_meta_could_not_deliver_is_uploaded_afresh_too(self):
        wrote_today(MSISDN)
        self.issue()
        self.sweep()
        self.assertTrue(whatsapp_alert_failed(self.row().provider_reference, 131053))
        self.assertTrue(self.sweep())
        self.assertEqual([m["video"]["id"] for m in self.graph.videos], ["media-1", "media-2"])

    def test_a_failed_upload_is_tried_again_and_sends_nothing(self):
        wrote_today(MSISDN)
        self.issue()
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
