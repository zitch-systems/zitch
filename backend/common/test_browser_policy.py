"""What a browser may do with the pages this host serves (common.middleware).

The operator console keeps its login token in this origin's storage, so any page here
that runs somebody else's script could act as that operator.
"""
import re
from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from common.middleware import ADMIN_CSP, DEFAULT_CSP, NO_DEVICE_ACCESS
from wallet.tests import make_user
from whatsapp.models import ScanSession


class BrowserPolicyTests(TestCase):
    def setUp(self):
        cache.clear()

    def assertRunsOnlyItsOwnCode(self, response):
        """Every inline script and style carries the nonce the policy names."""
        policy, body = response["Content-Security-Policy"], response.content.decode()
        self.assertIn("default-src 'none'", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        for unsafe in ("unsafe-inline", "'unsafe-eval'", "http:", "https:", "*"):
            self.assertNotIn(unsafe, policy)
        nonce = re.search(r"script-src 'nonce-([^']{20,})'", policy).group(1)
        tags = re.findall(r"(?i)<(?:script|style)\b[^>]*>", body)
        self.assertTrue(tags)
        for tag in tags:
            self.assertIn(f'nonce="{nonce}"', tag)
        self.assertNotRegex(body, r"\son\w+=|\sstyle=")

    def test_a_response_with_no_policy_of_its_own_gets_the_strict_one(self):
        for path in ("/healthz", "/robots.txt", "/no-such-page", "/api/wallet_balance/", "/"):
            response = self.client.get(path)
            self.assertEqual(response["Content-Security-Policy"], DEFAULT_CSP, path)
            self.assertEqual(response["Permissions-Policy"], NO_DEVICE_ACCESS, path)

    def test_the_scanner_page_runs_only_its_own_code(self):
        customer, _ = make_user("08030000012", "scanner@zitch.test")
        ScanSession.objects.create(token="live", msisdn="2348030000012", user=customer,
                                   expires_at=timezone.now() + timedelta(minutes=5))
        for token, status in (("live", 200), ("gone", 410)):
            response = self.client.get(f"/scan/{token}")
            self.assertEqual(response.status_code, status)
            self.assertRunsOnlyItsOwnCode(response)
            self.assertIn("camera=(self)", response["Permissions-Policy"])
            self.assertIn("no-store", response["Cache-Control"])
        self.assertNotEqual(self.client.get("/scan/live")["Content-Security-Policy"],
                            self.client.get("/scan/live")["Content-Security-Policy"])

    def test_the_approval_pages_run_only_their_own_code(self):
        opened = self.client.get("/wa/approve/abc.DEF-1_2")
        self.assertRunsOnlyItsOwnCode(opened)
        self.assertIn("zitch://waapprove?token=abc.DEF-1_2", opened.content.decode())
        expired = self.client.get("/a/zzzzzz")
        self.assertEqual(expired.status_code, 404)
        self.assertRunsOnlyItsOwnCode(expired)

    def test_django_admin_runs_only_script_files_from_this_host(self):
        response = self.client.get("/admin/login/")
        self.assertEqual(response["Content-Security-Policy"], ADMIN_CSP)
        self.assertNotRegex(response.content.decode(), r"<script(?![^>]*(?:src=|application/json))")
        self.assertNotIn("script-src", ADMIN_CSP)          # so default-src 'self' covers it


class OldPublicPagesTests(TestCase):
    """Two copies of the old site and two app demos were served from this host. The
    demos ran React and Babel from unpkg.com."""

    def test_they_open_the_public_site(self):
        for path, target in (("/", ""), ("/console/", ""),
                             ("/prototype/", "/prototype"), ("/console/app/", "/prototype"),
                             ("/.well-known/security.txt", "/.well-known/security.txt")):
            for response in (self.client.get(path), self.client.head(path)):
                self.assertEqual((response.status_code, response["Location"]),
                                 (302, "https://zitch.ng" + target), path)

    @override_settings(ZITCH_LINKS={"WEBSITE": ""})
    def test_a_blank_setting_still_has_somewhere_to_go(self):
        self.assertEqual(self.client.get("/")["Location"], "https://zitch.ng")
