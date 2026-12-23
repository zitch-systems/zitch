"""Tests for the /api/admin/ staff API: auth, RBAC, bootstrap shape, and every
write action (each must mutate real state AND append to the AuditLog)."""
import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.models import AccessToken, User
from cards.models import VirtualCard
from loans.models import Loan
from wallet.models import Transaction, Wallet
from whatsapp.models import (AuditLog, Broadcast, ConversationState, SystemSetting,
                             WhatsAppLink)


def make_staff(username, role=None, superuser=False):
    u = User.objects.create(username=username, email=f"{username}@zitch.test",
                            phone=f"081{abs(hash(username)) % 10 ** 8:08d}",
                            is_staff=True, is_superuser=superuser)
    if role:
        group, _ = Group.objects.get_or_create(name=role)
        u.groups.add(group)
    return u


def make_customer(username="ada", phone="08011112222", balance="0"):
    u = User.objects.create(username=username, email=f"{username}@x.test", phone=phone,
                            email_verified=True, phone_verified=True)
    Wallet.objects.create(user=u, balance=Decimal(balance))
    return u


class AdminApiTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin = make_staff("amara", superuser=True)
        self.admin_token = AccessToken.issue(self.admin, scope=AccessToken.ADMIN).key
        self.finance = make_staff("dapo", role="finance")
        self.finance_token = AccessToken.issue(self.finance, scope=AccessToken.ADMIN).key
        self.support = make_staff("funmi", role="support")
        self.support_token = AccessToken.issue(self.support, scope=AccessToken.ADMIN).key
        self.readonly = make_staff("ada_ro")  # staff, no group -> read_only
        self.readonly_token = AccessToken.issue(self.readonly, scope=AccessToken.ADMIN).key
        self.customer = make_customer()

    def post(self, path, token, body=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        res = self.client.post(f"/api/admin/{path}", data=json.dumps(body or {}),
                               content_type="application/json", **headers)
        return res, (res.json() if res["Content-Type"].startswith("application/json") else {})

    def get(self, path, token):
        res = self.client.get(f"/api/admin/{path}", HTTP_AUTHORIZATION=f"Bearer {token}")
        return res, res.json()

    # ---- auth ----------------------------------------------------------- #
    def test_login_is_csrf_exempt(self):
        """The portal is a cookie-less bearer-token API: login must work without
        a CSRF cookie. (The default test client masks this — enforce checks.)"""
        self.admin.set_password("pw12345"); self.admin.save()
        strict = Client(enforce_csrf_checks=True)
        res = strict.post("/api/admin/login", data=json.dumps(
            {"username": "amara", "password": "pw12345"}), content_type="application/json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["token"])

    def test_login_staff_only(self):
        self.admin.set_password("pw12345"); self.admin.save()
        res = self.client.post("/api/admin/login", data=json.dumps(
            {"username": "amara", "password": "pw12345"}), content_type="application/json")
        body = res.json()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["role"], "super_admin")
        self.assertTrue(body["token"])

        self.customer.set_password("pw12345"); self.customer.save()
        res = self.client.post("/api/admin/login", data=json.dumps(
            {"username": "ada", "password": "pw12345"}), content_type="application/json")
        self.assertEqual(res.status_code, 401)
        self.assertNotIn("token", res.json())
        self.assertTrue(AuditLog.objects.filter(action="admin.login_denied").exists())

    @override_settings(RATELIMIT_ENABLE=True)
    def test_a_customers_right_password_looks_exactly_like_a_wrong_one(self):
        """Otherwise this form tells anyone whether they have guessed a customer's
        password, on a budget separate from the customer sign-in lockout."""
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        self.customer.set_password("pw12345"); self.customer.save()

        def login(password):
            res = self.client.post("/api/admin/login", data=json.dumps(
                {"username": "ada@x.test", "password": password}), content_type="application/json")
            return res.status_code, res.json()

        self.assertEqual(login("pw12345"), login("not-it"))
        # It also counts toward the lockout, as a wrong password does.
        for _ in range(5):
            login("pw12345")
        self.assertEqual(login("pw12345")[0], 429)

    def test_operator_json_boundary_rejects_wrong_type_and_oversize(self):
        self.admin.set_password("pw12345"); self.admin.save()
        wrong_type = self.client.post(
            "/api/admin/login", data='{"username":"amara","password":"pw12345"}',
            content_type="text/plain")
        self.assertEqual(wrong_type.status_code, 415)

        oversized = self.client.post(
            "/api/admin/login", data=json.dumps({"padding": "x" * (64 * 1024)}),
            content_type="application/json")
        self.assertEqual(oversized.status_code, 413)

        protected = self.client.post(
            "/api/admin/logout", data='{}', content_type="text/plain",
            HTTP_AUTHORIZATION=f"Bearer {self.admin_token}")
        self.assertEqual(protected.status_code, 415)

    def test_me_and_bootstrap_require_token(self):
        res = self.client.get("/api/admin/me")
        self.assertEqual(res.status_code, 401)
        res, body = self.get("me", self.support_token)
        self.assertEqual(body["role"], "support")
        self.assertIn("wa", body["can"])
        self.assertNotIn("money", body["can"])

    def test_bootstrap_shape(self):
        VirtualCard.objects.create(user=self.customer, last4="4821", expiry="12/27")
        res, body = self.get("bootstrap", self.readonly_token)  # read_only can read
        self.assertEqual(res.status_code, 200)
        for key in ("users", "txns", "convos", "broadcasts", "audit", "rates", "float",
                    "providers", "volume_14d", "loans", "savings", "cards", "kycq",
                    "team", "perms", "settings", "kpis"):
            self.assertIn(key, body)
        self.assertIn("wa_optin", body["kpis"])
        self.assertIn("matured_due", body["kpis"])
        card = body["cards"][0]
        self.assertEqual(card["cid"], VirtualCard.objects.first().id)
        self.assertEqual(card["cur"], "NGN")
        rate = body["rates"][0]
        for key in ("provider", "customer", "settle", "margin"):
            self.assertIn(key, rate)
        cny = [r for r in body["rates"] if r["pair"] == "NGN/CNY"][0]
        self.assertFalse(cny["settle"])

    # ---- RBAC ------------------------------------------------------------ #
    def test_rbac_matrix_enforced(self):
        # support can't touch money/users/settings
        for path, body in (("txn/flag", {"ref": "x"}), ("users/status", {"uid": 1}),
                           ("settings/update", {"key": "ai_enabled_global", "value": "false"}),
                           ("fx/margin", {"bps": 50}), ("ops/recon", {})):
            res, _ = self.post(path, self.support_token, body)
            self.assertEqual(res.status_code, 403, path)
        # finance can't touch wa/broadcast/settings
        for path, body in (("wa/handover", {"msisdn": "234", "mode": "human"}),
                           ("wa/reply", {"msisdn": "234", "text": "hi"}),
                           ("wa/broadcast", {"template_name": "t"}),
                           ("settings/update", {"key": "ai_enabled_global", "value": "false"})):
            res, _ = self.post(path, self.finance_token, body)
            self.assertEqual(res.status_code, 403, path)
        # read_only can't write at all
        res, _ = self.post("kyc/review", self.readonly_token, {"uid": self.customer.id, "type": "bvn"})
        self.assertEqual(res.status_code, 403)

    # ---- write actions ---------------------------------------------------- #
    def test_user_status_freeze_unfreeze(self):
        res, body = self.post("users/status", self.finance_token,
                              {"uid": self.customer.id, "status": "frozen"})
        self.assertEqual(res.status_code, 200)
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.is_active)
        self.assertTrue(AuditLog.objects.filter(action="user.freeze").exists())
        res, _ = self.post("users/status", self.finance_token,
                           {"uid": self.customer.id, "status": "active"})
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.is_active)

    def test_freezing_a_customer_ends_their_refresh_tokens_too(self):
        # Left live, a stolen refresh token minted a new session after the unfreeze.
        from accounts.models import RefreshToken

        RefreshToken.issue(self.customer, device_id="stolen-device")
        self.post("users/status", self.finance_token,
                  {"uid": self.customer.id, "status": "frozen"})
        self.post("users/status", self.finance_token,
                  {"uid": self.customer.id, "status": "active"})
        self.assertFalse(RefreshToken.objects.filter(
            user=self.customer, revoked_at__isnull=True).exists())

    def test_user_pin_unlock(self):
        self.customer.pin_failed_attempts = 3
        self.customer.pin_locked_until = timezone.now() + timedelta(minutes=20)
        self.customer.save()
        res, body = self.post("users/pin_unlock", self.finance_token, {"uid": self.customer.id})
        self.assertEqual(res.status_code, 200)
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.pin_locked_until)
        self.assertEqual(self.customer.pin_failed_attempts, 0)
        self.assertTrue(AuditLog.objects.filter(action="user.pin_unlock").exists())

    def test_user_pin_unlock_clears_the_escalation_strikes(self):
        """The lockout escalates (one hour, then a day). An unlock that clears
        only the deadline leaves the customer one wrong-PIN run from the 24-hour
        tier — the next lock harsher than the one support just forgave. The
        strike count survives in the audit trail instead."""
        self.customer.pin_lockout_strikes = 2
        self.customer.pin_locked_until = timezone.now() + timedelta(hours=20)
        self.customer.save()
        res, _ = self.post("users/pin_unlock", self.finance_token, {"uid": self.customer.id})
        self.assertEqual(res.status_code, 200)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.pin_lockout_strikes, 0)
        self.assertFalse(self.customer.pin_lock_is_escalated)
        entry = AuditLog.objects.filter(action="user.pin_unlock").latest("id")
        self.assertEqual((entry.before or {}).get("strikes"), 2)

    def test_manual_review_cannot_grant_identity_or_liveness_proof(self):
        self.customer.set_bvn("12345678901")
        self.customer.set_nin("98765432109")
        self.customer.save()
        original = (self.customer.bvn_hash, self.customer.nin_hash, self.customer.tier)
        for token in (self.finance_token, self.admin_token):
            for kind in ("bvn", "nin", "face"):
                with self.subTest(role=token == self.admin_token, kind=kind):
                    res, body = self.post("kyc/review", token,
                        {"uid": self.customer.id, "decision": "approve", "type": kind})
                    self.assertEqual(res.status_code, 409)
                    self.assertEqual(body["code"], "verification_required")
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.bvn_verified)
        self.assertFalse(self.customer.nin_verified)
        self.assertFalse(self.customer.face_verified)
        self.assertEqual((self.customer.bvn_hash, self.customer.nin_hash, self.customer.tier), original)
        self.assertEqual(AuditLog.objects.filter(action="kyc.approval_blocked").count(), 6)
        self.assertFalse(AuditLog.objects.filter(action="kyc.approve").exists())

    def test_invalid_kyc_decision_cannot_clear_a_submission(self):
        self.customer.set_bvn("12345678901")
        self.customer.save()
        original = self.customer.bvn_hash
        for decision in (None, "", "typo", False, []):
            with self.subTest(decision=decision):
                res, _ = self.post("kyc/review", self.finance_token,
                    {"uid": self.customer.id, "decision": decision, "type": "bvn"})
                self.assertEqual(res.status_code, 400)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.bvn_hash, original)
        self.assertFalse(AuditLog.objects.filter(action="kyc.reject").exists())

    def test_txn_flag_and_unflag(self):
        t = Transaction.objects.create(user=self.customer, amount=Decimal("100"),
                                       direction=Transaction.OUT, service="Airtime",
                                       transaction_status=Transaction.SUCCESS, reference="ZTC-T1")
        res, _ = self.post("txn/flag", self.finance_token, {"ref": "ZTC-T1", "flagged": True})
        self.assertEqual(res.status_code, 200)
        t.refresh_from_db()
        self.assertTrue(t.meta.get("flagged"))
        res, _ = self.post("txn/flag", self.finance_token, {"ref": "ZTC-T1", "flagged": False})
        t.refresh_from_db()
        self.assertFalse(t.meta.get("flagged"))

    def test_txn_requery_only_provider_pending(self):
        t = Transaction.objects.create(user=self.customer, amount=Decimal("100"),
                                       direction=Transaction.OUT, service="Airtime",
                                       transaction_status=Transaction.SUCCESS, reference="ZTC-T2")
        res, _ = self.post("txn/requery", self.finance_token, {"ref": "ZTC-T2"})
        self.assertEqual(res.status_code, 409)  # settled rows can't be requeried
        res, _ = self.post("txn/requery", self.finance_token, {"ref": "nope"})
        self.assertEqual(res.status_code, 404)

    def test_fx_margin_and_corridor(self):
        res, body = self.post("fx/margin", self.finance_token, {"bps": 85})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(SystemSetting.get("fx_margin_bps", ""), "85")
        res, _ = self.post("fx/margin", self.finance_token, {"bps": 5000})
        self.assertEqual(res.status_code, 400)

        res, body = self.post("fx/corridor", self.finance_token,
                              {"currency": "USD", "enabled": False})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(SystemSetting.get("fx_corridor_usd_enabled", ""), "false")
        # CNY can never be enabled from the portal
        res, _ = self.post("fx/corridor", self.finance_token, {"currency": "CNY", "enabled": True})
        self.assertEqual(res.status_code, 400)
        # and the bootstrap reflects the paused corridor
        _, boot = self.get("bootstrap", self.finance_token)
        usd = [r for r in boot["rates"] if r["pair"] == "NGN/USD"][0]
        self.assertFalse(usd["settle"])

    def test_card_freeze_accepts_prefixed_id(self):
        card = VirtualCard.objects.create(user=self.customer, last4="9034", expiry="11/27")
        res, _ = self.post("cards/freeze", self.finance_token,
                           {"card_id": f"cd_{card.id}", "status": "frozen"})
        self.assertEqual(res.status_code, 200)
        card.refresh_from_db()
        self.assertEqual(card.status, VirtualCard.FROZEN)

    def test_card_freeze_fails_closed_when_issuer_rejects(self):
        # The freeze must reach the ISSUER; if it fails there, the DB row must
        # not flip (a "frozen" row over a live card is a fraud gap).
        from unittest.mock import patch

        card = VirtualCard.objects.create(user=self.customer, card_token="ct_9",
                                          last4="9035", expiry="11/27")
        with patch("utility.providers.card_set_status",
                   return_value={"success": False, "message": "issuer down"}):
            res, _ = self.post("cards/freeze", self.finance_token,
                               {"card_id": card.id, "status": "frozen"})
        self.assertEqual(res.status_code, 502)
        card.refresh_from_db()
        self.assertEqual(card.status, VirtualCard.ACTIVE)
        with patch("utility.providers.card_set_status", return_value={"success": True}) as m:
            res, _ = self.post("cards/freeze", self.finance_token,
                               {"card_id": card.id, "status": "frozen"})
        self.assertEqual(res.status_code, 200)
        from cards.views import _provider_for_card
        m.assert_called_once_with("ct_9", active=False,
                                  provider=_provider_for_card(card),
                                  masked_pan=card.masked)

    def test_card_freeze_goes_to_the_backend_that_issued_the_card(self):
        # The call used to be routed by today's deployment-wide provider. After
        # that setting changes, a fraud freeze went to a backend that never
        # issued the card.
        from unittest.mock import patch

        from cards.models import CardIssuance

        card = VirtualCard.objects.create(user=self.customer, card_token="0155500011",
                                          last4="9036", expiry="11/27")
        CardIssuance.objects.create(user=self.customer, card=card, provider="wema",
                                    state=CardIssuance.SUCCEEDED,
                                    idempotency_key_hash="a" * 64,
                                    reference="ZCARD-AUDIT-1")
        with patch("cards.views.card_provider", return_value="issuer"), \
                patch("utility.providers.card_set_status",
                      return_value={"success": True}) as m:
            res, _ = self.post("cards/freeze", self.finance_token,
                               {"card_id": card.id, "status": "frozen"})
        self.assertEqual(res.status_code, 200)
        m.assert_called_once_with("0155500011", active=False, provider="wema",
                                  masked_pan=card.masked)

    def test_card_freeze_with_an_unknown_issuer_outcome_changes_nothing_here(self):
        from unittest.mock import patch

        card = VirtualCard.objects.create(user=self.customer, card_token="ct_10",
                                          last4="9037", expiry="11/27")
        for outcome in ({"success": False, "pending": True}, None):
            with patch("utility.providers.card_set_status", return_value=outcome):
                res, body = self.post("cards/freeze", self.finance_token,
                                      {"card_id": card.id, "status": "frozen"})
            self.assertEqual(res.status_code, 409)
            self.assertEqual(body["code"], "card_status_pending")
        with patch("utility.providers.card_set_status", side_effect=RuntimeError("timeout")):
            res, _ = self.post("cards/freeze", self.finance_token,
                               {"card_id": card.id, "status": "frozen"})
        self.assertEqual(res.status_code, 409)
        card.refresh_from_db()
        self.assertEqual(card.status, VirtualCard.ACTIVE)

    def test_kyc_reject_clears_unverified_submission(self):
        self.customer.set_bvn("12345678901")
        self.customer.save(update_fields=["bvn_hash", "bvn_last4"])
        res, _ = self.post("kyc/review", self.finance_token,
                           {"uid": self.customer.id, "decision": "reject", "type": "bvn"})
        self.assertEqual(res.status_code, 200)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.bvn_hash, "")
        self.assertEqual(self.customer.bvn_last4, "")
        self.assertFalse(self.customer.bvn_verified)
        self.assertTrue(AuditLog.objects.filter(action="kyc.reject").exists())
        # Rejecting a VERIFIED identity never revokes it.
        self.customer.set_nin("98765432109")
        self.customer.nin_verified = True
        self.customer.save()
        self.post("kyc/review", self.finance_token,
                  {"uid": self.customer.id, "decision": "reject", "type": "nin"})
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.nin_verified)
        self.assertNotEqual(self.customer.nin_hash, "")

    def test_super_admin_group_grants_full_role(self):
        # The `super_admin` GROUP must resolve like a superuser here, exactly as
        # it does on /api/ops/ (portal.roles) — one role matrix, two mounts.
        boss = make_staff("bosede", role="super_admin")
        token = AccessToken.issue(boss, scope=AccessToken.ADMIN).key
        res, body = self.get("me", token)
        self.assertEqual(body["role"], "super_admin")
        res, _ = self.post("settings/update", token,
                           {"key": "ai_enabled_global", "value": "false"})
        self.assertEqual(res.status_code, 200)

    def test_loan_remind_requires_wa_link(self):
        loan = Loan.objects.create(user=self.customer, principal=Decimal("50000"),
                                   interest=Decimal("2250"), tenure_days=30,
                                   reference="LN-1", due_date=timezone.now() + timedelta(days=30))
        res, _ = self.post("loans/remind", self.finance_token, {"ref": "LN-1"})
        self.assertEqual(res.status_code, 409)  # no linked WhatsApp
        WhatsAppLink.objects.create(user=self.customer, wa_msisdn="2348011112222",
                                    status=WhatsAppLink.ACTIVE)
        res, body = self.post("loans/remind", self.finance_token, {"ref": "LN-1"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(action="loan.reminder").exists())

    def test_loan_remind_states_the_lagos_due_date(self):
        from datetime import datetime, timezone as dt_timezone
        from unittest.mock import patch
        # 00:30 Lagos on 15 Jan is 23:30 UTC on 14 Jan.
        due = datetime(2027, 1, 14, 23, 30, tzinfo=dt_timezone.utc)
        Loan.objects.create(user=self.customer, principal=Decimal("50000"),
                            interest=Decimal("2250"), tenure_days=30,
                            reference="LN-TZ", due_date=due)
        WhatsAppLink.objects.create(user=self.customer, wa_msisdn="2348011112223",
                                    status=WhatsAppLink.ACTIVE)
        with patch("whatsapp.router.reply", return_value={"success": True}) as send:
            res, _ = self.post("loans/remind", self.finance_token, {"ref": "LN-TZ"})
        self.assertEqual(res.status_code, 200)
        self.assertIn("due Jan 15", send.call_args.args[1])

    def test_loan_remind_reports_a_send_whatsapp_refused(self):
        from unittest.mock import patch
        Loan.objects.create(user=self.customer, principal=Decimal("50000"),
                            interest=Decimal("2250"), tenure_days=30,
                            reference="LN-W", due_date=timezone.now() + timedelta(days=3))
        WhatsAppLink.objects.create(user=self.customer, wa_msisdn="2348011112224",
                                    status=WhatsAppLink.ACTIVE)
        with patch("whatsapp.router.reply",
                   return_value={"success": False, "message": "Outside the 24-hour window"}):
            res, body = self.post("loans/remind", self.finance_token, {"ref": "LN-W"})
        self.assertEqual(res.status_code, 502)
        self.assertEqual(body.get("code"), "reminder_not_sent")
        self.assertFalse(AuditLog.objects.filter(action="loan.reminder", target="LN-W").exists())
        Loan.objects.filter(reference="LN-W").update(status=Loan.REPAID)
        res, _ = self.post("loans/remind", self.finance_token, {"ref": "LN-W"})
        self.assertEqual(res.status_code, 409)

    def test_run_maturities_and_recon(self):
        res, body = self.post("ops/maturities", self.finance_token)
        self.assertEqual(res.status_code, 200)
        self.assertIn("paid_out", body)
        res, body = self.post("ops/recon", self.finance_token)
        self.assertEqual(res.status_code, 200)
        self.assertIn("settled", body)
        # recon.vas_run, not recon.vtu_run: run_recon was renamed with the rail when
        # the retired provider came out, and this assertion was left behind naming an
        # audit action nothing writes any more — so it could only ever be false.
        self.assertTrue(AuditLog.objects.filter(action="recon.vas_run").exists())

    def test_wa_conversation_actions(self):
        msisdn = "2348011112222"
        res, _ = self.post("wa/handover", self.support_token, {"msisdn": msisdn, "mode": "human"})
        self.assertEqual(res.status_code, 200)
        cs = ConversationState.objects.get(msisdn=msisdn)
        self.assertEqual(cs.status, ConversationState.HUMAN)
        self.assertFalse(cs.ai_enabled)

        res, _ = self.post("wa/conv_ai", self.support_token, {"msisdn": msisdn, "enabled": True})
        cs.refresh_from_db()
        self.assertTrue(cs.ai_enabled)

        res, _ = self.post("wa/reply", self.support_token, {"msisdn": msisdn, "text": "Hello!"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(action="conversation.agent_reply").exists())

        res, _ = self.post("wa/handover", self.support_token, {"msisdn": msisdn, "mode": "bot"})
        cs.refresh_from_db()
        self.assertEqual(cs.status, ConversationState.BOT)

    def test_wa_broadcast_marketing_respects_optin(self):
        WhatsAppLink.objects.create(user=self.customer, wa_msisdn="2348011112222",
                                    status=WhatsAppLink.ACTIVE, marketing_opt_in=False)
        opted = make_customer("bisi", phone="08033334444")
        WhatsAppLink.objects.create(user=opted, wa_msisdn="2348033334444",
                                    status=WhatsAppLink.ACTIVE, marketing_opt_in=True)
        res, body = self.post("wa/broadcast", self.support_token,
                              {"template_name": "promo", "category": "marketing"})
        self.assertEqual(res.status_code, 202)
        decided, result = self.post(
            "approvals/decide", self.admin_token,
            {"id": body["approval_id"], "approve": True},
        )
        self.assertEqual(decided.status_code, 200)
        from whatsapp.jobs import process_outbound_batch
        process_outbound_batch()
        row = Broadcast.objects.get(pk=result["result"]["broadcast_id"])
        self.assertEqual(row.count_queued, 1)  # only the opted-in user
        self.assertEqual(row.template_name, "promo")
        self.assertEqual(Broadcast.objects.count(), 1)

    def test_setting_update_super_admin_only(self):
        res, body = self.post("settings/update", self.admin_token,
                              {"key": "ai_enabled_global", "value": "false"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(SystemSetting.get("ai_enabled_global", ""), "false")
        res, _ = self.post("settings/update", self.admin_token,
                           {"key": "not_a_setting", "value": "x"})
        self.assertEqual(res.status_code, 400)


class BootstrapReadsOnlyWhatItShowsTests(TestCase):
    def test_no_table_is_read_from_end_to_end(self):
        """It loaded every customer, wallet and WhatsApp link to name a few
        hundred rows: 116 MB for one call at 40,000 customers, by any operator."""
        import re

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        customer = User.objects.create_user(username="08088880091", phone="08088880091",
                                            first_name="Ada", last_name="Eze")
        WhatsAppLink.objects.create(user=customer, wa_msisdn="2348088880091", status=WhatsAppLink.ACTIVE)
        ConversationState.objects.create(msisdn="2348088880091")
        viewer = User.objects.create_user(username="viewer", password="x" * 16, is_staff=True)
        token = AccessToken.issue(viewer, scope=AccessToken.ADMIN).key
        with CaptureQueriesContext(connection) as captured:
            res = self.client.get("/api/admin/bootstrap", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(res.status_code, 200)
        whole = {re.search(r'FROM "(\w+)"', q["sql"]).group(1) for q in captured
                 if q["sql"].startswith("SELECT") and " WHERE " not in q["sql"] and " LIMIT " not in q["sql"]
                 and not re.match(r"SELECT \(*(CAST\()?(COUNT|SUM)\(", q["sql"])}
        self.assertEqual(whole, set())
        # The rows still carry the customer's name.
        self.assertEqual([c["user"] for c in res.json()["convos"]], ["Ada Eze"])


class AdminApiFeatureTests(TestCase):
    """The deeper-read + manual-credit endpoints: customer 360, server-side
    search, broadcast delivery detail, webhook/recon history, wallet credit."""

    def setUp(self):
        self.client = Client()
        self.finance = make_staff("dapo2", role="finance")
        self.finance_token = AccessToken.issue(self.finance, scope=AccessToken.ADMIN).key
        self.support = make_staff("funmi2", role="support")
        self.support_token = AccessToken.issue(self.support, scope=AccessToken.ADMIN).key
        self.support_checker = make_staff("funmi3", role="support")
        self.support_checker_token = AccessToken.issue(
            self.support_checker, scope=AccessToken.ADMIN,
        ).key
        self.readonly = make_staff("ro2")
        self.readonly_token = AccessToken.issue(self.readonly, scope=AccessToken.ADMIN).key
        self.customer = make_customer("zara", phone="08055556666", balance="1000")

    def post(self, path, token, body=None):
        res = self.client.post(f"/api/admin/{path}", data=json.dumps(body or {}),
                               content_type="application/json",
                               HTTP_AUTHORIZATION=f"Bearer {token}")
        return res, res.json()

    def get(self, path, token):
        res = self.client.get(f"/api/admin/{path}", HTTP_AUTHORIZATION=f"Bearer {token}")
        return res, res.json()

    def test_user_detail_360(self):
        Transaction.objects.create(user=self.customer, amount=Decimal("250"),
                                   direction=Transaction.OUT, service="Airtime — MTN",
                                   transaction_status=Transaction.SUCCESS, reference="ZTC-D1")
        Loan.objects.create(user=self.customer, principal=Decimal("20000"), interest=Decimal("900"),
                            tenure_days=30, reference="LN-D1",
                            due_date=timezone.now() + timedelta(days=30))
        VirtualCard.objects.create(user=self.customer, last4="1177", expiry="01/28")
        res, body = self.post("users/detail", self.readonly_token, {"uid": self.customer.id})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["user"]["uid"], self.customer.id)
        self.assertEqual(len(body["txns"]), 1)
        self.assertEqual(body["loans"][0]["ref"], "LN-D1")
        self.assertEqual(len(body["cards"]), 1)
        self.assertIn("pin_locked", body)
        res, _ = self.post("users/detail", self.readonly_token, {"uid": 999999})
        self.assertEqual(res.status_code, 404)

    def test_user_search(self):
        res, body = self.post("users/search", self.readonly_token, {"q": "zara"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(body["rows"]), 1)
        self.assertEqual(body["rows"][0]["uid"], self.customer.id)
        res, body = self.post("users/search", self.readonly_token, {"q": "no-such-user-xyz"})
        self.assertEqual(body["rows"], [])

    def test_txn_search_filters(self):
        Transaction.objects.create(user=self.customer, amount=Decimal("250"),
                                   direction=Transaction.OUT, service="Airtime — MTN",
                                   transaction_status=Transaction.SUCCESS, reference="ZTC-S1")
        Transaction.objects.create(user=self.customer, amount=Decimal("900"),
                                   direction=Transaction.OUT, service="Transfer — GTB",
                                   transaction_status=Transaction.FAILED, reference="ZTC-S2")
        res, body = self.post("txn/search", self.readonly_token, {"type": "airtime"})
        self.assertEqual([r["id"] for r in body["rows"]], ["ZTC-S1"])
        res, body = self.post("txn/search", self.readonly_token, {"status": "failed"})
        self.assertEqual([r["id"] for r in body["rows"]], ["ZTC-S2"])
        res, body = self.post("txn/search", self.readonly_token, {"q": "zara"})
        self.assertEqual(len(body["rows"]), 2)

    def test_audit_search(self):
        from .auth import audit as audit_helper

        class Req:  # minimal shim for the audit() helper signature
            staff = self.finance
        audit_helper(Req, "test.alpha_action", target="u_777")
        audit_helper(Req, "test.beta_action", target="u_888")
        res, body = self.post("audit/search", self.readonly_token, {"q": "alpha"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(all("alpha" in r["action"] for r in body["rows"]))
        self.assertGreaterEqual(len(body["rows"]), 1)

    def test_broadcast_detail(self):
        WhatsAppLink.objects.create(user=self.customer, wa_msisdn="2348055556666",
                                    status=WhatsAppLink.ACTIVE, marketing_opt_in=True)
        _, requested = self.post("wa/broadcast", self.support_token,
                                 {"template_name": "detail_test", "category": "utility"})
        _, decided = self.post("approvals/decide", self.support_checker_token,
                               {"id": requested["approval_id"], "approve": True})
        from whatsapp.jobs import process_outbound_batch
        process_outbound_batch()
        bid = f"bc_{decided['result']['broadcast_id']}"  # bc_<pk> form on purpose
        res, body = self.post("wa/broadcast_detail", self.readonly_token, {"id": bid})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["broadcast"]["template"], "detail_test")
        self.assertEqual(len(body["recipients"]), 1)
        self.assertEqual(body["recipients"][0]["msisdn"], "2348055556666")
        res, _ = self.post("wa/broadcast_detail", self.readonly_token, {"id": "bc_999999"})
        self.assertEqual(res.status_code, 404)

    def test_bootstrap_webhooks_and_recons_live(self):
        from whatsapp.models import WebhookEvent

        WebhookEvent.objects.create(source="mono", reference="MONO|X1", verified=True,
                                    action="mono.events")
        WebhookEvent.objects.create(source="wema.transaction", reference="W-2", verified=False,
                                    outcome=WebhookEvent.REJECTED_TOKEN, http_status=401)
        self.post("ops/recon", self.finance_token, {})
        res, body = self.get("bootstrap", self.readonly_token)
        self.assertTrue(any(w["ref"] == "MONO|X1" and w["src"] == "Mono" and w["sig"] == "verified"
                            for w in body["webhooks"]))
        refused = next(w for w in body["webhooks"] if w["ref"] == "W-2")
        self.assertEqual((refused["sig"], refused["code"]), ("rejected_token", 401))
        # The console labels a recon row by its cron, and _RECON_RUNS points every
        # surviving VAS action at zitch-reconcile-wema. zitch-reconcile-vtu ran a
        # command that no longer exists.
        self.assertTrue(any(r["run"] == "zitch-reconcile-wema" for r in body["recons"]))

    def test_wallet_credit_happy_path_and_audit(self):
        res, body = self.post("wallet/credit", self.finance_token,
                              {"uid": self.customer.id, "amount": "500",
                               "reason": "Goodwill: failed airtime ZTC-S1",
                               "idempotency_key": "mc-1"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["balance"], 1500.0)
        w = Wallet.objects.get(user=self.customer)
        self.assertEqual(w.balance, Decimal("1500"))
        t = Transaction.objects.get(reference=body["reference"])
        self.assertEqual(t.direction, Transaction.IN)
        self.assertEqual(t.meta["reason"], "Goodwill: failed airtime ZTC-S1")
        self.assertTrue(AuditLog.objects.filter(action="wallet.manual_credit").exists())

    def test_wallet_credit_idempotent_replay(self):
        body1 = self.post("wallet/credit", self.finance_token,
                          {"uid": self.customer.id, "amount": "500",
                           "reason": "Goodwill credit", "idempotency_key": "mc-dup"})[1]
        res, body2 = self.post("wallet/credit", self.finance_token,
                               {"uid": self.customer.id, "amount": "500",
                                "reason": "Goodwill credit", "idempotency_key": "mc-dup"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body2.get("duplicate"))
        self.assertEqual(body2["reference"], body1["reference"])
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, Decimal("1500"))  # once

    def test_wallet_credit_without_key_dedups_double_submit(self):
        # No client idempotency_key -> a server-side fallback key still dedups a
        # double-submit (the unique constraint skips blank keys, so without the
        # fallback an empty key would credit twice).
        body = {"uid": self.customer.id, "amount": "500", "reason": "Goodwill no-key"}
        self.post("wallet/credit", self.finance_token, body)
        self.post("wallet/credit", self.finance_token, body)
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, Decimal("1500"))  # 1000 + 500 once

    def test_wallet_credit_double_submit_across_a_bucket_boundary_credits_once(self):
        # The fallback key is time-bucketed; two submits a moment apart either
        # side of a boundary used to get different keys and both credit (CI).
        from unittest.mock import patch as _patch

        body = {"uid": self.customer.id, "amount": "500", "reason": "Goodwill boundary"}
        with _patch("time.time", return_value=29.9):
            self.post("wallet/credit", self.finance_token, body)
        with _patch("time.time", return_value=30.1):
            self.post("wallet/credit", self.finance_token, body)
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, Decimal("1500"))

    def test_wallet_credit_rejects_staff_target(self):
        # Operators can't credit a staff account (incl. their own): _get_user is
        # scoped to customers, so a staff uid is "not found".
        res, _ = self.post("wallet/credit", self.finance_token,
                           {"uid": self.finance.id, "amount": "500", "reason": "self credit attempt"})
        self.assertEqual(res.status_code, 404)
        self.assertEqual(Wallet.objects.filter(user=self.finance).count(), 0)  # nothing credited

    def test_wallet_credit_validation_and_rbac(self):
        res, _ = self.post("wallet/credit", self.finance_token,
                           {"uid": self.customer.id, "amount": "-5", "reason": "valid reason"})
        self.assertEqual(res.status_code, 400)
        res, _ = self.post("wallet/credit", self.finance_token,
                           {"uid": self.customer.id, "amount": "100", "reason": "x"})
        self.assertEqual(res.status_code, 400)  # reason too short
        res, _ = self.post("wallet/credit", self.support_token,
                           {"uid": self.customer.id, "amount": "100", "reason": "valid reason"})
        self.assertEqual(res.status_code, 403)  # support lacks money cap
        res, _ = self.post("wallet/credit", self.readonly_token,
                           {"uid": self.customer.id, "amount": "100", "reason": "valid reason"})
        self.assertEqual(res.status_code, 403)


class SeedOpsCommandTests(TestCase):
    """seed_ops provisions login-capable operators and refuses default-credential
    demo seeding in production."""

    def test_named_operator_can_log_in_with_role(self):
        from django.core.management import call_command
        call_command("seed_ops", username="zoe", role="finance", password="S3cret#pass")
        u = User.objects.get(username="zoe")
        self.assertTrue(u.is_staff and u.check_password("S3cret#pass"))
        self.assertTrue(u.groups.filter(name="finance").exists())
        # The operator can actually authenticate at the ops login endpoint.
        res = Client().post("/api/ops/login/",
                            data=json.dumps({"identifier": "zoe", "password": "S3cret#pass"}),
                            content_type="application/json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("role"), "finance")

    def test_demo_seed_blocked_in_production(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from django.test import override_settings
        with override_settings(DEBUG=False):
            with self.assertRaises(CommandError):
                call_command("seed_ops")
        self.assertFalse(User.objects.filter(username="amara").exists())

    def test_named_operator_requires_explicit_password(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command("seed_ops", username="zoe", role="finance")
        self.assertFalse(User.objects.filter(username="zoe").exists())

    def test_password_is_read_from_the_named_environment_variable(self):
        import os
        from unittest import mock

        from django.core.management import call_command

        with mock.patch.dict(os.environ, {"DJANGO_SUPERUSER_PASSWORD": "Env#bootstrap1"}):
            call_command("seed_ops", username="zoe", role="super_admin",
                         password_env="DJANGO_SUPERUSER_PASSWORD")
        user = User.objects.get(username="zoe")
        self.assertTrue(user.is_superuser and user.check_password("Env#bootstrap1"))

    def test_password_env_through_argv_never_carries_the_password(self):
        """The deploy script's exact argv: the variable NAME, not its value."""
        import os
        from unittest import mock

        from django.core.management import call_command

        argv = ["--username", "admin", "--role", "super_admin",
                "--password-env", "DJANGO_SUPERUSER_PASSWORD",
                "--email", "owner@zitch.ng", "--preserve-existing-password"]
        with mock.patch.dict(os.environ, {"DJANGO_SUPERUSER_PASSWORD": "Env#bootstrap1"}):
            call_command("seed_ops", *argv)
        self.assertNotIn("Env#bootstrap1", " ".join(argv))
        self.assertTrue(User.objects.get(username="admin").check_password("Env#bootstrap1"))

    def test_password_env_unset_or_empty_is_refused_without_creating(self):
        import os
        from unittest import mock

        from django.core.management import call_command
        from django.core.management.base import CommandError

        for env in ({}, {"OPS_BOOTSTRAP_PW": ""}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                if not env:
                    os.environ.pop("OPS_BOOTSTRAP_PW", None)  # restored by patch.dict
                with self.assertRaisesMessage(CommandError, "OPS_BOOTSTRAP_PW is unset or empty"):
                    call_command("seed_ops", username="zoe", role="finance",
                                 password_env="OPS_BOOTSTRAP_PW")
        self.assertFalse(User.objects.filter(username="zoe").exists())

    def test_password_and_password_env_are_exclusive(self):
        import os
        from unittest import mock

        from django.core.management import call_command
        from django.core.management.base import CommandError

        with mock.patch.dict(os.environ, {"OPS_BOOTSTRAP_PW": "Env#bootstrap1"}), \
                self.assertRaises(CommandError):
            call_command("seed_ops", username="zoe", role="finance",
                         password="Arg#pass1", password_env="OPS_BOOTSTRAP_PW")
        self.assertFalse(User.objects.filter(username="zoe").exists())

    def test_preserve_existing_password_applies_to_password_env(self):
        import os
        from unittest import mock

        from django.core.management import call_command

        call_command("seed_ops", username="zoe", role="super_admin", password="First#pass1")
        with mock.patch.dict(os.environ, {"DJANGO_SUPERUSER_PASSWORD": "Stale#bootstrap2"}):
            call_command("seed_ops", username="zoe", role="super_admin",
                         password_env="DJANGO_SUPERUSER_PASSWORD",
                         preserve_existing_password=True)
        self.assertTrue(User.objects.get(username="zoe").check_password("First#pass1"))

    def test_deploy_script_passes_the_bootstrap_password_by_name_only(self):
        from pathlib import Path

        predeploy = (Path(__file__).resolve().parents[1] / "predeploy.sh").read_text()
        self.assertIn("--password-env DJANGO_SUPERUSER_PASSWORD", predeploy)
        self.assertNotIn('--password "$DJANGO_SUPERUSER_PASSWORD"', predeploy)
        self.assertNotRegex(predeploy, r"--password\s+\"?\$")

    def test_role_update_removes_stale_superuser_and_group_privileges(self):
        from django.core.management import call_command

        call_command("seed_ops", username="zoe", role="super_admin", password="First#pass1")
        call_command("seed_ops", username="zoe", role="support", password="Second#pass2")
        user = User.objects.get(username="zoe")
        self.assertFalse(user.is_superuser)
        self.assertEqual(list(user.groups.values_list("name", flat=True)), ["support"])
        self.assertTrue(user.check_password("Second#pass2"))

    def test_bootstrap_can_preserve_an_existing_password(self):
        from django.core.management import call_command

        call_command("seed_ops", username="zoe", role="super_admin", password="First#pass1")
        call_command("seed_ops", username="zoe", role="super_admin", password="Stale#bootstrap2",
                     preserve_existing_password=True)
        user = User.objects.get(username="zoe")
        self.assertTrue(user.check_password("First#pass1"))
        self.assertFalse(user.check_password("Stale#bootstrap2"))

    def test_a_deploy_does_not_undo_what_an_owner_changed(self):
        """Every deploy runs this for the bootstrap operator. It switched the
        account back on and made it a super admin again, with its old password."""
        from django.core.management import call_command

        def deploy(**flags):
            call_command("seed_ops", username="zoe", role="super_admin", password="First#pass1", **flags)
            return User.objects.get(username="zoe")

        zoe = deploy(preserve_existing_password=True)          # the first one creates it
        self.assertTrue(zoe.is_active and zoe.is_staff and zoe.is_superuser)
        User.objects.filter(pk=zoe.pk).update(is_active=False, is_superuser=False)
        zoe = deploy(preserve_existing_password=True)
        self.assertEqual((zoe.is_active, zoe.is_superuser), (False, False))
        zoe = deploy()                                         # DJANGO_SUPERUSER_RESET_PASSWORD=true
        self.assertEqual((zoe.is_active, zoe.is_superuser), (True, True))

    def test_a_first_deploy_that_dies_halfway_is_finished_by_the_next(self):
        """An operator that exists is left as it is, so one created without its
        role or password would have stayed that way."""
        from unittest.mock import patch

        from django.core.management import call_command

        first = dict(username="zoe", role="super_admin", password="First#pass1",
                     preserve_existing_password=True)
        with patch.object(User, "set_password", side_effect=OSError("the database went away")):
            with self.assertRaises(OSError):
                call_command("seed_ops", **first)
        call_command("seed_ops", **first)
        zoe = User.objects.get(username="zoe")
        self.assertTrue(zoe.is_staff and zoe.is_superuser and zoe.check_password("First#pass1"))

    def test_operator_gets_no_fabricated_phone(self):
        """The operator's phone must stay NULL. It used to be derived from
        hash(username), which invented a plausible 080… number — and `phone` is
        unique, so colliding with a real customer raised IntegrityError inside
        the deploy script (set -o errexit), failing the deploy and leaving the previous
        release live."""
        from django.core.management import call_command

        call_command("seed_ops", username="zoe", role="super_admin", password="S3cret#pass")
        self.assertIsNone(User.objects.get(username="zoe").phone)

    def test_seeding_survives_a_customer_owning_every_plausible_number(self):
        """Two operators seeded back to back must not collide with each other or
        with an existing customer, however their usernames hash."""
        from django.core.management import call_command

        existing = User.objects.create(username="cust", phone="08012345678")
        call_command("seed_ops", username="zoe", role="finance", password="S3cret#pass")
        call_command("seed_ops", username="ken", role="support", password="S3cret#pass")
        self.assertEqual(User.objects.filter(phone__isnull=True).count(), 2)
        self.assertEqual(User.objects.get(pk=existing.pk).phone, "08012345678")

    def test_seeded_super_admin_can_sign_into_django_admin(self):
        """The whole point of the deploy-time bootstrap: /admin/ must accept the
        seeded account by username AND by the email it was seeded with."""
        from django.core.management import call_command

        call_command("seed_ops", username="admin", role="super_admin",
                     password="S3cret#pass", email="owner@zitch.ng")
        for identifier in ("admin", "owner@zitch.ng"):
            res = Client().post("/admin/login/",
                                {"username": identifier, "password": "S3cret#pass",
                                 "next": "/admin/"})
            self.assertEqual(res.status_code, 302, f"{identifier} should sign in")


class TokenScopeTests(TestCase):
    """The app/admin token split: a mobile (app-scoped) token can never reach a
    staff endpoint, and admin login issues an admin-scoped token."""

    def setUp(self):
        self.client = Client()
        self.staff = make_staff("scoped_admin", superuser=True)

    def post(self, path, token, body=None):
        return self.client.post(f"/api/admin/{path}", data=json.dumps(body or {}),
                                content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_app_scoped_token_rejected_on_staff_endpoint(self):
        # A staff user's *app* token (e.g. from the mobile app) must not open the
        # back office — the scope gate refuses it with 401 before any role check.
        app_tok = AccessToken.issue(self.staff).key  # default app scope
        res = self.client.get("/api/admin/bootstrap", HTTP_AUTHORIZATION=f"Bearer {app_tok}")
        self.assertEqual(res.status_code, 401)

    def test_admin_scoped_token_accepted(self):
        admin_tok = AccessToken.issue(self.staff, scope=AccessToken.ADMIN).key
        res = self.client.get("/api/admin/bootstrap", HTTP_AUTHORIZATION=f"Bearer {admin_tok}")
        self.assertEqual(res.status_code, 200)

    def test_admin_scoped_token_rejected_on_customer_endpoints(self):
        """The other half of the boundary. A console token is issued to a browser
        and is not bound to a device; on the app surface it acted as the staff
        member's own customer account with the device binding skipped."""
        admin_tok = AccessToken.issue(self.staff, scope=AccessToken.ADMIN).key
        def post(path, token):
            return self.client.post(path, data="{}", content_type="application/json",
                                    HTTP_AUTHORIZATION=f"Bearer {token}").status_code

        for path in ("/api/wallet_balance/", "/api/user-transaction-history/"):
            self.assertEqual(post(path, admin_tok), 401, path)
        self.assertEqual(post("/api/wallet_balance/", AccessToken.issue(self.staff).key), 200)

    def test_admin_login_issues_admin_scoped_token(self):
        self.staff.set_password("S3cret#pass"); self.staff.save()
        res = self.client.post("/api/admin/login",
                               data=json.dumps({"username": "scoped_admin", "password": "S3cret#pass"}),
                               content_type="application/json")
        self.assertEqual(res.status_code, 200)
        tok = AccessToken.objects.get(key=AccessToken._hash(res.json()["token"]))
        self.assertEqual(tok.scope, AccessToken.ADMIN)

    def test_admin_token_expires_on_short_ttl(self):
        from datetime import timedelta

        from django.test import override_settings
        from django.utils import timezone
        tok = AccessToken.issue(self.staff, scope=AccessToken.ADMIN)
        raw = tok.key
        # Age the token past the 2h admin TTL but well within the 24h app TTL.
        AccessToken.objects.filter(pk=tok.pk).update(created=timezone.now() - timedelta(hours=3))
        with override_settings(ADMIN_TOKEN_TTL_HOURS=2, TOKEN_TTL_HOURS=24):
            self.assertIsNone(AccessToken.resolve(raw, required_scope=AccessToken.ADMIN))

    def test_resolve_rejects_inactive_user(self):
        tok = AccessToken.issue(self.staff, scope=AccessToken.ADMIN).key
        self.staff.is_active = False
        self.staff.save(update_fields=["is_active"])
        self.assertIsNone(AccessToken.resolve(tok, required_scope=AccessToken.ADMIN))


@override_settings(RATELIMIT_ENABLE=True)
class AdminLoginLockoutTests(TestCase):
    """Per-account brute-force lockout + masked-PII audit on the admin login."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.client = Client()
        self.staff = make_staff("lockme", superuser=True)
        self.staff.set_password("S3cret#pass"); self.staff.save()

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def login(self, password):
        return self.client.post("/api/admin/login",
                                data=json.dumps({"username": "lockme", "password": password}),
                                content_type="application/json")

    def test_lockout_after_repeated_failures(self):
        from django.test import override_settings
        with override_settings(ADMIN_LOGIN_MAX_FAILS=5, ADMIN_LOGIN_LOCKOUT_SECONDS=900):
            for _ in range(5):
                self.assertEqual(self.login("wrong").status_code, 401)
            # 6th attempt is locked out (429) even though the account isn't
            # otherwise flagged — and even a NOW-correct password is refused.
            self.assertEqual(self.login("S3cret#pass").status_code, 429)
        self.assertTrue(AuditLog.objects.filter(action="admin.login_locked").exists())

    def test_failed_login_masks_identifier_in_audit(self):
        self.login("wrong")
        row = AuditLog.objects.filter(action="admin.login_failed").first()
        self.assertIsNotNone(row)
        # The raw identifier is never stored verbatim.
        self.assertNotEqual(row.target, "lockme")
        self.assertIn("***", row.target)


class SettingValidationTests(TestCase):
    """setting_update coerces + range-checks values by key type."""

    def setUp(self):
        self.client = Client()
        self.admin_token = AccessToken.issue(make_staff("cfg", superuser=True),
                                             scope=AccessToken.ADMIN).key

    def post(self, body):
        return self.client.post("/api/admin/settings/update",
                                data=json.dumps(body), content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {self.admin_token}")

    def test_bool_setting_normalised(self):
        res = self.post({"key": "ai_enabled_global", "value": "yes"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["value"], "true")

    def test_int_setting_out_of_range_rejected(self):
        self.assertEqual(self.post({"key": "fx_margin_bps", "value": "5000"}).status_code, 400)
        self.assertEqual(self.post({"key": "fx_margin_bps", "value": "notanumber"}).status_code, 400)

    def test_int_setting_in_range_accepted(self):
        res = self.post({"key": "fx_margin_bps", "value": "75"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["value"], "75")

    def test_unknown_key_rejected(self):
        self.assertEqual(self.post({"key": "arbitrary_key", "value": "x"}).status_code, 400)


class ManualCreditCapTests(TestCase):
    """The insider-risk guardrails on manual wallet credit."""

    def setUp(self):
        self.client = Client()
        self.finance = make_staff("cap_fin", role="finance")
        self.finance_token = AccessToken.issue(self.finance, scope=AccessToken.ADMIN).key
        self.customer = make_customer("capcust", phone="08055550000", balance="0")

    def credit(self, amount, reason="Goodwill manual credit", key=None):
        body = {"uid": self.customer.id, "amount": str(amount), "reason": reason}
        if key:
            body["idempotency_key"] = key
        return self.client.post("/api/admin/wallet/credit", data=json.dumps(body),
                                content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {self.finance_token}")

    def test_single_credit_ceiling(self):
        from django.test import override_settings
        with override_settings(ADMIN_MAX_MANUAL_CREDIT=500000):
            res = self.credit("600000", key="over-one")
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.json().get("code"), "credit_limit")

    def test_the_maker_daily_cap_is_charged_on_the_approved_path(self):
        """A credit routed through dual approval must consume the REQUESTER's cap.

        It previously consumed only the approver's: `_perform_manual_credit` is
        called with actor=approver there, and the cap reads audit rows by actor. So
        a maker could stay permanently under their own cap no matter how much they
        minted, as long as they could find approvers — exactly the unbounded
        approved path the cap's own docstring says must not exist.
        """
        from django.test import override_settings

        from common import approvals

        checker = make_staff("cap_chk", role="finance")
        checker_token = AccessToken.issue(checker, scope=AccessToken.ADMIN).key

        with override_settings(ADMIN_MAX_MANUAL_CREDIT=100000,
                               ADMIN_MANUAL_CREDIT_DAILY_CAP=450000,
                               OPS_REQUIRE_DUAL_APPROVAL=True):
            if not approvals.required_for("wallet.credit"):
                self.skipTest("dual approval not enabled in this configuration")
            # Maker requests 400k (over the 100k single ceiling -> held for approval).
            res = self.credit("400000", key="mk1")
            self.assertEqual(res.status_code, 202)   # held for approval, not performed
            approval_id = res.json()["approval_id"]
            decided = self.client.post(
                "/api/admin/approvals/decide",
                data=json.dumps({"id": approval_id, "approve": True}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {checker_token}")
            self.assertEqual(decided.status_code, 200)

            # The maker has now moved 400k of their 450k cap, so a further 100k (under
            # the single ceiling, so it goes direct) must be refused. Before the fix
            # this succeeded: the 400k was charged to the checker and the maker's own
            # tally still read zero.
            res2 = self.credit("100000", key="mk2")
            self.assertEqual(res2.status_code, 403)
            self.assertEqual(res2.json().get("code"), "credit_daily_cap")

    def test_an_approved_credit_locks_the_maker_as_well_as_the_approver(self):
        """The maker's cap is read on the approved path, so the maker's row has to
        be locked for that read. With only the approver's locked, two approvers
        acting on one maker's held credits at once each read the maker's total
        before the other's row existed, and both passed the maker's cap."""
        from decimal import Decimal
        from unittest.mock import patch

        from admin_api.views import _perform_manual_credit

        checker = make_staff("cap_lock_chk", role="finance")
        manager_cls = type(User.objects)
        real = manager_cls.select_for_update
        locked = []

        def spy(manager, *args, **kwargs):
            queryset = real(manager, *args, **kwargs)
            real_get = queryset.get

            def get(*get_args, **get_kwargs):
                locked.append(get_kwargs.get("pk"))
                return real_get(*get_args, **get_kwargs)

            queryset.get = get
            return queryset

        with patch.object(manager_cls, "select_for_update", spy):
            _perform_manual_credit(user=self.customer, amount=Decimal("1000"),
                                   reason="Goodwill manual credit", actor=checker,
                                   maker=self.finance, idempotency_key="lock-both")

        # Both staff rows, lowest pk first so two such credits cannot deadlock.
        self.assertEqual(locked[:2], sorted([self.finance.id, checker.id]))

    def test_daily_cap_across_credits(self):
        from django.test import override_settings
        with override_settings(ADMIN_MAX_MANUAL_CREDIT=500000,
                               ADMIN_MANUAL_CREDIT_DAILY_CAP=800000):
            self.assertEqual(self.credit("500000", key="d1").status_code, 200)
            # A second credit that would push the operator's rolling 24h past the
            # daily cap is refused, even though each is under the single ceiling.
            res = self.credit("400000", key="d2")
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.json().get("code"), "credit_daily_cap")


class NonStringJsonFieldTests(TestCase):
    """JSON bodies are typed. A number or object where a string was expected used to
    reach .strip() and answer an HTML 500; it must be a normal JSON 4xx instead."""

    def setUp(self):
        self.client = Client()
        self.admin = make_staff("amara", superuser=True)
        self.admin.set_password("pw12345")
        self.admin.save()
        self.token = AccessToken.issue(self.admin, scope=AccessToken.ADMIN).key
        self.customer = make_customer()

    def post(self, path, body, token=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        res = self.client.post(f"/api/admin/{path}", data=json.dumps(body),
                               content_type="application/json", **headers)
        self.assertTrue(res["Content-Type"].startswith("application/json"))
        return res

    def test_login_with_a_numeric_username(self):
        res = self.post("login", {"username": 123, "password": "x"})
        self.assertGreaterEqual(res.status_code, 400)
        self.assertLess(res.status_code, 500)

    def test_login_with_a_numeric_password(self):
        res = self.post("login", {"username": "amara", "password": 12345})
        self.assertGreaterEqual(res.status_code, 400)
        self.assertLess(res.status_code, 500)

    def test_login_still_falls_back_to_email(self):
        res = self.post("login", {"email": "amara@zitch.test", "password": "pw12345"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["token"])

    def test_user_status_with_a_numeric_status(self):
        res = self.post("users/status", {"uid": self.customer.id, "status": 1}, self.token)
        self.assertEqual(res.status_code, 400)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.is_active)

    def test_wallet_credit_with_a_numeric_reason(self):
        res = self.post("wallet/credit",
                        {"uid": self.customer.id, "amount": "100", "reason": 12345}, self.token)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, Decimal("0"))

    def test_txn_flag_with_a_numeric_ref(self):
        res = self.post("txn/flag", {"ref": 5}, self.token)
        self.assertEqual(res.status_code, 404)
