import json

from django.core.cache import cache
from django.http import JsonResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from common.ratelimit import ratelimit


@override_settings(RATELIMIT_ENABLE=True)
class RateLimitResponseContractTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def tearDown(self):
        cache.clear()

    def test_rejection_has_stable_pre_execution_code(self):
        @ratelimit("response-contract-test", limit=1, window=60)
        def view(_request):
            return JsonResponse({"success": True})

        first = view(self.factory.post("/", REMOTE_ADDR="203.0.113.1"))
        rejected = view(self.factory.post("/", REMOTE_ADDR="203.0.113.1"))

        self.assertEqual(first.status_code, 200)
        self.assertEqual(rejected.status_code, 429)
        body = json.loads(rejected.content)
        self.assertEqual(body["code"], "rate_limited")
        self.assertNotIn("success", body)

    def test_one_ipv6_connection_is_one_caller(self):
        """It owns a whole /64: with one count for each address, it had as many tries as it liked."""
        @ratelimit("ipv6-test", limit=1, window=60)
        def view(_request):
            return JsonResponse({"success": True})

        def status(address):
            return view(self.factory.post("/", REMOTE_ADDR=address)).status_code

        self.assertEqual(status("2a02:c7c:1:2::1"), 200)
        self.assertEqual(status("2a02:c7c:1:2:ffff::9"), 429)
        self.assertEqual(status("2a02:c7c:1:3::1"), 200)
        # An IPv4 caller written as IPv6 is still that one IPv4 caller.
        self.assertEqual(status("::ffff:41.58.0.1"), 200)
        self.assertEqual(status("::ffff:41.58.0.2"), 200)
        self.assertEqual(status("41.58.0.1"), 429)
