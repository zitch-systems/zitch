"""Voice notes and photos with Claude as the main model.

Claude reads images but not audio, so voice notes go to a separate
speech-to-text provider; photos are shrunk to what a vision model accepts.
"""
import io
from unittest import mock

from django.test import TestCase

from whatsapp import llm, media
from whatsapp.models import SystemSetting


def _claude_main():
    SystemSetting.set(llm.K_PROVIDER, "anthropic")
    SystemSetting.set(llm.K_MODEL, "claude-haiku-5-5")
    llm.set_api_key("sk-ant-main")


def _voice(provider, key):
    SystemSetting.set(llm.K_VOICE_PROVIDER, provider)
    llm.set_api_key(key, llm.K_VOICE_KEY)


class VoiceConfigTests(TestCase):
    def test_claude_alone_cannot_transcribe(self):
        _claude_main()
        self.assertIsNone(llm.voice_config())
        self.assertFalse(llm.transcribes())

    def test_a_voice_key_makes_claude_lines_transcribe(self):
        _claude_main()
        _voice("groq", "gsk-voice")
        cfg = llm.voice_config()
        self.assertEqual(cfg["provider"], "groq")
        self.assertEqual(cfg["api_key"], "gsk-voice")
        self.assertEqual(cfg["base_url"], "https://api.groq.com/openai/v1")
        self.assertTrue(llm.transcribes())

    def test_a_main_provider_with_whisper_needs_no_second_key(self):
        SystemSetting.set(llm.K_PROVIDER, "openai")
        SystemSetting.set(llm.K_MODEL, "gpt-4o-mini")
        llm.set_api_key("sk-openai")
        self.assertEqual(llm.voice_config()["provider"], "openai")

    def test_transcription_goes_to_the_voice_provider(self):
        _claude_main()
        _voice("groq", "gsk-voice")
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"text": " send 5k to mum "}
        with mock.patch("requests.post", return_value=resp) as post:
            said = llm.transcribe_audio(b"OggS...", "audio/ogg")
        self.assertEqual(said, "send 5k to mum")
        self.assertEqual(post.call_args.args[0],
                         "https://api.groq.com/openai/v1/audio/transcriptions")
        self.assertEqual(post.call_args.kwargs["data"]["model"], "whisper-large-v3-turbo")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer gsk-voice")

    def test_voice_note_is_routed_as_text_when_only_the_voice_key_exists(self):
        # No main key at all: the transcript still reaches the deterministic router.
        _voice("openai", "sk-voice")
        with mock.patch("whatsapp.providers.download_media", return_value=(b"OggS", "audio/ogg")), \
             mock.patch.object(llm, "transcribe_audio", return_value="balance"):
            result = media.interpret("audio", "m1")
        self.assertEqual(result, ("balance", "", None))

    def test_claude_line_without_voice_key_says_so_without_downloading(self):
        _claude_main()
        with mock.patch("whatsapp.providers.download_media") as dl:
            text, instead, _ = media.interpret("voice", "m1")
        dl.assert_not_called()
        self.assertEqual(text, "")
        self.assertEqual(instead, media.NO_AUDIO_SUPPORT)

    def test_voice_key_check(self):
        cfg = {"provider": "groq", "label": "Groq", "api_key": "k",
               "base_url": "https://api.groq.com/openai/v1", "timeout": 8}
        with mock.patch("requests.get", return_value=mock.Mock(status_code=401)):
            self.assertFalse(llm.test_voice(cfg)["ok"])
        with mock.patch("requests.get", return_value=mock.Mock(status_code=200)):
            res = llm.test_voice(cfg)
        self.assertTrue(res["ok"])
        self.assertIn("Groq", res["message"])
        with mock.patch.object(llm, "voice_config", return_value=None):
            self.assertFalse(llm.test_voice()["ok"])


class FitImageTests(TestCase):
    def _png(self, w, h):
        from PIL import Image

        out = io.BytesIO()
        Image.new("RGB", (w, h), (200, 30, 30)).save(out, format="PNG")
        return out.getvalue()

    def test_a_large_photo_is_shrunk_to_the_vision_limit(self):
        from PIL import Image

        data, mime = llm.fit_image(self._png(4000, 3000), "image/png")
        self.assertEqual(mime, "image/jpeg")
        self.assertEqual(max(Image.open(io.BytesIO(data)).size), 1568)

    def test_a_small_photo_is_sent_unchanged(self):
        raw = self._png(800, 600)
        self.assertEqual(llm.fit_image(raw, "image/png"), (raw, "image/png"))

    def test_bytes_that_are_not_an_image_pass_through(self):
        self.assertEqual(llm.fit_image(b"not an image", "image/jpeg"),
                         (b"not an image", "image/jpeg"))

    def _png_declaring(self, w, h):
        """A few hundred bytes whose header claims w x h pixels."""
        import struct
        import zlib

        raw = bytearray(self._png(1, 1))
        header = struct.pack(">II", w, h) + bytes(raw[24:29])
        raw[16:29] = header
        raw[29:33] = struct.pack(">I", zlib.crc32(b"IHDR" + header) & 0xFFFFFFFF)
        return bytes(raw)

    def test_a_picture_declaring_too_many_pixels_is_refused_before_decoding(self):
        # A 17 KB PNG declaring 12000 x 12000 took over 700 MB to decode, enough
        # to kill the worker that also runs other customers' payments.
        bomb = self._png_declaring(9000, 9000)
        self.assertLess(len(bomb), 1000)
        with mock.patch("PIL.Image.Image.convert") as convert:
            with self.assertRaises(llm.ImageTooLarge):
                llm.fit_image(bomb, "image/png")
        convert.assert_not_called()

    def test_an_oversized_picture_is_never_sent_to_the_provider(self):
        _claude_main()
        fake = mock.Mock()
        with mock.patch.dict("sys.modules", {"anthropic": fake}):
            out = llm.describe_image(self._png_declaring(9000, 9000), "image/png")
        self.assertEqual(out, "")
        fake.Anthropic.assert_not_called()

    def test_a_large_png_under_the_photo_cap_is_refused_before_decoding(self):
        # Only JPEG decodes at reduced size; a 7000 x 7000 PNG costs ~380 MB.
        bomb = self._png_declaring(7000, 7000)
        with mock.patch("PIL.Image.Image.load") as load:
            with self.assertRaises(llm.ImageTooLarge):
                llm.fit_image(bomb, "image/png")
        load.assert_not_called()

    def test_a_large_jpeg_is_decoded_at_reduced_size(self):
        import io

        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (6400, 4800), (200, 10, 10)).save(buf, format="JPEG", quality=60)
        seen = []
        real_convert = Image.Image.convert

        def spy(img, *a, **k):
            seen.append(img.size)
            return real_convert(img, *a, **k)

        with mock.patch("PIL.Image.Image.convert", spy):
            data, mime = llm.fit_image(buf.getvalue(), "image/jpeg")
        self.assertEqual(mime, "image/jpeg")
        self.assertTrue(seen)
        self.assertLessEqual(max(seen[0]), llm._IMAGE_LONG_EDGE)
        self.assertLessEqual(max(Image.open(io.BytesIO(data)).size), llm._IMAGE_LONG_EDGE)

    def test_the_largest_phone_photo_still_goes_through(self):
        self.assertGreaterEqual(llm._IMAGE_MAX_PIXELS, 8160 * 6120)   # 50 Mpx sensors

    def test_claude_receives_the_shrunk_image_with_thinking_off(self):
        _claude_main()
        sent = {}

        class _Messages:
            @staticmethod
            def create(**kw):
                sent.update(kw)
                return mock.Mock(content=[mock.Mock(text="PAYMENT: none\nA red square.")])

        client = mock.Mock(messages=_Messages())
        fake = mock.Mock(Anthropic=mock.Mock(return_value=client))
        with mock.patch.dict("sys.modules", {"anthropic": fake}):
            out = llm.describe_image(self._png(3000, 3000), "image/png")
        self.assertIn("red square", out)
        block = sent["messages"][0]["content"][0]
        self.assertEqual(block["source"]["media_type"], "image/jpeg")
        self.assertEqual(sent["thinking"], {"type": "disabled"})
