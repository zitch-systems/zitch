"""The hosted scanner page.

WhatsApp cannot open a camera from a message, but it can open a URL — and a page
can open a camera. These cover the seam that creates: a link that is single-use and
short-lived, a decoder that stays on the SERVER so a page nobody can trust never
gets to assert an account number, and a handoff that raises exactly one confirm card.
"""
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from utility.test_qr import emv
from wallet.services import get_or_create_wallet

from . import router
from .models import ScanSession, WhatsAppLink
from .scan_views import new_scan_session, scan_url
from .tests import make_user

MSISDN = "2348011115555"


def _linked():
    user, _ = make_user(phone="08010000031", email="scan@zitch.test")
    WhatsAppLink.objects.create(user=user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
    get_or_create_wallet(user)
    return user


def _frame_bytes(payload):
    import io

    import qrcode
    buf = io.BytesIO()
    qrcode.make(payload).convert("L").save(buf, format="PNG")
    return buf.getvalue()


class ScannerLinkTests(TestCase):
    def setUp(self):
        self.user = _linked()

    def test_starting_a_scan_sends_a_button_that_opens_the_camera(self):
        with patch.object(router, "send_cta_url",
                          return_value={"success": True}) as cta:
            router._start_qr_scan(self.user, MSISDN)
        cta.assert_called_once()
        self.assertIn("/scan/", cta.call_args.args[2])
        self.assertIn("camera", cta.call_args.kwargs["cta"].lower())

    def test_a_new_scan_retires_the_previous_link(self):
        # A stale link left in the chat must not still work after they start again.
        first = new_scan_session(self.user, MSISDN)
        new_scan_session(self.user, MSISDN)
        first.refresh_from_db()
        self.assertFalse(first.usable)

    def test_the_link_may_be_sent_as_text_when_the_button_is_refused(self):
        # Unlike the face link, this URL carries no secret and no identity — only a
        # single-use session id — so a plain link is a safe fallback.
        with patch.object(router, "send_cta_url", return_value={"success": False}), \
             patch.object(router, "reply") as rep:
            router._start_qr_scan(self.user, MSISDN)
        self.assertIn("/scan/", str(rep.call_args.args[1]))


class ScannerPageTests(TestCase):
    def setUp(self):
        self.user = _linked()
        self.session = new_scan_session(self.user, MSISDN)

    def test_the_page_renders_for_a_live_link(self):
        res = self.client.get(f"/scan/{self.session.token}")
        self.assertEqual(res.status_code, 200)
        body = res.content.decode()
        self.assertIn("getUserMedia", body)
        # The native-camera fallback must always be present: WhatsApp's iOS browser
        # does not reliably allow a live preview.
        self.assertIn('capture="environment"', body)

    def test_the_page_never_hands_its_own_address_on(self):
        # The address IS the link. The browser sent it as Referer with the favicon
        # request, and the access log prints that.
        page = self.client.get(f"/scan/{new_scan_session(self.user, MSISDN).token}")
        self.assertEqual(page["Referrer-Policy"], "no-referrer")
        self.assertIn("no-store", page["Cache-Control"])

    def test_the_page_sets_its_token_before_the_scanner_reads_it(self):
        # It was set after: every frame went to /scan/undefined/frame, so a good
        # link told every customer it had expired.
        body = self.client.get(f"/scan/{self.session.token}").content.decode()
        self.assertLess(body.index(f'window.__TOKEN__ = "{self.session.token}"'),
                        body.index("var token = window.__TOKEN__"))

    def test_a_large_photo_is_made_smaller_before_it_is_sent(self):
        # The server refuses anything over 3 MB, which many phone photos are.
        body = self.client.get(f"/scan/{self.session.token}").content.decode()
        self.assertIn("shrink(file).then(send)", body)

    def test_the_page_ships_no_decoder(self):
        # Decoding stays server-side, so a client cannot lie about what it read.
        body = self.client.get(f"/scan/{self.session.token}").content.decode().lower()
        for lib in ("jsqr", "barcodedetector", "zxing"):
            self.assertNotIn(lib, body)

    def test_an_expired_link_says_how_to_get_a_new_one(self):
        self.session.expires_at = timezone.now() - timedelta(seconds=1)
        self.session.save(update_fields=["expires_at"])
        res = self.client.get(f"/scan/{self.session.token}")
        self.assertEqual(res.status_code, 410)
        body = res.content.decode()
        # The word, not a menu number: the number moved once, and the page then
        # sent customers to "My saved people".
        self.assertIn("send <b>scan</b>", body)
        self.assertNotRegex(body, r"[Rr]eply <b>\d")

    def test_an_unknown_token_is_not_an_oracle(self):
        self.assertEqual(self.client.get("/scan/nope").status_code, 410)


class FrameDecodingTests(TestCase):
    def setUp(self):
        self.user = _linked()
        self.session = new_scan_session(self.user, MSISDN)

    def _post(self, data, token=None):
        return self.client.post(f"/scan/{token or self.session.token}/frame",
                                data=data, content_type="image/jpeg")

    def test_a_frame_with_no_code_says_keep_looking(self):
        res = self._post(b"not-an-image")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["found"])

    def test_a_payment_code_reaches_the_chat(self):
        with patch("whatsapp.router.handle_scanned_qr") as handoff:
            res = self._post(_frame_bytes(emv()))
        self.assertTrue(res.json()["found"])
        handoff.assert_called_once()
        self.assertEqual(handoff.call_args.args[0], MSISDN)
        self.assertEqual(handoff.call_args.args[1]["account"], "0123456789")

    def test_one_link_raises_exactly_one_confirm_card(self):
        # The page fires frames continuously; a second success must not produce a
        # second confirm card for the same scan.
        frame = _frame_bytes(emv())
        with patch("whatsapp.router.handle_scanned_qr") as handoff:
            self._post(frame)
            second = self._post(frame)
        self.assertEqual(handoff.call_count, 1)
        self.assertIn("Already scanned", second.json()["message"])

    def test_a_non_payment_code_does_not_touch_the_chat(self):
        import io

        import qrcode
        buf = io.BytesIO()
        qrcode.make("WIFI:S:Net;T:WPA;P:pw;;").convert("L").save(buf, format="PNG")
        with patch("whatsapp.router.handle_scanned_qr") as handoff:
            res = self._post(buf.getvalue())
        handoff.assert_not_called()
        self.assertFalse(res.json()["payable"])
        self.assertTrue(self.session.usable)

    def test_an_expired_link_cannot_post_frames(self):
        self.session.expires_at = timezone.now() - timedelta(seconds=1)
        self.session.save(update_fields=["expires_at"])
        with patch("whatsapp.router.handle_scanned_qr") as handoff:
            res = self._post(_frame_bytes(emv()))
        self.assertEqual(res.status_code, 410)
        handoff.assert_not_called()

    def test_an_oversized_upload_is_refused_before_decoding(self):
        res = self._post(b"x" * (3 * 1024 * 1024 + 1))
        self.assertEqual(res.status_code, 413)

    def test_one_link_has_one_picture_read_at_a_time(self):
        # The page waits for each answer. A script need not: eight frames sent together
        # took all eight of the service's threads.
        calls = []

        def reading(data, **limits):
            calls.append(data)
            if len(calls) == 1:
                second = self._post(b"second")
                self.assertEqual((second.status_code, second.json()), (200, {"found": False}))
                raise RuntimeError("reader crashed")
            return None

        with patch("whatsapp.scan_views.decode_image", side_effect=reading):
            with self.assertRaises(RuntimeError):
                self._post(b"first")
            self.assertEqual(calls, [b"first"])
            self.assertEqual(self._post(b"third").json(), {"found": False})
        self.assertEqual(calls, [b"first", b"third"])       # and the link is free again

    def test_get_is_refused(self):
        self.assertEqual(
            self.client.get(f"/scan/{self.session.token}/frame").status_code, 405)

    def test_a_chat_handoff_failure_still_answers_the_page(self):
        # The customer is standing there holding a camera; a broken chat send must
        # not leave the page spinning forever.
        with patch("whatsapp.router.handle_scanned_qr", side_effect=RuntimeError("wa")):
            res = self._post(_frame_bytes(emv()))
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["found"])
        self.assertIn("couldn't reach your chat", res.json()["message"])
