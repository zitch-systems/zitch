"""Tests for the go-live preflight command.

Hard gates (Wema keys, securityInfo, live host) fail the run with exit 1; a
fully-configured environment reports GO. Soft checks (email, SMS,
cards) only fail the run under --strict.
"""
import os
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import Client, TestCase, override_settings

from utility import wema

_LIVE_DIAG = {"base_url": "https://api.alat.ng", "channel_id_set": True,
              "wallet_key_set": True, "security_info_set": True, "wema_live": True,
              "simulation": False, "status": "configured", "hint": "",
              "product_keys_set": {"wallet": True, "airtime": True}}
_EMAIL_OK = {"ok": True, "config": {"sender_domain": "zitch.ng"}}
_EMAIL_WARN = {"ok": False, "hint": "sender domain not verified"}
# Legacy local names retained so the individual test contexts below stay compact;
# they now represent the email soft-check, not the retired VTU provider.
_VTU_OK = _EMAIL_OK
_VTU_EMPTY = _EMAIL_WARN
_SAFE_CALLBACKS = {
    "CALLBACK_TOKEN": "x" * 40, "CALLBACK_TOKEN_PREV": "",
    "CALLBACK_ENFORCE_IPS": True, "CALLBACK_IPS": ["135.236.18.76"],
    "AUTH_REQUIRE_SECURITY_INFO": True,
}

_PROBE = "utility.providers.email_probe"
_DIAG = "utility.wema.wema_diagnostics"


def _run(*args):
    out = StringIO()
    code = 0
    try:
        call_command("wema_preflight", *args, stdout=out)
    except SystemExit as exc:
        code = exc.code
    return out.getvalue(), code


@override_settings(RESEND={"API_KEY": "re_x", "FROM_EMAIL": "x"},
                   TERMII={"API_KEY": "tk_x"}, CARD_ISSUER={"API_KEY": "ci_x"},
                   WEMA=_SAFE_CALLBACKS)
class PreflightObservedCallbackTests(TestCase):
    """The allowlist config check only proves the list is non-empty — and it has a
    non-empty DEFAULT. These cover the case it cannot see: enforcement on, and every
    real callback refused because the resolved source can never match."""

    def _record(self, ip, outcome):
        from whatsapp.models import WebhookEvent
        WebhookEvent.objects.create(source="wema.account", outcome=outcome,
                                    remote_ip=ip, http_status=200)

    def test_never_having_received_a_callback_warns_rather_than_verifying(self):
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("Callback source IPs observed", out)
        self.assertIn("UNVERIFIED", out)

    def test_every_callback_refused_by_the_allowlist_blocks_go_live(self):
        from whatsapp.models import WebhookEvent
        for _ in range(3):
            self._record("10.30.1.250", WebhookEvent.REJECTED_IP)
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("the rail is dead", out)
        self.assertIn("NOT READY", out)
        self.assertEqual(code, 1)

    def test_a_real_accepted_public_callback_satisfies_the_gate(self):
        from whatsapp.models import WebhookEvent
        self._record("135.236.18.76", WebhookEvent.ACCEPTED)
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run("--launch-scope", "core")
        self.assertIn("accepted from 1 public source(s)", out)
        self.assertNotIn("NOT READY", out)

    def test_accepted_only_from_a_private_hop_still_blocks(self):
        # The exact production shape: callbacks "accepted" while enforcement was off,
        # all recorded against the platform's internal address. Turning enforcement on
        # would refuse every one of them, so this must not read as verified.
        from whatsapp.models import WebhookEvent
        self._record("10.30.1.250", WebhookEvent.ACCEPTED)
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("cannot match these", out)
        self.assertEqual(code, 1)


@override_settings(RESEND={"API_KEY": "re_x", "FROM_EMAIL": "x"},
                   TERMII={"API_KEY": "tk_x"}, CARD_ISSUER={"API_KEY": "ci_x"},
                   WEMA=_SAFE_CALLBACKS)
class PreflightGoTests(TestCase):
    def test_legacy_unspecified_electricity_is_not_reported_as_routable(self):
        from utility.models import WemaBiller

        WemaBiller.objects.create(service_id="ikeja-electric", package_id="49")
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_OK):
            out, _code = _run()
        self.assertIn("no valid variant mappings", out)

    def test_only_routable_variants_are_counted(self):
        from utility.models import WemaBiller

        for service_id, meter_type, package_id, active in (
            ("ikeja-electric", "prepaid", "1043", True),
            ("ikeja-electric", "postpaid", "1411", True),
            ("ikeja-electric", "", "49", True),
            ("eko-electric", "prepaid", "1556", False),
            ("eko-electric", "postpaid", "", True),
            ("bet9ja-betting", "", "91", True),
            ("bet9ja-betting", "prepaid", "92", True),
        ):
            WemaBiller.objects.create(service_id=service_id, meter_type=meter_type,
                                      package_id=package_id, active=active)
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_OK):
            out, _code = _run()
        self.assertIn("3 routable variant(s) mapped", out)

    def test_all_pass_is_go(self):
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run("--launch-scope", "core")
        self.assertIn("RESULT: GO", out)
        # Asserted line by line because a scope-qualified GO may still include soft
        # warnings: a soft check silently flipping to WARN must not pass unnoticed.
        # The SMS rail is named because the class keys it above, and an override for
        # a setting that no longer exists is a no-op Django does not complain about.
        self.assertIn("SMS (termii): keyed", out)
        self.assertNotIn("NOT READY", out)
        self.assertEqual(code, 0)

    def test_soft_warn_alone_is_go_without_strict(self):
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_EMPTY):
            out, code = _run("--launch-scope", "core")
        self.assertIn("RESULT: GO — launch_scope=core", out)
        self.assertEqual(code, 0)

    def test_strict_fails_on_soft_warn(self):
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_EMPTY):
            out, code = _run("--strict", "--launch-scope", "core")
        self.assertIn("NOT READY (strict)", out)
        self.assertEqual(code, 1)


@override_settings(RESEND={"API_KEY": "re_x", "FROM_EMAIL": "x"},
                   TERMII={"API_KEY": "tk_x"}, CARD_ISSUER={"API_KEY": "ci_x"},
                   WEMA=_SAFE_CALLBACKS)
class PreflightLaunchScopeTests(TestCase):
    def run_with_capabilities(self, available, *args):
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), \
             mock.patch(_PROBE, return_value=_VTU_OK), \
             mock.patch("common.products.product_available", return_value=available):
            return _run(*args)

    def test_default_full_scope_fails_when_products_are_unavailable(self):
        out, code = self.run_with_capabilities(False)

        self.assertEqual(code, 1)
        self.assertIn("launch_scope: full", out)
        self.assertIn("Full launch product capabilities", out)
        for capability in ("fixed savings", "loans", "FX conversion",
                           "airtime-to-cash", "card top-ups"):
            self.assertIn(capability, out)
        self.assertIn("RESULT: NOT READY — launch_scope=full", out)
        self.assertNotIn("RESULT: GO", out)

    def test_core_scope_reports_exclusions_and_qualifies_go(self):
        out, code = self.run_with_capabilities(False, "--launch-scope", "core")

        self.assertEqual(code, 0)
        self.assertIn("launch_scope: core", out)
        self.assertIn("[INFO] SCOPE Core launch exclusions", out)
        for capability in ("fixed savings", "loans", "FX conversion",
                           "airtime-to-cash", "card top-ups"):
            self.assertIn(capability, out)
        self.assertIn("must remain disabled", out)
        self.assertIn("RESULT: GO — launch_scope=core", out)
        self.assertIn("Tier 2 and Tier 3 upgrades are outside", out)
        self.assertIn("a core GO does not certify higher tiers", out)
        self.assertIn("Tier 3 requires bank completion tied to the submitted address and request", out)
        self.assertNotIn("Full launch product capabilities", out)
        self.assertNotIn("[FAIL] GATE Tier 3", out)

    def test_full_scope_can_pass_capability_gate_only_when_all_are_available(self):
        # Isolate the product capability gate from both KYC capability gates.
        with mock.patch("utility.management.commands.wema_preflight.tier2_face_available", return_value=True), \
                mock.patch("utility.management.commands.wema_preflight.tier3_address_capability",
                           return_value={"tier3_address_available": True}):
            out, code = self.run_with_capabilities(True)

        self.assertEqual(code, 0)
        self.assertIn("[PASS] GATE Full launch product capabilities", out)
        self.assertIn("RESULT: GO — launch_scope=full", out)

    @override_settings(PREMBLY={"API_KEY": "configured-key", "APP_ID": "configured-app"})
    def test_full_scope_cannot_pass_without_actual_tier2_session_adapter(self):
        out, code = self.run_with_capabilities(True)
        self.assertEqual(code, 1)
        self.assertIn("[FAIL] GATE Tier 2 provider-verified live session", out)
        self.assertIn("Prembly SDK session verification is not implemented", out)
        self.assertIn("RESULT: NOT READY — launch_scope=full", out)
        self.assertNotIn("RESULT: GO", out)

    def test_full_scope_cannot_pass_without_the_bank_address_service(self):
        with mock.patch("utility.management.commands.wema_preflight.tier2_face_available", return_value=True), \
                mock.patch("utility.wema.address_verify_live", return_value=False):
            out, code = self.run_with_capabilities(True)
        self.assertEqual(code, 1)
        self.assertIn("[PASS] GATE Tier 2 provider-verified live session", out)
        self.assertIn("[FAIL] GATE Tier 3 bank address completion correlation", out)
        self.assertIn("an account-level Completed status cannot certify Tier 3", out)
        self.assertIn("RESULT: NOT READY — launch_scope=full", out)
        self.assertNotIn("RESULT: GO", out)

    def test_tier3_gate_passes_while_the_bank_address_service_is_live(self):
        # 20 Dec 2026: Tier 3 is open again; the gate follows the bank's service.
        with mock.patch("utility.management.commands.wema_preflight.tier2_face_available", return_value=True), \
                mock.patch("utility.wema.address_verify_live", return_value=True):
            out, _code = self.run_with_capabilities(True)
        self.assertIn("[PASS] GATE Tier 3 bank address completion correlation", out)
        self.assertIn("key presence does not certify Tier 3 address completion", out)


@override_settings(
    CARD_PROVIDER="issuer",
    RESEND={"API_KEY": "re_x", "FROM_EMAIL": "x"},
    TERMII={"API_KEY": "tk_x"},
    WEMA=_SAFE_CALLBACKS,
)
class CardIssuerPreflightTests(TestCase):
    def run_with_issuer(self, issuer):
        with override_settings(CARD_ISSUER=issuer), \
                mock.patch(_DIAG, return_value=_LIVE_DIAG), \
                mock.patch(_PROBE, return_value=_VTU_OK):
            return _run()

    def test_staged_key_with_disabled_gate_warns(self):
        out, _code = self.run_with_issuer({
            "API_KEY": "issuer-key",
            "BASE_URL": "https://issuer.invalid",
            "LIVE_ENABLED": False,
        })
        self.assertIn("Card issuer", out)
        self.assertIn("not live", out)

    def test_fully_enabled_issuer_passes(self):
        out, _code = self.run_with_issuer({
            "API_KEY": "issuer-key",
            "BASE_URL": "https://issuer.invalid",
            "LIVE_ENABLED": True,
        })
        self.assertIn("Card issuer", out)
        self.assertIn("live gate, key and base URL configured", out)


@override_settings(WEMA=_SAFE_CALLBACKS)
class PreflightGateTests(TestCase):
    def test_missing_security_info_blocks_go_live(self):
        diag = dict(_LIVE_DIAG, security_info_set=False)
        with mock.patch(_DIAG, return_value=diag), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("NOT READY", out)
        self.assertIn("securityInfo", out)
        self.assertEqual(code, 1)

    def test_short_security_info_blocks_go_live(self):
        diag = dict(_LIVE_DIAG, security_info_strong=False)
        with mock.patch(_DIAG, return_value=diag), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("at least 32 characters", out)
        self.assertEqual(code, 1)

    @override_settings(VAS_PROVIDER="wema")
    def test_explicit_wema_vas_requires_an_airtime_capable_key(self):
        """With neither a dedicated airtime key nor a wallet key, go-live is blocked.

        Selling airtime with no key that can authenticate the product debits
        customers for calls APIM will reject, so this stays a hard gate.
        """
        diag = dict(_LIVE_DIAG,
                    product_keys_set={"wallet": False, "airtime": False})
        with mock.patch(_DIAG, return_value=diag), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("WEMA_AIRTIME_KEY", out)
        self.assertEqual(code, 1)

    @override_settings(VAS_PROVIDER="wema")
    def test_wallet_key_alone_satisfies_airtime_when_the_subscription_covers_it(self):
        """The gate mirrors wema._sub_key instead of demanding an unnecessary env var.

        Airtime and Data sit under this tenant's Wallet Services subscription, so a
        deployment with only WEMA_WALLET_KEY set is correctly configured — failing it
        would block a go-live that works.
        """
        self.assertIn("airtime", wema._WALLET_COVERED)
        diag = dict(_LIVE_DIAG,
                    product_keys_set={"wallet": True, "airtime": False})
        with mock.patch(_DIAG, return_value=diag), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("covered by the Wallet Services key", out)

    @override_settings(
        VAS_PROVIDER="wema",
        WEMA={
            **_SAFE_CALLBACKS,
            "BASE_URL": "https://api.alat.ng",
            "CHANNEL_ID": "chan-1",
            "KEYS": {"wallet": "wallet-key", "airtime": "airtime-key"},
            "SIMULATION": False,
            "VAS_STATUS_LEGEND": "1=success 2=pending",
        },
    )
    def test_preflight_does_not_pass_a_one_sided_vas_legend(self):
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), \
             mock.patch(_PROBE, return_value=_VTU_OK), \
             mock.patch("utility.wema.vas_status_entitlement", return_value=(True, "")):
            out, _code = _run()
        self.assertIn("VAS status legend (airtime)", out)
        self.assertIn("must map both an unambiguous success and failed outcome", out)

    @override_settings(
        WEMA={
            **_SAFE_CALLBACKS,
            "BASE_URL": "https://api.alat.ng",
            "CHANNEL_ID": "chan-1",
            "KEYS": {
                "wallet": "wallet-key",
                "airtime": "airtime-key",
                "remita": "remita-key",
            },
            "SIMULATION": False,
            "VAS_STATUS_LEGEND": "200=success 400=failed",
            "REMITA_STATUS_LEGEND": "200=success 400=failed",
        },
    )
    def test_preflight_reports_live_remita_as_blocked_manual_only(self):
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), \
             mock.patch(_PROBE, return_value=_VTU_OK), \
             mock.patch("utility.wema.vas_status_entitlement", return_value=(True, "")):
            out, _code = _run()

        self.assertIn("Remita automated settlement", out)
        self.assertIn("BLOCKED before debit", out)

    @override_settings(CARD_PROVIDER="wema", WEMA={**_SAFE_CALLBACKS, "CARD_PRODUCT_KEY": ""})
    def test_wema_cards_require_subscription_and_product_id(self):
        diag = dict(_LIVE_DIAG, product_keys_set={"wallet": True, "card": True})
        with mock.patch(_DIAG, return_value=diag), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("WEMA_CARD_PRODUCT_KEY", out)
        self.assertEqual(code, 1)

    @override_settings(WEMA={**_SAFE_CALLBACKS, "CALLBACK_ENFORCE_IPS": False})
    def test_callback_ip_allowlist_is_a_hard_gate(self):
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("Callback source IP allowlist", out)
        self.assertEqual(code, 1)

    def test_sandbox_host_blocks(self):
        diag = dict(_LIVE_DIAG, base_url="https://apiplayground.alat.ng")
        with mock.patch(_DIAG, return_value=diag), mock.patch(_PROBE, return_value=_VTU_OK):
            out, code = _run()
        self.assertIn("NOT READY", out)
        self.assertIn("sandbox", out)
        self.assertEqual(code, 1)

    def test_unkeyed_env_blocks(self):
        diag = {"base_url": "https://apiplayground.alat.ng", "channel_id_set": False,
                "wallet_key_set": False, "security_info_set": False, "wema_live": False,
                "simulation": False, "status": "keys_incomplete", "hint": "set keys"}
        with mock.patch(_DIAG, return_value=diag), \
             mock.patch(_PROBE, return_value={"config": {"live": False}}):
            out, code = _run()
        self.assertIn("NOT READY", out)
        self.assertEqual(code, 1)


class PreflightOverHttpTests(TestCase):
    """The go-live gate was reachable only from a shell, and the deploys that most
    need it are the ones without one (Render's free tier has none). Same command,
    same wording, same exit status — over the diagnostic bearer token."""

    def setUp(self):
        self.client = Client()
        self._patch = mock.patch.dict(os.environ, {"DIAG_TOKEN": "diag-token-0123456789abcdef0123456789"})
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _get(self, qs="", token="diag-token-0123456789abcdef0123456789"):
        return self.client.get(f"/preflight{qs}", HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_requires_the_diagnostic_token(self):
        self.assertEqual(self.client.get("/preflight").status_code, 404)
        self.assertEqual(self._get(token="wrong").status_code, 404)

    def test_a_failing_gate_answers_503_with_the_report(self):
        # SystemExit(1) is how the command says NOT READY; it must not read as a crash.
        with mock.patch(_DIAG, return_value=dict(_LIVE_DIAG, wema_live=False)), \
             mock.patch(_PROBE, return_value=_VTU_OK):
            res = self._get()
        self.assertEqual(res.status_code, 503)
        body = res.json()["preflight"]
        self.assertFalse(body["ready"])
        self.assertTrue(any("NOT READY" in line for line in body["report"]))
        self.assertNotIn("error", body)          # a failing gate is not an error

    def test_strict_is_passed_through(self):
        with mock.patch(_DIAG, return_value=_LIVE_DIAG), \
             mock.patch(_PROBE, return_value=_VTU_EMPTY):
            strict = self._get("?strict=1")
        self.assertTrue(strict.json()["preflight"]["strict"])
        self.assertFalse(strict.json()["preflight"]["ready"])

    def test_a_broken_preflight_is_not_a_passing_preflight(self):
        with mock.patch(_DIAG, side_effect=RuntimeError("boom")):
            res = self._get()
        self.assertEqual(res.status_code, 503)
        body = res.json()["preflight"]
        self.assertFalse(body["ready"])
        self.assertIn("RuntimeError", body["error"])

    def test_launch_scope_is_validated_and_passed_through(self):
        with mock.patch("django.core.management.call_command") as command:
            res = self._get("?launch_scope=core")

        self.assertEqual(res.status_code, 200)
        body = res.json()["preflight"]
        self.assertTrue(body["ready"])
        self.assertEqual(body["launch_scope"], "core")
        self.assertEqual(command.call_args.kwargs["launch_scope"], "core")

    def test_invalid_launch_scope_is_a_non_cacheable_bad_request(self):
        with mock.patch("django.core.management.call_command") as command:
            res = self._get("?launch_scope=everything")

        self.assertEqual(res.status_code, 400)
        self.assertIn("no-store", res["Cache-Control"])
        self.assertIn("launch_scope", res.json()["detail"])
        command.assert_not_called()


@override_settings(RESEND={"API_KEY": "re_x", "FROM_EMAIL": "x"},
                   TERMII={"API_KEY": "tk_x"}, CARD_ISSUER={"API_KEY": "ci_x"},
                   WEMA=_SAFE_CALLBACKS)
class PreflightTotpKeyTests(TestCase):
    """Operator MFA secrets fall back to DJANGO_SECRET_KEY when no dedicated key
    is set — the same fallback the securityInfo check refuses, with a worse
    failure (every enrolled operator locked out of the portal, unrecoverably).
    Reported as a WARN, not a gate: the fix is to set a key before enrolment, and
    failing an existing deployment would not undo the binding."""

    @override_settings(TOTP_ENCRYPTION_KEYS=[])
    def test_unset_totp_key_is_reported(self):
        with mock.patch(_DIAG, return_value=dict(_LIVE_DIAG)), \
             mock.patch(_PROBE, return_value=_VTU_OK):
            out, _ = _run()
        self.assertIn("TOTP_ENCRYPTION_KEYS is unset", out)

    @override_settings(TOTP_ENCRYPTION_KEYS=["a-dedicated-operator-totp-key-value"])
    def test_a_dedicated_key_passes(self):
        with mock.patch(_DIAG, return_value=dict(_LIVE_DIAG)), \
             mock.patch(_PROBE, return_value=_VTU_OK):
            out, _ = _run()
        self.assertNotIn("TOTP_ENCRYPTION_KEYS is unset", out)
        self.assertIn("independent of DJANGO_SECRET_KEY", out)

    @override_settings(TOTP_ENCRYPTION_KEYS=[])
    def test_it_does_not_block_go_live_on_its_own(self):
        with mock.patch(_DIAG, return_value=dict(_LIVE_DIAG)), \
             mock.patch(_PROBE, return_value=_VTU_OK):
            _, code = _run("--launch-scope", "core")
        self.assertEqual(code, 0)


class NonProductionFaceVerifierIsRefusedTests(TestCase):
    """ALAT's non-production face verifiers answer happily and prove nothing about a
    real person, so pointing at one must fail go-live rather than quietly pass.

    The check used to look for "-dev." alone. The moment Wema moved us to
    face-verification-pilot it stopped applying — a different hostname, the identical
    problem — and the preflight went green on a verifier that decides nothing. That
    is the exact shape of thing this check exists to catch, so it now recognises the
    whole family of non-production names.
    """

    def _nonprod(self, url: str) -> bool:
        from utility.wema import face_verify_on_nonprod_host
        with override_settings(WEMA={"FACE_VERIFY_URL": url}):
            return face_verify_on_nonprod_host()

    def test_the_pilot_verifier_is_not_production(self):
        # The regression: this returned False and the preflight reported "live verifier".
        self.assertTrue(self._nonprod("https://face-verification-pilot.azurewebsites.net/"))

    def test_the_dev_verifier_is_still_caught(self):
        self.assertTrue(self._nonprod("https://face-verification-dev.azurewebsites.net/"))

    def test_other_non_production_names_are_caught(self):
        for host in ("uat", "test", "sandbox", "staging"):
            with self.subTest(host=host):
                self.assertTrue(
                    self._nonprod(f"https://face-verification-{host}.azurewebsites.net/"))

    def test_the_production_verifier_passes(self):
        # The check must not be so broad that the real host can never go live.
        self.assertFalse(self._nonprod("https://face-verification.azurewebsites.net/"))

    def test_the_report_names_the_host_it_found(self):
        # "the DEV verifier" sent whoever read it looking for a -dev URL they no
        # longer had. The line has to say which host is actually configured.
        from utility.management.commands.wema_preflight import _face_host
        with override_settings(
                WEMA={"FACE_VERIFY_URL": "https://face-verification-pilot.azurewebsites.net/"}):
            self.assertEqual(_face_host(), "face-verification-pilot.azurewebsites.net")


@override_settings(DEBUG=False, TESTING=False, WEMA_PARTNERSHIP_MODE="active")
class WemaCutoverPreflightGateTests(TestCase):
    """No historical key or healthy diagnostics can authorize live banking."""

    def test_production_without_cutover_approval_is_not_ready(self):
        with override_settings(WEMA_CUTOVER_APPROVED=False), \
             mock.patch(_DIAG, return_value=_LIVE_DIAG):
            report, exit_code = _run("--launch-scope", "core")
        self.assertEqual(exit_code, 1)
        self.assertIn("[FAIL] GATE Wema Partnership cutover approval", report)

    def test_explicit_approval_unblocks_only_its_own_gate(self):
        with override_settings(WEMA_CUTOVER_APPROVED=True), \
             mock.patch(_DIAG, return_value=_LIVE_DIAG):
            report, _exit_code = _run("--launch-scope", "core")
        self.assertIn("[PASS] GATE Wema Partnership cutover approval", report)

    def test_archived_mode_remains_blocked_even_after_approval(self):
        with override_settings(WEMA_CUTOVER_APPROVED=True, WEMA_PARTNERSHIP_MODE="archived"), \
             mock.patch(_DIAG, return_value=_LIVE_DIAG):
            report, exit_code = _run("--launch-scope", "core")
        self.assertEqual(exit_code, 1)
        self.assertIn("[FAIL] GATE Wema Partnership cutover approval", report)
