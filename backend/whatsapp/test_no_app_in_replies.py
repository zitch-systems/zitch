"""Nothing said in WhatsApp sends the customer to "the app" (28 Dec 2026).

Everything is done in the chat. Every sentence the chat modules hold is read, so a new
one cannot bring the app back unnoticed.
"""
import ast
import re
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from . import router

MODULES = ("answers", "flows", "guidance", "jobs", "media", "people", "release2", "release4",
           "router", "router_tail", "savings_loans", "signup_web", "verification_web")
#: The sign-up password signs in to the app and nowhere else, and that page is off.
ALLOWED = "This is the password you'll use to sign in to the Zitch app."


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
                 if re.search(r"\b(?:zitch|the|mobile) app\b", text, re.I) and ALLOWED not in text]
        self.assertEqual(found, [])

    def test_the_link_used_when_the_pin_card_cannot_be_sent(self):
        pa = router.PendingAction(action_type="transfer", state="pin",
                                  payload={"app_approval_only": True})
        with patch.object(router, "_approve_url", return_value="https://zitch.example/a/x"):
            self.assertEqual(router._confirm_prompt(pa),
                             "🔐 Confirm this payment securely:\nhttps://zitch.example/a/x"
                             '\n\nOr reply "cancel".')
