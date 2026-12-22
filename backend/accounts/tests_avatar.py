"""Tests for profile avatar upload."""
import base64
import json
from io import BytesIO
from unittest import mock

from django.core.files.storage import default_storage
from django.test import Client, TestCase, override_settings
from PIL import Image
from PIL.PngImagePlugin import PngImageFile

from accounts import views
from wallet.tests import make_user

# A 1x1 transparent PNG.
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_1PX).decode()


# Test-only isolated filesystem; no attacker-controlled path reaches this value.
@override_settings(MEDIA_ROOT="/tmp/zitch-test-media")  # nosec B108
class AvatarUploadTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08030000009", "pic@zitch.test")

    def post(self, path, payload):
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def test_upload_sets_avatar_and_returns_url(self):
        res, body = self.post("/api/profile/avatar/", {"access_token": self.token, "image": PNG_DATA_URL})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["success"])
        self.assertIn("/media/avatars/", body["avatar"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.avatar.startswith("avatars/"))

    def test_avatar_appears_in_wallet_balance(self):
        self.post("/api/profile/avatar/", {"access_token": self.token, "image": PNG_DATA_URL})
        res, body = self.post("/api/wallet_balance/", {"access_token": self.token})
        self.assertEqual(res.status_code, 200)
        self.assertIn("/media/avatars/", body["user_avatar"])

    def test_requires_auth(self):
        res, _ = self.post("/api/profile/avatar/", {"image": PNG_DATA_URL})
        self.assertEqual(res.status_code, 401)

    def test_rejects_empty(self):
        res, _ = self.post("/api/profile/avatar/", {"access_token": self.token, "image": ""})
        self.assertEqual(res.status_code, 400)

    def test_rejects_invalid_base64(self):
        res, _ = self.post("/api/profile/avatar/", {"access_token": self.token, "image": "not!base64!!"})
        self.assertEqual(res.status_code, 400)

    def test_rejects_base64_that_is_not_an_image(self):
        import base64

        disguised = base64.b64encode(b"<script>alert('not an image')</script>").decode()
        res, body = self.post("/api/profile/avatar/", {
            "access_token": self.token,
            "image": f"data:image/png;base64,{disguised}",
        })
        self.assertEqual(res.status_code, 400)
        self.assertEqual(body["message"], "Invalid image data")

    def upload(self, picture, **save):
        output = BytesIO()
        picture.save(output, **save)
        encoded = base64.b64encode(output.getvalue()).decode()
        return self.post("/api/profile/avatar/", {"access_token": self.token, "image": encoded})

    def test_an_icon_is_refused_before_the_picture_inside_it_is_decoded(self):
        """Opening an .ico decodes it, so the size check came after the damage:
        a 481 KB file took 650 MB, more than the whole server has."""
        with mock.patch.object(PngImageFile, "load", autospec=True, side_effect=PngImageFile.load) as decode:
            res, body = self.upload(Image.new("RGB", (64, 64)), format="ICO", sizes=[(64, 64)])
        decode.assert_not_called()
        self.assertEqual((res.status_code, body["message"]), (400, "Invalid image data"))

    def test_photos_are_decoded_one_at_a_time(self):
        """Eight ordinary uploads at once took 1.1 GB between them."""
        taking_turns, real = [], Image.open

        def opened(*args, **kwargs):
            taking_turns.append(views._PHOTO_DECODE.locked())
            return real(*args, **kwargs)

        with mock.patch("PIL.Image.open", side_effect=opened):
            res, _ = self.upload(Image.new("RGB", (64, 64)), format="PNG")
        self.assertEqual((res.status_code, taking_turns), (200, [True]))
        self.assertFalse(views._PHOTO_DECODE.locked())

    def test_the_photos_phones_send_are_shrunk_and_upright(self):
        for fmt in ("JPEG", "PNG", "WEBP"):
            with self.subTest(fmt=fmt):
                sideways = Image.new("RGB", (2048, 1024), "red")
                exif = sideways.getexif()
                exif[0x0112] = 6                       # turned a quarter when it was taken
                res, _ = self.upload(sideways, format=fmt, exif=exif)
                self.assertEqual(res.status_code, 200)
                self.user.refresh_from_db()
                with default_storage.open(self.user.avatar) as saved, Image.open(saved) as photo:
                    self.assertEqual((photo.format, photo.size), ("JPEG", (512, 1024)))
