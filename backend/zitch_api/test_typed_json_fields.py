"""A JSON body is typed: a number, list or object where the API expects a string
or an id must be refused with a 4xx, never an HTML 500 (12 Dec 2026 audit)."""
import json

from django.test import Client, TestCase

from wallet.tests import make_user

ENDPOINTS = [
    ("/api/sigin/", ("email_or_phone", "password")),
    ("/api/token/refresh/", ("refresh_token",)),
    ("/api/verify-transaction-pin/", ("pin",)),
    ("/api/limits/transaction/", ("pin",)),
    ("/api/whatsapp/link/start/", ("transaction_pin",)),
    ("/api/whatsapp/approve/preview/", ("token",)),
    ("/api/whatsapp/approve/execute/", ("token", "transaction_pin")),
    ("/api/cards/freeze/", ("card_id",)),
    ("/api/cards/fund/", ("card_id",)),
    ("/api/banklink/refresh/", ("linked_id",)),
    ("/api/banklink/unlink/", ("linked_id",)),
    ("/api/disputes/open/", ("reference", "reason", "detail")),
    ("/api/disputes/withdraw/", ("dispute_id",)),
    ("/api/kyc/id/", ("doc_type",)),
]


class TypedJsonFieldTests(TestCase):
    def setUp(self):
        self.user, self.token = make_user("08010000777", "typed@zitch.test", balance="1000")
        self.client = Client(raise_request_exception=False)

    def test_non_string_fields_are_refused_not_crashed(self):
        for url, fields in ENDPOINTS:
            for value in (123, [1], {"a": 1}, True):
                with self.subTest(url=url, value=value):
                    body = {"access_token": self.token, "limit": "50000",
                            "amount": "100", "idempotency_key": "typed-1",
                            "image": "x", **{f: value for f in fields}}
                    res = self.client.post(url, data=json.dumps(body),
                                           content_type="application/json")
                    self.assertLess(res.status_code, 500, res.content[:200])

    def test_a_numeric_pin_is_a_wrong_pin_not_a_crash(self):
        res = self.client.post("/api/verify-transaction-pin/",
                               data=json.dumps({"access_token": self.token, "pin": 1234}),
                               content_type="application/json")
        self.assertEqual(res.status_code // 100, 4)
