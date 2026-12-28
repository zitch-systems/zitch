"""Regression coverage for the operator lists, with synthetic customers only."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from accounts.models import AccessToken, User
from wallet.models import FundingIntent, ReversalEvidence, Transaction
from whatsapp.models import AuditLog, Broadcast, ConversationState, WaMessageLog, WhatsAppLink

from .tests import PortalTestCase, make_staff


class PortalFilterTests(PortalTestCase):
    @classmethod
    def setUpTestData(cls):
        staff = User.objects.create(username="operator", is_staff=True)
        cls.key = AccessToken.issue(staff, scope=AccessToken.ADMIN).key
        cls.app_key = AccessToken.issue(staff).key
        cls.a = User.objects.create(username="one", first_name="Test", last_name="Customer",
                                    phone="08000000051", email="one@example.test", bvn_verified=True)
        cls.b = User.objects.create(username="two", first_name="Test", last_name="Customer",
                                    phone="08000000052", is_active=False)
        cls.number = "2348000000051"
        WhatsAppLink.objects.create(user=cls.a, wa_msisdn=cls.number, status=WhatsAppLink.ACTIVE)

    def read(self, endpoint="transactions", **body):
        res = self.post(endpoint, body, token=self.key)
        self.assertEqual(res.status_code, 200, res.content[:180])
        return res.json()

    def txn(self, ref, status=Transaction.SUCCESS, **kwargs):
        return Transaction.objects.create(user=self.a, reference=ref, amount=Decimal("25.35"),
                                          transaction_status=status, service="Transfer", **kwargs)

    def test_exact_customer_over_100_rows_and_stable_tie_break_after_new_arrival(self):
        # Ledger timestamps are immutable. Give both customers the same
        # timestamp on insertion to exercise the secondary ordering by ID.
        with patch("django.utils.timezone.now", return_value=datetime(2026, 1, 1, tzinfo=timezone.utc)):
            Transaction.objects.bulk_create([
                Transaction(user=self.a, reference=f"T{i:04d}", amount=1, service="Transfer")
                for i in range(103)
            ])
            Transaction.objects.create(user=self.b, reference="OUTSIDE", amount=1, service="Transfer")
        first = self.read(user_id=self.a.pk)
        self.assertEqual((first["total"], len(first["rows"])), (103, 100))
        self.txn("NEW")
        last = self.read(user_id=self.a.pk, page=2, through_id=first["through_id"])
        self.assertEqual([r["id"] for r in first["rows"] + last["rows"]],
                         [f"T{i:04d}" for i in reversed(range(103))])
        self.assertEqual(self.read(user_id=self.a.pk, q="OUTSIDE")["total"], 0)
        self.assertEqual(self.read(user_id=self.b.pk)["rows"][0]["user_id"], self.b.pk)
        self.assertEqual(self.read(user_id=self.a.pk, sort="oldest", page_size=1)["rows"][0]["id"], "T0000")

    def test_filters_fail_closed_and_respect_staff_scope(self):
        self.txn("X")
        for params in ({"user_id": None}, {"user_id": 0}, {"user_id": True}, {"user_id": "all"},
                       {"user_id": []}, {"user_id": "1.2"}, {"status": "bad"}, {"page_size": 101},
                       {"page": -2}, {"min_amount": "nan"}, {"min_amount": "0.001"},
                       {"min_amount": 100, "max_amount": 5}, {"from": "2026-02-30"},
                       {"from": "2026-02-10", "to": "2026-02-01"}):
            with self.subTest(params=params):
                self.assertEqual(self.post("transactions", params, self.key).status_code, 400)
        for endpoint, params in (("inbox", {"attention": "bad"}), ("thread", {"msisdn": self.number, "before": "x"}),
                                 ("ai-performance", {"from": "2026-02-30"}), ("onboarding", {"step": "bad"}),
                                 ("onboarding", {"state": "bad"})):
            with self.subTest(endpoint=endpoint, params=params):
                self.assertEqual(self.post(endpoint, params, self.key).status_code, 400)
        for endpoint in ("users", "transactions", "inbox", "thread", "audit", "kyc-queue", "broadcasts", "products", "recon",
                         "conv-resolve", "ai-performance", "onboarding"):
            self.assertEqual(self.post(endpoint, {"user_id": self.a.pk}, self.app_key).status_code, 401)

    def test_inclusive_wat_day_and_combined_filters(self):
        start = datetime(2026, 12, 24, 23, tzinfo=timezone.utc)
        for i, when in enumerate((start - timedelta(seconds=1), start,
                                  start + timedelta(days=1, microseconds=-1), start + timedelta(days=1))):
            with patch("django.utils.timezone.now", return_value=when):
                self.txn(f"TEST{i}", meta={"channel": "whatsapp", "description": "Sample service"})
        params = {"from": "2026-12-25", "to": "2026-12-25", "type": "transfer", "status": "successful",
                  "direction": "out", "min_amount": "25.35", "max_amount": "25.35", "currency": "NGN",
                  "q": "Sample service", "channel": "whatsapp", "user_id": self.a.pk}
        self.assertEqual([r["id"] for r in self.read(**params)["rows"]], ["TEST2", "TEST1"])
        for key, value in (("direction", "in"), ("channel", "app"), ("min_amount", "25.36"),
                           ("type", "fund"), ("status", "failed"), ("currency", "USD")):
            other = {**params, key: value}
            if key == "min_amount":
                other.pop("max_amount")
            self.assertEqual(self.read(**other)["total"], 0)

    def test_status_uses_display_state_before_counting_and_paging(self):
        self.txn("NORMAL")
        self.txn("FLAG", meta={"flagged": True})
        self.txn("HOLD", meta={"wema_reversal_quarantine": {"active": True}, "flagged": True})
        self.txn("CARD", meta={"card_funding": True, "card_balance_review": True})
        self.txn("DONE", meta={"card_funding": True, "card_balance_review": True, "card_balance_applied": True})
        self.txn("WAIT", Transaction.PENDING)
        self.txn("FAIL", Transaction.FAILED)
        for status, refs in (("successful", ["DONE", "NORMAL"]), ("flagged", ["FLAG"]),
                             ("under_review", ["CARD", "HOLD"]), ("pending", ["WAIT"]), ("failed", ["FAIL"])):
            page = self.read(status=status)
            self.assertEqual([r["id"] for r in page["rows"]], refs, status)
            self.assertTrue(all(r["status"] == status for r in page["rows"]))
            self.assertEqual(page["total"], len(refs))
        self.assertEqual(self.read(channel="app", q="+234 800 000 0051")["total"], 7)

    def test_linked_bank_and_funding_evidence_before_paging(self):
        payout = self.txn("PRIMARY")
        associated = self.txn("ASSOCIATED")
        self.txn("FUNDING")
        self.txn("CLEAR")
        hold = ReversalEvidence.objects.create(
            provider=ReversalEvidence.WEMA, provider_reference="bank-evidence",
            provider_reference_hash="a" * 64, user=self.a, amount=payout.amount, payout=payout,
            initial_reason="unmatched_reversal", reason="unmatched_reversal", state=ReversalEvidence.ACTIVE,
        )
        hold.associated_payouts.add(associated)
        FundingIntent.objects.create(user=self.a, reference="FUNDING", amount=payout.amount,
                                     meta={"funding_review": {"active": True}})
        held = self.read(status="under_review", page_size=2)
        self.assertEqual((held["total"], len(held["rows"])), (3, 2))
        self.assertTrue(all(r["underReview"] for r in held["rows"]))
        self.assertEqual([r["id"] for r in self.read(status="successful")["rows"]], ["CLEAR"])

    @patch("portal.views.vtu_requery")
    def test_requery_refuses_held_payment_even_from_stale_detail(self, provider):
        finance = AccessToken.issue(make_staff("checker", role="finance"), scope=AccessToken.ADMIN).key
        self.txn("PENDING-BILL", Transaction.PENDING, meta={
            "provider_purchase": True, "reconcile": True, "wema_reversal_quarantine": {"active": True},
        })
        response = self.post("txn-requery", {"reference": "PENDING-BILL"}, finance)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "under_review")
        provider.assert_not_called()

    def test_user_filters_and_combined_pending_checks(self):
        self.assertEqual(self.read("users", q="Test Customer")["total"], 2)
        rows = self.read("users", q=f"#{self.a.pk}", status="active", kyc="bvn", tier="1", link="linked")["rows"]
        self.assertEqual([r["id"] for r in rows], [self.a.pk])
        self.assertEqual(self.read("users", status="frozen", link="unlinked")["total"], 1)
        User.objects.filter(pk=self.a.pk).update(nin_hash="synthetic", bvn_hash="synthetic", bvn_verified=False)
        for check in ("bvn", "nin"):
            self.assertEqual(self.read("kyc-queue", check=check)["rows"][0]["pending_checks"], ["bvn", "nin"])

    def test_whatsapp_filters_before_limiting_and_thread_search_stays_scoped(self):
        first = WaMessageLog.objects.create(msisdn=self.number, direction="in", text="Earlier message")
        WaMessageLog.objects.filter(pk=first.pk).update(created=datetime(2026, 1, 2, tzinfo=timezone.utc))
        ConversationState.objects.create(msisdn=self.number, status="human", ai_enabled=False)
        WaMessageLog.objects.bulk_create([WaMessageLog(msisdn=f"234811000{i:04d}", direction="in",
                                                       text="Earlier message") for i in range(52)])
        self.assertEqual(self.read("inbox", status="bot", ai="on", link="unlinked")["total"], 52)
        for query in ("Test Customer", "0800 000 0051", self.number):
            data = self.read("inbox", q=query, status="human", ai="off", link="linked")
            self.assertEqual([r["msisdn"] for r in data["rows"]], [self.number])
        WaMessageLog.objects.bulk_create([WaMessageLog(msisdn=self.number, direction="out", text="New")
                                          for _ in range(202)])
        WaMessageLog.objects.filter(msisdn=self.number, direction="out").update(
            created=datetime(2026, 1, 5, tzinfo=timezone.utc))
        self.assertEqual(self.read("inbox", link="linked", to="2026-01-02")["total"], 0)
        thread = self.read("thread", msisdn=self.number, q="earlier")
        self.assertEqual([m["text"] for m in thread["msgs"]], ["Earlier message"])

    def test_audit_and_campaign_search(self):
        AuditLog.objects.create(actor_type="system", action="event.test")
        AuditLog.objects.create(actor_type="admin", action="event.test")
        self.assertEqual(self.read("audit", q="event.test", actor="system")["total"], 1)
        Broadcast.objects.create(template_name="start_today", status="queued", category="utility")
        Broadcast.objects.create(template_name="start_today", status="draft", category="marketing")
        self.assertEqual(self.read("broadcasts", q="start", category="utility", status="queued")["total"], 1)

    def test_product_tabs_count_all_matches_and_keep_payout_scope_explicit(self):
        from django.utils import timezone as tz

        from cards.models import VirtualCard
        from loans.models import Loan
        from savings.models import FixedSave

        yesterday, tomorrow = tz.now() - timedelta(days=1), tz.now() + timedelta(days=1)
        for user, due in ((self.a, yesterday), (self.b, tomorrow)):
            Loan.objects.create(user=user, principal=100, interest=5, amount_repaid=25,
                                reference=f"LOAN-{user.id}", due_date=due)
            FixedSave.objects.create(user=user, principal=1000, interest=10, rate=Decimal("0.12"),
                                     duration_days=30, reference=f"PLAN-{user.id}", matures_at=due)
        loans = self.read("products", section="loans", page_size=1, q="Test Customer")
        self.assertEqual((len(loans["rows"]), loans["total"], loans["overdue"], loans["outstanding"]),
                         (1, 2, 1, 160))
        late = self.read("products", section="loans", status="overdue")
        self.assertEqual((late["rows"][0]["user_id"], late["outstanding"]), (self.a.pk, 80))
        active = self.read("products", section="savings", status="active")
        self.assertEqual([p["id"] for p in active["rows"]], [f"PLAN-{self.b.id}"])
        self.assertEqual(active["matured_due"], 1)
        VirtualCard.objects.create(user=self.a, last4="0819", holder="TEST", card_token="not-for-display")
        cards = self.read("products", section="cards", q="0819", status="active")
        self.assertEqual(cards["total"], 1)
        self.assertNotIn("card_token", cards["rows"][0])
        self.assertEqual(self.read("products", section="cards", status="frozen")["total"], 0)
        self.assertTrue({"loans", "savings", "cards", "matured_due"} <= self.read("products").keys())

    def test_reconciliation_filters_keep_webhook_payloads_private(self):
        from whatsapp.models import WebhookEvent

        WebhookEvent.objects.create(source="test", verified=True, reference="TEST-1")
        WebhookEvent.objects.create(source="test", verified=False, reference="TEST-2",
                                    outcome=WebhookEvent.REJECTED_IP, payload={"test": "private"})
        events = self.read("recon", section="webhooks", q="TEST-", outcome="rejected_ip", verified="no")
        self.assertEqual([r["reference"] for r in events["rows"]], ["TEST-2"])
        self.assertNotIn("payload", events["rows"][0])
        self.assertNotIn("remote_ip", events["rows"][0])
        AuditLog.objects.create(actor_type="system", action="recon.example", target="TEST-2")
        AuditLog.objects.create(actor_type="admin", action="elsewhere", target="TEST-2")
        runs = self.read("recon", section="runs", q="TEST-2")
        self.assertEqual([r["action"] for r in runs["rows"]], ["recon.example"])
