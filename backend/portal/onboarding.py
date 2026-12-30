"""Where each new WhatsApp number is in signing up, read from real rows.

Words and dates only: no BVN, NIN, address, PIN hash, deposit amount or anything
typed by someone who did not finish leaves here. A fixed number of queries."""
from datetime import datetime, time, timedelta, timezone as dt_timezone

from django.db.models import BooleanField, ExpressionWrapper, Max, Min, Q
from django.utils import timezone

from accounts.kyc_steps import kyc_steps
from accounts.models import User
from common.phones import normalize_nigerian_mobile
from wallet.models import (CustomerNotice, Transaction, Wallet, WemaFaceSession,
                           WemaProvisioningAttempt)
from whatsapp.how_to_video import asked_to_stop
from whatsapp.models import (PendingAction, SignupFormStart, SignupReminder, WaMessageLog,
                             WaOnboarding, WhatsAppLink)
from whatsapp.reply_facts import ERASED_MARK, FORM_SENT_LINE
from whatsapp.signup_web import ACTION_TYPE, TICKS_TEXT

from .attention import REAL, SIGN_IN_STEPS
from .filters import LAGOS, InvalidFilter, customer_matches

MAX_DAYS, DEFAULT_DAYS = 92, 30
#: Unfinished and quiet this long is "Gone quiet"; before that, "In progress".
QUIET = timedelta(hours=24)
#: A number that first wrote this long after its account was opened had one already.
ALREADY = timedelta(minutes=5)

#: The steps a sign-up goes through, in order. Drop-off is counted along these.
LINE = ("wrote", "chose", "details", "phone", "pin", "opened", "bvn", "account", "finished")
#: Counted on their own: they can come before or after a first deposit.
APART = ("address", "tier2_sent", "tier2")
LABELS = {
    "wrote": "Wrote in", "chose": "Chose Create account", "details": "Details entered",
    "phone": "Phone confirmed", "pin": "PIN chosen", "opened": "Sign-up page opened",
    "bvn": "BVN sent to the bank",
    "account": "Account number ready", "finished": "Sign-up finished",
    "address": "Address given", "tier2_sent": "Tier 2 sent", "tier2": "Tier 2 confirmed",
    "deposit": "First deposit",
}
STATES = {"finished": "Finished", "stopped": "Gone quiet", "active": "In progress"}
#: The marks the sign-up page keeps on its link (whatsapp/signup_web._mark).
AT = {"handoff": "Moving to Chrome", "bvn": "BVN", "bvn_code": "Bank's SMS code",
      "bvn_face": "Bank's face check", "nin": "NIN", "face": "Face check", "address": "Address",
      "pin": "PIN"}
PROBLEMS = {"bank": "Bank not answering", "refused": "Not accepted", "limit": "Too many tries",
            "existing": "Bank already has an account for this BVN",
            "wait": "Account number not ready", "off": "Not available", "closed": "Link had closed"}
REMINDERS = {"sent": "Sent", "not_sent": "Not sent", "could_not_send": "Could not send",
             "trying_again": "Trying again"}


def _period(f) -> tuple:
    today = timezone.now().astimezone(LAGOS).date()
    last = f.end.date() if f.end else today
    first = f.start.date() if f.start else last - timedelta(days=DEFAULT_DAYS - 1)
    if first > last:
        raise InvalidFilter("Choose a start date up to today.")
    if (last - first).days >= MAX_DAYS:
        raise InvalidFilter(f"Choose up to {MAX_DAYS} days.")
    return first, last


def _local(msisdn: str) -> str:
    return "0" + msisdn[3:] if msisdn.startswith("234") else msisdn


def _new_numbers(first, last) -> dict:
    """{msisdn: (first, last)} for numbers whose first message of their own is in
    the period. Looks only at numbers that wrote in it, not the whole log."""
    start = datetime.combine(first, time.min, tzinfo=LAGOS)
    end = datetime.combine(last, time.min, tzinfo=LAGOS) + timedelta(days=1)
    wrote = WaMessageLog.objects.filter(REAL).order_by()
    inside = wrote.filter(created__gte=start, created__lt=end).values("msisdn")
    rows = wrote.filter(msisdn__in=inside).values("msisdn").annotate(
        first=Min("created"), last=Max("created"))
    return {r["msisdn"]: (r["first"], r["last"]) for r in rows if start <= r["first"] < end}


def _users(numbers) -> dict:
    """{msisdn: facts} by the active link, else by the account's phone number."""
    linked = dict(WhatsAppLink.objects.filter(
        status=WhatsAppLink.ACTIVE, wa_msisdn__in=numbers).values_list("wa_msisdn", "user_id"))
    by_phone = {}
    for number in numbers:
        if number not in linked:
            for form in (_local(number), number, f"+{number}"):
                by_phone[form] = number

    def given(rule):
        return ExpressionWrapper(rule, output_field=BooleanField())

    facts = User.objects.filter(
        Q(pk__in=linked.values()) | Q(phone__in=by_phone)).annotate(
        has_signup_pin=given(~Q(signup_pin="")), has_pin=given(~Q(transaction_pin="")),
        has_address=given(~Q(address=""))).values(
        "pk", "phone", "first_name", "last_name", "username", "date_joined",
        "onboarded_via_whatsapp", "phone_verified", "bvn_verified", "nin_verified",
        "face_verified", "tier", "tier2_review", "has_signup_pin", "has_pin", "has_address")
    by_pk, out = {}, {}
    for u in facts:
        by_pk[u["pk"]] = u
        if u["phone"] in by_phone:
            out[by_phone[u["phone"]]] = u
    out.update({number: by_pk[pk] for number, pk in linked.items() if pk in by_pk})
    return out


def _visits(ids) -> dict:
    """{user: when the sign-up page was first opened, and where it stopped}. A newer
    link nobody opened does not hide the older one they used. Links sent before
    30 Dec 2026 carry no mark, so their customers are left out."""
    out = {}
    for pk, opened, at, problem in PendingAction.objects.filter(
            action_type=ACTION_TYPE, user_id__in=ids).order_by("created", "pk").values_list(
            "user_id", "payload__opened_at", "payload__at", "payload__problem"):
        if opened is None:
            continue
        row = out.setdefault(pk, {"opened": None, "at": "", "problem": ""})
        if opened:
            row.update(opened=row["opened"] or datetime.fromtimestamp(
                opened, dt_timezone.utc).isoformat(),
                at=AT.get(at, ""), problem=PROBLEMS.get(problem, ""))
    return out


def _cohort(numbers) -> tuple:
    """Each new number's step, and how many were left out as old customers."""
    users = _users(list(numbers))
    ids = [u["pk"] for u in users.values()]
    pending = WaOnboarding.objects.filter(msisdn__in=numbers)
    steps = dict(pending.values_list("msisdn", "step"))
    # Presence only: what was typed is never loaded.
    named = set(pending.filter(payload__has_key="first_name").values_list("msisdn", flat=True))
    confirmed = set(pending.filter(payload__phone_verified_flow=True)
                    .values_list("msisdn", flat=True))
    log = WaMessageLog.objects.filter(msisdn__in=numbers).order_by()
    form_sent = set(log.filter(direction=WaMessageLog.OUT, text__contains=FORM_SENT_LINE)
                    .values_list("msisdn", flat=True).distinct())
    # Traces only an account leaves. With none now, it was erased or unlinked.
    # The ticks open the card with the Continue button (signup_web.hand_over).
    done = TICKS_TEXT.rsplit("\n", 1)[0]
    had_account = set(log.filter(
        (Q(direction=WaMessageLog.OUT) & (Q(text__contains=done) | Q(text=ERASED_MARK)))
        | Q(wa_message_id__startswith="flowexec-")
        | (Q(direction=WaMessageLog.IN) & ~Q(intent_json={})))
        .values_list("msisdn", flat=True).distinct())
    tried = set()
    for model in (WemaProvisioningAttempt, WemaFaceSession):
        tried |= set(model.objects.filter(user_id__in=ids).values_list("user_id", flat=True))
    accounts = set(Wallet.objects.filter(user_id__in=ids).exclude(account_number="")
                   .values_list("user_id", flat=True))
    deposits = dict(Transaction.objects.filter(
        user_id__in=ids, direction=Transaction.IN, transaction_status=Transaction.SUCCESS)
        .order_by().values("user_id").annotate(at=Min("created")).values_list("user_id", "at"))

    visits = _visits(ids)
    people, existing, unlinked = {}, 0, 0
    for number, (first, last) in numbers.items():
        u = users.get(number)
        step = steps.get(number)
        if u is not None:
            if not u["onboarded_via_whatsapp"] or u["date_joined"] < first - ALREADY:
                existing += 1
                continue
        elif step in SIGN_IN_STEPS:
            existing += 1
            continue
        elif step is None and number in had_account:
            unlinked += 1
            continue
        u_ = u or {}
        pk = u_.get("pk")
        done = (
            True,
            number in form_sent or step is not None or u is not None,
            u is not None or number in named,
            bool(u_.get("phone_verified")) or number in confirmed,
            bool(u_.get("has_signup_pin") or u_.get("has_pin")),
            bool(visits.get(pk, {}).get("opened")),
            bool(u_.get("bvn_verified") or u_.get("nin_verified") or pk in tried),
            pk in accounts,
            bool(u_.get("has_pin")),
        )
        stage = max(i for i, reached in enumerate(done) if reached)
        finished = LINE[stage] == "finished"
        people[number] = {
            "user": u, "stage": stage, "first": first, "last": last,
            "visit": None if finished else visits.get(pk),
            "address": bool(u_.get("has_address")),
            "tier2_sent": bool(u_.get("face_verified")
                               or u_.get("tier2_review") in ("pending", "rejected")),
            "tier2": bool(u_.get("face_verified") or u_.get("tier", 0) >= 2),
            "deposit": finished and pk in deposits,
        }
    return people, existing, unlinked


def _funnel(people) -> list:
    total = len(people)
    rows, before = [], None

    def row(key, count, drop):
        return {"key": key, "label": LABELS[key], "count": count,
                "pct": round(100 * count / total, 1) if total else 0.0, "drop": drop}

    for i, key in enumerate(LINE):
        count = sum(1 for p in people.values() if p["stage"] >= i)
        rows.append(row(key, count, 0 if before is None else before - count))
        before = count
    for key in APART:
        rows.append(row(key, sum(1 for p in people.values() if p[key]), None))
    deposits = sum(1 for p in people.values() if p["deposit"])
    rows.append(row("deposit", deposits, before - deposits))
    return rows


def _rows(found, people) -> list:
    """The page's rows. The reads here are for these customers only."""
    ids = [people[n]["user"]["pk"] for n in found if people[n]["user"]]
    customers = list(User.objects.filter(pk__in=ids).defer(
        "password", "transaction_pin", "signup_pin"))
    kyc = kyc_steps(customers)
    reminders = {r.user_id: r for r in SignupReminder.objects.filter(user_id__in=ids)}
    # Sent before there was an account. A row without a try is only the form's own.
    forms = {r.msisdn: r for r in SignupFormStart.objects.filter(msisdn__in=found, attempts__gt=0)}
    ready = dict(CustomerNotice.objects.filter(user_id__in=ids, kind=CustomerNotice.ACCOUNT_READY)
                 .order_by().values("user_id").annotate(at=Min("created"))
                 .values_list("user_id", "at"))
    out = []
    for number in found:
        p = people[number]
        u = p["user"]
        pk = u["pk"] if u else None
        step = "deposit" if p["deposit"] else LINE[p["stage"]]
        checks = kyc.get(pk, {}).get("steps", [])
        sent = reminders.get(pk) if u else forms.get(number)
        reminder = ("not_sent" if sent is None
                    else "sent" if sent.sent_at
                    else "trying_again" if sent.next_attempt_at else "could_not_send")
        name = ""
        if u and u["has_pin"]:      # a name is shown only once sign-up is finished
            name = f"{u['first_name']} {u['last_name']}".strip() or u["username"]
        out.append({
            "msisdn": number, "user_id": pk, "user": name or None,
            "step": step, "stepLabel": LABELS[step],
            "state": p["state"], "stateLabel": STATES[p["state"]],
            "first": p["first"].isoformat(), "last": p["last"].isoformat(),
            "accountReady": ready[pk].isoformat() if pk in ready else None,
            "reminder": {"state": reminder, "label": REMINDERS[reminder],
                         "at": sent.sent_at.isoformat() if sent and sent.sent_at else None},
            "missing": [c["step"] for c in checks
                        if c["step"] != "BVN" and c["state"] in ("none", "rejected")]
            if step == "account" else [],
            "visit": p["visit"],
            "kycSteps": checks,
        })
    return out


def report(f) -> dict:
    wanted = f.choice("step", (*LINE, "deposit"))
    state = f.choice("state", tuple(STATES))
    first, last = _period(f)
    people, existing, unlinked = _cohort(_new_numbers(first, last))
    now = timezone.now()
    for p in people.values():
        p["state"] = ("finished" if LINE[p["stage"]] == "finished"
                      else "stopped" if p["last"] <= now - QUIET else "active")

    # Those who said stop stay in the funnel counts, but are not to be followed up.
    stopped = asked_to_stop(people)
    found = [n for n in people if n not in stopped]
    if wanted:
        found = [n for n in found
                 if ("deposit" if people[n]["deposit"] else LINE[people[n]["stage"]]) == wanted]
    if state:
        found = [n for n in found if people[n]["state"] == state]
    if f.q:
        phone = normalize_nigerian_mobile(f.q)
        digits = phone[1:] if phone else f.q.lstrip("+")
        # Names match only customers who finished: a typed name is not searchable.
        by_name = set(customer_matches(f.q).exclude(transaction_pin="")
                      .values_list("pk", flat=True))
        found = [n for n in found if digits in n
                 or (people[n]["user"] and people[n]["user"]["pk"] in by_name)]
    found.sort(key=lambda n: (-people[n]["last"].timestamp(), n))
    size = f.size or 50
    page = min(f.page, max(1, (len(found) + size - 1) // size))
    return {
        "from": first.isoformat(), "to": last.isoformat(),
        "funnel": _funnel(people), "existing": existing, "unlinked": unlinked,
        "not_recorded": sum(1 for p in people.values()
                            if LINE[p["stage"]] == "pin" and p["visit"] is None),
        "rows": _rows(found[(page - 1) * size:page * size], people),
        "total": len(found), "page": page, "page_size": size,
    }
