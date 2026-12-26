"""Real browser CSRF/PIN gates with a test-only capable service; no live calls."""
import io
import json
import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import JsonResponse
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from PIL import Image

from accounts.models import AccessToken
from common.http import evaluate_transaction_pin
from wallet.services import get_or_create_wallet

from .models import PendingAction, WhatsAppLink
from .verification_web import (ACTION_TYPE, COMPLETE, MAX_REQUEST_BYTES, PIN,
                               PROCESSING, READY, REVIEW, SALT, TTL_SECONDS,
                               start_verification)

User = get_user_model()
MSISDN = "2348011112222"
ORIGIN = "https://testserver"
GOOD_PIN = "582940"


def document(raw=None):
    if raw is None:
        out = io.BytesIO()
        Image.new("RGB", (20, 20), "white").save(out, format="PNG")
        raw = out.getvalue()
    return SimpleUploadedFile("proof.png", raw, content_type="image/png")


@override_settings(
    ZITCH_LINKS={"API_BASE": ORIGIN}, SECURE_SSL_REDIRECT=False,
    CSRF_COOKIE_SECURE=True, RATELIMIT_ENABLE=False,
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    BANK_ACCOUNT_PROVIDER="partnership", WEMA_PARTNERSHIP_MODE="active",
)
class VerificationWebTests(TestCase):
    def setUp(self):
        cache.clear()
        # Exercise the portal security contract with a capable adapter fixture.
        # Explicit unavailable tests below prove that the production gate blocks
        # collection and dispatch while the provider contract is incomplete.
        self.capability = self.enterContext(patch(
            "wallet.address_verification.tier3_address_capability", return_value={
                "tier3_address_available": True, "tier3_address_unavailable_reason": ""}))
        self.enterContext(patch("requests.sessions.Session.request",
                                side_effect=AssertionError("Unexpected network call")))
        self.client = Client(enforce_csrf_checks=True)
        self.user = User.objects.create(
            username="web-verification", phone="08011112222", email="verify@example.test",
            email_verified=True, phone_verified=True, bvn_verified=True,
            nin_verified=True, face_verified=True, tier=2,
        )
        self.user.set_transaction_pin(GOOD_PIN)
        self.user.save()
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "1234567890"
        wallet.bank_tier = 2
        wallet.save()
        self.link = WhatsAppLink.objects.create(
            user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE,
            linked_at=timezone.now(),
        )
        # No test can accidentally touch a remote KYC/bank service.
        self.face = self.enterContext(patch("utility.liveness.verify_tier2_liveness"))
        self.tier2 = self.enterContext(patch("wallet.views.wema_provider.upgrade_tier2"))
        self.provider = self.enterContext(patch("accounts.views.kyc_verify_address",
                                                return_value={"success": True}))
        self.enterContext(patch("accounts.views.kyc_provider", return_value="prembly"))
        self.enterContext(patch("accounts.views._sync_wema_tier3"))
        self.bank_address = self.enterContext(patch("accounts.views.wema.upgrade_tier3",
                                                   return_value={"success": True}))
        self.bank_status = self.enterContext(patch("utility.wema.get_kyc_status", return_value={
            "success": True, "tier": 2, "address_verification": "pending"}))
        # The shared production service intentionally refuses new requests until
        # correlated bank evidence exists. Simulate a completed service result
        # only for these transport/security tests; production-gate tests below
        # explicitly verify that no service is invoked.
        from accounts.views import submit_tier3_address
        self.production_address_service = submit_tier3_address
        self.service = self.enterContext(patch(
            "accounts.views.submit_tier3_address", side_effect=self.complete_address))
        self.path = self.start()

    @staticmethod
    def complete_address(user, data):
        user.address_verified = True
        user.recompute_tier()
        user.save(update_fields=["address_verified", "tier"])
        return JsonResponse({"success": True})

    def start(self, tier=3):
        url = start_verification(self.user, MSISDN, tier)
        self.pa = PendingAction.objects.get(action_type=ACTION_TYPE, state=PIN)
        return urlsplit(url).path

    def get(self, path=None, client=None):
        return (client or self.client).get(path or self.path, secure=True)

    def post(self, data, *, path=None, client=None, csrf=True, origin=ORIGIN, **extra):
        browser = client or self.client
        headers = {"HTTP_ORIGIN": origin, **extra}
        if csrf and settings.CSRF_COOKIE_NAME in browser.cookies:
            headers["HTTP_X_CSRFTOKEN"] = browser.cookies[settings.CSRF_COOKIE_NAME].value
        return browser.post(path or self.path, data, secure=True, **headers)

    def unlock(self, client=None, path=None):
        self.assertEqual(self.get(path=path, client=client).status_code, 200)
        result = self.post({"action": "pin", "pin": GOOD_PIN}, client=client, path=path)
        self.assertEqual(result.status_code, 303)
        return result

    def address(self, **overrides):
        return {"action": "address", "buildingNumber": "12", "street": "Palm Street",
                "city": "Ikeja", "state": "Lagos", "lga": "Ikeja",
                "document": document(),
                **overrides}

    def assert_security_headers(self, response):
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        self.assertIn("form-action 'self'", response["Content-Security-Policy"])
        self.assertNotIn("unsafe-inline", response["Content-Security-Policy"])

    def test_start_is_signed_opaque_scoped_fifteen_minutes_and_has_no_api_token(self):
        claims = signing.loads(self.path.rsplit("/", 1)[1], salt=SALT)
        self.assertEqual(set(claims), {"p", "b"})
        self.assertNotIn(MSISDN, json.dumps(claims))
        self.assertNotIn(self.user.phone, json.dumps(claims))
        self.assertEqual(self.pa.user_id, self.user.pk)
        self.assertEqual(self.pa.msisdn, MSISDN)
        self.assertEqual(self.pa.payload["tier"], 3)
        self.assertAlmostEqual((self.pa.expires_at - self.pa.created).total_seconds(), TTL_SECONDS, delta=1)
        self.assertFalse(AccessToken.objects.exists())

    def test_start_requires_existing_matching_active_link(self):
        other = User.objects.create(username="other")
        for user, number, tier in ((other, MSISDN, 3), (self.user, "2348022223333", 3),
                                   (self.user, MSISDN, 1), (self.user, MSISDN, True)):
            with self.subTest(user=user.pk, number=number, tier=tier), self.assertRaises(ValueError):
                start_verification(user, number, tier)
        self.link.status = WhatsAppLink.PENDING
        self.link.save()
        with self.assertRaises(ValueError):
            start_verification(self.user, MSISDN, 3)

    def test_disabled_partnership_and_archive_refuse_bank_address_capabilities(self):
        count = PendingAction.objects.count()
        for settings_change in ({"WEMA_PARTNERSHIP_MODE": "disabled"},
                                {"WEMA_PARTNERSHIP_MODE": "archive"}):
            with self.subTest(settings=settings_change), override_settings(**settings_change):
                for tier in (3,):
                    with self.subTest(tier=tier), self.assertRaises(ValueError):
                        start_verification(self.user, MSISDN, tier)
        self.assertEqual(PendingAction.objects.count(), count)
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, PIN)

    def test_tier2_link_opens_with_bank_switch_off_without_unlocking_funds(self):
        """A Tier 2 link can be opened while banking is archived; funds stay held."""
        from wallet.services import customer_funding_account

        User.objects.filter(pk=self.user.pk).update(face_verified=False, tier=1)
        self.user.refresh_from_db()
        with override_settings(TESTING=False, WEMA_CUTOVER_APPROVED=False,
                               WEMA_PARTNERSHIP_MODE="archive"):
            self.path = self.start(tier=2)
            self.assertEqual(self.get().status_code, 200)
            self.unlock()
            self.assertContains(self.get(), "/wa/face/")
            funding = customer_funding_account(self.user)
            self.assertFalse(funding["can_fund"])
            self.assertFalse(funding["transfers_available"])
            with self.assertRaises(ValueError):
                start_verification(self.user, MSISDN, 3)
        self.tier2.assert_not_called()
        self.bank_address.assert_not_called()

    def test_worker_sends_tier2_camera_link(self):
        from .router import _send_web_verification

        with patch("wallet.views.tier2_face_available", return_value=True), \
                patch("whatsapp.router.send_cta_url", return_value={"success": True}) as send:
            _send_web_verification(self.user, MSISDN, 2)
        send.assert_called_once()
        path = urlsplit(send.call_args.args[2]).path
        self.assertEqual(send.call_args.kwargs["cta"], "Verify face")
        # Tier 2 goes straight to the camera link: no Zitch PIN page in between.
        self.assertTrue(path.startswith("/wa/face/"))
        self.assertNotContains(self.get(path), "transaction PIN", status_code=200)

    def test_worker_respects_disabled_tier2_switch(self):
        from .router import _send_web_verification

        with patch("wallet.views.tier2_face_available", return_value=False), \
                patch("whatsapp.router.send_cta_url") as send, patch("whatsapp.router.reply") as reply:
            _send_web_verification(self.user, MSISDN, 2)
        send.assert_not_called()
        reply.assert_called_once()
        self.assertIn("temporarily unavailable", reply.call_args.args[1])

    def test_bank_shutdown_does_not_revoke_a_pin_bound_independent_tier2_link(self):
        self.path = self.start(tier=2)
        self.unlock()
        with override_settings(WEMA_PARTNERSHIP_MODE="disabled"):
            self.assertEqual(self.get().status_code, 200)
        self.user.set_transaction_pin("987654")
        self.user.save()
        self.assertEqual(self.get().status_code, 410)

    def test_disabled_banking_does_not_allow_tier2_without_verified_identity(self):
        User.objects.filter(pk=self.user.pk).update(bvn_verified=False, nin_verified=False, tier=0)
        with override_settings(WEMA_PARTNERSHIP_MODE="disabled"), self.assertRaises(ValueError):
            start_verification(self.user, MSISDN, 2)

    def test_lifecycle_change_blocks_unsubmitted_pin_and_address_forms(self):
        for settings_change in ({"WEMA_PARTNERSHIP_MODE": "disabled"},
                                {"WEMA_PARTNERSHIP_MODE": "archive"}):
            for unlocked in (False, True):
                with self.subTest(settings=settings_change, unlocked=unlocked):
                    self.path = self.start()
                    self.unlock() if unlocked else self.get()
                    with override_settings(**settings_change), \
                            patch("whatsapp.verification_web._address_data") as parse, \
                            patch("whatsapp.verification_web.evaluate_transaction_pin") as pin:
                        response = self.get()
                        self.assertEqual(response.status_code, 410)
                        self.assertNotContains(response, 'name="document"', status_code=410)
                        self.assertEqual(self.post({"action": "pin", "pin": GOOD_PIN}).status_code, 410)
                        self.assertEqual(self.post(self.address()).status_code, 410)
                    parse.assert_not_called()
                    pin.assert_not_called()
                    self.pa.refresh_from_db()
                    self.assertEqual(self.pa.state, READY if unlocked else PIN)
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_historical_liability_blocks_new_and_existing_address_capabilities(self):
        from wallet.funding_test_fixtures import funding_hold

        self.unlock()
        funding_hold(self.user, "100", "7120000042")
        count = PendingAction.objects.count()
        with self.assertRaises(ValueError):
            start_verification(self.user, MSISDN, 3)
        self.assertEqual(PendingAction.objects.count(), count)
        self.assertEqual(self.get().status_code, 410)
        self.assertEqual(self.post(self.address()).status_code, 410)
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_archived_bank_review_cannot_block_independent_tier2_liveness(self):
        """The screenshot regression: BVN verified, NUBAN on financial review.

        Prembly Tier 2 is an identity check. Bank reconciliation still blocks
        account visibility and transfers, but must not suppress the signed and
        PIN-bound Tier 2 browser link.
        """
        from wallet.services import customer_funding_account
        with patch("wallet.partnership.legacy_funding_blockers",
                   return_value=["legacy_balance"]):
            self.assertFalse(customer_funding_account(self.user)["can_fund"])
            with self.assertRaises(ValueError):
                start_verification(self.user, MSISDN, 3)
            self.path = self.start(tier=2)
            self.assertEqual(self.get().status_code, 200)
            self.unlock()
            self.assertEqual(self.get().status_code, 200)
            self.assertFalse(customer_funding_account(self.user)["can_fund"])
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_tier2_link_remains_pin_bound_during_archived_bank_review(self):
        """An eligible liveness link does not become a funding permission."""
        with patch("wallet.partnership.legacy_funding_blockers",
                   return_value=["legacy_balance"]):
            self.path = self.start(tier=2)
            self.get()
            self.assertEqual(self.post({"action": "tier2"}).status_code, 410)
            self.assertEqual(self.post({"action": "pin", "pin": "invalid"}).status_code, 403)
            self.assertEqual(self.get().status_code, 200)

    def test_archive_does_not_rewrite_submitted_verification_records(self):
        self.get()  # Establish CSRF before attempting already-consumed links.
        original_payload = dict(self.pa.payload)
        for state in (PROCESSING, REVIEW, COMPLETE):
            with self.subTest(state=state):
                PendingAction.objects.filter(pk=self.pa.pk).update(state=state)
                with override_settings(WEMA_PARTNERSHIP_MODE="archive"):
                    self.assertEqual(self.get().status_code, 410)
                    self.assertEqual(self.post(self.address()).status_code, 410)
                self.pa.refresh_from_db()
                self.assertEqual(self.pa.state, state)
                self.assertEqual(self.pa.payload, original_payload)
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_accepted_operation_keeps_its_pending_result_after_archive(self):
        self.unlock()

        def accepted_before_archive(request, user, data):
            self.pa.refresh_from_db()
            self.assertEqual(self.pa.state, PROCESSING)
            self.enterContext(override_settings(WEMA_PARTNERSHIP_MODE="archive"))
            return JsonResponse({"success": False, "pending": True}, status=202)

        with patch("whatsapp.verification_web._run_address_operation",
                   side_effect=accepted_before_archive) as provider:
            response = self.post(self.address())
        self.assertEqual(response.status_code, 202)
        self.assertContains(response, "Tier 3 is pending", status_code=202)
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, REVIEW)
        self.assertEqual(self.get().status_code, 410)
        self.assertEqual(self.post(self.address()).status_code, 410)
        provider.assert_called_once()

    def test_new_link_retires_only_previous_web_actions(self):
        unrelated = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state="amount",
            expires_at=timezone.now() + timedelta(minutes=2),
        )
        old = self.path
        self.path = self.start()
        self.assertEqual(self.get(old).status_code, 410)
        self.assertEqual(self.get().status_code, 200)
        unrelated.refresh_from_db()
        self.assertEqual(unrelated.state, "amount")

    def test_router_current_action_excludes_every_portal_state(self):
        from .router import _current_action

        for state in (PIN, READY, PROCESSING, COMPLETE, REVIEW, "web_retired"):
            with self.subTest(state=state):
                PendingAction.objects.filter(pk=self.pa.pk).update(state=state)
                self.assertIsNone(_current_action(MSISDN))

    def test_router_current_action_finds_older_chat_flow_behind_portal(self):
        from .router import _current_action

        chat = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state="amount",
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        PendingAction.objects.filter(pk=chat.pk).update(created=self.pa.created - timedelta(seconds=1))
        self.assertEqual(_current_action(MSISDN).pk, chat.pk)

    def test_router_clear_actions_preserves_every_portal_state(self):
        from .router import _clear_actions

        for state in (PIN, READY, PROCESSING, COMPLETE, REVIEW, "web_retired"):
            with self.subTest(state=state):
                self.path = self.start()
                PendingAction.objects.filter(pk=self.pa.pk).update(state=state)
                chat = PendingAction.objects.create(
                    user=self.user, msisdn=MSISDN, action_type="transfer", state="amount",
                    expires_at=timezone.now() + timedelta(minutes=5),
                )
                _clear_actions(MSISDN)
                self.assertTrue(PendingAction.objects.filter(pk=self.pa.pk).exists())
                self.assertFalse(PendingAction.objects.filter(pk=chat.pk).exists())

    def test_router_menu_does_not_invalidate_an_open_browser_form(self):
        from .router import handle_inbound

        self.unlock()
        with patch("whatsapp.router.send_menu") as menu:
            handle_inbound(MSISDN, "menu")
        menu.assert_called_once_with(MSISDN)
        self.assertContains(self.get(), 'name="document"')
        self.assertEqual(self.post(self.address()).status_code, 200)

    def test_router_explicit_cancel_revokes_unsubmitted_portal(self):
        from .router import handle_inbound

        for command, unlocked in (("cancel", False), ("quit", True)):
            with self.subTest(command=command, unlocked=unlocked):
                self.path = self.start()
                if unlocked:
                    self.unlock()
                with patch("whatsapp.router.reply"):
                    handle_inbound(MSISDN, command)
                self.assertEqual(self.get().status_code, 410)
                self.assertFalse(PendingAction.objects.filter(pk=self.pa.pk).exists())
        self.provider.assert_not_called()

    def test_router_menu_and_cancel_preserve_already_authorized_payment(self):
        from .router import EXECUTING_STATE, handle_inbound

        payment = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state=EXECUTING_STATE,
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        with patch("whatsapp.router.send_menu"), patch("whatsapp.router.reply") as reply:
            handle_inbound(MSISDN, "menu")
            self.assertTrue(PendingAction.objects.filter(pk=payment.pk).exists())
            self.assertEqual(self.get().status_code, 200)
            handle_inbound(MSISDN, "cancel")
        self.assertTrue(PendingAction.objects.filter(pk=payment.pk).exists())
        self.assertIn("processing", reply.call_args.args[1])
        self.assertIn("cannot", reply.call_args.args[1])
        self.assertEqual(self.get().status_code, 410)

    def test_router_cancel_during_provider_call_preserves_inflight_verification(self):
        from .router import handle_inbound

        self.unlock()

        def verifying(user, data):
            with patch("whatsapp.router.reply") as reply:
                handle_inbound(MSISDN, "cancel")
            self.pa.refresh_from_db()
            self.assertEqual(self.pa.state, PROCESSING)
            self.assertIn("processing", reply.call_args.args[1])
            self.assertIn("cannot", reply.call_args.args[1])
            return self.complete_address(user, data)

        self.service.side_effect = verifying
        self.assertEqual(self.post(self.address()).status_code, 200)
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, COMPLETE)
        self.assertEqual(self.post(self.address()).status_code, 410)
        self.service.assert_called_once()

    def test_router_unrelated_command_reaches_its_handler_without_consuming_portal(self):
        from .router import handle_inbound

        with patch("whatsapp.router._do_support") as support, patch("whatsapp.router.send_menu"):
            handle_inbound(MSISDN, "support")
        support.assert_called_once_with(MSISDN)
        self.assertEqual(self.get().status_code, 200)

    def test_router_timeout_does_not_announce_or_delete_expired_portal(self):
        from .router import _announce_timeout

        PendingAction.objects.filter(pk=self.pa.pk).update(
            state=PROCESSING, expires_at=timezone.now() - timedelta(seconds=1))
        with patch("whatsapp.router.reply") as reply:
            self.assertFalse(_announce_timeout(MSISDN))
        reply.assert_not_called()
        self.assertTrue(PendingAction.objects.filter(pk=self.pa.pk).exists())

    def test_router_chat_timeout_preserves_expired_portal_record(self):
        from .router import _announce_timeout

        PendingAction.objects.filter(pk=self.pa.pk).update(
            state=REVIEW, expires_at=timezone.now() - timedelta(seconds=1))
        chat = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="transfer", state="amount",
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        with patch("whatsapp.router.reply") as reply:
            self.assertTrue(_announce_timeout(MSISDN))
        reply.assert_called_once()
        self.assertFalse(PendingAction.objects.filter(pk=chat.pk).exists())
        self.assertTrue(PendingAction.objects.filter(pk=self.pa.pk).exists())

    def test_tier3_portal_link_is_bound_and_makes_no_provider_call_before_pin(self):
        # The chat's Tier 3 button now sends the saved address (as the app does);
        # the PIN-gated address page stays bound and safe for links already sent.
        from .router import _send_web_verification

        with patch("whatsapp.router.send_cta_url", return_value={"success": True}) as cta, \
                patch("accounts.views.submit_tier3_address") as service:
            _send_web_verification(self.user, MSISDN, 3)
            cta.assert_called_once()
            self.assertEqual(cta.call_args.args[0], MSISDN)
            url = cta.call_args.args[2]
            parsed = urlsplit(url)
            self.assertEqual(f"{parsed.scheme}://{parsed.netloc}", ORIGIN)
            self.assertEqual(parsed.query, "")
            self.assertTrue(parsed.path.startswith("/wa/verify/"))
            claims = signing.loads(parsed.path.rsplit("/", 1)[1], salt=SALT)
            self.pa = PendingAction.objects.get(pk=claims["p"])
            self.assertEqual((self.pa.user_id, self.pa.msisdn, self.pa.payload["tier"]),
                             (self.user.pk, MSISDN, 3))
            self.assertEqual(self.pa.state, PIN)
            self.path = parsed.path
            self.assertContains(self.get(), "Transaction PIN")
            self.assertEqual(self.post(self.address()).status_code, 403)
            service.assert_not_called()
        self.face.assert_not_called()
        self.tier2.assert_not_called()
        self.bank_address.assert_not_called()
        self.provider.assert_not_called()
        self.assertFalse(AccessToken.objects.exists())
        # The scoped shared service becomes reachable only after the PIN exchange.
        self.unlock()
        self.assertEqual(self.post(self.address()).status_code, 200)
        self.service.assert_called_once()

    def test_router_tier3_cta_failure_falls_back_to_same_valid_https_link(self):
        from .router import _send_web_verification

        with patch("whatsapp.router.send_cta_url", return_value={"success": False}) as cta, \
                patch("whatsapp.router.reply") as reply:
            _send_web_verification(self.user, MSISDN, 3)
        url = cta.call_args.args[2]
        self.assertIn(url, reply.call_args.args[1])
        self.assertContains(self.get(urlsplit(url).path), "Transaction PIN")
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_an_unopenable_verification_link_records_which_cause_fired(self):
        """One message covers two unrelated causes, so the log must separate them.

        An ineligible account and a misconfigured ZITCH_LINKS.API_BASE both reach
        the same `except` and send the customer the same "try again shortly".
        The first is per-customer and expected; the second is a deployment fault
        affecting every customer, and retrying fixes neither. Without the cause in
        the log, telling them apart needs forensics against provider state.
        """
        from .router import _send_web_verification

        for exc, expected in ((ValueError("This verification is unavailable for your account"),
                               "ValueError"),
                              (ImproperlyConfigured("ZITCH_LINKS.API_BASE must be an HTTPS origin"),
                               "ImproperlyConfigured")):
            with self.subTest(cause=expected):
                with patch("whatsapp.verification_web.start_verification", side_effect=exc), \
                        patch("whatsapp.router.reply") as reply, \
                        self.assertLogs("whatsapp", level="WARNING") as logs:
                    # Tier 3, as the sibling test above uses: tier 2 returns
                    # earlier on the liveness check and never reaches the call.
                    _send_web_verification(self.user, MSISDN, 3)

                line = " ".join(logs.output)
                self.assertIn("verification link unavailable", line)
                self.assertIn(f"cause={expected}", line)
                self.assertIn(str(exc)[:40], line)
                # The customer still sees one neutral message.
                self.assertIn("could not open", reply.call_args.args[1])
                # The reasons are fixed developer strings; nothing identifying
                # may ride along into the log.
                self.assertNotIn(self.user.phone, line)
                self.assertNotIn(MSISDN, line)

    def test_router_tier3_button_requires_tier2_before_creating_url(self):
        from .router import KYC_UPGRADE_STATE, handle_inbound

        User.objects.filter(pk=self.user.pk).update(tier=1, face_verified=False)
        PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="kyc", state=KYC_UPGRADE_STATE,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        with patch("whatsapp.verification_web.start_verification") as start, \
                patch("whatsapp.router.reply"), patch("whatsapp.router.send_cta_url") as cta:
            handle_inbound(MSISDN, "tier3")
        start.assert_not_called()
        cta.assert_not_called()
        self.provider.assert_not_called()

    def test_router_tier2_never_offers_unsupported_web_liveness(self):
        from .router import KYC_UPGRADE_STATE, handle_inbound

        PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="kyc", state=KYC_UPGRADE_STATE,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        with patch("whatsapp.verification_web.start_verification") as start, \
                patch("whatsapp.router.reply") as reply, patch("whatsapp.router.send_cta_url") as cta:
            handle_inbound(MSISDN, "tier2")
        start.assert_not_called()
        cta.assert_not_called()
        self.assertIn("temporarily unavailable", reply.call_args.args[1])
        self.face.assert_not_called()
        self.tier2.assert_not_called()

    def test_get_is_safe_for_link_preview_and_does_not_reveal_kyc_form(self):
        response = self.get()
        self.assertContains(response, "Transaction PIN")
        self.assertNotContains(response, 'name="document"')
        self.assertNotContains(response, self.user.phone)
        self.assertNotContains(response, self.user.email)
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, PIN)
        self.assert_security_headers(response)

    def test_pin_proof_is_httponly_secure_action_path_bound(self):
        response = self.unlock()
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, READY)
        name = f"__Secure-wa_verify_{self.pa.pk}"
        cookie = response.cookies[name]
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual(cookie["path"], self.path)
        self.assertNotEqual(self.pa.payload["browser_proof"], cookie.value)
        self.assertNotIn(GOOD_PIN, json.dumps(self.pa.payload))
        self.assertContains(self.get(), 'name="document"')
        self.assertFalse(AccessToken.objects.exists())

    def test_fetch_pin_redirect_has_refreshed_form_csrf_and_no_referer_required(self):
        response = self.unlock()
        # fetch follows this same-resource 303 and stores the rotated CSRF cookie.
        page = self.get(response["Location"])
        csrf_value = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"',
                               page.content.decode()).group(1)
        body = self.address(csrfmiddlewaretoken=csrf_value)
        response = self.post(body, csrf=False, HTTP_SEC_FETCH_MODE="cors",
                             HTTP_SEC_FETCH_SITE="same-origin")
        self.assertEqual(response.status_code, 200)
        self.assert_security_headers(response)

    def test_second_browser_with_link_needs_its_own_pin_proof(self):
        self.unlock()
        stranger = Client(enforce_csrf_checks=True)
        self.assertContains(self.get(client=stranger), "Transaction PIN")
        result = self.post(self.address(), client=stranger)
        self.assertEqual(result.status_code, 403)
        self.provider.assert_not_called()

    def test_browser_proof_cannot_authorize_a_different_action(self):
        self.unlock()
        old_cookie = self.client.cookies[f"__Secure-wa_verify_{self.pa.pk}"].value
        self.path = self.start()
        self.client.cookies[f"__Secure-wa_verify_{self.pa.pk}"] = old_cookie
        self.assertContains(self.get(), "Transaction PIN")
        self.assertEqual(self.post(self.address()).status_code, 403)
        self.provider.assert_not_called()

    def test_shared_pin_budget_and_lockout_apply_across_channels(self):
        self.get()
        for _ in range(User.PIN_MAX_ATTEMPTS - 1):
            evaluate_transaction_pin(self.user, "000000")
        response = self.post({"action": "pin", "pin": "not a PIN"})
        self.assertEqual(response.status_code, 429)
        self.user.refresh_from_db()
        self.assertTrue(self.user.pin_locked)
        self.assertEqual(self.post({"action": "pin", "pin": GOOD_PIN}).status_code, 429)
        self.assert_security_headers(response)

    def test_lockout_after_unlock_revokes_access(self):
        self.unlock()
        User.objects.filter(pk=self.user.pk).update(pin_locked_until=timezone.now() + timedelta(hours=1))
        self.assertNotContains(self.get(), 'name="document"')
        self.assertEqual(self.post(self.address()).status_code, 403)
        self.provider.assert_not_called()

    def test_missing_pin_and_required_pin_reset_fail_closed(self):
        for fields in ({"transaction_pin": ""}, {"pin_reset_required": True}):
            with self.subTest(fields=fields):
                User.objects.filter(pk=self.user.pk).update(**fields)
                self.path = self.start()
                self.get()
                self.assertEqual(self.post({"action": "pin", "pin": GOOD_PIN}).status_code, 403)

    def test_pin_reset_password_reset_phone_change_or_freeze_invalidates_link(self):
        for field, value in (("transaction_pin", "changed"), ("password", "changed"),
                             ("phone", "08000000000"), ("is_active", False)):
            with self.subTest(field=field):
                self.user.refresh_from_db()
                old_value = getattr(self.user, field)
                User.objects.filter(pk=self.user.pk).update(**{field: value})
                self.assertEqual(self.get().status_code, 410)
                User.objects.filter(pk=self.user.pk).update(**{field: old_value})

    def test_unlink_and_new_link_cannot_revive_existing_url(self):
        self.unlock()
        self.link.delete()
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        self.assertEqual(self.get().status_code, 410)
        self.assertEqual(self.post(self.address()).status_code, 410)
        self.provider.assert_not_called()

    def test_changed_link_timestamp_invalidates_url(self):
        WhatsAppLink.objects.filter(pk=self.link.pk).update(linked_at=timezone.now() + timedelta(seconds=1))
        self.assertEqual(self.get().status_code, 410)

    def test_pending_link_and_other_user_link_are_refused(self):
        self.link.status = WhatsAppLink.PENDING
        self.link.save()
        self.assertEqual(self.get().status_code, 410)
        self.link.status = WhatsAppLink.ACTIVE
        self.link.user = User.objects.create(username="new-owner")
        self.link.save()
        self.assertEqual(self.get().status_code, 410)

    def test_tamper_wrong_salt_and_database_rebinding_fail_closed(self):
        token = self.path.rsplit("/", 1)[1]
        wrong_salt = signing.dumps({"p": self.pa.pk, "b": "a" * 64}, salt="another-surface")
        for bad in (token + "x", wrong_salt, "x" * 513):
            self.assertEqual(self.get("/wa/verify/" + bad).status_code, 410)
        payload = dict(self.pa.payload, tier=2)
        PendingAction.objects.filter(pk=self.pa.pk).update(payload=payload)
        self.assertEqual(self.get().status_code, 410)

    def test_timestamp_and_database_expiry_are_independently_enforced(self):
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + TTL_SECONDS + 2):
            self.assertEqual(self.get().status_code, 410)
        PendingAction.objects.filter(pk=self.pa.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.get().status_code, 410)

    def test_csrf_origin_and_secure_transport_are_enforced_with_security_headers(self):
        self.get()
        data = {"action": "pin", "pin": GOOD_PIN}
        cases = (
            {"csrf": False}, {"origin": "https://evil.example"}, {"origin": "null"},
            {"origin": ""}, {"HTTP_SEC_FETCH_SITE": "cross-site"},
            {"HTTP_X_CSRFTOKEN": "bad"},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                # Supply invalid CSRF separately: the helper adds the valid one last.
                if "HTTP_X_CSRFTOKEN" in kwargs:
                    kwargs["csrf"] = False
                response = self.post(data, **kwargs)
                self.assertEqual(response.status_code, 403)
                self.assert_security_headers(response)
        self.assertEqual(self.client.get(self.path).status_code, 403)
        self.user.refresh_from_db()
        self.assertEqual(self.user.pin_failed_attempts, 0)

    @override_settings(CSRF_TRUSTED_ORIGINS=["https://other.zitch.test"])
    def test_other_trusted_origin_is_still_not_this_portal_origin(self):
        self.get()
        self.assertEqual(self.post({"action": "pin", "pin": GOOD_PIN},
                                   origin="https://other.zitch.test").status_code, 403)

    def test_methods_content_type_and_size_are_bounded(self):
        for method in ("put", "delete", "patch", "head", "options"):
            response = getattr(self.client, method)(self.path, secure=True)
            self.assertEqual(response.status_code, 405)
            self.assert_security_headers(response)
        response = self.client.post(self.path, "{}", content_type="application/json", secure=True,
                                    HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 415)
        response = self.client.post(self.path, b"x" * (MAX_REQUEST_BYTES + 1),
                                    content_type="application/x-www-form-urlencoded",
                                    secure=True, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 413)
        self.assert_security_headers(response)

    def test_tier2_form_never_takes_a_photo_or_identity_numbers(self):
        User.objects.filter(pk=self.user.pk).update(face_verified=False, tier=1)
        self.path = self.start(tier=2)
        self.unlock()
        response = self.get()
        self.assertNotContains(response, 'name="bvn"')
        self.assertNotContains(response, 'name="selfie"')
        self.assertEqual(self.post({"action": "tier2", "live_image": "photo",
                                   "bvn": "12345678901", "nin": "12345678902"}).status_code, 410)
        self.face.assert_not_called()
        self.tier2.assert_not_called()
        self.assertEqual(self.post(self.address()).status_code, 400)
        self.provider.assert_not_called()

    def test_old_pin_gated_tier2_link_hands_over_to_the_camera_page(self):
        User.objects.filter(pk=self.user.pk).update(nin_verified=False, face_verified=False, tier=1)
        self.path = self.start(tier=2)
        self.unlock()
        response = self.get()
        self.assertContains(response, "/wa/face/")
        self.assertNotContains(response, "Prembly")
        self.assertNotContains(response, 'name="nin"')
        self.face.assert_not_called()
        self.tier2.assert_not_called()
        self.user.refresh_from_db()
        self.assertFalse(self.user.face_verified)
        self.assertEqual(self.user.tier, 1)

    def test_tier3_requires_actual_tier2_identity_flags(self):
        User.objects.filter(pk=self.user.pk).update(face_verified=False)
        self.unlock()
        self.assertEqual(self.get().status_code, 409)
        self.assertEqual(self.post(self.address()).status_code, 409)
        self.provider.assert_not_called()

    def test_address_calls_existing_view_and_consumes_once_without_storing_upload(self):
        self.unlock()
        response = self.post(self.address())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Address verified")
        self.assert_security_headers(response)
        self.user.refresh_from_db()
        self.assertTrue(self.user.address_verified)
        self.assertEqual(self.user.tier, 3)
        self.service.assert_called_once()
        scoped_user, data = self.service.call_args.args
        self.assertEqual(scoped_user.pk, self.user.pk)
        self.assertEqual(data["street"], "Palm Street")
        self.assertTrue(data["document"])
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, COMPLETE)
        for sensitive in ("Palm Street", "100001", GOOD_PIN, "document", "base64"):
            self.assertNotIn(sensitive, json.dumps(self.pa.payload))
        self.assertEqual(self.get().status_code, 410)
        self.assertEqual(self.post(self.address()).status_code, 410)
        self.service.assert_called_once()
        self.assertFalse(AccessToken.objects.exists())

    def test_service_validation_rejection_is_preserved(self):
        self.unlock()
        self.service.side_effect = None
        self.service.return_value = JsonResponse(
            {"success": False, "message": "Private provider reply 12345678901"}, status=400)
        response = self.post(self.address())
        self.assertEqual(response.status_code, 400)
        self.assertNotContains(response, "12345678901", status_code=400)
        self.user.refresh_from_db()
        self.assertFalse(self.user.address_verified)
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, READY)
        self.service.side_effect = self.complete_address
        self.assertEqual(self.post(self.address()).status_code, 200)

    def test_explicit_fixed_fields_are_forwarded_in_authenticated_context(self):
        self.unlock()
        observed = {}

        def backend(user, data):
            observed.update(data)
            self.assertEqual(user.pk, self.user.pk)
            User.objects.filter(pk=self.user.pk).update(address_verified=True)
            return JsonResponse({"success": True})

        with patch("accounts.views.submit_tier3_address", side_effect=backend):
            response = self.post(self.address(), HTTP_AUTHORIZATION="Bearer attacker-token")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(observed["buildingNumber"], "12")
        self.assertEqual(observed["street"], "Palm Street")
        self.assertEqual(observed["lga"], "Ikeja")
        self.assertEqual(observed["country"], "Nigeria")
        self.assertNotIn("action", observed)
        self.assertNotIn("access_token", observed)

    def test_unrecognized_operation_or_fields_cannot_form_an_api_proxy(self):
        self.unlock()
        for action in ("transfer", "face", "kyc_face_start", "wema_wallet_upgrade_tier2", "/api/kyc/address/"):
            self.assertEqual(self.post({"action": action}).status_code, 400)
        for field, value in (("user_id", "2"), ("access_token", "secret"),
                             ("address_verified", "true"), ("url", "https://evil.example")):
            self.assertEqual(self.post(self.address(**{field: value})).status_code, 400)
        self.provider.assert_not_called()

    def test_invalid_or_missing_images_fields_and_duplicate_values_never_dispatch(self):
        self.unlock()
        invalid = [self.address(document=document(b"not an image")),
                   self.address(document=document(b"x" * 2_000_001)),
                   self.address(street=""), self.address(lga=""),
                   self.address(city="x" * 61), self.address(street=["one", "two"])]
        missing = self.address()
        missing.pop("document")
        invalid.append(missing)
        for data in invalid:
            response = self.post(data)
            self.assertEqual(response.status_code, 400)
        self.provider.assert_not_called()

    def test_reentrant_duplicate_post_cannot_dispatch_again(self):
        self.unlock()

        def verify(user, data):
            self.pa.refresh_from_db()
            self.assertEqual(self.pa.state, PROCESSING)
            self.assertEqual(self.post(self.address()).status_code, 410)
            return self.complete_address(user, data)

        self.service.side_effect = verify
        self.assertEqual(self.post(self.address()).status_code, 200)
        self.service.assert_called_once()

    def test_ambiguous_provider_error_cannot_be_replayed_or_echoed(self):
        self.unlock()
        self.service.side_effect = RuntimeError("secret-document-PIN-12345678901")
        response = self.post(self.address())
        self.assertEqual(response.status_code, 503)
        self.assertNotContains(response, "12345678901", status_code=503)
        self.assert_security_headers(response)
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, REVIEW)
        self.assertEqual(self.post(self.address()).status_code, 410)
        self.service.assert_called_once()

    def test_backend_200_without_verified_state_is_not_success(self):
        self.unlock()
        with patch("whatsapp.verification_web._run_address_operation",
                   return_value=JsonResponse({"success": True})):
            response = self.post(self.address())
        self.assertEqual(response.status_code, 503)
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, REVIEW)
        self.assertNotContains(response, "<h1>Address verified</h1>", status_code=503)

    def test_no_tier_needs_a_verified_email(self):
        """17 Nov 2026: phone, never email. The address goes even when the email
        is unconfirmed."""
        self.unlock()
        self.service.side_effect = self.production_address_service
        type(self.user).objects.filter(pk=self.user.pk).update(email_verified=False)
        self.assertEqual(self.post(self.address()).status_code, 202)
        self.bank_address.assert_called_once()
        self.provider.assert_not_called()

    def test_bank_address_form_forwards_structured_fields_without_client_account(self):
        self.unlock()
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True):
            page = self.get()
            self.assertContains(page, "Enter your home address.")
            self.assertNotContains(page, 'name="document"')
            data = self.address()
            data.pop("document")
            response = self.post(data)
        self.assertEqual(response.status_code, 200)
        self.service.assert_called_once()
        scoped_user, address = self.service.call_args.args
        self.assertEqual(scoped_user.pk, self.user.pk)
        self.assertNotIn("accountNumber", address)
        self.assertNotIn("document", address)
        for key, value in {"buildingNumber": "12", "street": "Palm Street", "lga": "Ikeja",
                           "city": "Ikeja", "state": "Lagos"}.items():
            self.assertEqual(address[key], value)
        self.user.refresh_from_db()
        self.assertEqual(self.user.wallet.bank_tier, 2)
        self.bank_address.assert_not_called()
        self.provider.assert_not_called()

    def test_the_address_page_has_lists_a_number_keyboard_and_nothing_optional(self):
        # 26 Dec 2026: state and LGA were plain text boxes here.
        self.unlock()
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True):
            html = self.get().content.decode()
        for gone in ("landmark", "postalCode", "optional", "Country: Nigeria", "This link expires"):
            self.assertNotIn(gone, html)
        self.assertRegex(html, r'<input id="buildingNumber"[^>]*inputmode="numeric"')
        for name in ("state", "lga"):                            # type or pick, as at sign-up
            self.assertRegex(html, rf'<input class="pick" id="{name}" name="{name}"[^>]*role="combobox"')
            self.assertIn(f'id="{name}-list" role="listbox"', html)
        self.assertIn('"Ikeja"', html)                           # the LGAs, for the script

    def test_a_state_or_lga_that_is_not_on_the_list_is_not_sent(self):
        self.unlock()
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True):
            for wrong in ({"state": "Texas"}, {"lga": "Atlantis"}, {"state": "Ogun", "lga": "Ikeja"}):
                data = self.address(**wrong)
                data.pop("document")
                self.assertContains(self.post(data), "from the list", status_code=400)
        self.service.assert_not_called()

    def test_a_page_opened_before_the_change_can_still_be_sent(self):
        self.unlock()
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True):
            data = self.address(state="lagos", lga="ikeja", landmark="Town hall", postalCode="100001")
            data.pop("document")
            self.assertEqual(self.post(data).status_code, 200)
        address = self.service.call_args.args[1]
        self.assertEqual((address["state"], address["lga"]), ("Lagos", "Ikeja"))
        self.assertNotIn("landmark", address)

    def test_unavailable_bank_rail_does_not_collect_or_verify_a_fallback_document(self):
        self.unlock()
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=False):
            page = self.get()
            self.assertNotContains(page, 'name="document"', status_code=503)
            self.assertContains(page, "temporarily unavailable", status_code=503)
            self.assertEqual(self.post(self.address()).status_code, 503)
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()
        self.user.refresh_from_db()
        self.assertFalse(self.user.address_verified)
        self.assertFalse(self.user.address_verification_pending)

    def test_bank_rejection_never_requests_a_document_or_falls_back_to_document_provider(self):
        self.unlock()
        self.service.side_effect = None
        self.service.return_value = JsonResponse({"success": False, "rejected": True}, status=400)
        data = self.address()
        data.pop("document")
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True):
            response = self.post(data)
        self.assertEqual(response.status_code, 400)
        self.assertNotContains(response, 'name="document"', status_code=400)
        self.assertNotContains(response, "utility bill", status_code=400)
        self.service.assert_called_once()
        self.bank_address.assert_not_called()
        self.provider.assert_not_called()

    def test_bank_to_document_rail_change_requires_proof_on_submit(self):
        self.unlock()
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True):
            self.assertNotContains(self.get(), 'name="document"')
        data = self.address()
        data.pop("document")
        response = self.post(data)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'name="document"', status_code=400)
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_document_to_bank_rail_change_does_not_forward_unnecessary_upload(self):
        from accounts.views import submit_tier3_address

        self.unlock()
        self.assertContains(self.get(), 'name="document"')
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True), \
                patch("accounts.views.submit_tier3_address", wraps=submit_tier3_address) as service:
            response = self.post(self.address(document=document(b"unneeded private photo")))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("document", service.call_args.args[1])
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_client_cannot_disable_document_proof(self):
        self.unlock()
        for field in ("proof_required", "bank_rail", "provider"):
            with self.subTest(field=field):
                data = self.address(**{field: "false"})
                data.pop("document")
                self.assertEqual(self.post(data).status_code, 400)
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_pending_bank_check_is_not_marked_verified_or_replayed(self):
        self.unlock()
        self.service.side_effect = None
        self.service.return_value = JsonResponse({"success": True, "pending": True}, status=202)
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True):
            response = self.post(self.address())
        self.assertEqual(response.status_code, 202)
        self.assertContains(response, "Tier 3 is pending", status_code=202)
        self.user.refresh_from_db()
        self.assertFalse(self.user.address_verified)
        self.assertEqual(self.user.tier, 2)
        self.assertEqual(self.post(self.address()).status_code, 410)
        self.service.assert_called_once()

    def test_existing_pending_address_only_shows_authenticated_status_refresh(self):
        self.unlock()
        User.objects.filter(pk=self.user.pk).update(address_verification_pending=True)
        with patch("accounts.views._kyc_state", return_value={
                "address_verified": False, "address_verification_pending": True}):
            response = self.get()
            self.assertContains(response, "Check verification status", status_code=202)
            for extra in ("still being verified", "link expires", "submitted again", "Keep this page"):
                self.assertNotContains(response, extra, status_code=202)
            self.assertNotContains(response, 'name="buildingNumber"', status_code=202)
            self.assertEqual(self.post(self.address()).status_code, 202)
            self.assertEqual(self.post({"action": "status"}).status_code, 202)
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_unavailable_address_contract_blocks_form_and_dispatch_before_collection(self):
        self.unlock()
        self.capability.return_value = {
            "tier3_address_available": False,
            "tier3_address_unavailable_reason": "Address verification is unavailable. Contact Zitch support."}
        with patch("whatsapp.verification_web._address_data") as parse, \
             patch("whatsapp.verification_web._run_address_operation") as service:
            page = self.get()
            self.assertContains(page, "Contact Zitch support", status_code=503)
            self.assertNotContains(page, 'name="buildingNumber"', status_code=503)
            self.assertNotContains(page, 'name="document"', status_code=503)
            self.assertEqual(self.post(self.address()).status_code, 503)
        parse.assert_not_called()
        service.assert_not_called()
        self.user.refresh_from_db()
        self.assertFalse(self.user.address_verified)
        self.assertFalse(self.user.address_verification_pending)

    def test_the_page_sends_the_address_and_never_marks_it_verified_itself(self):
        """17 Nov 2026: a refused address is entered again on this page and sent
        as its own Tier 3 request, as in the app and the chat. Only the bank's
        address webhook can verify it - never the send, nor an account status."""
        self.unlock()
        self.service.side_effect = self.production_address_service
        self.bank_status.return_value = {
            "success": True, "tier": 3, "address_verification": "Completed"}
        type(self.user).objects.filter(pk=self.user.pk).update(tier3_review="rejected")
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True):
            response = self.post(self.address())
        self.assertContains(response, "Tier 3 is pending", status_code=202)
        self.user.refresh_from_db()
        self.assertFalse(self.user.address_verified)
        self.assertTrue(self.user.address_verification_pending)
        self.assertEqual(self.user.tier3_review, "pending")
        self.assertEqual(self.user.tier, 2)
        self.assertEqual(self.user.address, "12 Palm Street, Ikeja, Lagos")
        self.provider.assert_not_called()
        self.bank_address.assert_called_once()
        account, sent = self.bank_address.call_args.args
        self.assertEqual((account, sent["buildingNumber"], sent["state"], sent["lga"]),
                         ("1234567890", "12", "Lagos", "Ikeja"))

    def test_the_page_refuses_a_state_that_is_not_in_nigeria(self):
        self.unlock()
        self.service.side_effect = self.production_address_service
        response = self.post(self.address(state="Atlantis"))
        self.assertContains(response, "Choose your state and LGA from the list", status_code=400)
        self.bank_address.assert_not_called()

    def test_disabled_new_address_checks_preserve_existing_verified_and_pending_status(self):
        self.unlock()
        self.capability.return_value = {
            "tier3_address_available": False, "tier3_address_unavailable_reason": "Contact support."}
        User.objects.filter(pk=self.user.pk).update(address_verification_pending=True)
        page = self.get()
        # A sent address reads Processing, as in the app and the chat: never a support review.
        self.assertContains(page, "Tier 3 is pending", status_code=202)
        self.assertNotContains(page, "needs review", status_code=202)
        self.assertNotContains(page, "Zitch Support", status_code=202)
        self.assertEqual(self.post(self.address()).status_code, 202)
        self.user.refresh_from_db()
        self.assertFalse(self.user.address_verified)
        self.assertTrue(self.user.address_verification_pending)
        User.objects.filter(pk=self.user.pk).update(address_verified=True, address_verification_pending=False)
        self.assertContains(self.get(), "Address verified")
        self.provider.assert_not_called()
        self.bank_address.assert_not_called()

    def test_submitted_pending_link_can_refresh_but_never_submit_address_again(self):
        self.unlock()
        with patch("whatsapp.verification_web._run_address_operation",
                   return_value=JsonResponse({"success": True, "pending": True}, status=202)) as service:
            self.assertEqual(self.post(self.address()).status_code, 202)
            self.pa.refresh_from_db()
            self.assertEqual(self.pa.state, REVIEW)
            with patch("accounts.views._kyc_state", return_value={
                    "address_verified": False, "address_verification_pending": True}):
                self.assertEqual(self.get().status_code, 202)
                self.assertEqual(self.post({"action": "status"}).status_code, 202)
                self.assertEqual(self.post({"action": "status"}, csrf=False).status_code, 403)
                self.assertEqual(self.get(client=Client(enforce_csrf_checks=True)).status_code, 403)
                self.assertEqual(self.post(self.address()).status_code, 410)
            with patch("accounts.views._kyc_state", return_value={
                    "address_verified": True, "address_verification_pending": False}):
                self.assertContains(self.post({"action": "status"}), "Address verified")
                self.assertEqual(self.post(self.address()).status_code, 410)
        service.assert_called_once()

    def test_pending_status_cannot_be_read_after_credential_revocation(self):
        self.unlock()
        with patch("whatsapp.verification_web._run_address_operation",
                   return_value=JsonResponse({"success": True, "pending": True}, status=202)):
            self.assertEqual(self.post(self.address()).status_code, 202)
        User.objects.filter(pk=self.user.pk).update(password="changed")
        self.assertEqual(self.post({"action": "status"}).status_code, 410)
        self.assertEqual(self.get().status_code, 410)

    def test_status_readback_rechecks_credentials_after_the_bank_call(self):
        self.unlock()
        User.objects.filter(pk=self.user.pk).update(address_verification_pending=True)

        def revoke_during_readback(user):
            User.objects.filter(pk=user.pk).update(password="changed-during-readback")
            return False

        with patch("wallet.address_verification.refresh_address_verification",
                   side_effect=revoke_during_readback):
            self.assertEqual(self.post({"action": "status"}).status_code, 410)

    def test_router_cancel_preserves_bank_request_already_pending_review(self):
        from .router import handle_inbound

        self.unlock()
        self.service.side_effect = None
        self.service.return_value = JsonResponse({"success": False, "pending": True}, status=202)
        data = self.address()
        data.pop("document")
        with patch("accounts.views.kyc_provider", return_value="wema"), \
                patch("accounts.views.wema.address_verify_live", return_value=True):
            self.assertEqual(self.post(data).status_code, 202)
        with patch("whatsapp.router.reply") as reply:
            handle_inbound(MSISDN, "cancel")
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, REVIEW)
        self.assertNotIn("Okay, cancelled", reply.call_args.args[1])
        self.service.assert_called_once()

    @override_settings(RATELIMIT_ENABLE=True)
    def test_existing_address_operation_rate_limit_is_shared(self):
        from common.ratelimit import opaque_cache_identifier

        self.unlock()
        key = "rl:kyc_address:" + opaque_cache_identifier("kyc_address", "127.0.0.1")
        cache.set(key, 10, 600)
        self.assertEqual(self.post(self.address()).status_code, 429)
        self.provider.assert_not_called()

    def test_non_https_or_non_origin_config_cannot_issue_links(self):
        for base in ("http://testserver", "https://testserver/path", "https://user@host", ""):
            with self.subTest(base=base), override_settings(ZITCH_LINKS={"API_BASE": base}):
                with self.assertRaises(ImproperlyConfigured):
                    start_verification(self.user, MSISDN, 3)


class AddressPageWhileUnavailableTests(TestCase):
    """While Tier 3 address verification is unavailable (the production default),
    no "Enter address" button is sent: it would open a PIN page and then a 503."""

    def test_no_button_and_the_reason_instead(self):
        from . import verification_web

        user = User.objects.create(username="t3-unavailable", phone="08011113333", tier=2)
        with patch.object(verification_web, "start_verification") as start, \
                patch("whatsapp.providers.send_cta_url") as button, \
                patch("whatsapp.router.reply", return_value={"success": True}) as reply:
            sent = verification_web.send_address_page_result(
                user, MSISDN, verification_web.TIER3_REFUSED_TEXT)
            delivered = verification_web.send_address_page(
                user, MSISDN, verification_web.TIER3_REFUSED_TEXT)
        start.assert_not_called()
        button.assert_not_called()
        self.assertIs(sent["address_page"], False)
        self.assertTrue(sent["success"])
        self.assertFalse(delivered)
        self.assertIn("temporarily unavailable", reply.call_args.args[1])
