"""Every photo a customer sends is opened by common.photos, with one set of limits.

The web service is one process with 512 MB. A 518 KB icon file sent to the QR
scanner page took 646 MB, because opening an .ico decodes the picture inside it.
"""
import io
import re
import struct
import threading
import zlib
from datetime import timedelta
from pathlib import Path
from unittest import mock

import qrcode
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from PIL import Image, UnidentifiedImageError

from common import photos
from common.photos import PhotosBusy, PhotoTooLarge, open_photo
from utility.qr import decode_image
from wallet.tests import make_user
from whatsapp import llm, scan_views
from whatsapp.models import ScanSession

BACKEND = Path(__file__).resolve().parent.parent


def saved(picture, fmt, **options) -> bytes:
    out = io.BytesIO()
    picture.save(out, format=fmt, **options)
    return out.getvalue()


def plain(width, height):
    return Image.new("RGB", (width, height), (200, 30, 30))


class OpenPhotoTests(SimpleTestCase):
    def test_an_icon_is_not_opened_at_all(self):
        code = qrcode.make("0123456789").convert("RGB").resize((256, 256))
        self.assertEqual(decode_image(saved(code, "PNG")), "0123456789")
        icon = saved(code, "ICO", sizes=[(256, 256)])
        self.assertIsNone(decode_image(icon))
        with self.assertRaises(UnidentifiedImageError), open_photo(icon):
            pass
        # The model is sent the file as it came, never a decoded copy.
        self.assertEqual(llm.fit_image(icon, "image/png"), (icon, "image/png"))

    def test_only_an_ordinary_camera_jpeg_may_use_the_camera_limit(self):
        # A progressive JPEG keeps every pixel in memory at any size: 1.4 MB took 334 MB.
        big = plain(4100, 4000)
        with open_photo(saved(big, "JPEG"), max_camera_pixels=50_000_000) as photo:
            self.assertEqual(photo.size, (4100, 4000))
        for data in (saved(big, "JPEG", progressive=True), saved(big, "PNG")):
            with self.assertRaises(PhotoTooLarge), open_photo(data, max_camera_pixels=50_000_000):
                pass

    def test_a_webp_has_a_lower_limit(self):
        # About 17 bytes a pixel against 10: 16 million pixels took 278 MB.
        self.assertGreater(3000 * 2700, photos.MAX_WEBP_PIXELS)
        with open_photo(saved(plain(3000, 2700), "PNG")):
            pass
        with self.assertRaises(PhotoTooLarge), open_photo(saved(plain(3000, 2700), "WEBP", method=0)):
            pass

    def test_a_header_that_claims_too_much_is_too_large_not_unreadable(self):
        data = bytearray(saved(plain(1, 1), "PNG"))
        header = struct.pack(">II", 30000, 30000) + bytes(data[24:29])
        data[16:33] = header + struct.pack(">I", zlib.crc32(b"IHDR" + header))
        with self.assertRaises(PhotoTooLarge), open_photo(bytes(data)):
            pass

    def test_one_photo_is_open_at_a_time(self):
        small, seen = saved(plain(8, 8), "PNG"), []

        def another():
            try:
                with open_photo(small, wait=0):
                    seen.append("opened")
            except PhotosBusy:
                seen.append("busy")

        def try_from_another_thread():
            worker = threading.Thread(target=another)
            worker.start()
            worker.join()

        with open_photo(small):
            try_from_another_thread()
        try_from_another_thread()
        with self.assertRaises(RuntimeError), open_photo(small):
            raise RuntimeError("the caller failed")
        try_from_another_thread()
        self.assertEqual(seen, ["busy", "opened", "opened"])

    def test_nothing_else_opens_a_picture(self):
        """A new upload that calls Image.open itself has none of these limits."""
        own_artwork = {("whatsapp/receipt.py", "_COIL_PATH"), ("whatsapp/receipt.py", "_GLYPH_PATH")}
        found = set()
        for path in BACKEND.rglob("*.py"):
            name = path.relative_to(BACKEND).as_posix()
            if "/test" in name or name.startswith(("staticfiles/", ".")) or name == "common/photos.py":
                continue
            found |= {(name, argument) for argument in
                      re.findall(r"\bImage\.open\(\s*([\w.]+)", path.read_text(encoding="utf-8"))}
        self.assertEqual(found, own_artwork)


class ScannerFrameTests(TestCase):
    def setUp(self):
        cache.clear()
        customer, _ = make_user("08030000010", "scan@zitch.test")
        self.scan = ScanSession.objects.create(
            token="scan-token", msisdn="2348030000010", user=customer,
            expires_at=timezone.now() + timedelta(minutes=5))

    def post(self, data):
        return self.client.post(f"/scan/{self.scan.token}/frame", data=data,
                                content_type="application/octet-stream")

    def test_a_frame_is_dropped_while_another_photo_is_read(self):
        frame = saved(qrcode.make("hello").convert("L"), "JPEG")
        with mock.patch.object(scan_views, "FRAME_WAIT_SECONDS", 0), photos._turn:
            self.assertEqual(self.post(frame).json(), {"found": False})
        self.assertTrue(self.post(frame).json()["found"])

    def test_a_picture_larger_than_the_page_sends_is_not_read(self):
        frame = qrcode.make("hello").convert("L").resize((2100, 2100))
        self.assertEqual(self.post(saved(frame, "PNG")).json(), {"found": False})
        self.assertTrue(self.post(saved(frame.resize((1600, 1600)), "PNG")).json()["found"])
