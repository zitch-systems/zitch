"""Tier 2 from WhatsApp: one tap from the chat link to a Zitch camera page.

Tier 2 follows Wema's partner-account-upgrade-tier2 contract: the account
number, the customer's BVN and NIN (typed on the page, never stored raw) and a
live face photo, in one call. No third-party liveness vendor and no PIN on the
page; only the bank's read-back raises the tier.

The page guides an active check on the device (look straight, then turn to either side;
self-hosted model, nonce-only CSP) and falls back to the camera or the photo
picker when the model or the camera cannot run. Whatever the path, it sends
straight photos and head-turn frames, and both are checked here
(wallet/selfie.py) before the link is claimed or the bank sees anything.
A link preview never reaches the camera or the bank, Android's in-app WebView is
handed to Chrome where the camera works, and the result is sent to the chat
automatically.
"""
import base64
import hashlib
import json
import re
from unittest.mock import ANY, patch
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from wallet import face_check
from wallet import selfie_fixtures as fx
from wallet.services import get_or_create_wallet

from .liveness import VENDORED
from .models import PendingAction, WhatsAppLink
from .verification_web import (ACTION_TYPE, COMPLETE, FACE_PENDING, PIN, face_link,
                               notify_face_results)

User = get_user_model()
MSISDN = "2348011112233"
ORIGIN = "https://testserver"
CHROME_UA = ("Mozilla/5.0 (Linux; Android 14; SM-A146P) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/130.0 Mobile Safari/537.36")
WEBVIEW_UA = ("Mozilla/5.0 (Linux; Android 14; SM-A146P; wv) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Version/4.0 Chrome/130.0 Mobile Safari/537.36")
SELFIE = fx.selfie_b64()
#: Two frames of the head turn (tags 1 and 2 show the nose moved across).
TURNS = ",".join(fx.selfie_b64(tag=tag) for tag in (1, 2))
TURNED = {1: [{"yaw": 0.74}], 2: [{"yaw": 0.7}]}
BANK_TIER2 = {"success": True, "tier": "2", "name": "Ada Face"}
BANK_TIER1 = {"success": True, "tier": "1", "name": "Ada Face"}


TEST_BVN, TEST_NIN = "22222222222", "33333333333"

@override_settings(ZITCH_LINKS={"API_BASE": ORIGIN}, SECURE_SSL_REDIRECT=False,
                   RATELIMIT_ENABLE=False, BANK_ACCOUNT_PROVIDER="partnership",
                   WEMA_PARTNERSHIP_MODE="active")
class FaceLinkTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create(
            username="face-link", first_name="Ada", last_name="Face", phone="08011112233",
            email="face@example.test", email_verified=True, phone_verified=True,
            bvn_verified=True, tier=1)
        self.user.set_bvn(TEST_BVN)
        self.user.save(update_fields=["bvn_hash", "bvn_last4"])
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "1234567890"
        wallet.save()
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN,
                                    status=WhatsAppLink.ACTIVE, linked_at=timezone.now())
        self.enterContext(patch("wallet.views.tier2_face_available", return_value=True))
        self.enterContext(patch("wallet.views._wema_funding_enabled", return_value=True))
        self.enterContext(patch("wallet.views.partnership_new_business_allowed", return_value=True))
        self.enterContext(patch("wallet.views.wema_provider.holder_name_mismatch", return_value=False))
        self.upgrade = self.enterContext(patch(
            "wallet.views.wema_provider.upgrade_tier2", return_value={"success": True, "raw": {}}))
        self.bank = self.enterContext(patch(
            "wallet.views.wema_provider.get_kyc_status", return_value=BANK_TIER2))
        self.reply = self.enterContext(patch("whatsapp.router.reply"))
        self.enterContext(fx.detector(TURNED))
        self.path = urlsplit(face_link(self.user, MSISDN)).path
        self.browser = Client(enforce_csrf_checks=True)

    def tap(self, agent=CHROME_UA, path=None, client=None):
        return (client or self.browser).get(path or self.path, secure=True, HTTP_USER_AGENT=agent)

    def send(self, image=SELFIE, *, origin=ORIGIN, csrf=True, bvn=None, nin=None, turns=TURNS):
        bvn = TEST_BVN if bvn is None else bvn
        nin = TEST_NIN if nin is None else nin
        if settings.CSRF_COOKIE_NAME not in self.browser.cookies:
            self.tap()
        headers = {"HTTP_ORIGIN": origin, "HTTP_USER_AGENT": CHROME_UA}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = self.browser.cookies[settings.CSRF_COOKIE_NAME].value
        data = {"image": image, "bvn": bvn, "nin": nin}
        if turns is not None:
            data["turns"] = turns
        return self.browser.post(self.path, data, secure=True, **headers)

    def action(self):
        return PendingAction.objects.get(action_type=ACTION_TYPE)

    # --- the page --------------------------------------------------------- #
    def test_the_page_shows_who_runs_it_and_its_own_pictures_can_load(self):
        page = self.tap()
        html = page.content.decode()
        self.assertIn("in partnership with Wema Bank, licensed by the CBN, with deposits "
                      "insured by the NDIC. All data is collected in line with NDPC guidelines.", html)
        self.assertIn("whatsapp/brand/zitch-icon", html)
        self.assertIn("whatsapp/brand/wema", html)
        self.assertIn("img-src 'self' data: blob:", page["Content-Security-Policy"])
        self.assertNotRegex(html, r'\sstyle="')    # the page's rules drop inline styles

    def test_link_points_at_the_face_route_not_the_pin_page(self):
        self.assertTrue(self.path.startswith("/wa/face/"))

    def test_missing_bvn_or_nin_is_refused_before_the_bank_and_link_stays_open(self):
        for bvn, nin in (("", TEST_NIN), (TEST_BVN, ""), ("123", TEST_NIN)):
            with self.subTest(bvn=bvn, nin=nin):
                response = self.send(bvn=bvn, nin=nin)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["status"], "retry")
                self.assertIn("BVN and NIN", response.json()["message"])
        self.upgrade.assert_not_called()
        self.assertEqual(self.send().status_code, 200)

    def test_a_tap_opens_our_camera_page_without_a_pin_or_vendor(self):
        response = self.tap()
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("getUserMedia", body)
        self.assertIn('capture="user"', body)
        for gone in ("Prembly", "prembly", 'name="pin"'):
            self.assertNotIn(gone, body)
        self.assertIn('name="bvn"', body)
        self.assertIn('name="nin"', body)
        self.assertIn("camera=(self)", response["Permissions-Policy"])
        self.assertNotIn("unsafe-inline", response["Content-Security-Policy"])
        # The page asks this when the answer to its own POST was lost.
        self.assertEqual(response["X-Face-State"], "open")
        self.upgrade.assert_not_called()

    def test_link_previews_never_reach_the_camera_or_the_bank(self):
        for agent in ("facebookexternalhit/1.1", "WhatsApp/2.24.1 A", ""):
            with self.subTest(agent=agent):
                self.assertNotIn(b"getUserMedia", self.tap(agent).content)
        self.upgrade.assert_not_called()

    def test_android_in_app_browser_is_handed_to_chrome(self):
        response = self.tap(WEBVIEW_UA)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(f"intent://testserver{self.path}", body)
        self.assertIn("package=com.android.chrome", body)
        self.assertIn(f"{self.path}?stay=1", body)            # visible fallback link
        # The fallback stays in the WebView and uses the photo picker.
        stay = self.tap(WEBVIEW_UA, path=self.path + "?stay=1")
        self.assertContains(stay, "var pickerOnly = true")

    def test_expired_or_retired_link_is_refused(self):
        PendingAction.objects.filter(action_type=ACTION_TYPE).update(expires_at=timezone.now())
        self.assertEqual(self.tap().status_code, 410)
        self.assertEqual(self.send().status_code, 410)
        self.upgrade.assert_not_called()

    def test_unavailable_bank_says_so(self):
        with patch("wallet.views.tier2_face_available", return_value=False):
            self.assertContains(self.tap(), "temporarily unavailable", status_code=503)

    # --- sending the selfie ------------------------------------------------ #
    def test_live_face_check_upgrades_after_the_bank_confirms(self):
        response = self.send()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "verified")
        self.upgrade.assert_called_once_with("1234567890", bvn=TEST_BVN, nin=TEST_NIN, live_image=SELFIE, late=ANY)
        self.user.refresh_from_db()
        self.assertTrue(self.user.face_verified)
        self.assertEqual(self.user.tier, 2)
        self.assertEqual(self.action().state, COMPLETE)
        self.reply.assert_called_once()
        self.assertIn("Tier 2 verification complete", self.reply.call_args.args[1])
        # A second tap never sends the photo again.
        self.assertEqual(self.send().json()["status"], "verified")
        self.upgrade.assert_called_once()
        self.assertContains(self.tap(), "Tier 2 verification complete")
        self.assertEqual(self.tap()["X-Face-State"], "complete")

    def test_bank_acknowledgement_without_tier_two_does_not_upgrade(self):
        self.bank.return_value = BANK_TIER1
        response = self.send()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "pending")
        self.user.refresh_from_db()
        self.assertFalse(self.user.face_verified)
        self.assertEqual(self.user.tier, 1)
        self.assertEqual(self.action().state, FACE_PENDING)
        self.assertContains(self.tap(), "checking your photo", status_code=202)
        self.assertEqual(self.tap()["X-Face-State"], "pending")
        # The pending link cannot send a second photo.
        self.assertEqual(self.send().status_code, 202)
        self.upgrade.assert_called_once()
        # The chat hears once that the bank has it; the result follows later.
        self.reply.assert_called_once()
        self.assertIn("Face check received", self.reply.call_args.args[1])
        # The bank has taken from minutes to most of a day (26 Dec 2026).
        self.assertIn("up to 24 hours", self.reply.call_args.args[1])
        self.assertNotIn("few minutes", self.reply.call_args.args[1])
        self.assertNotIn("complete", self.reply.call_args.args[1].lower())

    def test_a_failed_acknowledgement_still_answers_pending(self):
        self.bank.return_value = BANK_TIER1
        self.reply.side_effect = RuntimeError("graph down")
        response = self.send()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.action().state, FACE_PENDING)

    def test_bank_refusal_lets_the_customer_retake(self):
        self.upgrade.return_value = {"success": False, "message": "Face mismatch for 1234567890"}
        response = self.send()
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["status"], "retry")
        self.assertNotIn("1234567890", response.json()["message"])     # bank text never echoed
        self.assertEqual(self.action().state, PIN)
        self.user.refresh_from_db()
        self.assertFalse(self.user.face_verified)
        self.upgrade.return_value = {"success": True, "raw": {}}
        self.assertEqual(self.send().json()["status"], "verified")

    def test_bank_timeout_is_pending_not_a_retake(self):
        self.upgrade.return_value = {"success": False, "pending": True,
                                     "message": "Bank gateway is temporarily unavailable"}
        response = self.send()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "pending")
        self.assertEqual(self.action().state, FACE_PENDING)

    def test_bank_nin_bvn_mismatch_asks_for_the_numbers_not_a_new_photo(self):
        self.upgrade.return_value = {"success": False, "message":
                                     "There is a mismatch between the NIN and BVN. "
                                     "Please reconfirm the details provided. "}
        response = self.send()
        self.assertEqual(response.status_code, 422)
        body = response.json()
        self.assertEqual((body["status"], body["field"], body["code"]),
                         ("retry", "ids", "ids_mismatch"))
        self.assertIn("photo is fine", body["message"])
        self.assertEqual(self.action().state, PIN)

    def test_unreadable_photo_never_reaches_the_bank(self):
        response = self.send(image="not base64!")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["status"], "retry")
        self.assertEqual(response.json()["field"], "face")
        self.upgrade.assert_not_called()
        self.assertEqual(self.action().state, PIN)

    def test_a_photo_the_bank_cannot_use_is_refused_with_one_instruction(self):
        response = self.send(image=fx.selfie_b64(light=0.2))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "selfie_too_dark")
        self.assertIn("brighter place", response.json()["message"])
        self.upgrade.assert_not_called()
        self.assertEqual(self.action().state, PIN)
        self.assertEqual(self.send().json()["status"], "verified")

    def test_no_head_turn_means_no_bank_call_and_the_link_stays_open(self):
        flat = ",".join(fx.selfie_b64(tag=tag) for tag in (3, 4))   # tags 3/4: face stays straight
        response = self.send(turns=flat)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "liveness_no_turn")
        self.upgrade.assert_not_called()
        self.assertEqual(self.action().state, PIN)
        self.assertEqual(self.send().json()["status"], "verified")

    def test_the_clearest_of_several_straight_photos_goes_to_the_bank(self):
        dark, clear = fx.selfie_b64(light=0.2), SELFIE
        response = self.send(image=",".join((dark, clear, dark)))
        self.assertEqual(response.status_code, 200)
        self.upgrade.assert_called_once_with("1234567890", bvn=TEST_BVN, nin=TEST_NIN, live_image=clear, late=ANY)

    def test_more_than_three_straight_photos_are_refused(self):
        response = self.send(image=",".join([SELFIE] * 4))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["field"], "face")
        self.upgrade.assert_not_called()
        self.assertEqual(self.action().state, PIN)

    def test_a_page_from_before_the_head_turn_is_asked_to_refresh(self):
        response = self.send(turns=None)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "liveness_missing")
        self.assertIn("Refresh", response.json()["message"])
        self.upgrade.assert_not_called()

    def test_a_wrong_nin_keeps_the_checked_photo(self):
        self.user.nin_verified = True
        self.user.set_nin("44444444444")
        self.user.save()
        response = self.send()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["field"], "ids")
        self.upgrade.assert_not_called()
        self.assertEqual(self.action().state, PIN)

    def test_no_face_detector_means_no_camera_page(self):
        with patch("wallet.selfie.face_checks_available", return_value=False):
            self.assertContains(self.tap(), "temporarily unavailable", status_code=503)

    def test_cross_site_or_csrf_less_posts_are_refused(self):
        self.assertEqual(self.send(origin="https://evil.example").status_code, 403)
        self.assertEqual(self.send(csrf=False).status_code, 403)
        self.upgrade.assert_not_called()

    def test_a_forwarded_link_still_needs_the_banks_face_match(self):
        """No PIN on the page: the bank matching the face to this account's
        identity is what stops someone else using a forwarded link."""
        self.upgrade.return_value = {"success": False}
        self.assertEqual(self.send().status_code, 422)
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier, 1)

    # --- active liveness on the page ---------------------------------------- #
    def test_csp_stays_nonce_based_with_only_wasm_compilation_added(self):
        response = self.tap()
        csp = response["Content-Security-Policy"]
        nonce = re.search(r"script-src 'nonce-([^']+)' 'wasm-unsafe-eval';", csp).group(1)
        self.assertIn(f"style-src 'nonce-{nonce}';", csp)
        self.assertIn("connect-src 'self';", csp)
        self.assertIn("default-src 'none';", csp)
        for loose in ("'unsafe-inline'", "'unsafe-eval'", "'strict-dynamic'", "https:", "*", "data: 'self'"):
            self.assertNotIn(loose, csp)
        body = response.content.decode()
        # Every script and stylesheet on the page carries this response's nonce.
        for tag in re.findall(r"<(?:script|link)\b[^>]*>", body, flags=re.IGNORECASE):
            if 'type="application/json"' in tag:
                continue
            self.assertIn(f'nonce="{nonce}"', tag)

    def test_liveness_assets_are_self_hosted_static_files(self):
        body = self.tap().content.decode()
        self.assertIn('src="/static/whatsapp/liveness/liveness.js"', body)
        self.assertIn('href="/static/whatsapp/liveness/liveness.css"', body)
        assets = json.loads(re.search(
            r'<script id="lv-assets" type="application/json">(.*?)</script>', body, re.S).group(1))
        self.assertEqual(assets, {
            "bundle": "/static/whatsapp/liveness/vision_bundle.js",
            "loader": "/static/whatsapp/liveness/vision_wasm_internal.js",
            "wasm": "/static/whatsapp/liveness/vision_wasm_internal.wasm",
            "model": "/static/whatsapp/liveness/face_landmarker.task",
        })
        self.assertNotIn("cdn.jsdelivr", body)
        self.assertNotIn("storage.googleapis", body)

    def test_ids_come_first_then_guided_moves_not_a_take_photo_button(self):
        body = self.tap().content.decode()
        self.assertLess(body.index('name="bvn"'), body.index('id="check"'))
        self.assertLess(body.index('name="nin"'), body.index('id="check"'))
        self.assertIn('pattern="[0-9]{11}"', body)
        for move in ('data-lv-step="frontal"', 'data-lv-step="turn"'):
            self.assertIn(move, body)
        # Nothing to press anywhere on the camera path: no "Take photo" button.
        self.assertNotIn("Take photo", body)
        self.assertNotIn('id="capture"', body)
        self.assertIn("LV.session(", body)
        self.assertIn("submit();", body)                     # automatic once the moves pass
        # 10 Dec 2026: nothing on the page talks about screen brightness, and the
        # check is one straight look and one turn to either side (no left, right
        # or smile: the server only ever measured one turn).
        self.assertNotIn("brightness", body.lower())
        self.assertNotIn("lv-bright", self._static("liveness.css"))
        self.assertIn("More light needed. Face a window or lamp with the light in front of you.", body)
        self.assertNotIn("smile", body.lower())
        # The page carries no partner-bank line (removed 10 Dec 2026).
        self.assertNotIn("CBN-licensed bank", body)
        self.assertNotIn("The face check runs on your phone", body)
        self.assertNotIn('class="trust"', body)
        self._debugged_11_dec(body)
        # The ring shows the move: an arc while looking straight and while the
        # photos are checked, chevrons on both sides for the turn (either side
        # counts), a tick when done. No badge sits over the face meanwhile.
        css = self._static("liveness.css")
        for state in ("frontal", "turn", "done", "checking"):
            self.assertIn('[data-lv-state="%s"]' % state, css)
        self.assertIn("prefers-reduced-motion", css)
        # Each move has its own colour (blue look, amber turn, green done), set
        # once per state as --lv-a/--lv-b, and the preview asks for full HD.
        for state in ("frontal", "turn", "checking", "done"):
            self.assertIn('.lv-stage[data-lv-state="%s"] { --lv-a:' % state, css)
        self.assertIn("width: { ideal: 1920 }, height: { ideal: 1080 }", body)
        self.assertIn('class="lv-side lv-side-a"', body)
        self.assertIn('class="lv-side lv-side-b"', body)
        self.assertIn("ring('checking');", body)
        self.assertIn("ring('done');", body)
        self.assertIn("setAttribute('data-lv-state', name)", self._static("liveness.js"))
        script = self._static("liveness.js")
        self.assertIn("var STEPS = ['frontal', 'turn'];", script)
        self.assertIn("sized && Math.abs(m.yaw) > TURN", script)
        self.assertNotIn("Turn your head to the left", script)
        self.assertIn("look straight, then slowly turn your head to one side", body)
        self.assertIn("navigator.wakeLock", self._static("liveness.js"))
        self.assertIn("✅ Tier 2 complete — Verification ongoing. We’ll confirm in WhatsApp shortly.", body)
        self.assertIn("window.close()", body)
        # Return to WhatsApp opens Zitch's chat: a bare wa.me/ cannot be opened.
        self.assertNotIn('href="https://wa.me/"', body)
        self.assertRegex(body, r'id="back" href="(https://wa\.me/\d{10,}|whatsapp://send)"')

    def _debugged_11_dec(self, body):
        """Defects found by the 11 Dec 2026 debugging pass, each reproduced in
        headless Chrome before it was fixed."""
        js, css = self._static("liveness.js"), self._static("liveness.css")
        # 1. A POST with no answer of ours (no network, a gateway error, a CSRF
        #    page) was shown as "Tier 2 complete". Now the page asks the link
        #    where it stands, and says "not sent" unless it was claimed.
        self.assertNotIn("We could not confirm the result here", body)
        self.assertIn("page.headers.get('X-Face-State')", body)
        self.assertIn("your face check was not sent", body)
        self.assertIn("result = { status: await linkState() };", body)
        self.assertIn("code === 400 || code === 403 || code === 413 || code === 429", body)
        # 2. A turn past ~50 degrees ended the move with no frame to send and
        #    restarted the whole check; a head that crept just past the mark
        #    could never complete it.
        self.assertIn("Math.abs(m.yaw) <= TURN_MAX && turnKept()", js)
        self.assertIn("var first = !held.steady && amount >= TURN;", js)
        self.assertIn("Too far. Turn back a little", js)
        # 3. The rotating arc made phones narrower than 390 px scroll sideways.
        self.assertIn("html, body { overflow-x: hidden; }", css)
        self.assertIn("@media (max-width: 389px)", css)
        # 4. A camera taken away mid-check left a frozen picture.
        self.assertIn("track.addEventListener('ended'", body)
        self.assertIn("The camera stopped. Starting it again", body)
        # 5. Only the newest camera start may take the camera.
        self.assertIn("if (done || mine !== starting)", body)

    def test_return_link_opens_the_business_chat(self):
        with self.settings(WHATSAPP={**(settings.WHATSAPP or {}), "BUSINESS_NUMBER": "+234 906 283 1750"}):
            body = self.tap().content.decode()
        self.assertIn('id="back" href="https://wa.me/2349062831750"', body)
        with self.settings(WHATSAPP={**(settings.WHATSAPP or {}), "BUSINESS_NUMBER": ""}):
            body = self.tap().content.decode()
        self.assertIn('id="back" href="whatsapp://send"', body)

    def test_manual_capture_and_picker_remain_as_fallbacks_and_still_take_a_turn(self):
        body = self.tap().content.decode()
        self.assertIn('capture="user"', body)               # blocked camera -> picker
        self.assertIn("function manual(", body)             # no model -> guided camera photo
        self.assertIn("withTimeout(engine,", body)
        # 2 Dec 2026: the timed capture starts by itself, gives about six seconds
        # for the turn (it was 2.7), sends itself, and never leaves the arrow on
        # the still photo. A model load that failed is tried again on "Try again".
        self.assertIn("manualCapture();\n  }", body)
        timing = dict(re.findall(r"(TURN_FRAMES|TURN_GAP|TURN_LEAD) = (\d+)", body))
        self.assertGreaterEqual(int(timing["TURN_FRAMES"]) * int(timing["TURN_GAP"]) + int(timing["TURN_LEAD"]), 6000)
        self.assertLessEqual(int(timing["TURN_FRAMES"]), face_check.MAX_TURN_FRAMES)
        capture = body[body.index("async function manualCapture"):body.index("// --- the guided moves")]
        self.assertIn("submit();", capture)
        self.assertNotIn("Use this photo", capture)
        self.assertIn("clearPrompt();  // the arrow", body)
        self.assertIn("if (engineFailed) loadEngine();", body)
        script = self._static("liveness.js")
        self.assertIn("if (loading === attempt) loading = null;", script)
        self.assertIn("assets.timeoutMs || 180000", script)
        # MediaPipe clears ModuleFactory on every start: the loader is added again
        # before each one, the bundle (top-level `let`) only ever once.
        self.assertIn("if (window.ModuleFactory) return start(vision, assets, delegate);", script)
        self.assertEqual(script.count("addScript(assets.bundle"), 1)
        # Neither fallback skips the head turn the server measures.
        self.assertIn("Now slowly turn your head to one side", body)
        self.assertIn("turns.push(videoFrame(turnSide(video.videoWidth, video.videoHeight)", body)
        self.assertIn("Now take one with your head turned to one side", body)
        self.assertIn("STALE_PHOTO_MS", body)                # a fresh camera-app photo only
        stay = self.tap(WEBVIEW_UA, path=self.path + "?stay=1").content.decode()
        self.assertIn("var pickerOnly = true", stay)
        self.assertNotIn("liveness.js", stay)                # WebView: picker only

    def test_page_posts_straight_photos_and_turn_frames_with_the_ids(self):
        """Every path posts image (1-3 straight photos) and turns (head-turn
        frames), comma-joined, with bvn and nin; the server checks them all."""
        body = self.tap().content.decode()
        self.assertIn("body.set('image', frames.map(b64).join(','));", body)
        self.assertIn("body.set('turns', turns.map(b64).join(','));", body)
        self.assertIn("result.field === 'ids'", body)        # a BVN/NIN fix keeps the photos
        self.assertEqual(self.send().status_code, 200)
        self.assertEqual(self.upgrade.call_count, 1)

    def test_frames_are_sent_unmirrored_and_only_shown_mirrored(self):
        script = self._static("liveness.js")
        self.assertIn("grab(video, video.videoWidth, video.videoHeight, FRONT_SIDE)", script)
        self.assertIn("grab(video, video.videoWidth, video.videoHeight, turnSide(video.videoWidth, video.videoHeight))", script)
        self.assertNotIn("snapshot(video, video.videoWidth, video.videoHeight, true)", script)
        self.assertIn(".lv-frame img.lv-mirror { transform: scaleX(-1); }", self._static("liveness.css"))

    @staticmethod
    def _static(name):
        from django.contrib.staticfiles import finders

        with open(finders.find("whatsapp/liveness/" + name), encoding="utf-8") as fh:
            return fh.read()


class LivenessAssetTests(SimpleTestCase):
    def test_vendored_files_are_the_pinned_ones(self):
        from django.contrib.staticfiles import finders

        total = 0
        for name, digest in VENDORED.items():
            with self.subTest(name=name):
                path = finders.find("whatsapp/liveness/" + name)
                self.assertIsNotNone(path, name)
                with open(path, "rb") as fh:
                    data = fh.read()
                self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
                # collectstatic's manifest would fail on a missing source map.
                self.assertNotIn(b"sourceMappingURL", data)
                total += len(data)
        self.assertLess(total, 14_000_000)

    def test_shared_files_are_served_as_static(self):
        from django.contrib.staticfiles import finders

        for name in ("liveness.js", "liveness.css"):
            self.assertIsNotNone(finders.find("whatsapp/liveness/" + name))


@override_settings(SECURE_SSL_REDIRECT=False)
class AppLivenessPageTests(SimpleTestCase):
    def test_page_runs_the_check_and_hands_the_frame_to_the_app(self):
        response = self.client.get("/kyc/liveness/", secure=True)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        csp = response["Content-Security-Policy"]
        nonce = re.search(r"script-src 'nonce-([^']+)' 'wasm-unsafe-eval';", csp).group(1)
        self.assertIn("connect-src 'self';", csp)
        self.assertNotIn("'unsafe-inline'", csp)
        self.assertNotIn("'unsafe-eval'", csp)
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertIn("camera=(self)", response["Permissions-Policy"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn(f'<script nonce="{nonce}" src="/static/whatsapp/liveness/liveness.js"></script>', body)
        self.assertIn("ReactNativeWebView.postMessage", body)
        self.assertIn("type: 'capture'", body)
        self.assertIn("frames: frames, turns: turns", body)  # checked by our server via the app
        self.assertIn("type: 'unavailable'", body)
        for move in ('data-lv-step="frontal"', 'data-lv-step="turn"'):
            self.assertIn(move, body)
        # Nothing identifying and nothing submitted from here.
        for absent in ('name="bvn"', "csrfmiddlewaretoken", "<form", "fetch("):
            self.assertNotIn(absent, body)

    def test_a_lost_camera_hands_over_to_the_apps_own_camera(self):
        body = self.client.get("/kyc/liveness/", secure=True).content.decode()
        self.assertIn("track.addEventListener('ended'", body)
        self.assertIn("unavailable('camera')", body)

    def test_only_get(self):
        self.assertEqual(self.client.post("/kyc/liveness/", secure=True).status_code, 405)


@override_settings(ZITCH_LINKS={"API_BASE": ORIGIN}, SECURE_SSL_REDIRECT=False,
                   RATELIMIT_ENABLE=False, BANK_ACCOUNT_PROVIDER="partnership",
                   WEMA_PARTNERSHIP_MODE="active")
class FaceResultNotificationTests(TestCase):
    """A photo the bank was still checking is finished by the worker with a
    read-back only (the photo is never sent again), and the customer is told
    the result in the chat once, unprompted."""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create(
            username="face-result", first_name="Ada", last_name="Face", phone="08011112244",
            email="result@example.test", email_verified=True, phone_verified=True,
            bvn_verified=True, tier=1)
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "1234567891"
        wallet.save()
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN,
                                    status=WhatsAppLink.ACTIVE, linked_at=timezone.now())
        self.enterContext(patch("wallet.views.wema_provider.holder_name_mismatch", return_value=False))
        self.upgrade = self.enterContext(patch("wallet.views.wema_provider.upgrade_tier2"))
        self.bank = self.enterContext(patch(
            "wallet.views.wema_provider.get_kyc_status", return_value=BANK_TIER1))
        face_link(self.user, MSISDN)
        self.pa = PendingAction.objects.get(action_type=ACTION_TYPE)
        PendingAction.objects.filter(pk=self.pa.pk).update(state=FACE_PENDING)
        from wallet.views import _tier2_pending

        _tier2_pending(self.user, "", "")          # what a 202 from the bank leaves behind

    def _sweep(self):
        with patch("whatsapp.router.reply") as reply:
            count = notify_face_results()
        return count, reply

    def test_a_passed_check_is_announced_once(self):
        self.bank.return_value = BANK_TIER2
        count, reply = self._sweep()
        self.assertEqual(count, 1)
        self.assertIn("Tier 2 verification complete", reply.call_args.args[1])
        self.user.refresh_from_db()
        self.assertTrue(self.user.face_verified)
        self.assertEqual(self.user.tier, 2)
        count, reply = self._sweep()
        self.assertEqual(count, 0)
        reply.assert_not_called()
        self.upgrade.assert_not_called()

    def test_a_still_pending_check_sends_nothing(self):
        count, reply = self._sweep()
        self.assertEqual(count, 0)
        reply.assert_not_called()
        self.upgrade.assert_not_called()

    def test_a_refused_check_says_so(self):
        self.bank.return_value = {"success": True, "tier": "2", "name": "Someone Else"}
        with patch("wallet.views.wema_provider.holder_name_mismatch", return_value=True):
            count, reply = self._sweep()
        self.assertEqual(count, 1)
        self.assertIn("wasn't confirmed", reply.call_args.args[1])
        self.user.refresh_from_db()
        self.assertFalse(self.user.face_verified)

    def test_the_chat_prompt_asks_for_bvn_nin_and_no_reply(self):
        from . import router

        with patch("whatsapp.router.send_cta_url", return_value={"success": True}) as send, \
             patch("wallet.views.tier2_face_available", return_value=True):
            router._send_web_verification(self.user, MSISDN, 2)
        body = send.call_args.args[1]
        for gone in ("Prembly", "reply *8*", "on-screen moves"):
            self.assertNotIn(gone, body)
        self.assertIn("enter your BVN and NIN", body)
        self.assertIn("message you here with the result", body)
