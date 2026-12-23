"""No route may crash, or hold the service, on a value nobody expected.

Every route is called with every field it reads set to something hostile: the wrong
JSON type, a number too long to be one, a digit of another script, half an emoji. An
HTML 500 tells the customer nothing, and a slow answer is worse: the web service is
one process, so while one request is stuck everyone waits.

The fields are read from each view's own source, so a new endpoint is covered on the
day it is added. A failure names the route, the field and the value.
"""
import inspect
import json
import re
import time
from io import StringIO
from unittest import mock

import requests
from django.core.cache import cache
from django.core.management import call_command
from django.db import DataError, connection, models, transaction
from django.db.models.signals import pre_save
from django.test import Client, TestCase, override_settings
from django.urls import URLResolver, get_resolver

from accounts.models import AccessToken, User
from wallet.tests import make_user

#: Wrong in kind, or right in kind and impossible. The first ones are tried in one field
#: at a time too, with the rest of the request as usual.
ONE_AT_A_TIME = (10**30, 1.5, [1], {"a": 1}, "\u00b2" * 4, "9" * 5000, "a" * 5000)
WRONG = ONE_AT_A_TIME + (
    -1, 1e308, True, None, [], {}, "", "\u00b2", "\u0663" * 6, "NaN", "Infinity", "1e999",
    "2026-02-30", "null", "\U0001f642")
#: What only a provider's callback takes in: the customer API refuses these outright.
UNSTORABLE = ("a\x00b", "\ud83d", "a\ud83d")
#: Shapes that make a careless pattern start again at every character.
LONG = ("a", "0", " ", "\n", "a.", "0-", "a@", "0,")
LONG_LENGTH = 60_000

#: Enough of a real request that a view gets past its first checks to the field on trial.
USUAL = {"amount": "100", "transaction_pin": "1234", "pin": "1234", "bank": "gtb",
         "account_number": "0123456789", "name": "ADA OBI", "phone": "08030000009",
         "network": "mtn", "identifier": "08010000888", "email": "hostile2@zitch.test",
         "quantity": 1, "exam": "waec", "password": "x-Local-only-1", "otp": "123456",
         "meter": "12345678901", "customer_id": "12345678901", "start": "2026-12-01",
         "end": "2026-12-20", "month": "2026-12"}

_READS = re.compile(r"(?:\.get\(|_field\([\w.]+,\s*|(?:data|body)\[)\s*[\"']([A-Za-z_]\w*)[\"']")

#: 502 and 503 are not here: they are the honest answers when a provider can't be reached.
CRASH = (500, 501, 504, 505)
#: Where only staff get past the door. A customer's token is tried everywhere else.
STAFF = ("api/admin/", "api/ops/", "api/whatsapp/ops/")


class _Undo(Exception):
    pass


def _as_strict_as_postgresql(instance, **_kwargs):
    """SQLite stores text of any length; PostgreSQL, which production runs, refuses it."""
    for field in instance._meta.concrete_fields:
        value = getattr(instance, field.attname, None)
        if isinstance(field, models.CharField) and field.max_length and isinstance(value, str) \
                and len(value) > field.max_length:
            raise DataError(f"{instance._meta.label}.{field.name} holds {field.max_length}, not {len(value)}")


def _routes(patterns, prefix=""):
    for entry in patterns:
        if isinstance(entry, URLResolver):
            yield from _routes(entry.url_patterns, prefix + str(entry.pattern))
        elif (prefix + str(entry.pattern)).startswith(("api/", "webhooks/", "wa/", "scan")):
            yield prefix + str(entry.pattern), entry.callback


def _fields(view):
    names = set()
    while view is not None:
        try:
            names.update(_READS.findall(inspect.getsource(view)))
        except (OSError, TypeError):
            pass
        view = getattr(view, "__wrapped__", None)
    return sorted(names)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class HostileInputTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_plans", stdout=StringIO())
        _user, cls.token = make_user("08010000777", "hostile@zitch.test", balance="100000")
        make_user("08010000888", "hostile1@zitch.test", balance="1000")
        staff = User.objects.create_superuser(
            username="hostile-root", phone="08010000999", email="hostile-root@zitch.test",
            password="x-Local-only-1")
        cls.staff_token = AccessToken.issue(staff, scope=AccessToken.ADMIN).key

    def setUp(self):
        self.browser = Client(raise_request_exception=False)
        # Nothing here may reach a provider, and no refusal may wait for one.
        self.enterContext(mock.patch("requests.sessions.Session.request",
                                     side_effect=requests.ConnectionError("no network in tests")))
        self.enterContext(mock.patch("time.sleep"))
        if connection.vendor == "sqlite":
            pre_save.connect(_as_strict_as_postgresql)
            self.addCleanup(pre_save.disconnect, _as_strict_as_postgresql)

    def send(self, pattern, body, *, query=False, staff=None):
        """(answer, processor seconds) of one call, with whatever it wrote undone."""
        path = "/" + re.sub(r"[\^$]", "", re.sub(
            r"\(\?P<\w+>[^)]*\)|<(?:\w+:)?\w+>", "1", pattern))
        staff = pattern.startswith(STAFF) if staff is None else staff
        headers = {"Authorization": f"Bearer {self.staff_token if staff else self.token}"}
        cache.clear()
        try:
            with transaction.atomic():
                started = time.process_time()
                answer = (self.browser.get(path, body, headers=headers) if query else
                          self.browser.post(path, data=json.dumps(body), headers=headers,
                                            content_type="application/json"))
                spent = time.process_time() - started
                raise _Undo
        except _Undo:
            return answer, spent

    def attempts(self, pattern, fields):
        """(what was tried, body, whether it goes in the address) for one route."""
        usual = {field: USUAL.get(field, "1") for field in fields}
        for value in WRONG + (UNSTORABLE if pattern.startswith("webhooks/") else ()):
            yield f"every field={value!r:.40}", {field: value for field in fields}, False
        for value in ONE_AT_A_TIME:
            for field in fields:
                yield f"{field}={value!r:.40}", {**usual, field: value}, False
        for value in WRONG + ("a\x00b",):
            if isinstance(value, str):
                yield f"?every field={value!r:.40}", {field: value for field in fields}, True

    def test_every_staff_route_is_tried_as_staff(self):
        # A route that turns the sweep away at the door is not tested at all.
        missed = [pattern for pattern, view in _routes(get_resolver().url_patterns)
                  if _fields(view) and not pattern.startswith(STAFF)
                  and self.send(pattern, {})[0].status_code == 401
                  and self.send(pattern, {}, staff=True)[0].status_code != 401]
        self.assertEqual(missed, [], "add these to STAFF")

    def test_no_value_is_answered_with_a_crash(self):
        crashed = []
        for pattern, view in _routes(get_resolver().url_patterns):
            fields = _fields(view)
            for tried, body, query in self.attempts(pattern, fields) if fields else ():
                status = self.send(pattern, body, query=query)[0].status_code
                if status in CRASH:
                    crashed.append(f"{pattern} {tried} answered {status}")
        self.assertFalse(crashed, "\n" + "\n".join(crashed))

    def test_no_long_value_holds_the_service(self):
        wrong = []
        for pattern, view in _routes(get_resolver().url_patterns):
            fields = _fields(view)
            for unit in LONG if fields else ():
                text = unit * (LONG_LENGTH // len(unit))
                answer, spent = self.send(pattern, dict.fromkeys(fields, text))
                # SQLite itself refuses to search for a text of 50,000 characters or more.
                crashed = answer.status_code in CRASH and connection.vendor != "sqlite"
                if spent > 2 or crashed:
                    wrong.append(f"{pattern} took {spent:.0f}s and answered {answer.status_code} "
                                 f"on {unit!r} repeated")
        self.assertFalse(wrong, "\n" + "\n".join(wrong))
