"""The public site must not make claims the business cannot support.

Two separate problems were live on it:

1. **Currency/remittance claims.** `compliance/WHATSAPP_PAYMENTS_COMPLIANCE_QA_v1.0.md`
   §3 answers a regulator's request for an IMTO licence by stating that Zitch "does
   not currently offer international remittance services or multi-currency transfers"
   and "currently serves domestic VTU, bill payment, and money transfer only" — and
   commits to removing the website's currency references. The page was simultaneously
   advertising a multi-currency wallet and quoting four exchange rates.

2. **Fabricated metrics.** "5,000+ people" and "₦1bn+ in transactions processed", on a
   product that has not launched and has moved no real money.

This test exists because prose regressions are invisible: a designer restoring an old
hero section, or a copy revert, puts a regulatory contradiction back on a public page
with nothing to catch it. It reads the files zitch.ng is served from (`landing/`),
and `llms.txt`, which is what an AI assistant repeats about Zitch.
"""
import json
import re
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from accounts.models import User
from utility.models import DataPlan
from whatsapp.signup_web import LINK_BODY

REPO = Path(__file__).resolve().parent.parent.parent
#: The app demo behind /prototype is not part of the site: nothing links to it.
PAGES = [*(p for p in sorted((REPO / "landing").glob("*.html")) if p.name != "prototype.html"),
         REPO / "landing" / "llms.txt"]

# Patterns that must not appear, in any case. Each one is a specific claim, not a
# keyword sweep — so the failure message says which claim came back. The two figures
# are caught however they are worded: "More than 5,000 people" got past "5,000+".
BANNED = {
    r"\d,000\s*(\+|people|users|customers)": "fabricated user count",
    r"\d\s?(bn|billion)\b": "fabricated transaction volume",
    "multi-currency": "multi-currency claim (compliance QA §3 denies it)",
    "ngn → ": "quoted FX rate",
    "imto": "international remittance claim",
    "international money transfer": "international remittance claim",
    "dollar card": "product that is not live",
    "virtual card": "product that is not live",
    "cashback": "product that is not live",
    "loans": "product that is not live",
    "per annum": "savings rate on a product that is not live",
    "bvn or nin": "sign-up asks for both numbers (whatsapp/signup_web.LINK_BODY)",
}
#: The Terms and Privacy Policy are legal wording: only their owner changes them.
LEGAL = {"terms.html": {"cashback"}, "privacy.html": {"cashback", "loans"}}


class LandingClaimsTests(TestCase):
    def test_no_unsupportable_claims_on_the_public_site(self):
        self.assertGreaterEqual(len(PAGES), 6)
        for path in PAGES:
            body = path.read_text(encoding="utf-8").lower()
            for claim, why in BANNED.items():
                found = re.search(claim, body)
                if found and claim not in LEGAL.get(path.name, ()):
                    self.fail(f"landing/{path.name} contains {found.group()!r} — {why}. See "
                              "compliance/WHATSAPP_PAYMENTS_COMPLIANCE_QA_v1.0.md §3.")

    def test_no_link_to_a_staff_page_or_to_nowhere(self):
        """The money-control surface is staff-only and must not be advertised to the
        public. A footer link to it used to sit on both landing pages."""
        for path in PAGES:
            body = path.read_text(encoding="utf-8").lower()
            for words in ("admin portal", "operator portal"):
                self.assertFalse(words in body, f"{path.name} mentions the {words}")
            for link in re.findall(r'href="([^"]*)"', body):
                self.assertNotEqual(link, "#", path.name)
                self.assertNotRegex(link, r"/(portal|console|admin)(/|$)", path.name)

    def test_the_answers_match_the_product(self):
        """Opening an account, and the lock after five wrong PINs, as the product does them."""
        page = (REPO / "landing" / "index.html").read_text(encoding="utf-8")
        answer = re.search(r"How do I open an account\?</summary>(.*?)</details>", page, re.S)[1]
        for asked in ("BVN and NIN", "quick face check", "add your address", "create your PIN"):
            self.assertIn(asked, LINK_BODY)
            self.assertIn(asked, answer)
        # New customers get a link to a page, and customers who upgrade get a form in WhatsApp (router._send_identity_flow).
        self.assertIn("Enter them only on Zitch’s own form or secure page, never in the chat.", page)
        self.assertEqual((User.PIN_MAX_ATTEMPTS, User.PIN_LOCKOUT_MINUTES, User.PIN_LOCKOUT_ESCALATED_MINUTES), (5, 30, 24 * 60))
        self.assertIn("Five wrong tries stop payments for 30 minutes. If it happens again, for 24 hours.", page)

    def test_the_store_listing_matches(self):
        # The Play/App Store description is a public claim on the same footing as the
        # website, and it made the same one.
        app_json = json.loads((REPO / "app.json").read_text(encoding="utf-8"))
        description = app_json["expo"]["description"]
        for needle in ("multi-currency", "dollar card"):
            self.assertNotIn(needle, description.lower(),
                             f"app.json description still claims {needle!r}")

    def test_the_example_chat_lists_data_plans_as_the_bot_does(self):
        """landing/chat.js has the plans in the bot's order, with a long name broken where
        the bot's receipt breaks it: what `landing_data_plans` prints for those plans."""
        script = (REPO / "landing" / "chat.js").read_text(encoding="utf-8")
        listed = re.search(r"const PLANS = \{\n(.*?)\n  \};", script, re.S)[1]
        DataPlan.objects.all().delete()
        for network, rows in re.findall(r"^    (\d): '(.*)'", listed, re.M):
            for i, row in enumerate(rows.split(";")):
                name, days, price = row.split("|")[:3]
                DataPlan.objects.create(
                    network=network, plan_type="1", name=name, price=price, wema_code=str(i + 1),
                    validity=f"{days} day{'' if days == '1' else 's'}", plan_code=f"wema:{network}:{i}")
        self.assertGreater(DataPlan.objects.count(), 60)
        printed = StringIO()
        call_command("landing_data_plans", stdout=printed)
        self.assertEqual(printed.getvalue().rstrip("\n"), listed)
