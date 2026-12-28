"""Answers to questions about the customer's own money.

"What was my highest transaction this month", "how much was my total transaction
yesterday", "how much have I spent this month", "what is my account limit".

Two halves, on purpose:

* `read_question` turns the common wordings into a small set of named fields. The
  model fills the same fields (ai.TOOLS "money_summary" and "account_limits") for
  the wordings this misses, so the answers do not depend on the model being up.
* `summary_text` and `limits_text` answer from the ledger and the limits the
  payment guards enforce. No figure ever comes from the model.
"""
from __future__ import annotations

import calendar
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

PERIODS = ("today", "yesterday", "this_week", "last_week", "this_month", "last_month",
           "this_year", "last_year", "all_time")
MEASURES = ("total", "highest", "lowest", "count")
DIRECTIONS = ("spent", "received", "all")
TOPICS = ("limit", "upgrade", "timing")

#: What a payment was for: (key, ledger label prefixes, name in a list, name in a
#: sentence). The first match wins, so "Transfer fee" comes before "Transfer".
_CATEGORIES = (
    ("fees", ("Transfer fee", "Bank transfer fees"), "Transfer fees", "transfer fees"),
    ("transfer", ("Transfer",), "Transfers", "transfers"),
    ("airtime", ("Airtime",), "Airtime", "airtime"),
    ("data", ("Data",), "Data", "data"),
    ("electricity", ("Electricity",), "Electricity", "electricity"),
    ("cable", ("Cable",), "Cable TV", "cable TV"),
    ("exam", ("Exam",), "Exam PINs", "exam PINs"),
    ("betting", ("Betting",), "Betting", "betting"),
    ("government", ("Remita",), "Government payments", "government payments"),
    ("card", ("Card funding",), "Card funding", "card funding"),
    ("loan", ("Loan repayment",), "Loan repayments", "loan repayments"),
)
_LISTED = {key: listed for key, _p, listed, _s in _CATEGORIES} | {"other": "Other payments"}
_SAID = {key: said for key, _p, _l, said in _CATEGORIES} | {"bill": "bills"}
#: "Bills" is every biller, the way customers use the word.
_BILLS = ("electricity", "cable", "exam", "betting", "government")
KINDS = tuple(key for key, *_ in _CATEGORIES) + ("bill",)

#: The customer's own money changing place. Not spending, and not income.
_OWN_MONEY = ("Fixed Save", "Convert ")
#: Bookkeeping rows a customer neither made nor received.
_BOOKKEEPING = ("reversal", "settlement", "adjustment", "sweep", "test balance written off",
                "payout reversal")

_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS |= {name.lower(): i for i, name in enumerate(calendar.month_abbr) if name}
_MONTHS["sept"] = 9
_WEEKDAYS = {name.lower(): i for i, name in enumerate(calendar.day_name)}
#: Every field that says when; a question about another period replaces them all.
PERIOD_FIELDS = ("period", "days", "days_ago", "weekday", "month", "year", "since",
                 "date_from", "date_to")


def _money(amount) -> str:
    return f"₦{amount:,.2f}"


def _whole(amount) -> str:
    return f"₦{amount:,.0f}"


# --------------------------------------------------------------------------- #
# periods
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Span:
    """A stretch of whole local days. `end` is the start of the day after it."""
    start: datetime | None
    end: datetime
    label: str
    #: True while the period is still running, so "you've spent" and not "you spent".
    running: bool


def _number(value, low: int, high: int) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if low <= n <= high else None


def _month_after(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def _day(value, today: date) -> date | None:
    """"2026-12-05", or "12-05" for the latest 5 December that is not in the future."""
    m = re.fullmatch(r"(?:(20\d\d)-)?(\d{1,2})-(\d{1,2})", str(value or "").strip())
    if not m:
        return None
    try:
        if m[1]:
            return date(int(m[1]), int(m[2]), int(m[3]))
        day = date(today.year, int(m[2]), int(m[3]))
        return day if day <= today else date(today.year - 1, int(m[2]), int(m[3]))
    except ValueError:
        return None


def period_span(params: dict) -> Span:
    """The days a question is about. With none named it is this month."""
    today = timezone.localdate()
    tomorrow = today + timedelta(days=1)
    month = today.replace(day=1)
    week = today - timedelta(days=today.weekday())

    def span(start, end, label):
        def midnight(day):
            return timezone.make_aware(datetime.combine(day, time.min))
        return Span(midnight(start) if start else None, midnight(end), label, end >= tomorrow)

    first = _day(params.get("date_from"), today)
    if first and first <= today:
        last = min(_day(params.get("date_to"), today) or first, today)
        if last <= first:
            return span(first, first + timedelta(days=1), f"on {first.day} {first:%b %Y}")
        return span(first, last + timedelta(days=1),
                    f"from {first.day} {first:%b} to {last.day} {last:%b %Y}")
    named = _MONTHS.get(str(params.get("month") or "").strip().lower())
    if named:
        year = _number(params.get("year"), 2000, today.year)
        if year is None:
            year = today.year if named <= today.month else today.year - 1
        start = date(year, named, 1)
        if params.get("since") and start <= today:
            return span(start, tomorrow, f"since {calendar.month_name[named]}"
                        + (f" {year}" if year != today.year else ""))
        label = f"in {calendar.month_name[named]}" + (f" {year}" if year != today.year else "")
        return span(start, max(start, min(_month_after(start), tomorrow)), label)
    days = _number(params.get("days"), 1, 3650)
    if days:
        return span(tomorrow - timedelta(days=days), tomorrow,
                    f"in the last {days} days" if days > 1 else "today")
    ago = _number(params.get("days_ago"), 0, 3650)
    weekday = _WEEKDAYS.get(str(params.get("weekday") or "").strip().lower())
    if weekday is not None:
        ago = (today.weekday() - weekday) % 7
    if ago is not None:
        day = today - timedelta(days=ago)
        label = {0: "today", 1: "yesterday"}.get(ago, f"on {day:%A} {day.day} {day:%b %Y}")
        return span(day, day + timedelta(days=1), label)

    last_month = (month - timedelta(days=1)).replace(day=1)
    year = today.replace(month=1, day=1)
    spans = {
        "today": (today, tomorrow, "today"),
        "yesterday": (today - timedelta(days=1), today, "yesterday"),
        "this_week": (week, tomorrow, "this week"),
        "last_week": (week - timedelta(days=7), week, "last week"),
        "this_month": (month, tomorrow, "this month"),
        "last_month": (last_month, month, "last month"),
        "this_year": (year, tomorrow, "this year"),
        "last_year": (year.replace(year=year.year - 1), year, "last year"),
        "all_time": (None, tomorrow, "since you joined Zitch"),
    }
    return span(*spans.get(str(params.get("period") or ""), spans["this_month"]))


# --------------------------------------------------------------------------- #
# reading the question
# --------------------------------------------------------------------------- #
_THIS = r"(?:this|dis|current)"
_LAST = r"(?:last|previous|past)"
_PERIOD_WORDS = (
    ("yesterday", r"yesterday'?s?|yday|yesternight"),
    ("today", r"today'?s?|2day|tonight|this morning"),
    ("this_week", rf"{_THIS} week'?s?"), ("last_week", rf"{_LAST} week'?s?"),
    ("this_month", rf"{_THIS} month'?s?"), ("last_month", rf"{_LAST} month'?s?"),
    ("this_year", rf"{_THIS} year'?s?"), ("last_year", rf"{_LAST} year'?s?"),
    ("all_time", r"all time|so far|in total since|since i (?:joined|started|opened)|ever"),
)
_LAST_N = re.compile(r"\b(?:in |for |over )?(?:the )?(?:last|past) (\d{1,3}) (day|week|month)s?\b")
_N_AGO = re.compile(r"\b(\d{1,3}) days? ago\b")
_DAY_BEFORE = re.compile(r"\b(?:the )?day before yesterday\b")
_MONTH_NAMES = "|".join(sorted(_MONTHS, key=len, reverse=True))
_NTH = r"(\d{1,2})(?:st|nd|rd|th)?"
#: "1st to 10th december", "28 nov to 3 dec", "5th december", "december 5".
_DATES = re.compile(rf"\b(?:on |from |between )?(?:the )?{_NTH}(?: (?:of )?({_MONTH_NAMES}))?"
                    rf" (?:to|till|until|and|-) (?:the )?{_NTH} (?:of )?({_MONTH_NAMES})\b")
_DATE = re.compile(rf"\b(?:on |for )?(?:the )?{_NTH} (?:of )?({_MONTH_NAMES})\b"
                   rf"|\b(?:on |for )?({_MONTH_NAMES}) {_NTH}(?!\d)")
_SINCE = re.compile(rf"\b(?:since|from) ({_MONTH_NAMES})\b(?: (?:till|to|until) (?:now|date))?")
_WEEKDAY = re.compile(rf"\b(?:on |for )?(?:last |past )?({'|'.join(_WEEKDAYS)})\b")
_MONTH = re.compile(r"\b(?:in|for|during|of|about|month of) (?:the month of )?("
                    + _MONTH_NAMES + r")\b(?: (20\d\d))?")


#: One pattern, each period a named group, so common.test_slow_patterns can read it.
_NAMED_PERIOD = re.compile(r"\b(?:in |for |of |on )?(?:"
                           + "|".join(f"(?P<{key}>{words})" for key, words in _PERIOD_WORDS)
                           + r")(?!\w)")


def _first_listed(pattern, listed, text):
    """The match whose group comes first in `listed`, wherever it is in the text:
    "so far this month" is this month."""
    order = [key for key, _words in listed]
    return min(pattern.finditer(text), key=lambda m: order.index(m.lastgroup), default=None)


def read_period(low: str) -> tuple[dict, str]:
    """The period a sentence names, and the sentence without it."""
    m = _DAY_BEFORE.search(low)
    if m:
        return {"days_ago": 2}, low[:m.start()] + " " + low[m.end():]
    m = _N_AGO.search(low)
    if m:
        return {"days_ago": int(m[1])}, low[:m.start()] + " " + low[m.end():]
    m = _LAST_N.search(low)
    if m:
        size = {"day": 1, "week": 7, "month": 30}[m[2]]
        return {"days": int(m[1]) * size}, low[:m.start()] + " " + low[m.end():]
    m = _DATES.search(low)
    if m:
        return ({"date_from": f"{_MONTHS[m[2] or m[4]]:02}-{int(m[1]):02}",
                 "date_to": f"{_MONTHS[m[4]]:02}-{int(m[3]):02}"},
                low[:m.start()] + " " + low[m.end():])
    m = _DATE.search(low)
    if m:
        day = f"{_MONTHS[m[2] or m[3]]:02}-{int(m[1] or m[4]):02}"
        return {"date_from": day, "date_to": day}, low[:m.start()] + " " + low[m.end():]
    m = _SINCE.search(low)
    if m:
        return {"month": m[1], "since": True}, low[:m.start()] + " " + low[m.end():]
    m = _WEEKDAY.search(low)
    if m:
        return {"weekday": m[1]}, low[:m.start()] + " " + low[m.end():]
    m = _MONTH.search(low)
    if m:
        found = {"month": m[1]}
        if m[2]:
            found["year"] = int(m[2])
        return found, low[:m.start()] + " " + low[m.end():]
    m = _first_listed(_NAMED_PERIOD, _PERIOD_WORDS, low)
    if m:
        return {"period": m.lastgroup}, low[:m.start()] + " " + low[m.end():]
    return {}, low


#: Words that make a sentence about one payment, a document, a price or a problem.
_NOT_A_SUMMARY = re.compile(
    r"\b(?:statement|pdf|receipt|fail\w*|pending|refund\w*|revers\w*|report|not (?:received|gone)|"
    r"go through|went through|successful|balance|price|cost|should|will|would|loan|savings?|"
    # Another way of saying when, which read_period could not place: a total for
    # some other period would answer a question nobody asked.
    r"compare\w*|versus|vs|than|since|between|week\w*|month\w*|year\w*|daily)\b")
_FEES = re.compile(r"\b(?:fees?|charges?)\b")
_ONE_PAYMENT = re.compile(r"\b(?:my|the) last (?:transaction|transfer|payment|purchase)$")
_HIGH = re.compile(r"\b(?:highest|higest|biggest|bigest|largest|maximum|max|top)\b")
_LOW = re.compile(r"\b(?:lowest|smallest|minimum|least)\b")
_COUNT = re.compile(r"\bhow many\b")
_TOTAL = re.compile(r"\b(?:how much|total|totals|sum|altogether|overall|wetin|what)\b")
_SPENT = re.compile(r"\b(?:spent|spend|spends|spending|spendings|expenses?|expenditure|outflow|"
                    r"money out|sent|paid|transferred|transfered|used|bought|given|gave|charged)\b"
                    r"|\b(?:payments?|transfers?|purchases?) (?:that )?i (?:have |ever )?made\b")
_ASKED_SENT = re.compile(r"\b(?:did|don|have|has) i (?:just |ever )?(?:send|pay|transfer|spend|buy|use|give)\b"
                         r"|\bi (?:don |have |did )?(?:send|pay|transfer|spend|buy|use|give)\b")
_RECEIVED = re.compile(r"\b(?:received?|recieved?|earned|earn|income|inflow|money in|came in|"
                       r"come in|entered|credited|been paid)\b"
                       r"|\bhow much (?:money )?(?:did i make|have i made|i don make)\b")
_PAID_ME = re.compile(r"\b(?:did|has|have|don) ([a-z][a-z .'-]{1,40}?) "
                      r"(?:don )?(?:send|sent|pay|paid|transfer|transferred|give|gave|given) me\b")
_MOVEMENT = re.compile(r"\b(?:transactions?|transaction's|txns?|trans?actions?|payments?|transfers?|"
                       r"debits?|credits?|amounts?|deposits?|purchases?)\b")
_KIND_WORDS = (
    ("airtime", r"airtime|recharge|top ?up"), ("data", r"data|data bundles?"),
    ("electricity", r"electricity|electric|light|nepa|power|prepaid|meter"),
    ("cable", r"cable|dstv|gotv|startimes|tv"), ("exam", r"exams?|waec|neco|jamb"),
    ("betting", r"betting|bets?"), ("government", r"remita"),
    ("card", r"cards?"), ("bill", r"bills?"), ("transfer", r"transfers?"),
)
_NAMED_KIND = re.compile(r"\b(?:" + "|".join(f"(?P<{kind}>{words})" for kind, words in _KIND_WORDS)
                         + r")\b")
_WHO = re.compile(r"\b(?:to|from|give) ([a-z][a-z .'-]{1,40}?)\s*$")
#: The same with no "to": "how much have I given Ada".
_WHOM = re.compile(r"\b(?:given|gave|give|paid|sent) ([a-z][a-z.'-]{2,20}(?: [a-z][a-z.'-]{2,20})?)$")
_PURPOSE = re.compile(r"\b(?:on|for|at) (?:my |the )?([a-z][a-z '-]{2,30})$")
_NOBODY = {"out", "far", "now", "already", "money", "all", "everything", "total", "most", "in","me", "my", "myself", "people", "others", "other", "everyone", "anyone", "someone",
           "it", "them", "this", "that", "the", "a", "zitch", "you", "date", "account"}
#: A second day or month left in the sentence. "May" is also a verb.
_LEFTOVER_DAYS = "|".join([*_WEEKDAYS, *(m for m in _MONTHS if m not in ("may", "mar", "sep"))])

_LIMIT = re.compile(r"\blimits?\b")
_CAN_I = re.compile(r"\b(?:how much|maximum|max|highest|most)\b.*\b(?:can i|i can|i fit|fit i|"
                    r"am i allowed|someone|people|they|anyone)\b.*\b(?:send|transfer|spend|pay|move|withdraw|"
                    r"receive)\b")
_CHANGE_LIMIT = re.compile(r"\b(?:increase|raise|change|set|remove|reduce|lower|upgrade|boost)\b")
_TIER = r"(?:upgrad\w*|tier ?[123]|next (?:tier|level)|higher (?:tier|limit|level)|verif\w*|kyc)"
_MY_TIER = re.compile(r"\b(?:what|what's|whats|which|wetin)\b.*\b(?:tier|level) (?:am i|is my|be my)\b"
                      r"|\b(?:what|what's|whats|which|wetin)\b.*\bmy (?:account )?(?:tier|level)\b")
_NEEDED = re.compile(r"\b(?:does it take to|requirements?|required|documents?|need|needed)\b")
_HOW_LONG = re.compile(r"\bhow (?:long|many days|many hours|soon)\b|\bwhen will\b")


def _clean(text) -> str:
    low = str(text or "").lower().replace("’", "'")
    low = re.sub(r"[?!.;:\"*_]+(?=\s|$)", " ", low)
    return " ".join(low.split())


def _read_limits(low: str) -> dict | None:
    topic = None
    if _HOW_LONG.search(low) and re.search(rf"\b(?:{_TIER}|address|proof)\b", low):
        topic = "timing"
    elif _NEEDED.search(low) and re.search(rf"\b{_TIER}\b", low):
        topic = "upgrade"
    elif (_CAN_I.search(low) and not re.search(r"\bdid\b", low)) or _MY_TIER.search(low):
        topic = "limit"
    elif (_LIMIT.search(low) and not _CHANGE_LIMIT.search(low)
          and re.search(r"\b(?:what|what's|whats|wetin|how much|show|check|tell)\b", low)):
        topic = "limit"
    return {"name": "account_limits", "input": {"topic": topic}} if topic else None


def _recipient(rest: str) -> tuple[str, str]:
    """(name, direction) of the one person a question is about, or ("", "")."""
    m = _PAID_ME.search(rest)
    who, direction = (m[1], "received") if m else ("", "")
    if not m:
        m = _WHO.search(rest)
        if m:
            who, direction = m[1], ("received" if m[0].startswith("from") else "spent")
        else:
            m = _WHOM.search(rest)
            if m:
                who, direction = m[1], "spent"
    who = who.strip(" .'-")
    if not who or any(w in _NOBODY for w in who.split()):
        return "", ""
    return who, direction


def read_question(text) -> dict | None:
    """The intent a message asks for, in the shape the model returns, or None.

    None whenever there is doubt: every other request keeps the route it had."""
    low = _clean(text)
    if not low or len(low) > 160 or re.search(r"\d{7,}", low):
        return None
    found = _read_limits(low)
    if found:
        return found
    period, rest = read_period(low)
    rest = " ".join(rest.split())
    if (_NOT_A_SUMMARY.search(rest) or re.search(r"\d", rest)
            or re.search(rf"\b(?:{_LEFTOVER_DAYS})\b", rest)):
        return None
    if not period and _ONE_PAYMENT.search(rest) and re.match(r"(?:how much|what)", rest):
        return {"name": "transaction_history", "input": {"count": 1}}

    paid_me = _PAID_ME.search(rest)
    received = bool(paid_me or _RECEIVED.search(rest))
    spent = not received and bool(_SPENT.search(rest) or _ASKED_SENT.search(rest))
    movement = bool(_MOVEMENT.search(rest))
    fees = bool(_FEES.search(rest))
    if fees:
        # "How much is the transfer fee?" is a price; "total charges" is theirs.
        if not spent and not re.search(r"\btotal\b", rest):
            return None
        spent = True
    if not (received or spent or movement):
        return None
    if _HIGH.search(rest):
        measure = "highest"
    elif _LOW.search(rest):
        measure = "lowest"
    elif _COUNT.search(rest) and (movement or "times" in rest):
        measure = "count"
    elif _TOTAL.search(rest) and (received or spent or re.search(r"\b(?:how much|total)\b", rest)):
        measure = "total"
    elif re.search(r"\b(?:spending|spendings|expenses?|expenditure|income)\b", rest) and period:
        measure = "total"
    else:
        return None

    params = {"measure": measure, "direction": "all", **period}
    named = _first_listed(_NAMED_KIND, _KIND_WORDS, rest)
    kind = "fees" if fees else named.lastgroup if named else None
    if kind and not received:
        params["kind"], spent = kind, True
    if received or spent:
        params["direction"] = "received" if received else "spent"
    who, direction = _recipient(rest) if not kind or kind == "transfer" else ("", "")
    purpose = _PURPOSE.search(rest) if spent and not kind and not who else None
    if purpose and not any(w in _NOBODY for w in purpose[1].split()):
        # Shops and items are not on the ledger: the answer says so.
        params["purpose"] = purpose[1]
    if who:
        params |= {"recipient": who, "direction": direction}
    if not period:
        params["period"] = "all_time" if measure in ("highest", "lowest") or who else "this_month"
    return {"name": "money_summary", "input": params}


_LEAD = re.compile(r"^(?:(?:ok|okay|and|what about|how about|wetin about|what of|then|for|"
                   r"in|now|so)\s+)+")


def read_follow_up(text, previous) -> dict | None:
    """"And last month?" after a money question: the same question, another period."""
    if not isinstance(previous, dict):
        return None
    low = _clean(text)
    period, rest = read_period(low)
    if not period or _LEAD.sub("", rest + " ").strip() or len(low) > 60:
        return None
    kept = {k: v for k, v in previous.items()
            if k not in PERIOD_FIELDS}
    return {"name": "money_summary", "input": {**kept, **period}}


def with_period_from(text, params: dict) -> dict:
    """The model's fields, with the period read from the message when it gave none."""
    if any(params.get(k) not in (None, "") for k in PERIOD_FIELDS):
        return params
    return {**params, **read_period(_clean(text))[0]}


# --------------------------------------------------------------------------- #
# the ledger
# --------------------------------------------------------------------------- #
def _category(service: str) -> str:
    return next((key for key, prefixes, *_ in _CATEGORIES if service.startswith(prefixes)), "other")


@dataclass
class Money:
    """The customer's own payments in a period, sorted into what they were."""
    out: list
    received: list
    pending: Decimal
    own: Decimal
    fees: Decimal


def _collect(user, span: Span, *, kind=None, recipient="") -> Money:
    from wallet.models import Transaction
    from wallet.services import customer_visible_transactions

    from .people import name_score, transaction_names

    qs = (customer_visible_transactions(Transaction.objects.filter(user=user, currency="NGN"))
          .filter(Q(meta__internal_movement__isnull=True) | Q(meta__internal_movement=False))
          .filter(created__lt=span.end)
          .exclude(transaction_status=Transaction.FAILED))
    if span.start:
        qs = qs.filter(created__gte=span.start)
    wanted = _BILLS if kind == "bill" else (kind,) if kind else None
    money = Money([], [], Decimal("0"), Decimal("0"), Decimal("0"))
    for t in qs.order_by("-created").iterator():
        service = (t.service or "").strip()
        if service.lower().startswith(_BOOKKEEPING):
            continue
        settled = t.transaction_status == Transaction.SUCCESS
        category = _category(service)
        if category == "fees":
            # A refunded fee was never spent, so a refund comes off the fees.
            if settled and not recipient and (wanted is None or "fees" in wanted):
                money.fees += t.amount if t.direction == Transaction.OUT else -t.amount
            continue
        if service.startswith(_OWN_MONEY):
            if t.direction == Transaction.OUT and wanted is None and not recipient:
                money.own += t.amount
            continue
        if recipient and not name_score(recipient, transaction_names(t)):
            continue
        if t.direction == Transaction.IN:
            if settled and category != "loan":
                money.received.append(t)
        elif wanted is None or category in wanted:
            if settled:
                money.out.append(t)
            else:
                money.pending += t.amount
    money.fees = max(money.fees, Decimal("0"))
    return money


def _count(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _total(rows) -> Decimal:
    return sum((t.amount for t in rows), Decimal("0"))


def _detail(t) -> str:
    when = timezone.localtime(t.created)
    return (f"{(t.service or 'Transaction').strip()}\n"
            f"🗓️ {when:%d %b %Y, %I:%M %p}\n🔖 Ref {t.reference}")


def _choice(value, allowed, default):
    value = str(value or "").strip().lower()
    return value if value in allowed else default


def summary_text(user, params: dict) -> tuple[str, str]:
    """(the answer, the reference of the one payment it names or "")."""
    measure = _choice(params.get("measure"), MEASURES, "total")
    direction = _choice(params.get("direction"), DIRECTIONS, "all")
    kind = _choice(params.get("kind"), KINDS, None)
    who = " ".join(str(params.get("recipient") or "").split())[:40]
    if kind and direction == "all":
        direction = "spent"
    if direction == "received":
        kind = None
    span = period_span(params)
    money = _collect(user, span, kind=kind, recipient=who)
    if measure in ("highest", "lowest"):
        return _extreme_text(money, span, measure, direction, kind, who)
    if direction == "all":
        return _activity_text(money, span, who), ""
    if direction == "received":
        return _received_text(money, span, who), ""
    text = _spent_text(money, span, kind, who)
    purpose = " ".join(str(params.get("purpose") or "").split())[:30]
    if purpose and (money.out or money.fees):
        text += (f"\n\nI can't tell how much of that was for {purpose}, so this is everything "
                 "you spent.")
    return text, ""


def _about(kind, who, *, sent=True) -> str:
    return ((f" on {_SAID[kind]}" if kind and not who else "")
            + (f" {'to' if sent else 'from'} {who.title()}" if who else ""))


def _you(span: Span) -> str:
    return "You've" if span.running else "You"


def _side_notes(money: Money) -> str:
    notes = []
    if money.pending:
        notes.append(f"⏳ {_money(money.pending)} more is still processing.")
    if money.own:
        notes.append(f"{_money(money.own)} moved to your own savings or another currency "
                     "is not counted.")
    return "\n\n" + "\n".join(notes) if notes else ""


def _spent_text(money: Money, span: Span, kind, who) -> str:
    verb = "sent" if who else "spent"
    total = _total(money.out) + money.fees
    about = _about(kind, who)
    if not total:
        said = (f"You haven't {verb} anything{about} {span.label}." if span.running
                else f"You didn't {'send' if who else 'spend'} anything{about} {span.label}.")
        return said + _side_notes(money)
    head = f"📊 {_you(span)} {verb} *{_money(total)}*{about} {span.label}"
    head += f", across {_count(len(money.out), 'payment')}." if money.out else "."
    by = defaultdict(Decimal)
    for t in money.out:
        by[_category((t.service or "").strip())] += t.amount
    if money.fees:
        by["fees"] += money.fees
    lines = ""
    if len(by) > 1:
        ranked = sorted(by.items(), key=lambda x: -x[1])
        lines = "\n\n" + "\n".join(f"• {_LISTED[key]}: {_money(amount)}" for key, amount in ranked)
    return head + lines + _side_notes(money)


def _received_text(money: Money, span: Span, who) -> str:
    about = _about(None, who, sent=False)
    if not money.received:
        return (f"You haven't received anything{about} {span.label}." if span.running
                else f"You didn't receive anything{about} {span.label}.")
    return (f"📊 {_you(span)} received *{_money(_total(money.received))}*"
            f"{about} {span.label}, across {_count(len(money.received), 'payment')}.")


def _activity_text(money: Money, span: Span, who) -> str:
    out, received = _total(money.out) + money.fees, _total(money.received)
    n = len(money.out) + len(money.received)
    with_whom = f" with {who.title()}" if who else ""
    if not n and not out:
        return (f"You haven't made any transactions{with_whom} {span.label}." if span.running
                else f"You had no transactions{with_whom} {span.label}.") + _side_notes(money)
    return (f"📊 You had {_count(n, 'transaction')}{with_whom} {span.label}, "
            f"*{_money(out + received)}* in total.\n\n"
            f"• Money out: {_money(out)} ({len(money.out)})\n"
            f"• Money in: {_money(received)} ({len(money.received)})" + _side_notes(money))


def _extreme_text(money: Money, span: Span, measure, direction, kind, who) -> tuple[str, str]:
    pick = max if measure == "highest" else min
    rows = {"spent": money.out, "received": money.received}.get(
        direction, money.out + money.received)
    word = {"transfer": "transfer", "bill": "bill payment"}.get(kind) or (
        f"{_SAID[kind]} payment" if kind else "transaction")
    if direction == "received":
        word = "payment received"
    with_whom = f" with {who.title()}" if who else ""
    if not rows:
        return f"You have no {word}{with_whom} {span.label}.", ""
    t = pick(rows, key=lambda row: row.amount)
    text = (f"📊 Your {measure} {word}{with_whom} {span.label} was *{_money(t.amount)}*.\n\n"
            + _detail(t))
    if direction == "all":
        others = money.received if t in money.out else money.out
        if others:
            o = pick(others, key=lambda row: row.amount)
            side = "money out" if t in money.received else "money in"
            text += (f"\n\nYour {measure} {side} was {_money(o.amount)}: "
                     f"{(o.service or 'Transaction').strip()}, "
                     f"{timezone.localtime(o.created):%d %b}.")
    return text, t.reference


# --------------------------------------------------------------------------- #
# limits
# --------------------------------------------------------------------------- #
def _left_today(user, daily: Decimal) -> tuple[Decimal, Decimal]:
    """(sent today, what can still be sent), by the same two counts that refuse a
    transfer: ours (common.http.daily_limit_error) and the bank's own daily cap."""
    from common.http import _TRANSFER_PREFIXES, _daily_spent, _fx_ngn_spent
    from utility import wema
    from wallet.models import Wallet
    from wallet.services import bank_spent_today

    sent = _daily_spent(user, _TRANSFER_PREFIXES) + _fx_ngn_spent(user)
    left = user.daily_transfer_limit - sent
    wallet = Wallet.objects.filter(user=user).only("bank_tier", "account_number").first()
    if wallet is not None and wallet.account_number:
        cap = wema.bank_tier_limit(wallet.bank_tier or 1, "daily_spend")
        if cap is not None:
            left = min(left, cap - bank_spent_today(user))
    return sent, max(Decimal("0"), min(left, daily))


def _money_in_limits(user) -> str:
    """What the bank lets in, for an account whose tier has a ceiling on it."""
    from utility import wema
    from wallet.models import Wallet

    wallet = Wallet.objects.filter(user=user).only("bank_tier", "account_number").first()
    if wallet is None or not wallet.account_number:
        return ""
    tier = wallet.bank_tier or 1
    single, most = (wema.bank_tier_limit(tier, k) for k in ("single_inflow", "max_balance"))
    return ((f"\n• One payment coming in: up to {_whole(single)}" if single else "")
            + (f"\n• The most your account can hold: {_whole(most)}" if most else ""))


def _tier_needs(user, tier: int) -> str:
    from accounts.models import User
    from wallet.models import Wallet

    from .verification_web import tier2_ongoing

    banked = Wallet.objects.filter(user=user).exclude(account_number="").exists()
    limit = _whole(User.shown_daily_transfer_limit(tier, banked=banked))
    if tier == 2 and tier2_ongoing(user):
        return (f"*Tier 2*: up to {limit} in transfers a day. Verification is ongoing. "
                "There's nothing you need to do.")
    needs = {2: "your BVN, your NIN and a quick selfie",
             3: "your home address, which your bank checks"}[tier]
    return f"*Tier {tier}*: up to {limit} in transfers a day. You need {needs}."


_TIER3_TIMING = ("• Tier 3 (home address): it can take up to 5 days. If it isn't confirmed by "
                 "then, you can send your address again.")


def limits_text(user, topic=None) -> str:
    """The customer's limits, what an upgrade needs, or how long its check takes."""
    from accounts.views import _limit_state, tier2_claim_state, tier3_claim_state
    from common.http import unverified_error

    from .verification_web import tier2_ongoing

    topic = _choice(topic, TOPICS, "limit")
    blocked = unverified_error(user)
    ongoing = tier2_ongoing(user)
    upgrade = "Reply *8* to see where yours is." if ongoing else "Reply *8* to upgrade."
    if topic == "timing":
        now = ""
        if ongoing and tier2_claim_state(user) != "processing":
            # Past the 24 hours below, so they are not repeated.
            return ("⏳ Your Tier 2 verification is ongoing. It is taking longer than usual.\n\n"
                    f"{_TIER3_TIMING}\n\n{upgrade}")
        if ongoing:
            now = "Your Tier 2 verification is ongoing. "
        elif user.tier >= 2 and tier3_claim_state(user) == "processing":
            now = "Your address is with your bank now. "
        return (f"⏳ {now}Your bank does these checks:\n\n"
                "• Tier 2 (BVN, NIN and selfie): it can take up to 24 hours.\n"
                f"{_TIER3_TIMING}\n\nReply *8* to see where yours is.")
    if topic == "upgrade":
        if user.tier >= 3:
            return "✅ You're on *Tier 3*, the highest tier. There's nothing more to verify."
        steps = "\n\n".join(_tier_needs(user, t) for t in range(max(2, user.tier + 1), 4))
        return f"📋 You're on *Tier {user.tier}*.\n\n{steps}\n\n{upgrade}"

    state = _limit_state(user)
    daily = Decimal(state["daily_transfer_limit"])
    text = (f"📋 You're on *Tier {user.tier}*.\n\n"
            f"• One transfer: up to {_whole(Decimal(state['transaction_limit']))}\n"
            f"• Transfers in a day: up to {_whole(daily)}\n"
            f"• Airtime and bills in a day: up to {_whole(Decimal(state['daily_bill_limit']))}")
    text += _money_in_limits(user)
    if blocked:
        return f"{text}\n\n{blocked}"
    sent, left = _left_today(user, daily)
    text += (f"\n\nYou've sent {_money(sent)} today, so you can still send {_money(left)}."
             if sent else "\n\nYou haven't sent any transfer today.")
    if user.tier < 3:
        text += f"\n\n{_tier_needs(user, max(2, user.tier + 1))} {upgrade}"
    return text
