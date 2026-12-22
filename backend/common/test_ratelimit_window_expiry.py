"""A rate-limit window must always end.

Django's Redis cache answers incr() in two calls: EXISTS, then INCR. When the
window ended between them, INCR created the counter again with no expiry, and
nothing ever gave it one: the count grew past the limit and that bucket
answered 429 for good. A bucket is an IP address, which a mobile carrier shares
between many customers, or an account's failed sign-in count.
"""
import time
from unittest.mock import patch

from django.core.cache.backends.locmem import LocMemCache
from django.http import JsonResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from common.ratelimit import count_in_window, login_locked, note_login_failure, ratelimit


class RedisLikeCache(LocMemCache):
    """The in-memory cache with Redis's INCR, which creates a missing key and
    gives it no expiry. `window_ends_next` ends the window between the EXISTS
    and the INCR of the next incr() call."""

    window_ends_next = False

    def incr(self, key, delta=1, version=None):
        if self.window_ends_next:
            self.window_ends_next = False
            self.set(key, delta, timeout=None, version=version)
            return delta
        return super().incr(key, delta, version)


@override_settings(RATELIMIT_ENABLE=True)
class WindowExpiryTests(SimpleTestCase):
    def setUp(self):
        self.cache = RedisLikeCache("ratelimit-window-expiry", {})
        self.cache.clear()
        patcher = patch("common.ratelimit.cache", self.cache)
        patcher.start()
        self.addCleanup(patcher.stop)

    def later(self, seconds):
        return patch("django.core.cache.backends.locmem.time.time",
                     return_value=time.time() + seconds)

    def test_a_bucket_reopens_after_its_window_ended_mid_count(self):
        @ratelimit("window-expiry-test", limit=2, window=60)
        def view(_request):
            return JsonResponse({"success": True})

        def call():
            return view(RequestFactory().post("/", REMOTE_ADDR="203.0.113.9")).status_code

        self.cache.window_ends_next = True
        self.assertEqual([call(), call(), call()], [200, 200, 429])
        with self.later(61):
            self.assertEqual(call(), 200)

    def test_a_sign_in_lock_clears_after_its_window_ended_mid_count(self):
        self.cache.window_ends_next = True
        for _ in range(5):
            note_login_failure("ops", "operator", window=900)
        self.assertTrue(login_locked("ops", "operator"))
        with self.later(901):
            self.assertFalse(login_locked("ops", "operator"))

    def test_counting_does_not_extend_a_window(self):
        self.assertEqual(count_in_window("k", 60), 1)
        with self.later(59):
            self.assertEqual(count_in_window("k", 60), 2)
        with self.later(61):
            self.assertEqual(count_in_window("k", 60), 1)
