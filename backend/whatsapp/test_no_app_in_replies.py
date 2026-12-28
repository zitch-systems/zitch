"""Nothing said in WhatsApp sends the customer to "the app" (28 Dec 2026).

Everything is done in the chat. The one reply that names it is to someone who asks
whether there is one. Every sentence the chat modules hold is read, so a new
one cannot bring the app back unnoticed.
"""
import ast
import re
from pathlib import Path
from unittest.mock import patch

from decimal import Decimal

from django.test import SimpleTestCase, TestCase

from accounts.models import User
from common.http import daily_limit_error, in_chat, send_limit_error, stale_pin_error

from . import router
from .test_short_messages import ShortMessageCase

MODULES = ("answers", "flows", "guidance", "jobs", "media", "people", "release2", "release4",
           "router", "router_tail", "savings_loans", "signup_web", "verification_web")
ALLOWED = (
    # The sign-up password signs in to the app and nowhere else, and that page is off.
    "This is the password you'll use to sign in to the Zitch app.",
    # answers.py, "do you have an app?"
    "📱 Yes, Zitch has a mobile app. It shows the same balance and uses the same PIN. You don't need "
    "it to use Zitch here on WhatsApp.",
)


def sentences(module):
    tree = ast.parse((Path(__file__).parent / f"{module}.py").read_text(encoding="utf-8"))
    notes = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return [(node.lineno, node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in notes]


class NoAppTests(SimpleTestCase):

    def test_no_sentence_names_the_app(self):
        found = [f"{module}.py:{line} {text[:90]!r}" for module in MODULES
                 for line, text in sentences(module)
                 if re.search(r"\b(?:zitch|the|mobile) app\b", text, re.I)
                 and not any(said in text for said in ALLOWED)]
        self.assertEqual(found, [])

    def test_the_link_used_when_the_pin_card_cannot_be_sent(self):
        pa = router.PendingAction(action_type="transfer", state="pin",
                                  payload={"app_approval_only": True})
        with patch.object(router, "_approve_url", return_value="https://zitch.example/a/x"):
            self.assertEqual(router._confirm_prompt(pa),
                             "🔐 Confirm this payment securely:\nhttps://zitch.example/a/x"
                             '\n\nOr reply "cancel".')


class RefusalTests(TestCase):
    """The shared refusals name the app to the app, and never to the chat."""

    def user(self, **fields):
        return User(**{"tier": 1, "bvn_verified": True, "pin_reset_required": True,
                       "self_txn_limit": Decimal("1000"), **fields})

    def said(self, user):
        return (send_limit_error(user, Decimal("5000")),
                daily_limit_error(user, Decimal("9000000"), "transfer"), stale_pin_error(user))

    def test_the_app_wording_is_unchanged(self):
        user = User.objects.create(username="limit-app", self_txn_limit=Decimal("1000"),
                                   pin_reset_required=True)
        own, daily, pin = self.said(user)
        self.assertIn("You can change it in the Zitch app: Me → Account limits.", own)
        self.assertIn("Upgrade your KYC in the app to raise it.", daily)
        self.assertIn("in the Zitch app, Me → Security.", pin)

    def test_the_chat_never_names_the_app(self):
        user = User.objects.create(username="limit-chat", self_txn_limit=Decimal("1000"),
                                   pin_reset_required=True)
        with in_chat():
            own, daily, pin = self.said(user)
        self.assertEqual(own, "This is above your own limit of ₦1,000 for one payment. "
                              "Our support team can help you change it.")
        self.assertTrue(daily.endswith("left today). Reply *8* to verify and raise it."), daily)
        self.assertEqual(pin, "For your security, transaction PINs are now 6 digits. Reply "
                              "*reset pin* to set a new one before sending money.")
        for message in (own, daily, pin):
            self.assertNotRegex(message, r"(?i)\bapp\b")

    def test_the_highest_tier_is_not_told_to_raise_its_daily_limit(self):
        user = User.objects.create(username="limit-top", tier=3)
        with in_chat():
            daily = daily_limit_error(user, Decimal("900000000"), "transfer")
        self.assertTrue(daily.endswith("left today)."), daily)


class ChatRefusalTests(ShortMessageCase):

    def test_a_payment_refused_in_the_chat_says_nothing_of_the_app(self):
        User.objects.filter(pk=self.user.pk).update(self_txn_limit=Decimal("1000"))
        with patch.object(router, "payout_resolve_account", return_value={
                "success": True, "name": "BOLA ADE", "mock": True}):
            out = self.say("send 5000 to 9727326728 opay")
        self.assertIn("Our support team can help you change it.", out)
        self.assertNotIn("Zitch app", out)
