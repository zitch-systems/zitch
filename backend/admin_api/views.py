"""Operator portal API (`/api/admin/`).

Read endpoints aggregate the real Django models into the shape the React portal
(`static/console/portal/*.jsx`) consumes; write endpoints mutate state behind
the server-side RBAC matrix and append to the immutable AuditLog. The portal is
served same-origin from `/portal/`, so these are plain bearer-token JSON calls
(no cookies / CSRF).
"""
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from common.http import fail, id_field, ok, parse_json_object, resolve_token, text_field
from common.phones import whatsapp_number
from common.ratelimit import ratelimit

from .auth import ROLES, staff_endpoint, staff_role, audit, CAN

log = logging.getLogger("zitch")

# Capabilities surfaced to the portal so its UI can gate consistently with the
# server (the server remains the real gate via @staff_endpoint perm=...).
PERMS_MATRIX = [
    {"perm": "View dashboards & logs", "super_admin": True, "finance": True, "support": True, "read_only": True},
    {"perm": "Reply / handover WhatsApp chats", "super_admin": True, "finance": False, "support": True, "read_only": False},
    {"perm": "Send broadcasts", "super_admin": True, "finance": False, "support": True, "read_only": False},
    {"perm": "Refund / credit / requery / flag transactions", "super_admin": True, "finance": True, "support": False, "read_only": False},
    {"perm": "Edit FX margin & corridors", "super_admin": True, "finance": True, "support": False, "read_only": False},
    {"perm": "Freeze users / review KYC", "super_admin": True, "finance": True, "support": False, "read_only": False},
    {"perm": "AI kill switch & system settings", "super_admin": True, "finance": False, "support": False, "read_only": False},
    {"perm": "Manage team & roles", "super_admin": True, "finance": False, "support": False, "read_only": False},
]

# Known runtime settings + human descriptions (merged with live SystemSetting rows).
# Only settings some code reads. Four more (wa_pin_max_attempts,
# fx_quote_ttl_seconds, cny_settlement_enabled, broadcast_marketing_optin_only)
# were listed and writable, but nothing consumed them, so a change was audited
# and had no effect.
SETTING_DEFS = [
    # "false" because that is what the runtime actually reads: every consumer calls
    # SystemSetting.get_bool("ai_enabled_global", False). Advertising "true" here
    # showed operators an AI layer that was switched off, which is how the channel
    # spent so long answering natural language with "Sorry, I didn't get that" while
    # this console reported it as live.
    ("ai_enabled_global", "false", "Master switch for the WhatsApp AI intent layer. Off ⇒ channel is fully menu-driven."),
    ("wa_reauth_idle_minutes", "1440", "Minutes after a PIN before WhatsApp asks for it again to show a balance or history. Payments always ask. 0 disables."),
    ("fx_margin_bps", "0", "Margin (basis points) added over the provider rate on every conversion quote."),
]

# Type + range constraints per setting key. A runtime setting drives money math
# (fx_margin_bps) and security behaviour (the re-auth window, the AI kill
# switch), so an operator can't write a value the consumers can't parse — a
# non-numeric fx_margin_bps would raise mid-quote.
_BOOL_SETTINGS = {"ai_enabled_global"}
_INT_SETTINGS = {
    "fx_margin_bps": (0, 1000),          # ≤10% margin
    "wa_reauth_idle_minutes": (0, 1440),  # 0 = off, up to a day
}


def _clean_setting_value(key: str, value):
    """Coerce + validate a SystemSetting write by key type.

    Returns ``(cleaned_str, None)`` on success or ``(None, error)`` — bool keys
    normalise to ``"true"``/``"false"``; int keys must parse and sit in range;
    any other allow-listed key is stored as its trimmed string."""
    if key in _BOOL_SETTINGS:
        s = str(value).strip().lower()
        if s in ("true", "1", "yes", "on"):
            return "true", None
        if s in ("false", "0", "no", "off"):
            return "false", None
        return None, "Value must be true or false"
    if key in _INT_SETTINGS:
        lo, hi = _INT_SETTINGS[key]
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError):
            return None, "Value must be a whole number"
        if not lo <= n <= hi:
            return None, f"Value must be between {lo} and {hi}"
        return str(n), None
    return str(value).strip(), None


def _ms(dt) -> int | None:
    """Epoch milliseconds (the portal revives these into JS Dates)."""
    return int(dt.timestamp() * 1000) if dt else None


def _num(d) -> float:
    try:
        return float(d)
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------------------- #
# Serializers — map real models to the portal's ZADM shape.
# --------------------------------------------------------------------------- #
def _kyc_label(u) -> str:
    if u.face_verified:
        return "face"
    if u.nin_verified:
        return "nin"
    if u.bvn_verified:
        return "bvn"
    return "pending"


def _wallets_by_user(user_ids=None) -> dict:
    """Balance map keyed by user id. Pass ``user_ids`` to scope the query —
    the single-user / search endpoints were scanning every wallet row in the
    database to serve a handful of rows."""
    from wallet.models import CurrencyWallet, Wallet

    wallets = Wallet.objects.all() if user_ids is None else Wallet.objects.filter(user_id__in=user_ids)
    cwallets = (CurrencyWallet.objects.all() if user_ids is None
                else CurrencyWallet.objects.filter(user_id__in=user_ids))
    out: dict[int, dict] = {}
    from wallet.services import customer_ngn_total
    for w in wallets:
        out.setdefault(w.user_id, {"NGN": 0, "USD": 0, "GBP": 0, "CAD": 0})
        out[w.user_id]["NGN"] = _num(customer_ngn_total(w))
    for cw in cwallets:
        out.setdefault(cw.user_id, {"NGN": 0, "USD": 0, "GBP": 0, "CAD": 0})
        out[cw.user_id][cw.currency] = _num(cw.balance)
    return out


def _wa_by_user(user_ids=None) -> dict:
    from whatsapp.models import WhatsAppLink

    links = (WhatsAppLink.objects.all() if user_ids is None
             else WhatsAppLink.objects.filter(user_id__in=user_ids))
    out: dict[int, dict] = {}
    for link in links:
        # Prefer an active link for the user's headline WA status.
        cur = out.get(link.user_id)
        if cur is None or link.status == WhatsAppLink.ACTIVE:
            out[link.user_id] = {
                "wa": link.status if link.status == WhatsAppLink.ACTIVE else "pending",
                "aiEnabled": link.ai_enabled,
                "marketingOptIn": link.marketing_opt_in,
            }
    return out


def _user_row(u, wallets, wa) -> dict:
    w = wa.get(u.id, {})
    return {
        "id": f"u_{u.id}",
        "uid": u.id,
        "name": (u.get_full_name() or u.username or u.phone or "—").strip(),
        "phone": u.phone or "",
        "email": u.email or "",
        "kyc": _kyc_label(u),
        "tier": u.tier,
        "status": "active" if u.is_active else "frozen",
        "joined": timezone.localtime(u.date_joined).strftime("%b %Y") if u.date_joined else "—",
        "wa": w.get("wa", "none"),
        "aiEnabled": w.get("aiEnabled", False),
        "marketingOptIn": w.get("marketingOptIn", False),
        "wallets": wallets.get(u.id, {"NGN": 0, "USD": 0, "GBP": 0, "CAD": 0}),
    }


_TYPE_KEYWORDS = [
    ("transfer", "transfer"), ("top-up", "fund"), ("funding", "fund"), ("fund", "fund"),
    ("convert", "fx"), ("airtime", "airtime"), ("data", "data"), ("cable", "cable"),
    ("tv", "cable"), ("electric", "electricity"), ("card", "card"), ("loan", "loan"),
    ("sav", "savings"), ("bet", "betting"), ("exam", "exams"),
]


def _txn_type(service: str) -> str:
    s = (service or "").lower()
    for kw, t in _TYPE_KEYWORDS:
        if kw in s:
            return t
    return "other"


_STATUS_MAP = {"Successful": "success", "Pending": "pending", "Failed": "failed"}


_REVIEW_UNSET = object()


def _transaction_review(t) -> tuple[bool, str, str]:
    """Return the customer-safe review state for one ledger row.

    A provider conflict is not a terminal success merely because the original
    ledger status predates the conflicting evidence.  Keep the public/operator
    row conservative while exposing only a short reason code -- never provider
    payloads or credentials.
    """
    from wallet.review_state import transaction_review_map

    review = transaction_review_map([t]).get(t.pk)
    return (True, review[0], review[1]) if review else (False, "", "")


def _txn_row(t, name_by_id, review=_REVIEW_UNSET) -> dict:
    from wallet.services import is_bank_payout, is_vas_purchase

    meta = t.meta or {}
    if review is _REVIEW_UNSET:
        under_review, review_kind, review_reason = _transaction_review(t)
    else:
        under_review = review is not None
        review_kind, review_reason = review if review else ("", "")
    status = ("under_review" if under_review else
              "flagged" if meta.get("flagged") else
              _STATUS_MAP.get(t.transaction_status, "pending"))
    signed = _num(t.amount) if t.direction == t.IN else -_num(t.amount)
    return {
        "id": t.reference,
        "uid": t.user_id,
        "user": name_by_id.get(t.user_id, f"user {t.user_id}"),
        "type": _txn_type(t.service),
        "channel": meta.get("channel", "app"),
        "desc": t.service,
        "amt": signed,
        "cur": t.currency or "NGN",
        "fee": _num(meta.get("fee", 0)),
        "status": status,
        "underReview": under_review,
        "reviewKind": review_kind,
        "reviewReason": review_reason,
        "time": _ms(t.created),
        # Only provider-timeout PENDING purchases can be requeried (same rule
        # as the reconcile cron / the ops portal).
        "canRequery": bool(
            t.transaction_status == t.PENDING
            and meta.get("reconcile")
            and not under_review
            and is_vas_purchase(t)
            and not is_bank_payout(t)
        ),
        "flagged": bool(meta.get("flagged")),
    }


def _txn_rows(rows, name_by_id) -> list[dict]:
    from wallet.review_state import transaction_review_map

    materialized = list(rows)
    reviews = transaction_review_map(materialized)
    return [_txn_row(row, name_by_id, reviews.get(row.pk))
            for row in materialized]


def _corridor_enabled(ccy: str) -> bool:
    """Live corridor state: the same SystemSetting the FX settlement path
    checks (wallet.forex). CNY is settlement-blocked in code regardless."""
    from whatsapp.models import SystemSetting

    if ccy == "CNY":
        return False
    return SystemSetting.get(f"fx_corridor_{ccy.lower()}_enabled", "true") != "false"


def _loan_row(l, name) -> dict:
    from loans.models import Loan

    overdue = l.status == Loan.ACTIVE and l.due_date and l.due_date < timezone.now()
    return {
        "id": f"ln_{l.id}", "ref": l.reference, "user": name, "amt": _num(l.principal),
        "tenor": f"{l.tenure_days} days", "rate": "4.5%/mo",
        "status": ("overdue" if overdue else l.status),
        "due": timezone.localtime(l.due_date).strftime("%b %d, %Y") if l.due_date else "—",
        "outstanding": _num(l.outstanding),
    }


def _saving_row(s, name) -> dict:
    return {
        "id": f"sv_{s.id}", "user": name, "principal": _num(s.principal),
        "rate": f"{_num(s.rate) * 100:.0f}% p.a.", "start": timezone.localtime(s.created).strftime("%b %d, %Y"),
        "maturity": timezone.localtime(s.matures_at).strftime("%b %d, %Y") if s.matures_at else "—",
        "status": ("paid" if s.paid_out else s.status), "payout": _num(s.maturity_value),
    }


def _issued_card_provider(card) -> str:
    """Bind card controls to the backend that issued this exact card."""
    from cards.models import CardIssuance
    from utility.providers import card_provider

    try:
        provider = card.issuance.provider
    except (CardIssuance.DoesNotExist, AttributeError):
        provider = ""
    return provider if provider in {"wema", "issuer"} else card_provider()


def _card_row(c, name) -> dict:
    from utility.providers import card_capabilities

    provider = _issued_card_provider(c)
    return {
        "id": f"cd_{c.id}", "cid": c.id, "user": name, "last4": c.last4,
        "cur": "NGN", "bal": _num(c.balance), "status": c.status, "spend30": 0,
        "provider": provider, "capabilities": card_capabilities(provider),
    }


def _audit_row(a) -> dict:
    return {
        "actor": a.actor_id or a.actor_type, "role": a.actor_type, "action": a.action,
        "target": a.target, "before": a.before, "after": a.after, "t": _ms(a.created),
    }


_WEBHOOK_SOURCES = {"whatsapp": "Meta WA", "mono": "Mono"}


def _webhook_rows(limit=40) -> list:
    """Inbound-callback history from WebhookEvent, the table every callback is
    recorded in, refused ones included. Nothing writes "webhook.*" audit rows,
    so reading those gave an empty list with a hard-coded "verified" label."""
    from whatsapp.models import WebhookEvent

    rows = []
    for w in WebhookEvent.objects.order_by("-created")[:limit]:
        src_key = w.source.split(".", 1)[0]
        rows.append({
            "src": _WEBHOOK_SOURCES.get(src_key, w.source.replace("_", " ").replace(".", " · ").title()),
            "event": w.action or w.outcome, "ref": w.reference,
            "sig": "verified" if w.verified else w.outcome,
            "code": w.http_status, "time": _ms(w.created), "note": w.source,
        })
    return rows


_RECON_RUNS = {"recon.vas_run": "zitch-reconcile-wema", "recon.maturities_run": "zitch-maturities",
               "recon.wema_run": "zitch-reconcile-wema"}


def _recon_rows(limit=20) -> list:
    """Reconciliation history from the audit trail (recon.* entries)."""
    from whatsapp.models import AuditLog

    rows = []
    for a in AuditLog.objects.filter(action__startswith="recon.")[:limit]:
        after = a.after if isinstance(a.after, dict) else {}
        fixed = int(after.get("settled") or after.get("paid_out") or 0)
        rows.append({
            "run": _RECON_RUNS.get(a.action, a.action),
            "time": timezone.localtime(a.created).strftime("%b %d, %H:%M"),
            "checked": int(after.get("checked", fixed)), "mismatches": fixed,
            "fixed": fixed, "status": "done",
            "note": f"by {a.actor_id}" if a.actor_type == "admin" and a.actor_id else "",
        })
    return rows


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
# csrf_exempt is required here as on every other portal endpoint (the portal is
# a bearer-token API with no session cookie — CSRF doesn't apply, and without
# the exemption Django's middleware 403s the login POST itself). The other
# endpoints inherit it from @staff_endpoint; login authenticates, so it can't.
@csrf_exempt
@ratelimit("admin_login", limit=10, window=300)
def login(request):
    """POST /api/admin/login {username|email, password} -> {token, role, name, email}

    Requires ``is_staff``. Reuses the app's AccessToken so the same TTL/expiry
    rules apply. One generic 401 for bad credentials and for a non-staff account's
    right password alike (see below).
    """
    if request.method != "POST":
        return fail("Method not allowed", status=405)
    data, error = parse_json_object(request, limit=64 * 1024)
    if error is not None:
        return error

    from accounts.models import AccessToken, User
    from common.http import mask_pii
    from common.ratelimit import (
        clear_login_failures, clear_operator_login_failures, login_locked, note_login_failure,
        note_operator_login_failure, operator_login_locked,
    )
    from whatsapp.ops import record_audit

    # text_field, not .get(): a JSON number or object here raised on .strip() /
    # make_password and answered an HTML 500 instead of the normal 400/401.
    ident = (text_field(data, "username") or text_field(data, "email")).strip()
    password = text_field(data, "password")
    if not ident or not password:
        return fail("Username and password are required")
    # Per-account lockout on top of the per-IP ratelimit: a rotating-IP brute
    # force against one operator account is capped here.
    if login_locked("admin", ident):
        record_audit("admin.login_locked", target=mask_pii(ident), actor_type="system")
        return fail("Too many failed attempts. Try again later.", status=429, code="locked")
    from accounts.models import user_by_unique_email

    user = User.objects.filter(username__iexact=ident).first() or user_by_unique_email(ident)
    # The allowance above is per identifier typed, so the username and the email
    # each had their own, and the other operator sign-in forms theirs. A staff
    # account also has one counter shared by all of them.
    if operator_login_locked(user):
        record_audit("admin.login_locked", target=mask_pii(ident), actor_type="system")
        return fail("Too many failed attempts. Try again later.", status=429, code="locked")
    if user is None:
        make_password(password)  # same hashing cost as a real check: no timing oracle
    if user is None or not user.check_password(password):
        note_login_failure("admin", ident)
        note_operator_login_failure(user)
        # Log the masked identifier only — never the raw email/phone, so the
        # audit trail can't be harvested as a plaintext account list.
        record_audit("admin.login_failed", target=mask_pii(ident), actor_type="system")
        return fail("Incorrect credentials", status=401)
    if not (user.is_staff and user.is_active):
        # Answered and counted exactly like a wrong password. A distinct reply
        # told anyone with a customer's email whether they had guessed that
        # customer's password, on a budget apart from the customer lockout.
        note_login_failure("admin", ident)
        record_audit("admin.login_denied", actor=user, target=mask_pii(ident))
        return fail("Incorrect credentials", status=401)
    # Second factor. Checked AFTER the password and the staff gate, so a wrong
    # password and a missing code are indistinguishable from outside — otherwise this
    # endpoint would confirm which identifiers are real operator accounts.
    mfa_error = _mfa_login_error(user, text_field(data, "code") or text_field(data, "mfa_code"))
    if mfa_error is not None:
        if getattr(mfa_error, "mfa_pending", False):
            return mfa_error  # a sign-in code was emailed; not a failed attempt
        note_login_failure("admin", ident)
        note_operator_login_failure(user)
        record_audit("admin.login_mfa_failed", target=mask_pii(ident), actor_type="system")
        return mfa_error
    clear_login_failures("admin", ident)
    clear_operator_login_failures(user)
    # Admin-scoped, short-lived token (ADMIN_TOKEN_TTL_HOURS): it resolves only on
    # staff endpoints and never on the mobile app surface.
    token = AccessToken.issue(user, scope=AccessToken.ADMIN)
    record_audit("admin.login", actor=user, target=user.username)
    return ok(token=token.key, role=staff_role(user),
              name=(user.get_full_name() or user.username), email=user.email)


@staff_endpoint(methods=("POST",))
def logout(request):
    """POST /api/admin/logout — revoke the presented staff token."""
    from accounts.models import AccessToken

    AccessToken.objects.filter(key=AccessToken._hash(resolve_token(request))).delete()
    return ok(message="Signed out")


@staff_endpoint(methods=("GET",))
def me(request):
    return ok(role=request.role, name=(request.staff.get_full_name() or request.staff.username),
              email=request.staff.email, roles=ROLES, can=sorted(CAN.get(request.role, set())))


# --------------------------------------------------------------------------- #
# Bootstrap — one call returns every collection the portal renders.
# --------------------------------------------------------------------------- #
@staff_endpoint(methods=("GET",))
def bootstrap(request):
    from cards.models import VirtualCard
    from loans.models import Loan
    from savings.models import FixedSave
    from wallet.forex import QUOTE_ONLY, SETTLEABLE
    from wallet.models import Transaction
    from whatsapp.models import (AuditLog, Broadcast, ConversationState, SystemSetting,
                                 WaMessageLog, WhatsAppLink)
    from whatsapp.reply_facts import ERASED_NOTE

    User = request.staff.__class__

    users_qs = list(User.objects.all().order_by("-date_joined")[:300])
    txns_qs = list(Transaction.objects.select_related(None).all()[:150])
    loans_qs = list(Loan.objects.all()[:80])
    savings_qs = list(FixedSave.objects.all()[:80])
    cards_qs = list(VirtualCard.objects.select_related("issuance").all()[:80])
    convos_qs = list(ConversationState.objects.all().order_by("-updated")[:40])
    link_user_by_msisdn = {l.wa_msisdn: l for l in WhatsAppLink.objects.filter(
        wa_msisdn__in=[cs.msisdn for cs in convos_qs]).exclude(wa_msisdn="")}
    # Only the customers on the rows below. Loading all of them took 116 MB a
    # call at 40,000 customers, on a server with 512 MB.
    named = {row.user_id for row in (*txns_qs, *loans_qs, *savings_qs, *cards_qs,
                                     *link_user_by_msisdn.values())}
    name_by_id = {u.id: (u.get_full_name() or u.username or u.phone or f"user {u.id}").strip()
                  for u in User.objects.filter(id__in=named)}
    listed = [u.id for u in users_qs]
    wallets = _wallets_by_user(user_ids=listed)
    wa = _wa_by_user(user_ids=listed)
    users = [_user_row(u, wallets, wa) for u in users_qs]

    txns = _txn_rows(txns_qs, name_by_id)

    # --- KYC queue: users mid-verification (a started-but-incomplete tier path) ---
    kycq = []
    for u in User.objects.filter(Q(bvn_verified=True) | Q(nin_verified=True) | Q(bvn_hash__gt="") | Q(nin_hash__gt="")).order_by("-date_joined")[:50]:
        if u.face_verified and u.nin_verified and u.bvn_verified:
            continue  # fully verified, nothing to review
        nxt = min(u.tier + 1, 3)
        pending_type = "face" if (u.bvn_verified and u.nin_verified) else ("nin" if u.bvn_verified else "bvn")
        kycq.append({
            "user": (u.get_full_name() or u.username or u.phone or "—").strip(), "id": f"u_{u.id}", "uid": u.id,
            "type": pending_type, "submitted": _ms(u.date_joined),
            "note": f"BVN {'✓' if u.bvn_verified else '—'} · NIN {'✓' if u.nin_verified else '—'} · Face {'✓' if u.face_verified else '—'}",
            "tier": f"{u.tier} → {nxt}",
        })

    # --- WhatsApp conversations: state + last few messages + linked identity ---
    convos = []
    for cs in convos_qs:
        link = link_user_by_msisdn.get(cs.msisdn)
        msgs = list(WaMessageLog.objects.filter(msisdn=cs.msisdn).exclude(ERASED_NOTE)
                    .order_by("-created")[:20])[::-1]
        convos.append({
            "msisdn": cs.msisdn,
            "user": name_by_id.get(link.user_id) if link else "(unlinked)",
            "status": cs.status, "aiEnabled": cs.ai_enabled,
            "agent": (cs.assigned_agent.get_full_name() or cs.assigned_agent.username) if cs.assigned_agent else None,
            "last": _ms(cs.updated),
            "msgs": [{"dir": m.direction, "text": m.text, "t": _ms(m.created),
                      "intent": m.intent_json or None, "flagged": m.flagged} for m in msgs],
        })

    broadcasts = [{
        "id": f"bc_{b.id}", "template": b.template_name, "category": b.category, "status": b.status,
        "created": timezone.localtime(b.created).strftime("%b %d, %Y"), "by": (b.created_by.email if b.created_by else "system"),
        "queued": b.count_queued, "sent": b.count_sent, "delivered": b.count_delivered,
        "read": b.count_read, "failed": b.count_failed, "unknown": b.count_unknown,
    } for b in Broadcast.objects.all()[:50]]

    audit_rows = [_audit_row(a) for a in AuditLog.objects.all()[:100]]

    loans = [_loan_row(l, name_by_id.get(l.user_id, "—")) for l in loans_qs]
    savings = [_saving_row(s, name_by_id.get(s.user_id, "—")) for s in savings_qs]
    # Cards are funded from the NGN wallet (see cards.models.VirtualCard).
    cards = [_card_row(c, name_by_id.get(c.user_id, "—"))
             for c in cards_qs]

    # --- Overview KPIs (real aggregates) ---
    now = timezone.now()
    day_ago = now - timedelta(hours=24)
    from wallet.unbacked import wallet_reporting_totals
    totals = wallet_reporting_totals()
    total_ngn = totals["live"]
    txn_24h = Transaction.objects.filter(created__gte=day_ago).count()
    vol_24h = Transaction.objects.filter(created__gte=day_ago, direction=Transaction.OUT).aggregate(s=Sum("amount"))["s"] or Decimal("0")
    active_users = User.objects.filter(is_active=True).count()

    # 14-day outflow volume (₦m/day) for the bar chart.
    volume_14d = []
    for i in range(13, -1, -1):
        # Lagos calendar days, not UTC ones (settings.TIME_ZONE).
        start = timezone.localtime(now - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        v = Transaction.objects.filter(created__gte=start, created__lt=end, direction=Transaction.OUT).aggregate(s=Sum("amount"))["s"] or Decimal("0")
        volume_14d.append(round(_num(v) / 1_000_000, 1))

    kpis = {
        "users": active_users, "txn24h": txn_24h, "vol24h": _num(vol_24h),
        "ngn_test_balance": _num(totals["testing"]), "ngn_gross_balance": _num(totals["gross"]),
        "ngn_test_wallets": totals["test_count"],
        "ngn_liability": _num(total_ngn), "pending_kyc": len(kycq),
        "flagged": Transaction.objects.filter(meta__flagged=True).count(),
        "active_loans": Loan.objects.filter(status=Loan.ACTIVE).count(),
        "wa_links": WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE).count(),
        "wa_optin": WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE, marketing_opt_in=True).count(),
        "matured_due": FixedSave.objects.filter(paid_out=False, status=FixedSave.ACTIVE,
                                                matures_at__lte=now).count(),
    }

    # --- FX corridors: live provider rate + margin-derived customer rate, and
    # the corridor state from the same SystemSetting the settlement path reads
    # (the static SETTLEABLE set says what *can* settle; the setting says what
    # is currently *enabled*) ---
    from utility.providers import fx_quote

    margin_bps = int(SystemSetting.get("fx_margin_bps", "0") or "0")
    flags = {"USD": "🇺🇸", "GBP": "🇬🇧", "CAD": "🇨🇦", "CNY": "🇨🇳"}
    rates = []
    for c in ["USD", "GBP", "CAD", "CNY"]:
        q = fx_quote(c, "NGN", Decimal("1"))
        provider = _num(q.get("rate", 0)) if q.get("success") else 0.0
        # Same spread the quote path applies (wallet.forex: the user is credited
        # rate × (1 − m)), expressed as naira per unit of foreign currency.
        customer = provider / (1 - margin_bps / 10000.0) if provider else 0.0
        rates.append({
            "pair": f"NGN/{c}", "flag": flags.get(c, "🏳️"), "margin": margin_bps,
            "provider": provider, "customer": customer,
            "settle": (c in SETTLEABLE) and _corridor_enabled(c), "vol24": 0,
        })

    # Float = platform liability we actually hold per currency (real).
    from wallet.models import CurrencyWallet
    float_rows = [{"cur": "NGN", "sym": "₦", "bal": _num(total_ngn), "provider": "Wema"}]
    for c in ["USD", "GBP", "CAD"]:
        bal = CurrencyWallet.objects.filter(currency=c).aggregate(s=Sum("balance"))["s"] or Decimal("0")
        float_rows.append({"cur": c, "sym": {"USD": "$", "GBP": "£", "CAD": "C$"}[c], "bal": _num(bal), "provider": "Fincra"})

    # Providers: live vs mock from the same source the /healthz probe uses.
    from django.conf import settings as dj_settings
    from utility.providers import _prembly_live, payout_live, vtu_live
    from whatsapp.providers import wa_live

    def _st(live):
        return "operational" if live else "degraded"

    fincra_live = bool(dj_settings.FINCRA.get("SECRET_KEY"))
    providers = [
        {"name": "Wema", "role": "Funding · payouts · KYC", "status": _st(payout_live()), "uptime": "—"},
        {"name": "Fincra", "role": "FX rates & settlement", "status": _st(fincra_live), "uptime": "—"},
        {"name": "Meta WhatsApp", "role": "Chat channel", "status": _st(wa_live()), "uptime": "—"},
        {"name": "Prembly", "role": "KYC (face · address · ID)", "status": _st(_prembly_live()), "uptime": "—"},
    ]

    settings_rows = []
    for key, default, desc in SETTING_DEFS:
        settings_rows.append({"key": key, "value": SystemSetting.get(key, default), "desc": desc})

    team = [{
        "name": (u.get_full_name() or u.username), "email": u.email or u.username, "role": staff_role(u),
    } for u in User.objects.filter(is_staff=True).order_by("-is_superuser", "username")[:50]]

    return ok(
        users=users, txns=txns, convos=convos, broadcasts=broadcasts, audit=audit_rows,
        rates=rates, float=float_rows, providers=providers, volume_14d=volume_14d,
        loans=loans, savings=savings, cards=cards, kycq=kycq,
        webhooks=_webhook_rows(), recons=_recon_rows(),
        team=team, perms=PERMS_MATRIX, settings=settings_rows, kpis=kpis,
        meta={"role": request.role, "name": (request.staff.get_full_name() or request.staff.username)},
    )


# --------------------------------------------------------------------------- #
# Write actions — each enforces a capability and appends to the AuditLog.
# --------------------------------------------------------------------------- #
def _get_user(uid):
    """Resolve a CUSTOMER (non-staff) user for an operations write action.

    Scoped to is_staff=False (mirroring the portal app) so a back-office operator
    can't freeze/credit/KYC-flip another operator — or their OWN account, since
    operators are staff. Keeps these endpoints to the customer base they target.
    """
    from accounts.models import User

    try:
        return User.objects.get(pk=int(uid), is_staff=False)
    except (User.DoesNotExist, TypeError, ValueError):
        return None


@staff_endpoint(methods=("POST",), perm="settings")
def setting_update(request):
    """POST {key, value} — flip a runtime SystemSetting (incl. the AI kill switch)."""
    from whatsapp.models import SystemSetting

    key = text_field(request.data, "key").strip()
    value = request.data.get("value")
    allowed = {k for k, _, _ in SETTING_DEFS}
    if key not in allowed:
        return fail("Unknown setting key", status=400)
    cleaned, err = _clean_setting_value(key, value)
    if err:
        return fail(err, status=400)
    before = SystemSetting.get(key, "")
    SystemSetting.set(key, cleaned)
    audit(request, "settings.update", target=key, before={"value": before}, after={"value": cleaned})
    return ok(success=True, key=key, value=cleaned)


@staff_endpoint(methods=("POST",), perm="users")
def user_status(request):
    """POST {uid, status: active|frozen} — freeze/unfreeze a user (is_active)."""
    u = _get_user(request.data.get("uid"))
    if u is None:
        return fail("User not found", status=404)
    status = text_field(request.data, "status").strip()
    if status not in ("active", "frozen"):
        return fail("status must be active or frozen")
    before = "active" if u.is_active else "frozen"
    u.is_active = status == "active"
    u.save(update_fields=["is_active"])
    # A freeze must take effect NOW, not at token TTL: revoke the user's live
    # sessions so a frozen account can't keep transacting on an existing token.
    revoked = 0
    if status == "frozen":
        # Refresh tokens too: left live, a stolen one minted a new session the
        # moment the account was unfrozen.
        revoked = u.end_sessions()
    audit(request, "user.freeze" if status == "frozen" else "user.unfreeze",
          target=f"u_{u.id} ({u.get_full_name() or u.username})",
          before={"status": before}, after={"status": status, "sessions_revoked": revoked})
    return ok(success=True, uid=u.id, status=status, sessions_revoked=revoked)


@staff_endpoint(methods=("POST",), perm="users")
@transaction.atomic
def kyc_review(request):
    """POST {uid, decision: approve|reject, type: bvn|nin|face}

    Manual approval cannot replace a bound provider/OTP/liveness proof.
    Rejecting clears only an unverified submission; verified proof is retained.
    """
    u = _get_user(request.data.get("uid"))
    if u is None:
        return fail("User not found", status=404)
    decision = request.data.get("decision")
    kind = request.data.get("type")
    if decision not in ("approve", "reject"):
        return fail("decision must be approve or reject")
    if kind not in ("bvn", "nin", "face"):
        return fail("type must be bvn, nin or face")
    before = {"tier": u.tier, "bvn": u.bvn_verified, "nin": u.nin_verified, "face": u.face_verified}
    if decision == "approve":
        audit(request, "kyc.approval_blocked", target=f"u_{u.id} ({kind})",
              before=before, after={"reason": "verification_required"})
        return fail("Identity verification must complete through the customer's secure verification flow. "
                    "Manual approval cannot verify BVN, NIN or liveness.",
                    status=409, code="verification_required")
    # Serialize rejection with the provider's identity completion so an old
    # operator screen cannot erase the hash of an identity verified meanwhile.
    u = u.__class__.objects.select_for_update().get(pk=u.pk)
    before = {"tier": u.tier, "bvn": u.bvn_verified, "nin": u.nin_verified, "face": u.face_verified}
    if kind in ("bvn", "nin"):
        # Reject clears the UNVERIFIED submitted identifier so the user leaves
        # the review queue and must resubmit — previously a pure-audit no-op, so
        # a rejected row reappeared on every queue load. A verified identity is
        # never revoked here (face has no stored artifact to clear).
        if kind == "bvn" and u.bvn_hash and not u.bvn_verified:
            u.bvn_hash = u.bvn_last4 = ""
            u.save(update_fields=["bvn_hash", "bvn_last4"])
        elif kind == "nin" and u.nin_hash and not u.nin_verified:
            u.nin_hash = u.nin_last4 = ""
            u.save(update_fields=["nin_hash", "nin_last4"])
    after = {"tier": u.tier, "bvn": u.bvn_verified, "nin": u.nin_verified, "face": u.face_verified}
    audit(request, f"kyc.{decision}", target=f"u_{u.id} ({kind})", before=before, after=after)
    return ok(success=True, uid=u.id, tier=u.tier, decision=decision)


@staff_endpoint(methods=("POST",), perm="money")
def txn_flag(request):
    """POST {ref, flagged: bool} — flag/unflag a transaction for compliance review.

    Flagging is an annotation in ``meta`` (the amount/direction/status of a
    settled ledger row stay immutable)."""
    from wallet.models import Transaction
    from wallet.services import merge_transaction_meta

    ref = text_field(request.data, "ref").strip()
    flagged = bool(request.data.get("flagged", True))
    t = Transaction.objects.filter(reference=ref).first()
    if t is None:
        return fail("Transaction not found", status=404)
    before = bool((t.meta or {}).get("flagged"))
    if flagged:
        merge_transaction_meta(t, {"flagged": True})
    else:
        merge_transaction_meta(t, {}, remove=("flagged",))
    audit(request, "txn.flag" if flagged else "txn.unflag", target=ref,
          before={"flagged": before}, after={"flagged": flagged})
    # status = what the row should now display (the underlying ledger status
    # when released — flagging never rewrites the settled status).
    display = "flagged" if flagged else _STATUS_MAP.get(t.transaction_status, "pending")
    return ok(success=True, ref=ref, flagged=flagged, status=display)


def _staff_card_status(card, card_set_status, *, active: bool):
    """Change a card's status at the backend that ISSUED it.

    Returns ``(refusal, result)``: a response to send back as it is, or the
    issuer's result. The call used to go out with no provider and no masked PAN,
    so it was routed by today's deployment-wide card provider. After that setting
    changes, a freeze on a card under fraud review went to a backend that never
    issued it: an error, or, where that backend is mocked, a "success" that
    marked the card frozen here while it stayed live. The customer path has
    always bound the call to the issuing backend (cards.views.toggle_freeze).
    """
    from cards.views import _provider_for_card
    from utility.providers import card_capabilities

    provider = _provider_for_card(card)
    if active and not card_capabilities(provider)["can_unfreeze"]:
        return fail("This card was permanently blocked at the bank and cannot be "
                    "reactivated.", status=422, code="card_unfreeze_unsupported"), None
    try:
        result = card_set_status(card.card_token, active=active, provider=provider,
                                 masked_pan=card.masked)
    except Exception:  # noqa: BLE001 - the request may have reached the issuer
        log.exception("staff_card_status_provider_exception card_id=%s", card.id)
        result = None
    if not isinstance(result, dict) or result.get("pending"):
        # Unknown outcome: do not show FROZEN or ACTIVE here until the issuer says.
        return fail("The card issuer has not confirmed this change yet. Reload "
                    "before trying again.", status=409, code="card_status_pending",
                    pending=True), None
    return None, result


@staff_endpoint(methods=("POST",), perm="money")
def card_freeze(request):
    """POST {card_id, status: active|frozen} — freeze/unfreeze a virtual card.

    Accepts the bare pk or the portal's serialized form (``cd_<pk>``)."""
    from cards.models import VirtualCard
    from utility.providers import card_set_status

    raw = str(request.data.get("card_id") or "")
    try:
        card = VirtualCard.objects.get(pk=int(raw.removeprefix("cd_")))
    except (VirtualCard.DoesNotExist, TypeError, ValueError):
        return fail("Card not found", status=404)
    status = text_field(request.data, "status").strip()
    if status not in (VirtualCard.ACTIVE, VirtualCard.FROZEN):
        return fail("status must be active or frozen")
    # Freeze/unfreeze at the ISSUER first (same as the user-facing
    # cards.toggle_freeze) — a DB-only flip left the real card transacting.
    refusal, result = _staff_card_status(card, card_set_status,
                                         active=(status == VirtualCard.ACTIVE))
    if refusal is not None:
        return refusal
    if not result.get("success"):
        return fail(result.get("message", "Could not update card"), status=502)
    before = card.status
    card.status = status
    card.save(update_fields=["status"])
    audit(request, "card.freeze" if status == VirtualCard.FROZEN else "card.unfreeze",
          target=f"cd_{card.id}", before={"status": before}, after={"status": status})
    return ok(success=True, card_id=card.id, status=status)


@staff_endpoint(methods=("POST",), perm="wa")
def wa_handover(request):
    """POST {msisdn, mode: human|bot} — take over / return a WhatsApp conversation."""
    from whatsapp.models import ConversationState

    msisdn = whatsapp_number(text_field(request.data, "msisdn"))
    mode = text_field(request.data, "mode").strip()
    if not msisdn:
        return fail("msisdn required")
    if mode not in ("human", "bot"):
        return fail("mode must be human or bot")
    cs = ConversationState.for_msisdn(msisdn)
    before = {"status": cs.status, "ai": cs.ai_enabled}
    cs.status = ConversationState.HUMAN if mode == "human" else ConversationState.BOT
    cs.ai_enabled = mode == "bot"
    cs.assigned_agent = request.staff if mode == "human" else None
    cs.save(update_fields=["status", "ai_enabled", "assigned_agent", "updated"])
    audit(request, "wa.handover" if mode == "human" else "wa.return_to_bot", target=msisdn,
          before=before, after={"status": cs.status, "ai": cs.ai_enabled})
    return ok(success=True, msisdn=msisdn, status=cs.status)


@staff_endpoint(methods=("POST",), perm="users")
def user_pin_unlock(request):
    """POST {uid} — clear a user's transaction-PIN lockout (the PIN itself is
    untouched; the user keeps having to know it). Fail-closed: nothing here can
    move money."""
    u = _get_user(request.data.get("uid"))
    if u is None:
        return fail("User not found", status=404)
    before = {"locked_until": str(u.pin_locked_until or ""), "failed_attempts": u.pin_failed_attempts,
              "strikes": u.pin_lockout_strikes}
    u.pin_failed_attempts = 0
    u.pin_locked_until = None
    # The escalation strikes go too, or an unlocked customer's very next slip
    # lands them straight on the 24-hour tier — an unlock that leaves the next
    # lock harsher than the one just cleared isn't an unlock. The strike count
    # is kept in `before` so the audit trail still shows what was forgiven.
    u.pin_lockout_strikes = 0
    u.save(update_fields=["pin_failed_attempts", "pin_locked_until", "pin_lockout_strikes"])
    audit(request, "user.pin_unlock", target=f"u_{u.id}", before=before, after={"locked_until": ""})
    return ok(success=True, uid=u.id)


@staff_endpoint(methods=("POST",), perm="money")
def txn_requery(request):
    """POST {ref} — requery a provider-timeout PENDING purchase and settle it.

    Identical to the reconcile cron / ops portal path: provider truth decides
    settle vs refund, idempotently. Anything not provider-pending is a 409."""
    from utility.providers import vtu_requery
    from wallet.models import Transaction
    from wallet.services import is_bank_payout, is_vas_purchase, settle_or_refund

    ref = text_field(request.data, "ref").strip()
    txn = Transaction.objects.filter(reference=ref).first()
    if txn is None:
        return fail("Transaction not found", status=404)
    if not (txn.transaction_status == Transaction.PENDING and (txn.meta or {}).get("reconcile")):
        return fail("Only provider-pending purchases can be requeried", status=409)
    if is_bank_payout(txn):
        # A bank transfer settles via the reconcile_wema poller, not a partner-bank VAS
        # requery — don't query the wrong provider for a reference it never saw.
        return fail("Bank transfers reconcile via the disbursement webhook, not partner-bank VAS requery", status=409)
    if not is_vas_purchase(txn):
        return fail(
            "This transaction belongs to a different provider rail and cannot use VAS requery",
            status=409,
            code="wrong_reconciliation_rail",
        )
    status = settle_or_refund(txn, vtu_requery(txn.reference))
    audit(request, "txn.requery", target=ref, before={"status": "pending"}, after={"status": status})
    return ok(success=True, ref=ref, status=status)


@staff_endpoint(methods=("POST",), perm="money")
def fx_margin(request):
    """POST {bps} — set the FX margin (0–1000 bps) applied to every quote."""
    from whatsapp.models import SystemSetting

    try:
        bps = int(request.data.get("bps"))
    except (TypeError, ValueError):
        return fail("bps must be an integer")
    if not 0 <= bps <= 1000:
        return fail("bps must be between 0 and 1000")
    before = SystemSetting.get("fx_margin_bps", "0")
    SystemSetting.set("fx_margin_bps", str(bps))
    audit(request, "fx.margin_update", target="fx_margin_bps", before={"bps": before}, after={"bps": bps})
    return ok(success=True, margin=bps)


@staff_endpoint(methods=("POST",), perm="money")
def fx_corridor(request):
    """POST {currency, enabled} — pause/resume a settlement corridor. CNY is
    settlement-blocked in code and can't be enabled from here."""
    from whatsapp.models import SystemSetting

    ccy = text_field(request.data, "currency").upper()
    if ccy not in ("USD", "GBP", "CAD", "CNY") or ccy == "CNY":
        return fail("Corridor not toggleable" if ccy == "CNY" else "Unknown corridor")
    enabled = bool(request.data.get("enabled"))
    before = _corridor_enabled(ccy)
    SystemSetting.set(f"fx_corridor_{ccy.lower()}_enabled", "true" if enabled else "false")
    audit(request, "fx.corridor_update", target=f"NGN/{ccy}",
          before={"enabled": before}, after={"enabled": enabled})
    return ok(success=True, currency=ccy, enabled=enabled)


@staff_endpoint(methods=("POST",), perm="money")
def loan_remind(request):
    """POST {ref} — send the borrower a WhatsApp repayment reminder."""
    from loans.models import Loan
    from whatsapp.models import WhatsAppLink
    from whatsapp.router import reply as wa_send

    ref = text_field(request.data, "ref").strip()
    loan = Loan.objects.select_related("user").filter(reference=ref).first()
    if loan is None:
        return fail("Loan not found", status=404)
    link = WhatsAppLink.objects.filter(user=loan.user, status=WhatsAppLink.ACTIVE).first()
    if link is None:
        return fail("Borrower has no linked WhatsApp", status=409)
    if loan.status != Loan.ACTIVE:
        return fail("This loan is already repaid.", status=409)
    result = wa_send(link.wa_msisdn,
                     f"Hi {loan.user.first_name or 'there'}, a reminder from Zitch: your loan "
                     f"({loan.reference}) has ₦{loan.outstanding:,.2f} outstanding, due {timezone.localtime(loan.due_date):%b %d}. "
                     "Open the app to repay.")
    # A refused send (outside WhatsApp's 24-hour window) comes back as a result,
    # not an exception: report it rather than claiming the reminder went.
    if not (isinstance(result, dict) and result.get("success")):
        message = (result or {}).get("message") if isinstance(result, dict) else ""
        return fail(message or "WhatsApp did not deliver the reminder. The borrower may not have "
                    "messaged Zitch in the last 24 hours.", status=502, code="reminder_not_sent")
    audit(request, "loan.reminder", target=ref)
    return ok(success=True, ref=ref)


@staff_endpoint(methods=("POST",), perm="money")
def run_maturities(request):
    """POST {} — run the Fixed-Save maturity sweep now (idempotent per plan)."""
    from common.products import product_available, unavailable_response
    from savings.services import run_maturities as run_maturities_service

    # Pay-out refuses while savings is unavailable; say so rather than 500.
    if not product_available("savings"):
        return unavailable_response("savings")
    n = run_maturities_service()
    audit(request, "recon.maturities_run", after={"paid_out": n})
    return ok(success=True, paid_out=n)


@staff_endpoint(methods=("POST",), perm="money")
def run_recon(request):
    """POST {} — requery + settle every provider-pending purchase (the partner-bank VAS
    reconcile loop's loop, on demand)."""
    from utility.providers import vtu_requery
    from wallet.services import pending_vas_purchases, settle_or_refund

    cutoff = timezone.now() - timedelta(minutes=5)
    # partner-bank VAS purchases only; bank-transfer payouts settle via the disbursement
    # webhook, not a partner-bank VAS requery (see wallet.services.pending_vas_purchases).
    pending = list(pending_vas_purchases(cutoff))
    settled = 0
    for txn in pending:
        if settle_or_refund(txn, vtu_requery(txn.reference)) != "pending":
            settled += 1
    audit(request, "recon.vas_run", after={"checked": len(pending), "settled": settled})
    return ok(success=True, checked=len(pending), settled=settled)


@staff_endpoint(methods=("POST",), perm="wa")
def wa_conv_ai(request):
    """POST {msisdn, enabled} — toggle the AI layer for one conversation."""
    from whatsapp.models import ConversationState

    msisdn = whatsapp_number(text_field(request.data, "msisdn"))
    if not msisdn:
        return fail("msisdn required")
    cs = ConversationState.for_msisdn(msisdn)
    before = {"ai_enabled": cs.ai_enabled}
    cs.ai_enabled = bool(request.data.get("enabled"))
    cs.save(update_fields=["ai_enabled", "updated"])
    audit(request, "conversation.ai_toggle", target=msisdn, before=before,
          after={"ai_enabled": cs.ai_enabled})
    return ok(success=True, msisdn=msisdn, enabled=cs.ai_enabled)


@staff_endpoint(methods=("POST",), perm="wa")
def wa_reply(request):
    """POST {msisdn, text} — send an agent reply into a WhatsApp conversation."""
    from whatsapp.router import reply as wa_send

    msisdn = whatsapp_number(text_field(request.data, "msisdn"))
    text = text_field(request.data, "text").strip()
    if not msisdn or not text:
        return fail("msisdn and text required")
    result = wa_send(msisdn, text, agent=True)
    if not result.get("success"):
        return fail(result.get("message", "WhatsApp delivery failed"), status=502)
    audit(request, "conversation.agent_reply", target=msisdn, after={"chars": len(text)})
    return ok(success=True, msisdn=msisdn, message_id=result.get("message_id", ""))


@staff_endpoint(methods=("POST",), perm="broadcast")
def wa_broadcast(request):
    """POST {template_name, category?} — request a checked template campaign."""
    from common import approvals
    from whatsapp.ops import validate_broadcast_spec
    from whatsapp.providers import wa_enabled

    if not wa_enabled():
        return fail("WhatsApp banking is currently unavailable", status=503)
    try:
        spec = validate_broadcast_spec(request.data)
        approval = approvals.submit(
            "whatsapp.broadcast", payload=spec, requested_by=request.staff,
            reason="WhatsApp template campaign",
        )
    except (ValueError, approvals.ApprovalError) as exc:
        return fail(str(exc))
    response = ok(
        success=True, pending_approval=True, approval_id=approval.pk,
        message="A second broadcast operator must approve this campaign.",
    )
    response.status_code = 202
    return response


# --------------------------------------------------------------------------- #
# Read endpoints beyond bootstrap — customer 360, server-side search,
# broadcast delivery detail. Open to any staff role (read_only included),
# like bootstrap.
# --------------------------------------------------------------------------- #
@staff_endpoint(methods=("POST",))
def user_detail(request):
    """POST {uid} — one customer's full picture: profile, recent ledger rows,
    products, WhatsApp link state, and the audit entries that touched them."""
    from cards.models import VirtualCard
    from loans.models import Loan
    from savings.models import FixedSave
    from wallet.models import Transaction
    from whatsapp.models import AuditLog, WhatsAppLink

    u = _get_user(request.data.get("uid"))
    if u is None:
        return fail("User not found", status=404)
    name = (u.get_full_name() or u.username or u.phone or "—").strip()
    wallets = _wallets_by_user(user_ids=[u.id])
    wa = _wa_by_user(user_ids=[u.id])
    link = WhatsAppLink.objects.filter(user=u, status=WhatsAppLink.ACTIVE).first()
    txns = _txn_rows(Transaction.objects.filter(user=u)[:25], {u.id: name})
    # Audit rows that touched THIS user. Targets are written as "u_<id>",
    # "u_<id> (…)" (admin_api) or "user:<id>" (ops portal); the old
    # `target__contains="u_<id>"` cross-matched u_1 against u_12/u_103 and
    # missed the ops-portal form entirely.
    target_q = (Q(target=f"u_{u.id}") | Q(target__startswith=f"u_{u.id} ")
                | Q(target=f"user:{u.id}") | Q(target__startswith=f"user:{u.id} "))
    return ok(
        user=_user_row(u, wallets, wa),
        txns=txns,
        loans=[_loan_row(l, name) for l in Loan.objects.filter(user=u)[:20]],
        savings=[_saving_row(s, name) for s in FixedSave.objects.filter(user=u)[:20]],
        cards=[_card_row(c, name) for c in
               VirtualCard.objects.select_related("issuance").filter(user=u)[:20]],
        wa_msisdn=(link.wa_msisdn if link else ""),
        pin_locked=bool(u.pin_locked_until and u.pin_locked_until > timezone.now()),
        audit=[_audit_row(a) for a in AuditLog.objects.filter(target_q)[:20]],
    )


@staff_endpoint(methods=("POST",))
def user_search(request):
    """POST {q} — server-side user search across name/username/email/phone
    (bootstrap carries only the newest 300)."""
    q = text_field(request.data, "q").strip()
    User = request.staff.__class__
    qs = User.objects.all().order_by("-date_joined")
    if q:
        qs = qs.filter(
            Q(first_name__icontains=q) | Q(last_name__icontains=q)
            | Q(username__icontains=q) | Q(email__icontains=q) | Q(phone__icontains=q)
        )
    rows = list(qs[:100])
    ids = [u.id for u in rows]
    wallets = _wallets_by_user(user_ids=ids)
    wa = _wa_by_user(user_ids=ids)
    return ok(rows=[_user_row(u, wallets, wa) for u in rows],
              total=qs.count())


@staff_endpoint(methods=("POST",))
def txn_search(request):
    """POST {q?, type?, status?} — server-side ledger search (bootstrap carries
    only the newest 150). Filters mirror the portal's chips."""
    from wallet.models import Transaction

    q = text_field(request.data, "q").strip()
    typ = (text_field(request.data, "type") or "all").lower()
    status = (text_field(request.data, "status") or "all").lower()
    qs = Transaction.objects.all().order_by("-created")
    if typ != "all":
        if typ == "fx":
            qs = qs.filter(Q(service__icontains="fx") | Q(service__icontains="convert"))
        else:
            qs = qs.filter(service__icontains=typ)
    if status == "flagged":
        qs = qs.filter(meta__flagged=True)
    elif status in _STATUS_MAP.values():
        rev = {v: k for k, v in _STATUS_MAP.items()}
        qs = qs.filter(transaction_status=rev[status])
    if q:
        qs = qs.filter(
            Q(reference__icontains=q) | Q(service__icontains=q)
            | Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q)
            | Q(user__username__icontains=q) | Q(user__phone__icontains=q)
        )
    rows = list(qs.select_related("user")[:200])
    name_by_id = {t.user_id: (t.user.get_full_name() or t.user.username or t.user.phone or "—").strip()
                  for t in rows}
    return ok(rows=_txn_rows(rows, name_by_id))


@staff_endpoint(methods=("POST",))
def audit_search(request):
    """POST {q} — search the full append-only audit log (bootstrap carries 100)."""
    from whatsapp.models import AuditLog

    q = text_field(request.data, "q").strip()
    qs = AuditLog.objects.all()
    if q:
        qs = qs.filter(Q(action__icontains=q) | Q(target__icontains=q) | Q(actor_id__icontains=q))
    return ok(rows=[_audit_row(a) for a in qs[:200]])


@staff_endpoint(methods=("POST",))
def wa_broadcast_detail(request):
    """POST {id} — per-recipient delivery outcomes for one broadcast.
    Accepts the bare pk or the portal's serialized form (``bc_<pk>``)."""
    from whatsapp.models import Broadcast

    raw = str(request.data.get("id") or "")
    try:
        b = Broadcast.objects.get(pk=int(raw.removeprefix("bc_")))
    except (Broadcast.DoesNotExist, TypeError, ValueError):
        return fail("Broadcast not found", status=404)
    recipients = [{
        "user": (r.user.get_full_name() or r.user.username) if r.user else "—",
        "msisdn": r.wa_msisdn, "status": r.status, "error": r.error, "t": _ms(r.created),
    } for r in b.recipients.select_related("user").order_by("-created")[:300]]
    return ok(broadcast={
        "id": f"bc_{b.id}", "template": b.template_name, "category": b.category,
        "status": b.status, "created": timezone.localtime(b.created).strftime("%b %d, %Y"),
        "by": (b.created_by.email if b.created_by else "system"),
        "queued": b.count_queued, "sent": b.count_sent, "delivered": b.count_delivered,
        "read": b.count_read, "failed": b.count_failed, "unknown": b.count_unknown,
    }, recipients=recipients)


# --------------------------------------------------------------------------- #
# Manual wallet credit (goodwill / manual refund) — money capability.
# --------------------------------------------------------------------------- #
@staff_endpoint(methods=("POST",), perm="money")
def wallet_credit(request):
    """POST {uid, amount, reason, idempotency_key?} — credit a user's NGN wallet.

    Back-office goodwill/refund credits ride the SAME ledger service as funding
    (wallet.services.credit): atomic, row-locked, and idempotent under the
    client key, so an operator double-click can never credit twice. A reason is
    mandatory and lands in both the ledger row's meta and the audit log.

    Above the single-credit ceiling this now does what its own error message has
    always promised — routes the credit to a SECOND OPERATOR rather than refusing
    it — provided dual approval is enabled. See common.approvals.
    """
    from common.http import parse_amount

    u = _get_user(request.data.get("uid"))
    if u is None:
        return fail("User not found", status=404)
    amount = parse_amount(request.data.get("amount"))
    if amount is None:
        return fail("Enter a valid amount")
    reason = text_field(request.data, "reason").strip()
    if len(reason) < 5:
        return fail("A reason (min 5 characters) is required for manual credits")
    # Bound insider/abuse risk on the highest-value operator action: a per-credit
    # ceiling and a per-operator rolling-24h cap (settings-driven), independent of
    # the idempotency guard (which only stops *accidental* double credits).
    from decimal import Decimal as _D

    from django.conf import settings

    max_one = _D(str(getattr(settings, "ADMIN_MAX_MANUAL_CREDIT", "500000")))
    if amount > max_one:
        from common import approvals

        if not approvals.required_for("wallet.credit"):
            return fail(f"Amount exceeds the single manual-credit limit of ₦{max_one:,.0f}. "
                        "A larger credit needs a second approver (set "
                        "OPS_REQUIRE_DUAL_APPROVAL to enable that route).",
                        status=403, code="credit_limit")
        # Held, not performed. Nothing is credited until a DIFFERENT operator
        # approves, and the approval executes this same function's money core.
        req = approvals.submit(
            "wallet.credit",
            payload={"uid": u.id, "amount": str(amount), "reason": reason,
                     "idempotency_key": text_field(request.data, "idempotency_key")},
            requested_by=request.staff, reason=reason)
        audit(request, "wallet.manual_credit_requested", target=f"u_{u.id}",
              after={"amount": str(amount), "reason": reason, "approval_id": req.pk})
        response = ok(pending_approval=True, approval_id=req.pk, uid=u.id, amount=str(amount),
                  message=("Above your single-credit limit — sent to a second operator "
                           "for approval. Nothing has been credited yet."))
        # ok() puts keyword args in the body; the HTTP status is set here, as
        # wa_broadcast does: "accepted, not performed" is what 202 means.
        response.status_code = 202
        return response

    return _perform_manual_credit(
        user=u, amount=amount, reason=reason,
        actor=request.staff, idempotency_key=request.data.get("idempotency_key"),
        single_cap=max_one)


def _perform_manual_credit(*, user, amount, reason, actor, idempotency_key=None,
                           single_cap=None, maker=None):
    """The money core of a manual credit, shared by the direct path and the
    dual-approval executor.

    Extracted rather than duplicated deliberately: this is the one operator action that
    creates money from nothing, and a second implementation of it — even a careful one —
    would be a second place for the caps, the idempotency key and the audit row to
    drift out of agreement.

    `single_cap=None` waives the per-credit ceiling, which is correct only on the
    approved path: that ceiling's documented remedy IS a second approver, so enforcing
    it after one has approved would make the approval route useless. The per-operator
    rolling-24h cap is NOT waived — it bounds the maker AND the approver, because two
    colluding operators is a different threat from one, and an unbounded approved path
    would become the weakest link.

    `maker` is the operator who REQUESTED an approved credit; `actor` on that path is
    the approver. Both are charged. Previously only `actor` was, so the maker's own cap
    was never consumed by anything they routed through approval — they could mint
    without limit for as long as they could find approvers, which is precisely the
    "weakest link" the paragraph above claims to prevent. The maker is also stamped on
    the audit row, because a cap that reads its own history cannot charge an operator
    whose involvement was never written down.
    """
    from datetime import timedelta as _td
    from decimal import Decimal as _D

    from django.conf import settings
    from django.db import transaction as _dbtx
    from django.utils import timezone as _tz

    from accounts.models import User as _User
    from common.http import idempotent_replay, spend_key
    from wallet.services import (DuplicateTransaction, UnbackedCredit, credit, existing_for_key,
                                 get_or_create_wallet)
    from whatsapp.models import AuditLog as _AL

    u = user
    if single_cap is not None and amount > single_cap:
        return fail(f"Amount exceeds the single manual-credit limit of ₦{single_cap:,.0f}. "
                    "A larger credit needs a second approver.", status=403, code="credit_limit")
    op = actor.email or actor.username or str(actor.id)
    since = _tz.now() - _td(hours=24)
    day_cap = _D(str(getattr(settings, "ADMIN_MANUAL_CREDIT_DAILY_CAP", "2000000")))
    # Derive a server-side idempotency key when the client omits one: the ledger's
    # unique (user, idempotency_key) constraint is PARTIAL (excludes ""), so a blank
    # key would let a double-submit credit twice. spend_key falls back to a
    # deterministic per-(user, amount, reason) key within a short window.
    key = spend_key(idempotency_key, u, "manual_credit", amount, reason)
    replay = idempotent_replay(existing_for_key(u, key))
    if replay is not None:
        return replay
    with _dbtx.atomic():
        # Serialize THIS operator's manual credits so the rolling-24h cap can't be
        # raced: without the lock, N concurrent credits each read spent=0, all pass
        # the check, and mint past the cap (the control this bounds). Locking the
        # operator's own staff row is a cheap per-operator mutex; credit() then
        # locks the target wallet row, in a consistent order (no deadlock).
        # An approved credit is charged to its maker as well (below), so the
        # maker's row is locked too. With only the approver's, two approvers
        # acting on the same maker's held credits at once each read the maker's
        # total before the other's row existed, and both passed the maker's cap.
        # Lowest pk first, so two such transactions cannot deadlock.
        for staff_pk in sorted({actor.id, *([maker.id] if maker else [])}):
            _User.objects.select_for_update().get(pk=staff_pk)
        # Scanned in Python over the 24h window rather than per-operator in SQL: a
        # credit is charged to whoever MADE it and whoever APPROVED it, and the maker
        # lives in the row's JSON. The window holds a handful of rows, and this loop
        # already existed.
        window = list(_AL.objects.filter(action="wallet.manual_credit", created__gte=since))

        def _spent_by(operator: str):
            total = _D("0")
            for row in window:
                after = row.after or {}
                if row.actor_id != operator and after.get("maker") != operator:
                    continue
                try:
                    total += _D(str(after.get("amount", "0")))
                except (TypeError, ValueError):
                    pass
            return total

        maker_op = ((maker.email or maker.username or str(maker.id)) if maker else op)
        # On the direct path the maker IS the actor, so there is one cap to check.
        to_charge = [(op, "your")]
        if maker_op != op:
            to_charge.append((maker_op, "the requesting operator's"))
        for who, label in to_charge:
            spent_today = _spent_by(who)
            if spent_today + amount > day_cap:
                return fail(f"This exceeds {label} ₦{day_cap:,.0f} daily manual-credit cap "
                            f"(₦{spent_today:,.0f} already in the last 24h).",
                            status=403, code="credit_daily_cap")
        before = get_or_create_wallet(u).balance
        try:
            txn = credit(
                u, amount, "Manual credit — operations",
                meta={"channel": "admin", "reason": reason,
                      "actor": (actor.email or actor.username)},
                idempotency_key=key,
            )
        except DuplicateTransaction:
            return idempotent_replay(existing_for_key(u, key))
        except UnbackedCredit:
            return fail("This customer has no Wema account yet, so no bank would hold this "
                        "credit (a settlement shortfall). Open their account first.",
                        status=409, code="bank_account_required")
        # Written with the ACTOR, not a request: on the approved path there is no
        # request in scope, and attributing the credit to the approver rather than the
        # maker is what makes the trail readable.
        _AL.objects.create(
            actor_type="admin", actor_id=op, action="wallet.manual_credit",
            target=f"u_{u.id}", before={"balance": str(before)},
            after={"balance": str(before + amount), "amount": str(amount),
                   "reason": reason, "maker": maker_op})
    return ok(success=True, uid=u.id, reference=txn.reference,
              amount=str(amount), balance=_num(before + amount))


# --------------------------------------------------------------------------- #
# Dual approval (maker/checker) — the queue for actions held for a second operator.
# --------------------------------------------------------------------------- #
from common import approvals as _approvals  # noqa: E402

PAGE_APPROVALS = 100


@_approvals.register("wallet.credit", capability="money")
def _execute_approved_credit(payload, approver, approval_request=None):
    """Run an approved manual credit through the SAME money core the direct path uses.

    The single-credit ceiling is waived here and only here: that ceiling's documented
    remedy is a second approver, so still enforcing it after one has approved would
    make the whole route pointless. Every other control — the rolling-24h cap, the
    idempotency key, the ledger's own guards — applies unchanged.
    """
    from decimal import Decimal

    user = _get_user(payload.get("uid"))
    if user is None:
        raise ValueError(f"user {payload.get('uid')} no longer exists or is now staff")
    res = _perform_manual_credit(
        user=user, amount=Decimal(str(payload["amount"])), reason=payload.get("reason", ""),
        actor=approver, idempotency_key=payload.get("idempotency_key") or None,
        single_cap=None,
        # Charge the requester's cap too. `actor` here is the APPROVER, so without
        # this the maker's own 24h cap is never consumed by anything they route
        # through approval.
        maker=getattr(approval_request, "requested_by", None))
    # _perform_manual_credit returns an HttpResponse either way; surface the body so a
    # refusal (e.g. the daily cap) is recorded on the request rather than looking like
    # a success.
    import json as _json

    body = _json.loads(res.content or b"{}")
    if res.status_code != 200:
        raise ValueError(body.get("message") or f"credit refused ({res.status_code})")
    return body


@staff_endpoint(methods=("POST",), perm="money")
def reversal_resolution(request):
    """Submit a quarantined payout resolution for a second operator.

    POST ``{reference?, evidence_reference, disposition, reason,
    confirmed_amount?}``. This endpoint never moves money; every disposition is
    unconditionally held for maker/checker execution. ``reference`` may be blank
    for a bank-return case that has not yet been attached to a payout.
    """
    from decimal import Decimal, InvalidOperation

    from wallet.models import Transaction
    from wallet.services import (REVERSAL_RESOLUTION_DISPOSITIONS,
                                 is_bank_payout,
                                 reversal_quarantine_evidence)
    from whatsapp.models import ApprovalRequest

    reference = text_field(request.data, "reference").strip()
    evidence_reference = text_field(request.data, "evidence_reference").strip()
    disposition = text_field(request.data, "disposition").strip()
    reason = text_field(request.data, "reason").strip()
    if disposition not in REVERSAL_RESOLUTION_DISPOSITIONS:
        return fail("Choose a valid reversal-resolution disposition")
    if len(reason) < 12:
        return fail("A resolution reason (min 12 characters) is required")
    payout = None
    if reference:
        payout = (Transaction.objects.filter(reference=reference,
                                             direction=Transaction.OUT).first())
        if payout is None or not is_bank_payout(payout):
            return fail("Active reversal quarantine not found", status=404)
    elif not evidence_reference:
        return fail("Choose an evidence reference", status=400)
    try:
        evidence_snapshot = reversal_quarantine_evidence(
            payout, evidence_reference)
    except ValueError as exc:
        return fail(str(exc), status=409, code="evidence_selection_required")

    confirmed_amount = request.data.get("confirmed_amount")
    if evidence_snapshot.get("state") == "conflict":
        try:
            confirmed = Decimal(str(confirmed_amount))
            observed = {Decimal(str(value)) for value in
                        evidence_snapshot.get("observed_amounts", [])}
        except (InvalidOperation, TypeError, ValueError):
            return fail("Choose one of the observed bank amounts", status=409,
                        code="confirmed_amount_required")
        if not confirmed.is_finite() or confirmed <= 0 or confirmed not in observed:
            return fail("Choose one of the observed bank amounts", status=409,
                        code="confirmed_amount_required")
        confirmed_amount = str(confirmed)
    else:
        confirmed_amount = ""

    existing = (ApprovalRequest.objects
                .filter(action="wallet.reversal_quarantine_resolution",
                        status=ApprovalRequest.PENDING,
                        payload__evidence_snapshot__evidence_id=
                            evidence_snapshot["evidence_id"])
                .first())
    if existing is not None:
        expected = {
            "reference": reference,
            "disposition": disposition,
            "reason": reason,
            "evidence_snapshot": evidence_snapshot,
            "confirmed_amount": confirmed_amount,
        }
        if existing.payload == expected:
            return ok(success=True, pending_approval=True, approval_id=existing.pk,
                      message="This payout already has a pending resolution request.")
        return fail(
            "This payout already has a different pending resolution request",
            status=409, code="approval_pending",
        )

    approval = _approvals.submit(
        "wallet.reversal_quarantine_resolution",
        payload={"reference": reference, "disposition": disposition,
                 "reason": reason, "evidence_snapshot": evidence_snapshot,
                 "confirmed_amount": confirmed_amount},
        requested_by=request.staff,
        reason=reason,
    )
    audit(request, "wallet.reversal_resolution_requested", target=reference,
          after={"disposition": disposition, "reason": reason,
                 "approval_id": approval.pk})
    return ok(success=True, pending_approval=True, approval_id=approval.pk,
              message="A second finance operator must approve this resolution.")


@_approvals.register("wallet.reversal_quarantine_resolution",
                     capability="money", always=True)
def _execute_reversal_resolution(payload, approver, approval_request=None):
    from wallet.services import resolve_reversal_quarantine

    if approval_request is None:
        raise ValueError("Approval context is required")
    return resolve_reversal_quarantine(
        payload.get("reference", ""),
        disposition=payload.get("disposition", ""),
        reason=payload.get("reason", ""),
        evidence_snapshot=payload.get("evidence_snapshot") or {},
        actor=approver,
        approval_id=approval_request.pk,
        confirmed_amount=payload.get("confirmed_amount"),
    )


@staff_endpoint(methods=("GET", "POST"), perm="money")
def reversal_cases(request):
    """List the ordinary finance queue for matched and unmatched bank returns."""
    from wallet.models import ReversalEvidence
    from wallet.services import REVERSAL_RESOLUTION_DISPOSITIONS

    cases = (ReversalEvidence.objects
             .filter(state__in=(ReversalEvidence.ACTIVE, ReversalEvidence.CONFLICT))
             .select_related("user", "payout", "ledger_transaction")
             .prefetch_related("observations", "associated_payouts")
             .order_by("first_seen", "pk")[:200])
    rendered = []
    for case in cases:
        payout_references = {
            row.reference for row in case.associated_payouts.all()
        }
        if case.payout_id:
            payout_references.add(case.payout.reference)
        payout_references = sorted(payout_references)
        rendered.append({
            "id": case.pk,
            "state": case.state,
            "reason": case.reason,
            "provider": case.provider,
            "provider_reference": case.provider_reference,
            "ledger_reference": case.ledger_reference,
            # Keep the singular field for existing clients while giving the
            # portal every durable association when one bank row implicates
            # more than one payout.
            "payout_reference": (case.payout.reference if case.payout_id
                                 else (payout_references[0]
                                       if len(payout_references) == 1 else "")),
            "payout_references": payout_references,
            "user_id": case.user_id,
            "customer": (getattr(case.user, "email", "")
                         or getattr(case.user, "phone", "") or str(case.user_id)),
            "original_amount": str(case.amount),
            "observed_amounts": [
                str(row.amount) for row in case.observations.all()
            ],
            "version": case.version,
            "first_seen": case.first_seen.isoformat(),
            "last_seen": case.last_seen.isoformat(),
        })
    return ok(success=True,
              dispositions=sorted(REVERSAL_RESOLUTION_DISPOSITIONS),
              cases=rendered)


@staff_endpoint(methods=("GET", "POST"), perm="money")
def card_funding_cases(request):
    """List card loads whose issuer outcome/projection needs finance review.

    The response is deliberately an allowlist. Provider response bodies and
    card tokens never cross into the operator browser.
    """
    from cards.models import VirtualCard
    from cards.services import CARD_FUNDING_DISPOSITIONS
    from wallet.models import Transaction

    rows = list(
        Transaction.objects.filter(
            direction=Transaction.OUT, meta__card_funding=True,
        ).filter(
            Q(transaction_status=Transaction.PENDING, meta__reconcile=True)
            | Q(transaction_status=Transaction.SUCCESS,
                meta__card_balance_review=True)
        ).select_related("user").order_by("created", "pk")[:200]
    )
    card_ids = []
    for txn in rows:
        try:
            card_ids.append(int((txn.meta or {}).get("card") or 0))
        except (TypeError, ValueError):
            continue
    last4_by_id = dict(VirtualCard.objects.filter(pk__in=card_ids)
                       .values_list("pk", "last4"))
    cases = []
    for txn in rows:
        meta = txn.meta if isinstance(txn.meta, dict) else {}
        if (txn.transaction_status == Transaction.SUCCESS
                and meta.get("card_balance_applied") is True):
            # A stale review flag cannot make a fully resolved projection
            # actionable again.
            continue
        try:
            card_id = int(meta.get("card") or 0)
        except (TypeError, ValueError):
            card_id = 0
        cases.append({
            "reference": txn.reference,
            "user_id": txn.user_id,
            "customer": (txn.user.email or txn.user.phone or str(txn.user_id)),
            "amount": str(txn.amount),
            "currency": txn.currency,
            "ledger_status": txn.transaction_status,
            "review_type": ("projection" if meta.get("card_balance_review") is True
                            else "issuer_outcome"),
            "dispositions": ([
                choice for choice in sorted(CARD_FUNDING_DISPOSITIONS)
                if choice in {"confirm_projection_applied", "apply_missing_projection"}
            ] if meta.get("card_balance_review") is True else [
                choice for choice in sorted(CARD_FUNDING_DISPOSITIONS)
                if choice in {"confirm_loaded", "confirm_failed"}
            ]),
            "card_last4": str(last4_by_id.get(card_id) or "")[-4:],
            "created": txn.created.isoformat(),
        })
    return ok(success=True, dispositions=sorted(CARD_FUNDING_DISPOSITIONS),
              cases=cases)


@staff_endpoint(methods=("GET", "POST"), perm="money")
def funding_review_cases(request):
    """List active wallet-funding holds using bounded correlation fields."""
    from wallet.models import FundingIntent
    from wallet.services import FUNDING_REVIEW_DISPOSITIONS

    intents = (FundingIntent.objects.filter(
        meta__funding_review__active=True,
    ).select_related("user").order_by("updated", "pk")[:200])
    cases = []
    for intent in intents:
        meta = intent.meta if isinstance(intent.meta, dict) else {}
        review = meta.get("funding_review")
        review = review if isinstance(review, dict) else {}
        evidence = review.get("evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        cases.append({
            "reference": intent.reference,
            "user_id": intent.user_id,
            "customer": (intent.user.email or intent.user.phone
                         or str(intent.user_id)),
            "amount": str(intent.amount),
            "status": intent.status,
            "credited": bool(intent.credited),
            "dispositions": ([
                choice for choice in sorted(FUNDING_REVIEW_DISPOSITIONS)
                if choice == "confirm_existing_credit"
            ] if intent.credited or intent.status == FundingIntent.PAID else [
                choice for choice in sorted(FUNDING_REVIEW_DISPOSITIONS)
                if choice != "confirm_existing_credit"
            ]),
            "provider": str(meta.get("provider") or "")[:40],
            "provider_reference": str(
                evidence.get("provider_reference")
                or meta.get("provider_reference") or ""
            )[:160],
            "review_reason": str(review.get("reason") or "")[:80],
            "observed_amount": str(review.get("observed_amount") or "")[:80],
            "observed_currency": str(review.get("currency") or "")[:12],
            "evidence_reference": str(
                evidence.get("evidence_reference")
                or evidence.get("event_id") or ""
            )[:160],
            "updated": intent.updated.isoformat(),
        })
    return ok(success=True, dispositions=sorted(FUNDING_REVIEW_DISPOSITIONS),
              cases=cases)


@staff_endpoint(methods=("POST",), perm="money")
def card_funding_resolution(request):
    """Submit a stuck card load for mandatory maker/checker resolution.

    The finance operator must first verify issuer-side evidence.  This endpoint
    only records that proposed accounting treatment; a different finance
    operator executes it through the common approval queue.
    """
    from cards.services import CARD_FUNDING_DISPOSITIONS
    from wallet.models import Transaction
    from whatsapp.models import ApprovalRequest

    reference = text_field(request.data, "reference").strip()
    disposition = text_field(request.data, "disposition").strip()
    reason = text_field(request.data, "reason").strip()
    evidence_reference = text_field(
        request.data, "evidence_reference"
    ).strip()[:160]
    if disposition not in CARD_FUNDING_DISPOSITIONS:
        return fail("Choose a valid card-funding disposition")
    if len(reason) < 12:
        return fail("A resolution reason (min 12 characters) is required")
    if len(evidence_reference) < 4:
        return fail("An issuer evidence reference is required")
    txn = (Transaction.objects.filter(reference=reference,
                                      direction=Transaction.OUT).first())
    meta = txn.meta if txn is not None and isinstance(txn.meta, dict) else {}
    pending_load = (txn is not None
                    and txn.transaction_status == Transaction.PENDING
                    and bool(meta.get("reconcile")))
    projection_review = (txn is not None
                         and txn.transaction_status == Transaction.SUCCESS
                         and meta.get("card_balance_review") is True
                         and meta.get("card_balance_applied") is not True)
    if (txn is None or not meta.get("card_funding")
            or not (pending_load or projection_review)):
        return fail("Unresolved card funding not found", status=404)
    try:
        confirmed_amount = Decimal(str(request.data.get("confirmed_amount")))
    except (InvalidOperation, TypeError, ValueError):
        return fail("Confirmed amount must exactly match the card-funding request")
    if not confirmed_amount.is_finite() or confirmed_amount != txn.amount:
        return fail("Confirmed amount must exactly match the card-funding request")
    snapshot = {
        "reference": txn.reference,
        "amount": str(txn.amount),
        "card": str(meta.get("card") or ""),
        "created": txn.created.isoformat(),
        "status": txn.transaction_status,
        "card_balance_applied": meta.get("card_balance_applied"),
        "card_balance_review": bool(meta.get("card_balance_review")),
    }
    payload = {
        "reference": reference,
        "disposition": disposition,
        "reason": reason,
        "evidence_reference": evidence_reference,
        "confirmed_amount": str(confirmed_amount),
        "snapshot": snapshot,
    }
    existing = (ApprovalRequest.objects
                .filter(action="wallet.card_funding_resolution",
                        status=ApprovalRequest.PENDING,
                        payload__reference=reference)
                .first())
    if existing is not None:
        if existing.payload == payload:
            return ok(success=True, pending_approval=True, approval_id=existing.pk,
                      message="This card funding already has a pending resolution request.")
        return fail("This card funding already has a different pending resolution request",
                    status=409, code="approval_pending")
    approval = _approvals.submit(
        "wallet.card_funding_resolution", payload=payload,
        requested_by=request.staff, reason=reason,
    )
    audit(request, "wallet.card_funding_resolution_requested", target=reference,
          after={"disposition": disposition, "reason": reason,
                 "evidence_reference": evidence_reference,
                 "confirmed_amount": str(confirmed_amount),
                 "approval_id": approval.pk})
    return ok(success=True, pending_approval=True, approval_id=approval.pk,
              message="A second finance operator must approve this resolution.")


@_approvals.register("wallet.card_funding_resolution",
                     capability="money", always=True)
def _execute_card_funding_resolution(payload, approver, approval_request=None):
    from cards.services import resolve_card_funding
    from wallet.models import Transaction

    if approval_request is None:
        raise ValueError("Approval context is required")
    txn = Transaction.objects.filter(reference=payload.get("reference", "")).first()
    meta = txn.meta if txn is not None and isinstance(txn.meta, dict) else {}
    current_snapshot = ({
        "reference": txn.reference,
        "amount": str(txn.amount),
        "card": str(meta.get("card") or ""),
        "created": txn.created.isoformat(),
        "status": txn.transaction_status,
        "card_balance_applied": meta.get("card_balance_applied"),
        "card_balance_review": bool(meta.get("card_balance_review")),
    } if txn is not None else {})
    if current_snapshot != (payload.get("snapshot") or {}):
        raise ValueError(
            "Card-funding evidence changed after submission; create a new approval"
        )
    return resolve_card_funding(
        payload.get("reference", ""),
        disposition=payload.get("disposition", ""),
        reason=payload.get("reason", ""),
        actor=approver,
        approval_id=approval_request.pk,
    )


@staff_endpoint(methods=("POST",), perm="money")
def funding_resolution(request):
    """Submit an ambiguous wallet top-up for mandatory maker/checker review."""
    from wallet.models import FundingIntent
    from wallet.services import (FUNDING_REVIEW_DISPOSITIONS,
                                 funding_review_evidence,
                                 hold_funding_review)
    from whatsapp.models import ApprovalRequest

    reference = text_field(request.data, "reference").strip()
    disposition = text_field(request.data, "disposition").strip()
    reason = text_field(request.data, "reason").strip()
    evidence_reference = text_field(
        request.data, "evidence_reference"
    ).strip()[:160]
    if disposition not in FUNDING_REVIEW_DISPOSITIONS:
        return fail("Choose a valid funding-resolution disposition")
    if len(reason) < 12:
        return fail("A resolution reason (min 12 characters) is required")
    if len(evidence_reference) < 4:
        return fail("A provider evidence reference is required")

    intent = FundingIntent.objects.filter(reference=reference).first()
    review = ((intent.meta or {}).get("funding_review") or {}) if intent else {}
    if intent is None:
        return fail("Active funding review not found", status=404)
    active_review = isinstance(review, dict) and review.get("active") is True
    if (intent.credited or intent.status == FundingIntent.PAID) and not active_review:
        return fail("Active funding review not found", status=404)
    # Validate everything the request carries before the hold below: a request
    # refused here must leave the top-up exactly as it was.
    confirmed_amount = ""
    if disposition in {"confirm_paid", "confirm_existing_credit"}:
        try:
            amount = Decimal(str(request.data.get("confirmed_amount")))
        except (InvalidOperation, TypeError, ValueError):
            return fail("Confirmed amount must exactly match the funding request")
        if not amount.is_finite() or amount != intent.amount:
            return fail("Confirmed amount must exactly match the funding request")
        confirmed_amount = str(amount)

    if not active_review:
        # Ambiguous provider POSTs can remain pending without ever receiving a
        # webhook.  Let a finance maker explicitly place that exact intent on a
        # durable hold before requesting resolution; the checker still owns all
        # money movement and late callbacks cannot bypass the new hold.
        hold_funding_review(
            reference, reason="operator_resolution_requested",
            observed_currency="NGN",
            evidence={"source": "operator_request",
                      "evidence_reference": evidence_reference},
        )
        intent.refresh_from_db()
        # The hold stops this top-up crediting on its own, so who placed it is
        # recorded even if no approval request follows.
        audit(
            request, "wallet.funding_review_held", target=reference,
            after={"reason": "operator_resolution_requested",
                   "evidence_reference": evidence_reference},
        )

    payload = {
        "reference": reference,
        "disposition": disposition,
        "reason": reason,
        "confirmed_amount": confirmed_amount,
        "evidence_reference": evidence_reference,
        "evidence_snapshot": funding_review_evidence(intent),
    }
    existing = (ApprovalRequest.objects
                .filter(action="wallet.funding_review_resolution",
                        status=ApprovalRequest.PENDING,
                        payload__reference=reference)
                .first())
    if existing is not None:
        if existing.payload == payload:
            return ok(
                success=True, pending_approval=True, approval_id=existing.pk,
                message="This funding review already has a pending resolution request.",
            )
        return fail(
            "This funding review already has a different pending resolution request",
            status=409, code="approval_pending",
        )

    approval = _approvals.submit(
        "wallet.funding_review_resolution", payload=payload,
        requested_by=request.staff, reason=reason,
    )
    audit(
        request, "wallet.funding_resolution_requested", target=reference,
        after={"disposition": disposition, "reason": reason,
               "evidence_reference": evidence_reference,
               "approval_id": approval.pk},
    )
    return ok(
        success=True, pending_approval=True, approval_id=approval.pk,
        message="A second finance operator must approve this resolution.",
    )


@_approvals.register("wallet.funding_review_resolution",
                     capability="money", always=True)
def _execute_funding_resolution(payload, approver, approval_request=None):
    from wallet.services import resolve_funding_review

    if approval_request is None:
        raise ValueError("Approval context is required")
    return resolve_funding_review(
        payload.get("reference", ""),
        disposition=payload.get("disposition", ""),
        reason=payload.get("reason", ""),
        confirmed_amount=payload.get("confirmed_amount"),
        evidence_reference=payload.get("evidence_reference", ""),
        evidence_snapshot=payload.get("evidence_snapshot") or {},
        actor=approver,
        approval_id=approval_request.pk,
    )


# --------------------------------------------------------------------------- #
# Balances with no bank account behind them (test / staff wallets)
# --------------------------------------------------------------------------- #
WRITE_OFF_ACTION = "wallet.unbacked_balance_writeoff"


@staff_endpoint(methods=("GET", "POST"), perm="money")
def unbacked_balance_cases(request):
    """List wallets holding money with no bank account, and what built each balance.

    The settlement report pages on these. Real customer money is funded into the
    customer's new account (prepare_settlement_funding); a confirmed test or staff
    balance is written off through unbacked_balance_writeoff below.
    """
    from django.contrib.auth import get_user_model

    from wallet.models import Transaction
    from wallet.services import wallet_expected_balance
    from wallet.unbacked import origins_text, unbacked_wallets
    from whatsapp.models import ApprovalRequest

    entries = unbacked_wallets()[:200]
    ids = [entry["user_id"] for entry in entries]
    users = {u.pk: u for u in get_user_model().objects.filter(pk__in=ids)}
    pending_txn = set(Transaction.objects.filter(
        user_id__in=ids, transaction_status=Transaction.PENDING,
    ).values_list("user_id", flat=True))
    pending_approval = {}
    for row in ApprovalRequest.objects.filter(action=WRITE_OFF_ACTION,
                                              status=ApprovalRequest.PENDING):
        payload = row.payload if isinstance(row.payload, dict) else {}
        pending_approval.setdefault(payload.get("user_id"), row.pk)
    cases = []
    for entry in entries:
        user = users.get(entry["user_id"])
        cases.append({
            "user_id": entry["user_id"],
            "customer": ((user.email or user.phone or str(user.pk)) if user
                         else str(entry["user_id"])),
            "balance": f"{entry['balance']:.2f}",
            "origins": origins_text(entry),
            "next_step": entry["next_step"],
            "pending_transaction": entry["user_id"] in pending_txn,
            "ledger_agrees": wallet_expected_balance(entry["user_id"]) == entry["balance"],
            "pending_approval_id": pending_approval.get(entry["user_id"]),
        })
    return ok(success=True, cases=cases)


@staff_endpoint(methods=("POST",), perm="money")
def unbacked_balance_writeoff(request):
    """POST {user_id, amount, reason, confirm_test_account} — request a write-off.

    Nothing moves here. The request is checked exactly as the write-off itself
    would check it, then held for a DIFFERENT finance operator, whose approval
    runs wallet.unbacked.write_off_unbacked_balance with the evidence the maker
    saw. Only a confirmed test or staff balance belongs here: real customer money
    is owed and is funded into the customer's new account instead.
    """
    from wallet.unbacked import WRITE_OFF_NOTE_MAX, WriteOffRefused, write_off_unbacked_balance
    from whatsapp.models import ApprovalRequest

    user_id = id_field(request.data, "user_id")
    if user_id is None or not 0 < user_id < 2 ** 63:
        return fail("Choose a wallet to write off")
    # A reason typed over two lines is still one reason: fold line breaks and tabs,
    # which the ledger note refuses, into single spaces.
    reason = " ".join(text_field(request.data, "reason").split())
    if not 12 <= len(reason) <= WRITE_OFF_NOTE_MAX:
        return fail("Say whose account this is and who confirmed it is a test or staff "
                    f"balance (12-{WRITE_OFF_NOTE_MAX} characters)")
    if request.data.get("confirm_test_account") is not True:
        return fail("Confirm this is a test or staff balance, not customer money")
    try:
        review = write_off_unbacked_balance(user_id, request.data.get("amount"), reason,
                                            apply=False)
    except WriteOffRefused as exc:
        return fail(str(exc), status=409, code="write_off_refused")
    if review.get("already_posted"):
        return fail("This write-off was already posted", status=409, code="write_off_refused")

    payload = {
        "user_id": user_id,
        "amount": review["amount"],
        "operator_reference": reason,
        "origins": review["origins"],
        "balance_before": review["balance_before"],
        "reference": review["reference"],
    }
    existing = (ApprovalRequest.objects
                .filter(action=WRITE_OFF_ACTION, status=ApprovalRequest.PENDING,
                        payload__user_id=user_id)
                .first())
    if existing is not None:
        if existing.payload == payload:
            return ok(success=True, pending_approval=True, approval_id=existing.pk,
                      message="This write-off is already waiting for a second operator.")
        return fail("A different write-off for this wallet is already waiting for approval",
                    status=409, code="approval_pending")

    approval = _approvals.submit(WRITE_OFF_ACTION, payload=payload,
                                 requested_by=request.staff, reason=reason)
    audit(request, "wallet.unbacked_writeoff_requested", target=f"user:{user_id}",
          after={"amount": review["amount"], "origins": review["origins"],
                 "reason": reason, "approval_id": approval.pk})
    return ok(success=True, pending_approval=True, approval_id=approval.pk,
              message="A second finance operator must approve this write-off.")


@_approvals.register(WRITE_OFF_ACTION, capability="money", always=True)
def _execute_unbacked_writeoff(payload, approver, approval_request=None):
    from wallet.unbacked import write_off_unbacked_balance

    if approval_request is None:
        raise ValueError("Approval context is required")
    result = write_off_unbacked_balance(
        payload.get("user_id"), payload.get("amount"), payload.get("operator_reference"),
        apply=True, actor=approver, approval=approval_request,
        expected_origins=payload.get("origins") or {},
    )
    if result.get("already_posted"):
        return {"success": True, "status": "already_posted", "reference": result["reference"]}
    return {"success": True, "status": "posted", "reference": result["reference"],
            "amount": result["amount"], "balance_after": result["balance_after"]}


#: The console's evidence lookup: at most this many days per request. A week of
#: bank history is one call, so 90 days is about 13 calls.
EVIDENCE_MAX_DAYS = 90
#: Seconds the console spends reading bank history before it stops and says
#: how far it got. Cloudflare closes a request to the API at about 100 seconds,
#: and one bank call can take 30, so this leaves room to answer.
EVIDENCE_HISTORY_BUDGET_SECONDS = 50
#: Ledger entries listed beside the bank rows, newest first.
EVIDENCE_LEDGER_ROWS = 100


def _evidence_wallet_lookup(data):
    """Find the one wallet a console evidence lookup names.

    Accepts ``customer`` (or the older ``user_id``): a user id, a phone number
    in any common Nigerian form (0803…, 234803…, +234 803…, spaces allowed) or
    an email address. Returns ``(wallet, matched_by, error_response)``.
    """
    import re

    from wallet.models import Wallet

    raw = data.get("customer")
    if raw is None:
        raw = data.get("user_id")
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None, None, fail("Enter a user id, phone number or email")
    text = str(raw).strip()
    if not text or len(text) > 254 or any(ord(ch) < 32 for ch in text):
        return None, None, fail("Enter a user id, phone number or email")
    wallets = Wallet.objects.all()
    if "@" in text:
        matched_by, matches = "email", wallets.filter(user__email__iexact=text)
    else:
        digits = re.sub(r"[\s().-]", "", text)
        digits = digits[1:] if digits.startswith("+") else digits
        if not digits.isdigit():
            return None, None, fail("Enter a user id, phone number or email")
        if re.fullmatch(r"[1-9][0-9]{0,8}", digits):
            matched_by, matches = "user_id", wallets.filter(user_id=int(digits))
        elif 10 <= len(digits) <= 15:
            matched_by, matches = "phone", wallets.filter(user__phone__endswith=digits[-10:])
        else:
            return None, None, fail("Enter a user id, phone number or email")
    found = list(matches.order_by("pk")[:2])
    if not found:
        return None, matched_by, fail("No wallet matches that user id, phone number or email",
                                      status=404)
    if len(found) > 1:
        return None, matched_by, fail("More than one customer matches. Enter the user id instead.",
                                      status=409)
    return found[0], matched_by, None


def _evidence_ledger_entries(user_id: int, start: str, end: str) -> tuple[list[dict], bool]:
    """The customer's own NGN ledger entries dated within the report window,
    newest first, as the console's transaction list already shows them (our
    reference, the service label, amount, direction and status). No metadata."""
    from datetime import date, datetime, time as dtime

    from wallet.management.commands.reconciliation_evidence import _category
    from wallet.models import Transaction

    tz = timezone.get_current_timezone()
    lower = timezone.make_aware(datetime.combine(date.fromisoformat(start), dtime.min), tz)
    upper = timezone.make_aware(datetime.combine(date.fromisoformat(end) + timedelta(days=1),
                                                 dtime.min), tz)
    rows = list(Transaction.objects.filter(user_id=user_id, currency="NGN", created__gte=lower,
                                           created__lt=upper)
                .only("reference", "service", "amount", "direction", "transaction_status", "created")
                .order_by("-created", "-pk")[:EVIDENCE_LEDGER_ROWS + 1])
    entries = [{
        "date": timezone.localdate(txn.created).isoformat(),
        "created": timezone.localtime(txn.created).isoformat(timespec="seconds"),
        "reference": txn.reference,
        "service": str(txn.service or "")[:120],
        "category": _category(txn.service),
        "direction": "out" if txn.direction == Transaction.OUT else "in",
        "amount": f"{txn.amount:.2f}",
        "status": txn.transaction_status,
    } for txn in rows[:EVIDENCE_LEDGER_ROWS]]
    return entries, len(rows) > EVIDENCE_LEDGER_ROWS


@ratelimit("ops_recon_evidence", limit=20, window=300)
@staff_endpoint(methods=("POST",), perm="money")
def reconciliation_evidence(request):
    """POST {customer, days?} — read-only bank-versus-ledger evidence for one wallet.

    ``customer`` is a user id, phone number or email (``user_id`` still works).
    The report is the same redacted one as ``manage.py reconciliation_evidence``:
    balances, totals and debit observations with reference fingerprints, never
    narrations, names or account numbers. The console adds the customer's own
    ledger entries for the same days, so a bank row can be matched to a
    reference. It reads the bank and changes nothing. One wallet and at most 90
    days per request; bank reads stop after a time budget and say how far they got.
    """
    from wallet.management.commands.reconciliation_evidence import build_evidence

    wallet, matched_by, error = _evidence_wallet_lookup(request.data)
    if error is not None:
        return error
    raw_days = request.data.get("days", EVIDENCE_MAX_DAYS)
    if (isinstance(raw_days, bool) or not isinstance(raw_days, int)
            or not 1 <= raw_days <= EVIDENCE_MAX_DAYS):
        return fail(f"days must be a whole number from 1 to {EVIDENCE_MAX_DAYS}")
    user_id = wallet.user_id
    try:
        report = build_evidence(wallet, days=raw_days, max_rows=50,
                                time_budget_seconds=EVIDENCE_HISTORY_BUDGET_SECONDS)
    except Exception:  # noqa: BLE001 — provider/database text must not reach the page
        log.exception("reconciliation_evidence_failed user=%s", user_id)
        report = {"user_id": user_id, "read_only": True, "status": "evidence_collection_failed"}
    report["matched_by"] = matched_by
    if report.get("from") and report.get("to"):
        try:
            report["ledger_entries"], report["ledger_entries_truncated"] = (
                _evidence_ledger_entries(user_id, report["from"], report["to"]))
        except Exception:  # noqa: BLE001
            log.exception("reconciliation_evidence_ledger_failed user=%s", user_id)
            report["ledger_entries"], report["ledger_entries_truncated"] = None, False
    audit(request, "wallet.reconciliation_evidence_viewed", target=f"user:{user_id}",
          after={"days": raw_days, "matched_by": matched_by, "status": report.get("status")})
    return ok(success=True, report=report)


def _approval_payload_for_portal(action: str, payload) -> dict:
    """Allowlist the small fields the queue needs to render.

    Approval payloads are durable server-side evidence snapshots.  The generic
    browser queue must not become a way to dump arbitrary provider responses or
    future secrets merely because a new approval action stores them.
    """
    value = payload if isinstance(payload, dict) else {}
    fields = {
        "whatsapp.broadcast": ("template_name", "category"),
        "wallet.credit": ("uid", "amount", "reason"),
        "wallet.reversal_quarantine_resolution": (
            "reference", "disposition", "reason", "confirmed_amount",
        ),
        "wallet.card_funding_resolution": (
            "reference", "disposition", "reason", "confirmed_amount",
            "evidence_reference",
        ),
        "wallet.funding_review_resolution": (
            "reference", "disposition", "reason", "confirmed_amount",
            "evidence_reference",
        ),
        WRITE_OFF_ACTION: ("user_id", "amount", "operator_reference"),
    }.get(action, ())
    clean = {key: value.get(key) for key in fields if value.get(key) is not None}
    if action == "wallet.reversal_quarantine_resolution":
        evidence = value.get("evidence_snapshot")
        if isinstance(evidence, dict):
            clean["evidence_reference"] = str(
                evidence.get("provider_reference")
                or evidence.get("inbound_reference")
                or evidence.get("ledger_reference")
                or evidence.get("evidence_id") or ""
            )[:160]
            clean["amount"] = str(
                value.get("confirmed_amount")
                or evidence.get("received_amount") or ""
            )[:40]
    elif action == "wallet.card_funding_resolution":
        snapshot = value.get("snapshot")
        if isinstance(snapshot, dict):
            clean["amount"] = str(snapshot.get("amount") or "")[:40]
    elif action == "wallet.funding_review_resolution":
        evidence = value.get("evidence_snapshot")
        if isinstance(evidence, dict):
            clean["amount"] = str(evidence.get("amount") or "")[:40]
    elif action == WRITE_OFF_ACTION:
        origins = value.get("origins")
        if isinstance(origins, dict):
            clean["origins"] = {str(k)[:20]: str(v)[:40] for k, v in list(origins.items())[:8]}
    return clean


def _approval_result_for_portal(result) -> dict:
    value = result if isinstance(result, dict) else {}
    allowed = (
        "success", "status", "reference", "disposition", "error",
        "broadcast_id", "queued", "movement", "card_balance_movement",
        "balance_after",
    )
    return {key: value.get(key) for key in allowed if value.get(key) is not None}


@staff_endpoint(methods=("POST",))
def approvals_list(request):
    """POST {status?} — the approval queue. Defaults to pending."""
    from whatsapp.models import ApprovalRequest

    raw_status = request.data.get("status") or ApprovalRequest.PENDING
    status = (raw_status.strip() if isinstance(raw_status, str)
              else ApprovalRequest.PENDING)
    # Filter by what this role may see before taking the page: filtering after
    # let a backlog of other teams' requests fill the page and hide this
    # role's own queue entirely.
    visible = _approvals.actions_for(CAN.get(request.role, set()))
    rows = list(ApprovalRequest.objects.filter(status=status, action__in=visible)
                .select_related("requested_by", "decided_by")
                .order_by("created", "pk")[:PAGE_APPROVALS])
    return ok(rows=[{
        "id": r.pk, "action": r.action,
        "payload": _approval_payload_for_portal(r.action, r.payload),
        "reason": r.reason,
        "status": r.status,
        "requested_by": (r.requested_by.email or r.requested_by.username),
        "decided_by": (r.decided_by.email or r.decided_by.username) if r.decided_by else "",
        "created": _ms(r.created), "decided": _ms(r.decided),
        "result": _approval_result_for_portal(r.result),
        # So the UI can grey out a request the viewer is not allowed to decide, instead
        # of offering a button that always fails.
        "is_own_request": r.requested_by_id == request.staff.id,
        "can_decide": r.requested_by_id != request.staff.id,
    } for r in rows])


@staff_endpoint(methods=("POST",))
def approvals_decide(request):
    """POST {id, approve, note?} — approve or reject a held action.

    Self-approval is refused in the service, not here, so no endpoint can forget it.
    """
    from common.approvals import ApprovalError, decide
    from whatsapp.models import ApprovalRequest

    try:
        req = ApprovalRequest.objects.get(pk=int(request.data.get("id") or 0))
    except (ApprovalRequest.DoesNotExist, TypeError, ValueError, OverflowError):
        return fail("Approval request not found", status=404)
    capability = _approvals.capability_for(req.action)
    if not capability or capability not in CAN.get(request.role, set()):
        return fail("Insufficient privileges for this action", status=403, code="forbidden")
    approve = request.data.get("approve")
    if not isinstance(approve, bool):
        return fail("approve must be true or false", status=400,
                    code="invalid_decision")
    note = request.data.get("note") or ""
    if not isinstance(note, str):
        return fail("note must be text", status=400, code="invalid_decision")
    try:
        decided = decide(req, approver=request.staff, approve=approve,
                         note=note)
    except ApprovalError as exc:
        return fail(str(exc), status=409, code="approval_conflict")
    # Same filter as the list: the stored result can carry more than a screen
    # should show.
    return ok(success=True, id=decided.pk, status=decided.status,
              result=_approval_result_for_portal(decided.result))


# --------------------------------------------------------------------------- #
# Operator MFA (TOTP)
# --------------------------------------------------------------------------- #
@staff_endpoint(methods=("POST",))
def mfa_status(request):
    """POST {} — whether this operator has a confirmed second factor."""
    from accounts.models import OperatorTotp

    row = OperatorTotp.objects.filter(user=request.staff).first()
    required = _mfa_required_for(request.staff)
    email_code = (_email_code_enabled() or required) and not (row and row.confirmed)
    return ok(enrolled=bool(row and row.confirmed),
              pending=bool(row and not row.confirmed),
              required=required,
              email_code=email_code,
              email_to=_masked_email(request.staff.email) if email_code else "")


@ratelimit("ops_mfa_enroll", limit=10, window=300)
@staff_endpoint(methods=("POST",))
def mfa_enroll(request):
    """POST {} — issue a fresh secret and the otpauth:// URI to scan.

    Re-enrolling replaces an UNCONFIRMED secret freely, but a CONFIRMED one requires a
    current code (below): otherwise any authenticated operator session could silently
    swap the second factor for one the attacker controls, which would make the whole
    factor decorative.
    """
    from accounts.models import OperatorTotp
    from accounts.totp import new_secret, provisioning_uri

    row = OperatorTotp.objects.filter(user=request.staff).first()
    if row and row.confirmed:
        from accounts.totp import verify
        code = text_field(request.data, "code")
        step = verify(row.plaintext_secret(), code, after_step=row.last_step)
        if step is None:
            return fail("Enter a current code from your existing authenticator to replace it.",
                        status=403, code="mfa_code_required")
        row.last_step = step
        row.save(update_fields=["last_step"])

    secret = new_secret()
    account = request.staff.email or request.staff.username
    OperatorTotp.objects.update_or_create(
        user=request.staff,
        defaults={"secret": secret, "confirmed": False, "last_step": 0,
                  "confirmed_at": None})
    audit(request, "ops.mfa_enroll_started", target=request.staff.username)
    # The secret is returned ONCE. There is no endpoint that re-displays it: an
    # authenticated session that could re-read it would be a permanent bypass.
    return ok(secret=secret, otpauth_uri=provisioning_uri(secret, account=account),
              message="Scan this in your authenticator, then confirm with a code.")


@ratelimit("ops_mfa_confirm", limit=10, window=300)
@staff_endpoint(methods=("POST",))
def mfa_confirm(request):
    """POST {code} — prove the secret was stored, and turn the factor on."""
    from django.utils import timezone as _tz

    from accounts.models import OperatorTotp
    from accounts.totp import verify

    row = OperatorTotp.objects.filter(user=request.staff).first()
    if row is None:
        return fail("Start enrolment first", status=400, code="not_enrolled")
    step = verify(row.plaintext_secret(), text_field(request.data, "code"),
                  after_step=row.last_step)
    if step is None:
        return fail("That code is not valid. Check your device clock and try the next code.",
                    status=403, code="mfa_invalid")
    row.confirmed = True
    row.confirmed_at = _tz.now()
    row.last_step = step
    row.save(update_fields=["confirmed", "confirmed_at", "last_step"])
    audit(request, "ops.mfa_enabled", target=request.staff.username)
    return ok(success=True, message="Two-factor authentication is on for your account.")


@ratelimit("ops_mfa_disable", limit=10, window=300)
@staff_endpoint(methods=("POST",))
def mfa_disable(request):
    """POST {code} — turn the factor off, proving possession first.

    A session alone is not enough. The realistic attack is a hijacked operator session
    (a shared machine, a stolen token): if that session could remove the factor, the
    factor only protects the login form and not the account.
    """
    from accounts.models import OperatorTotp
    from accounts.totp import verify

    # Allowed even where OPS_REQUIRE_MFA covers the role: without the app, sign-in
    # falls back to the emailed code, so the account still has a second factor.
    row = OperatorTotp.objects.filter(user=request.staff, confirmed=True).first()
    if row is None:
        return ok(success=True, message="Two-factor authentication was not enabled.")
    if verify(row.plaintext_secret(), text_field(request.data, "code"),
              after_step=row.last_step) is None:
        return fail("Enter a current code to turn two-factor off.", status=403,
                    code="mfa_invalid")
    row.delete()
    audit(request, "ops.mfa_disabled", target=request.staff.username)
    return ok(success=True, message="Two-factor authentication is off.")


def _mfa_required_for(user) -> bool:
    """Whether this operator MUST pass a second factor at every sign-in.

    With `OPS_REQUIRE_MFA` on, money- or settings-capable roles always need one:
    their authenticator code if they have set one up, otherwise a code emailed to
    the address on their account, even when `OPS_LOGIN_EMAIL_CODE` is switched off.
    So turning it on never locks out an operator who has not set up an
    authenticator. A read-only account can move nothing, so it is not covered.
    """
    from django.conf import settings

    if not getattr(settings, "OPS_REQUIRE_MFA", False):
        return False
    from .auth import staff_role

    return staff_role(user) in ("super_admin", "finance")


def _email_code_enabled() -> bool:
    """Whether operator sign-in needs a code emailed to the operator (settings)."""
    from django.conf import settings

    return bool(getattr(settings, "OPS_LOGIN_EMAIL_CODE", False))


def _masked_email(address: str) -> str:
    local, _, domain = (address or "").partition("@")
    return f"{local[:1]}•••@{domain}" if local and domain else "your email"


def _login_code_email(code: str) -> tuple[str, str, str]:
    """Subject, text and HTML for an operator sign-in code."""
    from django.utils.html import escape

    subject = f"{code} is your Zitch console sign-in code"
    text = (f"Your Zitch console sign-in code is {code}.\n\n"
            "It works once and expires in 10 minutes.\n\n"
            "If you did not just sign in to the Zitch operator console, someone has your "
            "password: change it now and tell a super admin.")
    html = (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:480px;margin:0 auto;'
        'padding:24px;color:#02344A">'
        '<p style="font-size:13px;letter-spacing:.12em;font-weight:700;margin:0 0 16px">ZITCH ADMIN</p>'
        '<p style="margin:0 0 8px">Your console sign-in code is</p>'
        f'<p style="font-size:32px;font-weight:700;letter-spacing:.3em;margin:0 0 16px">{escape(code)}</p>'
        '<p style="margin:0 0 16px;color:#4A6670">It works once and expires in 10 minutes.</p>'
        '<p style="margin:0;color:#4A6670;font-size:13px">If you did not just sign in to the Zitch '
        'operator console, someone has your password: change it now and tell a super admin.</p>'
        '</div>')
    return subject, text, html


def _email_code_error(user, code):
    """The emailed sign-in code: None once a correct code is given, else a reply.

    Runs only after a correct password on a staff account (all three sign-in
    forms check those first), so nobody without the password can make Zitch
    email an operator. Without a code it emails one and answers 401
    ``email_code_required`` (with ``mfa_pending`` set on the response, so the
    caller does not count it as a failed sign-in). A repeat within a minute
    reuses the code already sent. Wrong codes count against the code (five
    allowed) and against the account, like a wrong password.
    """
    import secrets as _secrets
    from datetime import timedelta as _td

    from django.conf import settings

    from accounts.models import OTP, OperatorLoginCode
    from utility.providers import send_email
    from whatsapp.ops import record_audit

    address = (user.email or "").strip()
    if "@" not in address:
        return fail("Sign-in codes go to the email address on your account, and yours has "
                    "none. Ask a super admin to add one.", status=403,
                    code="email_code_unavailable")
    masked = _masked_email(address)
    now = timezone.now()
    latest = (OperatorLoginCode.objects.select_for_update()
              .filter(user=user, used=False).order_by("-created", "-pk").first())
    live = (latest is not None and not latest.is_expired
            and latest.attempts < OperatorLoginCode.MAX_ATTEMPTS)
    code = (code or "").strip()
    if code:
        if not live:
            return fail("That code has expired. Sign in again to get a new one.", status=401,
                        code="email_code_expired")
        if not latest.matches(code):
            latest.attempts += 1
            latest.save(update_fields=["attempts"])
            if latest.attempts >= OperatorLoginCode.MAX_ATTEMPTS:
                return fail("That code is not right, and it has now been cancelled. Sign in "
                            "again to get a new one.", status=401, code="email_code_expired")
            return fail(f"That code is not right. Check the latest email sent to {masked}.",
                        status=401, code="email_code_invalid", sent_to=masked)
        latest.used = True
        latest.save(update_fields=["used"])
        return None

    def sent():
        response = fail(f"We emailed a 6-digit sign-in code to {masked}. Enter it to finish "
                        "signing in.", status=401, code="email_code_required", sent_to=masked)
        response.mfa_pending = True
        return response

    if live and (now - latest.created).total_seconds() < OperatorLoginCode.RESEND_AFTER_SECONDS:
        return sent()
    recent = OperatorLoginCode.objects.filter(user=user, created__gte=now - _td(hours=1)).count()
    if recent >= OperatorLoginCode.MAX_PER_HOUR:
        return fail("Too many sign-in codes have been sent to this account. Try again in an "
                    "hour.", status=429, code="email_code_limit")
    raw = f"{_secrets.randbelow(10 ** 6):06d}"
    subject, text, html = _login_code_email(raw)
    try:
        result = send_email(address, subject, text, html=html, timeout=10)
    except Exception:  # noqa: BLE001 — provider text never reaches the reply
        log.exception("ops_login_code_email_failed user=%s", user.pk)
        result = {"success": False}
    if result.get("mock"):
        if not settings.DEBUG:
            log.error("ops_login_code_email_unconfigured user=%s", user.pk)
            return fail("Sign-in codes cannot be emailed right now because email is not set "
                        "up. Ask an engineer to check it.", status=503,
                        code="email_code_unavailable")
        # Local development without an email key: the code goes to the console log.
        log.warning("ops_login_code_dev user=%s code=%s (DEBUG only; email not configured)",
                    user.pk, raw)
    elif not result.get("success"):
        log.warning("ops_login_code_email_failed user=%s", user.pk)
        return fail("We could not email your sign-in code. Try again in a minute.", status=503,
                    code="email_code_unavailable")
    OperatorLoginCode.objects.filter(user=user, used=False).update(used=True)
    OperatorLoginCode.objects.create(user=user, code_hash=OTP.hash_code(raw))
    record_audit("ops.login_code_sent", actor=user, target=user.username)
    return sent()


@transaction.atomic
def _mfa_login_error(user, code):
    """None when the operator may sign in; a failure response otherwise.

    * An operator with a CONFIRMED authenticator always needs its code.
      `mfa_required` tells the client to prompt for it rather than showing
      "wrong password" for a correct one.
    * Anyone else gets a code emailed to them when `OPS_LOGIN_EMAIL_CODE` is on,
      or when `OPS_REQUIRE_MFA` covers their role. The emailed code is a second
      factor in its own right, so requiring one never locks out an operator who
      has not set up an authenticator.
    """
    from accounts.models import OperatorTotp
    from accounts.totp import verify

    row = OperatorTotp.objects.select_for_update().filter(user=user, confirmed=True).first()
    if row is None:
        if _email_code_enabled() or _mfa_required_for(user):
            return _email_code_error(user, code)
        return None
    if not code:
        return fail("Enter the code from your authenticator app.", status=401,
                    code="mfa_required")
    step = verify(row.plaintext_secret(), code, after_step=row.last_step)
    if step is None:
        return fail("That code is not valid or has already been used.", status=401,
                    code="mfa_invalid")
    # Burn the step so the same code cannot be replayed inside its own window.
    row.last_step = step
    row.save(update_fields=["last_step"])
    return None
