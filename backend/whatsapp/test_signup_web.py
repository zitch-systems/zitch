"""The sign-up link: after the password in WhatsApp, one web page for BVN, NIN,
face check, address and PIN (whatsapp/signup_web.py).

What these hold to:

* OFF by default, and with the flag off sign-up is exactly the form it was;
* the link only exists for an account with no PIN, for 30 minutes, for the
  first browser that acts on it, and never for a link preview;
* the page calls the app's own services, the bank decides the identity, and no
  raw BVN, NIN or PIN is kept on the link;
* the PIN is the last thing it does: it closes the link and welcomes the
  customer in the chat.
"""
import json
import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import JsonResponse
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from wallet import selfie_fixtures as fx
from wallet.models import WemaProvisioningAttempt
from wallet.services import get_or_create_wallet

from . import flows, signup_web
from .flows import sign_onboarding_token
from .models import ConversationState, PendingAction, WaOnboarding, WhatsAppLink
from .signup_web import ACTION_TYPE, DONE, OPEN, RETIRED
from .test_flow_e2e import FlowContractMixin
from .test_release2 import DETAILS, GOOD_PW, NEW_MSISDN, _exchange, _signup_ob
from .test_release4 import PHONE, SIGNUP_ON

User = get_user_model()
MSISDN = "2348011112233"
ORIGIN = "https://testserver"
CHROME_UA = ("Mozilla/5.0 (Linux; Android 14; SM-A146P) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/130.0 Mobile Safari/537.36")
WEBVIEW_UA = ("Mozilla/5.0 (Linux; Android 14; SM-A146P; wv) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Version/4.0 Chrome/130.0 Mobile Safari/537.36")
PREVIEW_UA = "WhatsApp/2.23.20.0"
SELFIE = fx.selfie_b64()
TURNS = ",".join(fx.selfie_b64(tag=tag) for tag in (1, 2))
TURNED = {1: [{"yaw": 0.74}], 2: [{"yaw": 0.7}]}
BVN, NIN, GOOD_PIN = "22345678901", "71234567890", "482915"
LINK_ON = {**SIGNUP_ON, "SIGNUP_LINK": True}
ADDRESS = {"house": "12", "street": "Allen Avenue", "state": "Lagos", "lga": "Ikeja"}


def _ok(**body):
    return JsonResponse(body, status=200)


class FlagTests(SimpleTestCase):

    @override_settings(WHATSAPP_FLOW={"FLOW_ID": "1", "SIGNUP_BVN_FORM": True})
    def test_off_by_default(self):
        self.assertFalse(flows.signup_link_live())

    @override_settings(WHATSAPP_FLOW={"SIGNUP_LINK": True})
    def test_it_needs_the_sign_up_that_opens_the_account_at_the_password(self):
        self.assertFalse(flows.signup_link_live())

    @override_settings(WHATSAPP_FLOW=LINK_ON)
    def test_on(self):
        self.assertTrue(flows.signup_link_live())

    def test_the_settings_module_reads_the_flag_from_its_env_var(self):
        import inspect

        import zitch_api.settings as module

        self.assertIn('"SIGNUP_LINK": os.environ.get("WHATSAPP_FLOW_SIGNUP_LINK", "")',
                      inspect.getsource(module))


@override_settings(ZITCH_LINKS={"API_BASE": ORIGIN}, SECURE_SSL_REDIRECT=False,
                   RATELIMIT_ENABLE=False, BANK_ACCOUNT_PROVIDER="partnership",
                   WEMA_PARTNERSHIP_MODE="active", WHATSAPP_FLOW=LINK_ON)
class _LinkBase(TestCase):

    def setUp(self):
        cache.clear()
        self.user = User.objects.create(
            username="signup-link", first_name="ngozi", last_name="Ade", phone="08011112233",
            email="ngozi@example.test", email_verified=True, phone_verified=True, tier=1,
            onboarded_via_whatsapp=True)
        self.user.set_password(GOOD_PW)
        self.user.save()
        self.wallet = get_or_create_wallet(self.user)
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN,
                                    status=WhatsAppLink.ACTIVE, linked_at=timezone.now())
        self.cta = self.enterContext(patch("whatsapp.providers.send_cta_url",
                                           return_value={"success": True}))
        self.reply = self.enterContext(patch("whatsapp.router.reply"))
        self.enterContext(patch("whatsapp.release4._bank_ready", return_value=True))
        self.enterContext(patch("whatsapp.router._face_step_available", return_value=True))
        self.enterContext(patch("wallet.views.tier2_face_available", return_value=True))
        self.enterContext(fx.detector(TURNED))
        self.start_bvn = self.enterContext(patch(
            "wallet.views.start_wema_identity",
            side_effect=lambda user, bvn="": self._bank_sends_code()))
        self.code = self.enterContext(patch(
            "wallet.views.complete_wema_provisioning", side_effect=self._bank_takes_code))
        self.upgrade = self.enterContext(patch(
            "wallet.views.upgrade_wema_identity",
            return_value=_ok(success=True, sent=True, tier2_state="pending", tier=1)))
        self.tier3 = self.enterContext(patch(
            "accounts.views.send_tier3_address", return_value=(True, "pending", "")))
        self.welcome = self.enterContext(patch("whatsapp.release4.send_signup_welcome"))
        self.path = urlsplit(signup_web.start(self.user, MSISDN)).path
        self.browser = Client(enforce_csrf_checks=True)

    # --- the bank, stood in for ---------------------------------------------- #
    def _bank_sends_code(self):
        WemaProvisioningAttempt.objects.update_or_create(
            user=self.user, tracking_id="T-1", defaults={
                "identity_type": "bvn", "identity_hash": "h" * 64, "identity_last4": BVN[-4:],
                "expires_at": timezone.now() + timedelta(minutes=10)})
        return _ok(success=True, otp_required=True, tracking_id="T-1",
                   otp_destination="0803***4471")

    def _bank_takes_code(self, user, code, tracking):
        if code != "123456":
            return {"success": False, "message": "That code is not correct."}, 422
        User.objects.filter(pk=user.pk).update(bvn_verified=True)
        return {"success": True}, 200

    def verified(self, account=True):
        """Step 1 already done: BVN verified, and (usually) the account number issued."""
        User.objects.filter(pk=self.user.pk).update(bvn_verified=True)
        if account:
            self.wallet.account_number = "0123456789"
            self.wallet.save()
        pa = self.action()
        pa.payload["bvn_sealed"] = signup_web._sealed(BVN)
        pa.save(update_fields=["payload"])

    # --- the browser ----------------------------------------------------------- #
    def tap(self, agent=CHROME_UA, path=None, client=None):
        return (client or self.browser).get(path or self.path, secure=True, HTTP_USER_AGENT=agent)

    def post(self, action, client=None, origin=ORIGIN, csrf=True, **fields):
        client = client or self.browser
        if settings.CSRF_COOKIE_NAME not in client.cookies:
            self.tap(client=client)
        headers = {"HTTP_ORIGIN": origin, "HTTP_USER_AGENT": CHROME_UA}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = client.cookies[settings.CSRF_COOKIE_NAME].value
        return client.post(self.path, {"action": action, **fields}, secure=True, **headers)

    def action(self, **filters):
        return PendingAction.objects.filter(action_type=ACTION_TYPE, **filters).latest("created")

    def state(self, response):
        match = re.search(r'<script id="st" type="application/json">(.*?)</script>',
                          response.content.decode(), re.S)
        return json.loads(match.group(1))

    def face(self, **fields):
        return self.post("face", **{"nin": NIN, "image": SELFIE, "turns": TURNS, **fields})


class LinkTests(_LinkBase):

    def test_the_link_is_short_lasts_thirty_minutes_and_is_bound_to_the_account(self):
        pa = self.action()
        self.assertRegex(self.path, r"^/s/[2-9a-zA-Z]{10}$")
        self.assertEqual(pa.state, OPEN)
        self.assertEqual(pa.user_id, self.user.pk)
        left = (pa.expires_at - timezone.now()).total_seconds()
        self.assertTrue(29 * 60 < left <= 30 * 60)
        self.assertNotIn("browser", pa.payload)

    def test_a_new_link_retires_the_old_one_and_carries_what_it_had_reached(self):
        first = self.action()
        first.payload.update({"bvn_sealed": signup_web._sealed(BVN), "t2": "pending"})
        first.save(update_fields=["payload"])
        second = urlsplit(signup_web.start(self.user, MSISDN)).path
        first.refresh_from_db()
        self.assertEqual(first.state, RETIRED)
        self.assertNotIn("bvn_sealed", first.payload)
        self.assertEqual(self.tap().status_code, 410)
        self.assertEqual(self.tap(path=second).status_code, 200)
        self.assertEqual(self.action(state=OPEN).payload["t2"], "pending")

    def test_a_new_link_does_not_carry_a_request_still_on_its_way_or_the_banks_face_page(self):
        first = self.action()
        first.payload.update({"t2": "sending", "face_session": "s" * 40})
        first.save(update_fields=["payload"])
        signup_web.start(self.user, MSISDN)
        payload = self.action(state=OPEN).payload
        self.assertNotIn("t2", payload)
        self.assertNotIn("face_session", payload)

    def test_an_account_with_a_pin_gets_no_link(self):
        self.user.set_transaction_pin(GOOD_PIN)
        self.user.save()
        with self.assertRaises(ValueError):
            signup_web.start(self.user, MSISDN)
        self.assertEqual(self.tap().status_code, 410)       # and the old one is closed

    def test_a_number_that_is_not_this_accounts_chat_gets_no_link(self):
        with self.assertRaises(ValueError):
            signup_web.start(self.user, "2348099990000")

    def test_changing_the_password_closes_the_link(self):
        self.user.set_password("Another-Pass-9")
        self.user.save()
        self.assertEqual(self.tap().status_code, 410)

    def test_an_expired_or_unknown_link_says_closed_and_shows_nothing(self):
        PendingAction.objects.filter(action_type=ACTION_TYPE).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        for path in (self.path, "/s/abcdefghjk", "/s/x"):
            page = self.tap(path=path)
            self.assertEqual(page.status_code, 410)
            html = page.content.decode()
            self.assertIn("This link is closed", html)
            self.assertNotIn("ngozi", html.lower())
            self.assertNotIn('id="st"', html)

    def test_the_page_is_locked_down_and_holds_nothing_personal_before_a_tap(self):
        page = self.tap()
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        csp = page["Content-Security-Policy"]
        nonce = re.search(r"style-src 'nonce-([^']+)'", csp).group(1)
        self.assertIn("default-src 'none'", csp)
        self.assertIn("font-src 'self'", csp)
        self.assertIn("img-src 'self' data: blob:", csp)
        self.assertNotIn("unsafe-inline", csp)
        # Nonce-only styles: one inline style attribute would be silently dropped.
        self.assertNotRegex(html, r'\sstyle="')
        # Every script block that runs carries this response's nonce.
        blocks = [tag for tag in html.lower().split("<script")[1:]
                  if "application/json" not in tag.split(">", 1)[0]]
        self.assertTrue(blocks)
        for tag in blocks:
            self.assertIn(f'nonce="{nonce.lower()}"', tag.split(">", 1)[0])
        self.assertEqual(page["Cache-Control"], "no-store, private, max-age=0")
        self.assertEqual(page["Referrer-Policy"], "no-referrer")
        self.assertEqual(page["X-Frame-Options"], "DENY")
        state = self.state(page)
        self.assertEqual((state["stage"], state["bvn"], state["t2"], state["held"]),
                         ("identity", "form", "locked", False))
        self.assertNotIn("address", state)
        self.assertNotIn(self.user.phone, html)
        self.assertIn("Verify your identity", html)
        self.assertIn('inputmode="numeric"', html)

    def test_a_link_preview_never_reaches_the_page(self):
        page = self.tap(agent=PREVIEW_UA)
        self.assertIn("This link is closed", page.content.decode())
        self.assertNotIn('id="st"', page.content.decode())
        self.assertNotIn("browser", self.action().payload)

    def test_whatsapps_android_browser_is_handed_to_chrome(self):
        page = self.tap(agent=WEBVIEW_UA)
        self.assertIn("intent://testserver" + self.path, page.content.decode())
        self.assertNotIn("browser", self.action().payload)      # opening binds nothing
        stay = self.browser.get(self.path + "?stay=1", secure=True, HTTP_USER_AGENT=WEBVIEW_UA)
        self.assertIn("Verify your identity", stay.content.decode())

    def test_a_post_needs_this_origin_and_a_csrf_token(self):
        self.assertEqual(self.post("status", origin="https://evil.example").status_code, 403)
        self.assertEqual(self.post("status", csrf=False).status_code, 403)
        self.assertNotIn("browser", self.action().payload)
        self.assertEqual(self.post("nonsense").status_code, 400)
        self.assertEqual(self.post("status", extra="1").status_code, 400)

    def test_the_first_browser_to_act_holds_the_link(self):
        # Opening the page hands out the cookie and keeps nothing; the first
        # step is what gives the link to that browser.
        cookie = self.tap().cookies[f"__Secure-zs_{self.action().pk}"]
        self.assertTrue(cookie["httponly"] and cookie["secure"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertNotIn("browser", self.action().payload)
        self.assertNotIn(cookie.key, self.tap().cookies)          # one cookie per browser
        first = self.post("status")
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()["state"]["held"])
        self.assertNotIn(cookie.value, json.dumps(self.action().payload))   # only its hash
        other = Client(enforce_csrf_checks=True)
        page = self.tap(client=other)
        self.assertEqual(page.status_code, 403)
        self.assertIn("another browser", page.content.decode())
        refused = self.post("status", client=other)
        self.assertEqual((refused.status_code, refused.json()["status"]), (403, "closed"))
        self.assertEqual(self.tap().status_code, 200)             # the holder still has it

    def test_a_first_step_whose_answer_was_lost_leaves_the_browser_its_link(self):
        name = f"__Secure-zs_{self.action().pk}"
        proof = self.tap().cookies[name].value
        # The step reaches the server; its answer never reaches the phone.
        lost = Client(enforce_csrf_checks=True)
        lost.cookies[name] = proof
        self.assertEqual(self.post("status", client=lost).status_code, 200)
        self.assertIn("browser", self.action().payload)
        self.assertEqual(self.tap().status_code, 200)
        self.assertTrue(self.post("status").json()["state"]["held"])

    def test_a_browser_that_keeps_no_cookie_from_the_page_is_given_one_at_its_first_step(self):
        bare = Client(enforce_csrf_checks=True)
        self.tap(client=bare)
        del bare.cookies[f"__Secure-zs_{self.action().pk}"]
        first = self.post("status", client=bare)
        self.assertIn(f"__Secure-zs_{self.action().pk}", first.cookies)
        self.assertTrue(self.post("status", client=bare).json()["state"]["held"])

    def test_switching_the_feature_off_closes_links_already_sent(self):
        self.assertEqual(self.tap().status_code, 200)
        with override_settings(WHATSAPP_FLOW=SIGNUP_ON):
            self.assertEqual(self.tap().status_code, 410)
            self.assertEqual(self.post("status").status_code, 410)

    def test_one_request_never_undoes_what_another_did_meanwhile(self):
        mine = signup_web._track(self.action())
        other = signup_web._track(self.action())
        self.assertTrue(signup_web._spend(other, "codes"))
        other.payload["t2"] = "sending"
        signup_web._save(other)
        mine.payload["sent_to"] = "0803***4471"
        signup_web._save(mine)
        payload = self.action().payload
        self.assertEqual((payload["codes"], payload["t2"], payload["sent_to"]),
                         (1, "sending", "0803***4471"))
        self.assertEqual(mine.payload, payload)

    def test_the_one_time_notice_waits_for_the_browser_that_holds_the_link(self):
        pa = self.action()
        pa.payload["face_ended"] = True
        pa.save(update_fields=["payload"])
        self.assertNotIn("notice", self.state(self.tap()))
        self.assertIn("notice", self.post("status").json()["state"])

    def test_an_encrypted_bvn_does_not_outlive_a_link_nobody_came_back_to(self):
        old = self.action()
        old.payload["bvn_sealed"] = signup_web._sealed(BVN)
        old.state, old.expires_at = RETIRED, timezone.now() - timedelta(days=2)
        old.created = timezone.now() - timedelta(days=2)
        old.save()
        signup_web.start(self.user, MSISDN)
        old.refresh_from_db()
        self.assertNotIn("bvn_sealed", old.payload)


class BvnTests(_LinkBase):

    def test_a_bvn_that_is_not_eleven_digits_never_reaches_the_bank(self):
        for bvn in ("", "123", "2234567890a"):
            answer = self.post("bvn_start", bvn=bvn, via="sms")
            self.assertEqual((answer.status_code, answer.json()["field"]), (400, "bvn"))
        self.start_bvn.assert_not_called()

    def test_the_sms_code_path_verifies_the_bvn(self):
        sent = self.post("bvn_start", bvn=BVN, via="sms").json()
        self.assertTrue(sent["ok"])
        self.assertEqual((sent["state"]["bvn"], sent["state"]["sent_to"]), ("code", "0803***4471"))
        self.start_bvn.assert_called_once_with(self.user, bvn=BVN)
        payload = self.action().payload
        self.assertEqual(payload["tracking"], "T-1")
        self.assertNotIn(BVN, json.dumps(payload))               # kept encrypted only
        self.assertEqual(signup_web._unsealed(self.action()), BVN)

        wrong = self.post("bvn_code", code="000000")
        self.assertEqual((wrong.status_code, wrong.json()["field"]), (422, "code"))
        self.assertEqual(wrong.json()["state"]["bvn"], "code")

        done = self.post("bvn_code", code="123456").json()
        self.assertTrue(done["ok"])
        self.assertEqual((done["state"]["bvn"], done["state"]["t2"]), ("done", "form"))
        self.assertFalse(done["state"]["need_bvn"])               # the sealed copy serves step 3
        self.assertNotIn("tracking", self.action().payload)

    def test_a_spent_attempt_asks_for_the_bvn_again(self):
        self.post("bvn_start", bvn=BVN, via="sms")
        self.code.side_effect = lambda user, code, tracking: ({"message": "That code has expired."}, 400)
        over = self.post("bvn_code", code="123456")
        self.assertEqual((over.status_code, over.json()["field"]), (409, "bvn"))
        self.assertEqual(over.json()["state"]["bvn"], "form")

    def test_the_bank_not_answering_keeps_the_page_where_it_was(self):
        self.start_bvn.side_effect = RuntimeError("timeout")
        down = self.post("bvn_start", bvn=BVN, via="sms")
        self.assertEqual(down.status_code, 503)
        self.assertEqual(down.json()["title"], "Could not send code")
        self.assertEqual(down.json()["state"]["bvn"], "form")

    def test_a_bvn_the_bank_already_holds_is_sent_to_the_face_check(self):
        self.start_bvn.side_effect = lambda user, bvn="": JsonResponse(
            {"message": "Your bank says these details are already registered. Contact Zitch support."},
            status=409)
        answer = self.post("bvn_start", bvn=BVN, via="sms").json()
        self.assertEqual((answer["via"], answer["title"]), ("face", "Use the face check"))

    def test_resend_and_changing_the_number(self):
        self.post("bvn_start", bvn=BVN, via="sms")
        with patch("whatsapp.router.wema_provider.resend_wallet_otp",
                   return_value={"success": True}) as resend:
            self.assertTrue(self.post("bvn_resend").json()["ok"])
        resend.assert_called_once_with(self.user.phone, "T-1", bvn=True)
        changed = self.post("bvn_change").json()
        self.assertEqual(changed["state"]["bvn"], "form")
        self.assertEqual(self.post("bvn_resend").status_code, 409)

    def test_face_check_opens_the_banks_own_page_for_this_browser_only(self):
        from wallet.models import WemaFaceSession

        session = WemaFaceSession.objects.create(
            user=self.user, state="s" * 40, identity_type="bvn", identity_hash="h" * 64,
            expires_at=timezone.now() + timedelta(minutes=15))
        with patch("whatsapp.router._face_session_for_link", return_value=session) as mint, \
             patch("whatsapp.router.wema_provider.face_verification_url",
                   return_value="https://bank.example/face?x=1") as url:
            answer = self.post("bvn_start", bvn=BVN, via="face").json()
            self.assertEqual(answer["state"]["bvn"], "face")
            self.assertEqual(answer["state"]["face_url"], "https://bank.example/face?x=1")
            mint.assert_called_once_with(self.user, "bvn", BVN)
            self.assertEqual(url.call_args[0][:2], ("bvn", BVN))
        self.start_bvn.assert_not_called()
        # The bank's callback decides; the page only reads the result.
        WemaFaceSession.objects.filter(pk=session.pk).update(status=WemaFaceSession.VERIFIED)
        User.objects.filter(pk=self.user.pk).update(bvn_verified=True)
        self.assertEqual(self.post("status").json()["state"]["bvn"], "done")

    def test_a_face_check_the_bank_refused_says_so_once(self):
        from wallet.models import WemaFaceSession

        session = WemaFaceSession.objects.create(
            user=self.user, state="s" * 40, identity_type="bvn", identity_hash="h" * 64,
            expires_at=timezone.now() + timedelta(minutes=15))
        with patch("whatsapp.router._face_session_for_link", return_value=session), \
             patch("whatsapp.router.wema_provider.face_verification_url", return_value="https://b/x"):
            self.post("bvn_start", bvn=BVN, via="face")
        WemaFaceSession.objects.filter(pk=session.pk).update(status=WemaFaceSession.FAILED)
        state = self.post("status").json()["state"]
        self.assertEqual(state["bvn"], "form")
        self.assertIn("could not confirm", state["notice"])
        self.assertNotIn("notice", self.post("status").json()["state"])

    def test_a_link_cannot_be_used_to_hammer_the_bank(self):
        for _ in range(signup_web.LIMITS["bvn_starts"]):
            self.post("bvn_start", bvn=BVN, via="sms")
            self.post("bvn_change")
        self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 429)
        self.assertEqual(self.start_bvn.call_count, signup_web.LIMITS["bvn_starts"])
        # A new link from the chat does not start the count again...
        self.path = urlsplit(signup_web.start(self.user, MSISDN)).path
        self.browser = Client(enforce_csrf_checks=True)
        self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 429)
        self.assertEqual(self.start_bvn.call_count, signup_web.LIMITS["bvn_starts"])
        # ...a day does.
        pa = self.action(state=OPEN)
        pa.payload["counted_from"] -= signup_web.LIMIT_SECONDS + 1
        pa.save(update_fields=["payload"])
        self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 200)

    def test_the_bank_not_answering_is_not_the_customers_try(self):
        """24 Dec 2026: the bank failed six times in a row and the page then told the
        customer they had tried too many times, and to come back tomorrow."""
        answers = self.start_bvn.side_effect
        for failure in (lambda user, bvn="": JsonResponse(
                            {"message": "Bank gateway is temporarily unavailable",
                             "code": "bank_unavailable"}, status=502),
                        RuntimeError("timeout")):
            self.start_bvn.side_effect = failure
            for _ in range(signup_web.LIMITS["bvn_starts"]):
                self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 503)
        self.start_bvn.side_effect = answers
        self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 200)

    def test_a_bvn_the_bank_turned_down_is_still_a_try(self):
        self.start_bvn.side_effect = lambda user, bvn="": JsonResponse(
            {"message": "Invalid BVN"}, status=502)
        for _ in range(signup_web.LIMITS["bvn_starts"]):
            self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 503)
        self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 429)

    def test_an_outage_is_not_a_way_to_hammer_the_bank(self):
        self.start_bvn.side_effect = RuntimeError("timeout")
        most = signup_web.LIMITS["bank_failures"] + signup_web.LIMITS["bvn_starts"]
        for _ in range(most + 5):
            last = self.post("bvn_start", bvn=BVN, via="sms")
        self.assertEqual(last.status_code, 429)
        self.assertEqual(self.start_bvn.call_count, most)

    def test_the_banks_face_page_does_not_use_up_the_sms_tries(self):
        with patch("whatsapp.router._face_session_for_link", return_value=None) as mint:
            for _ in range(signup_web.LIMITS["bvn_faces"]):
                self.assertEqual(self.post("bvn_start", bvn=BVN, via="face").status_code, 409)
            self.assertEqual(self.post("bvn_start", bvn=BVN, via="face").status_code, 429)
        self.assertEqual(mint.call_count, signup_web.LIMITS["bvn_faces"])
        self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 200)

    def test_a_customer_already_locked_out_by_the_old_count_can_go_on(self):
        pa = self.action(state=OPEN)
        pa.payload.update(bvn_starts=8, spent_from=int(timezone.now().timestamp()))
        pa.save(update_fields=["payload"])
        self.path = urlsplit(signup_web.start(self.user, MSISDN)).path
        self.browser = Client(enforce_csrf_checks=True)
        self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 200)

    def test_a_resend_the_bank_did_not_make_is_not_counted(self):
        self.post("bvn_start", bvn=BVN, via="sms")
        with patch("whatsapp.router.wema_provider.resend_wallet_otp",
                   return_value={"success": False, "message": "Bank gateway is temporarily unavailable"}):
            for _ in range(signup_web.LIMITS["resends"] + 1):
                self.assertEqual(self.post("bvn_resend").status_code, 502)
        with patch("whatsapp.router.wema_provider.resend_wallet_otp", return_value={"success": True}):
            for _ in range(signup_web.LIMITS["resends"]):
                self.assertEqual(self.post("bvn_resend").status_code, 200)
            self.assertEqual(self.post("bvn_resend").status_code, 429)

    def test_a_face_photo_that_never_reached_the_bank_is_not_counted(self):
        self.verified()
        self.upgrade.return_value = JsonResponse(
            {"message": "down", "code": "bank_unavailable"}, status=503)
        for _ in range(signup_web.LIMITS["faces"] + 1):
            answer = self.post("face", nin=NIN, image=SELFIE, turns=TURNS)
            self.assertEqual((answer.status_code, answer.json()["status"]), (503, "bank"))

    def test_each_sms_code_gets_a_few_guesses_then_a_new_one_is_needed(self):
        self.post("bvn_start", bvn=BVN, via="sms")
        for _ in range(signup_web.LIMITS["codes"]):
            self.assertEqual(self.post("bvn_code", code="000000").status_code, 422)
        spent = self.post("bvn_code", code="123456")
        self.assertEqual((spent.status_code, spent.json()["field"]), (429, "bvn"))
        self.assertEqual(spent.json()["state"]["bvn"], "form")
        self.assertEqual(self.code.call_count, signup_web.LIMITS["codes"])
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        # A new code from the bank has its own guesses.
        self.post("bvn_start", bvn=BVN, via="sms")
        self.assertTrue(self.post("bvn_code", code="123456").json()["ok"])


class FaceTests(_LinkBase):

    def test_the_pages_camera_matches_the_whatsapp_face_page(self):
        """Audited 12 Dec: this page had fallen behind the face page it copies."""
        body = self.tap().content.decode()
        # Either side counts, so the page never names one.
        self.assertNotIn("to the left", body)
        self.assertIn("Now slowly turn your head to one side", body)
        # The ring follows the move in the timed capture too, and clears after.
        self.assertIn("ring(name === 'frontal' ? 'frontal' : 'turn');", body)
        self.assertIn("ring('checking');", body)
        self.assertIn("setTimeout(submitFace, DONE_HOLD_MS);", body)
        # Each move keeps its own colour; the brand border is only the idle one.
        self.assertNotIn(".cam .lv-frame { border-color", body)
        # The turning ring is wider than a small phone: no sideways scroll.
        self.assertIn("overflow-x: hidden; overflow-y: auto;", body)
        self.assertIn("width: { ideal: 1920 }, height: { ideal: 1080 }", body)
        # A camera taken away restarts; a late camera never opens over a newer one.
        self.assertIn("track.addEventListener('ended'", body)
        self.assertIn("var mine = ++starting;", body)

    def test_the_face_check_waits_for_the_bvn(self):
        answer = self.face()
        self.assertEqual((answer.status_code, answer.json()["status"]), (409, "retry"))
        self.upgrade.assert_not_called()

    def test_nin_and_face_go_to_the_bank_once_as_the_sign_up_request(self):
        self.verified()
        answer = self.face()
        self.assertEqual((answer.status_code, answer.json()["status"]), (200, "done"))
        self.assertEqual(answer.json()["state"]["t2"], "done")
        user, data = self.upgrade.call_args[0]
        self.assertEqual(user.pk, self.user.pk)
        self.assertEqual(data, {"bvn": BVN, "nin": NIN, "at_signup": True})
        self.assertTrue(self.upgrade.call_args.kwargs["checked"])
        payload = self.action().payload
        self.assertEqual(payload["t2"], "pending")
        self.assertNotIn("bvn_sealed", payload)                  # dropped once it is sent
        self.assertNotIn(NIN, json.dumps(payload))
        # A second tap, or a second tab, never sends a second photo.
        self.assertEqual(self.face().json()["status"], "done")
        self.upgrade.assert_called_once()

    def test_a_nin_that_is_not_eleven_digits_is_refused_before_anything_is_checked(self):
        self.verified()
        answer = self.face(nin="123")
        self.assertEqual((answer.status_code, answer.json()["field"]), (400, "nin"))
        self.upgrade.assert_not_called()

    def test_without_the_sealed_bvn_the_page_asks_for_it_again(self):
        self.verified()
        pa = self.action()
        pa.payload.pop("bvn_sealed")
        pa.save(update_fields=["payload"])
        self.assertTrue(self.post("status").json()["state"]["need_bvn"])
        self.assertEqual(self.face().json()["field"], "bvn2")
        self.assertEqual(self.face(bvn=BVN).json()["status"], "done")
        self.assertEqual(self.upgrade.call_args[0][1]["bvn"], BVN)

    def test_a_face_that_fails_our_check_is_never_sent_and_can_be_left_for_later(self):
        self.verified()
        still = ",".join(fx.selfie_b64(tag=0) for _ in range(2))     # no head turn
        for _ in range(signup_web.FACE_TRIES_BEFORE_LATER):
            answer = self.face(turns=still)
            self.assertEqual((answer.status_code, answer.json()["field"]), (422, "face"))
        self.upgrade.assert_not_called()
        self.assertTrue(answer.json()["state"]["can_later"])
        later = self.post("face_later").json()
        self.assertEqual(later["state"]["t2"], "later")

    def test_later_is_not_offered_to_someone_who_has_not_tried(self):
        self.verified()
        self.assertEqual(self.post("face_later").status_code, 409)
        self.assertEqual(self.action().payload.get("t2"), None)

    def test_the_account_number_not_ready_keeps_the_photos_waiting(self):
        self.verified(account=False)
        self.assertFalse(self.post("status").json()["state"]["account_ready"])
        self.upgrade.return_value = JsonResponse(
            {"message": "Your account number is not ready", "code": "account_not_ready"}, status=400)
        answer = self.face()
        self.assertEqual((answer.status_code, answer.json()["status"]), (409, "wait"))
        self.assertEqual(answer.json()["state"]["t2"], "form")
        # ...and while it is not ready, the customer may leave this for WhatsApp.
        self.assertEqual(self.post("face_later").json()["state"]["t2"], "later")

    def test_the_banks_own_refusal_of_a_number_is_shown_against_that_number(self):
        self.verified()
        self.upgrade.return_value = JsonResponse(
            {"message": "That NIN does not match the name on your account."}, status=409)
        answer = self.face()
        self.assertEqual((answer.status_code, answer.json()["field"]), (409, "nin"))
        self.assertEqual(answer.json()["state"]["t2"], "form")

    def test_an_answer_that_never_came_back_is_treated_as_sent(self):
        self.verified()
        self.upgrade.side_effect = RuntimeError("timeout")
        self.assertEqual(self.face().json()["status"], "done")
        self.assertEqual(self.action().payload["t2"], "pending")

    def test_when_the_face_check_cannot_run_the_steps_are_left_for_whatsapp(self):
        self.verified()
        with patch("wallet.views.tier2_face_available", return_value=False):
            state = self.post("status").json()["state"]
            self.assertEqual(state["t2"], "off")
            self.assertEqual(self.face().status_code, 503)
        self.upgrade.assert_not_called()


class AddressAndPinTests(_LinkBase):

    def ready(self):
        self.verified()
        self.face()

    def test_continue_needs_the_steps_above_it(self):
        blocked = self.post("address", **ADDRESS)
        self.assertEqual((blocked.status_code, blocked.json()["field"]), (409, "bvn"))
        self.verified()
        blocked = self.post("address", **ADDRESS)
        self.assertEqual((blocked.status_code, blocked.json()["field"]), (409, "nin"))
        self.assertEqual(self.post("pin_check", pin=GOOD_PIN).status_code, 409)

    def test_the_address_is_checked_like_the_apps(self):
        self.ready()
        for change, field in (({"house": ""}, "house"), ({"street": " "}, "street"),
                              ({"state": "Atlantis"}, "state"), ({"lga": ""}, "lga")):
            answer = self.post("address", **{**ADDRESS, **change})
            self.assertEqual((answer.status_code, answer.json()["field"]), (400, field))
        self.assertEqual(self.action().payload.get("stage"), None)

    def test_continue_sends_the_address_for_tier_3_and_opens_the_pin(self):
        self.ready()
        answer = self.post("address", **{**ADDRESS, "state": "lagos"}).json()
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["state"]["stage"], "pin")
        self.tier3.assert_called_once()
        self.assertEqual(self.tier3.call_args[0][1:], ("12", "Allen Avenue", "Lagos", "Ikeja"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.address, "12 Allen Avenue, Ikeja, Lagos")
        # The page reopened in the same browser carries on at the PIN.
        self.assertEqual(self.state(self.tap())["stage"], "pin")
        self.assertEqual(self.post("back").json()["state"]["stage"], "identity")

    def test_an_address_the_bank_keeps_refusing_is_sent_only_a_few_times(self):
        self.ready()
        self.tier3.return_value = (False, "", "Not accepted")
        for _ in range(signup_web.LIMITS["tier3"] + 2):
            self.assertEqual(self.post("address", **ADDRESS).json()["state"]["stage"], "pin")
            self.post("back")
        self.assertEqual(self.tier3.call_count, signup_web.LIMITS["tier3"])

    def test_with_nin_left_for_later_the_address_is_only_saved(self):
        self.verified(account=False)
        self.post("face_later")
        self.assertEqual(self.post("address", **ADDRESS).json()["state"]["stage"], "pin")
        self.tier3.assert_not_called()
        self.user.refresh_from_db()
        self.assertEqual(self.user.address, "12 Allen Avenue, Ikeja, Lagos")

    def test_when_the_bank_cannot_open_accounts_the_page_is_address_then_pin(self):
        with patch("whatsapp.release4._bank_ready", return_value=False):
            state = self.post("status").json()["state"]
            self.assertEqual((state["bvn"], state["t2"]), ("off", "off"))
            self.assertEqual(self.post("address", **ADDRESS).json()["state"]["stage"], "pin")

    def test_a_weak_or_mismatched_pin_is_refused_and_nothing_is_set(self):
        self.ready()
        self.post("address", **ADDRESS)
        for pin in ("123456", "111111", "12345", "abcdef"):
            self.assertEqual(self.post("pin_check", pin=pin).status_code, 422)
        self.assertTrue(self.post("pin_check", pin=GOOD_PIN).json()["ok"])
        mismatch = self.post("pin", pin=GOOD_PIN, confirm="482916")
        self.assertEqual(mismatch.status_code, 422)
        self.assertEqual(self.post("pin", pin="123456", confirm="123456").status_code, 422)
        self.user.refresh_from_db()
        self.assertFalse(self.user.transaction_pin)
        self.welcome.assert_not_called()

    def test_the_pin_finishes_sign_up_closes_the_link_and_welcomes_in_the_chat(self):
        self.ready()
        self.post("address", **ADDRESS)
        done = self.post("pin", pin=GOOD_PIN, confirm=GOOD_PIN).json()
        self.assertEqual((done["ok"], done["state"], done["first_name"]),
                         (True, {"stage": "done", "account": "ready"}, "Ngozi"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_transaction_pin(GOOD_PIN))
        pa = self.action()
        self.assertEqual(pa.state, DONE)
        self.assertNotIn(GOOD_PIN, json.dumps(pa.payload))
        self.assertLessEqual(set(pa.payload), {"link_id", "link_stamp", "browser", "t2", "credentials",
                                                "opened_at"})
        self.welcome.assert_called_once()
        self.assertEqual(self.welcome.call_args[0][1], MSISDN)
        # Their first balance check does not ask for the PIN they just chose.
        self.assertIsNotNone(ConversationState.for_msisdn(MSISDN).last_verified)
        # The same browser still sees the welcome; nobody else sees anything.
        again = self.tap()
        self.assertIn("Welcome to Zitch, Ngozi!", again.content.decode())
        self.assertEqual(self.state(again), {"stage": "done", "account": "ready"})
        self.assertEqual(self.tap(client=Client()).status_code, 403)
        # And the link does nothing more.
        self.assertEqual(self.post("pin", pin="593716", confirm="593716").status_code, 410)
        self.assertEqual(self.post("status").status_code, 410)
        with self.assertRaises(ValueError):
            signup_web.start(self.user, MSISDN)

    def test_the_welcome_page_does_not_call_an_account_ready_that_the_bank_is_still_opening(self):
        """The bank accepted the BVN but has not sent the number yet. The page
        used to say "Your account is ready to use" while the chat said "we'll
        message you here as soon as it's ready"."""
        self.verified(account=False)
        self.face()
        self.post("address", **ADDRESS)
        with patch("wallet.identity.accepted_identity_pending", return_value=True):
            done = self.post("pin", pin=GOOD_PIN, confirm=GOOD_PIN).json()
            self.assertEqual(done["state"], {"stage": "done", "account": "creating"})
            page = self.tap()
        self.assertEqual(self.state(page), {"stage": "done", "account": "creating"})
        html = page.content.decode()
        self.assertIn("still creating your account number", html)
        self.assertNotIn("Your account is ready to use", html.split("var DONE_TEXT")[0])

    def test_a_welcome_that_fails_to_send_does_not_undo_the_pin(self):
        self.ready()
        self.post("address", **ADDRESS)
        self.welcome.side_effect = RuntimeError("meta down")
        self.assertTrue(self.post("pin", pin=GOOD_PIN, confirm=GOOD_PIN).json()["ok"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.transaction_pin)

    def test_the_pin_cannot_be_set_by_a_browser_that_skipped_the_steps(self):
        self.assertEqual(self.post("pin", pin=GOOD_PIN, confirm=GOOD_PIN).status_code, 409)
        self.user.refresh_from_db()
        self.assertFalse(self.user.transaction_pin)


class ChatTests(_LinkBase):

    def inbound(self, text):
        from .router import handle_inbound

        with patch("whatsapp.router.send_menu") as menu:
            handle_inbound(MSISDN, text)
        return menu

    def test_the_link_message_is_the_approved_one(self):
        self.cta.reset_mock()
        self.assertTrue(signup_web.send_link(self.user, MSISDN))
        (msisdn, body, url), kwargs = self.cta.call_args
        self.assertEqual(msisdn, MSISDN)
        self.assertIn("About 3 minutes", body)
        self.assertRegex(url, r"^https://testserver/s/[2-9a-zA-Z]{10}$")
        self.assertEqual((kwargs["header"], kwargs["cta"], kwargs["footer"]),
                         ("Verify your identity", "Continue", "The link expires in 30 minutes"))
        self.assertLessEqual(len(kwargs["cta"]), 20)

    def test_continue_or_a_greeting_sends_a_fresh_link_while_sign_up_is_unfinished(self):
        for text in ("continue", "Continue", "hi", "menu"):
            self.cta.reset_mock()
            menu = self.inbound(text)
            self.cta.assert_called_once()
            menu.assert_not_called()
        self.assertEqual(PendingAction.objects.filter(action_type=ACTION_TYPE, state=OPEN).count(), 1)

    def test_cancel_and_menu_never_delete_the_link(self):
        from .router import _clear_actions

        _clear_actions(MSISDN, include_web=True)
        self.assertEqual(self.tap().status_code, 200)

    def test_once_the_pin_is_set_the_chat_is_the_ordinary_chat(self):
        self.user.set_transaction_pin(GOOD_PIN)
        self.user.save()
        self.cta.reset_mock()
        menu = self.inbound("hi")
        self.cta.assert_not_called()
        menu.assert_called_once()

    def test_a_link_that_cannot_be_sent_says_so(self):
        pa = self.action()
        pa.payload["bvn_sealed"] = signup_web._sealed(BVN)
        pa.save(update_fields=["payload"])
        self.cta.return_value = {"success": False}
        self.inbound("continue")
        self.assertIn("continue", self.reply.call_args[0][1])
        rows = PendingAction.objects.filter(action_type=ACTION_TYPE)
        self.assertFalse(rows.filter(state=OPEN).exists())
        self.assertFalse(any("bvn_sealed" in row.payload for row in rows))

    def test_the_reply_8_routes_lead_to_the_link_until_the_identity_is_verified(self):
        # The spend refusal and "set pin" both say "reply 8"; 8 must not open a
        # second, different verification in the chat while the link is the way.
        for text in ("8", "verify me", "set pin", "pin", "kyc", "limits"):
            self.cta.reset_mock()
            menu = self.inbound(text)
            self.cta.assert_called_once()
            menu.assert_not_called()
        self.assertFalse(PendingAction.objects.filter(action_type="kyc").exists())

    def test_a_verified_identity_without_a_pin_keeps_the_chat_routes(self):
        self.user.bvn_verified = True
        self.user.save(update_fields=["bvn_verified"])
        self.cta.reset_mock()
        self.inbound("8")
        self.inbound("set pin")
        self.cta.assert_not_called()

    @override_settings(WHATSAPP_FLOW=SIGNUP_ON)
    def test_with_the_flag_off_the_chat_never_sends_one(self):
        self.cta.reset_mock()
        self.inbound("continue")
        self.cta.assert_not_called()


@override_settings(ZITCH_LINKS={"API_BASE": ORIGIN}, WHATSAPP_FLOW=LINK_ON)
class HandOverTests(FlowContractMixin, TestCase):
    """The password page of the WhatsApp form hands the rest to the link."""

    def password(self, cta_ok=True):
        cache.clear()
        ob = _signup_ob()
        token = sign_onboarding_token(ob)
        with patch("wallet.views._wema_funding_enabled", return_value=True), \
             patch("utility.providers.partnership_new_business_allowed", return_value=True), \
             patch("whatsapp.router.sms_live", return_value=True), \
             patch("whatsapp.router.send_sms", return_value={"success": True}) as sms, \
             patch("whatsapp.providers.send_cta_url", return_value={"success": cta_ok}) as cta, \
             patch("whatsapp.router.reply") as reply:
            _exchange(token, {**DETAILS, "phone": PHONE})
            code = sms.call_args[0][1].split("Zitch: ")[1][:6]
            page = _exchange(token, {"phone_code": code, "password": GOOD_PW,
                                     "confirm_password": GOOD_PW})
        return page, cta, reply

    def test_the_form_ends_at_the_password_and_the_chat_gets_the_link(self):
        page, cta, reply = self.password()
        self.assertScreen(page, standing_on=flows.VERIFY_PASSWORD)
        self.assertEqual(page["screen"], flows.RESULT_SCREEN)
        self.assertIn("Tap Continue in the chat", json.dumps(page["data"]))
        user = User.objects.get(phone=PHONE)
        self.assertTrue(user.check_password(GOOD_PW))
        self.assertFalse(user.transaction_pin)
        self.assertFalse(WaOnboarding.objects.filter(msisdn=NEW_MSISDN).exists())
        pa = PendingAction.objects.get(action_type=ACTION_TYPE)
        self.assertEqual((pa.user_id, pa.msisdn, pa.state), (user.pk, NEW_MSISDN, OPEN))
        self.assertEqual(cta.call_args[0][0], NEW_MSISDN)
        # One message: the ticks lead the card that holds the button.
        cta.assert_called_once()
        self.assertTrue(cta.call_args[0][1].startswith(signup_web.TICKS_TEXT + "\n\n"))
        self.assertNotIn("✓", str(reply.call_args_list))
        self.assertTrue(WhatsAppLink.objects.filter(user=user, status=WhatsAppLink.ACTIVE).exists())

    def test_when_the_link_cannot_be_sent_the_form_carries_on_as_before(self):
        page, _cta, reply = self.password(cta_ok=False)
        self.assertNotIn("✓", str(reply.call_args_list))
        self.assertScreen(page, standing_on=flows.VERIFY_PASSWORD)
        self.assertEqual(page["screen"], flows.SIGNUP_BVN)
        self.assertTrue(WaOnboarding.objects.filter(msisdn=NEW_MSISDN).exists())
        self.assertFalse(PendingAction.objects.filter(action_type=ACTION_TYPE, state=OPEN).exists())
