"""No route answers a stranger, or a customer on a staff route, unless it is meant to.

Every route is called without signing in, and it has to refuse. A new endpoint that forgets
@require_user fails here, and opening one up is a decision someone writes down in PUBLIC.
"""
import json
import re
from unittest.mock import patch

import requests
from django.conf import settings
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import URLResolver, get_resolver

from accounts.models import AccessToken, User

PUBLIC = {
    # Signing in, signing up and getting back in: nobody has a session yet.
    "/api/sigin/", "/api/phone_verification/", "/api/verify_otp/", "/api/resend_verify_otp/",
    "/api/password/forgot/", "/api/password/reset/", "/api/admin/login", "/api/ops/login/",
    "/admin/login/", "/admin/logout/",
    # Price lists and choices shown before signing in. None of it is about a person.
    "/api/betting/list/", "/api/convert/fx/", "/api/convert/rates/", "/api/exams/list/", "/api/savings/rates/",
    "/api/transfers/banks/", "/api/utility/get_cable_plans/", "/api/utility/get_cable_plans_price/",
    "/api/utility/get_data_plans/", "/api/utility/get_data_plans_price/",
    # Pages, and addresses that only send people to zitch.ng or to a sign-in page.
    "/", "/prototype/", "/console/", "/console/app/", "/console/portal/", "/portal/", "/favicon.ico", "/robots.txt",
    "/.well-known/security.txt", "/healthz", "/readyz",
    # One-time links sent to one customer. The code in the address is the key, and a wrong one finds nothing.
    "/a/<str:code>", "/wa/approve/<str:token>", "/scan/<str:token>", "/scan/<str:token>/frame",
    "/kyc/liveness/", "/kyc/face/complete/",
    # Where the bank's face check returns the customer's browser. "state" is the key.
    "/webhooks/wema/face", "/webhooks/wema/face/", "/webhooks/wema/face/<str:state>", "/webhooks/wema/face/<str:state>/",
    # Not there (404) without the operator's key, or outside a test system.
    "/preflight", "/preflight/", "/sms-diagnose", "/sms-diagnose/", "/wema-diagnose", "/wema-diagnose/",
    "/wema-callbacks-diagnose", "/wema-callbacks-diagnose/", "/whatsapp-diagnose", "/whatsapp-diagnose/",
    "/api/dev/simulate-deposit/", "/api/dev/simulate-kyc/",
}
STAFF = ("/admin/", "/api/admin/", "/api/ops/")


def routes():
    """Every route as (pattern, an address that matches it)."""
    def walk(patterns, prefix=""):
        for p in patterns:
            if isinstance(p, URLResolver):
                yield from walk(p.url_patterns, prefix + str(p.pattern))
            else:
                yield prefix + str(p.pattern)

    for pattern in walk(get_resolver().url_patterns):
        address = re.sub(r"\(\?P<\w+>[^)]*\)|<(?:\w+:)?\w+>", "1", pattern)
        yield "/" + pattern, "/" + re.sub(r"[\^$]|\\Z", "", address)


@override_settings(  # as in production, where each webhook has its secret
    WEMA={**settings.WEMA, "CALLBACK_TOKEN": "the-real-token"},
    WHATSAPP={**settings.WHATSAPP, "APP_SECRET": "the-real-secret"},
    MONO={**settings.MONO, "WEBHOOK_SECRET": "the-real-secret"})
class RouteAccessTests(TestCase):
    def open_routes(self, chosen, **signed_in):
        """{route: what it said} for each chosen route that does not refuse."""
        client, found = Client(raise_request_exception=False), {}
        with patch("requests.sessions.Session.request", side_effect=requests.ConnectionError("no network in tests")):
            for route, address in routes():
                if not chosen(route):
                    continue
                for method in ("get", "post"):
                    cache.clear()  # a rate limit must not stand in for a refusal
                    body = {"data": json.dumps({}), "content_type": "application/json"} if method == "post" else {}
                    res = getattr(client, method)(address, **body, **signed_in)
                    to_sign_in = res.status_code == 302 and res["Location"].startswith("/admin/login/")
                    if res.status_code not in (401, 403, 405) and not to_sign_in:
                        found.setdefault(route, []).append(f"{method} {res.status_code}")
        return found

    def test_a_stranger_is_refused_everywhere_else(self):
        found = self.open_routes(lambda route: True)
        self.assertEqual({r: s for r, s in found.items() if r not in PUBLIC}, {},
                         "These answer someone who has not signed in. Add @require_user, or list them in PUBLIC with the reason.")
        self.assertEqual(PUBLIC - set(found), set(), "These are no longer open. Take them out of PUBLIC.")

    def test_a_customer_is_refused_on_staff_routes(self):
        user = User.objects.create_user(username="08030000001", phone="08030000001", password="x-Local-only-1")
        found = self.open_routes(lambda route: route.startswith(STAFF), HTTP_AUTHORIZATION=f"Bearer {AccessToken.issue(user)}")
        self.assertEqual(set(found), {r for r in PUBLIC if r.startswith(STAFF)})
