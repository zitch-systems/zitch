"""Photos and voice notes reach a third-party model only with the same consent
as typed text: smart replies on, the AI switch on, no agent in the chat, and a
linked, active account. The local QR reader needs no consent."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from whatsapp import jobs, llm, media
from whatsapp.models import ConversationState, SystemSetting, WhatsAppLink
from whatsapp.test_flows import MSISDN, _make_user


@override_settings(WHATSAPP_PROCESS_INLINE=False)
class MediaConsentTests(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.link = WhatsAppLink.objects.get(user=self.user)
        self.link.ai_enabled = True
        self.link.save(update_fields=["ai_enabled"])
        SystemSetting.set("ai_enabled_global", "true")

    def run_media(self, kind="image", msisdn=MSISDN, decoded=None):
        row, _ = jobs.enqueue_inbound(message_id=f"m-{kind}-{msisdn}", msisdn=msisdn,
                                     logged_text=f"[{kind}]",
                                     payload={"media_id": "mid-1", "media_kind": kind})
        with patch("whatsapp.providers.download_media", return_value=(b"bytes", "image/jpeg")) as download, \
                patch.object(llm, "configured", return_value=True), \
                patch.object(llm, "transcribes", return_value=True), \
                patch("whatsapp.ai.llm_available", return_value=True), \
                patch.object(llm, "describe_image", return_value="A receipt") as describe, \
                patch.object(llm, "transcribe_audio", return_value="hello") as transcribe, \
                patch("utility.qr.decode_image", return_value=decoded), \
                patch.object(jobs, "reply") as reply, \
                patch.object(jobs, "handle_inbound") as route:
            self.assertEqual(jobs.process_inbound_message(row.pk, raise_errors=True), "processed")
        return download, describe, transcribe, reply, route

    def assert_no_model(self, describe, transcribe):
        describe.assert_not_called()
        transcribe.assert_not_called()

    def test_consented_media_is_read(self):
        _download, describe, _t, _reply, route = self.run_media("image")
        describe.assert_called_once()
        route.assert_called_once()
        _d, _describe, transcribe, _reply, _route = self.run_media("audio")
        transcribe.assert_called_once()

    def test_customer_ai_off_keeps_media_away_from_the_model(self):
        self.link.ai_enabled = False
        self.link.save(update_fields=["ai_enabled"])
        for kind in ("image", "audio"):
            with self.subTest(kind=kind):
                _d, describe, transcribe, reply, _route = self.run_media(kind)
                self.assert_no_model(describe, transcribe)
                self.assertEqual(reply.call_args.args[1], media.MODEL_OFF[kind])

    def test_kill_switch_off_keeps_media_away_from_the_model(self):
        SystemSetting.set("ai_enabled_global", "false")
        _d, describe, transcribe, reply, _route = self.run_media("image")
        self.assert_no_model(describe, transcribe)
        self.assertEqual(reply.call_args.args[1], media.MODEL_OFF["image"])

    def test_audio_is_not_downloaded_without_consent(self):
        self.link.ai_enabled = False
        self.link.save(update_fields=["ai_enabled"])
        download, *_ = self.run_media("audio")
        download.assert_not_called()

    def test_qr_still_reads_without_consent(self):
        self.link.ai_enabled = False
        self.link.save(update_fields=["ai_enabled"])
        with patch("utility.qr.parse_payment", return_value={"kind": "account"}), \
                patch("whatsapp.router.handle_scanned_qr") as scanned:
            _d, describe, transcribe, _reply, _route = self.run_media("image", decoded="qr-text")
        self.assert_no_model(describe, transcribe)
        scanned.assert_called_once()

    def test_human_handover_downloads_nothing_and_stays_on_the_router(self):
        convo = ConversationState.for_msisdn(MSISDN)
        convo.status = ConversationState.HUMAN
        convo.save()
        download, describe, transcribe, reply, route = self.run_media("image")
        download.assert_not_called()
        self.assert_no_model(describe, transcribe)
        reply.assert_not_called()
        route.assert_called_once_with(MSISDN, "")

    def test_unlinked_sender_downloads_nothing(self):
        download, describe, transcribe, reply, route = self.run_media("image", msisdn="2348099990000")
        download.assert_not_called()
        self.assert_no_model(describe, transcribe)
        # Their first message here: the welcome, not the "link your account" line.
        reply.assert_not_called()
        route.assert_called_once_with("2348099990000", "")


@override_settings(RATELIMIT_ENABLE=True, WHATSAPP_AI_DAILY_LIMIT=3, WHATSAPP_PROCESS_INLINE=False)
class ModelDailyLimitTests(TestCase):
    """Every message the model reads is a paid call, and nothing counted them: one
    number could make 30 a minute, all day."""

    run_media = MediaConsentTests.run_media
    assert_no_model = MediaConsentTests.assert_no_model

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        MediaConsentTests.setUp(self)

    def test_typed_messages_stop_reaching_the_model_for_the_day(self):
        from whatsapp import ai, router

        with patch("whatsapp.ai.llm_available", return_value=True), \
                patch.object(ai, "extract_intent", return_value=None) as model, \
                patch.object(router, "reply") as reply:
            for index in range(6):
                router.handle_inbound(MSISDN, f"what is the capital of state number {index}?")
        self.assertEqual(model.call_count, 3)
        self.assertIn("Check balance", reply.call_args.args[1])      # still answered, by the menu

    def test_pictures_and_typed_messages_share_the_limit(self):
        from whatsapp import router

        for _ in range(3):
            self.assertTrue(router.model_allowed(MSISDN))
        _d, describe, transcribe, reply, _route = self.run_media("image")
        self.assert_no_model(describe, transcribe)
        self.assertEqual(reply.call_args.args[1], media.MODEL_LIMIT)
