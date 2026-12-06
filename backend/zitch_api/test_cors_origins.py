"""Browser origins: production trusts first-party HTTPS origins only."""
import json
import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase, override_settings

from zitch_api.origins import (FIRST_PARTY_WEB_ORIGINS, cors_allowed_origins,
                               csrf_trusted_origins, normalize_origin)

BACKEND = Path(__file__).resolve().parents[1]
# The value render.yaml carried before this change, still possibly set in the
# dashboard of a service that is not Blueprint-synced.
LEGACY_RENDER_VALUE = ("https://zitch.ng,https://www.zitch.ng,http://localhost:8081,"
                       "http://localhost:19006,http://localhost:19000")


def _load_settings(*, debug: bool, cors: str, csrf: str, render_host: str = "") -> dict:
    """Import settings in a fresh interpreter, as a deployed process would."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DJANGO_", "CORS_", "CSRF_"))}
    env.pop("RENDER_EXTERNAL_HOSTNAME", None)
    env.pop("WEMA_FACE_CALLBACK_ORIGINS", None)
    env.update({
        "DJANGO_DEBUG": "true" if debug else "false",
        "DJANGO_SECRET_KEY": "x" * 50,
        # Parsed, never connected to: importing settings opens no connection.
        "DATABASE_URL": "postgres://zitch:unused@127.0.0.1:1/zitch",
        "DJANGO_REQUIRE_SHARED_CACHE": "false",
        "CORS_ALLOWED_ORIGINS": cors,
        "CSRF_TRUSTED_ORIGINS": csrf,
        "WEMA_FACE_VERIFY_URL": "https://face.example/verify",
    })
    if render_host:
        env["RENDER_EXTERNAL_HOSTNAME"] = render_host
    result = subprocess.run(
        [sys.executable, "-c",
         "import json; from zitch_api import settings as s; print(json.dumps({"
         "'cors': s.CORS_ALLOWED_ORIGINS, 'all': s.CORS_ALLOW_ALL_ORIGINS, "
         "'regex': s.CORS_ALLOWED_ORIGIN_REGEXES, 'csrf': s.CSRF_TRUSTED_ORIGINS}))"],
        cwd=BACKEND, env=env, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    data = json.loads(result.stdout.strip().splitlines()[-1])
    data["stderr"] = result.stderr
    return data


class ProductionSettingsOriginTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.prod = _load_settings(
            debug=False,
            cors=LEGACY_RENDER_VALUE + ",https://evil.onrender.com/path,https://*.onrender.com",
            csrf="https://api.zitch.ng,http://localhost:8081,https://*.zitch.ng",
            render_host="zitch-api-ry6y.onrender.com")

    def test_production_never_allows_every_origin_or_a_pattern(self):
        self.assertFalse(self.prod["all"])
        self.assertEqual(self.prod["regex"], [])

    def test_production_cors_is_first_party_and_face_verifier_only(self):
        self.assertEqual(self.prod["cors"], sorted({*FIRST_PARTY_WEB_ORIGINS, "https://face.example"}))
        for origin in ("http://localhost:8081", "http://localhost:19006",
                       "https://evil.onrender.com", "https://zitch-api-ry6y.onrender.com"):
            self.assertNotIn(origin, self.prod["cors"])

    def test_production_csrf_trusts_exact_https_origins_only(self):
        # The Render hostname is blocked by the origin guard in production, so it
        # is not trusted either.
        self.assertEqual(self.prod["csrf"], ["https://api.zitch.ng"])

    def test_ignored_entries_are_reported(self):
        self.assertRegex(self.prod["stderr"], r"ignoring \d+ CORS_ALLOWED_ORIGINS entries")
        self.assertRegex(self.prod["stderr"], r"ignoring \d+ CSRF_TRUSTED_ORIGINS entries")
        # Only a count is logged, never the configured values themselves.
        self.assertNotIn("http://localhost:8081", self.prod["stderr"])

    def test_operator_extra_https_origin_is_honoured_exactly(self):
        prod = _load_settings(debug=False, cors="https://ops.zitch.ng/", csrf="")
        self.assertIn("https://ops.zitch.ng", prod["cors"])
        self.assertNotIn("https://evil.zitch.ng", prod["cors"])

    def test_debug_allows_localhost_dev_servers(self):
        dev = _load_settings(debug=True, cors="http://localhost:8081",
                             csrf="http://localhost:8081,http://localhost:19006")
        self.assertTrue(dev["all"])
        self.assertIn("http://localhost:8081", dev["cors"])
        self.assertEqual(dev["csrf"], ["http://localhost:19006", "http://localhost:8081"])


class OriginHelperTests(SimpleTestCase):
    def test_normalize_accepts_exact_https_origins(self):
        self.assertEqual(normalize_origin("https://Zitch.NG/", allow_http=False), "https://zitch.ng")
        self.assertEqual(normalize_origin(" https://ops.zitch.ng:8443 ", allow_http=False),
                         "https://ops.zitch.ng:8443")

    def test_normalize_rejects_anything_but_an_exact_origin(self):
        for value in ("http://localhost:8081", "https://*.onrender.com", "*",
                      "https://zitch.ng/path", "https://zitch.ng?x=1", "https://u:p@zitch.ng",
                      "zitch.ng", "ftp://zitch.ng", "https://", "https://zitch.ng:99999", ""):
            with self.subTest(value=value):
                self.assertIsNone(normalize_origin(value, allow_http=False))

    def test_http_only_with_allow_http(self):
        self.assertEqual(normalize_origin("http://localhost:8081", allow_http=True),
                         "http://localhost:8081")

    def test_cors_list_in_production(self):
        origins, rejected = cors_allowed_origins(LEGACY_RENDER_VALUE, debug=False,
                                                 face_origins={"https://face.example"})
        self.assertEqual(origins, ["https://face.example", "https://www.zitch.ng", "https://zitch.ng"])
        self.assertEqual(len(rejected), 3)

    def test_render_host_trusted_only_when_reachable(self):
        self.assertEqual(csrf_trusted_origins("", debug=False, render_host="a.onrender.com",
                                              block_render_origin=True), ([], []))
        self.assertEqual(csrf_trusted_origins("", debug=False, render_host="a.onrender.com",
                                              block_render_origin=False),
                         (["https://a.onrender.com"], []))


class CorsResponseTests(SimpleTestCase):
    """django-cors-headers answers with the production list computed above."""

    PROD_ORIGINS, _ = cors_allowed_origins(LEGACY_RENDER_VALUE, debug=False,
                                           face_origins={"https://face.example"})

    def preflight(self, origin):
        return self.client.options(
            "/api/sigin/", HTTP_ORIGIN=origin, HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type")

    @override_settings(CORS_ALLOW_ALL_ORIGINS=False, CORS_ALLOWED_ORIGIN_REGEXES=[],
                       CORS_ALLOWED_ORIGINS=PROD_ORIGINS)
    def test_first_party_origin_is_allowed(self):
        response = self.preflight("https://zitch.ng")
        self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "https://zitch.ng")

    @override_settings(CORS_ALLOW_ALL_ORIGINS=False, CORS_ALLOWED_ORIGIN_REGEXES=[],
                       CORS_ALLOWED_ORIGINS=PROD_ORIGINS)
    def test_localhost_and_other_render_sites_are_refused(self):
        for origin in ("http://localhost:8081", "https://evil.onrender.com"):
            with self.subTest(origin=origin):
                self.assertNotIn("Access-Control-Allow-Origin", self.preflight(origin).headers)

    @override_settings(CORS_ALLOW_ALL_ORIGINS=False, CORS_ALLOWED_ORIGIN_REGEXES=[],
                       CORS_ALLOWED_ORIGINS=PROD_ORIGINS)
    def test_native_app_requests_without_origin_are_unaffected(self):
        response = self.client.post("/api/sigin/", data="{}", content_type="application/json")
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)
        self.assertNotEqual(response.status_code, 403)
