"""How long an answer takes must not say whether, or in what state, an account is.

The words of these answers were made identical on purpose. The work behind them
was not.
"""
import json
import threading
from unittest.mock import patch

from django.contrib.auth.hashers import get_hasher
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from accounts.models import User

CUSTOMER, FROZEN, STRANGER = "08031112222", "08032223333", "08033334444"


class AnswerTimeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        for phone in (CUSTOMER, FROZEN):
            user = User.objects.create(username=phone, phone=phone, phone_verified=True,
                                       is_active=phone != FROZEN)
            user.set_password("Correct#pass1")
            user.save()

    def post(self, path, body):
        return self.client.post(path, data=json.dumps(body), content_type="application/json")

    def test_a_frozen_account_costs_as_much_hashing_as_any_other(self):
        """Sign-in hashes the password even for a number nobody has. A frozen
        account skipped it, so one guess showed that the account is frozen."""
        hasher = type(get_hasher())
        cost = {}
        for phone in (STRANGER, CUSTOMER, FROZEN):
            with patch.object(hasher, "encode", autospec=True, side_effect=hasher.encode) as encode:
                response = self.post("/api/sigin/", {"email_or_phone": phone, "password": "Wrong#pass1"})
            self.assertEqual((response.status_code, response.json()["message"]), (401, "Incorrect details"))
            cost[phone] = encode.call_count
        self.assertEqual(cost, {STRANGER: 1, CUSTOMER: 1, FROZEN: 1})

    def test_a_frozen_account_is_still_refused_with_the_right_password(self):
        response = self.post("/api/sigin/", {"email_or_phone": FROZEN, "password": "Correct#pass1"})
        self.assertEqual((response.status_code, response.json()["message"]), (401, "Incorrect details"))

    @override_settings(TESTING=False)
    def test_the_reset_answer_does_not_wait_for_the_providers(self):
        """The SMS and the email go out only when the account exists. Sent before
        the answer, they made it a second slower for a customer's phone or email,
        and a stalled provider held a request thread for up to a minute."""
        answered, sent = threading.Event(), {"sms": threading.Event(), "email": threading.Event()}
        already_answered = {}

        def provider(name):
            def send(*args, **kwargs):
                already_answered[name] = answered.wait(5)
                sent[name].set()
                return {"success": True}
            return send

        with patch("accounts.views.send_sms", side_effect=provider("sms")) as sms, \
                patch("accounts.views.send_email", side_effect=provider("email")):
            response = self.post("/api/password/forgot/", {"email_or_phone": CUSTOMER})
            answered.set()
            self.assertTrue(all(event.wait(5) for event in sent.values()))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(already_answered, {"sms": True, "email": True})
        self.assertIn("reset code is", sms.call_args.args[1])

    @override_settings(TESTING=False)
    def test_a_failed_sms_does_not_stop_the_reset_email(self):
        emailed = threading.Event()
        with patch("accounts.views.send_sms", side_effect=RuntimeError("provider bug")), \
                patch("accounts.views.send_email", side_effect=lambda *a, **k: emailed.set()):
            response = self.post("/api/password/forgot/", {"email_or_phone": CUSTOMER})
            self.assertTrue(emailed.wait(5))
        self.assertEqual(response.status_code, 200)
