"""Tests for the wallet core: balance, history, Wema funding (idempotent),
Zitch-to-Zitch transfer, and the tier / face-verification send limits.

All run in MOCK provider mode (no keys), so funding settles automatically.
"""
import io
import json
import uuid
import zipfile
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, connections, transaction as db_transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from accounts.models import AccessToken
from common.http import unverified_error

from .forex import FxError, create_fx_quote
from .models import CurrencyWallet, FundingIntent, Transaction, Wallet
from .services import (LimitExceeded, credit, customer_visible_transactions,
                       debit, funding_review_evidence, get_or_create_wallet,
                       hold_funding_review, resolve_funding_review, settle_funding,
                       settle_reserved_funding)

User = get_user_model()


def make_user(phone, email, pin="1234", balance="0", tier=1, identity_verified=True):
    """Contact channels are always verified — the app earns `phone_verified` at
    signup and email is a precondition for anything above the floor, so a test
    account without them is not a state worth modelling.

    `identity_verified` covers BVN/NIN, which a first spend now also requires. It
    defaults on because most tests are about something else and would otherwise
    be refused before reaching it; tests that exercise *earning* identity — the
    KYC ladder, bank provisioning, the portal review queue — pass False so the
    user starts where a real one does.
    """
    u = User.objects.create(username=phone, phone=phone, email=email,
                            first_name="Ada", last_name="Eze", tier=tier,
                            email_verified=True, phone_verified=True,
                            bvn_verified=identity_verified,
                            nin_verified=identity_verified)
    u.set_transaction_pin(pin)
    u.save()
    get_or_create_wallet(u)
    if Decimal(balance) > 0:
        # A fixture balance, not a live credit: seed it outside the guard that
        # refuses credits to wallets with no Wema account on a live deploy
        # (tests that patch wema_live on for the whole class build users here).
        from unittest import mock as _mock

        with _mock.patch("utility.wema.wema_live", return_value=False):
            credit(u, Decimal(balance), "Seed")
    return u, AccessToken.issue(u).key


def make_transaction_at(user, *, created, amount, service, direction=Transaction.OUT,
                        status=Transaction.PENDING, meta=None, reference=None):
    """Insert a dated ledger fixture without mutating an existing ledger row.

    ``auto_now_add`` deliberately ignores a supplied timestamp. Tests for stale
    transactions still need historical rows, so disable it only around the
    insert and restore it immediately. This keeps the fixture valid on the
    PostgreSQL suite, where the append-only trigger rejects backdating updates.
    """
    field = Transaction._meta.get_field("created")
    auto_now_add = field.auto_now_add
    field.auto_now_add = False
    try:
        return Transaction.objects.create(
            user=user,
            service=service,
            amount=Decimal(str(amount)),
            direction=direction,
            transaction_status=status,
            reference=reference or f"TEST-{uuid.uuid4().hex.upper()}",
            meta=meta or {},
            created=created,
        )
    finally:
        field.auto_now_add = auto_now_add


class TransactionStatusLookupTests(TestCase):
    """The live single-transaction read the detail screen polls.

    Exists because that screen used to render entirely from the route params
    captured when the row was tapped, so a PENDING transfer stayed "Pending" on
    screen forever even after the reconciler settled it. A payment that never
    stops saying Pending is indistinguishable, to the person who sent it, from
    money that has gone missing.
    """

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000601", "txnstatus@zitch.test")

    def _post(self, payload):
        res = self.client.post(
            "/api/transaction/status/",
            data=json.dumps({**payload, "access_token": self.token}),
            content_type="application/json",
        )
        return res, res.json()

    def test_it_returns_the_current_status_not_the_one_at_send_time(self):
        txn = Transaction.objects.create(
            user=self.user, service="Transfer", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="REF-LIVE-1", meta={},
        )
        res, body = self._post({"reference": "REF-LIVE-1"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["transaction"]["transaction_status"], Transaction.PENDING)

        # The reconciler settles it the way the cron would.
        txn.transaction_status = Transaction.SUCCESS
        txn.save(update_fields=["transaction_status"])

        _res, body = self._post({"reference": "REF-LIVE-1"})
        self.assertEqual(body["transaction"]["transaction_status"], Transaction.SUCCESS)

    def test_another_users_reference_is_not_readable(self):
        """Scoped to the caller's own rows, so this is not a lookup oracle for
        other people's payment references."""
        other, _token = make_user("08010000602", "other@zitch.test")
        Transaction.objects.create(
            user=other, service="Transfer", amount=Decimal("500"),
            direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
            reference="REF-SOMEONE-ELSE", meta={},
        )
        res, _body = self._post({"reference": "REF-SOMEONE-ELSE"})
        self.assertEqual(res.status_code, 404)

    def test_a_missing_reference_is_refused(self):
        res, _body = self._post({"reference": ""})
        self.assertEqual(res.status_code, 400)


class FxLimitTests(TestCase):
    """Currency conversion must enforce the same KYC tier / large-transfer face
    gate as every other money-out flow (regression for the FX limit bypass)."""

    def test_tier1_over_cap_blocked(self):
        user, _ = make_user("08055500001", "fxa@zitch.test", balance="200000", tier=1)
        with self.assertRaises(FxError):  # ₦60k > ₦50k tier-1 cap
            create_fx_quote(user, "NGN", "USD", Decimal("60000"))

    def test_large_transfer_needs_face(self):
        # Tier-3 cap is ₦5M, but >= ₦100k requires face verification (not set here).
        user, _ = make_user("08055500002", "fxb@zitch.test", balance="500000", tier=3)
        with self.assertRaises(FxError):
            create_fx_quote(user, "NGN", "USD", Decimal("150000"))

    def test_within_limit_allowed(self):
        user, _ = make_user("08055500003", "fxc@zitch.test", balance="200000", tier=1)
        q = create_fx_quote(user, "NGN", "USD", Decimal("10000"))
        self.assertEqual(q.to_currency, "USD")


class WalletTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000001", "ada@zitch.test", balance="20000")
        self._transfer_key_seq = 0

    def post(self, path, payload):
        payload = dict(payload)
        if path == "/api/transfer/send/" and "idempotency_key" not in payload:
            self._transfer_key_seq += 1
            payload["idempotency_key"] = f"p2p-test-{self._transfer_key_seq}"
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def balance(self, user):
        return get_or_create_wallet(user).balance

    def test_balance_endpoint(self):
        res, body = self.post("/api/wallet_balance/", {"access_token": self.token})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["success"])
        self.assertEqual(Decimal(body["wallet"]), Decimal("20000"))
        self.assertEqual(body["user_first_name"], "Ada")
        self.assertTrue(body["account_namespace"])

    def test_balance_requires_valid_token(self):
        res, _ = self.post("/api/wallet_balance/", {"access_token": "nope"})
        self.assertEqual(res.status_code, 401)

    def test_bearer_header_authenticates(self):
        # Token via Authorization: Bearer header, no body token at all.
        res = self.client.post("/api/wallet_balance/", data=json.dumps({}),
                               content_type="application/json",
                               HTTP_AUTHORIZATION=f"Bearer {self.token}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Decimal(res.json()["wallet"]), Decimal("20000"))

    def test_bearer_header_takes_precedence_over_body(self):
        # Valid header beats a bogus body token (header is preferred).
        res = self.client.post("/api/wallet_balance/", data=json.dumps({"access_token": "bogus"}),
                               content_type="application/json",
                               HTTP_AUTHORIZATION=f"Bearer {self.token}")
        self.assertEqual(res.status_code, 200)

    def test_recipient_resolution_returns_stable_opaque_key_for_all_aliases(self):
        recipient = User.objects.create(
            username="recipient_alias",
            email="recipient-alias@zitch.test",
            email_verified=True,
            first_name="Alias",
            last_name="Recipient",
        )

        _, by_username = self.post("/api/transfer/resolve/", {
            "access_token": self.token,
            "identifier": "recipient_alias",
        })
        _, by_email = self.post("/api/transfer/resolve/", {
            "access_token": self.token,
            "identifier": "RECIPIENT-ALIAS@ZITCH.TEST",
        })

        expected = f"user_{recipient.spend_namespace.hex}"
        self.assertEqual(by_username["recipient_key"], expected)
        self.assertEqual(by_email["recipient_key"], expected)
        self.assertNotIn("recipient_alias", expected)
        self.assertNotIn("recipient-alias@zitch.test", expected)

    def test_a_lookup_by_email_or_tag_does_not_hand_back_the_phone_number(self):
        # It used to: any signed-in customer could turn a list of email addresses
        # into full names and full phone numbers.
        recipient = User.objects.create(
            username="quiet_recipient", email="quiet@zitch.test", email_verified=True,
            phone="08031112222", first_name="Quiet", last_name="Recipient")
        for identifier in ("quiet@zitch.test", "@quiet_recipient"):
            _, body = self.post("/api/transfer/resolve/", {
                "access_token": self.token, "identifier": identifier})
            self.assertEqual(body["name"], "Quiet Recipient")
            self.assertEqual(body["phone"], "•••••••2222", identifier)
            self.assertNotIn(recipient.phone, json.dumps(body, ensure_ascii=False))
        # Someone who typed the number already has it.
        for identifier in ("08031112222", "+2348031112222"):
            _, body = self.post("/api/transfer/resolve/", {
                "access_token": self.token, "identifier": identifier})
            self.assertEqual(body["phone"], "08031112222", identifier)

    def test_a_nameless_recipient_found_by_email_is_not_named_by_their_phone(self):
        User.objects.create(username="nameless_r", email="nameless@zitch.test",
                            email_verified=True, phone="08034445555")
        _, body = self.post("/api/transfer/resolve/", {
            "access_token": self.token, "identifier": "nameless@zitch.test"})
        self.assertEqual(body["name"], "•••••••5555")
        self.assertNotIn("08034445555", json.dumps(body, ensure_ascii=False))

    def test_an_unverified_email_does_not_name_a_recipient(self):
        # Anyone can type someone else's address at sign-up; only a confirmed one
        # may receive a transfer addressed to it.
        User.objects.create(username="squatter", email="victim@zitch.test",
                            first_name="Not", last_name="Them")
        response, body = self.post("/api/transfer/resolve/", {
            "access_token": self.token, "identifier": "victim@zitch.test"})
        self.assertNotEqual(response.status_code, 200)
        self.assertFalse(body.get("success"))

    def test_recipient_resolution_repairs_old_release_null_namespace(self):
        recipient = User.objects.create(
            username="cutover_recipient",
            email="cutover-recipient@zitch.test",
            email_verified=True,
            first_name="Cutover",
            last_name="Recipient",
        )
        User.objects.filter(pk=recipient.pk).update(spend_namespace=None)

        response, body = self.post("/api/transfer/resolve/", {
            "access_token": self.token,
            "identifier": recipient.email,
        })

        self.assertEqual(response.status_code, 200)
        recipient.refresh_from_db()
        self.assertIsNotNone(recipient.spend_namespace)
        self.assertEqual(body["recipient_key"],
                         f"user_{recipient.spend_namespace.hex}")

    def test_transfer_rejects_recipient_key_that_does_not_match_alias(self):
        alias_owner, _ = make_user("08020000021", "alias-owner@zitch.test")
        other, _ = make_user("08020000022", "other-recipient@zitch.test")

        res, body = self.post("/api/transfer/send/", {
            "access_token": self.token,
            "identifier": alias_owner.email,
            "recipient_key": f"user_{other.spend_namespace.hex}",
            "amount": "5000",
            "transaction_pin": "1234",
            "idempotency_key": "recipient-mismatch-1",
        })

        self.assertEqual(res.status_code, 409)
        self.assertEqual(body.get("code"), "recipient_changed")
        self.assertEqual(self.balance(self.user), Decimal("20000"))
        self.assertEqual(self.balance(alias_owner), Decimal("0"))
        self.assertEqual(self.balance(other), Decimal("0"))

    def test_transfer_rejects_malformed_opaque_recipient_key_without_500(self):
        recipient, _ = make_user("08020000025", "valid-recipient@zitch.test")

        res, body = self.post("/api/transfer/send/", {
            "access_token": self.token,
            "identifier": recipient.email,
            "recipient_key": "user_not-a-uuid",
            "amount": "5000",
            "transaction_pin": "1234",
            "idempotency_key": "malformed-recipient-key-1",
        })

        self.assertEqual(res.status_code, 400)
        self.assertEqual(body.get("code"), "invalid_recipient_key")
        self.assertEqual(self.balance(self.user), Decimal("20000"))
        self.assertEqual(self.balance(recipient), Decimal("0"))

    def test_transfer_replays_original_recipient_after_alias_changes(self):
        original, _ = make_user("08020000023", "movable-alias@zitch.test")
        replacement, _ = make_user("08020000024", "replacement@zitch.test")
        recipient_key = f"user_{original.spend_namespace.hex}"
        payload = {
            "access_token": self.token,
            "identifier": "movable-alias@zitch.test",
            "recipient_key": recipient_key,
            "amount": "5000",
            "transaction_pin": "1234",
            "idempotency_key": "alias-replay-1",
        }

        first, first_body = self.post("/api/transfer/send/", payload)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first_body.get("success"))

        original.email = "original-new@zitch.test"
        original.save(update_fields=["email"])
        replacement.email = "movable-alias@zitch.test"
        replacement.save(update_fields=["email"])

        replay, replay_body = self.post("/api/transfer/send/", payload)

        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay_body.get("success"))
        self.assertTrue(replay_body.get("duplicate"))
        self.assertEqual(self.balance(self.user), Decimal("15000"))
        self.assertEqual(self.balance(original), Decimal("5000"))
        self.assertEqual(self.balance(replacement), Decimal("0"))

    def test_history_returns_authoritative_direction(self):
        """History must carry a `direction` field — the app keys inflow/outflow
        off it. The label regex alone misclassifies credits like 'Wallet top-up'
        and 'Transfer from …', so the backend value is the source of truth."""
        credit(self.user, Decimal("5000"), "Wallet top-up")  # an inflow
        make_user("08020000002", "bob@zitch.test")
        self.post("/api/transfer/send/", {  # an outflow
            "access_token": self.token, "identifier": "08020000002",
            "amount": "1000", "transaction_pin": "1234",
        })
        _, body = self.post("/api/user-transaction-history/", {"access_token": self.token})
        dirs = {r["service"]: r["direction"] for r in body["all_site_transactions"]}
        self.assertEqual(dirs.get("Wallet top-up"), "in")
        self.assertTrue(any(s.startswith("Transfer to") and d == "out" for s, d in dirs.items()))

    def test_fund_rejects_below_minimum(self):
        res, _ = self.post("/api/fund/initialize/", {"access_token": self.token, "amount": "50"})
        self.assertEqual(res.status_code, 400)

    def test_account_create_requires_valid_id(self):
        """A malformed BVN is refused as malformed.

        Uses a customer who has NOT verified a BVN yet, because that is the only
        state in which "enter a valid BVN" is the meaningful answer — the default
        fixture is already verified, and for those the endpoint deliberately
        answers 409 before it ever looks at the digits (see the test below).
        """
        _fresh, token = make_user("08020000901", "unverified@zitch.test",
                                  identity_verified=False)
        res, _ = self.post("/api/wallet/account/create/", {"access_token": token, "bvn": "123"})
        self.assertEqual(res.status_code, 400)

    def test_account_create_refuses_a_bvn_that_is_already_verified(self):
        """The one-time-BVN rule: a verified BVN is final and is never asked for
        again, so this is refused before the digits are even considered. Only its
        keyed hash is retained, and no later feature may train customers to
        disclose the raw number a second time."""
        res, body = self.post("/api/wallet/account/create/",
                              {"access_token": self.token, "bvn": "22222222222"})
        self.assertEqual(res.status_code, 409)
        self.assertIn("already verified", body["message"].lower())

    # --- transfer ---
    def test_transfer_requires_a_client_idempotency_key(self):
        make_user("08020000002", "bob@zitch.test")
        res, body = self.post("/api/transfer/send/", {
            "access_token": self.token, "identifier": "08020000002",
            "amount": "5000", "transaction_pin": "1234",
            "idempotency_key": None,
        })
        self.assertEqual(res.status_code, 400)
        self.assertEqual(body.get("code"), "idempotency_key_required")
        self.assertEqual(self.balance(self.user), Decimal("20000"))

    def test_transfer_moves_funds_atomically(self):
        bob, _ = make_user("08020000002", "bob@zitch.test")
        res, body = self.post("/api/transfer/send/", {
            "access_token": self.token, "identifier": "08020000002",
            "amount": "5000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["success"])
        self.assertEqual(self.balance(self.user), Decimal("15000"))
        self.assertEqual(self.balance(bob), Decimal("5000"))

    def test_transfer_to_recipient_without_wallet_row(self):
        """A recipient only gets a wallet when they first authenticate, so an
        admin-created/seeded user can exist with no wallet row. Sending to them
        must mint one and move the money, not 500 with a KeyError."""
        bob = User.objects.create(username="08020000099", phone="08020000099",
                                  email="bob2@zitch.test")
        self.assertFalse(Wallet.objects.filter(user=bob).exists())
        res, body = self.post("/api/transfer/send/", {
            "access_token": self.token, "identifier": "08020000099",
            "amount": "5000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["success"])
        self.assertEqual(self.balance(self.user), Decimal("15000"))
        self.assertEqual(self.balance(bob), Decimal("5000"))

    def test_transfer_rejects_wrong_pin(self):
        make_user("08020000002", "bob@zitch.test")
        res, _ = self.post("/api/transfer/send/", {
            "access_token": self.token, "identifier": "08020000002",
            "amount": "5000", "transaction_pin": "0000",
        })
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.balance(self.user), Decimal("20000"))

    # --- ledger immutability ---
    def test_settled_ledger_row_amount_is_immutable(self):
        txn = credit(self.user, Decimal("100"), "Seed credit")
        txn.amount = Decimal("999999")
        with self.assertRaises(ValueError):
            txn.save()
        # status/meta updates (settlement, flagging) remain allowed.
        txn.refresh_from_db()
        txn.transaction_status = Transaction.FAILED
        txn.save()  # should not raise
        self.assertEqual(Transaction.objects.get(pk=txn.pk).amount, Decimal("100"))

    def test_settled_ledger_row_cannot_be_reassigned(self):
        """Ownership is part of the audit record, not editable metadata."""
        other = User.objects.create_user(username="other-ledger-user")
        txn = credit(self.user, Decimal("100"), "Immutable owner test")
        txn.user = other
        with self.assertRaisesRegex(ValueError, "immutable"):
            txn.save()

    def test_transfer_rejects_insufficient_funds(self):
        make_user("08020000002", "bob@zitch.test")
        # 30,000 is within the tier-1 limit (50k) but above the 20k balance,
        # so this exercises the insufficient-funds path, not the limit guard.
        res, _ = self.post("/api/transfer/send/", {
            "access_token": self.token, "identifier": "08020000002",
            "amount": "30000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 402)
        self.assertEqual(self.balance(self.user), Decimal("20000"))

    def test_cannot_transfer_to_self(self):
        res, _ = self.post("/api/transfer/send/", {
            "access_token": self.token, "identifier": "08010000001",
            "amount": "100", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 400)

    # --- tier / face limits (check_send_limits) ---
    def test_transfer_blocked_over_tier_limit(self):
        rich, token = make_user("08030000003", "rich@zitch.test", balance="500000", tier=1)
        make_user("08040000004", "x@zitch.test")
        # Tier 1 limit is 50,000.
        res = self.client.post("/api/transfer/send/", data=json.dumps({
            "access_token": token, "identifier": "08040000004",
            "amount": "60000", "transaction_pin": "1234",
            "idempotency_key": "tier-limit-transfer-1",
        }), content_type="application/json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["code"], "limit_exceeded")

    def test_large_transfer_requires_server_side_face_verification(self):
        u, token = make_user("08030000003", "rich@zitch.test", balance="500000", tier=2)
        # Tier 2 (₦200k cap) allows ₦150k, but a >=₦100k transfer still needs the
        # server-side face flag. Construct the (now-rare) Tier-2-without-face state
        # directly — face is normally a Tier-2 requirement, so set flags explicitly.
        User.objects.filter(pk=u.pk).update(
            bvn_verified=True, nin_verified=True, address_verified=True,
            face_verified=False, tier=2)
        make_user("08040000004", "x@zitch.test")
        body = {"access_token": token, "identifier": "08040000004",
                "amount": "150000", "transaction_pin": "1234"}
        # >= 100,000 needs face verification.
        res, b = self.post("/api/transfer/send/", body)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(b["code"], "face_required")
        # A client-asserted face_confirmed must NOT bypass the gate.
        res, _ = self.post("/api/transfer/send/", {**body, "face_confirmed": True})
        self.assertEqual(res.status_code, 403)
        # Durable, server-side face verification clears it (set directly so the
        # tier stays 2 — going through /kyc/face/ would recompute it).
        User.objects.filter(pk=u.pk).update(face_verified=True)
        res, b = self.post("/api/transfer/send/", body)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(b["success"])


class ReservedAccountTests(TestCase):
    """Dedicated (reserved) virtual account: minted at KYC, surfaced on the wallet,
    and credited by the funding webhook — idempotently."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000001", "ada@zitch.test")

    def post(self, path, payload):
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def bal(self):
        return get_or_create_wallet(self.user).balance

    def test_wallet_account_endpoint_is_a_fast_read_without_provisioning(self):
        # The read endpoint never provisions on load (that needs the BVN, which we
        # don't store, and a slow provider call would hang the page). A verified
        # user with no number yet just gets an empty one back, fast.
        self.user.bvn_verified = True
        self.user.save(update_fields=["bvn_verified"])
        res, body = self.post("/api/wallet/account/", {"access_token": self.token})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["account_number"], "")
        # Once provisioned, the read returns the stored account.
        w = get_or_create_wallet(self.user)
        w.account_number, w.bank_name, w.account_name = "7012345678", "Wema Bank", "Ada Eze"
        w.save(update_fields=["account_number", "bank_name", "account_name"])
        _, body2 = self.post("/api/wallet/account/", {"access_token": self.token})
        self.assertEqual(body2["account_number"], "7012345678")
        self.assertEqual(body2["bank_name"], "Wema Bank")

    def test_wallet_account_returns_registered_holder_name(self):
        # The read always carries the customer's registered legal name so the
        # Add-money screen can show whose account this is — even before it's
        # provisioned, or if a provider response omits the holder name.
        res, body = self.post("/api/wallet/account/", {"access_token": self.token})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["holder_name"], self.user.get_full_name())  # "Ada Eze"


class LedgerConstraintTests(TestCase):
    """DB-level guards that back up the service-layer money checks."""

    def test_wallet_balance_cannot_go_negative(self):
        user, _ = make_user("08010000001", "a@zitch.test", balance="100")
        wallet = get_or_create_wallet(user)
        wallet.balance = Decimal("-1")
        with self.assertRaises(IntegrityError), db_transaction.atomic():
            wallet.save()

    def test_transaction_amount_must_be_positive(self):
        user, _ = make_user("08020000002", "b@zitch.test")
        with self.assertRaises(IntegrityError), db_transaction.atomic():
            Transaction.objects.create(
                user=user, service="bad", amount=Decimal("0"),
                direction=Transaction.OUT, reference="ZBAD000001",
            )


class IdempotencyTests(TestCase):
    """A spend retried with the same idempotency_key debits / charges once."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000001", "ada@zitch.test", balance="20000")

    def post(self, path, payload):
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def bal(self):
        return get_or_create_wallet(self.user).balance

    def test_repeated_key_debits_airtime_once(self):
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0451000001"
        wallet.save(update_fields=["account_number"])
        body = {"access_token": self.token, "amount": "1000", "network": "1",
                "phone": "08010000001", "transaction_pin": "1234", "idempotency_key": "k-air-1"}
        r1, _ = self.post("/api/utility/buyairtime/", body)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(self.bal(), Decimal("19000"))
        # Same key (client retry / double-fire): replay, not a second debit.
        r2, b2 = self.post("/api/utility/buyairtime/", body)
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(b2.get("duplicate"))
        self.assertEqual(self.bal(), Decimal("19000"))  # would be 18000 without the guard
        self.assertEqual(Transaction.objects.filter(user=self.user, service__startswith="Airtime").count(), 1)
        # A different key is a genuinely new purchase.
        self.post("/api/utility/buyairtime/", {**body, "idempotency_key": "k-air-2"})
        self.assertEqual(self.bal(), Decimal("18000"))

    def test_repeated_key_transfers_once(self):
        make_user("08020000002", "bob@zitch.test")
        body = {"access_token": self.token, "identifier": "08020000002",
                "amount": "5000", "transaction_pin": "1234", "idempotency_key": "k-trf-1"}
        self.post("/api/transfer/send/", body)
        self.assertEqual(self.bal(), Decimal("15000"))
        _, b2 = self.post("/api/transfer/send/", body)  # retry
        self.assertEqual(self.bal(), Decimal("15000"))  # not 10000
        self.assertTrue(b2.get("duplicate"))

    def test_debit_duplicate_key_raises_and_rolls_back(self):
        """The DB unique constraint backs up the pre-check against a real race."""
        from wallet.services import DuplicateTransaction, debit
        debit(self.user, Decimal("100"), "X", idempotency_key="k-raw-1")
        with self.assertRaises(DuplicateTransaction):
            debit(self.user, Decimal("100"), "X", idempotency_key="k-raw-1")
        self.assertEqual(self.bal(), Decimal("19900"))  # the second debit rolled back

    def overlapping_copies(self, amount, step="payout_resolve_account",
                           works={"success": True, "name": "JOHN DOE", "mock": True}, **answers):
        """Send one transfer twice with one key: the second copy runs from start to
        end while the first is still at ``step``, so both got past the replay
        check. ``first`` and ``second`` are what that step answers each of them."""
        from transfers.models import Bank

        Bank.objects.create(code="gtb", name="GTBank", bank_code="058", color="#E32119")
        body = {"access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": amount, "transaction_pin": "1234",
                "idempotency_key": "k-overlap"}
        second = []

        def at_step(*_args, **_kwargs):
            if second:
                return answers.get("second", works)
            second.append(None)
            second[0] = self.post("/api/transfers/send/", body)
            return answers.get("first", works)

        with patch(f"transfers.views.{step}", side_effect=at_step):
            first = self.post("/api/transfers/send/", body)
        self.transfers_made = Transaction.objects.filter(
            user=self.user, service__startswith="Transfer to").count()
        return first, second[0]

    def assert_told_it_was_paid(self, copies):
        """A refusal makes the app drop its retry key, so the customer's next try
        would pay a second time for a transfer that went through."""
        (_, first), (_, second) = copies
        self.assertTrue(second["success"], second)
        self.assertEqual((first.get("success"), first.get("duplicate"), first.get("reference")),
                         (True, True, second["reference"]), first)
        self.assertEqual(self.transfers_made, 1)

    def test_an_overlapping_retry_is_not_told_the_balance_is_short(self):
        self.assert_told_it_was_paid(self.overlapping_copies("15000"))

    def test_an_overlapping_retry_is_not_told_the_limit_is_reached(self):
        credit(self.user, Decimal("70000"), "Seed")
        self.assert_told_it_was_paid(self.overlapping_copies("30000"))

    def test_a_limit_met_after_the_pin_check_is_not_a_refusal_either(self):
        credit(self.user, Decimal("70000"), "Seed")
        self.assert_told_it_was_paid(self.overlapping_copies(
            "30000", step="verify_transaction_pin", works=None))

    NO_ANSWER = {"success": False, "unreachable": True, "message": "No answer"}

    def test_a_failed_name_enquiry_does_not_hide_the_copy_that_paid(self):
        self.assert_told_it_was_paid(self.overlapping_copies("5000", first=self.NO_ANSWER))

    @override_settings(CACHES={"default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": "redis://127.0.0.1:1"}})
    def test_without_the_cache_the_ledger_is_still_asked(self):
        self.assert_told_it_was_paid(self.overlapping_copies("5000", first=self.NO_ANSWER))

    def test_a_copy_is_not_refused_while_another_can_still_pay(self):
        (_, first), (refused, _) = self.overlapping_copies("5000", second=self.NO_ANSWER)
        self.assertTrue(first["success"], first)
        self.assertEqual(self.transfers_made, 1)
        self.assertEqual(refused.status_code, 409)  # the app keeps its retry key

    def test_the_last_copy_to_be_refused_gets_the_refusal(self):
        (last, _), (earlier, _) = self.overlapping_copies(
            "5000", first=self.NO_ANSWER, second=self.NO_ANSWER)
        self.assertEqual((earlier.status_code, last.status_code), (409, 503))
        self.assertEqual(self.transfers_made, 0)

    @override_settings(RATELIMIT_ENABLE=True)
    def test_a_rate_limited_retry_does_not_give_up_a_key_that_paid(self):
        """The limit counts everyone behind one address. The app drops its key on
        "rate_limited", so a customer whose first answer was lost paid twice."""
        cache.clear()
        self.addCleanup(cache.clear)
        for path in ("/api/transfer/send/", "/api/transfers/send/", "/api/cards/fund/", "/api/loans/repay/"):
            with self.subTest(path):
                debit(self.user, Decimal("1000"), "Transfer", idempotency_key=path)
                for _ in range(15):  # others behind the same address
                    self.post(path, {"access_token": self.token})
                answers = [self.post(path, {"access_token": self.token, "idempotency_key": key})[0].status_code
                           for key in ("k-new", path)]
                self.assertEqual(answers, [429, 409])  # on a 409 the app keeps its key


@skipUnlessDBFeature("has_select_for_update")
class RetryDuringSettlementTests(TransactionTestCase):
    """PostgreSQL: a retry must not wait for the first request while holding the
    wallet and user rows. Settling the first needs the user row to commit, so the
    two deadlocked and one of them answered 500."""

    def test_the_retry_is_a_duplicate_and_the_settlement_commits(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from wallet.services import DuplicateTransaction, settle_or_refund

        user, _ = make_user("08010000009", "overlap@zitch.test", balance="5000")
        txn = debit(user, Decimal("1000"), "Transfer to ADA", idempotency_key="k-lock")
        settling, answered = Event(), Event()

        def settle():
            try:
                with db_transaction.atomic():
                    outcome = settle_or_refund(txn, {"success": True, "status": "SUCCESS"})
                    settling.set()
                    answered.wait(3)
                return outcome
            finally:
                connections.close_all()

        def retry():
            settling.wait(5)
            try:
                debit(user, Decimal("1000"), "Transfer to ADA", idempotency_key="k-lock")
            except DuplicateTransaction:
                return "duplicate"
            finally:
                answered.set()
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(settle), pool.submit(retry)
            self.assertEqual((first.result(20), second.result(20)), ("success", "duplicate"))


class ReservedFundingTests(TestCase):
    """Reserved (virtual) account funding: a wallet maps 1:1 to its account, and
    an inbound transfer credits the right wallet exactly once."""

    def test_account_number_must_be_unique(self):
        a, _ = make_user("08077700001", "ra@zitch.test")
        b, _ = make_user("08077700002", "rb@zitch.test")
        wa = get_or_create_wallet(a)
        wa.account_number = "9921000001"
        wa.save()
        wb = get_or_create_wallet(b)
        wb.account_number = "9921000001"
        with self.assertRaises(IntegrityError):
            with db_transaction.atomic():
                wb.save()

    def test_reserved_funding_credits_once_keyed_on_reference(self):
        u, _ = make_user("08077700003", "rc@zitch.test")
        get_or_create_wallet(u)
        txn = settle_reserved_funding("MNFY|TEST|001", "5000.00", u)
        self.assertIsNotNone(txn)
        self.assertEqual(get_or_create_wallet(u).balance, Decimal("5000.00"))
        # Redelivered webhook (same reference) must not double-credit.
        self.assertIsNone(settle_reserved_funding("MNFY|TEST|001", "5000.00", u))
        self.assertEqual(get_or_create_wallet(u).balance, Decimal("5000.00"))

    def test_reserved_funding_incomplete_input_is_ignored(self):
        u, _ = make_user("08077700004", "rc2@zitch.test")
        get_or_create_wallet(u)
        self.assertIsNone(settle_reserved_funding("", "1000.00", u))
        self.assertIsNone(settle_reserved_funding("MNFY|TEST|002", None, u))


class FundVerifyOwnershipTests(TestCase):
    """/api/fund/verify/ must not let a caller act on another user's funding ref."""

    def test_fund_verify_rejects_another_users_reference(self):
        a, _ = make_user("08088800001", "fa@zitch.test")
        _, tok_b = make_user("08088800002", "fb@zitch.test")
        FundingIntent.objects.create(user=a, reference="ZPAYOWN0001", amount=Decimal("5000"))
        res = Client().post(
            "/api/fund/verify/",
            data=json.dumps({"access_token": tok_b, "reference": "ZPAYOWN0001"}),
            content_type="application/json")
        self.assertEqual(res.status_code, 404)

    @patch("wallet.views.funding_verify")
    def test_missing_intent_is_rejected_before_provider_call(self, verify):
        _, token = make_user("08088800013", "missing-fund@zitch.test")

        response = Client().post(
            "/api/fund/verify/",
            data=json.dumps({"access_token": token, "reference": "ZPAY-MISSING"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 404)
        verify.assert_not_called()


class FundVerifySettlementTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user(
            "08088800014", "fund-verify@zitch.test",
        )

    def _intent(self, reference="ZPAY-VERIFY-EXACT"):
        return FundingIntent.objects.create(
            user=self.user, reference=reference, amount=Decimal("5000"),
            meta={"provider": "card", "provider_reference": f"provider-{reference}"},
        )

    def _post(self, intent):
        return self.client.post(
            "/api/fund/verify/",
            data=json.dumps({"access_token": self.token,
                             "reference": intent.reference}),
            content_type="application/json",
        )

    @patch("wallet.views.funding_verify")
    def test_already_credited_replay_skips_provider_and_succeeds(self, verify):
        intent = self._intent("ZPAY-VERIFY-REPLAY")
        settle_funding(
            intent.reference, Decimal("5000"), verified_currency="NGN",
        )

        response = self._post(intent)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        self.assertTrue(response.json()["duplicate"])
        verify.assert_not_called()
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("5000"))

    @patch("wallet.views.funding_verify")
    def test_active_review_after_credit_overrides_customer_success_without_undoing_credit(self, verify):
        intent = self._intent("ZPAY-VERIFY-PAID-REVIEW")
        settle_funding(
            intent.reference, Decimal("5000"), verified_currency="NGN",
        )
        hold_funding_review(
            intent.reference, reason="late_amount_conflict",
            observed_amount="4000", observed_currency="NGN",
            evidence={"source": "late_callback"},
        )

        response = self._post(intent)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["pending"])
        self.assertEqual(response.json()["code"], "funding_review")
        self.assertNotIn("success", response.json())
        verify.assert_not_called()
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("5000"))
        self.assertEqual(Transaction.objects.filter(reference=intent.reference).count(), 1)

    @patch("wallet.views.funding_verify")
    def test_success_without_amount_is_held_not_reported_funded(self, verify):
        intent = self._intent("ZPAY-VERIFY-NO-AMOUNT")
        verify.return_value = {"success": True, "currency": "NGN"}

        response = self._post(intent)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["pending"])
        self.assertNotIn("success", response.json())
        intent.refresh_from_db()
        self.assertFalse(intent.credited)
        self.assertEqual(
            intent.meta["funding_review"]["reason"], "invalid_verified_amount",
        )
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("0"))

    @patch("wallet.views.funding_verify")
    def test_amount_mismatch_is_held_without_rewriting_request(self, verify):
        intent = self._intent("ZPAY-VERIFY-MISMATCH")
        verify.return_value = {
            "success": True, "amount_naira": "2500", "currency": "NGN",
        }

        response = self._post(intent)

        self.assertTrue(response.json()["pending"])
        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("5000"))
        self.assertFalse(intent.credited)
        self.assertEqual(intent.meta["funding_review"]["reason"], "amount_mismatch")
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("0"))

    @patch("wallet.views.funding_verify")
    def test_currency_mismatch_is_held(self, verify):
        intent = self._intent("ZPAY-VERIFY-CURRENCY")
        verify.return_value = {
            "success": True, "amount_naira": "5000", "currency": "USD",
        }

        response = self._post(intent)

        self.assertTrue(response.json()["pending"])
        intent.refresh_from_db()
        self.assertEqual(intent.meta["funding_review"]["reason"], "currency_mismatch")
        self.assertFalse(intent.credited)

    @patch("wallet.views.settle_funding", return_value=None)
    @patch("wallet.views.funding_verify")
    def test_unexplained_settlement_noop_is_never_reported_success(self, verify, settle):
        intent = self._intent("ZPAY-VERIFY-NOOP")
        verify.return_value = {
            "success": True, "amount_naira": "5000", "currency": "NGN",
        }

        response = self._post(intent)

        self.assertTrue(response.json()["pending"])
        self.assertNotIn("success", response.json())
        intent.refresh_from_db()
        self.assertEqual(intent.meta["funding_review"]["reason"], "settlement_noop")
        self.assertFalse(intent.credited)
        settle.assert_called_once()

    @patch("wallet.views.funding_verify")
    def test_exact_verified_payment_credits_and_reports_success(self, verify):
        intent = self._intent("ZPAY-VERIFY-SUCCESS")
        verify.return_value = {
            "success": True, "amount_naira": "5000", "currency": "NGN",
        }

        response = self._post(intent)

        self.assertTrue(response.json()["success"])
        intent.refresh_from_db()
        self.assertTrue(intent.credited)
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("5000"))

    @patch("wallet.views.funding_verify")
    def test_active_review_is_sticky_and_skips_provider(self, verify):
        intent = self._intent("ZPAY-VERIFY-HELD")
        intent.meta = {
            **intent.meta,
            "funding_review": {
                "active": True,
                "reason": "amount_mismatch",
                "expected_amount": "5000.00",
                "observed_amount": "2500",
            },
        }
        intent.save(update_fields=["meta", "updated"])

        response = self._post(intent)

        self.assertTrue(response.json()["pending"])
        self.assertEqual(response.json()["code"], "funding_review")
        verify.assert_not_called()
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("0"))


class FundInitializeIdempotencyTests(TestCase):
    """Funding retries reuse one intent and never create a second provider POST."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user(
            "08088800011", "fund-init@zitch.test",
        )

    def _post(self, payload):
        return self.client.post(
            "/api/fund/initialize/",
            data=json.dumps({**payload, "access_token": self.token}),
            content_type="application/json",
        )

    @patch("wallet.views.funding_initialize")
    def test_retry_replays_stored_checkout_without_second_provider_call(self, initialize):
        initialize.return_value = {
            "success": True,
            "reference": "provider-reference-1",
            "authorization_url": "https://pay.example/one",
        }
        payload = {"amount": "5000", "idempotency_key": "wallet-fund-1"}

        first = self._post(payload)
        second = self._post(payload)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["reference"], second.json()["reference"])
        self.assertEqual(second.json()["authorization_url"], "https://pay.example/one")
        self.assertTrue(second.json()["duplicate"])
        self.assertEqual(initialize.call_count, 1)
        self.assertEqual(FundingIntent.objects.count(), 1)
        intent = FundingIntent.objects.get()
        self.assertEqual(intent.meta["provider_reference"], "provider-reference-1")
        self.assertEqual(intent.meta["initialize_state"], "started")

    @patch("wallet.views.funding_initialize")
    def test_paid_then_conflicting_review_replays_pending_without_second_provider_call(self, initialize):
        initialize.return_value = {
            "success": True,
            "reference": "provider-paid-review",
            "authorization_url": "https://pay.example/review",
        }
        payload = {"amount": "5000", "idempotency_key": "wallet-paid-review"}
        first = self._post(payload)
        intent = FundingIntent.objects.get(reference=first.json()["reference"])
        settle_funding(intent.reference, Decimal("5000"), verified_currency="NGN")
        hold_funding_review(
            intent.reference, reason="late_amount_conflict",
            observed_amount="4000", observed_currency="NGN",
            evidence={"source": "late_callback"},
        )

        replay = self._post(payload)

        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["pending"])
        self.assertEqual(replay.json()["code"], "funding_review")
        self.assertNotIn("success", replay.json())
        self.assertEqual(initialize.call_count, 1)
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("5000"))
        self.assertEqual(Transaction.objects.filter(reference=intent.reference).count(), 1)

    @patch("wallet.views.funding_initialize")
    def test_legacy_paid_intent_without_ledger_replays_under_review(self, initialize):
        initialize.return_value = {
            "success": True,
            "reference": "provider-legacy-paid",
            "authorization_url": "https://pay.example/legacy",
        }
        payload = {"amount": "5000", "idempotency_key": "wallet-legacy-paid"}
        first = self._post(payload)
        intent = FundingIntent.objects.get(reference=first.json()["reference"])
        intent.status = FundingIntent.PAID
        intent.credited = False
        intent.save(update_fields=["status", "credited", "updated"])

        replay = self._post(payload)

        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["pending"])
        self.assertEqual(replay.json()["code"], "funding_review")
        self.assertNotIn("success", replay.json())
        self.assertNotIn("funded", replay.json())
        self.assertIn("Do not retry", replay.json()["message"])
        self.assertEqual(initialize.call_count, 1)
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("0"))
        self.assertFalse(Transaction.objects.filter(reference=intent.reference).exists())
        intent.refresh_from_db()
        self.assertTrue(intent.meta["funding_review"]["active"])
        self.assertEqual(
            intent.meta["funding_review"]["reason"], "credited_without_ledger",
        )

    @patch("wallet.views.funding_initialize")
    def test_corrupt_credited_flag_without_ledger_cannot_report_funded(self, initialize):
        initialize.return_value = {
            "success": True,
            "reference": "provider-corrupt-credit",
            "authorization_url": "https://pay.example/corrupt",
        }
        payload = {"amount": "5000", "idempotency_key": "wallet-corrupt-credit"}
        first = self._post(payload)
        intent = FundingIntent.objects.get(reference=first.json()["reference"])
        intent.credited = True
        intent.save(update_fields=["credited", "updated"])

        replay = self._post(payload)

        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["pending"])
        self.assertEqual(replay.json()["code"], "funding_review")
        self.assertNotIn("success", replay.json())
        self.assertNotIn("funded", replay.json())
        self.assertEqual(initialize.call_count, 1)
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("0"))
        self.assertFalse(Transaction.objects.filter(reference=intent.reference).exists())

    @patch("wallet.views.funding_initialize")
    def test_definitive_initialize_failure_is_terminal_not_transport_unknown(self, initialize):
        initialize.return_value = {
            "success": False,
            "message": "Funding request rejected",
        }

        response = self._post({
            "amount": "5000", "idempotency_key": "wallet-fund-rejected",
        })

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "funding_initialize_failed")
        self.assertEqual(FundingIntent.objects.get().status, FundingIntent.FAILED)

    @patch("wallet.views.funding_initialize")
    def test_key_is_bound_to_amount(self, initialize):
        initialize.return_value = {
            "success": True,
            "reference": "provider-reference-2",
            "authorization_url": "https://pay.example/two",
        }
        first = self._post({
            "amount": "5000", "idempotency_key": "wallet-fund-bound",
        })
        conflict = self._post({
            "amount": "6000", "idempotency_key": "wallet-fund-bound",
        })

        self.assertEqual(first.status_code, 200)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["code"], "idempotency_conflict")
        self.assertEqual(initialize.call_count, 1)
        self.assertEqual(FundingIntent.objects.count(), 1)

    @patch("wallet.views.funding_initialize")
    def test_key_is_bound_to_provider(self, initialize):
        initialize.return_value = {
            "success": True,
            "reference": "provider-reference-3",
            "authorization_url": "https://pay.example/three",
        }
        payload = {"amount": "5000", "idempotency_key": "wallet-fund-rail-bound"}
        with patch("wallet.views.payment_provider", side_effect=["wema", "card"]):
            first = self._post(payload)
            conflict = self._post(payload)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["code"], "idempotency_conflict")
        self.assertEqual(initialize.call_count, 1)
        self.assertEqual(FundingIntent.objects.count(), 1)

    @patch("wallet.views.funding_initialize")
    def test_ambiguous_result_stays_pending_and_retry_does_not_repost(self, initialize):
        initialize.return_value = {
            "success": False,
            "pending": True,
            "message": "Provider outcome is not confirmed.",
        }
        payload = {"amount": "5000", "idempotency_key": "wallet-fund-pending"}

        first = self._post(payload)
        second = self._post(payload)

        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()["pending"])
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json()["pending"])
        self.assertTrue(second.json()["duplicate"])
        self.assertEqual(initialize.call_count, 1)
        intent = FundingIntent.objects.get()
        self.assertEqual(intent.status, FundingIntent.PENDING)
        self.assertEqual(intent.meta["initialize_state"], "pending")

    @patch("wallet.views.funding_initialize", side_effect=TimeoutError("response lost"))
    def test_provider_exception_is_unknown_not_failed(self, initialize):
        payload = {"amount": "5000", "idempotency_key": "wallet-fund-timeout"}

        first = self._post(payload)
        second = self._post(payload)

        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()["pending"])
        self.assertTrue(second.json()["pending"])
        self.assertTrue(second.json()["duplicate"])
        self.assertEqual(initialize.call_count, 1)
        intent = FundingIntent.objects.get()
        self.assertEqual(intent.status, FundingIntent.PENDING)

    @patch("wallet.views.funding_initialize")
    def test_non_string_key_is_rejected_before_provider_call(self, initialize):
        response = self._post({
            "amount": "5000", "idempotency_key": {"not": "a string"},
        })

        self.assertEqual(response.status_code, 400)
        self.assertEqual(initialize.call_count, 0)
        self.assertEqual(FundingIntent.objects.count(), 0)

    @patch("wallet.views.funding_initialize")
    def test_missing_key_is_rejected_instead_of_using_a_short_time_bucket(self, initialize):
        response = self._post({"amount": "5000"})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "idempotency_key_required")
        self.assertEqual(initialize.call_count, 0)
        self.assertEqual(FundingIntent.objects.count(), 0)

    @patch("wallet.views.funding_verify")
    def test_verify_uses_stored_provider_reference_but_settles_merchant_intent(self, verify):
        verify.return_value = {
            "success": True, "amount_naira": "5000", "currency": "NGN",
        }
        intent = FundingIntent.objects.create(
            user=self.user,
            reference="ZPAY-MERCHANT-REFERENCE",
            amount=Decimal("5000"),
            meta={"provider": "card", "provider_reference": "PROVIDER-REFERENCE"},
        )

        response = self.client.post(
            "/api/fund/verify/",
            data=json.dumps({
                "access_token": self.token,
                "reference": intent.reference,
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        verify.assert_called_once_with("PROVIDER-REFERENCE", provider="card")
        intent.refresh_from_db()
        self.assertTrue(intent.credited)
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("5000"))


class FundingSettlementAmountTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08088800003", "fc@zitch.test")

    def _intent(self, reference):
        return FundingIntent.objects.create(
            user=self.user, reference=reference, amount=Decimal("5000"))

    def test_provider_amount_mismatch_never_credits_or_rewrites_intent(self):
        intent = self._intent("ZPAYCAP0001")
        self.assertIsNone(settle_funding(
            "ZPAYCAP0001", Decimal("9000"), verified_currency="NGN",
        ))
        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("5000"))
        self.assertFalse(intent.credited)
        self.assertEqual(intent.meta["funding_review"]["reason"], "amount_mismatch")
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("0"))

    def test_invalid_provider_amount_does_not_credit(self):
        for index, amount in enumerate(("NaN", "not-money", Decimal("-1")), start=1):
            ref = f"ZPAYBAD000{index}"
            intent = self._intent(ref)
            self.assertIsNone(settle_funding(
                ref, amount, verified_currency="NGN",
            ))
            intent.refresh_from_db()
            self.assertFalse(intent.credited)
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("0"))

    def test_missing_currency_does_not_credit(self):
        intent = self._intent("ZPAYNOCURRENCY")

        self.assertIsNone(settle_funding(intent.reference, Decimal("5000")))

        intent.refresh_from_db()
        self.assertFalse(intent.credited)
        self.assertEqual(intent.meta["funding_review"]["reason"], "currency_mismatch")
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("0"))

    def test_exact_amount_and_currency_credit_once_with_evidence(self):
        intent = self._intent("ZPAYEXACT0001")

        txn = settle_funding(
            intent.reference, Decimal("5000"), verified_currency="NGN",
            evidence={"source": "test_verify", "provider_reference": "provider-1"},
        )

        self.assertIsNotNone(txn)
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("5000"))
        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("5000"))
        self.assertTrue(intent.credited)
        self.assertEqual(txn.meta["funding_settlement"]["source"], "test_verify")
        self.assertEqual(
            txn.meta["funding_settlement"]["provider_reference"], "provider-1",
        )

    def test_credited_conflict_can_be_evidence_classified_without_moving_money(self):
        intent = self._intent("ZPAY-PAID-CONFLICT")
        settle_funding(
            intent.reference, Decimal("5000"), verified_currency="NGN",
            evidence={"source": "first_callback", "provider_reference": "provider-1"},
        )
        hold_funding_review(
            intent.reference, reason="late_amount_conflict",
            observed_amount="4000", observed_currency="NGN",
            evidence={"source": "late_callback", "provider_reference": "provider-2"},
        )
        intent.refresh_from_db()
        snapshot = funding_review_evidence(intent)
        before_balance = get_or_create_wallet(self.user).balance
        before_rows = Transaction.objects.filter(reference=intent.reference).count()

        resolved = resolve_funding_review(
            intent.reference,
            disposition="confirm_existing_credit",
            reason="Provider statement confirms the original exact credit",
            confirmed_amount="5000",
            evidence_reference="provider-statement-123",
            evidence_snapshot=snapshot,
            actor=self.user,
            approval_id=123,
        )

        intent.refresh_from_db()
        self.assertEqual(resolved["balance_movement"], "0.00")
        self.assertTrue(intent.credited)
        self.assertEqual(intent.status, FundingIntent.PAID)
        self.assertFalse(intent.meta["funding_review"]["active"])
        self.assertEqual(
            intent.meta["funding_review"]["resolution"]["disposition"],
            "confirm_existing_credit",
        )
        self.assertEqual(get_or_create_wallet(self.user).balance, before_balance)
        self.assertEqual(
            Transaction.objects.filter(reference=intent.reference).count(),
            before_rows,
        )

    def test_credited_conflict_cannot_be_marked_failed_or_credited_again(self):
        for index, disposition in enumerate(("mark_failed", "confirm_paid"), start=1):
            intent = self._intent(f"ZPAY-PAID-WRONG-{index}")
            settle_funding(intent.reference, Decimal("5000"), verified_currency="NGN")
            hold_funding_review(
                intent.reference, reason="late_amount_conflict",
                observed_amount="4000", observed_currency="NGN",
            )
            intent.refresh_from_db()
            snapshot = funding_review_evidence(intent)

            with self.assertRaisesRegex(ValueError, "confirm_existing_credit"):
                resolve_funding_review(
                    intent.reference,
                    disposition=disposition,
                    reason="Conflicting late callback needs classification",
                    confirmed_amount="5000",
                    evidence_reference=f"provider-statement-{index}",
                    evidence_snapshot=snapshot,
                    actor=self.user,
                    approval_id=200 + index,
                )

            intent.refresh_from_db()
            self.assertTrue(intent.credited)
            self.assertEqual(intent.status, FundingIntent.PAID)
            self.assertTrue(intent.meta["funding_review"]["active"])

    def test_uncredited_review_cannot_use_existing_credit_disposition(self):
        intent = self._intent("ZPAY-NO-EXISTING-CREDIT")
        hold_funding_review(
            intent.reference, reason="amount_mismatch",
            observed_amount="4000", observed_currency="NGN",
        )
        intent.refresh_from_db()

        with self.assertRaisesRegex(ValueError, "No existing wallet credit"):
            resolve_funding_review(
                intent.reference,
                disposition="confirm_existing_credit",
                reason="No original credit exists for this payment",
                confirmed_amount="5000",
                evidence_reference="provider-statement-none",
                evidence_snapshot=funding_review_evidence(intent),
                actor=self.user,
                approval_id=300,
            )

        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("0"))
        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("5000"))
        self.assertFalse(intent.credited)
        self.assertTrue(intent.meta["funding_review"]["active"])


class FxLimitParityTests(TestCase):
    """FX was the one money-out path that skipped the compromised-account brake,
    and foreign->foreign conversions skipped every amount ceiling as well."""

    def setUp(self):
        self.user, self.token = make_user("08033330001", "fx@zitch.test", tier=1)
        credit(self.user, Decimal("500000"), "Seed")

    def test_velocity_brake_applies_to_conversion(self):
        with patch("wallet.forex.velocity_exceeded", return_value=True):
            with self.assertRaises(FxError) as ctx:
                create_fx_quote(self.user, "NGN", "USD", Decimal("1000"))
        self.assertIn("Too many transactions", str(ctx.exception.message))

    def test_foreign_to_foreign_is_capped_in_ngn_equivalent(self):
        # A tier-1 user's per-txn ceiling is denominated in NGN, so the foreign
        # sale is converted before comparison — otherwise "1000" of a strong
        # currency slips under a cap written for naira.
        CurrencyWallet.objects.create(user=self.user, currency="USD", balance=Decimal("9000"))
        with patch("wallet.forex._ngn_equivalent", return_value=Decimal("9000000")):
            with self.assertRaises(FxError):
                create_fx_quote(self.user, "USD", "GBP", Decimal("9000"))

    def test_an_unpriceable_foreign_pair_fails_closed(self):
        CurrencyWallet.objects.create(user=self.user, currency="USD", balance=Decimal("100"))
        with patch("wallet.forex._ngn_equivalent", return_value=None):
            with self.assertRaises(FxError) as ctx:
                create_fx_quote(self.user, "USD", "GBP", Decimal("100"))
        # Refused, not silently uncapped.
        self.assertIn("price", str(ctx.exception.message).lower())


class FirstSpendVerificationTests(TestCase):
    """Email, phone and either BVN or NIN must be proved before ANY money leaves an
    account. Together they are exactly Tier 1, but the refusal names the missing
    step rather than a tier number — "you are Tier 0" tells a customer nothing
    about what to do next."""

    def setUp(self):
        self.user, self.token = make_user("08044440001", "gate@zitch.test", balance="50000")

    def _unverify(self, *fields):
        for f in fields:
            setattr(self.user, f, False)
        self.user.save(update_fields=list(fields))

    def test_a_debit_is_refused_until_every_check_passes(self):
        self._unverify("bvn_verified", "nin_verified")
        with self.assertRaises(LimitExceeded) as ctx:
            debit(self.user, Decimal("1000"), "transfer")
        self.assertIn("BVN", str(ctx.exception))
        # And the refusal is actionable on both surfaces.
        self.assertIn("*8*", str(ctx.exception))   # WhatsApp menu: 8 = Verify
        self.assertIn("app", str(ctx.exception).lower())

    def test_the_refusal_names_every_missing_check_not_just_the_first(self):
        self._unverify("bvn_verified", "nin_verified", "phone_verified", "email_verified")
        msg = unverified_error(self.user) or ""
        self.assertIn("BVN", msg)
        self.assertIn("phone", msg)
        # No spending check needs the email (17 Nov 2026).
        self.assertNotIn("email", msg)

    def test_an_unverified_nin_does_not_block_spending(self):
        """NIN has no unattended verification path until the Prembly lookup is
        confirmed live, so gating every first spend on it would strand every new
        customer behind a review queue. It still caps the tier."""
        self._unverify("nin_verified")
        self.assertIsNone(unverified_error(self.user))
        debit(self.user, Decimal("1000"), "transfer")   # does not raise

    def test_a_fully_verified_account_is_untouched(self):
        self.assertIsNone(unverified_error(self.user))
        debit(self.user, Decimal("1000"), "transfer")   # does not raise

    def test_nin_only_account_can_spend_at_tier_one(self):
        self._unverify("bvn_verified")
        self.assertIsNone(unverified_error(self.user))
        self.assertEqual(self.user.tier, 1)
        debit(self.user, Decimal("1000"), "transfer")
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("49000"))

    def test_funding_is_still_allowed_while_unverified(self):
        """Blocking a deposit would strand money in a NUBAN its owner cannot then
        use — and money arriving is how a customer gets to the point of verifying."""
        self._unverify("bvn_verified", "nin_verified")
        credit(self.user, Decimal("5000"), "Deposit")           # does not raise
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("55000"))

    def test_conversion_is_gated_too(self):
        """FX reaches the ledger through _move, not debit(), so it does not
        inherit spend_limit_error's gate and has to state it — otherwise an
        unverified account could still move value by converting it."""
        self._unverify("bvn_verified", "nin_verified")
        with self.assertRaises(FxError) as ctx:
            create_fx_quote(self.user, "NGN", "USD", Decimal("1000"))
        self.assertIn("BVN", str(ctx.exception.message))


class SmsAlertFormatTests(TestCase):
    """Nigerian bank alerts share one shape, and customers read them by position
    rather than by reading them. Matching it means a Zitch alert is scanned the
    same way as the bank's own alert sitting directly above it."""

    def setUp(self):
        self.user, _ = make_user("08060000009", "alert@zitch.test", balance="10000")
        w = get_or_create_wallet(self.user)
        w.account_number = "0228565772"
        w.save(update_fields=["account_number"])

    def _alert(self, **kw):
        from wallet.alerts import _sms_alert

        with self.captureOnCommitCallbacks(execute=True):
            credit(self.user, Decimal("4300"), "Transfer from YUSUFF MUZZAMMIL")
        txn = Transaction.objects.filter(user=self.user).order_by("-created").first()
        return _sms_alert(txn, **kw), txn

    def test_it_follows_the_bank_layout_line_for_line(self):
        body, txn = self._alert()
        lines = body.split("\n")
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[0].startswith("CR:NGN 4,300.00"))
        self.assertEqual(lines[1], "Acct No:0228****72")     # bank's own masking
        self.assertTrue(lines[2].startswith("Desc :"))
        self.assertTrue(lines[3].startswith("Bal :"))
        self.assertRegex(lines[4], r"^\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2} WAT$")

    def test_a_debit_reads_dr(self):
        from wallet.alerts import _sms_alert

        with self.captureOnCommitCallbacks(execute=True):
            debit(self.user, Decimal("2100"), "transfer", meta={"recipient_name": "LUCY OJOCHIDE"})
        txn = Transaction.objects.filter(user=self.user, direction=Transaction.OUT).first()
        self.assertTrue(_sms_alert(txn).startswith("DR:NGN 2,100.00"))

    def test_a_reversal_reads_cr_even_though_the_row_is_a_debit(self):
        """Calling money coming back a debit is the most alarming possible way to
        phrase good news."""
        from wallet.alerts import _sms_alert

        with self.captureOnCommitCallbacks(execute=True):
            debit(self.user, Decimal("500"), "transfer")
        txn = Transaction.objects.filter(user=self.user, direction=Transaction.OUT).first()
        body = _sms_alert(txn, reversal=True)
        self.assertTrue(body.startswith("CR:"))
        self.assertIn("REVERSAL-", body)

    def test_it_stays_inside_one_segment_by_trimming_the_description(self):
        """The balance and the timestamp are what the customer checks; a second
        segment costs a second message."""
        from wallet.alerts import _sms_alert

        with self.captureOnCommitCallbacks(execute=True):
            # Long counterparty descriptions are valid JSON metadata; the
            # service column itself remains bounded by its database contract.
            credit(self.user, Decimal("100"), "Transfer", meta={"counterparty": "x" * 300})
        txn = Transaction.objects.filter(user=self.user).order_by("-created").first()
        body = _sms_alert(txn)
        self.assertLessEqual(len(body), 160)
        self.assertIn("Bal :", body)
        self.assertRegex(body.split("\n")[-1], r"^\d{2}-\d{2}-\d{4}")

    def test_it_stays_inside_the_gsm_7_alphabet(self):
        """One character outside GSM-7 forces the whole message into UCS-2, where
        a segment is 70 characters rather than 160 — so a single naira sign turns
        every alert into two billable messages."""
        from wallet.alerts import _sms_alert

        with self.captureOnCommitCallbacks(execute=True):
            credit(self.user, Decimal("4300"), "Transfer from YUSUFF")
        txn = Transaction.objects.filter(user=self.user).order_by("-created").first()
        body = _sms_alert(txn)
        self.assertNotIn("₦", body)
        self.assertIn("NGN ", body)
        body.encode("ascii")            # raises if anything non-GSM crept in

    def test_an_unreadable_wallet_never_breaks_the_alert(self):
        from wallet.alerts import _mask_account

        self.assertEqual(_mask_account(""), "—")
        self.assertEqual(_mask_account("0228565772"), "0228****72")


class EmailAlertBrandingTests(TestCase):
    """The alert arrived as five lines of bare text under a green "N" avatar —
    indistinguishable from phishing, which for a money alert is disqualifying.
    The HTML card carries the brand; the plain text stays as the fallback."""

    def setUp(self):
        self.user, _ = make_user("08060000011", "brand@zitch.test", balance="50000")
        w = get_or_create_wallet(self.user)
        w.account_number = "0228565772"
        w.save(update_fields=["account_number"])

    def _send(self):
        with patch("utility.providers.send_email",
                   return_value={"success": True}) as mail, \
             self.captureOnCommitCallbacks(execute=True):
            credit(self.user, Decimal("4300"), "Transfer from YUSUFF")
        return mail.call_args

    def test_the_html_body_rides_alongside_the_text_fallback(self):
        call = self._send()
        self.assertTrue(call.args[2])                        # plain text intact
        html = call.kwargs.get("html") or ""
        from common.emails import RECEIPT_LOGO_URL

        self.assertIn(RECEIPT_LOGO_URL, html)                # the shared brand logo
        self.assertIn("+₦4,300.00", html)                    # signed amount
        self.assertIn("0228****72", html)                    # masked, never full
        self.assertNotIn("0228565772", html)
        self.assertIn("support@zitch.ng", html)

    def test_a_debit_renders_in_the_debit_colour_and_sign(self):
        from wallet.alerts import _email_alert_html

        with self.captureOnCommitCallbacks(execute=True):
            debit(self.user, Decimal("2300"), "transfer", meta={"recipient_name": "ADEYEMI WILLIAM"})
        txn = Transaction.objects.filter(user=self.user, direction=Transaction.OUT).first()
        html = _email_alert_html(txn)
        self.assertIn("#b8402f", html)
        self.assertIn("−₦2,300.00", html)
        self.assertIn("ADEYEMI WILLIAM", html)

    def test_an_unreadable_wallet_still_renders(self):
        from wallet.alerts import _email_alert_html

        with self.captureOnCommitCallbacks(execute=True):
            credit(self.user, Decimal("100"), "Deposit")
        txn = Transaction.objects.filter(user=self.user).order_by("-created").first()
        # Account provenance now reads the retained wallet directly; balance
        # presentation uses the service helper. Fail both independent reads.
        with patch("wallet.models.Wallet.objects.filter", side_effect=RuntimeError("db")), \
             patch("wallet.services.get_or_create_wallet", side_effect=RuntimeError("db")):
            html = _email_alert_html(txn)
        self.assertIn("—", html)
        self.assertIn("₦100.00", html)
        self.assertNotIn("0228****72", html)
        self.assertNotIn("Available balance", html)


class StatementRequestTests(TestCase):
    """The emailed PDF/Excel statement — the file a customer hands to a landlord
    or an embassy. What matters is that the range it claims is the range it
    contains, and that the address only appears when it was asked for."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000009", "ada@zitch.test", balance="20000")

    def post(self, payload):
        res = self.client.post("/api/wallet/statement/request/",
                               data=json.dumps({"access_token": self.token, **payload}),
                               content_type="application/json")
        return res, res.json()

    def test_rejects_an_unknown_file_type(self):
        res, body = self.post({"file_type": "docx"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("PDF", body["message"])

    def test_rejects_a_backwards_range(self):
        res, body = self.post({"from": "2026-08-14", "to": "2026-07-15", "file_type": "pdf"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("end date", body["message"].lower())

    def test_rejects_a_destination_that_is_not_an_email(self):
        res, _ = self.post({"file_type": "pdf", "email": "not-an-address"})
        self.assertEqual(res.status_code, 400)

    def test_pdf_is_attached_and_named_for_its_period(self):
        credit(self.user, Decimal("5000"), "Wallet top-up")
        with patch("utility.providers.send_email", return_value={"success": True}) as sent:
            res, body = self.post({"from": "2020-01-01", "to": "2030-01-01", "file_type": "pdf"})
        self.assertEqual(res.status_code, 200, body)
        attachment = sent.call_args.kwargs["attachments"][0]
        self.assertTrue(attachment["filename"].endswith(".pdf"))
        self.assertIn("2020-01-01", attachment["filename"])
        self.assertTrue(attachment["content"].startswith(b"%PDF-"))

    def test_excel_attachment_is_a_readable_workbook(self):
        credit(self.user, Decimal("5000"), "Wallet top-up")
        with patch("utility.providers.send_email", return_value={"success": True}) as sent:
            res, body = self.post({"from": "2020-01-01", "to": "2030-01-01", "file_type": "excel"})
        self.assertEqual(res.status_code, 200, body)
        attachment = sent.call_args.kwargs["attachments"][0]
        self.assertTrue(attachment["filename"].endswith(".xlsx"))
        with zipfile.ZipFile(io.BytesIO(attachment["content"])) as z:
            self.assertIsNone(z.testzip())
            self.assertIn("xl/worksheets/sheet1.xml", z.namelist())
            self.assertIn("Wallet top-up", z.read("xl/worksheets/sheet1.xml").decode())

    def test_the_range_bounds_what_the_file_contains(self):
        """The end DAY is inclusive. A statement 'to 14 Aug' that dropped
        everything after midnight on the 14th would read as missing money."""
        credit(self.user, Decimal("5000"), "Inside the window")
        txn = Transaction.objects.filter(user=self.user).order_by("-created").first()
        today = timezone.localtime(txn.created).date()
        day = today.strftime("%Y-%m-%d")

        # A single-day window whose start AND end are the transaction's own day
        # must contain it — the end day is inclusive, not exclusive.
        with patch("utility.providers.send_email", return_value={"success": True}) as sent:
            res, body = self.post({"from": day, "to": day, "file_type": "excel"})
        self.assertEqual(res.status_code, 200, body)
        self.assertGreaterEqual(body["count"], 1)
        sheet = sent.call_args.kwargs["attachments"][0]["content"]
        with zipfile.ZipFile(io.BytesIO(sheet)) as z:
            self.assertIn("Inside the window", z.read("xl/worksheets/sheet1.xml").decode())

        # …and a window that closes the day before must not.
        before = (today - timedelta(days=2)).strftime("%Y-%m-%d")
        yesterday = (today - timedelta(days=1)).strftime("%Y-%m-%d")
        with patch("utility.providers.send_email", return_value={"success": True}) as sent:
            res, body = self.post({"from": before, "to": yesterday, "file_type": "excel"})
        self.assertEqual(res.status_code, 200, body)
        self.assertEqual(body["count"], 0)
        sheet = sent.call_args.kwargs["attachments"][0]["content"]
        with zipfile.ZipFile(io.BytesIO(sheet)) as z:
            self.assertNotIn("Inside the window", z.read("xl/worksheets/sheet1.xml").decode())

    def test_the_address_only_appears_when_it_was_asked_for(self):
        """A home address printed on every forwarded statement is a privacy leak,
        so the PDF must be materially different when the toggle is off."""
        self.user.address = "12 Marina Road, Lagos Island"
        self.user.save(update_fields=["address"])
        credit(self.user, Decimal("5000"), "Wallet top-up")
        with patch("utility.providers.send_email", return_value={"success": True}) as sent:
            self.post({"file_type": "pdf", "include_address": False})
            without = sent.call_args.kwargs["attachments"][0]["content"]
            self.post({"file_type": "pdf", "include_address": True})
            with_addr = sent.call_args.kwargs["attachments"][0]["content"]
        self.assertNotEqual(len(without), len(with_addr))

    def test_a_refused_send_is_reported_rather_than_claimed(self):
        with patch("utility.providers.send_email", return_value={"success": False}):
            res, body = self.post({"file_type": "pdf"})
        self.assertEqual(res.status_code, 502)
        self.assertFalse(body.get("success"))


class FxSettlementGateTests(TestCase):
    """The caps have to hold at SETTLEMENT, not only when a quote is priced.

    Pricing a quote debits nothing, so N quotes taken before any is settled all
    read the same "spent today" and all pass. Without a re-check at settlement,
    settling them all moves N times the daily cap — the same reasoning debit()
    gives for re-checking under the wallet lock.
    """

    def setUp(self):
        self.user, _ = make_user("08044440001", "fxsettle@zitch.test", tier=1)
        credit(self.user, Decimal("500000"), "Seed")

    def _quote(self, amount):
        return create_fx_quote(self.user, "NGN", "USD", Decimal(amount))

    def test_two_stacked_quotes_cannot_both_settle_past_the_daily_cap(self):
        from wallet.forex import execute_fx

        # Both priced before either settles, so both saw "spent today" = 0.
        first, second = self._quote("30000"), self._quote("30000")
        execute_fx(self.user, first.quote_ref)
        # The first is now on the ledger. The second must be refused at
        # settlement — a tier-1 daily transfer cap cannot absorb both.
        with self.assertRaises(FxError):
            execute_fx(self.user, second.quote_ref)

    def test_foreign_source_conversions_count_toward_the_daily_cap(self):
        # 12 Dec 2026 audit: a USD->GBP sale wrote its OUT row in USD, which the
        # NGN-only daily total never saw, so USD->GBP->CAD... each passed against
        # "spent today = 0". The row now carries its naira value.
        from wallet.forex import execute_fx

        CurrencyWallet.objects.create(user=self.user, currency="USD", balance=Decimal("500"))
        with patch("wallet.forex._ngn_equivalent", return_value=Decimal("30000")):
            first = create_fx_quote(self.user, "USD", "GBP", Decimal("20"))
            second = create_fx_quote(self.user, "USD", "GBP", Decimal("20"))
            execute_fx(self.user, first.quote_ref)
            with self.assertRaises(FxError):
                execute_fx(self.user, second.quote_ref)

    def test_a_sale_the_balance_no_longer_covers_never_reaches_the_provider(self):
        from wallet.forex import execute_fx

        quote = self._quote("10000")
        Wallet.objects.filter(user=self.user).update(balance=Decimal("100"))
        with patch("wallet.forex.fx_execute") as provider:
            with self.assertRaises(FxError):
                execute_fx(self.user, quote.quote_ref)
        provider.assert_not_called()

    def test_a_single_quote_within_the_cap_still_settles(self):
        from wallet.forex import execute_fx

        quote = self._quote("10000")
        settled = execute_fx(self.user, quote.quote_ref)
        self.assertTrue(settled.used)

    def test_a_round_trip_never_gains(self):
        # N24.10 is a cent and a half. Rounded up it bought $0.02, which sold
        # for N32.00.
        from wallet.forex import execute_fx

        before = Wallet.objects.get(user=self.user).balance
        execute_fx(self.user, self._quote("24.10").quote_ref)
        bought = CurrencyWallet.objects.get(user=self.user, currency="USD").balance
        execute_fx(self.user, create_fx_quote(self.user, "USD", "NGN", bought).quote_ref)
        self.assertLess(Wallet.objects.get(user=self.user).balance, before)

    def test_what_is_received_is_priced_on_what_is_taken(self):
        CurrencyWallet.objects.create(user=self.user, currency="USD", balance=Decimal("5"))
        quote = create_fx_quote(self.user, "USD", "NGN", Decimal("0.019"))
        self.assertEqual((quote.sell_amount, quote.receive_amount),
                         (Decimal("0.01"), Decimal("16.00")))

    def test_verification_lost_after_pricing_blocks_settlement(self):
        from wallet.forex import execute_fx

        quote = self._quote("10000")
        # The quote was priced while verified; the account then lost it (an
        # email/phone change clears the flag and re-derives the tier).
        self.user.bvn_verified = self.user.nin_verified = False
        self.user.save(update_fields=["bvn_verified", "nin_verified"])
        with self.assertRaises(FxError):
            execute_fx(self.user, quote.quote_ref)


class CustomerVisibleTransactionTests(TestCase):
    def test_missing_json_flag_remains_visible_while_internal_evidence_is_hidden(self):
        user, _ = make_user("08019990001", "history-filter@zitch.test")
        normal = Transaction.objects.create(
            user=user, service="Normal payment", amount=Decimal("100"),
            direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
            reference="VISIBLE-NO-FLAG", meta={},
        )
        explicit_false = Transaction.objects.create(
            user=user, service="Normal payment", amount=Decimal("100"),
            direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
            reference="VISIBLE-FALSE-FLAG", meta={"internal_evidence": False},
        )
        Transaction.objects.create(
            user=user, service="Payout reversal evidence", amount=Decimal("100"),
            direction=Transaction.IN, transaction_status=Transaction.FAILED,
            reference="HIDDEN-EVIDENCE", meta={"internal_evidence": True},
        )

        visible = set(customer_visible_transactions(
            Transaction.objects.filter(user=user)).values_list("reference", flat=True))

        self.assertEqual(visible, {normal.reference, explicit_false.reference})

    def test_active_reversal_hold_is_customer_visible_as_pending_review(self):
        user, token = make_user("08019990002", "history-review@zitch.test")
        Transaction.objects.create(
            user=user, service="Bank transfer", amount=Decimal("100"),
            direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
            reference="VISIBLE-UNDER-REVIEW",
            meta={
                "bank": "Wema",
                "wema_reversal_quarantine": {
                    "active": True,
                    "reason": "provider_success_after_refund",
                },
            },
        )

        body = Client().post(
            "/api/user-transaction-history/",
            data={"access_token": token},
            content_type="application/json",
        ).json()
        row = next(item for item in body["all_site_transactions"]
                   if item["reference"] == "VISIBLE-UNDER-REVIEW")
        self.assertEqual(row["transaction_status"], Transaction.PENDING)
        self.assertTrue(row["under_review"])
        self.assertIn("Do not retry", row["status_message"])
