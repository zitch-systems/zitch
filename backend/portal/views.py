"""Operator portal API (staff-only, role-gated) — the backend for the admin SPA.

Read endpoints serialize the *existing* models; mutations reuse the same
services the app/WhatsApp channels use (settle_or_refund, run_maturities,
send_text, SystemSetting) so the portal can never take a code path money
doesn't already take. Every mutation is appended to the AuditLog with
before/after (hard-rule #10).
"""
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.db.models import Count, F, Max, Q, Sum
from django.db.models.functions import Greatest, TruncDate
from django.utils import timezone

from accounts.kyc_steps import kyc_steps
from accounts.models import AccessToken, User, user_by_unique_email
from common.http import api, fail, id_field, ok, text_field, whole_number
from common.phones import whatsapp_number
from common.ratelimit import ratelimit
from loans.models import Loan
from cards.models import VirtualCard
from savings.models import FixedSave
from savings.services import run_maturities as run_maturities_service
from utility.providers import fx_quote, vtu_requery
from wallet.models import CurrencyWallet, Transaction, Wallet
from wallet.services import (is_bank_payout, is_vas_purchase,
                             pending_vas_purchases, settle_or_refund)
from whatsapp.models import (
    AuditLog,
    Broadcast,
    ConversationState,
    SystemSetting,
    WaMessageLog,
    WhatsAppLink,
)
from whatsapp.reply_facts import ERASED_NOTE
from whatsapp import ai
from whatsapp.how_to_video import asked_to_stop
from whatsapp.ops import record_audit
from whatsapp.router import reply as wa_reply

from . import ai_performance, attention, filters, onboarding
from .roles import CAPS, ROLES, caps_of, require_cap, role_of

PAGE = 100  # maximum rows returned by a list read


# --------------------------------------------------------------------------- #
# auth
# --------------------------------------------------------------------------- #
@api
@ratelimit("ops_login", limit=10, window=300)
def login(request):
    """POST /api/ops/login/ {identifier, password} -> {token, role, caps, name}

    Staff-only: a valid password on a non-staff account gets the same 401 as a
    wrong one, and the failure is audited so brute-force attempts on operator
    accounts are visible.
    """
    from common.http import mask_pii
    from common.ratelimit import (
        clear_login_failures, clear_operator_login_failures, login_locked, note_login_failure,
        note_operator_login_failure, operator_login_locked,
    )

    # text_field: a JSON number here raised, and it raised only when no account
    # matched, so a 500 against a 401 told a caller whether the account existed.
    ident = text_field(request.data, "identifier").strip()
    password = text_field(request.data, "password")
    if not ident or not password:
        return fail("identifier and password required")
    user = (User.objects.filter(Q(username__iexact=ident) | Q(phone=ident)).first()
            or user_by_unique_email(ident))
    # Per-account lockout on top of the per-IP ratelimit (@ratelimit above) — a
    # distributed brute force against one operator account is capped here. Counted
    # against every identifier the account answers to: keyed on the spelling
    # typed, the username, the email and the phone each had their own five tries.
    idents = {ident.lower()}
    if user is not None:
        idents |= {value.strip().lower() for value in (user.username, user.email, user.phone)
                   if value and value.strip()}

    def note_failure():
        for value in idents:
            note_login_failure("ops", value)
        # And once against the account itself, on the counter the Django admin,
        # the admin API and the customer sign-in share with this form.
        note_operator_login_failure(user)

    if any(login_locked("ops", value) for value in idents) or operator_login_locked(user):
        record_audit("ops.login_locked", target=mask_pii(ident), actor_type="system")
        return fail("Too many failed attempts. Try again later.", status=429, code="locked")
    if user is None:
        make_password(password)  # same hashing cost as a real check: no timing oracle
    if user is None or not user.check_password(password):
        note_failure()
        # Mask the identifier in the audit trail — a failed-login log must not be
        # a plaintext list of real operator emails/phones.
        record_audit("ops.login_failed", target=mask_pii(ident), actor_type="system")
        return fail("Invalid credentials", status=401)
    if not (user.is_staff and user.is_active):
        # Answered and counted exactly like a wrong password. A distinct reply
        # told anyone with a customer's phone whether they had guessed that
        # customer's password, on a budget apart from the customer lockout.
        note_failure()
        record_audit("ops.login_denied", actor=user, target=mask_pii(ident))
        return fail("Invalid credentials", status=401)
    # Second factor, shared with /api/admin/ so the two operator surfaces cannot
    # diverge — an MFA gate on one login form and not the other is no gate at all.
    from admin_api.views import _mfa_login_error
    mfa_error = _mfa_login_error(
        user, text_field(request.data, "code") or text_field(request.data, "mfa_code"))
    if mfa_error is not None:
        if getattr(mfa_error, "mfa_pending", False):
            return mfa_error  # a sign-in code was emailed; not a failed attempt
        note_failure()
        record_audit("ops.login_mfa_failed", target=mask_pii(ident), actor_type="system")
        return mfa_error
    for value in idents:
        clear_login_failures("ops", value)
    clear_operator_login_failures(user)
    # Admin-scoped, short-lived token so it never resolves on the mobile surface.
    token = AccessToken.issue(user, scope=AccessToken.ADMIN)
    record_audit("ops.login", actor=user, target=user.username)
    return ok(
        token=token.key,
        role=role_of(user),
        caps=caps_of(user),
        name=(f"{user.first_name} {user.last_name}".strip() or user.username),
        email=user.email,
    )


@api
@require_cap()
def logout(request):
    """POST /api/ops/logout/ — revoke the presented admin token server-side.

    Without this, the SPA's Sign out only cleared localStorage and the
    admin-scoped token stayed valid until its TTL — a copied token (shared
    machine, shoulder-surfed devtools) outlived the visible sign-out."""
    from common.http import resolve_token

    AccessToken.objects.filter(key=AccessToken._hash(resolve_token(request))).delete()
    record_audit("ops.logout", actor=request.user_obj, target=request.user_obj.username)
    return ok(success=True, message="Signed out")


# --------------------------------------------------------------------------- #
# serializers (tiny, view-shaped)
# --------------------------------------------------------------------------- #
def _kyc_level(u) -> str:
    if u.face_verified:
        return "face"
    if u.nin_verified:
        return "nin"
    if u.bvn_verified:
        return "bvn"
    return "pending"


def _user_row(u, links_by_user, wallets_by_user, cw_by_user, kyc) -> dict:
    link = links_by_user.get(u.id)
    wallets = {"NGN": float(wallets_by_user.get(u.id, Decimal("0")))}
    for ccy, bal in cw_by_user.get(u.id, []):
        wallets[ccy] = float(bal)
    return {
        "id": u.id,
        "name": (f"{u.first_name} {u.last_name}".strip() or u.username),
        "phone": u.phone or "",
        "email": u.email,
        "kyc": _kyc_level(u),
        "kycSteps": kyc["steps"],
        "kycNote": kyc["note"],
        "tier": u.tier,
        "status": "active" if u.is_active else "frozen",
        "joined": timezone.localtime(u.date_joined).strftime("%b %Y"),
        "wa": (link.status if link else "none"),
        "aiEnabled": bool(link and link.ai_enabled),
        "marketingOptIn": bool(link and link.marketing_opt_in),
        "wallets": wallets,
    }


_REVIEW_UNSET = object()


def _txn_row(t, review=_REVIEW_UNSET) -> dict:
    from wallet.review_state import transaction_review_map

    meta = t.meta if isinstance(t.meta, dict) else {}
    if review is _REVIEW_UNSET:
        review = transaction_review_map([t]).get(t.pk)
    under_review = review is not None
    review_kind = review[0] if review else ""
    amt = float(t.amount)
    if t.direction == Transaction.OUT:
        amt = -amt
    return {
        "id": t.reference,
        "user_id": t.user_id,
        "direction": t.direction,
        "user": (f"{t.user.first_name} {t.user.last_name}".strip() or t.user.username),
        "type": filters.txn_type(t.service),
        "channel": meta.get("channel") or "app",
        "desc": meta.get("description") or t.service,
        "amt": amt,
        "cur": t.currency,
        "fee": float(meta.get("fee") or 0),
        "status": ("under_review" if under_review else
                   "flagged" if meta.get("flagged") else
                   t.transaction_status.lower()),
        "underReview": under_review,
        "reviewKind": review_kind,
        "time": t.created.isoformat(),
        "canRequery": bool(
            t.transaction_status == Transaction.PENDING
            and meta.get("reconcile")
            and not under_review
            and is_vas_purchase(t)
            and not is_bank_payout(t)
        ),
    }


# --------------------------------------------------------------------------- #
# overview
# --------------------------------------------------------------------------- #
@api
@require_cap()
def summary(request):
    now = timezone.now()
    month_ago, week_ago = now - timedelta(days=30), now - timedelta(days=7)
    # Money is summed in naira only: adding a USD amount to an NGN one is
    # meaningless, and every conversion writes a leg in each currency, so an
    # all-currency sum also counted each conversion twice.
    success = Transaction.objects.filter(transaction_status=Transaction.SUCCESS, currency="NGN")

    # Bucket by the Lagos calendar day on both sides: TruncDate uses the
    # current time zone, so the day keys must too (a UTC date drops the last
    # hour of each Lagos day), and the window starts at a Lagos midnight so
    # the oldest bar is a whole day.
    today = timezone.localdate(now)
    days = [today - timedelta(days=i) for i in range(13, -1, -1)]
    window_start = timezone.make_aware(datetime.combine(days[0], time.min))
    by_day = dict(
        success.filter(created__gte=window_start)
        .annotate(d=TruncDate("created"))
        .values_list("d")
        .annotate(v=Sum("amount"))
    )
    # One leg per conversion: its naira leg (OUT when naira was sold, IN when
    # it was bought). A conversion has exactly one, so none is counted twice.
    fx_30d = success.filter(
        Q(service__icontains="fx") | Q(service__icontains="convert"),
        created__gte=month_ago,
    ).aggregate(v=Sum("amount"))["v"] or 0

    return ok(
        users=User.objects.filter(is_active=True, is_staff=False).count(),
        users_month=User.objects.filter(is_staff=False, date_joined__gte=month_ago).count(),
        volume_all=float(success.aggregate(v=Sum("amount"))["v"] or 0),
        volume_week=float(success.filter(created__gte=week_ago).aggregate(v=Sum("amount"))["v"] or 0),
        wa_linked=WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE).count(),
        fx_30d=float(fx_30d),
        volume_14d=[float(by_day.get(d, 0)) for d in days],
        success_rate=_success_rate(),
        providers=_providers(),
        latest=_latest_transaction_rows(),
    )


def _latest_transaction_rows():
    from wallet.review_state import transaction_review_map

    rows = list(Transaction.objects.select_related("user").order_by("-created")[:8])
    reviews = transaction_review_map(rows)
    return [_txn_row(row, reviews.get(row.pk)) for row in rows]


def _success_rate() -> float:
    agg = Transaction.objects.aggregate(
        total=Count("id"),
        good=Count("id", filter=Q(transaction_status=Transaction.SUCCESS)),
    )
    return round(100.0 * agg["good"] / agg["total"], 1) if agg["total"] else 100.0


def _providers() -> list:
    from django.conf import settings as st
    from utility.providers import _prembly_live, payout_live, sms_live, vtu_live

    rows = [
        ("Wema", "Funding · payouts · KYC", payout_live()),
        ("Bank bill payments", "Airtime · data · bills", vtu_live()),
        ("Fincra", "FX rates & settlement", bool(getattr(st, "FINCRA", {}).get("SECRET_KEY"))),
        ("Meta WhatsApp", "Chat channel", bool(st.WHATSAPP.get("TOKEN"))),
        ("Termii", "SMS / OTP", sms_live()),
        ("Resend", "Email / OTP fallback", bool(st.RESEND["API_KEY"])),
        ("Prembly", "KYC (face · address · ID)", _prembly_live()),
    ]
    return [
        {"name": n, "role": r, "status": "operational" if live else "mock", "uptime": "live" if live else "mock mode"}
        for n, r, live in rows
    ]


# --------------------------------------------------------------------------- #
# users & KYC
# --------------------------------------------------------------------------- #
def _user_rows(qs):
    users = list(qs[:PAGE])
    ids = [u.id for u in users]
    links = {l.user_id: l for l in WhatsAppLink.objects.filter(user_id__in=ids, status=WhatsAppLink.ACTIVE)}
    from wallet.services import customer_ngn_total
    bank_wallets = list(Wallet.objects.filter(user_id__in=ids))
    wallets = {w.user_id: customer_ngn_total(w) for w in bank_wallets}
    cws = {}
    for cw in CurrencyWallet.objects.filter(user_id__in=ids):
        cws.setdefault(cw.user_id, []).append((cw.currency, cw.balance))
    from wallet.tier_snapshot import show_tiers
    kyc = kyc_steps(users)
    show_tiers(kyc, bank_wallets)
    return [_user_row(u, links, wallets, cws, kyc[u.id]) for u in users]


@api
@require_cap()
@filters.filtered
def users(request, f):
    qs, page = f.paginate(filters.users(f))
    return ok(rows=_user_rows(qs), **page)


@api
@require_cap("users")
def user_action(request):
    action = request.data.get("action")
    user = User.objects.filter(id=id_field(request.data, "user_id"), is_staff=False).first()
    if user is None:
        return fail("User not found", status=404)
    if action == "freeze":
        before = {"is_active": user.is_active}
        user.is_active = False
        user.save(update_fields=["is_active"])
        user.end_sessions()  # a frozen account loses its sessions immediately
        record_audit("user.freeze", actor=request.user_obj, target=f"user:{user.id}",
                     before=before, after={"is_active": False})
    elif action == "unfreeze":
        before = {"is_active": user.is_active}
        user.is_active = True
        user.save(update_fields=["is_active"])
        record_audit("user.unfreeze", actor=request.user_obj, target=f"user:{user.id}",
                     before=before, after={"is_active": True})
    elif action == "unlock_pin":
        before = {"pin_locked_until": str(user.pin_locked_until or ""),
                  "pin_lockout_strikes": user.pin_lockout_strikes}
        user.pin_failed_attempts = 0
        user.pin_locked_until = None
        # Strikes too — otherwise the next wrong-PIN run after an unlock jumps
        # to the 24-hour tier, which is not what "unlock" means to the operator
        # doing it or the customer on the phone to them.
        user.pin_lockout_strikes = 0
        user.save(update_fields=["pin_failed_attempts", "pin_locked_until", "pin_lockout_strikes"])
        record_audit("user.pin_unlock", actor=request.user_obj, target=f"user:{user.id}", before=before)
    elif action in ("ai_on", "ai_off"):
        # Per-customer AI consent. Customers can set this themselves in chat
        # ("ai on"); support needs it too, for anyone who asks on a call.
        link = user.whatsapp_links.filter(status="active").first()
        if link is None:
            return fail("This user has no linked WhatsApp number", status=404)
        before = {"ai_enabled": link.ai_enabled}
        link.ai_enabled = action == "ai_on"
        link.save(update_fields=["ai_enabled"])
        record_audit("user.wa_ai", actor=request.user_obj, target=f"user:{user.id}",
                     before=before, after={"ai_enabled": link.ai_enabled})
    elif action == "tier2_retry":
        from whatsapp.verification_web import ask_to_retry_tier2

        if not user.is_active:
            return fail("This account is frozen", status=409)
        sent, message = ask_to_retry_tier2(user)
        if not sent:
            return fail(message, status=409)
        record_audit("user.tier2_retry", actor=request.user_obj, target=f"user:{user.id}")
        return ok(success=True, message=message)
    else:
        return fail("Unknown action")
    return ok(success=True)


@api
@require_cap()
@filters.filtered
def kyc_queue(request, f):
    """Only unverified submissions. If both are pending, show both on either search."""
    check = f.choice("check", ("bvn", "nin"))
    bvn = Q(bvn_hash__gt="", bvn_verified=False)
    nin = Q(nin_hash__gt="", nin_verified=False)
    qs = filters.customers(f).filter(is_active=True).filter({"bvn": bvn, "nin": nin}.get(check, bvn | nin))
    items, page = f.paginate(qs)
    rows = [
        {
            "user": (f"{u.first_name} {u.last_name}".strip() or u.username),
            "id": u.id,
            "type": "nin" if (u.nin_hash and not u.nin_verified) else ("bvn" if u.bvn_hash else "pending"),
            # Every unverified submission that "Clear" would discard, so the
            # dialog can name them all.
            "pending_checks": [c for c, h, v in (("bvn", u.bvn_hash, u.bvn_verified),
                                                 ("nin", u.nin_hash, u.nin_verified)) if h and not v],
            "submitted": u.date_joined.isoformat(),
            "note": f"BVN {'✓' if u.bvn_verified else '—'} · NIN {'✓' if u.nin_verified else '—'} · Face {'✓' if u.face_verified else '—'}",
            # The current tier. This used to read "1 → 2", predicting an upgrade
            # that clearing a submission never makes.
            "tier": u.tier,
        }
        for u in items
    ]
    return ok(rows=rows, **page)


@api
@require_cap("users")
@transaction.atomic
def kyc_review(request):
    """Clear unverified submissions; manual approval cannot grant identity proof."""
    approve = request.data.get("approve")
    if not isinstance(approve, bool):
        return fail("approve must be true or false")
    try:
        user_id = int(request.data.get("user_id"))
    except (TypeError, ValueError):
        return fail("User not found", status=404)
    user = User.objects.select_for_update().filter(id=user_id, is_staff=False).first()
    if user is None:
        return fail("User not found", status=404)
    before = {"tier": user.tier, "bvn_verified": user.bvn_verified, "nin_verified": user.nin_verified}
    if approve:
        record_audit("kyc.approval_blocked", actor=request.user_obj,
                     target=f"user:{user.id}", before=before,
                     after={"reason": "verification_required"})
        return fail("Identity verification must complete through the customer's secure verification flow. "
                    "Manual approval cannot verify BVN, NIN or liveness.",
                    status=409, code="verification_required")
    else:
        # Reject clears the UNVERIFIED submitted identifier(s), so the user drops
        # out of the review queue and must resubmit correct details. It was a
        # pure-audit no-op before, which meant a rejected row reappeared on every
        # queue load — the pile could never drain. Verified identities and the
        # derived tier are untouched (reject never revokes an accepted check).
        fields = []
        if user.bvn_hash and not user.bvn_verified:
            user.bvn_hash = user.bvn_last4 = ""
            fields += ["bvn_hash", "bvn_last4"]
        if user.nin_hash and not user.nin_verified:
            user.nin_hash = user.nin_last4 = ""
            fields += ["nin_hash", "nin_last4"]
        if fields:
            user.save(update_fields=fields)
    record_audit(
        "kyc.reject",
        actor=request.user_obj, target=f"user:{user.id}",
        before=before, after={"tier": user.tier, "bvn_verified": user.bvn_verified,
                              "nin_verified": user.nin_verified,
                              **({} if approve else {"submission_cleared": True})},
    )
    return ok(success=True, tier=user.tier)


# --------------------------------------------------------------------------- #
# transactions
# --------------------------------------------------------------------------- #
@api
@require_cap()
@filters.filtered
def transactions(request, f):
    from wallet.review_state import transaction_review_map

    qs = filters.ledger(f)
    # Hold a high-water mark across pages. New arrivals cannot shift older rows
    # to a different page mid-investigation. A refresh starts a new snapshot.
    through = f.integer("through_id", None)
    if through is None:
        through = Transaction.objects.order_by("-pk").values_list("pk", flat=True).first()
    if through:
        qs = qs.filter(pk__lte=through)
    items, page = f.paginate(qs)
    rows = list(items)
    reviews = transaction_review_map(rows)
    return ok(rows=[_txn_row(t, reviews.get(t.pk)) for t in rows], through_id=through, **page)


@api
@require_cap("money")
def txn_requery(request):
    """Requery a provider-timeout PENDING purchase and settle it — the same
    idempotent path the reconcile cron takes, for one transaction on demand."""
    ref = text_field(request.data, "reference").strip()
    txn = Transaction.objects.filter(reference=ref).first()
    if txn is None:
        return fail("Transaction not found", status=404)
    if not (txn.transaction_status == Transaction.PENDING and (txn.meta or {}).get("reconcile")):
        return fail("Only provider-pending purchases can be requeried", status=409)
    if is_bank_payout(txn):
        # A bank transfer settles via the reconcile_wema poller, not a VTU
        # requery — don't query the wrong provider for a reference it never saw.
        return fail("Bank transfers reconcile via the disbursement webhook; use bank transfer reconciliation", status=409)
    if not is_vas_purchase(txn):
        return fail(
            "This transaction cannot use bank bill-payment reconciliation",
            status=409,
            code="wrong_reconciliation_rail",
        )
    # Match canRequery even when an operator has a stale detail panel open.
    from wallet.review_state import transaction_review_map
    if txn.pk in transaction_review_map([txn]):
        return fail("This payment is under review", status=409, code="under_review")
    result = vtu_requery(txn.reference)
    status = settle_or_refund(txn, result)
    record_audit("txn.requery", actor=request.user_obj, target=ref,
                 before={"status": "pending"}, after={"status": status})
    return ok(success=True, status=status)


# --------------------------------------------------------------------------- #
# FX & treasury
# --------------------------------------------------------------------------- #
FX_CORRIDORS = ("USD", "GBP", "CAD", "CNY")


def _corridor_enabled(ccy: str) -> bool:
    if ccy == "CNY":
        return False  # settlement-blocked in code (§13); the setting can't enable it
    return SystemSetting.get(f"fx_corridor_{ccy.lower()}_enabled", "true") != "false"


@api
@require_cap()
def fx(request):
    margin = Decimal(SystemSetting.get("fx_margin_bps", "0") or "0")
    day_ago = timezone.now() - timedelta(hours=24)
    rates = []
    for ccy in FX_CORRIDORS:
        q = fx_quote(ccy, "NGN", Decimal("1"))
        provider = Decimal(str(q["rate"])) if q.get("success") else Decimal("0")
        customer = provider / (Decimal("1") - margin / Decimal("10000")) if provider else Decimal("0")
        # Naira sold into this currency in the last day: the NGN OUT leg that
        # wallet.forex writes with meta {"to": ccy}.
        vol = Transaction.objects.filter(
            Q(service__icontains="fx") | Q(service__icontains="convert"),
            transaction_status=Transaction.SUCCESS, created__gte=day_ago,
            currency="NGN", direction=Transaction.OUT, meta__to=ccy,
        ).aggregate(v=Sum("amount"))["v"] or 0
        rates.append({
            "pair": f"NGN/{ccy}",
            "provider": float(provider),
            "customer": float(customer),
            "vol24": float(vol),
            "settle": _corridor_enabled(ccy),
        })
    from wallet.unbacked import wallet_reporting_totals
    totals = wallet_reporting_totals()
    float_rows = [{"cur": "NGN", "bal": float(totals["live"]), "provider": "Wema"}]
    for row in CurrencyWallet.objects.values("currency").annotate(v=Sum("balance")).order_by("currency"):
        float_rows.append({"cur": row["currency"], "bal": float(row["v"] or 0), "provider": "Fincra"})
    return ok(margin=int(margin), rates=rates, float=float_rows,
              ngn_test_balance=float(totals["testing"]), ngn_test_wallets=totals["test_count"])


@api
@require_cap("money")
def fx_margin(request):
    try:
        bps = int(request.data.get("bps"))
    except (TypeError, ValueError, OverflowError):
        return fail("bps must be an integer")
    if not 0 <= bps <= 1000:
        return fail("bps must be between 0 and 1000")
    before = SystemSetting.get("fx_margin_bps", "0")
    SystemSetting.set("fx_margin_bps", str(bps))
    record_audit("fx.margin_update", actor=request.user_obj, target="fx_margin_bps",
                 before={"bps": before}, after={"bps": bps})
    return ok(success=True, margin=bps)


@api
@require_cap("money")
def fx_corridor(request):
    ccy = text_field(request.data, "currency").upper()
    if ccy not in FX_CORRIDORS or ccy == "CNY":
        return fail("Corridor not toggleable" if ccy == "CNY" else "Unknown corridor")
    enabled = bool(request.data.get("enabled"))
    before = _corridor_enabled(ccy)
    SystemSetting.set(f"fx_corridor_{ccy.lower()}_enabled", "true" if enabled else "false")
    record_audit("fx.corridor_update", actor=request.user_obj, target=f"NGN/{ccy}",
                 before={"enabled": before}, after={"enabled": enabled})
    return ok(success=True)


# --------------------------------------------------------------------------- #
# products: loans / savings / cards
# --------------------------------------------------------------------------- #
@api
@require_cap()
@filters.filtered
def products(request, f):
    now = timezone.now()
    section = f.choice("section", ("loans", "savings", "cards"))
    models = {"loans": Loan, "savings": FixedSave, "cards": VirtualCard}
    queries = {name: model.objects.select_related("user").order_by("-created", "-pk")
               for name, model in models.items()}
    # Older clients request all three tabs together. Paged clients fetch only
    # the selected tab, and totals include every matching row, across pages.
    if section:
        qs = filters.product(queries[section], f, section, now)
        items, page = f.paginate(qs)
        if section == "loans":
            remaining = F("principal") + F("interest") - F("amount_repaid")
            stats = qs.filter(status=Loan.ACTIVE).aggregate(
                outstanding=Sum(Greatest(remaining, Decimal("0.00"))),
                overdue=Count("pk", filter=Q(due_date__lt=now)),
            )
            page.update(outstanding=float(stats["outstanding"] or 0), overdue=stats["overdue"])
        queries = {section: items}
    else:
        queries = {name: qs[:PAGE] for name, qs in queries.items()}
    loans = [
        {
            "id": l.reference,
            "user": (f"{l.user.first_name} {l.user.last_name}".strip() or l.user.username),
            "amt": float(l.principal),
            "tenor": f"{l.tenure_days}d",
            "rate": "",
            "outstanding": float(max(l.principal + l.interest - l.amount_repaid, 0)),
            "status": ("overdue" if l.status == Loan.ACTIVE and l.due_date < now else l.status),
            "due": timezone.localtime(l.due_date).strftime("%b %d, %Y"),
            "user_id": l.user_id,
        }
        for l in queries.get("loans", ())
    ]
    savings = [
        {
            "id": s.reference,
            "user": (f"{s.user.first_name} {s.user.last_name}".strip() or s.user.username),
            "principal": float(s.principal),
            "rate": f"{s.rate * 100:.1f}% p.a.",
            "maturity": timezone.localtime(s.matures_at).strftime("%b %d, %Y"),
            "payout": float(s.principal + s.interest),
            "status": ("paid" if s.paid_out else ("matured" if s.matures_at <= now else "active")),
        }
        for s in queries.get("savings", ())
    ]
    # The payout action always sweeps every eligible plan regardless of filters.
    matured_due = 0
    if not section or section == "savings":
        matured_due = FixedSave.objects.filter(paid_out=False, matures_at__lte=now, status=FixedSave.ACTIVE).count()
    cards = [
        {
            "id": c.id,
            "user": (f"{c.user.first_name} {c.user.last_name}".strip() or c.user.username),
            "last4": c.last4,
            "cur": "NGN",
            "bal": float(c.balance),
            "status": c.status,
        }
        for c in queries.get("cards", ())
    ]
    if section:
        return ok(rows={"loans": loans, "savings": savings, "cards": cards}[section],
                  matured_due=matured_due, **page)
    return ok(loans=loans, savings=savings, cards=cards, matured_due=matured_due)


@api
@require_cap("users")
def card_action(request):
    from utility.providers import card_set_status

    card = VirtualCard.objects.filter(id=id_field(request.data, "card_id")).first()
    if card is None:
        return fail("Card not found", status=404)
    # The operator asks for a state, not a flip. A toggle based on the row as it
    # is now would unfreeze a card that the customer or another operator froze
    # after the page loaded, while the dialog said "Freeze".
    wanted = str(request.data.get("status") or "")
    if wanted not in (VirtualCard.ACTIVE, VirtualCard.FROZEN):
        return fail("Say which state the card should be in: active or frozen.", status=400)
    if card.status == wanted:
        return fail(f"This card is already {wanted}. Refresh to see its current state.",
                    status=409, code="card_already_in_state", status_now=card.status)
    going_active = wanted == VirtualCard.ACTIVE
    # Freeze/unfreeze at the ISSUER first, exactly like the user-facing
    # cards.toggle_freeze. Flipping only our DB row left the real card active at
    # the issuer — an admin fraud-freeze that didn't actually stop the card.
    # ...and at the issuer that CREATED this card, with its masked PAN, as the
    # customer path does. See admin_api.views._staff_card_status.
    from admin_api.views import _staff_card_status

    refusal, result = _staff_card_status(card, card_set_status, active=going_active)
    if refusal is not None:
        return refusal
    if not result.get("success"):
        return fail(result.get("message", "Could not update card"), status=502)
    before = {"status": card.status}
    card.status = VirtualCard.ACTIVE if going_active else VirtualCard.FROZEN
    card.save(update_fields=["status"])
    record_audit("card.freeze_toggle", actor=request.user_obj, target=f"card:{card.id}",
                 before=before, after={"status": card.status})
    return ok(success=True, status=card.status)


@api
@require_cap("money")
def loan_remind(request):
    loan = Loan.objects.select_related("user").filter(reference=request.data.get("reference")).first()
    if loan is None:
        return fail("Loan not found", status=404)
    if loan.status != Loan.ACTIVE:
        return fail("This loan is already repaid.", status=409)
    link = WhatsAppLink.objects.filter(user=loan.user, status=WhatsAppLink.ACTIVE).first()
    if link is None:
        return fail("Borrower has no linked WhatsApp", status=409)
    outstanding = max(loan.principal + loan.interest - loan.amount_repaid, Decimal("0"))
    result = wa_reply(link.wa_msisdn,
                      f"Hi {loan.user.first_name or 'there'}, a reminder from Zitch: your loan "
                      f"({loan.reference}) has ₦{outstanding:,.2f} outstanding, due "
                      f"{timezone.localtime(loan.due_date):%b %d}. Open the app to repay.")
    # WhatsApp refuses free text to anyone who has not messaged in the last 24
    # hours, and wa_reply reports that rather than raising. Say so instead of
    # telling the operator the reminder went.
    if not (isinstance(result, dict) and result.get("success")):
        message = (result or {}).get("message") if isinstance(result, dict) else ""
        return fail(message or "WhatsApp did not deliver the reminder. The borrower may not have "
                    "messaged Zitch in the last 24 hours.", status=502, code="reminder_not_sent")
    record_audit("loan.reminder", actor=request.user_obj, target=loan.reference)
    return ok(success=True)


@api
@require_cap("money")
def maturities_run(request):
    from common.products import product_available, unavailable_response

    # Pay-out refuses while savings is unavailable; say so rather than 500.
    if not product_available("savings"):
        return unavailable_response("savings")
    n = run_maturities_service()
    record_audit("recon.maturities_run", actor=request.user_obj, after={"paid_out": n})
    return ok(success=True, paid_out=n)


@api
@require_cap("money")
def recon_run(request):
    """Requery + settle every provider-pending purchase — the cron's loop, on demand."""
    cutoff = timezone.now() - timedelta(minutes=5)
    # partner-bank VAS purchases only; bank-transfer payouts settle via the disbursement
    # webhook, not a partner-bank VAS requery (see wallet.services.pending_vas_purchases).
    pending = list(pending_vas_purchases(cutoff))
    settled = 0
    for txn in pending:
        if settle_or_refund(txn, vtu_requery(txn.reference)) != "pending":
            settled += 1
    record_audit("recon.vas_run", actor=request.user_obj,
                 after={"checked": len(pending), "settled": settled})
    return ok(success=True, settled=settled)


# --------------------------------------------------------------------------- #
# WhatsApp inbox / AI / broadcasts
# --------------------------------------------------------------------------- #
@api
@require_cap()
@filters.filtered
def inbox(request, f):
    grouped = (WaMessageLog.objects.exclude(ERASED_NOTE).order_by()
               .values("msisdn").annotate(last=Max("created")))
    recent, page = f.paginate(filters.inbox(grouped, f), default=50)
    last_seen = {r["msisdn"]: r["last"] for r in recent}
    rows = [{**chat, "last": last_seen[chat["msisdn"]].isoformat()}
            for chat in _chats(list(last_seen))]
    return ok(rows=rows, window_days=attention.WINDOW.days, **page)


def _chats(msisdns) -> list:
    """The row the inbox lists and the open chat's header shows, per number."""
    states = {c.msisdn: c for c in ConversationState.objects.select_related("assigned_agent").filter(msisdn__in=msisdns)}
    links = {
        l.wa_msisdn: l
        for l in WhatsAppLink.objects.filter(wa_msisdn__in=msisdns, status=WhatsAppLink.ACTIVE).select_related("user")
    }
    reasons = attention.read(msisdns)
    stopped = asked_to_stop(msisdns)
    rows = []
    for m in msisdns:
        st = states.get(m)
        link = links.get(m)
        chat = reasons.get(m) or {}
        last_in = chat.get("last_in")
        rows.append({
            "msisdn": m,
            "user": (f"{link.user.first_name} {link.user.last_name}".strip() or link.user.username) if link else "(unlinked)",
            "status": (st.status if st else "bot"),
            "aiEnabled": (st.ai_enabled if st else True),
            "agent": (st.assigned_agent.username if st and st.assigned_agent else None),
            "reason": chat.get("reason"),
            "resolved": chat.get("resolved", False),
            "stopped": m in stopped,
            "last_in": last_in.isoformat() if last_in else None,
        })
    return rows


#: What the log keeps of a voice note or a picture: no words from it are stored.
_MEDIA_LABELS = (("[audio]", "Voice note"), ("[image]", "Photo"))
_NO_SUCH_MESSAGE = "Could not find that message. Reload the chat."


@api
@require_cap()
@filters.filtered
def thread(request, f):
    msisdn = whatsapp_number(text_field(request.data, "msisdn"))
    if not msisdn:
        return fail("msisdn required")
    # The NEWEST 200, oldest-first for display, then older pages before the
    # message the console already holds.
    chat = WaMessageLog.objects.filter(msisdn=msisdn).exclude(ERASED_NOTE)
    messages = chat.filter(text__icontains=f.q) if f.q else chat
    total = messages.count()
    before = f.integer("before", None)
    if before is not None:
        edge = chat.filter(pk=before).values_list("created", flat=True).first()
        if edge is None:
            raise filters.InvalidFilter(_NO_SUCH_MESSAGE)
        messages = messages.filter(Q(created__lt=edge) | Q(created=edge, pk__lt=before))
    latest = list(messages.order_by("-created", "-id")[:201])
    msgs = [
        {
            "id": m.pk,
            "dir": m.direction.lower(),
            "text": m.text,
            "t": m.created.isoformat(),
            "intent": m.intent_json or None,
            "flagged": m.flagged,
            "agent": m.sent_by_agent,
            "delivered": not (m.direction == WaMessageLog.OUT and m.processing_error),
            "media": next((label for mark, label in _MEDIA_LABELS if m.text.startswith(mark)), None),
        }
        for m in reversed(latest[:200])
    ]
    row = _chats([msisdn])[0]
    # Anything the customer sent opens WhatsApp's reply window, a completed form too.
    last_in = (chat.filter(direction=WaMessageLog.IN).exclude(wa_message_id__startswith="flowexec-")
               .aggregate(at=Max("created"))["at"])
    row["last_in"] = last_in.isoformat() if last_in else None
    return ok(msgs=msgs, total=total, has_more=len(latest) > 200, chat=row)


#: Longer unanswered than this is stuck, and no longer holds up "resolved".
_ANSWERING = timedelta(minutes=15)


@api
@require_cap("wa")
def conv_resolve(request):
    """Mark a chat resolved up to the newest message the staff member has seen,
    or reopen it. Never messages the customer or changes the bot or the handover."""
    msisdn = whatsapp_number(text_field(request.data, "msisdn"))
    if not msisdn:
        return fail("msisdn required")
    chat = WaMessageLog.objects.filter(msisdn=msisdn)
    if not chat.exists():
        return fail("No messages from this number.")
    resolved = request.data.get("resolved") is True
    seen_at = None
    if resolved:
        seen = whole_number(request.data.get("seen"))
        seen_at = chat.filter(pk=seen).values_list("created", flat=True).first() if seen else None
        if seen_at is None:
            return fail(_NO_SUCH_MESSAGE)
        # A failure still to come would sit behind resolved_at and never show.
        if chat.filter(direction=WaMessageLog.IN, processed_at__isnull=True,
                       created__lte=seen_at,
                       created__gte=timezone.now() - _ANSWERING).exists():
            return fail("We're still answering this customer. Try again shortly.", status=409)
    convo = ConversationState.for_msisdn(msisdn)
    before = {"resolved_at": convo.resolved_at.isoformat() if convo.resolved_at else None}
    convo.resolved_at = seen_at
    convo.save(update_fields=["resolved_at", "updated"])
    record_audit("conversation.resolved" if resolved else "conversation.reopened",
                 actor=request.user_obj, target=f"wa:{msisdn}", before=before,
                 after={"resolved_at": seen_at.isoformat() if seen_at else None})
    return ok(success=True, resolved=resolved)


@api
@require_cap()
@filters.filtered
def ai_performance_report(request, f):
    return ok(**ai_performance.report(f))


@api
@require_cap()
@filters.filtered
def onboarding_report(request, f):
    return ok(**onboarding.report(f))


@api
@require_cap("wa")
def conv_ai(request):
    msisdn = whatsapp_number(text_field(request.data, "msisdn"))
    if not msisdn:
        return fail("msisdn required")
    convo = ConversationState.for_msisdn(msisdn)
    before = {"ai_enabled": convo.ai_enabled}
    convo.ai_enabled = bool(request.data.get("enabled"))
    convo.save(update_fields=["ai_enabled", "updated"])
    record_audit("conversation.ai_toggle", actor=request.user_obj, target=f"wa:{msisdn}",
                 before=before, after={"ai_enabled": convo.ai_enabled})
    return ok(success=True)


@api
@require_cap()
@filters.filtered
def broadcasts(request, f):
    qs = f.dates(Broadcast.objects.select_related("created_by"))
    if f.q:
        qs = qs.filter(Q(template_name__icontains=f.q) | Q(created_by__email__icontains=f.q)
                       | Q(created_by__username__icontains=f.q))
    for field, options in (("category", Broadcast.CATEGORIES), ("status", Broadcast.STATUSES)):
        value = f.choice(field, dict(options))
        if value:
            qs = qs.filter(**{field: value})
    items, page = f.paginate(qs.order_by("-created", "-pk"))
    rows = [
        {
            "id": b.id,
            "template": b.template_name,
            "category": b.category,
            "status": b.status,
            "created": timezone.localtime(b.created).strftime("%b %d, %Y"),
            "by": (b.created_by.email or b.created_by.username) if b.created_by else "system",
            "queued": b.count_queued, "sent": b.count_sent, "delivered": b.count_delivered,
            "read": b.count_read, "failed": b.count_failed, "unknown": b.count_unknown,
        }
        for b in items
    ]
    return ok(
        rows=rows,
        opted_in=WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE, marketing_opt_in=True).count(),
        linked=WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE).count(),
        **page,
    )


@api
@require_cap()
def ai_state(request):
    intents = [
        {
            "msisdn": m.msisdn,
            "text": m.text,
            "intent": m.intent_json,
            "t": m.created.isoformat(),
        }
        for m in WaMessageLog.objects.exclude(intent_json={}).order_by("-created")[:25]
    ]
    from whatsapp import llm

    cfg = llm.active_config()
    spec = llm.PROVIDERS.get(cfg["provider"]) or {}
    return ok(
        enabled=ai.global_enabled(),
        # Whether a model key is installed, for every role that can see this page.
        # It used to come only from ai-config (settings capability), so support and
        # finance were told "No model key saved" when one was. No key material here.
        configured=llm.configured(),
        provider_label=spec.get("label", cfg["provider"] or ""),
        model=cfg["model"] or "",
        # Per-user consent is the scope operators cannot set and cannot see, so
        # it is the one that silently explains "the AI is on and does nothing".
        # The customer grants it themselves by replying "ai on".
        linked=WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE).count(),
        consented=WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE, ai_enabled=True).count(),
        intents=intents,
    )


@api
@require_cap("ai")
def ai_global(request):
    enabled = bool(request.data.get("enabled"))
    before = ai.global_enabled()
    SystemSetting.set("ai_enabled_global", "true" if enabled else "false")
    record_audit("ai.global_toggle", actor=request.user_obj, target="ai_enabled_global",
                 before={"enabled": before}, after={"enabled": enabled})
    return ok(success=True, enabled=enabled)


@api
@require_cap("settings")
def ai_config(request):
    """GET-style: the provider catalogue plus what is configured right now.

    The API key is returned MASKED and never in full. An operator needs to know
    which key is installed, not what it is — and a console page that echoes live
    provider credentials turns every screen-share into a leak."""
    from whatsapp import llm

    cfg = llm.active_config()
    return ok(
        providers=[
            {"id": pid, "label": spec["label"], "default_model": spec["default_model"],
             "needs_base_url": pid == "custom", "key_url": spec["key_url"],
             "base_url": spec["base_url"]}
            for pid, spec in llm.PROVIDERS.items()
            if pid != "custom" or llm.custom_endpoint_allowed()
        ],
        provider=cfg["provider"],
        model=cfg["model"],
        base_url=cfg["base_url"],
        api_key_masked=llm.masked_key(cfg["api_key"]),
        configured=llm.configured(),
        enabled=ai.global_enabled(),
        **_voice_status(llm),
    )


def _voice_status(llm) -> dict:
    """What the console shows about voice notes: who transcribes them, whether
    the main provider already can, and the separate key (masked) if one is set."""
    voice = llm.voice_config()
    return dict(
        voice_providers=[{"id": pid, "label": llm.PROVIDERS[pid]["label"],
                          "key_url": llm.PROVIDERS[pid]["key_url"]}
                         for pid in llm.VOICE_PROVIDERS],
        voice_provider=SystemSetting.get(llm.K_VOICE_PROVIDER, "") or "",
        voice_key_masked=llm.masked_key(llm.stored_api_key(llm.K_VOICE_KEY)),
        voice_via_main=llm.active_config()["provider"] in llm.VOICE_PROVIDERS,
        voice_on=voice is not None,
        voice_label=voice["label"] if voice else "",
    )


@api
@require_cap("settings")
def ai_voice_save(request):
    """Set the speech-to-text provider and key used for voice notes when the
    main provider cannot transcribe (Claude). The key is stored encrypted and is
    replaced only when a new one is sent; provider "" turns voice notes off."""
    from whatsapp import llm

    provider = text_field(request.data, "provider").strip()
    if provider and provider not in llm.VOICE_PROVIDERS:
        return fail("Voice notes need OpenAI or Groq")
    before = SystemSetting.get(llm.K_VOICE_PROVIDER, "") or ""
    SystemSetting.set(llm.K_VOICE_PROVIDER, provider)
    raw_key = text_field(request.data, "api_key").strip()
    key_changed = bool(raw_key)
    if key_changed:
        llm.set_api_key(raw_key, llm.K_VOICE_KEY)
    if not provider:
        llm.set_api_key("", llm.K_VOICE_KEY)
        key_changed = True
    record_audit("ai.voice_config", actor=request.user_obj, target=provider or "off",
                 before={"provider": before}, after={"provider": provider, "key_changed": key_changed})
    return ok(success=True, **_voice_status(llm))


@api
@require_cap("settings")
def ai_config_save(request):
    """Set provider / model / base URL / key. The key is stored encrypted and is
    only replaced when a new one is supplied — so saving a model change does not
    require re-pasting the credential (and does not silently wipe it)."""
    from whatsapp import llm

    provider = text_field(request.data, "provider").strip()
    if provider not in llm.PROVIDERS:
        return fail("Unknown provider")
    if provider == "custom" and not llm.custom_endpoint_allowed():
        return fail("Custom model endpoints are disabled in production.", status=403)
    spec = llm.PROVIDERS[provider]
    model = (request.data.get("model") or "").strip() or spec["default_model"]
    base_url = (request.data.get("base_url") or "").strip().rstrip("/")
    if provider == "custom" and not base_url:
        return fail("A custom provider needs its OpenAI-compatible base URL")
    # Only a custom endpoint is operator-supplied; the built-in providers carry
    # their own vetted URLs and must not be re-validated (or blocked) here.
    if provider == "custom":
        err = llm.base_url_error(base_url)
        if err:
            return fail(err)
    else:
        # ...so nothing supplied for them is kept. Stored unvalidated, it used to
        # replace the provider's own URL (llm.active_config).
        base_url = ""
    if not model:
        return fail("Choose a model")

    before = llm.active_config()
    SystemSetting.set(llm.K_PROVIDER, provider)
    SystemSetting.set(llm.K_MODEL, model)
    SystemSetting.set(llm.K_BASE_URL, base_url)
    raw_key = (request.data.get("api_key") or "").strip()
    key_changed = bool(raw_key)
    if key_changed:
        llm.set_api_key(raw_key)

    # Audited WITHOUT the key, before or after — an audit trail is read by more
    # people than the settings page is.
    record_audit("ai.config", actor=request.user_obj, target=provider,
                 before={"provider": before["provider"], "model": before["model"],
                         "base_url": before["base_url"]},
                 after={"provider": provider, "model": model, "base_url": base_url,
                        "key_changed": key_changed})
    cfg = llm.active_config()
    return ok(success=True, provider=cfg["provider"], model=cfg["model"],
              base_url=cfg["base_url"], api_key_masked=llm.masked_key(cfg["api_key"]),
              configured=llm.configured())


@api
@require_cap("settings")
def ai_test(request):
    """Live round-trip against the configured provider. An operator should learn
    a key is wrong here, not from customers getting nonsense."""
    from whatsapp import llm

    res = llm.test_connection()
    voice = llm.test_voice()
    record_audit("ai.test", actor=request.user_obj, target=llm.active_config()["provider"],
                 after={"ok": res["ok"], "voice_ok": voice["ok"]})
    return ok(success=res["ok"], message=f"{res['message']} {voice['message']}",
              voice_ok=voice["ok"])


@api
@require_cap("settings")
def django_admin(request):
    """Deep links into the Django admin for the models operators actually need.

    The portal owns the daily workflows; the Django admin is the escape hatch for
    the long tail. Surfacing it here means an operator does not have to be told a
    secret URL — and the link only appears for a superuser, since that is what
    the admin itself requires. Anyone else is told plainly rather than sent to a
    login they cannot pass.
    """
    if not request.user_obj.is_superuser:
        return ok(available=False,
                  message="The Django admin is restricted to superusers. Ask an owner to make the change.")
    from django.conf import settings as dj_settings

    # The admin is only mounted when DJANGO_ADMIN_ENABLED is on; links to an
    # unmounted admin would all 404.
    if not getattr(dj_settings, "DJANGO_ADMIN_ENABLED", False):
        return ok(available=False,
                  message="The Django admin is switched off on this server (DJANGO_ADMIN_ENABLED).")
    base = "/admin/"
    return ok(
        available=True,
        base=base,
        sections=[
            {"label": "Users", "url": f"{base}accounts/user/"},
            {"label": "Wallets", "url": f"{base}wallet/wallet/"},
            {"label": "Transactions", "url": f"{base}wallet/transaction/"},
            {"label": "WhatsApp links", "url": f"{base}whatsapp/whatsapplink/"},
            {"label": "WhatsApp message log", "url": f"{base}whatsapp/wamessagelog/"},
            {"label": "System settings", "url": f"{base}whatsapp/systemsetting/"},
            {"label": "Audit log", "url": f"{base}whatsapp/auditlog/"},
        ],
    )


# --------------------------------------------------------------------------- #
# audit / recon / settings
# --------------------------------------------------------------------------- #
def _audit_row(a, emails):
    return {
        "actor": emails.get(a.actor_id, a.actor_id or "system"),
        "role": a.actor_type,
        "action": a.action,
        "target": a.target,
        "before": a.before,
        "after": a.after,
        "t": a.created.isoformat(),
    }


def _actor_emails(rows):
    ids = {a.actor_id for a in rows if a.actor_id}
    return {
        str(u.id): (u.email or u.username)
        for u in User.objects.filter(id__in=[i for i in ids if i.isdigit()])
    }


@api
@require_cap()
@filters.filtered
def audit(request, f):
    from django.db.models import CharField
    from django.db.models.functions import Cast

    q = f.q
    qs = f.dates(AuditLog.objects.order_by("-created", "-pk"))
    actor = f.choice("actor", ("user", "admin", "system"))
    if actor:
        qs = qs.filter(actor_type=actor)
    if q:
        # Console rows store the operator's numeric id, but the screen shows their
        # email, so a search for the email must also match their id.
        staff_ids = User.objects.filter(is_staff=True).filter(
            Q(email__icontains=q) | Q(username__icontains=q)).values_list(Cast("id", CharField()), flat=True)
        qs = qs.filter(Q(action__icontains=q) | Q(target__icontains=q) | Q(actor_id__icontains=q)
                       | Q(actor_id__in=staff_ids))
    rows, page = f.paginate(qs)
    emails = _actor_emails(rows)
    return ok(rows=[_audit_row(a, emails) for a in rows], **page)


@api
@require_cap()
@filters.filtered
def recon(request, f):
    from whatsapp.models import WebhookEvent

    section = f.choice("section", ("runs", "webhooks"))
    runs = AuditLog.objects.filter(action__startswith="recon.").order_by("-created", "-pk")
    events = WebhookEvent.objects.order_by("-created", "-pk")
    if section == "runs":
        if f.q:
            runs = runs.filter(Q(action__icontains=f.q) | Q(target__icontains=f.q))
        rows, page = f.paginate(f.dates(runs))
        emails = _actor_emails(rows)
        return ok(rows=[_audit_row(a, emails) for a in rows], providers=_providers(), **page)
    if section == "webhooks":
        events, page = f.paginate(filters.webhook_events(events, f))
    else:
        events = events[:PAGE]
    # Inbound callbacks are recorded in WebhookEvent, not AuditLog: nothing ever
    # wrote "webhook.*" audit rows, so the log read from there was always empty
    # and its "verified" badge was hard-coded. Serve the real outcome instead.
    # The stored payload stays out of the console.
    webhooks = [
        {"source": w.source, "outcome": w.outcome, "verified": w.verified,
         "http_status": w.http_status, "reference": w.reference, "action": w.action,
         "t": w.created.isoformat()}
        for w in events
    ]
    if section:
        return ok(rows=webhooks, providers=_providers(), **page)
    rows = list(runs[:PAGE])
    emails = _actor_emails(rows)
    return ok(rows=[_audit_row(a, emails) for a in rows], webhooks=webhooks, providers=_providers())


SETTING_DESCRIPTIONS = {
    "ai_enabled_global": "Master switch for the WhatsApp AI intent layer. Off ⇒ channel is fully menu-driven.",
    "wa_reauth_idle_minutes": ("Minutes after a PIN before WhatsApp asks for it again to show a "
                               "balance or history. Payments always ask. 0 disables the gate."),
    "fx_margin_bps": "Margin added over the provider rate on every conversion quote.",
    "fx_corridor_usd_enabled": "NGN/USD settlement corridor.",
    "fx_corridor_gbp_enabled": "NGN/GBP settlement corridor.",
    "fx_corridor_cad_enabled": "NGN/CAD settlement corridor.",
}


#: Rows whose VALUE must never reach a console screen. The settings table lists
#: every SystemSetting row, so anything secret stored there is rendered in full
#: to anyone who opens the page — llm_api_key_enc was, as ciphertext. Encrypted
#: is not the same as safe to display: it is still credential material on a
#: screen that gets shared, and llm.masked_key exists precisely to avoid it.
#: Substring match, so a future llm_api_key_v2 is covered without an edit.
_SECRET_SETTING_MARKERS = ("key", "secret", "token", "password", "_enc")

#: Editable from the console, with the type each value must parse as. Anything
#: not listed is shown but not writable: a money-math or security setting gets
#: its own audited endpoint (fx/margin, ai-global) rather than a free-text box.
#: Only settings some code reads. wa_pin_max_attempts, fx_quote_ttl_seconds,
#: broadcast_marketing_optin_only and cny_settlement_enabled were editable here
#: but nothing consumed them: an operator could "change" them, see the change
#: audited, and nothing happened.
_EDITABLE_SETTINGS = {
    "wa_reauth_idle_minutes": ("int", 0, 1440),
}


def _setting_default(key: str) -> str:
    """What the runtime uses when no row is saved, so the table never shows a
    blank for a setting that is in force."""
    from django.conf import settings as dj_settings

    return {
        "ai_enabled_global": "false",
        "wa_reauth_idle_minutes": str(getattr(dj_settings, "WA_REAUTH_IDLE_MINUTES", 1440)),
        "fx_margin_bps": "0",
    }.get(key, "")


def _is_secret_setting(key: str) -> bool:
    low = (key or "").lower()
    return any(marker in low for marker in _SECRET_SETTING_MARKERS)


def _clean_setting(key: str, raw):
    """(value, error). Console writes must parse as what their consumer reads —
    an unparseable wa_reauth_idle_minutes would fall back silently and an absurd
    one would disable a security gate by accident."""
    kind, low, high = _EDITABLE_SETTINGS[key]
    if kind == "bool":
        text = str(raw).strip().lower()
        if text not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
            return None, "Value must be true or false"
        return ("true" if text in {"true", "1", "yes", "on"} else "false"), None
    try:
        number = int(str(raw).strip())
    except (TypeError, ValueError):
        return None, "Value must be a whole number"
    if number < low or number > high:
        return None, f"Value must be between {low} and {high}"
    return str(number), None


@api
@require_cap()
def settings_view(request):
    keys = sorted(set(SETTING_DESCRIPTIONS) | set(SystemSetting.objects.values_list("key", flat=True)))
    rows = [
        {"key": k,
         "value": "••••••••" if _is_secret_setting(k) else (SystemSetting.get(k, "") or _setting_default(k)),
         "secret": _is_secret_setting(k),
         "editable": k in _EDITABLE_SETTINGS,
         "desc": SETTING_DESCRIPTIONS.get(k, "")}
        for k in keys
    ]
    team = [
        {
            "name": (f"{u.first_name} {u.last_name}".strip() or u.username),
            "email": u.email or u.username,
            "role": role_of(u),
        }
        for u in User.objects.filter(is_staff=True, is_active=True).order_by("username")
    ]
    perms = [
        {"perm": label, **{r: CAPS[r][cap] for r in ROLES}}
        for label, cap in [
            ("Reply / handover / resolve WhatsApp chats", "wa"),
            ("Send broadcasts", "broadcast"),
            ("Refund / requery transactions", "money"),
            ("Edit FX margin & corridors", "money"),
            ("Freeze users / KYC reviews", "users"),
            ("AI kill switch", "ai"),
            ("Manage team & settings", "settings"),
        ]
    ]
    return ok(settings=rows, team=team, perms=perms, roles=list(ROLES))


@api
@require_cap("settings")
def setting_save(request):
    """Write one allow-listed runtime setting, audited.

    Deliberately narrow. The console showed every setting and could save none of
    them, which reads as broken — but the answer is not a free-text box over
    every key: the ones that drive money math or a security decision keep their
    own endpoints, where the validation and the audit trail can be specific.
    """
    key = str(request.data.get("key") or "").strip()
    if key not in _EDITABLE_SETTINGS:
        return fail("That setting isn't editable here", status=400)
    value, error = _clean_setting(key, request.data.get("value"))
    if error:
        return fail(error, status=400)
    before = SystemSetting.get(key, "")
    SystemSetting.set(key, value)
    record_audit("settings.update", actor=request.user_obj, target=key,
                 before={"value": before}, after={"value": value})
    return ok(success=True, key=key, value=value)


def _vtpass_blockers():
    from utility import vtpass
    from utility.models import CablePlan, DataPlan

    common = ""
    if vtpass.mode() != "live" or not vtpass.catalogue_ready():
        common = "Live VTpass keys are required."
    elif not vtpass.ready():
        common = "Wema collection and refund settings or authenticated callbacks need verification."
    if common:
        return dict.fromkeys(vtpass.CATEGORIES, common)
    blockers = {}
    if not DataPlan.objects.filter(active=True, plan_code__startswith=vtpass.PLAN_PREFIX).exists():
        blockers["data"] = "Sync the live data catalogue first."
    if not CablePlan.objects.filter(active=True, cable_plan_code__startswith=vtpass.PLAN_PREFIX).exists():
        blockers["cable"] = "Sync the live TV catalogue first."
    return blockers


@api
@require_cap("settings")
def bill_providers(request):
    """Switch only future purchases. The transaction keeps its original provider."""
    from utility import vtpass

    blockers = _vtpass_blockers()
    if request.data:
        service = text_field(request.data, "service")
        provider = text_field(request.data, "provider")
        expected = text_field(request.data, "expected")
        if service not in vtpass.CATEGORIES or provider not in ("wema", "vtpass"):
            return fail("Choose a supported service and provider.", status=400)
        if vtpass.mode() != "live":
            return fail("Provider switching requires live mode.", status=409)
        if provider == "vtpass":
            if service in blockers:
                return fail(blockers[service], status=409)
            if not vtpass.live_wallet_available():
                return fail("Cannot confirm a funded VTpass wallet. Check the live keys and balance.", status=409)
        with transaction.atomic():
            row, _ = SystemSetting.objects.select_for_update().get_or_create(
                key="vas_provider_" + service,
                defaults={"value": "vtpass" if vtpass.selected() else "wema"})
            if expected != row.value:
                return fail("The provider changed. Refresh and try again.", status=409)
            if row.value != provider:
                row.value = provider
                row.save(update_fields=["value", "updated"])
                record_audit("bills.provider", actor=request.user_obj, target=service,
                             before={"provider": expected}, after={"provider": provider})
    return ok(services=[
        {"service": key, "label": label, "provider": "vtpass" if vtpass.selected(key) else "wema",
         "blocker": blockers.get(key, "")} for key, label in vtpass.CATEGORIES.items()
    ])
