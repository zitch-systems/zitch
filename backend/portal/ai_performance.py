"""How the assistant did over some days, from the message log. Read only.

Days are Lagos days. Medians are worked out here: the tests also run on SQLite,
which has no percentile function."""
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from statistics import median

from django.utils import timezone

from whatsapp.models import AuditLog, WaMessageLog

from .attention import REAL
from .filters import LAGOS, InvalidFilter

MAX_DAYS = 31
PHRASES = 20
#: A route that means the assistant could not be asked, not that it failed to understand.
UNAVAILABLE = ("model_failed", "model_limit")
#: Nothing came back, so these are neither understood nor misunderstood.
NOT_ANSWERED = ("none", *UNAVAILABLE)

ROUTES = {"menu": "Menu and buttons", "rules": "Fixed rules", "model": "AI model",
          "media": "Voice note or photo", "signup": "Sign-up", "staff": "Staff",
          "none": "No reply", "declined": "Declined", "model_failed": "AI unavailable",
          "model_limit": "AI daily limit"}
REQUESTS = {
    "check_balance": "Check balance", "transfer": "Send money", "buy_airtime": "Buy airtime",
    "buy_data": "Buy data", "pay_bill": "Pay a bill", "add_money": "Add money",
    "convert_currency": "Convert currency", "transaction_history": "Transaction history",
    "money_summary": "Spending summary", "account_limits": "Account limits",
    "check_loan_balance": "Loan balance", "check_savings_balance": "Savings balance",
    "account_details": "Account details", "find_person": "Find a person",
    "verify_identity": "Verify identity", "reset_pin": "Reset PIN",
    "contact_support": "Contact support", "report_problem": "Report a problem",
    "continue_signup": "Continue sign-up", "clarify": "Assistant asked a question",
}


def _phrase(text: str) -> str:
    """A not-understood message with nothing that could name anyone's number."""
    text = re.sub(r"\[[^\]]*\]", " ", (text or "").lower())
    text = re.sub(r"[^\s@]+@\S+", "#email", text)
    return " ".join(re.sub(r"\d+", "#", text).split())


def _seconds(values) -> tuple:
    """(median, 95th percentile) by nearest rank, or (None, None)."""
    if not values:
        return None, None
    ordered = sorted(values)
    return (round(median(ordered), 1),
            round(ordered[math.ceil(0.95 * len(ordered)) - 1], 1))


def _days(f) -> list:
    last = f.end.date() if f.end else timezone.now().astimezone(LAGOS).date()
    first = f.start.date() if f.start else last - timedelta(days=6)
    if first > last:
        raise InvalidFilter("Choose a start date up to today.")
    if (last - first).days >= MAX_DAYS:
        raise InvalidFilter(f"Choose up to {MAX_DAYS} days.")
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def report(f) -> dict:
    days = _days(f)
    start = datetime.combine(days[0], time.min, tzinfo=LAGOS)
    end = start + timedelta(days=len(days))
    handled = (WaMessageLog.objects.filter(REAL, created__gte=start, created__lt=end,
                                           processed_at__isnull=False)
               .exclude(processing_error__startswith="dead_letter").exclude(route="staff"))

    per_day = {day: {"handled": 0, "unclear": 0, "times": [], "handovers": 0} for day in days}
    times, model_ms, queue_ms = [], [], []
    routes, requests = Counter(), Counter()
    phrases = defaultdict(lambda: [0, set()])
    unclear_by = Counter()
    since = None
    understood = 0
    rows = handled.values_list(
        "msisdn", "text", "flagged", "route", "model_ms", "queue_ms", "created",
        "processed_at", "processing_attempts", "processing_error", "intent_json")
    for (msisdn, text, flagged, route, model, queued, created, processed,
         attempts, error, intent) in rows.iterator():
        day = per_day[created.astimezone(LAGOS).date()]
        day["handled"] += 1
        if not flagged and route not in NOT_ANSWERED:
            understood += 1
        if flagged:
            day["unclear"] += 1
            unclear_by[msisdn] += 1
            said = phrases[_phrase(text)]
            said[0] += 1
            said[1].add(msisdn)
        if attempts == 1 and not error and route != "none":
            took = (processed - created).total_seconds()
            times.append(took)
            day["times"].append(took)
        if route:
            routes[route] += 1
            since = min(since or created, created)
        if model is not None:
            model_ms.append(model)
        if queued is not None:
            queue_ms.append(queued)
        if intent and intent.get("name"):
            requests[intent["name"]] += 1

    for created in AuditLog.objects.filter(
            action="conversation.handover", created__gte=start,
            created__lt=end).values_list("created", flat=True):
        per_day[created.astimezone(LAGOS).date()]["handovers"] += 1

    total = sum(d["handled"] for d in per_day.values())
    unclear = sum(d["unclear"] for d in per_day.values())
    reply_median, reply_p95 = _seconds(times)
    routed = sum(routes.values())

    wanted = f.q.lower()
    top = [{"name": name, "label": REQUESTS.get(name, name.replace("_", " ").capitalize()),
            "count": count} for name, count in sorted(requests.items(), key=lambda r: (-r[1], r[0]))]
    top = [r for r in top if wanted in r["label"].lower() or wanted in r["name"].lower()]
    size = f.size or 100
    page = min(f.page, max(1, (len(top) + size - 1) // size))

    day_rows = []
    for day, d in per_day.items():
        middle, slow = _seconds(d["times"])
        day_rows.append({"day": day.isoformat(), "handled": d["handled"], "unclear": d["unclear"],
                         "median_s": middle, "p95_s": slow, "handovers": d["handovers"]})
    shared = sorted(((text, n, len(who)) for text, (n, who) in phrases.items()
                     if text and len(who) >= 2), key=lambda p: (-p[1], p[0]))
    return {
        "rows": top[(page - 1) * size:page * size],
        "total": len(top), "page": page, "page_size": size,
        "from": days[0].isoformat(), "to": days[-1].isoformat(),
        "kpis": {
            "handled": total, "understood": understood, "unclear": unclear,
            "unclear_pct": round(100 * unclear / total, 1) if total else 0.0,
            "ai_unavailable": sum(routes[r] for r in UNAVAILABLE),
            "reply_median_s": reply_median, "reply_p95_s": reply_p95,
            "handovers": sum(d["handovers"] for d in per_day.values()),
            "repeat_customers": sum(1 for n in unclear_by.values() if n >= 2),
        },
        "days": day_rows,
        "phrases": [{"text": text, "times": n, "customers": who}
                    for text, n, who in shared[:PHRASES]],
        "routes": {
            "share": [{"route": route, "label": ROUTES.get(route, route), "count": count,
                       "pct": round(100 * count / routed, 1)}
                      for route, count in sorted(routes.items(), key=lambda r: (-r[1], r[0]))],
            "model_median_ms": round(median(model_ms)) if model_ms else None,
            "queue_median_ms": round(median(queue_ms)) if queue_ms else None,
            "routes_since": since.astimezone(LAGOS).date().isoformat() if since else None,
        },
    }
