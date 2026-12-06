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
