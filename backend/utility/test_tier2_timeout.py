"""A Tier 2 upgrade the bank received but did not answer in time is pending,
not refused: the bank may still upgrade the account."""
import threading
from unittest.mock import patch

import requests
from django.test import SimpleTestCase

from utility import wema


class Tier2TimeoutTests(SimpleTestCase):
    def call(self, exc):
        with patch.object(wema, "_product_live", return_value=True), \
                patch.object(wema, "_post", side_effect=exc):
            return wema.upgrade_tier2("0123456789", bvn="1" * 11, nin="2" * 11, live_image="x")

    def test_read_timeout_is_pending(self):
        res = self.call(requests.ReadTimeout())
        self.assertFalse(res["success"])
        self.assertTrue(res["pending"])

    def test_request_that_never_left_is_not_pending(self):
        for exc in (requests.ConnectTimeout(), requests.ConnectionError()):
            with self.subTest(exc=type(exc).__name__):
                self.assertFalse(self.call(exc)["pending"])


class LateAnswerTests(SimpleTestCase):
    """The customer waits for the usual time only; the one request stays open."""

    def setUp(self):
        self.enterContext(patch.object(wema, "_product_live", return_value=True))
        self.release, self.told, self.late = threading.Event(), threading.Event(), []
        self.addCleanup(self.release.set)

    def on_late(self, result):
        self.late.append(result)
        self.told.set()

    def send(self, answer, *, slow):
        def post(*_args, **options):
            self.options = options
            if slow:
                self.release.wait(10)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with patch.object(wema, "_post", side_effect=post) as sent, \
                patch.object(wema, "_upgrade_response", side_effect=lambda resp: resp), \
                patch.object(wema, "REQUEST_TIMEOUT", 0.05 if slow else 10):
            res = wema.upgrade_tier2("0123456789", bvn="1" * 11, nin="2" * 11,
                                     live_image="x", late=self.on_late)
            if slow:
                self.assertEqual(self.late, [])
                self.release.set()
                self.assertTrue(self.told.wait(10))
        self.assertEqual(sent.call_count, 1)
        return res

    def test_a_quick_answer_goes_straight_back(self):
        answer = {"success": True, "pending": False}
        self.assertEqual(self.send(answer, slow=False), answer)
        self.assertEqual(self.late, [])

    def test_a_slow_answer_is_pending_now_and_told_later(self):
        refusal = {"success": False, "pending": False, "message": "NIN does not match"}
        self.assertTrue(self.send(refusal, slow=True)["pending"])
        self.assertEqual(self.late, [refusal])
        self.assertEqual(self.options["timeout"], wema.TIER2_ANSWER_TIMEOUT)

    def test_still_no_answer_in_the_end_is_not_a_refusal(self):
        self.send(requests.ReadTimeout(), slow=True)
        self.assertTrue(self.late[0]["pending"])
