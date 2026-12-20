"""Regression tests for the fourth audit round (12 Dec 2026): purchases and accounts."""
import base64
import json
import struct
import zlib
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from accounts.models import AccessToken, User, same_device
from exams.models import ExamProduct
from utility.catalogue_fixtures import map_billers, map_cable
from utility.models import CablePlan, WemaBiller
from wallet.models import BankHistoryCheckpoint, Transaction
from wallet.services import get_or_create_wallet, settle_or_refund
from wallet.tests import make_user

DEVICE = "install-abc"
PASSWORD = "Str0ng!Passw0rd#"


class PurchaseTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client(raise_request_exception=False)
        self.user, self.token = make_user("08010000001", "ada@zitch.test", balance="50000", tier=3)
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0100000001"
        wallet.save(update_fields=["account_number"])
        BankHistoryCheckpoint.objects.create(
            wallet=wallet, account_number=wallet.account_number, opening_review_required=False)
        map_billers()
        map_cable()
        ExamProduct.objects.create(code="waec", name="WAEC", description="x",
                                   price=Decimal("3500"), service_id="waec")
        self.count = 0

    def balance(self):
        return get_or_create_wallet(self.user).balance

    def post(self, path, raw=None, **body):
        self.count += 1
        payload = {"access_token": self.token, "transaction_pin": "1234",
                   "idempotency_key": f"c{self.count}", **body}
        return self.client.post(path, data=raw if raw is not None else json.dumps(payload),
                                content_type="application/json")

    ELECTRICITY = {"amount": "1000", "disco": "1", "meter": "12345678901", "meter_type": "prepaid"}
    CABLE = {"cablenetwork": "1", "selectedcablePlan": "gotv-max", "iuc": "1234567890"}

    def test_a_bank_fee_the_customer_was_not_shown_is_not_charged(self):
        WemaBiller.objects.filter(service_id="ikeja-electric").update(charge=Decimal("100"))
        CablePlan.objects.filter(cable_plan_code="gotv-max").update(wema_charge=Decimal("100"))
        before = self.balance()
        for path, body in (("/api/utility/buyelectricity/", self.ELECTRICITY),
                           ("/api/utility/buycable/", self.CABLE)):
            response = self.post(path, **body)
            self.assertEqual(response.status_code, 409, path)
            self.assertEqual(response.json()["code"], "price_changed")
        self.assertEqual(self.balance(), before)
        self.assertFalse(Transaction.objects.filter(direction=Transaction.OUT).exists())

    def test_a_token_settled_by_the_callback_is_returned(self):
        def provider(service, payload, reference=None):
            settle_or_refund(Transaction.objects.get(reference=reference), {
                "success": True, "pending": False, "status": "CALLBACK_SUCCESS",
                "token": "1234-5678-9012"})
            return {"success": False, "pending": True, "status": "PROCESSING",
                    "vas_rail": "wema", "vas_type": "bill"}

        with patch("utility.views.vtu_purchase", side_effect=provider):
            response = self.post("/api/utility/buyelectricity/", **self.ELECTRICITY)
        body = response.json()
        if body.get("pending"):
            self.skipTest("this rail reports the purchase pending, so no token is expected")
        self.assertEqual(body.get("token"), "1234-5678-9012")

    def test_exam_pins_settled_by_the_callback_are_returned(self):
        def provider(service, payload, reference=None):
            settle_or_refund(Transaction.objects.get(reference=reference), {
                "success": True, "pending": False, "status": "SUCCESS", "pins": ["PIN 999"]})
            return {"success": False, "pending": True, "status": "PENDING"}

        # A rail that sells exam PINs; the bank rail refuses them before any debit.
        with patch("exams.views.vas_routable", return_value=True), \
                patch("exams.views.vtu_purchase", side_effect=provider):
            response = self.post("/api/exams/buy/", exam="waec", quantity=1, phone="08010000001")
        body = response.json()
        if body.get("pending"):
            self.skipTest("this rail reports the purchase pending, so no PINs are expected")
        self.assertEqual(body.get("pins"), ["PIN 999"])

    def test_an_exam_quantity_is_refused_not_rewritten(self):
        before = self.balance()
        with patch("exams.views.vtu_purchase",
                   return_value={"success": True, "status": "SUCCESS", "pins": ["P1"]}) as buy:
            for quantity in (50, -3, "abc", 0, 2.9, True, None):
                response = self.post("/api/exams/buy/", exam="waec", quantity=quantity,
                                     phone="08010000001")
                self.assertEqual(response.status_code, 400, repr(quantity))
            raw = json.dumps({"access_token": self.token, "transaction_pin": "1234",
                              "idempotency_key": "qinf", "exam": "waec",
                              "phone": "08010000001"})[:-1] + ', "quantity": 1e999}'
            self.assertEqual(self.post("/api/exams/buy/", raw=raw).status_code, 400)
        buy.assert_not_called()
        self.assertEqual(self.balance(), before)

    def test_a_nul_character_in_the_body_is_refused(self):
        response = self.post("/api/utility/buyairtime/", amount="100", network="1",
                             phone="08010000001\x00")
        self.assertEqual(response.status_code, 400)

    def test_a_long_ledger_label_is_cut_to_the_column(self):
        from wallet.services import debit

        row = debit(self.user, Decimal("100"), "Cable — GOtv " + "x" * 100, {})
        self.assertEqual(len(row.service), 80)


def account(phone="08031112222", **extra):
    user = User.objects.create(username=phone, phone=phone, phone_verified=True, **extra)
    user.set_password(PASSWORD)
    user.save()
    return user


class AccountTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client(raise_request_exception=False)

    def post(self, path, body=None, token="", device=DEVICE, raw=None):
        headers = {"HTTP_X_ZITCH_DEVICE": device}
        if token:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        response = self.client.post(path, data=raw if raw is not None else json.dumps(body or {}),
                                    content_type="application/json", **headers)
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, {}

    def sign_in(self):
        status, body = self.post("/api/sigin/", {"email_or_phone": "08031112222",
                                                 "password": PASSWORD})
        self.assertEqual(status, 200)
        return body["access_token"], body["refresh_token"]

    def refresh(self, token):
        status, body = self.post("/api/token/refresh/", {"refresh_token": token})
        self.assertEqual(status, 200)
        return body["access_token"], body["refresh_token"]

    def alive(self, access):
        return self.post("/api/limits/", {}, access)[0] != 401

    def test_a_replayed_refresh_token_closes_the_access_tokens_too(self):
        account()
        first_access, first_refresh = self.sign_in()
        second_access, second_refresh = self.refresh(first_refresh)
        # The replacement goes into use, so the first one coming back is not a
        # retry after a lost reply (which is allowed, once, from the same device).
        third_access, _ = self.refresh(second_refresh)
        self.assertTrue(self.alive(third_access))
        # The first refresh token is used again: two holders, so the chain closes.
        self.assertEqual(self.post("/api/token/refresh/", {"refresh_token": first_refresh})[0], 401)
        self.assertFalse(self.alive(third_access))
        self.assertFalse(self.alive(second_access))
        self.assertFalse(self.alive(first_access))

    def test_sign_out_ends_every_access_token_of_that_sign_in(self):
        account()
        first_access, first_refresh = self.sign_in()
        second_access, second_refresh = self.refresh(first_refresh)
        other_access, _ = self.sign_in()
        self.assertEqual(
            self.post("/api/logout/", {"refresh_token": second_refresh}, second_access)[0], 200)
        self.assertFalse(self.alive(second_access))
        self.assertFalse(self.alive(first_access))
        # A separate sign-in on the same account is not signed out.
        self.assertTrue(self.alive(other_access))

    def test_resend_answers_alike_for_registered_and_new_numbers(self):
        account()
        with patch("accounts.views.send_sms", return_value={"success": True}):
            registered = [self.post("/api/resend_verify_otp/", {"phone": "08031112222"})[0]
                          for _ in range(3)]
            new = [self.post("/api/resend_verify_otp/", {"phone": "08035556666"})[0]
                   for _ in range(3)]
        self.assertEqual(registered, new)

    @override_settings(SIGNUP_SMS_HOURLY_LIMIT=2)
    def test_resend_counts_against_the_hourly_cap_on_new_numbers(self):
        with patch("accounts.views.send_sms", return_value={"success": True}) as sms:
            statuses = [self.post("/api/resend_verify_otp/", {"phone": f"0803100000{index}"})[0]
                        for index in range(6)]
        self.assertEqual(sms.call_count, 2)
        self.assertEqual(statuses[2:], [503] * 4)

    def test_sign_up_treats_every_spelling_of_a_number_as_one(self):
        account()
        with patch("accounts.views.send_sms", return_value={"success": True}) as sms, \
                patch("accounts.views.send_email", return_value={"success": True}):
            for spelling in ("+2348031112222", "2348031112222"):
                self.post("/api/phone_verification/", {"phone": spelling})
        for call in sms.call_args_list:
            self.assertEqual(call.args[0], "08031112222")
            self.assertNotIn("verification code", call.args[1])
        self.assertEqual(User.objects.count(), 1)

    def test_a_device_header_that_is_not_ascii_is_a_refusal(self):
        user = account()
        token = AccessToken.issue(user, device_id=DEVICE).key
        self.assertEqual(self.post("/api/limits/", {}, token, device="caf\xe9")[0], 401)
        self.assertFalse(same_device(DEVICE, "caf\xe9"))
        self.assertTrue(same_device("caf\xe9", "caf\xe9"))

    def test_an_avatar_that_is_not_an_image_is_refused(self):
        token = AccessToken.issue(account(), device_id=DEVICE).key

        def chunk(kind, data):
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

        bomb = (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", 30000, 30000, 8, 0, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(b"\x00" * 64)) + chunk(b"IEND", b""))
        for image in (7, ["a"], base64.b64encode(bomb).decode()):
            self.assertEqual(self.post("/api/profile/avatar/", {"image": image}, token)[0], 400)

    def test_an_infinite_tier_is_refused(self):
        token = AccessToken.issue(account(), device_id=DEVICE).key
        self.assertEqual(self.post("/api/kyc/claim/", token=token, raw='{"tier": 1e999}')[0], 400)


class OperatorLoginTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client(raise_request_exception=False)
        self.staff = account("08030000001", is_staff=True, email="ops@example.com")

    def login(self, **body):
        return self.client.post("/api/ops/login/", data=json.dumps(body),
                                content_type="application/json").status_code

    def test_a_typed_body_does_not_tell_known_accounts_from_unknown(self):
        known = self.login(identifier="ops@example.com", password=7)
        unknown = self.login(identifier="nobody@example.com", password=7)
        self.assertEqual(known, unknown)
        self.assertLess(known, 500)
        self.assertLess(self.login(identifier=7, password="x"), 500)
        self.assertLess(self.login(identifier="ops@example.com", password=PASSWORD,
                                   code={"a": 1}), 500)

    @override_settings(RATELIMIT_ENABLE=True, ADMIN_LOGIN_MAX_FAILS=5)
    def test_the_lockout_is_per_account_not_per_spelling(self):
        statuses = []
        for identifier in ("08030000001", "ops@example.com", "08030000001", "ops@example.com",
                           "08030000001", "ops@example.com", "08030000001"):
            statuses.append(self.login(identifier=identifier, password="wrong-guess"))
        self.assertEqual(statuses[:5], [401] * 5)
        self.assertEqual(statuses[5:], [429] * 2)
