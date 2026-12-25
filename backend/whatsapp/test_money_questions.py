"""Questions about the customer's own money, answered in the chat (25 Dec 2026).

"What was my highest transaction this month", "how much was my total transaction
yesterday", "how much have I spent this month": the chat could only list recent
transactions. Every figure here is added up from the ledger; the model at most
says which question was asked, and the common wordings are read without it.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from wallet.models import Transaction
from whatsapp import ai, money_questions, router
from whatsapp.models import ConversationState, PendingAction, WaMessageLog, WhatsAppLink
from whatsapp.test_flows import MSISDN, _make_user

#: A Wednesday afternoon, so "this week" and "this month" both have earlier days.
NOW = timezone.make_aware(datetime(2026, 12, 16, 15, 0))


def at(month, day, hour=10, year=2026):
    return timezone.make_aware(datetime(year, month, day, hour, 0))


class ReadingTests(SimpleTestCase):
    def read(self, text):
        return money_questions.read_question(text)

    def assertReads(self, text, name="money_summary", **want):
        got = self.read(text)
        self.assertIsNotNone(got, text)
        self.assertEqual(got["name"], name, text)
        for key, value in want.items():
            self.assertEqual(got["input"].get(key), value, f"{text}: {got}")

    def test_the_questions_customers_ask(self):
        for text, want in {
            "what was my highest transaction this month":
                dict(measure="highest", direction="all", period="this_month"),
            "How much was my total transaction yesterday?":
                dict(measure="total", direction="all", period="yesterday"),
            "how much have i spent this month":
                dict(measure="total", direction="spent", period="this_month"),
            "How much did I spend today": dict(direction="spent", period="today"),
            "how much i don spend dis week": dict(direction="spent", period="this_week"),
            "wetin I don spend this month": dict(direction="spent", period="this_month"),
            "total spent last month": dict(direction="spent", period="last_month"),
            "my expenses this week": dict(direction="spent", period="this_week"),
            "how much did I receive last week": dict(direction="received", period="last_week"),
            "biggest transfer last month":
                dict(measure="highest", direction="spent", kind="transfer", period="last_month"),
            "what is the largest amount i have received this year":
                dict(measure="highest", direction="received", period="this_year"),
            "how much have I spent on airtime this month":
                dict(direction="spent", kind="airtime", period="this_month"),
            "how much did I spend on light in november":
                dict(kind="electricity", month="november"),
            "how many transactions did I make yesterday":
                dict(measure="count", direction="all", period="yesterday"),
            "how much have I spent in the last 30 days": dict(direction="spent", days=30),
            "how much did I spend 2 days ago": dict(direction="spent", days_ago=2),
            "how much have I sent to Ada Okon this month":
                dict(direction="spent", recipient="ada okon", period="this_month"),
            "how much did Tunde send me last month":
                dict(direction="received", recipient="tunde", period="last_month"),
            "smallest transaction this month": dict(measure="lowest"),
            "what was the largest payment i made last week": dict(direction="spent"),
            "how much did I make this week": dict(direction="received"),
            "How much I don use buy airtime this month": dict(direction="spent", kind="airtime"),
            "how much have I given Ada this month": dict(direction="spent", recipient="ada"),
            "how much money have i sent out today": dict(direction="spent", recipient=None),
            "how many times did i send money to ada": dict(measure="count", recipient="ada"),
            "how much have I spent since january": dict(month="january", since=True),
            "how much did i spend on monday": dict(direction="spent", weekday="monday"),
            "how much did I spend on 5th december": dict(date_from="12-05", date_to="12-05"),
            "how much did i spend from 1st to 10th december":
                dict(date_from="12-01", date_to="12-10"),
            "total spent 28 nov to 3 dec": dict(date_from="11-28", date_to="12-03"),
            "how much did i spend on transfer fees this month": dict(kind="fees"),
            "total charges this month": dict(kind="fees", direction="spent"),
            "how much have I spent so far this month": dict(period="this_month"),
            "abeg how much i spend for food this month": dict(direction="spent", purpose="food"),
        }.items():
            with self.subTest(text=text):
                self.assertReads(text, **want)

    def test_limit_and_upgrade_questions(self):
        for text, topic in {
            "what is my account limit": "limit", "what's my daily limit?": "limit",
            "how much can I send in a day": "limit", "how much can i still transfer today": "limit",
            "what is the maximum I can send": "limit", "wetin be my transfer limit": "limit",
            "what are the requirements for upgrade": "upgrade",
            "what do I need to upgrade my account": "upgrade",
            "what documents do i need for tier 3": "upgrade",
            "how long does address verification take": "timing",
            "how long will my upgrade take": "timing", "what is my tier": "limit",
            "what does it take to upgrade to tier 2": "upgrade",
            "how much can someone send me": "limit",
        }.items():
            with self.subTest(text=text):
                self.assertReads(text, name="account_limits", topic=topic)

    def test_the_last_transaction_is_one_payment_not_a_total(self):
        for text in ("how much was my last transaction", "what was my last transfer"):
            self.assertReads(text, name="transaction_history", count=1)

    def test_everything_else_is_left_alone(self):
        for text in ("send 5k to Ada", "send 5k to Ada for this month expenses",
                     "how much is 1gb data", "how much is the transfer fee", "balance",
                     "how much do I have", "how much dey my account", "show my transactions",
                     "send me my statement for last month", "2k airtime",
                     "did my transfer yesterday go through", "my last transaction failed",
                     "I sent 5k to someone 2 days ago, help me check",
                     "how much will I pay for dstv", "how much should I send",
                     "Transfer to access 1668720613 total expenses", "get Ada account",
                     "yesterday", "how do I upgrade", "increase my limit", "raise my limit",
                     "compare this month and last month spending",
                     "which month did i spend the most", "how much did i spend this weekend",
                     "how much was refunded to me yesterday", "sent", "pay my light bill"):
            with self.subTest(text=text):
                self.assertIsNone(self.read(text))


class PeriodTests(SimpleTestCase):
    def span(self, **params):
        with patch.object(timezone, "now", return_value=NOW):
            span = money_questions.period_span(params)
        return (timezone.localtime(span.start).strftime("%Y-%m-%d") if span.start else None,
                timezone.localtime(span.end).strftime("%Y-%m-%d"))

    def test_spans_end_before_the_day_they_name(self):
        for params, want in (
            (dict(period="today"), ("2026-12-16", "2026-12-17")),
            (dict(period="yesterday"), ("2026-12-15", "2026-12-16")),
            (dict(period="this_week"), ("2026-12-14", "2026-12-17")),
            (dict(period="last_week"), ("2026-12-07", "2026-12-14")),
            (dict(period="this_month"), ("2026-12-01", "2026-12-17")),
            (dict(period="last_month"), ("2026-11-01", "2026-12-01")),
            (dict(period="this_year"), ("2026-01-01", "2026-12-17")),
            (dict(period="last_year"), ("2025-01-01", "2026-01-01")),
            (dict(days=7), ("2026-12-10", "2026-12-17")),
            (dict(days_ago=2), ("2026-12-14", "2026-12-15")),
            (dict(month="november"), ("2026-11-01", "2026-12-01")),
            (dict(month="december"), ("2026-12-01", "2026-12-17")),
            (dict(month="march", year=2025), ("2025-03-01", "2025-04-01")),
            (dict(month="january", since=True), ("2026-01-01", "2026-12-17")),
            (dict(weekday="monday"), ("2026-12-14", "2026-12-15")),
            (dict(weekday="friday"), ("2026-12-11", "2026-12-12")),
            (dict(date_from="12-01", date_to="12-10"), ("2026-12-01", "2026-12-11")),
            (dict(date_from="12-28"), ("2025-12-28", "2025-12-29")),
            (dict(date_from="2026-11-28", date_to="2026-12-03"), ("2026-11-28", "2026-12-04")),
            (dict(period="all_time"), (None, "2026-12-17")),
        ):
            with self.subTest(params=params):
                self.assertEqual(self.span(**params), want)

    def test_nonsense_from_the_model_never_crashes(self):
        for params in (dict(period="whenever"), dict(days="abc"), dict(days=10 ** 9),
                       dict(days_ago=-4), dict(month="smarch"), dict(month="may", year=99999), {},
                       dict(date_from="02-30"), dict(date_from="12-10", date_to="12-01"),
                       dict(weekday="someday"), dict(date_from="0001-01-01")):
            with self.subTest(params=params):
                self.span(**params)


class MoneyChatCase(TestCase):
    def setUp(self):
        cache.clear()
        # The opening balance goes where no question below looks. A ledger row's
        # date can't be changed once it is saved, so the clock is set instead.
        with patch.object(timezone, "now", return_value=at(1, 1, year=2020)):
            self.user = _make_user()
        clock = patch.object(timezone, "now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        convo = ConversationState.for_msisdn(MSISDN)
        convo.last_verified = NOW
        convo.save(update_fields=["last_verified"])
        self.n = 0

    def row(self, service, amount, when, direction="out", status="Successful", **extra):
        self.n += 1
        with patch.object(timezone, "now", return_value=when):
            return Transaction.objects.create(
                user=extra.pop("user", self.user), service=service, amount=Decimal(str(amount)),
                direction=direction, transaction_status=status, reference=f"MQ{self.n}", **extra)

    def say(self, text):
        seen = WaMessageLog.objects.filter(msisdn=MSISDN, direction=WaMessageLog.OUT).count()
        router.handle_inbound(MSISDN, text)
        rows = WaMessageLog.objects.filter(msisdn=MSISDN, direction=WaMessageLog.OUT)
        return "\n".join(rows.order_by("id").values_list("text", flat=True)[seen:])


class AnswerTests(MoneyChatCase):
    def setUp(self):
        super().setUp()
        self.row("Transfer to ADA OKON", 30000, at(12, 3))
        self.row("Transfer fee", "26.88", at(12, 3))
        self.row("Airtime - MTN", 2000, at(12, 15))
        self.row("Electricity - Ikeja Electric", 5000, at(12, 15, 12))
        self.row("Transfer from TUNDE BELLO", 80000, at(12, 15, 13), direction="in")
        self.row("Transfer to ADA OKON", 90000, at(11, 20))

    def test_spent_this_month_with_where_it_went(self):
        out = self.say("how much have i spent this month")
        self.assertIn("₦37,026.88", out)
        self.assertIn("this month", out)
        self.assertIn("Transfers: ₦30,000.00", out)
        self.assertIn("Electricity: ₦5,000.00", out)
        self.assertIn("Airtime: ₦2,000.00", out)
        self.assertIn("Transfer fees: ₦26.88", out)
        self.assertIn("3 payments", out)          # the fee is not a payment of its own
        self.assertNotIn("90,000", out)

    def test_total_yesterday_shows_both_directions(self):
        out = self.say("how much was my total transaction yesterday")
        self.assertIn("3 transactions", out)
        self.assertIn("₦87,000.00", out)
        self.assertIn("₦7,000.00", out)
        self.assertIn("₦80,000.00", out)

    def test_highest_this_month_and_the_highest_the_other_way(self):
        out = self.say("what was my highest transaction this month")
        self.assertIn("₦80,000.00", out)
        self.assertIn("Transfer from TUNDE BELLO", out)
        self.assertIn("15 Dec", out)
        self.assertIn("₦30,000.00", out)
        self.assertNotIn("90,000", out)

    def test_the_payment_named_is_what_it_means_next(self):
        self.say("what was my biggest transfer this month")
        self.assertEqual(ConversationState.for_msisdn(MSISDN).referenced_txn(), "MQ1")

    def test_one_person_and_one_kind(self):
        self.assertIn("₦120,000.00", self.say("how much have I sent to Ada this year"))
        self.assertIn("₦80,000.00", self.say("how much did Tunde send me this month"))
        self.assertIn("₦2,000.00", self.say("how much have I spent on airtime this month"))
        self.assertIn("₦90,000.00", self.say("how much did i spend on transfers in november"))

    def test_what_it_cannot_split_is_said(self):
        out = self.say("how much did i spend on food this month")
        self.assertIn("₦37,026.88", out)
        self.assertIn("food", out)

    def test_fees_on_their_own(self):
        self.assertIn("*₦26.88* on transfer fees", self.say("total charges this month"))

    def test_nothing_in_the_period(self):
        out = self.say("how much did I spend today")
        self.assertIn("haven't spent anything today", out)
        self.assertNotIn("₦0", out)

    def test_a_follow_up_changes_only_the_period(self):
        self.say("how much have i spent on transfers this month")
        out = self.say("and last month?")
        self.assertIn("₦90,000.00", out)
        self.assertIn("last month", out)

    def test_a_bare_period_with_nothing_asked_before_is_not_a_money_question(self):
        self.assertNotIn("spent", self.say("and last month?"))

    def test_only_real_money_movements_count(self):
        other = _other_user()
        self.row("Transfer to X", 999, at(12, 16, 9), user=other)
        self.row("Transfer to FAILED PERSON", 7777, at(12, 16, 9), status="Failed")
        self.row("Transfer to INTERNAL", 6666, at(12, 16, 9), meta={"internal_movement": True})
        self.row("Evidence", 5555, at(12, 16, 9), meta={"internal_evidence": True})
        self.row("Test balance written off", 4444, at(12, 16, 9))
        self.row("Transfer fee", "10.75", at(12, 16, 9))
        self.row("Transfer fee refund", "10.75", at(12, 16, 9), direction="in")
        self.row("Convert USD→NGN", 50, at(12, 16, 9), currency="USD")
        self.row("Fixed Save — 90 days", 20000, at(12, 16, 9))
        self.row("Transfer to EBUKA", 1500, at(12, 16, 9), status="Pending")
        self.row("Data - MTN 1GB", 500, at(12, 16, 9))
        out = self.say("how much have I spent today")
        self.assertIn("*₦500.00*", out)
        self.assertIn("₦1,500.00", out)           # still processing, said separately
        self.assertIn("₦20,000.00", out)          # moved to savings, not spending
        for wrong in ("999", "7,777", "6,666", "5,555", "4,444", "10.75"):
            self.assertNotIn(wrong, out)
        received = self.say("how much did I receive today")
        self.assertIn("haven't received anything today", received)

    def test_the_question_leaves_a_half_finished_form(self):
        self.say("send money")
        PendingAction.objects.filter(msisdn=MSISDN).update(state="amount")
        self.assertIn("₦37,026.88", self.say("how much have i spent this month"))

    def test_an_idle_chat_asks_for_the_pin_first(self):
        convo = ConversationState.for_msisdn(MSISDN)
        convo.last_verified = NOW - timedelta(hours=3)
        convo.save(update_fields=["last_verified"])
        with self.settings(WA_REAUTH_IDLE_MINUTES=15):
            out = self.say("how much have i spent this month")
        self.assertNotIn("37,026", out)
        held = PendingAction.objects.get(msisdn=MSISDN, action_type="unlock")
        self.assertEqual(held.payload["resume_intent"]["name"], "money_summary")
        self.assertEqual(held.payload["resume_intent"]["input"]["period"], "this_month")


def _other_user():
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create(username="08099999999", phone="08099999999")


class ModelTests(MoneyChatCase):
    """The model names the question; the figures still come from the ledger."""

    def test_the_model_can_ask_for_both_answers(self):
        self.row("Transfer to ADA OKON", 30000, at(12, 3))
        WhatsAppLink.objects.filter(wa_msisdn=MSISDN).update(ai_enabled=True)
        with patch.object(router, "ai_active", return_value=True), \
                patch.object(ai, "llm_available", return_value=True), \
                patch("whatsapp.llm.call_tools", return_value={
                    "name": "money_summary",
                    "input": {"measure": "total", "direction": "spent", "period": "this_month",
                              "month": None, "days": None}}):
            self.assertIn("₦30,000.00", self.say("abeg run my outgoings for me since the 1st"))

    def test_the_tools_offered_match_what_the_code_reads(self):
        tools = {t["name"]: t["input_schema"]["properties"] for t in ai.TOOLS}
        self.assertEqual(set(filter(None, tools["money_summary"]["period"]["enum"])),
                         set(money_questions.PERIODS))
        self.assertEqual(set(filter(None, tools["money_summary"]["kind"]["enum"])),
                         set(money_questions.KINDS))
        self.assertIn("account_limits", tools)


class LimitTests(MoneyChatCase):
    def test_limit_says_what_is_left_today(self):
        self.row("Transfer to ADA OKON", 10000, at(12, 16, 9))
        out = self.say("what is my account limit")
        self.assertIn("Tier 1", out)
        self.assertIn("₦50,000", out)
        self.assertIn("₦20,000", out)
        self.assertIn("₦40,000", out)
        self.assertIn("*8*", out)

    def test_requirements_and_waiting_time(self):
        out = self.say("what are the requirements for upgrade")
        for word in ("Tier 2", "NIN", "selfie", "Tier 3", "address", "*8*"):
            self.assertIn(word, out)
        self.assertIn("5 days", self.say("how long does address verification take"))

    def test_highest_tier_is_not_offered_an_upgrade(self):
        self.user.tier, self.user.face_verified, self.user.address_verified = 3, True, True
        self.user.save(update_fields=["tier", "face_verified", "address_verified"])
        out = self.say("what is my daily limit")
        self.assertIn("Tier 3", out)
        self.assertIn("₦5,000,000", out)
        self.assertNotIn("*8*", out)
