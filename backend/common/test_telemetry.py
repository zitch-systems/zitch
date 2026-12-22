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
                    "https://api.zitch.ng/webhooks/wema/face", None, 42,
                    "https://api.zitch.ng/api/s/keep", "GET /api/a/keep HTTP/1.1",
                    "/static/portal/build/admin.js"):
            self.assertEqual(scrub_text(url), url)

    def test_the_customer_link_tokens_are_filtered(self):
        # The one-time WhatsApp links: Django's own 5xx line for them used to
        # print the live link ("Service Unavailable: /wa/verify/<token>").
        for path in ("/wa/verify/", "/wa/approve/", "/wa/face/", "/scan/", "/a/", "/s/"):
            for text in (f"Service Unavailable: {path}{TOKEN}",
                         f"https://api.zitch.ng{path}{TOKEN}?x=1",
                         f"{path}{TOKEN}"):
                scrubbed = scrub_text(text)
                self.assertNotIn(TOKEN, scrubbed, text)
                self.assertIn(path + "[Filtered]", scrubbed, text)
        self.assertEqual(scrub_text(f"/scan/{TOKEN}/frame"), "/scan/[Filtered]/frame")

    def test_a_5xx_line_for_a_link_page_reaches_the_log_without_its_token(self):
        import logging

        from common.logging import RedactingFormatter

        record = logging.LogRecord(
            "django.request", logging.ERROR, __file__, 1,
            "Service Unavailable: %s", (f"/wa/verify/{TOKEN}:1xeshh:sig",), None)
        line = RedactingFormatter("%(message)s").format(record)
        self.assertNotIn(TOKEN, line)
        self.assertIn("/wa/verify/[Filtered]", line)

    def test_the_access_log_and_the_app_log_hide_the_same_links(self):
        import importlib.util
        import logging

        from django.conf import settings

        spec = importlib.util.spec_from_file_location(
            "gunicorn_conf_for_telemetry", str(settings.BASE_DIR / "gunicorn.conf.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for path in ("/webhooks/wema/account/", "/webhooks/wema/face/", "/wa/approve/",
                     "/wa/verify/", "/wa/face/", "/scan/", "/a/", "/s/"):
            line = f"GET {path}{TOKEN} HTTP/1.1"
            self.assertNotIn(TOKEN, module._CREDENTIAL_PATH.sub(r"\1[redacted]", line), path)
            self.assertNotIn(TOKEN, scrub_text(line), path)
            # The browser asks for the favicon of a link page with the link in Referer.
            record = logging.LogRecord("gunicorn.access", logging.INFO, __file__, 1, "%s", (), None)
            record.args = {"r": "GET /favicon.ico HTTP/1.1", "U": "/favicon.ico",
                           "f": f"https://api.zitch.ng{path}{TOKEN}"}
            module._RedactPathCredentials().filter(record)
            self.assertEqual(record.args["f"], f"https://api.zitch.ng{path}[redacted]")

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
