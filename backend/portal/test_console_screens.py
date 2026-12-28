"""The inbox, AI performance and Sign-ups screens, live and demo.

These read the compiled bundles, which are what the browser runs."""
from pathlib import Path

from django.test import Client, SimpleTestCase, TestCase

BUILD = Path(__file__).resolve().parent / "static" / "portal" / "build"
BOTH = ("admin.js", "admin-demo.js")


class ScreenWordingMixin:
    def assertInBundle(self, name, *texts):
        built = (BUILD / name).read_text(encoding="utf-8")
        for text in texts:
            self.assertIn(text, built, f"{name} is missing {text!r}")


class InboxScreenTests(ScreenWordingMixin, SimpleTestCase):
    def test_both_inboxes_filter_resolve_and_page_the_history(self):
        for name in BOTH:
            self.assertInBundle(
                name, "Needs attention", "Mark as resolved", "Reopen", "Load older messages",
                "not delivered", "Still with staff", "Asked to stop",
                "WhatsApp only lets us reply within 24 hours of the customer")

    def test_the_live_inbox_guards_the_open_chat(self):
        self.assertInBundle(
            "admin.js", "conv-resolve", "Discard your draft to ",
            "This chat no longer matches your filters.", "Loading older messages…",
            "Start of the conversation", "Reasons cover the last ")


class NewPageTests(ScreenWordingMixin, SimpleTestCase):
    def test_both_menus_open_ai_performance_and_sign_ups(self):
        for name in BOTH:
            self.assertInBundle(
                name, "AI performance", "Sign-ups", "Typical reply time", "Slowest 5% take over",
                "Top requests", "Not understood", "Exact times are not stored for every step.",
                "Open chat", "Open customer", "No sign-ups match these filters.")

    def test_sign_ups_wording(self):
        for name in BOTH:
            self.assertInBundle(name, "Gone quiet", "Last step",
                                "Numbers that asked us to stop are not listed.")
            built = (BUILD / name).read_text(encoding="utf-8")
            for text in ("Stopped at", "customer(s)", "number(s) no longer"):
                self.assertNotIn(text, built, name)

    def test_the_live_pages_call_their_endpoints(self):
        self.assertInBundle("admin.js", "'ai-performance'", "'onboarding'")


class NewPageStyleTests(TestCase):
    def test_sign_up_rows_stack_on_a_phone(self):
        body = Client().get("/portal/").content.decode()
        self.assertIn(".signup-table", body)
        self.assertIn(".funnel-row", body)
