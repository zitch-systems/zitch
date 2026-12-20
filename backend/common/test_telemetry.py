"""Bank callback tokens must never reach error telemetry."""
from django.test import SimpleTestCase

from common.telemetry import scrub_event, scrub_text

TOKEN = "kT9vQ2xZ7mWp4LrA8sYd"


class ScrubTests(SimpleTestCase):
    def test_every_token_bearing_callback_path_is_filtered(self):
        for kind in ("account", "authorize", "transaction", "notification", "address", "face"):
            url = f"https://api.zitch.ng/webhooks/wema/{kind}/{TOKEN}/?x=1"
            self.assertEqual(scrub_text(url),
                             f"https://api.zitch.ng/webhooks/wema/{kind}/[Filtered]/?x=1")

    def test_other_urls_are_left_alone(self):
        for url in ("https://api.zitch.ng/api/transfers/send/",
                    "https://api.zitch.ng/webhooks/wema/face", None, 42):
            self.assertEqual(scrub_text(url), url)

    def test_the_event_request_transaction_and_breadcrumbs_are_scrubbed(self):
        event = {
            "request": {"url": f"https://api.zitch.ng/webhooks/wema/transaction/{TOKEN}"},
            "transaction": f"/webhooks/wema/transaction/{TOKEN}",
            "breadcrumbs": {"values": [
                {"message": f"POST /webhooks/wema/account/{TOKEN}",
                 "data": {"url": f"https://api.zitch.ng/webhooks/wema/account/{TOKEN}"}},
                "not-a-dict",
            ]},
        }
        out = scrub_event(event)
        self.assertNotIn(TOKEN, str(out))
        self.assertIn("[Filtered]", out["request"]["url"])

    def test_a_malformed_event_is_returned_not_dropped(self):
        event = {"request": "odd", "breadcrumbs": 7}
        self.assertIs(scrub_event(event), event)


class LinkTokenScrubTests(SimpleTestCase):
    def test_one_time_link_tokens_are_scrubbed_from_log_text(self):
        for line in ("Service Unavailable: /wa/verify/eyJwIjo1ODgs:1xe",
                     "Not Found: /wa/face/abc.def", "Forbidden: /wa/approve/tok123",
                     "Gone: /scan/qrtoken", "Not Found: /a/Code123", "Not Found: /s/Short1"):
            with self.subTest(line=line):
                out = scrub_text(line)
                self.assertIn("[Filtered]", out)
                self.assertNotIn(line.rsplit("/", 1)[1], out)

    def test_other_paths_are_left_alone(self):
        for line in ("GET /api/wallet/balance/", "Not Found: /static/a/b.css", "x/a/y"):
            self.assertEqual(scrub_text(line), line)
