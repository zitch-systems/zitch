"""The AI performance page, from invented messages."""
from datetime import datetime, timedelta, timezone as tz

from accounts.models import AccessToken
from whatsapp.models import AuditLog, WaMessageLog

from .tests import PortalTestCase, make_staff


def utc(day, hour=12, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=tz.utc)


class AiPerformanceTests(PortalTestCase):
    def setUp(self):
        super().setUp()
        self.key = AccessToken.issue(make_staff("tunde", superuser=True), scope=AccessToken.ADMIN).key

    def msg(self, at, msisdn="2348030000001", seconds=2, **extra):
        extra = {"route": "menu", "processing_attempts": 1, "text": "hello",
                 "processed_at": at + timedelta(seconds=seconds), **extra}
        made = WaMessageLog.objects.create(msisdn=msisdn, direction="in", **extra)
        WaMessageLog.objects.filter(pk=made.pk).update(created=at)

    def read(self, status=200, **body):
        body = {"from": "2026-12-01", "to": "2026-12-20", **body}
        res = self.post("ai-performance", body, token=self.key)
        self.assertEqual(res.status_code, status, res.content[:200])
        return res.json()

    def test_counts_by_lagos_day_around_midnight(self):
        self.msg(utc(1, 22, 59))        # 23:59 on the 1st in Lagos
        self.msg(utc(1, 23, 1))         # 00:01 on the 2nd
        self.msg(utc(20, 23, 30))       # the 21st: outside
        body = self.read()
        self.assertEqual([(d["day"], d["handled"]) for d in body["days"]][:3],
                         [("2026-12-01", 1), ("2026-12-02", 1), ("2026-12-03", 0)])
        self.assertEqual((len(body["days"]), body["kpis"]["handled"]), (20, 2))

    def test_median_and_p95_ignore_retries_errors_and_staff_chats(self):
        for seconds in (1, 2, 3):
            self.msg(utc(5), seconds=seconds)
        self.msg(utc(5), seconds=500, processing_attempts=2)
        self.msg(utc(5), seconds=500, processing_error="ValueError")
        self.msg(utc(5), seconds=500, route="staff")
        self.msg(utc(5), seconds=500, route="none")
        self.msg(utc(5), seconds=500, text="[reaction]", route="")
        kpis = self.read()["kpis"]
        self.assertEqual((kpis["reply_median_s"], kpis["reply_p95_s"]), (2.0, 3.0))

    def test_unclear_repeats_handovers_and_routes(self):
        self.msg(utc(5), flagged=True, route="model", model_ms=900, queue_ms=10)
        self.msg(utc(5), flagged=True, route="rules", queue_ms=30)
        self.msg(utc(5), msisdn="2348030000002", route="model_failed")
        self.msg(utc(5), msisdn="2348030000002", route="")
        made = AuditLog.objects.create(action="conversation.handover", target="wa:x")
        AuditLog.objects.filter(pk=made.pk).update(created=utc(5))
        body = self.read()
        self.assertEqual(body["kpis"], {
            "handled": 4, "understood": 1, "unclear": 2, "unclear_pct": 50.0,
            "ai_unavailable": 1, "reply_median_s": 2.0, "reply_p95_s": 2.0, "handovers": 1,
            "repeat_customers": 1})
        day = body["days"][4]
        self.assertEqual(day, {"day": "2026-12-05", "handled": 4, "unclear": 2,
                               "median_s": 2.0, "p95_s": 2.0, "handovers": 1})
        self.assertEqual(body["routes"], {
            "share": [{"route": "model", "label": "AI model", "count": 1, "pct": 33.3},
                      {"route": "model_failed", "label": "AI unavailable", "count": 1, "pct": 33.3},
                      {"route": "rules", "label": "Fixed rules", "count": 1, "pct": 33.3}],
            "model_median_ms": 900, "queue_median_ms": 20, "routes_since": "2026-12-05"})

    def test_unanswered_and_ai_outage_messages_are_not_understood(self):
        for route in ("menu", "none", "model_failed", "model_limit"):
            self.msg(utc(5), route=route)
        self.msg(utc(5), route="none", flagged=True)
        kpis = self.read()["kpis"]
        self.assertEqual((kpis["handled"], kpis["understood"], kpis["unclear"], kpis["unclear_pct"]),
                         (5, 1, 1, 20.0))

    def test_a_start_date_after_today_is_refused(self):
        body = self.read(status=400, **{"from": "2030-01-01", "to": ""})
        self.assertEqual(body["message"], "Choose a start date up to today.")

    def test_top_requests_have_plain_labels(self):
        for name in ("check_balance", "check_balance", "transfer"):
            self.msg(utc(5), intent_json={"name": name, "input": {}})
        self.msg(utc(5))
        body = self.read()
        self.assertEqual(body["rows"], [
            {"name": "check_balance", "label": "Check balance", "count": 2},
            {"name": "transfer", "label": "Send money", "count": 1}])
        self.assertEqual((body["total"], body["page"], body["page_size"]), (2, 1, 100))
        self.assertEqual(self.read(q="send")["total"], 1)

    def test_phrases_need_two_numbers_and_show_no_digits_or_phone(self):
        for number in ("2348030000001", "2348030000002"):
            self.msg(utc(5), msisdn=number, flagged=True,
                     text="Abeg  send 500 to 08030000009 [PIN] ada@example.test")
        self.msg(utc(5), flagged=True, text="only me")
        self.msg(utc(5), flagged=True, text="only me")
        body = self.read()
        self.assertEqual(body["phrases"], [
            {"text": "abeg send # to # #email", "times": 2, "customers": 2}])
        self.assertNotIn("2348030000001", str(body))

    def test_range_over_31_days_is_refused(self):
        body = self.read(status=400, **{"from": "2026-11-01", "to": "2026-12-02"})
        self.assertEqual(body["message"], "Choose up to 31 days.")
        self.read(**{"from": "2026-11-02", "to": "2026-12-02"})

    def test_the_default_is_the_last_seven_days(self):
        res = self.post("ai-performance", {}, token=self.key).json()
        self.assertEqual(len(res["days"]), 7)
        self.assertEqual(res["routes"]["routes_since"], None)
