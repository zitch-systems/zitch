"""The receipts carry the Zitch logo, the 3D Z coil, in white on the teal header.

Not a flat silhouette: the coil's own shading is kept, mapped into a light
range, so the twist still reads as the logo. One asset serves the WhatsApp
receipt, the statement and (as inlined data) the app's receipt PDF.
"""
import io
import os
from unittest.mock import patch

from django.test import SimpleTestCase
from PIL import Image

from whatsapp import receipt


def _visible(img, floor=250):
    """The RGB of every pixel the coil fully covers."""
    rgba = img.convert("RGBA")
    return [p[:3] for p in rgba.get_flattened_data() if p[3] >= floor]


class CoilAssetTests(SimpleTestCase):
    def test_the_coil_is_committed_trimmed_and_small(self):
        self.assertTrue(os.path.exists(receipt._COIL_PATH))
        self.assertLess(os.path.getsize(receipt._COIL_PATH), 200 * 1024)
        coil = Image.open(receipt._COIL_PATH).convert("RGBA")
        # Trimmed to its edges, so a height asked for is the coil's height.
        self.assertEqual(coil.getchannel("A").getbbox(), (0, 0, coil.width, coil.height))

    def test_the_old_flat_mark_is_gone(self):
        self.assertFalse(hasattr(receipt, "_MARK_PATH"))
        self.assertFalse(os.path.exists(os.path.join(receipt._ASSETS, "zitch-mark.png")))


class WhiteCoilTests(SimpleTestCase):
    def setUp(self):
        receipt._white_coil.cache_clear()
        self.addCleanup(receipt._white_coil.cache_clear)

    def test_white_keeps_the_coils_shape(self):
        coil = Image.open(receipt._COIL_PATH).convert("RGBA")
        white = receipt._white_coil()
        self.assertEqual(white.size, coil.size)
        self.assertEqual(white.getchannel("A").tobytes(), coil.getchannel("A").tobytes())

    def test_white_is_neutral_and_light_but_not_flat(self):
        greys = _visible(receipt._white_coil())
        self.assertTrue(greys)
        self.assertTrue(all(r == g == b for r, g, b in greys))
        levels = [r for r, _g, _b in greys]
        # The approved mapping: luminance into 200..255.
        self.assertGreaterEqual(min(levels), 200)
        self.assertLessEqual(max(levels), 255)
        # ...and the twist still shows: the inner face is visibly darker than
        # the lit band, where a silhouette would be one flat white.
        self.assertGreaterEqual(max(levels) - min(levels), 30)

    def test_load_scales_to_the_height_asked_for(self):
        coil = receipt._load_coil(130)
        self.assertEqual(coil.height, 130)
        source = receipt._white_coil()
        self.assertAlmostEqual(coil.width / coil.height, source.width / source.height, places=2)

    def test_a_missing_asset_still_draws_a_receipt(self):
        with patch.object(receipt, "_COIL_PATH", "/nonexistent/zitch-coil.png"):
            receipt._white_coil.cache_clear()
            self.assertIsNone(receipt._load_coil(100))
            jpeg = receipt._draw_receipt("Airtime receipt", [("Amount", "₦500.00")], "R1")
            pdf = receipt.render_statement_pdf([], balance="₦0.00", generated="now")
        self.assertTrue(jpeg.startswith(b"\xff\xd8"))
        self.assertTrue(pdf.startswith(b"%PDF"))


class LogoAssetTests(SimpleTestCase):
    """The full logo: white coil, "Zitch", and "Banking on WhatsApp" as a sent message."""

    def setUp(self):
        receipt._logo.cache_clear()
        self.addCleanup(receipt._logo.cache_clear)

    def test_the_logo_is_committed_see_through_and_small(self):
        self.assertLess(os.path.getsize(receipt._LOGO_PATH), 200 * 1024)
        logo = Image.open(receipt._LOGO_PATH).convert("RGBA")
        self.assertAlmostEqual(logo.width / logo.height, 512 / 149, places=2)
        self.assertEqual(logo.getpixel((logo.width // 2, 1))[3], 0)

    def test_load_scales_to_the_height_asked_for(self):
        logo = receipt._load_logo(110)
        self.assertEqual(logo.size, (378, 110))

    def test_a_missing_logo_still_draws_a_receipt(self):
        with patch.object(receipt, "_LOGO_PATH", "/nonexistent/logo.png"):
            receipt._logo.cache_clear()
            self.assertIsNone(receipt._load_logo(100))
            jpeg = receipt._draw_receipt("Airtime receipt", [("Amount", "₦500.00")], "R1")
            pdf = receipt.render_statement_pdf([], balance="₦0.00", generated="now")
        self.assertTrue(jpeg.startswith(b"\xff\xd8"))
        self.assertTrue(pdf.startswith(b"%PDF"))


class ReceiptHeaderTests(SimpleTestCase):
    """The logo sits straight on the teal band, clear of the ticket."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        jpeg = receipt._draw_receipt("Transfer receipt", [("Amount", "₦25,000.00"),
                                                          ("Reference", "ZTC-1")], "ZTC-1")
        cls.img = Image.open(io.BytesIO(jpeg)).convert("RGB")
        cls.logo = receipt._load_logo(receipt._px(80))
        cls.at = (receipt._px(34 + 44), receipt._px(64) - cls.logo.height // 2)

    def test_rendered_header_uses_the_approved_artwork(self):
        # Compare opaque interior samples after JPEG compression.
        checked = 0
        for y in range(3, self.logo.height - 3, 7):
            for x in range(3, self.logo.width - 3, 7):
                rgb = self.logo.getpixel((x, y))
                if rgb[3] == 255 and self.logo.crop((x-2, y-2, x+3, y+3)).getchannel("A").getextrema()[0] == 255:
                    actual = self.img.getpixel((self.at[0]+x, self.at[1]+y))
                    self.assertLess(max(abs(a-b) for a,b in zip(actual,rgb)), 45)
                    checked += 1
        self.assertGreater(checked, 20)

    def test_the_logo_ends_above_the_ticket(self):
        self.assertLessEqual(self.at[1] + self.logo.height, receipt._px(126 - 16))
