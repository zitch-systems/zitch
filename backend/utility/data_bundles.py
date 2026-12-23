"""Reading, arranging and importing the partner bank's data bundles.

The bank sells its own packages ("1.5GB+1GB YT Night - N1000 - 7days"), so those are
what we list. A package goes on sale only when its size, validity and price are all
clear, because the customer pays for what our list says and the bank delivers what
its package number says.
"""
import re
from decimal import Decimal, InvalidOperation

from django.db import transaction

_MB = {"mb": 1, "gb": 1000, "tb": 1_000_000}
_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
_SIZE = re.compile(r"(?<![\d.,])(\d+(?:\.\d+)?)\s*(mb|gb|tb)(?![a-z])", re.I)
_PERIOD = re.compile(r"(?<![\d.,])(\d+)\s*-?\s*(day|week|month|year)s?(?![a-z])", re.I)
_HOURS = re.compile(r"(?<![\d.,])(\d+)\s*-?\s*(?:hours?|hrs?)(?![a-z])", re.I)
# "N1000", "NGN 1,000", "#2000", "BoosterNGN 5000". "N30days" in the bank's list is a
# mistyped validity.
_PRICE = re.compile(r"(?:(?<![a-z\d])(?:ngn|n|₦|#)|(?<=[a-z])ngn)\s?(\d[\d,]*(?:\.\d+)?)(?!\s*-?\s*(?:day|week|month|year))(?![\d.,]*\d)", re.I)
# Data that works only at night, at weekends or in one app is not "1.5GB".
_LIMITED = re.compile(r"night|weekend|sunday|social|whats\s?app|you\s?tube|\byt\b|insta|\big\b|tik\s?tok|"
                      r"facebook|\bfb\b|twitter|netflix|showmax|stream|game|gaming|\bonly\b", re.I)
# "+ 2GB daily" is an amount for each day, not a plan that lasts one day.
_PER_DAY = re.compile(r"(\+\s*\d+(?:\.\d+)?\s*[mgt]b)\s+daily\b", re.I)
# Part of a campus plan works only at some universities; broadband plans are for routers.
_FOR_SOME = re.compile(r"campus|broadband|\brouter|\bmi-?fi\b", re.I)
# These also move the customer's line to another tariff.
_MOVES_TARIFF = re.compile(r"\b(?:move|migrat\w*|switch\w*)\b", re.I)

#: The prefix of our own code for a plan that came from the bank's list.
PLAN_PREFIX = "wema:"


def sizes(text) -> list:
    """Every data size written in the text, in MB. '1.5GB' is 1500 and never 15GB."""
    # "3GBNight": the unit runs into the next word.
    text = re.sub(r"(?i)(?<=\d)(\s*[mgt]b)(?=[a-z])", r"\1 ", str(text or ""))
    return [Decimal(n) * _MB[unit.lower()] for n, unit in _SIZE.findall(text)]


def without_sizes(text) -> str:
    """The text with its data sizes removed, to read the other numbers in it."""
    return _SIZE.sub(" ", str(text or ""))


def days(text) -> set:
    """Every validity written in the text, in days ('30 days', '1 Month', 'weekly')."""
    text = str(text or "").lower()
    found = {int(n) * _DAYS[unit.lower()] for n, unit in _PERIOD.findall(text)}
    found |= {int(n) // 24 for n in _HOURS.findall(text) if int(n) and int(n) % 24 == 0}
    return found | {n for word, n in (("daily", 1), ("weekly", 7), ("monthly", 30)) if word in text}


def _tidy(name: str, network: str, price: Decimal) -> str:
    """The bank's name without its price, validity and network, evenly spaced."""
    text = _PRICE.sub(" ", " ".join(name.split()))
    if price == int(price):  # also a bare one: "3.4GB (Special) - 1500 - 7days"
        text = re.sub(rf"(?i)(?<![\d.,])(?:{int(price)}|{int(price):,})(?:\.0+)?(?![\d.,]*\d)(?!\s*[a-z])", " ", text)
    text = _HOURS.sub(" ", _PERIOD.sub(" ", re.sub(r"(?i)(?<![a-z\d])n(?=\d+\s*-?\s*(?:day|week|month|year))", "", text)))
    text = re.sub(rf"(?i)\b(?:{re.escape(network)}|daily|weekly|monthly)\b", " ", text)
    text = re.sub(r"(?i)(\d)\s*(mb|gb|tb)(?![a-z])", lambda m: m[1] + m[2].upper(), text)
    text = re.sub(r"(?i)(\d)\s*(mb|gb|tb)(?=[a-z])", lambda m: f"{m[1]}{m[2].upper()} ", text)
    text = re.sub(r"\s*\+\s*", " + ", text)
    text = re.sub(r"\s*\(\s*", " (", re.sub(r"\s*\)", ")", text)).replace("()", " ")
    text = re.sub(r"(?:\s+[-–|,/:]+)+(?=\s|$)", " ", text)
    return " ".join(text.split()).strip(" -–|,/:+")


def _fit(name: str, limit: int) -> str:
    """Shorten on a whole part, and say that there is more."""
    while len(name) > limit:
        head = name.removesuffix(" + more")
        if " + " not in head:
            return ""
        name = head.rsplit(" + ", 1)[0] + " + more"
    return name


def read_package(row: dict, network: str):
    """(plan fields, "") for a bank package we can describe truthfully, or (None, why not)."""
    raw = _PER_DAY.sub(r"\1 a day", str(row.get("name") or ""))
    said = _PER_DAY.sub(r"\1 a day", str(row.get("description") or ""))
    code = str(row.get("code") or "").strip()
    if not (code.isascii() and code.isdecimal() and int(code) > 0):
        return None, "no package number"
    try:
        price = Decimal(str(row.get("amount")).replace(",", "")).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None, "no price"
    if not 0 < price <= 1_000_000:
        return None, "no usable price"
    named = {Decimal(p.replace(",", "")) for p in _PRICE.findall(raw)}
    if named and price not in named:
        return None, "its name gives another price"
    described = {Decimal(p.replace(",", "")) for p in _PRICE.findall(said)}
    if described and price not in described:
        return None, "its description gives another price"

    stated = str(row.get("validity") or "").strip()
    lasts = {int(stated)} if stated.isdecimal() else days(stated)
    in_name = days(raw)
    lasts = lasts or in_name
    if len(lasts) != 1 or 0 in lasts:
        return None, "validity is not clear"
    if in_name and not lasts <= in_name:
        return None, "its name gives another validity"
    if days(said) and not lasts <= days(said):
        return None, "its description gives another validity"

    if _MOVES_TARIFF.search(raw):
        return None, "changes the customer's tariff"
    if _FOR_SOME.search(f"{raw} {said}"):
        return None, "only for campuses or routers"
    name = _tidy(raw, network, price)
    main = re.split(r" \+ | \(", name, maxsplit=1)[0]
    if len(sizes(main)) != 1:
        return None, "size is not clear"
    if _LIMITED.search(main):
        return None, "only for certain apps or times"
    size = _SIZE.search(main)
    label = " ".join((main[:size.start()] + " " + main[size.end():]).split()).strip(" -–|,/:")
    if label:  # "Binge 1.5GB" -> "1.5GB (Binge)": the size always comes first.
        rest = name[len(main):].strip()
        name = f"{size[0]} ({label})" + (f" {rest}" if rest else "")
    name = _fit(name, 60)
    if not name:
        return None, "name is too long to show"
    length = lasts.pop()
    return {"name": name, "validity": f"{length} day{'' if length == 1 else 's'}",
            "price": price, "wema_code": code}, ""


def import_network(network: str, label: str, rows: list, *, dry: bool = False):
    """Put this network's bank packages on sale. Returns (offered, left out).

    Only what the bank sells is touched: ``active`` stays the operator's own switch,
    so a plan turned off in the admin is not turned back on by the next import. A plan
    the bank no longer lists loses its package number, which takes it off sale.
    """
    from . import vtpass
    from .models import DataPlan

    plans, left_out, seen = {}, [], {}
    for row in rows:
        plan, why = read_package(row, label)
        if plan:
            key = f"{PLAN_PREFIX}{network}:{plan['wema_code']}"
            shown = (plan["name"].lower(), plan["validity"], plan["price"])
            if key in plans:
                why = "package number is repeated"
            elif shown in seen:
                why = f"same as {seen[shown]}"
            else:
                plans[key], seen[shown] = plan, plan["wema_code"]
        if why:
            left_out.append((row, why))
    if plans and not dry:
        with transaction.atomic():
            for key, plan in plans.items():
                DataPlan.objects.update_or_create(
                    plan_code=key, defaults={**plan, "network": network, "plan_type": "1"})
            DataPlan.objects.filter(network=network).exclude(plan_code__in=plans).exclude(
                plan_code__startswith=vtpass.PLAN_PREFIX).exclude(wema_code="").update(wema_code="")
    return list(plans.values()), left_out


#: How long a plan lasts, in the order the lists show them.
PERIODS = ("monthly", "weekly", "daily", "longer")


def period(validity) -> str:
    """Which of PERIODS a plan belongs to; '' when its validity is not clear."""
    found = days(validity)
    if not found:
        return ""
    longest = max(found)
    return ("daily" if longest <= 3 else "weekly" if longest <= 14
            else "monthly" if longest <= 31 else "longer")


def arrange(plans) -> list:
    """30-day plans first, then weekly, daily and longer ones, each from the cheapest."""
    order = {name: i for i, name in enumerate(PERIODS)}
    return sorted(plans, key=lambda p: (order.get(period(p.validity), len(PERIODS)), p.price, p.pk))


def short_list(plans, limit: int) -> list:
    """The plans for a picker with room for only ``limit``: half monthly, the rest
    weekly and daily, the cheapest of each and one per price (the largest)."""
    plans = arrange(plans)
    if len(plans) <= limit:
        return plans
    groups = {}
    for plan in plans:
        best = groups.setdefault(period(plan.validity), {})
        size = (sizes(plan.name) or [0])[0]
        if plan.price not in best or size > best[plan.price][0]:
            best[plan.price] = (size, plan)
    queues = {name: [plan for _, plan in best.values()] for name, best in groups.items()}
    share = {"monthly": limit // 2, "weekly": limit // 4, "daily": limit // 4}
    picked = [plan for name, n in share.items() for plan in queues.get(name, [])[:n]]
    spare = [plan for name in (*PERIODS, "") for plan in queues.get(name, [])[share.get(name, 0):]]
    return arrange((picked + spare)[:limit])
