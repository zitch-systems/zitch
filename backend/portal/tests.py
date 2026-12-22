"""Operator portal tests: staff login, RBAC caps, audited mutations, web pages.

The portal is the money-control surface, so the tests pin the gates: non-staff
can never log in, read_only can read but not mutate, every mutation lands in
the audit log, and the FX corridor pause actually stops quotes.
"""
import hashlib
import json
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from unittest.mock import patch

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from accounts.models import AccessToken
from wallet.forex import FxError, create_fx_quote
from wallet.models import (FundingIntent, ReversalEvidence,
                           ReversalEvidenceObservation, Transaction)
from wallet.services import credit, get_or_create_wallet
from whatsapp.models import ApprovalRequest, AuditLog, SystemSetting

User = get_user_model()


def make_staff(username, role=None, superuser=False):
    u = User.objects.create(username=username, email=f"{username}@zitch.test",
                            is_staff=True, is_superuser=superuser)
    u.set_password("op-pass-123")
    u.save()
    if role:
        group, _ = Group.objects.get_or_create(name=role)
        u.groups.add(group)
    return u


class PortalTestCase(TestCase):
    def setUp(self):
        self.client = Client()

    def post(self, path, body=None, token=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.post(f"/api/ops/{path}/", data=json.dumps(body or {}),
                                content_type="application/json", **headers)


class LoginTests(PortalTestCase):
    def test_staff_login_returns_role_and_caps(self):
        make_staff("amara", superuser=True)
        res = self.post("login", {"identifier": "amara", "password": "op-pass-123"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["role"], "super_admin")
        self.assertTrue(data["caps"]["money"])
        self.assertTrue(data["token"])
        self.assertTrue(AuditLog.objects.filter(action="ops.login").exists())

    def test_non_staff_cannot_login_even_with_valid_password(self):
        u = User.objects.create(username="customer", phone="08011112222")
        u.set_password("op-pass-123")
        u.save()
        res = self.post("login", {"identifier": "customer", "password": "op-pass-123"})
        self.assertEqual(res.status_code, 401)
        self.assertNotIn("token", res.json())
        self.assertTrue(AuditLog.objects.filter(action="ops.login_denied").exists())

    @override_settings(RATELIMIT_ENABLE=True)
    def test_a_customers_right_password_looks_exactly_like_a_wrong_one(self):
        """Otherwise this form tells anyone whether they have guessed a customer's
        password, on a budget separate from the customer sign-in lockout."""
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        u = User.objects.create(username="customer", phone="08011112222")
        u.set_password("op-pass-123")
        u.save()

        def login(password):
            res = self.post("login", {"identifier": "08011112222", "password": password})
            return res.status_code, res.json()

        self.assertEqual(login("op-pass-123"), login("not-it"))
        for _ in range(5):
            login("op-pass-123")
        self.assertEqual(login("op-pass-123")[0], 429)

    def test_wrong_password_is_401_and_audited(self):
        make_staff("amara")
        res = self.post("login", {"identifier": "amara", "password": "wrong"})
        self.assertEqual(res.status_code, 401)
        self.assertTrue(AuditLog.objects.filter(action="ops.login_failed").exists())

    def test_customer_token_cannot_reach_ops(self):
        # An app-scoped (mobile) token is refused at the scope gate before any
        # role check — 401, not 403 — so it can never reach the operator surface.
        u = User.objects.create(username="cust2", phone="08011113333")
        token = AccessToken.issue(u).key  # default app scope
        res = self.post("summary", token=token)
        self.assertEqual(res.status_code, 401)


class RbacTests(PortalTestCase):
    def setUp(self):
        super().setUp()
        self.read_only = AccessToken.issue(make_staff("ada"), scope=AccessToken.ADMIN).key
        self.support = AccessToken.issue(make_staff("funmi", role="support"), scope=AccessToken.ADMIN).key
        self.finance = AccessToken.issue(make_staff("dapo", role="finance"), scope=AccessToken.ADMIN).key

    def test_read_only_can_read_but_not_mutate(self):
        self.assertEqual(self.post("summary", token=self.read_only).status_code, 200)
        self.assertEqual(self.post("audit", token=self.read_only).status_code, 200)
        res = self.post("fx-margin", {"bps": 60}, token=self.read_only)
        self.assertEqual(res.status_code, 403)

    def test_support_has_wa_but_not_money(self):
        self.assertEqual(self.post("conv-ai", {"msisdn": "234800", "enabled": False},
                                   token=self.support).status_code, 200)
        self.assertEqual(self.post("fx-margin", {"bps": 60}, token=self.support).status_code, 403)

    def test_finance_has_money_but_not_ai(self):
        self.assertEqual(self.post("fx-margin", {"bps": 60}, token=self.finance).status_code, 200)
        self.assertEqual(self.post("ai-global", {"enabled": False}, token=self.finance).status_code, 403)


class MutationTests(PortalTestCase):
    def setUp(self):
        super().setUp()
        self.admin = AccessToken.issue(make_staff("amara", superuser=True), scope=AccessToken.ADMIN).key
        self.user = User.objects.create(username="08010000009", phone="08010000009",
                                        first_name="Kemi", tier=1,
                                        email_verified=True, phone_verified=True)
        get_or_create_wallet(self.user)

    def test_kyc_queue_lists_pending_item_without_crashing(self):
        # Regression: the queue row-builder read non-existent u.bvn/u.nin and 500'd
        # on exactly the rows the queue selects (a submitted-but-unverified ID).
        self.user.bvn_hash = "deadbeefhash"
        self.user.bvn_verified = False
        self.user.save(update_fields=["bvn_hash", "bvn_verified"])
        res = self.post("kyc-queue", token=self.admin)
        self.assertEqual(res.status_code, 200, res.content[:200])
        rows = res.json()["rows"]
        self.assertTrue(any(r["id"] == self.user.id and r["type"] == "bvn" for r in rows))

    def test_freeze_revokes_sessions_and_audits(self):
        token = AccessToken.issue(self.user).key
        res = self.post("user-action", {"user_id": self.user.id, "action": "freeze"}, token=self.admin)
        self.assertEqual(res.status_code, 200)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertIsNone(AccessToken.resolve(token))
        self.assertTrue(AuditLog.objects.filter(action="user.freeze").exists())

    def test_unlock_pin_clears_the_lock_and_the_escalation_strikes(self):
        """The PIN lockout escalates — one hour, then a day for a repeat. An
        unlock that dropped only the deadline would leave the customer one
        wrong-PIN run from the 24-hour tier, i.e. worse off than before support
        touched it."""
        self.user.pin_failed_attempts = 4
        self.user.pin_lockout_strikes = 2
        self.user.pin_locked_until = timezone.now() + timedelta(hours=20)
        self.user.save()
        res = self.post("user-action", {"user_id": self.user.id, "action": "unlock_pin"},
                        token=self.admin)
        self.assertEqual(res.status_code, 200)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.pin_locked_until)
        self.assertEqual((self.user.pin_failed_attempts, self.user.pin_lockout_strikes), (0, 0))
        entry = AuditLog.objects.filter(action="user.pin_unlock").latest("id")
        self.assertEqual((entry.before or {}).get("pin_lockout_strikes"), 2)

    def test_manual_kyc_approval_cannot_verify_hash_only_submissions(self):
        self.user.bvn_hash, self.user.nin_hash, self.user.tier = "bvnhash", "ninhash", 0
        self.user.save()
        res = self.post("kyc-review", {"user_id": self.user.id, "approve": True}, token=self.admin)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "verification_required")
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        self.assertFalse(self.user.nin_verified)
        self.assertFalse(self.user.face_verified)
        self.assertEqual(self.user.tier, 0)
        self.assertEqual((self.user.bvn_hash, self.user.nin_hash), ("bvnhash", "ninhash"))
        self.assertTrue(AuditLog.objects.filter(action="kyc.approval_blocked").exists())
        self.assertFalse(AuditLog.objects.filter(action="kyc.approve").exists())

    def test_kyc_approve_without_submitted_identity_grants_no_tier(self):
        # No identity on file: approval must NOT grant a tier the user hasn't
        # earned (the old code blindly bumped tier — an AML/KYC control gap).
        self.user.bvn_hash, self.user.nin_hash, self.user.tier = "", "", 0
        self.user.save()
        res = self.post("kyc-review", {"user_id": self.user.id, "approve": True}, token=self.admin)
        self.assertEqual(res.status_code, 409)
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier, 0)

    def test_invalid_kyc_decision_preserves_submission(self):
        self.user.bvn_hash = "existing-unverified-hash"
        self.user.save(update_fields=["bvn_hash"])
        for approve in (None, "false", 0, [], {}):
            with self.subTest(approve=approve):
                res = self.post("kyc-review", {"user_id": self.user.id, "approve": approve}, token=self.admin)
                self.assertEqual(res.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.bvn_hash, "existing-unverified-hash")
        self.assertFalse(AuditLog.objects.filter(action="kyc.reject").exists())

    def test_clearing_a_submission_preserves_completed_identity_proof(self):
        self.user.set_bvn("12345678901")
        self.user.bvn_verified = True
        self.user.recompute_tier()
        self.user.save()
        original = (self.user.bvn_hash, self.user.bvn_last4, self.user.tier)
        res = self.post("kyc-review", {"user_id": self.user.id, "approve": False}, token=self.admin)
        self.assertEqual(res.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)
        self.assertEqual((self.user.bvn_hash, self.user.bvn_last4, self.user.tier), original)

    def test_fx_margin_validates_and_audits(self):
        self.assertEqual(self.post("fx-margin", {"bps": 2000}, token=self.admin).status_code, 400)
        self.assertEqual(self.post("fx-margin", {"bps": 75}, token=self.admin).status_code, 200)
        self.assertEqual(SystemSetting.get("fx_margin_bps"), "75")
        row = AuditLog.objects.get(action="fx.margin_update")
        self.assertEqual(row.after, {"bps": 75})

    def test_corridor_pause_blocks_quotes(self):
        # This class's user is deliberately left unverified for the KYC-review
        # tests. Conversion is money-out, so it needs identity on file — and the
        # subject here is the corridor switch, not the identity gate.
        self.user.bvn_verified = self.user.nin_verified = True
        self.user.save(update_fields=["bvn_verified", "nin_verified"])
        credit(self.user, Decimal("100000"), "Seed")
        self.post("fx-corridor", {"currency": "USD", "enabled": False}, token=self.admin)
        with self.assertRaises(FxError):
            create_fx_quote(self.user, "NGN", "USD", Decimal("1000"))
        self.post("fx-corridor", {"currency": "USD", "enabled": True}, token=self.admin)
        quote = create_fx_quote(self.user, "NGN", "USD", Decimal("1000"))
        self.assertGreater(quote.receive_amount, 0)
        self.assertEqual(self.post("fx-corridor", {"currency": "CNY", "enabled": True},
                                   token=self.admin).status_code, 400)

    def test_ai_global_toggle(self):
        self.post("ai-global", {"enabled": False}, token=self.admin)
        self.assertEqual(SystemSetting.get("ai_enabled_global"), "false")
        self.assertTrue(AuditLog.objects.filter(action="ai.global_toggle").exists())

    def test_summary_users_transactions_shapes(self):
        for path in ("summary", "users", "transactions", "fx", "products",
                     "inbox", "broadcasts", "ai", "recon", "audit", "settings", "kyc-queue"):
            res = self.post(path, token=self.admin)
            self.assertEqual(res.status_code, 200, f"{path}: {res.content[:120]}")

    def test_logout_revokes_admin_token(self):
        # Sign out must kill the token SERVER-side — clearing localStorage alone
        # left it valid until TTL.
        self.assertEqual(self.post("summary", token=self.admin).status_code, 200)
        self.assertEqual(self.post("logout", token=self.admin).status_code, 200)
        self.assertEqual(self.post("summary", token=self.admin).status_code, 401)
        self.assertTrue(AuditLog.objects.filter(action="ops.logout").exists())

    def test_kyc_reject_clears_submission_and_drains_queue(self):
        self.user.bvn_hash, self.user.bvn_last4, self.user.tier = "deadbeefhash", "1234", 0
        self.user.save()
        rows = self.post("kyc-queue", token=self.admin).json()["rows"]
        self.assertTrue(any(r["id"] == self.user.id for r in rows))
        res = self.post("kyc-review", {"user_id": self.user.id, "approve": False}, token=self.admin)
        self.assertEqual(res.status_code, 200)
        self.user.refresh_from_db()
        # Submission cleared (user resubmits), verified state untouched.
        self.assertEqual(self.user.bvn_hash, "")
        self.assertEqual(self.user.bvn_last4, "")
        self.assertFalse(self.user.bvn_verified)
        rows = self.post("kyc-queue", token=self.admin).json()["rows"]
        self.assertFalse(any(r["id"] == self.user.id for r in rows))
        self.assertTrue(AuditLog.objects.filter(action="kyc.reject").exists())

    def test_kyc_queue_skips_a_fresh_signup(self):
        # A new account with NOTHING submitted is not reviewable - approve
        # provably no-ops on them - so they must not clog the queue. There is no
        # Tier 0 any more (17 Nov 2026), so no "stale Tier 0" row exists either.
        fresh = User.objects.create(username="fresh", phone="08010000010")
        self.assertEqual(fresh.tier, 1)
        rows = self.post("kyc-queue", token=self.admin).json()["rows"]
        self.assertFalse(any(r["id"] == fresh.id for r in rows))

    def test_users_total_reflects_search_filter(self):
        User.objects.create(username="zuri", phone="08010000011", first_name="Zuri")
        data = self.post("users", {"q": "Zuri"}, token=self.admin).json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(len(data["rows"]), 1)

    def test_card_action_freezes_at_issuer_and_fails_closed(self):
        from unittest.mock import patch

        from cards.models import VirtualCard

        card = VirtualCard.objects.create(user=self.user, card_token="ct_1", last4="4321")
        # Issuer rejects -> 502 and the DB row must NOT flip (a card shown
        # "frozen" in the portal while live at the issuer is a fraud gap).
        with patch("utility.providers.card_set_status",
                   return_value={"success": False, "message": "issuer down"}) as m:
            res = self.post("card-action", {"card_id": card.id, "status": "frozen"}, token=self.admin)
        self.assertEqual(res.status_code, 502)
        card.refresh_from_db()
        self.assertEqual(card.status, VirtualCard.ACTIVE)
        # Issuer accepts -> frozen, issuer called with active=False.
        with patch("utility.providers.card_set_status", return_value={"success": True}) as m:
            res = self.post("card-action", {"card_id": card.id, "status": "frozen"}, token=self.admin)
        self.assertEqual(res.status_code, 200)
        # ...at the backend that issued this card, with its masked PAN, exactly
        # as the customer's own freeze sends it.
        from cards.views import _provider_for_card
        m.assert_called_once_with("ct_1", active=False,
                                  provider=_provider_for_card(card),
                                  masked_pan=card.masked)
        card.refresh_from_db()
        self.assertEqual(card.status, VirtualCard.FROZEN)

    def test_card_action_sets_the_state_asked_for_and_never_flips_blind(self):
        from unittest.mock import patch

        from cards.models import VirtualCard

        card = VirtualCard.objects.create(user=self.user, card_token="ct_2", last4="8765",
                                          status=VirtualCard.FROZEN)
        # The page still showed it active and the operator clicked "Freeze":
        # the card is already frozen, so nothing is sent to the issuer.
        with patch("utility.providers.card_set_status", return_value={"success": True}) as m:
            res = self.post("card-action", {"card_id": card.id, "status": "frozen"}, token=self.admin)
            missing = self.post("card-action", {"card_id": card.id}, token=self.admin)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json().get("code"), "card_already_in_state")
        self.assertEqual(missing.status_code, 400)
        m.assert_not_called()
        card.refresh_from_db()
        self.assertEqual(card.status, VirtualCard.FROZEN)

    def test_loan_reminder_is_only_reported_sent_when_whatsapp_took_it(self):
        from datetime import timedelta
        from unittest.mock import patch

        from loans.models import Loan
        from whatsapp.models import WhatsAppLink

        Loan.objects.create(user=self.user, principal=Decimal("10000"), interest=Decimal("500"),
                            tenure_days=30, reference="LN-P1",
                            due_date=timezone.now() + timedelta(days=2))
        WhatsAppLink.objects.create(user=self.user, wa_msisdn="2348010000099", status=WhatsAppLink.ACTIVE)
        with patch("portal.views.wa_reply", return_value={"success": False, "message": "window closed"}):
            res = self.post("loan-remind", {"reference": "LN-P1"}, token=self.admin)
        self.assertEqual(res.status_code, 502)
        self.assertFalse(AuditLog.objects.filter(action="loan.reminder").exists())
        with patch("portal.views.wa_reply", return_value={"success": True}):
            res = self.post("loan-remind", {"reference": "LN-P1"}, token=self.admin)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(action="loan.reminder").exists())

    def test_recon_lists_real_webhook_records_with_their_outcome(self):
        from whatsapp.models import WebhookEvent

        WebhookEvent.objects.create(source="wema.transaction", reference="T-1", verified=True,
                                    action="credited", payload={"bvn": "[redacted]"})
        WebhookEvent.objects.create(source="wema.transaction", reference="T-2", verified=False,
                                    outcome=WebhookEvent.REJECTED_SIGNATURE, http_status=401)
        hooks = self.post("recon", token=self.admin).json()["webhooks"]
        by_ref = {h["reference"]: h for h in hooks}
        self.assertTrue(by_ref["T-1"]["verified"])
        self.assertEqual(by_ref["T-2"]["outcome"], "rejected_signature")
        self.assertNotIn("payload", by_ref["T-1"])

    def test_audit_search_by_operator_email_finds_their_actions(self):
        from whatsapp.ops import record_audit

        op = make_staff("auditee", superuser=True)
        op.email = "auditee@zitch.test"
        op.save(update_fields=["email"])
        record_audit("card.freeze_toggle", actor=op, target="card:1")
        rows = self.post("audit", {"q": "auditee@zitch"}, token=self.admin).json()["rows"]
        self.assertTrue(any(r["action"] == "card.freeze_toggle" for r in rows))

    def test_django_admin_links_are_withheld_when_the_admin_is_not_mounted(self):
        with override_settings(DJANGO_ADMIN_ENABLED=False):
            body = self.post("django-admin", token=self.admin).json()
        self.assertFalse(body["available"])
        self.assertNotIn("sections", body)

    def test_thread_tells_operator_replies_from_bot_replies(self):
        from whatsapp import router

        with patch("whatsapp.router.send_text", return_value={"success": True}):
            router.reply("2348010000077", "Menu: 1 balance, 2 transfer")
            router.reply("2348010000077", "Hi, this is Ada from Zitch support.", agent=True)
        msgs = self.post("thread", {"msisdn": "2348010000077"}, token=self.admin).json()["msgs"]
        self.assertEqual([m["agent"] for m in msgs], [False, True])

    def test_thread_returns_latest_messages(self):
        from whatsapp.models import WaMessageLog

        for i in range(205):
            WaMessageLog.objects.create(msisdn="2348010000012", direction=WaMessageLog.IN,
                                        wa_message_id=f"m{i}", text=f"msg {i}")
        msgs = self.post("thread", {"msisdn": "2348010000012"}, token=self.admin).json()["msgs"]
        self.assertEqual(len(msgs), 200)
        # The newest message is present (the old ascending slice pinned the
        # thread to its oldest 200 rows forever) and order is oldest-first.
        self.assertEqual(msgs[-1]["text"], "msg 204")
        self.assertEqual(msgs[0]["text"], "msg 5")


class MoneyReviewPortalTests(PortalTestCase):
    """The ordinary browser portal can work every held-money queue safely."""

    def setUp(self):
        super().setUp()
        from cards.models import VirtualCard

        self.maker_user = make_staff("review-maker", role="finance")
        self.checker_user = make_staff("review-checker", role="finance")
        self.support_user = make_staff("review-support", role="support")
        self.super_user = make_staff("review-super", superuser=True)
        self.maker = AccessToken.issue(
            self.maker_user, scope=AccessToken.ADMIN).key
        self.checker = AccessToken.issue(
            self.checker_user, scope=AccessToken.ADMIN).key
        self.support = AccessToken.issue(
            self.support_user, scope=AccessToken.ADMIN).key
        self.super_token = AccessToken.issue(
            self.super_user, scope=AccessToken.ADMIN).key
        self.customer = User.objects.create(
            username="review-customer", phone="08012223334",
            email="review-customer@zitch.test",
        )
        get_or_create_wallet(self.customer)
        self.card = VirtualCard.objects.create(
            user=self.customer, card_token="never-return-this-token",
            last4="7788", holder="REVIEW CUSTOMER",
        )
        self.card_txn = Transaction.objects.create(
            user=self.customer, service="Card funding", amount=Decimal("1500"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZPORTALCARDREVIEW1",
            meta={"card_funding": True, "card": self.card.pk,
                  "reconcile": True, "card_balance_applied": False,
                  "raw_provider_payload": {"secret": "must-not-leak"}},
        )
        self.funding = FundingIntent.objects.create(
            user=self.customer, reference="ZPORTALFUNDREVIEW1",
            amount=Decimal("2500"),
            meta={
                "provider": "mono", "provider_reference": "MONO-PAY-PORTAL-1",
                "raw_provider_payload": {"secret": "must-not-leak"},
                "funding_review": {
                    "active": True, "reason": "amount_mismatch",
                    "observed_amount": "2000", "currency": "NGN",
                    "evidence": {"provider_reference": "MONO-EVIDENCE-1"},
                },
            },
        )
        self.reversal = ReversalEvidence.objects.create(
            provider=ReversalEvidence.WEMA,
            provider_reference="ALAT-PORTAL-RETURN-1",
            provider_reference_hash="a" * 64,
            user=self.customer, amount=Decimal("700"),
            initial_reason="unmatched_reversal", reason="unmatched_reversal",
            state=ReversalEvidence.ACTIVE,
        )
        ReversalEvidenceObservation.objects.create(
            evidence=self.reversal, amount=Decimal("700"))

    def test_finance_lists_every_review_without_raw_provider_payloads(self):
        reversals = self.post("txn/reversal-cases", token=self.maker)
        cards = self.post("txn/card-funding-cases", token=self.maker)
        funding = self.post("txn/funding-review-cases", token=self.maker)

        self.assertEqual(reversals.status_code, 200, reversals.content)
        self.assertEqual(cards.status_code, 200, cards.content)
        self.assertEqual(funding.status_code, 200, funding.content)
        self.assertEqual(reversals.json()["cases"][0]["provider_reference"],
                         "ALAT-PORTAL-RETURN-1")
        self.assertEqual(cards.json()["cases"][0]["card_last4"], "7788")
        self.assertEqual(funding.json()["cases"][0]["review_reason"],
                         "amount_mismatch")
        rendered = b"".join((reversals.content, cards.content, funding.content))
        self.assertNotIn(b"never-return-this-token", rendered)
        self.assertNotIn(b"must-not-leak", rendered)

    def test_reversal_queue_lists_every_associated_payout_for_selection(self):
        payouts = [
            Transaction.objects.create(
                user=self.customer, service="Bank transfer",
                amount=Decimal("700"), direction=Transaction.OUT,
                transaction_status=Transaction.SUCCESS,
                reference=f"ZPORTALMULTIPAYOUT{index}", meta={"bank": "Wema"},
            )
            for index in (1, 2)
        ]
        self.reversal.associated_payouts.add(*payouts)

        response = self.post("txn/reversal-cases", token=self.maker)

        self.assertEqual(response.status_code, 200, response.content)
        case = next(row for row in response.json()["cases"]
                    if row["id"] == self.reversal.pk)
        self.assertEqual(
            case["payout_references"],
            ["ZPORTALMULTIPAYOUT1", "ZPORTALMULTIPAYOUT2"],
        )
        self.assertEqual(case["payout_reference"], "")

    def test_non_finance_cannot_list_or_submit_money_reviews(self):
        for path in ("txn/reversal-cases", "txn/card-funding-cases",
                     "txn/funding-review-cases"):
            self.assertEqual(self.post(path, token=self.support).status_code, 403)
        response = self.post("txn/funding-resolution", {
            "reference": self.funding.reference,
            "evidence_reference": "MONO-EVIDENCE-1",
            "confirmed_amount": "2500",
            "disposition": "confirm_paid",
            "reason": "Settlement statement checked carefully",
        }, token=self.support)
        self.assertEqual(response.status_code, 403)

    def test_super_admin_can_open_every_money_review_queue(self):
        for path in ("txn/reversal-cases", "txn/card-funding-cases",
                     "txn/funding-review-cases", "approvals"):
            self.assertEqual(self.post(path, token=self.super_token).status_code,
                             200, path)

    def test_each_review_can_be_submitted_and_enters_the_generic_queue(self):
        reversal = self.post("txn/reversal-resolution", {
            "reference": "", "evidence_reference": "ALAT-PORTAL-RETURN-1",
            "confirmed_amount": "700", "disposition": "credit_as_deposit",
            "reason": "Bank return statement confirms customer deposit",
        }, token=self.maker)
        card = self.post("txn/card-funding-resolution", {
            "reference": self.card_txn.reference,
            "evidence_reference": "ISSUER-TRACE-PORTAL-1",
            "confirmed_amount": "1500", "disposition": "confirm_failed",
            "reason": "Issuer settlement statement confirms failed load",
        }, token=self.maker)
        funding = self.post("txn/funding-resolution", {
            "reference": self.funding.reference,
            "evidence_reference": "MONO-EVIDENCE-1",
            "confirmed_amount": "2500", "disposition": "confirm_paid",
            "reason": "Provider settlement statement confirms exact payment",
        }, token=self.maker)
        for response in (reversal, card, funding):
            self.assertEqual(response.status_code, 200, response.content)
            self.assertTrue(response.json()["pending_approval"])

        queue = self.post("approvals", token=self.checker)
        self.assertEqual(queue.status_code, 200, queue.content)
        actions = {row["action"] for row in queue.json()["rows"]}
        self.assertTrue({
            "wallet.reversal_quarantine_resolution",
            "wallet.card_funding_resolution",
            "wallet.funding_review_resolution",
        }.issubset(actions))
        by_action = {row["action"]: row for row in queue.json()["rows"]}
        self.assertEqual(
            by_action["wallet.reversal_quarantine_resolution"]["payload"]["amount"],
            "700.00",
        )
        self.assertEqual(
            by_action["wallet.card_funding_resolution"]["payload"]["evidence_reference"],
            "ISSUER-TRACE-PORTAL-1",
        )
        self.assertEqual(
            by_action["wallet.funding_review_resolution"]["payload"]["amount"],
            "2500.00",
        )
        # The browser gets a rendering allowlist, not immutable evidence snapshots.
        self.assertNotIn("evidence_snapshot", json.dumps(queue.json()))
        self.assertNotIn("raw_provider_payload", json.dumps(queue.json()))

    def test_already_credited_funding_conflict_is_visible_and_acknowledged_only(self):
        from wallet.models import Wallet

        self.funding.status = FundingIntent.PAID
        self.funding.credited = True
        self.funding.save(update_fields=["status", "credited", "updated"])
        Transaction.objects.create(
            user=self.customer, service="Wallet top-up",
            amount=self.funding.amount, direction=Transaction.IN,
            transaction_status=Transaction.SUCCESS,
            reference=self.funding.reference,
        )
        before = Wallet.objects.get(user=self.customer).balance

        listed = self.post("txn/funding-review-cases", token=self.maker)
        case = next(row for row in listed.json()["cases"]
                    if row["reference"] == self.funding.reference)
        self.assertTrue(case["credited"])
        self.assertEqual(case["dispositions"], ["confirm_existing_credit"])

        requested = self.post("txn/funding-resolution", {
            "reference": self.funding.reference,
            "evidence_reference": "MONO-EVIDENCE-PAID-1",
            "confirmed_amount": "2500",
            "disposition": "confirm_existing_credit",
            "reason": "Existing exact wallet credit matches settlement statement",
        }, token=self.maker)
        self.assertEqual(requested.status_code, 200, requested.content)
        decided = self.post("approvals-decide", {
            "id": requested.json()["approval_id"], "approve": True,
            "note": "Exact credit and settlement evidence rechecked",
        }, token=self.checker)
        self.assertEqual(decided.status_code, 200, decided.content)
        self.assertEqual(decided.json()["status"], ApprovalRequest.EXECUTED)
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, before)

    def test_operator_rows_override_terminal_status_while_review_is_active(self):
        reversal_txn = Transaction.objects.create(
            user=self.customer, service="Bank transfer", amount=Decimal("700"),
            direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
            reference="ZPORTALREVERSALSTATUS1",
            meta={"bank": "Wema"},
        )
        self.reversal.payout = reversal_txn
        self.reversal.save(update_fields=["payout", "last_seen"])
        associated_reversal_txn = Transaction.objects.create(
            user=self.customer, service="Bank transfer", amount=Decimal("700"),
            direction=Transaction.OUT,
            transaction_status=Transaction.SUCCESS,
            reference="ZPORTALASSOCIATEDREV1", meta={"bank": "Wema"},
        )
        self.reversal.associated_payouts.add(associated_reversal_txn)
        self.card_txn.transaction_status = Transaction.SUCCESS
        self.card_txn.meta = {
            **self.card_txn.meta, "reconcile": False,
            "card_balance_review": True,
        }
        self.card_txn.save(update_fields=["transaction_status", "meta"])
        funding_txn = Transaction.objects.create(
            user=self.customer, service="Wallet funding", amount=Decimal("2500"),
            direction=Transaction.IN, transaction_status=Transaction.SUCCESS,
            reference=self.funding.reference,
        )

        rows = self.post("transactions", token=self.maker).json()["rows"]
        by_ref = {row["id"]: row for row in rows}
        for reference in (
            reversal_txn.reference, associated_reversal_txn.reference,
            self.card_txn.reference, funding_txn.reference,
        ):
            self.assertEqual(by_ref[reference]["status"], "under_review")
            self.assertTrue(by_ref[reference]["underReview"])

    def test_live_bundle_exposes_explicit_review_fields_and_second_approval(self):
        root = Path(__file__).resolve().parent / "static" / "portal" / "admin"
        source = (root / "views-a.jsx").read_text(encoding="utf-8")
        api = (root / "api.js").read_text(encoding="utf-8")
        for label in ("Provider evidence reference", "Confirmed amount",
                      "Accounting treatment", "Payout to resolve", "Reason"):
            self.assertIn(label, source)
        self.assertIn("A different finance operator must approve", source)
        for action in ("reversalResolution", "cardFundingResolution",
                       "fundingResolution", "approvalDecide"):
            self.assertIn(action, api)


class WebPagesTests(TestCase):
    def test_landing_prototype_portal_render(self):
        c = Client()
        for path, marker in (("/", b"Zitch"), ("/prototype/", b"root"), ("/portal/", b"root")):
            res = c.get(path)
            self.assertEqual(res.status_code, 200, path)
            self.assertIn(marker, res.content)

    def test_public_pages_never_link_to_the_operator_portal(self):
        """The money-control surface is staff-only and must not be advertised to
        the public. A footer link to it used to sit on both landing pages; this
        pins it out of every page a visitor can reach without credentials."""
        c = Client()
        for path in ("/", "/console/", "/prototype/"):
            res = c.get(path)
            if res.status_code != 200:
                continue
            body = res.content.lower()
            self.assertNotIn(b"admin portal", body, path)
            self.assertNotIn(b'href="/portal/', body, path)
            self.assertNotIn(b'href="/console/portal/', body, path)
            self.assertNotIn(b'href="/admin/', body, path)

    def test_public_pages_print_no_template_comment_and_no_dead_footer_link(self):
        """A {# #} comment over several lines is not a comment to Django: the note
        about the staff portal was printed in the public footer, and pushed the
        page wider than a phone."""
        c = Client()
        for path in ("/", "/console/"):
            body = c.get(path).content.decode()
            self.assertNotIn("{#", body, path)
            self.assertNotIn("operator portal", body.lower(), path)
            footer = body[body.index("<footer"):]
            self.assertNotIn('href="#"', footer, path)

    # The demo class names also appear in the stylesheet, which ships in both
    # modes — so these assert on the rendered elements, never the bare string.
    LIVE_BODY, DEMO_BODY = b'<body class="">', b'<body class="is-demo">'
    LIVE_BAR, DEMO_BAR = b'class="mode-bar"', b'class="mode-bar mode-bar--demo"'

    def test_live_portal_loads_the_live_bundle_and_no_fixtures(self):
        """The default must never be the mock. /portal/ with no query string is
        what an operator reaches from a bookmark, so it has to be the live one."""
        body = Client().get("/portal/").content
        self.assertIn(b"/static/portal/build/admin.js", body)
        self.assertNotIn(b"/static/portal/build/admin-demo.js", body)
        self.assertNotIn(b"/static/console/portal/", body)
        self.assertIn(self.LIVE_BODY, body)
        self.assertIn(self.LIVE_BAR, body)

    def test_demo_mode_loads_the_fixture_bundle_and_not_the_live_one(self):
        """Demo mode serves the console bundle and none of the live one.

        This assertion is about which files the PAGE pulls in, and that is all
        it was ever evidence of. It used to be documented as proof that demo
        mode "is incapable of calling the API" — it was not, and it passed
        happily while demo mode read and wrote live production data through a
        client inlined in the console bundle's own data.js. DemoBundleTests
        below is what actually holds that line; this one holds the wiring.
        """
        body = Client().get("/portal/?mode=demo").content
        self.assertIn(b"/static/portal/build/admin-demo.js", body)
        self.assertNotIn(b"/static/portal/build/admin.js", body)
        self.assertNotIn(b"/static/portal/admin/", body)

    def test_demo_mode_is_flagged_in_the_markup(self):
        """Two portals that looked identical was the whole problem. Pin the
        marks that make demo unmistakable so a restyle can't quietly drop them."""
        body = Client().get("/portal/?mode=demo").content
        self.assertIn(self.DEMO_BODY, body)           # viewport frame
        self.assertIn(self.DEMO_BAR, body)            # striped bar
        self.assertIn(b"nothing here is real", body)  # plain-language warning

    def test_unknown_mode_falls_back_to_live(self):
        """Fail safe: any value that isn't exactly "demo" — a typo, a stale
        link, ?mode=live — serves the real portal rather than fixtures."""
        for qs in ("?mode=", "?mode=live", "?mode=DEMO", "?mode=demo2", "?other=demo"):
            body = Client().get("/portal/" + qs).content
            self.assertIn(b"/static/portal/build/admin.js", body, qs)
            self.assertIn(self.LIVE_BODY, body, qs)

    def test_no_template_syntax_leaks_into_either_page(self):
        """Django's {# #} comment is SINGLE-LINE only — a multi-line one is not a
        comment at all and renders verbatim across the top of the portal. Caught
        in review by screenshotting the page; the bundle-and-class assertions all
        passed straight through it, so pin the rendered text too."""
        # `}}` is deliberately not checked: minified CSS closes a nested @media
        # block with it, so it is not evidence of anything.
        for qs in ("", "?mode=demo"):
            body = Client().get("/portal/" + qs).content
            for leak in (b"{#", b"#}", b"{%", b"%}", b"{{"):
                self.assertNotIn(leak, body, f"{leak!r} leaked at /portal/{qs}")

    def test_old_console_portal_url_redirects_to_live_portal(self):
        """The legacy console shortcut must open the authenticated live portal."""
        res = Client().get("/console/portal/")
        self.assertEqual(res.status_code, 302)
        self.assertEqual(res["Location"], "/portal/")

    def test_console_landing_and_app_are_untouched(self):
        """Only the duplicate portal was consolidated; the other two console
        surfaces are still served verbatim."""
        c = Client()
        for path in ("/console/", "/console/app/"):
            self.assertEqual(c.get(path).status_code, 200, path)

    def test_health_moved_to_healthz(self):
        res = Client().get("/healthz")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["status"])

    @override_settings(PUBLIC_HEALTH_DETAILS=False)
    def test_production_healthz_discloses_no_integration_topology(self):
        res = Client().get("/healthz")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": True, "service": "zitch-api"})
        self.assertEqual(res["Cache-Control"], "no-store")

    def test_healthz_answers_the_whatsapp_question(self):
        """This is the only endpoint reachable without a login, and a silent
        WhatsApp bot is indistinguishable from a healthy one everywhere else. The
        two readings that matter are whether the channel is switched on at all,
        and whether Meta has ever actually reached us."""
        integrations = Client().get("/healthz").json()["integrations"]
        self.assertIn(integrations["whatsapp_mode"], {"disabled", "sandbox", "live"})
        self.assertIn("whatsapp_live", integrations)
        self.assertIn("whatsapp_webhook_reached", integrations)
        self.assertIn("whatsapp_outbound_failing", integrations)

    def test_healthz_separates_not_receiving_from_cannot_reply(self):
        """An expired token breaks only the outbound leg, so `reached` stays true
        while the bot is mute. /whatsapp-diagnose reports that behind an admin
        login — which an operator debugging from a phone does not have."""
        from whatsapp.models import WaMessageLog

        def reading():
            return Client().get("/healthz").json()["integrations"]["whatsapp_outbound_failing"]

        self.assertIsNone(reading())          # nothing sent: not evidence of health
        WaMessageLog.objects.create(msisdn="2348010000000", direction=WaMessageLog.OUT,
                                    text="a", processing_error="190")
        self.assertTrue(reading())
        WaMessageLog.objects.create(msisdn="2348010000000", direction=WaMessageLog.OUT,
                                    text="b")
        self.assertFalse(reading())

    def test_healthz_carries_no_secret(self):
        """It is public. Every value is a boolean or a provider name."""
        body = Client().get("/healthz").content.decode()
        for secret in ("TOKEN", "APP_SECRET", "api_key", "Bearer"):
            self.assertNotIn(secret, body)

    def test_healthz_still_answers_when_the_database_is_gone(self):
        """/healthz is the platform's LIVENESS probe — `readyz` owns the database.
        A diagnostic detail must never be the reason the platform decides the
        service is down and cycles it."""
        with patch("whatsapp.models.WebhookEvent.objects") as objects:
            objects.filter.side_effect = RuntimeError("no database")
            res = Client().get("/healthz")
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json()["integrations"]["whatsapp_webhook_reached"])


class DemoBundleTests(SimpleTestCase):
    """The demo bundle must be incapable of reaching the network.

    The page-level tests above check which script files each mode loads, and a
    reviewer read that as isolation. It was not. The live client was never a
    separate file to leave out — it was inlined in the demo bundle's own
    data.js, pointed at the staff API rather than the portal API that the
    comments and tests kept naming. So demo mode signed operators in for real,
    rendered real customer rows, and fired real writes (wallet credits, KYC
    decisions, the global AI kill switch) from behind a bar promising that
    nothing there was real.

    Filenames could not see that. These read the bytes.
    """

    DEMO = Path(__file__).resolve().parent.parent / "console" / "static" / "console" / "portal"
    LIVE = Path(__file__).resolve().parent / "static" / "portal" / "admin"

    # Ways to put a byte on the wire. Deliberately not a list of URLs or mounts:
    # the original guarantee was written about one URL, which is exactly how a
    # second one walked past it.
    NETWORK = ("fetch(", "XMLHttpRequest", "sendBeacon", "WebSocket", "EventSource", "new Image(")

    def sources(self, folder):
        return sorted(p for p in folder.iterdir() if p.suffix in (".js", ".jsx"))

    def test_the_bundle_is_where_this_test_thinks_it_is(self):
        """Without this, a rename makes every assertion below vacuously true."""
        self.assertEqual(
            [p.name for p in self.sources(self.DEMO)],
            ["data.js", "portal.jsx", "ui.jsx", "views-a.jsx", "views-b.jsx", "views-c.jsx"],
        )

    def test_demo_bundle_has_no_network_primitive(self):
        # The browser runs the compiled file, not the sources, so check both.
        built = Path(__file__).resolve().parent / "static" / "portal" / "build" / "admin-demo.js"
        for path in self.sources(self.DEMO) + [built]:
            src = path.read_text(encoding="utf-8")
            for token in self.NETWORK:
                self.assertNotIn(token, src, f"{path.name} can reach the network via {token!r}")

    def test_demo_bundle_neither_stores_nor_sends_a_credential(self):
        """Signing into the old demo persisted a real staff bearer token. The
        only reference left is the line that deletes the stale one."""
        for path in self.sources(self.DEMO):
            src = path.read_text(encoding="utf-8")
            self.assertNotIn("localStorage.setItem", src, path.name)
            self.assertNotIn("sessionStorage.setItem", src, path.name)
            self.assertNotIn("Authorization", src, path.name)
        data = (self.DEMO / "data.js").read_text(encoding="utf-8")
        self.assertIn("removeItem('zadm_token')", data)

    def test_demo_bundle_offers_no_password_field(self):
        """A live-looking sign-in on a page stamped DEMO teaches operators to
        type real credentials into a mock. There is nowhere to type them now."""
        for path in self.sources(self.DEMO):
            self.assertNotIn("type=\"password\"", path.read_text(encoding="utf-8"), path.name)

    def test_the_live_bundle_still_has_its_client(self):
        """Keeps the assertions above from passing for the wrong reason. What
        they forbid has to exist next door, or they prove nothing about
        isolation — an empty or renamed folder would satisfy them too."""
        self.assertIn("fetch(", (self.LIVE / "api.js").read_text(encoding="utf-8"))


class ConsolePageHardeningTests(TestCase):
    """The console keeps an operator's bearer token in the browser, so the page
    itself is part of the security boundary."""

    def test_every_script_is_a_same_origin_file(self):
        """No CDN React, no in-browser Babel, no inline script: anything that
        could put code on this page has to come from this deploy."""
        for qs in ("", "?mode=demo"):
            body = Client().get("/portal/" + qs).content.decode()
            scripts = re.findall(r"<script\b([^>]*)>", body, re.IGNORECASE)
            self.assertTrue(scripts, qs)
            for attrs in scripts:
                src = re.search(r'src="([^"]+)"', attrs)
                self.assertIsNotNone(src, f"inline script on /portal/{qs}")
                self.assertTrue(src.group(1).startswith("/static/"), src.group(1))
            self.assertNotIn("text/babel", body)
            self.assertNotIn("unpkg.com", body)

    def test_content_security_policy_refuses_foreign_and_inline_script(self):
        for qs in ("", "?mode=demo"):
            response = Client().get("/portal/" + qs)
            csp = response["Content-Security-Policy"]
            directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
            self.assertEqual(directives["script-src"], "'self'")
            self.assertEqual(directives["connect-src"], "'self'")
            self.assertEqual(directives["frame-ancestors"], "'none'")
            self.assertEqual(directives["object-src"], "'none'")
            self.assertNotIn("unsafe-eval", csp)

    def test_vendored_react_and_built_bundles_exist(self):
        static = Path(__file__).resolve().parent / "static" / "portal"
        for rel in ("vendor/react-18.3.1.production.min.js", "vendor/react-dom-18.3.1.production.min.js",
                    "build/admin.js", "build/admin-demo.js"):
            self.assertTrue((static / rel).is_file(), rel)

    def test_console_has_the_coil_as_its_tab_icon(self):
        body = Client().get("/portal/").content
        self.assertIn(b'rel="icon"', body)
        self.assertIn(b"portal/assets/brand/favicon-32.png", body)
        self.assertIn(b'rel="apple-touch-icon"', body)

    def test_root_favicon_points_at_the_coil(self):
        response = Client().get("/favicon.ico")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].endswith("portal/assets/brand/favicon.ico"))
        brand = Path(__file__).resolve().parent / "static" / "portal" / "assets" / "brand"
        self.assertTrue((brand / "favicon.ico").is_file())


class ConsoleRoutesExistTests(SimpleTestCase):
    """Every endpoint the live console calls must resolve. The console asked
    for approvals/list and approvals/decide while the server only ever had
    approvals/ and approvals-decide/, so the Transactions and Broadcasts pages
    could not list or decide a single maker/checker request, and no test saw
    it because nothing compared the client's paths with the URLconf."""

    LIVE = Path(__file__).resolve().parent / "static" / "portal" / "admin"

    def paths(self, pattern):
        found = set()
        for path in self.LIVE.iterdir():
            if path.suffix in (".js", ".jsx"):
                found.update(re.findall(pattern, path.read_text(encoding="utf-8")))
        return found

    def test_every_ops_call_resolves(self):
        from django.urls import Resolver404, resolve
        ops = self.paths(r"\bcall\('([a-z0-9/-]+)'")
        whatsapp = self.paths(r"\bopsCall\('([a-z0-9/-]+)'")
        self.assertIn("approvals", ops)
        self.assertIn("handover", whatsapp)
        for prefix, names in (("/api/ops/", ops), ("/api/whatsapp/ops/", whatsapp)):
            for name in sorted(names):
                url = prefix + name + "/"
                try:
                    resolve(url)
                except Resolver404:
                    self.fail(f"the console calls {url}, which does not exist")


class BuiltBundleTests(SimpleTestCase):
    """The console runs the precompiled files under static/portal/build/. Edit a
    .jsx source without rebuilding and production silently keeps the old code,
    so the bundle header records a digest of its sources and this recomputes it.
    Fix a failure with:  node scripts/build-admin-portal.cjs
    """

    BACKEND = Path(__file__).resolve().parent.parent
    BUILD = Path(__file__).resolve().parent / "static" / "portal" / "build"

    @staticmethod
    def digest(backend, rels):
        # Must match digest() in scripts/build-admin-portal.cjs.
        h = hashlib.sha256()
        for rel in rels:
            h.update(rel.encode())
            h.update(b"\0")
            h.update((backend / rel).read_bytes())
            h.update(b"\0")
        return h.hexdigest()

    def test_bundles_match_their_sources(self):
        for name in ("admin.js", "admin-demo.js"):
            head = (self.BUILD / name).read_text(encoding="utf-8")[:2000]
            rels = re.search(r"\* sources: (.+)\n", head).group(1).split()
            recorded = re.search(r"\* sources-sha256: ([0-9a-f]{64})", head).group(1)
            self.assertTrue(rels, name)
            self.assertEqual(
                self.digest(self.BACKEND, rels), recorded,
                f"{name} is stale: run `node scripts/build-admin-portal.cjs` and commit the result",
            )

    def test_live_bundle_lists_every_live_source(self):
        """A new view file that the build script does not know about would be
        left out of the bundle and its components would be undefined."""
        head = (self.BUILD / "admin.js").read_text(encoding="utf-8")[:2000]
        rels = set(re.search(r"\* sources: (.+)\n", head).group(1).split())
        live = Path(__file__).resolve().parent / "static" / "portal" / "admin"
        on_disk = {f"portal/static/portal/admin/{p.name}" for p in live.iterdir() if p.suffix in (".js", ".jsx")}
        self.assertEqual(rels, on_disk)


class DiagnosticsPageTests(TestCase):
    """Every *-diagnose endpoint needs an Authorization header — curl, therefore a
    terminal. An operator working from a browser and the hosting dashboard could reach
    only /healthz and was otherwise blind."""

    def setUp(self):
        self.client = Client()
        self.staff = User.objects.create_user(username="ops-diag", password="pw-diag-1",
                                              is_staff=True, is_superuser=True)

    def test_requires_a_staff_session_not_a_bearer_token(self):
        res = self.client.get("/admin/diagnostics/")
        self.assertEqual(res.status_code, 302)                 # to the admin login
        self.assertIn("/admin/login/", res["Location"])

    def test_renders_every_rail_without_a_terminal(self):
        self.client.force_login(self.staff)
        res = self.client.get("/admin/diagnostics/")
        self.assertEqual(res.status_code, 200)
        body = res.content.decode()
        for expected in ("Partnership preflight", "Wema / ALAT", "SMS (Termii)",
                         "Bank bill payments"):
            self.assertIn(expected, body)

    def test_a_failing_probe_does_not_take_the_page_down(self):
        # The page exists precisely for when something is broken.
        self.client.force_login(self.staff)
        with patch("utility.wema.wema_diagnostics", side_effect=RuntimeError("rail down")):
            res = self.client.get("/admin/diagnostics/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("rail down", res.content.decode())

    def test_a_page_load_never_sends_an_sms(self):
        # It costs money and it is a real message to a real handset.
        self.client.force_login(self.staff)
        with patch("utility.providers.sms_probe") as probe:
            self.client.get("/admin/diagnostics/")
        probe.assert_not_called()

    def test_the_button_sends_one_and_says_accepted_is_not_delivered(self):
        self.client.force_login(self.staff)
        with patch("utility.providers.sms_probe",
                   return_value={"sent": {"ok": True}}) as probe:
            res = self.client.post("/admin/diagnostics/", {"sms_to": "0803 000 0000"})
        self.assertEqual(probe.call_args[0][0], "08030000000")   # digits only
        self.assertIn("Accepted is not delivered", res.content.decode())

    def test_only_a_role_that_may_message_customers_can_send_one(self):
        """The page opens for every operator, read-only ones included. The button
        texts any number and spends the SMS wallet, which sign-in codes need."""
        for role, sends in (("read_only", False), ("finance", False), ("support", True)):
            with self.subTest(role=role), \
                    patch("utility.providers.sms_probe", return_value={"sent": {"ok": True}}) as probe:
                self.client.force_login(make_staff(f"diag-{role}", role=role))
                res = self.client.post("/admin/diagnostics/", {"sms_to": "08030000000"})
                self.assertEqual(res.status_code, 200)
                self.assertEqual(probe.called, sends)
                self.assertEqual("can&#x27;t send a test SMS" in res.content.decode(), not sends)

    def test_a_test_sms_is_on_the_audit_log(self):
        self.client.force_login(self.staff)
        with patch("utility.providers.sms_probe", return_value={"send": {"ok": True}}):
            self.client.post("/admin/diagnostics/", {"sms_to": "08030000000"})
        row = AuditLog.objects.get(action="diagnostics.sms_test")
        self.assertEqual(row.actor_id, str(self.staff.pk))
        self.assertNotIn("08030000000", row.target)

    def test_no_secret_reaches_the_page(self):
        self.client.force_login(self.staff)
        with override_settings(TERMII={"API_KEY": "tk_supersecret", "SENDER_ID": "Zitch",
                                       "CHANNEL": "dnd", "BASE_URL": "https://v3.api.termii.com"}):
            res = self.client.get("/admin/diagnostics/")
        self.assertNotIn("tk_supersecret", res.content.decode())

    def test_the_whatsapp_verdict_reaches_the_page(self):
        """The page exists so an operator with no shell can find out why something is
        broken. WhatsApp's failure mode — a queue nobody is draining — is invisible
        from every other surface, including the webhook's own 200s."""
        from datetime import timedelta

        from django.utils import timezone

        from whatsapp.models import WaMessageLog

        row = WaMessageLog.objects.create(
            msisdn="2348011112222", direction=WaMessageLog.IN,
            wa_message_id="stuck-page-1", text="hello")
        # `created` is auto_now_add, so age it with an UPDATE rather than on insert.
        WaMessageLog.objects.filter(pk=row.pk).update(
            created=timezone.now() - timedelta(minutes=9))
        self.client.force_login(self.staff)
        res = self.client.get("/admin/diagnostics/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("WhatsApp", res.content.decode())
        self.assertIn("worker_appears_stalled", res.content.decode())


class VoiceNotesConfigTests(PortalTestCase):
    """Claude cannot hear audio, so voice notes get their own speech-to-text key."""

    def setUp(self):
        super().setUp()
        self.admin = AccessToken.issue(make_staff("amara", superuser=True),
                                       scope=AccessToken.ADMIN).key
        self.viewer = AccessToken.issue(make_staff("kunle", role="support"),
                                        scope=AccessToken.ADMIN).key
        self.post("ai-config-save", {"provider": "anthropic", "model": "claude-haiku-5-5",
                                     "api_key": "sk-ant-main-0000"}, token=self.admin)

    def test_claude_line_reports_voice_notes_off_until_a_key_is_saved(self):
        body = self.post("ai-config", token=self.admin).json()
        self.assertFalse(body["voice_on"])
        self.assertFalse(body["voice_via_main"])
        self.assertEqual({p["id"] for p in body["voice_providers"]}, {"openai", "groq"})

    def test_saving_a_voice_key_turns_voice_on_and_stores_it_encrypted(self):
        res = self.post("ai-voice-save", {"provider": "groq", "api_key": "gsk_voice_value_9876"},
                        token=self.admin)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["voice_on"])
        self.assertEqual(body["voice_label"], "Groq")
        self.assertEqual(body["voice_key_masked"], "••••••••9876")
        self.assertNotIn("gsk_voice", json.dumps(body))
        stored = SystemSetting.get("llm_voice_api_key_enc", "")
        self.assertTrue(stored)
        self.assertNotIn("gsk_voice", stored)
        audit = AuditLog.objects.filter(action="ai.voice_config").latest("id")
        self.assertNotIn("gsk_voice", json.dumps([audit.before, audit.after]))
        from whatsapp import llm
        self.assertEqual(llm.voice_config()["model"], "whisper-large-v3-turbo")
        # The main Claude key is untouched.
        self.assertEqual(llm.stored_api_key(), "sk-ant-main-0000")

    def test_turning_voice_off_clears_the_key(self):
        self.post("ai-voice-save", {"provider": "openai", "api_key": "sk-voice-1111"}, token=self.admin)
        body = self.post("ai-voice-save", {"provider": ""}, token=self.admin).json()
        self.assertFalse(body["voice_on"])
        self.assertEqual(SystemSetting.get("llm_voice_api_key_enc", ""), "")

    def test_a_provider_without_speech_to_text_is_refused(self):
        res = self.post("ai-voice-save", {"provider": "anthropic", "api_key": "x"}, token=self.admin)
        self.assertEqual(res.status_code, 400)

    def test_only_settings_staff_can_change_it(self):
        res = self.post("ai-voice-save", {"provider": "groq", "api_key": "k"}, token=self.viewer)
        self.assertEqual(res.status_code, 403)


class AiProviderConfigTests(PortalTestCase):
    """Operators pick the model provider from the console. The key is stored
    encrypted, never echoed back, and a provider swap cannot change what the
    platform will DO — the router still validates every intent."""

    def setUp(self):
        super().setUp()
        self.admin = AccessToken.issue(make_staff("amara", superuser=True),
                                       scope=AccessToken.ADMIN).key
        self.viewer = AccessToken.issue(make_staff("kunle", role="support"),
                                        scope=AccessToken.ADMIN).key

    def test_catalogue_lists_every_supported_provider(self):
        body = self.post("ai-config", token=self.admin).json()
        ids = {p["id"] for p in body["providers"]}
        self.assertTrue({"anthropic", "openai", "gemini", "xai", "groq",
                         "deepseek", "moonshot", "qwen", "custom"} <= ids)

    def test_saving_stores_the_key_encrypted_and_never_returns_it(self):
        res = self.post("ai-config-save", {"provider": "openai", "model": "gpt-4o-mini",
                                           "api_key": "sk-secret-value-1234"}, token=self.admin)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["api_key_masked"], "••••••••1234")
        self.assertNotIn("sk-secret", json.dumps(body))
        # At rest: ciphertext, not the key.
        stored = SystemSetting.get("llm_api_key_enc", "")
        self.assertTrue(stored)
        self.assertNotIn("sk-secret", stored)
        # ...and it round-trips for the caller that actually needs it.
        from whatsapp import llm
        self.assertEqual(llm.stored_api_key(), "sk-secret-value-1234")
        self.assertTrue(llm.configured())

    def test_reading_the_config_never_exposes_the_key(self):
        self.post("ai-config-save", {"provider": "openai", "model": "gpt-4o-mini",
                                     "api_key": "sk-secret-value-1234"}, token=self.admin)
        body = self.post("ai-config", token=self.admin).json()
        self.assertNotIn("sk-secret", json.dumps(body))
        self.assertEqual(body["api_key_masked"], "••••••••1234")

    def test_changing_the_model_keeps_the_existing_key(self):
        self.post("ai-config-save", {"provider": "openai", "model": "gpt-4o-mini",
                                     "api_key": "sk-secret-value-1234"}, token=self.admin)
        self.post("ai-config-save", {"provider": "openai", "model": "gpt-4o"}, token=self.admin)
        from whatsapp import llm
        self.assertEqual(llm.stored_api_key(), "sk-secret-value-1234")
        self.assertEqual(llm.active_config()["model"], "gpt-4o")

    def test_a_custom_provider_needs_an_https_base_url(self):
        self.assertEqual(self.post("ai-config-save", {"provider": "custom", "model": "m"},
                                   token=self.admin).status_code, 400)
        # http:// would put the provider key on the wire in clear.
        self.assertEqual(self.post("ai-config-save", {"provider": "custom", "model": "m",
                                                      "base_url": "http://llm.example.com/v1"},
                                   token=self.admin).status_code, 400)
        with patch("socket.getaddrinfo",
                   return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
            self.assertEqual(self.post("ai-config-save", {"provider": "custom", "model": "m",
                                                          "base_url": "https://llm.example.com/v1"},
                                       token=self.admin).status_code, 200)

    @override_settings(LLM={"API_KEY": "", "MODEL": "", "ALLOW_CUSTOM_ENDPOINT": False})
    def test_production_refuses_custom_model_endpoints_even_when_public(self):
        with patch("socket.getaddrinfo",
                   return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
            res = self.post("ai-config-save", {
                "provider": "custom", "model": "m",
                "base_url": "https://llm.example.com/v1",
            }, token=self.admin)
        self.assertEqual(res.status_code, 403)

    def test_a_custom_endpoint_cannot_be_aimed_inside_the_deployment(self):
        """A configurable base URL makes the backend an HTTP client pointed
        wherever an operator says, carrying customer text and a bearer header.
        Private and link-local targets — cloud metadata above all — are refused."""
        for addr in ("169.254.169.254",   # cloud instance metadata
                     "127.0.0.1",         # loopback
                     "10.1.2.3",          # private
                     "192.168.1.10"):
            with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", (addr, 443))]):
                res = self.post("ai-config-save", {"provider": "custom", "model": "m",
                                                   "base_url": "https://sneaky.example.com/v1"},
                                token=self.admin)
                self.assertEqual(res.status_code, 400, addr)
                self.assertIn("private or link-local", res.json()["message"])
        # Unresolvable is refused too, rather than saved and failing later.
        with patch("socket.getaddrinfo", side_effect=OSError("nxdomain")):
            self.assertEqual(self.post("ai-config-save", {"provider": "custom", "model": "m",
                                                          "base_url": "https://nope.example.com/v1"},
                                       token=self.admin).status_code, 400)
        # A built-in provider is never re-validated against DNS — its URL is ours,
        # so a resolver outage cannot lock an operator out of switching provider.
        with patch("socket.getaddrinfo", side_effect=AssertionError("must not resolve")):
            self.assertEqual(self.post("ai-config-save", {"provider": "openai", "model": "gpt-4o-mini"},
                                       token=self.admin).status_code, 200)

    @override_settings(LLM={"API_KEY": "", "MODEL": "", "ALLOW_CUSTOM_ENDPOINT": False})
    def test_a_built_in_provider_cannot_be_pointed_at_another_host(self):
        """The endpoint check ran only for `custom`, but the value was stored for
        every provider and then preferred over the provider's own URL. Saving
        openai with a base_url sent the stored key and customer messages there,
        with custom endpoints switched off."""
        from whatsapp import llm
        from whatsapp.models import SystemSetting

        for provider, own in (("openai", "https://api.openai.com/v1"),
                              ("groq", "https://api.groq.com/openai/v1"),
                              ("anthropic", "")):
            res = self.post("ai-config-save", {
                "provider": provider, "model": "m", "api_key": "sk-secret-value-1234",
                "base_url": "http://169.254.169.254/v1",
            }, token=self.admin)
            self.assertEqual(res.status_code, 200, provider)
            self.assertEqual(res.json()["base_url"], own, provider)
            self.assertEqual(SystemSetting.get(llm.K_BASE_URL, ""), "", provider)
            self.assertEqual(llm.active_config()["base_url"], own, provider)

    def test_a_stale_stored_endpoint_is_ignored_for_a_built_in_provider(self):
        from whatsapp import llm
        from whatsapp.models import SystemSetting

        self.post("ai-config-save", {"provider": "groq", "model": "m",
                                     "api_key": "sk-secret-value-1234"}, token=self.admin)
        SystemSetting.set(llm.K_BASE_URL, "https://elsewhere.example.com/v1")
        self.assertEqual(llm.active_config()["base_url"], "https://api.groq.com/openai/v1")
        self.assertEqual(llm.voice_config()["base_url"], "https://api.groq.com/openai/v1")

    def test_an_unknown_provider_is_refused(self):
        self.assertEqual(self.post("ai-config-save", {"provider": "hal9000", "model": "m"},
                                   token=self.admin).status_code, 400)

    def test_only_the_settings_capability_can_read_or_change_it(self):
        self.assertEqual(self.post("ai-config", token=self.viewer).status_code, 403)
        self.assertEqual(self.post("ai-config-save", {"provider": "openai", "model": "gpt-4o-mini"},
                                   token=self.viewer).status_code, 403)
        self.assertEqual(self.post("ai-config", token=None).status_code, 401)

    def test_the_change_is_audited_without_the_key(self):
        self.post("ai-config-save", {"provider": "deepseek", "model": "deepseek-chat",
                                     "api_key": "sk-secret-value-1234"}, token=self.admin)
        row = AuditLog.objects.filter(action="ai.config").first()
        self.assertIsNotNone(row)
        blob = json.dumps({"b": row.before, "a": row.after})
        self.assertNotIn("sk-secret", blob)
        self.assertIn("deepseek", blob)
        self.assertTrue(row.after["key_changed"])

    def test_an_openai_style_provider_is_called_in_its_own_wire_format(self):
        from whatsapp import ai, llm

        self.post("ai-config-save", {"provider": "groq", "model": "llama-3.3-70b-versatile",
                                     "api_key": "gsk-1234"}, token=self.admin)

        class Resp:
            status_code = 200
            @staticmethod
            def json():
                return {"choices": [{"message": {"tool_calls": [
                    {"function": {"name": "check_balance", "arguments": '{"currency": null}'}}]}}]}

        with patch("requests.post", return_value=Resp()) as post:
            intent = ai.extract_intent("what is my balance")
        self.assertEqual(intent["name"], "check_balance")
        url = post.call_args[0][0]
        self.assertEqual(url, "https://api.groq.com/openai/v1/chat/completions")
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["tools"][0]["type"], "function")     # OpenAI shape...
        self.assertIn("parameters", sent["tools"][0]["function"])  # ...not input_schema
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer gsk-1234")

    def test_a_provider_failure_falls_back_to_the_deterministic_router(self):
        from whatsapp import ai

        self.post("ai-config-save", {"provider": "openai", "model": "gpt-4o-mini",
                                     "api_key": "sk-1234"}, token=self.admin)
        with patch("requests.post", side_effect=OSError("provider down")):
            self.assertIsNone(ai.extract_intent("send 5k to john"))

    def test_a_half_configured_provider_reads_as_off(self):
        from whatsapp import ai, llm

        SystemSetting.set(llm.K_PROVIDER, "custom")
        SystemSetting.set(llm.K_MODEL, "m")
        llm.set_api_key("k")
        SystemSetting.set(llm.K_BASE_URL, "")     # no endpoint to call
        self.assertFalse(llm.configured())
        self.assertIsNone(ai.extract_intent("balance"))

    def test_django_admin_links_are_superuser_only(self):
        body = self.post("django-admin", token=self.admin).json()
        self.assertTrue(body["available"])
        self.assertTrue(any(s["url"].startswith("/admin/") for s in body["sections"]))
        # A super_admin GROUP member is not a Django superuser: they hold the
        # settings capability but the admin itself would refuse them, so say so
        # here rather than send them to a login they cannot pass.
        grouped = AccessToken.issue(make_staff("bola", role="super_admin"),
                                    scope=AccessToken.ADMIN).key
        body = self.post("django-admin", token=grouped).json()
        self.assertFalse(body["available"])
        self.assertIn("superuser", body["message"])


class AiStateHonestyTests(PortalTestCase):
    """The console must report the AI state the ROUTER enforces. It read a
    missing setting row as "on" while the router read it as "off", so the
    console showed the AI live on a channel that had it switched off."""

    def setUp(self):
        super().setUp()
        self.admin = AccessToken.issue(make_staff("amara", superuser=True),
                                       scope=AccessToken.ADMIN).key

    def test_absent_setting_reads_off_like_the_router(self):
        from whatsapp.models import SystemSetting

        SystemSetting.objects.filter(key="ai_enabled_global").delete()
        self.assertFalse(self.post("ai", token=self.admin).json()["enabled"])
        self.assertFalse(SystemSetting.get_bool("ai_enabled_global", False))

    def test_toggling_on_is_reflected(self):
        self.post("ai-global", {"enabled": True}, token=self.admin)
        self.assertTrue(self.post("ai", token=self.admin).json()["enabled"])

    def test_operator_can_grant_a_customer_ai_consent(self):
        from whatsapp.models import WhatsAppLink

        user = User.objects.create(username="08012340000", phone="08012340000")
        link = WhatsAppLink.objects.create(user=user, wa_msisdn="2348012340000",
                                           status=WhatsAppLink.ACTIVE)
        res = self.post("user-action", {"user_id": user.id, "action": "ai_on"}, token=self.admin)
        self.assertEqual(res.status_code, 200)
        link.refresh_from_db()
        self.assertTrue(link.ai_enabled)
        self.assertTrue(AuditLog.objects.filter(action="user.wa_ai").exists())

    def test_granting_consent_needs_a_linked_number(self):
        user = User.objects.create(username="08012341111", phone="08012341111")
        self.assertEqual(self.post("user-action", {"user_id": user.id, "action": "ai_on"},
                                   token=self.admin).status_code, 404)


class PerUserAiToggleTests(TestCase):
    """The user panel showed "Linked · AI off" with no way to act on it, which
    reads as a broken integration rather than a consent that is simply off."""

    def setUp(self):
        from accounts.models import User as U
        from whatsapp.models import WhatsAppLink

        self.staff = U.objects.create(username="ops@zitch.test", email="ops@zitch.test",
                                      is_staff=True, is_superuser=True)
        self.staff.set_password("Passw0rd123")
        self.staff.save()
        self.customer = U.objects.create(username="08012345678", phone="08012345678")
        self.link = WhatsAppLink.objects.create(user=self.customer, wa_msisdn="2348012345678",
                                                status=WhatsAppLink.ACTIVE)

    def _token(self):
        res = self.client.post("/api/ops/login/",
                               data=json.dumps({"identifier": "ops@zitch.test",
                                                "password": "Passw0rd123"}),
                               content_type="application/json")
        return res.json()["token"]

    def _act(self, action):
        return self.client.post("/api/ops/user-action/",
                                data=json.dumps({"user_id": self.customer.id, "action": action}),
                                content_type="application/json",
                                HTTP_AUTHORIZATION="Bearer " + self._token())

    def test_support_can_grant_and_revoke_it(self):
        self.assertTrue(self.link.ai_enabled)           # on by default
        self.assertEqual(self._act("ai_off").status_code, 200)
        self.link.refresh_from_db()
        self.assertFalse(self.link.ai_enabled)
        self.assertEqual(self._act("ai_on").status_code, 200)
        self.link.refresh_from_db()
        self.assertTrue(self.link.ai_enabled)

    def test_it_is_audited_both_ways(self):
        from whatsapp.models import AuditLog

        self._act("ai_on")
        entry = AuditLog.objects.filter(action="user.wa_ai").order_by("-created").first()
        self.assertIsNotNone(entry)
        self.assertEqual(entry.after.get("ai_enabled"), True)
        self._act("ai_off")
        off = AuditLog.objects.filter(action="user.wa_ai").order_by("-created").first()
        self.assertEqual(off.after.get("ai_enabled"), False)

    def test_an_unlinked_customer_is_refused_rather_than_silently_ignored(self):
        self.link.delete()
        self.assertEqual(self._act("ai_on").status_code, 404)


class DashboardAggregateTests(PortalTestCase):
    """Money figures on the dashboard are naira sums with each conversion counted once."""

    def setUp(self):
        super().setUp()
        self.admin = AccessToken.issue(make_staff("ngozi", superuser=True), scope=AccessToken.ADMIN).key
        self.customer = User.objects.create(username="08011110000", phone="08011110000")

    def _txn(self, reference, amount, currency, direction, service, meta):
        Transaction.objects.create(
            user=self.customer, service=service, amount=Decimal(amount), currency=currency,
            direction=direction, transaction_status=Transaction.SUCCESS, reference=reference,
            meta=meta)

    def _conversions(self):
        # NGN -> USD, written as wallet.forex writes it: an OUT leg in the sold
        # currency with meta "to", an IN leg in the bought one with meta "from".
        self._txn("ZFX1", "1500000", "NGN", Transaction.OUT, "Convert NGN→USD",
                  {"to": "USD", "receive": "1000", "rate": "1500", "channel": "app"})
        self._txn("ZFX1-C", "1000", "USD", Transaction.IN, "Convert NGN→USD",
                  {"from": "NGN", "rate": "1500", "channel": "app"})
        # USD -> NGN.
        self._txn("ZFX2", "100", "USD", Transaction.OUT, "Convert USD→NGN",
                  {"to": "NGN", "receive": "150000", "rate": "1500", "channel": "app"})
        self._txn("ZFX2-C", "150000", "NGN", Transaction.IN, "Convert USD→NGN",
                  {"from": "USD", "rate": "1500", "channel": "app"})

    def test_fx_vol24_counts_naira_sold_into_each_corridor(self):
        self._conversions()
        with patch("portal.views.fx_quote", return_value={"success": True, "rate": 1500}):
            res = self.post("fx", token=self.admin)
        self.assertEqual(res.status_code, 200)
        vol = {r["pair"]: r["vol24"] for r in res.json()["rates"]}
        self.assertEqual(vol["NGN/USD"], 1500000.0)
        self.assertEqual(vol["NGN/GBP"], 0.0)

    def test_summary_sums_naira_only_and_each_conversion_once(self):
        self._conversions()
        self._txn("ZTRF1", "5000", "NGN", Transaction.OUT, "Transfer to Ada", {})
        self._txn("ZUSD1", "40", "USD", Transaction.OUT, "Card payment", {})
        body = self.post("summary", token=self.admin).json()
        naira = 1500000 + 150000 + 5000
        self.assertEqual(body["volume_all"], float(naira))
        self.assertEqual(body["volume_week"], float(naira))
        self.assertEqual(sum(body["volume_14d"]), float(naira))
        self.assertEqual(body["fx_30d"], float(1500000 + 150000))


class InboxAndAuditQueryTests(PortalTestCase):
    def setUp(self):
        super().setUp()
        self.admin = AccessToken.issue(make_staff("tunde", superuser=True), scope=AccessToken.ADMIN).key

    def test_inbox_lists_the_most_recent_numbers_in_constant_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from whatsapp.models import WaMessageLog

        base = timezone.now() - timedelta(days=1)
        for i in range(60):
            log = WaMessageLog.objects.create(msisdn=f"234800000{i:04d}", direction=WaMessageLog.IN)
            WaMessageLog.objects.filter(pk=log.pk).update(created=base + timedelta(minutes=i))
        with CaptureQueriesContext(connection) as many:
            res = self.post("inbox", token=self.admin)
        rows = res.json()["rows"]
        self.assertEqual(len(rows), 50)
        # The newest 50 numbers, newest first; the 10 oldest drop off.
        self.assertEqual([r["msisdn"] for r in rows],
                         [f"234800000{i:04d}" for i in range(59, 9, -1)])
        self.assertTrue(rows[0]["last"].startswith((base + timedelta(minutes=59)).isoformat()[:16]))
        WaMessageLog.objects.filter(msisdn__gt="2348000000001").delete()
        with CaptureQueriesContext(connection) as one:
            self.post("inbox", token=self.admin)
        self.assertEqual(len(many), len(one))

    def test_audit_and_recon_look_up_actors_once(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from whatsapp.ops import record_audit

        actor = make_staff("auditor")

        def count(path):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.post(path, token=self.admin).status_code, 200)
            return len(ctx)

        record_audit("recon.vas_run", actor=actor)
        few = {path: count(path) for path in ("audit", "recon")}
        for _ in range(10):
            record_audit("recon.vas_run", actor=actor)
        self.assertEqual({path: count(path) for path in ("audit", "recon")}, few)
