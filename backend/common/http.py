"""Small helpers for JSON POST views without pulling in DRF.

The Expo app sends JSON bodies and authenticated calls pass the token in the
`Authorization: Bearer` header. A body-token compatibility switch exists only
for local/test builds; production keeps credentials out of request bodies and
the logs/analytics systems that commonly capture them.
"""
import functools
import hashlib
import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

log = logging.getLogger("zitch.security")


def ok(data=None, **extra):
    """A 200 response with exactly the keys the caller passes.

    Deliberately does NOT default `success: True`, even though the app branches on
    that flag and most callers pass it. A 200 here does not always mean the thing
    the customer asked for happened: a bank transfer that the rail queued, or whose
    POST timed out ambiguously, answers 200 with `pending` set and `success` LEFT
    OUT, precisely so the app says "processing" rather than "sent". Defaulting the
    flag would report money as delivered that is still in flight.

    So a handler that means success must say so. See email_verify_start/confirm for
    what forgetting costs.
    """
    payload = {}
    if data:
        payload.update(data)
    payload.update(extra)
    return JsonResponse(payload, status=200)


def send_limit_error(user, amount, *, biller=False) -> str | None:
    """User-facing reason `amount` can't be sent — tier cap or (at/above the
    large-txn threshold) missing face verification — or None if it's allowed.

    The single source of truth for the limit rules + copy, shared by the HTTP
    `check_send_limits` and non-HTTP callers (e.g. the WhatsApp router).

    Large transfers require durable, server-side face verification
    (`user.face_verified`, set via the provider-backed KYC face step) — not a
    per-request flag, which a caller hitting the API directly could just assert.
    """
    if amount > user.transaction_limit:
        return _over_limit_message(user, biller=biller)
    from accounts.models import User
    if amount >= User.LARGE_TXN_THRESHOLD and not user.face_verified:
        return "Face verification required for this amount."
    # A large spend from a device this account has never used needs the customer, not
    # just their credentials. Checked before the bank's cap because it is local and
    # free, and because it catches a takeover rather than a limit.
    from common.risk import new_device_step_up_error
    step_up = new_device_step_up_error(user, amount)
    if step_up:
        return step_up
    # The partner bank enforces its OWN per-tier caps on the NUBAN, on a different
    # ladder from ours — so an amount our tier allows can still be refused at the
    # gateway. Refusing here turns that into a clear message instead of a failed
    # payout that has to be reversed. Silent until the account's bank tier is known.
    from wallet.services import bank_spend_error
    return bank_spend_error(user, amount, biller=biller)


#: Set while a WhatsApp message or form is handled: a refusal said there never sends
#: the customer to the app.
_IN_CHAT = ContextVar("zitch_in_chat", default=False)


@contextmanager
def in_chat():
    token = _IN_CHAT.set(True)
    try:
        yield
    finally:
        _IN_CHAT.reset(token)


def _over_limit_message(user, *, biller=False) -> str:
    """Quote the most this customer can really send, as their limits screen does.

    The day's total can be lower than the limit for one payment: Tier 1 was told
    "limit of ₦50,000", tried ₦45,000, and was refused again because the bank
    allows ₦30,000 a day.
    """
    from accounts.views import _limit_state

    limits = _limit_state(user)
    most = Decimal(limits["tier_transaction_limit"])
    if biller:
        most = min(most, user.daily_bill_limit)
    own = user.self_txn_limit
    if own is not None and own < most:
        change = ("Our support team can help you change it." if _IN_CHAT.get()
                  else "You can change it in the Zitch app: Me → Account limits.")
        return f"This is above your own limit of ₦{own:,.0f} for one payment. {change}"
    more = "" if user.tier >= 3 else " Upgrade your KYC to send more."
    return f"This exceeds your Tier {user.tier} limit of ₦{most:,.0f}.{more}"


def velocity_exceeded(user) -> bool:
    """True if the user has made too many outbound money movements in a short
    window — the signature of a compromised account/PIN being drained. Counts OUT
    ledger rows in the last 10 minutes against VELOCITY_MAX_OUT_10MIN (settings;
    default 20 — far above any legitimate human pace). Disabled when the cap is 0.

    The channel-agnostic core, so HTTP (check_velocity) and non-HTTP callers (the
    WhatsApp router) share ONE fraud brake — a compromised WhatsApp session can't
    move funds faster than the app allows."""
    from django.conf import settings as dj_settings

    cap = int(getattr(dj_settings, "VELOCITY_MAX_OUT_10MIN", 20) or 0)
    if cap <= 0:
        return False
    from django.db.models import Q
    from wallet.models import Transaction

    from wallet.transfer_fees import FEE_FOR_KEY

    # A transfer to another bank writes its fee as a second OUT row; counting it
    # halved the brake (blocked on the 11th transfer, not the 21st).
    recent = (Transaction.objects.filter(
        Q(meta__internal_movement__isnull=True) | Q(meta__internal_movement=False),
        user=user, direction=Transaction.OUT,
        created__gte=timezone.now() - timedelta(minutes=10),
    ).exclude(meta__has_key=FEE_FOR_KEY).count())
    if recent >= cap:
        log.warning("velocity_blocked user=%s recent_out=%s cap=%s", user.id, recent, cap)
        return True
    return False


def check_velocity(user):
    """HTTP wrapper around `velocity_exceeded`: a 429 JsonResponse to surface, or
    None when within the limit."""
    if velocity_exceeded(user):
        return fail("Too many transactions in a short time. Please wait a few minutes and try again.",
                    status=429, code="velocity")
    return None


def check_send_limits(user, amount, *, biller=False):
    """HTTP wrapper around `send_limit_error`: returns an error JsonResponse if
    `amount` breaks a limit, otherwise None. Also applies the fraud velocity
    guard (check_velocity) — every money-send path funnels through here."""
    velocity = check_velocity(user)
    if velocity is not None:
        return velocity
    if amount > user.transaction_limit:
        return fail(
            send_limit_error(user, amount, biller=biller),
            status=403, code="limit_exceeded", tier=user.tier,
            transaction_limit=str(user.transaction_limit),
        )
    from accounts.models import User
    if amount >= User.LARGE_TXN_THRESHOLD and not user.face_verified:
        return fail(
            send_limit_error(user, amount, biller=biller),
            status=403, code="face_required",
            large_txn_threshold=str(User.LARGE_TXN_THRESHOLD),
        )
    return None


# --- Daily aggregate limits (per KYC tier) -----------------------------------
# Caps the *total* a user can move per category per day, on top of the
# per-transaction `check_send_limits`. WhatsApp onboarding (BVN -> Tier 2) caps
# at ₦1,000,000 transfers / ₦100,000 bills a day; full app KYC (Tier 3) raises
# them. The caps live on the user (per tier), so they apply identically whether
# the user transacts in the app or on WhatsApp.
# NGN→foreign FX conversions ("Convert NGN→…") move value out of the regulated
# NGN ledger just like a transfer, and the FX OUT row is written currency="NGN",
# so it's counted here (the non-NGN-source Convert rows carry a foreign currency
# and are excluded by _daily_spent's currency="NGN" filter).
_TRANSFER_PREFIXES = ("Transfer to", "Convert NGN")
# The "bill" bucket is really "non-transfer spend": airtime/data/cable/electricity
# plus the other spendable-cash outflows (betting funding, exam PINs, card funding).
# All of them already enforce the per-txn tier ceiling + face gate; folding them
# into one daily aggregate closes the gap where they escaped the daily cap entirely.
# The ledger labels these flows write must start with one of these prefixes.
# "Remita" (utility/views.py writes "Remita — <RRR>") was missing, so government
# payments escaped the daily bill cap and earlier Remita spend was never counted.
_BILL_PREFIXES = ("Airtime", "Data", "Cable", "Electricity", "Betting", "Exam", "Card funding",
                  "Remita")


def _daily_spent(user, prefixes) -> Decimal:
    """Sum of today's non-failed outbound NGN spend whose service label starts
    with any of `prefixes`, within the user's local day."""
    from django.db.models import Q, Sum
    from wallet.models import Transaction
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    label_q = Q()
    for p in prefixes:
        label_q |= Q(service__startswith=p)
    agg = (Transaction.objects
           .filter(label_q, user=user, direction=Transaction.OUT,
                   currency="NGN", created__gte=start)
           .exclude(transaction_status=Transaction.FAILED)
           .filter(Q(meta__internal_movement__isnull=True)
                   | Q(meta__internal_movement=False))
           .aggregate(s=Sum("amount")))
    return agg["s"] or Decimal("0")


FX_NGN_VALUE_KEY = "ngn_value"


def _fx_ngn_spent(user) -> Decimal:
    """Naira value of today's conversions sold from a foreign currency.

    Their OUT rows are in that currency, so _daily_spent (NGN only) never saw
    them and USD->GBP->CAD... ran uncapped past the first check. Each such row
    records the naira value it was capped at (wallet.forex.execute_fx).
    """
    from wallet.models import Transaction

    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    total = Decimal("0")
    rows = (Transaction.objects
            .filter(user=user, direction=Transaction.OUT, service__startswith="Convert ",
                    created__gte=start)
            .exclude(currency="NGN")
            .exclude(transaction_status=Transaction.FAILED)
            .values_list("meta", flat=True))
    for meta in rows:
        try:
            total += Decimal(str((meta or {}).get(FX_NGN_VALUE_KEY) or "0"))
        except (InvalidOperation, ValueError):
            continue
    return total


# Per-transaction minimums. One definition for both surfaces: these were
# duplicated as literals in the app views and the WhatsApp router and had
# drifted (WhatsApp accepted ₦10 transfers the app refused at ₦50, and ₦100
# electricity the app refused at ₦500), so the same account behaved differently
# depending on where the customer stood.
MIN_TRANSFER = Decimal("50")
MIN_AIRTIME = Decimal("50")
# Wema refuses electricity under ₦1,000 ("You cannot pay less than ₦1000.00 for this
# bill - Ikeja Electricity", 16 Nov 2026). Taking ₦500 then failed after the PIN.
MIN_ELECTRICITY = Decimal("1000")


def _raise_in_chat(user) -> str:
    """What the chat says after a daily limit. Nothing on the highest tier."""
    if user.tier >= 3:
        return ""
    if user.tier == 2:
        from accounts.views import tier3_claim_state

        if tier3_claim_state(user) == "processing":
            return " Reply *8* to check your Tier 3 status."
    return " Reply *8* to verify and raise it."


def daily_limit_error(user, amount, kind) -> "str | None":
    """User-facing reason `amount` breaks the per-day cap for `kind`
    ('transfer' or 'bill'), or None. Non-HTTP, so the WhatsApp router shares it."""
    if kind == "transfer":
        prefixes, cap, label = _TRANSFER_PREFIXES, user.daily_transfer_limit, "transfer"
    else:
        prefixes, cap, label = _BILL_PREFIXES, user.daily_bill_limit, "bill payment"
    spent = _daily_spent(user, prefixes)
    if kind == "transfer":
        spent += _fx_ngn_spent(user)
    if spent + amount > cap:
        remaining = cap - spent
        if remaining < 0:
            remaining = Decimal("0")
        raise_it = (_raise_in_chat(user) if _IN_CHAT.get()
                    else " Upgrade your KYC in the app to raise it.")
        return (f"This would pass your daily {label} limit of ₦{cap:,.0f} "
                f"(₦{remaining:,.0f} left today).{raise_it}")
    return None


def daily_kind_for(service: str) -> str:
    """Which daily bucket a ledger label counts toward: 'transfer', 'bill', or ''.

    Single source of truth for the mapping, so the cap CHECKED before a spend and
    the bucket the row later COUNTS toward can't drift apart — they are now derived
    from the same label by the same function.
    """
    label = str(service or "")
    if label.startswith(_TRANSFER_PREFIXES):
        return "transfer"
    if label.startswith(_BILL_PREFIXES):
        return "bill"
    return ""


#: The checks that must pass before ANY money may leave an account, in the order
#: a customer completes them. Spelled out rather than expressed as a tier so the
#: refusal can name the specific step that is missing, not a tier number.
#:
#: The bank supports either BVN or NIN ownership proof for Tier 1. Tier 2 adds
#: the other identity and provider-verified liveness. Keep the spending floor
#: aligned with account creation so a verified NIN account can actually be used.
_FIRST_SPEND_CHECKS = (
    ("phone_verified", "phone number"),
    ("tier1_identity_verified", "BVN or NIN"),
)


def stale_pin_error(user) -> "str | None":
    """Refusal for an account still holding a pre-6-digit PIN, or None.

    Applied to money LEAVING only, like the identity checks: the account keeps
    working, keeps receiving, and keeps signing in — it just cannot authorise a
    payment with a PIN we have decided is too short. There is no way to measure
    an existing hash, so this rests on the flag the migration set.
    """
    if not getattr(user, "pin_reset_required", False):
        return None
    if _IN_CHAT.get():
        return ("For your security, transaction PINs are now 6 digits. Reply *reset pin* to "
                "set a new one before sending money.")
    return ("For your security, transaction PINs are now 6 digits. Set a new one before "
            "sending money — on WhatsApp reply *reset pin*; in the Zitch app, Me → Security.")


def unverified_error(user) -> "str | None":
    """Refusal naming the identity checks still outstanding, or None if the
    account may spend.

    Applied to money LEAVING an account only. Funding is deliberately still
    allowed while unverified: money arriving is how a customer gets to the point
    of caring, and blocking a deposit would strand funds in a NUBAN the owner
    cannot then use.

    This is a floor beneath the tier ceilings, not a replacement for them. The
    ceilings answer "how much"; this answers "at all".
    """
    try:
        from accounts.models import rehydrate_verified_identity_flags

        # A callback or the app may have verified this identity after the worker
        # loaded the user. Use the same current state as the KYC checklist.
        user.refresh_from_db(fields=[
            "phone_verified", "email_verified", "bvn_verified", "nin_verified",
            "bvn_hash", "bvn_last4", "nin_hash", "nin_last4", "tier",
        ])
        rehydrate_verified_identity_flags(user)
    except Exception:  # noqa: BLE001
        log.warning("identity_flag_rehydrate_failed user=%s", getattr(user, "id", None), exc_info=True)
    stale = stale_pin_error(user)
    if stale:
        return stale
    missing = [label for field, label in _FIRST_SPEND_CHECKS
               if not getattr(user, field, False)]
    if not missing:
        return None
    if len(missing) > 1:
        listed = ", ".join(missing[:-1]) + " and " + missing[-1]
    else:
        listed = missing[0]
    return (
        f"Before you can send money we need to verify your {listed}. "
        "On WhatsApp reply *8* to complete verification securely in this chat."
    )


def spend_limit_error(user, amount, service: str) -> "str | None":
    """EVERY cap that applies to an outbound debit of `amount` labelled `service`,
    as one user-facing message — or None when the spend is allowed.

    This is the authoritative gate. `wallet.services.debit` calls it a second time
    while holding the wallet row lock, which is what makes the daily caps and the
    velocity brake actually hold: checked outside a lock they are advisory, because
    two concurrent requests both read the same "spent today" and both pass.

    The views still call the check_* wrappers first, because a 403 with the right
    code and a helpful message is a better experience than an exception — but that
    call is now an optimisation, not the guarantee.
    """
    # Identity first: an account that has not proved who owns it should be
    # refused before we start discussing amounts, and this is the gate `debit`
    # re-runs under the row lock — so it holds for every surface at once.
    unverified = unverified_error(user)
    if unverified:
        return unverified
    if velocity_exceeded(user):
        return "Too many transactions in a short time. Please wait a few minutes and try again."
    from wallet.services import is_biller_service
    msg = send_limit_error(user, amount, biller=is_biller_service(service))
    if msg:
        return msg
    kind = daily_kind_for(service)
    if kind:
        return daily_limit_error(user, amount, kind)
    return None


def check_daily_limit(user, amount, kind):
    """HTTP wrapper around `daily_limit_error`: a 403 JsonResponse if the daily
    cap would be exceeded, else None."""
    msg = daily_limit_error(user, amount, kind)
    if msg:
        cap = user.daily_transfer_limit if kind == "transfer" else user.daily_bill_limit
        return fail(msg, status=403, code="daily_limit_exceeded", daily_limit=str(cap))
    return None


def parse_amount(value):
    """Coerce a request amount to a safe money Decimal, or None if invalid.

    Rejects non-finite values (``Infinity``/``NaN``/``1e500`` all parse as
    Decimals and would otherwise crash money math with InvalidOperation/500) and
    non-positive amounts, and quantizes to 2 places (rounding down) so the value
    can never carry sub-kobo precision the ledger column would silently round —
    which would let the stored row, the provider call, and the debit disagree.
    Callers keep their own min/max copy; this only guarantees a clean number.
    """
    from decimal import ROUND_DOWN, Decimal, InvalidOperation

    try:
        d = Decimal(str(value))
        # At or above 10^12 the amount no longer fits the ledger's
        # DecimalField(max_digits=14), and saving it raised.
        if not d.is_finite() or d <= 0 or d >= Decimal("1000000000000"):
            return None
        # quantize can still raise InvalidOperation for a finite-but-absurd value
        # (e.g. "1e500" exceeds the default context precision), so keep it inside
        # the guard — a clean None (-> 400) beats a 500.
        d = d.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        # 0.004 is positive and rounds down to nothing: a zero amount is not one.
        return d if d > 0 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


class SpendKey(str):
    """String idempotency key carrying a hashed request binding in-process."""

    def __new__(cls, value: str, fingerprint: str, previous: str = ""):
        obj = str.__new__(cls, value)
        obj.fingerprint = fingerprint
        # Server-derived keys only: the same spend's key in the PREVIOUS time
        # bucket, so a double-submit straddling a bucket boundary still dedups.
        obj.previous = previous
        obj.seen = False  # True once existing_for_key has found its ledger row
        return obj


def _ledger_key(client_key) -> str:
    """The client's retry key as the ledger stores it, or "" when it sent none."""
    # Request JSON is untrusted: objects/lists/numbers have no ``strip`` and used
    # to turn a malformed idempotency_key into a 500 on money endpoints.
    key = client_key.strip() if isinstance(client_key, str) else ""
    # The model column is bounded to 80. Hash an oversized untrusted key
    # instead of letting PostgreSQL reject it mid-payment or truncating two
    # distinct values onto the same prefix.
    return "client-" + hashlib.sha256(key.encode()).hexdigest() if len(key) > 80 else key


def spend_key(client_key, user, *parts, window_seconds: int = 30):
    """The idempotency key to use for a spend.

    Prefers the client-supplied key (stable across that client's own retries —
    the Expo app sends one per authorization). When absent (older or third-party
    clients), derives a deterministic fallback from the user + spend details
    within a short time window, so an accidental double-submit is still deduped
    by the ledger's unique (user, idempotency_key) constraint instead of
    debiting twice. The real client always sends a unique key, so it never hits
    the fallback.
    """
    import time

    fingerprint_raw = "|".join(
        [str(getattr(user, "id", user)), *[str(p) for p in parts]])
    fingerprint = hashlib.sha256(fingerprint_raw.encode()).hexdigest()
    key = _ledger_key(client_key)
    if key:
        spend = SpendKey(key, fingerprint)
        if client_key == getattr(user, "request_key", None):
            user.request_spend = spend  # read by _answer_for_every_copy
        return spend
    bucket = int(time.time() // max(1, window_seconds))

    def _auto(b):
        raw = "|".join([str(getattr(user, "id", user)), *[str(p) for p in parts], str(b)])
        return "auto-" + hashlib.sha256(raw.encode()).hexdigest()[:24]

    # Fixed buckets alone let two submits a moment apart land either side of a
    # boundary and BOTH go through (seen as a double manual credit in CI).
    # existing_for_key also consults the previous bucket's key.
    return SpendKey(_auto(bucket), fingerprint, previous=_auto(bucket - 1))


def idempotent_replay(prior):
    """Standard response for a duplicate idempotent spend, or None when there's
    no prior row for the key. Replays the original outcome so a retried or raced
    request never debits / charges twice."""
    if prior is None:
        return None
    from wallet.models import ReversalEvidence, Transaction
    expected = str(getattr(prior, "_requested_idempotency_fingerprint", "") or "")
    meta = prior.meta if isinstance(getattr(prior, "meta", None), dict) else {}
    stored = str(meta.get("idempotency_fingerprint") or "")
    if expected and stored:
        import hmac

        if not hmac.compare_digest(expected, stored):
            return fail(
                "That retry key belongs to a different transaction. Start a new request.",
                status=409,
                code="idempotency_conflict",
                duplicate=True,
            )
    quarantine = meta.get("wema_reversal_quarantine") or {}
    under_reversal_review = (
        isinstance(quarantine, dict) and quarantine.get("active") is True
    )
    if not under_reversal_review and getattr(prior, "pk", None):
        from django.db.models import Q

        under_reversal_review = ReversalEvidence.objects.filter(
            Q(payout_id=prior.pk) | Q(associated_payouts__pk=prior.pk),
            state__in=(ReversalEvidence.ACTIVE, ReversalEvidence.CONFLICT),
        ).distinct().exists()
    if under_reversal_review:
        # A terminal-looking ledger status can be in conflict with newer bank
        # evidence (notably provider success racing a refund). Preserve the retry
        # key and show review/pending; never invite a second payout attempt.
        return ok(
            pending=True,
            under_review=True,
            reference=prior.reference,
            message=("This transaction is under review while we confirm the bank's "
                     "final outcome. Do not retry it."),
            duplicate=True,
        )
    if prior.transaction_status == Transaction.FAILED:
        # A definitive refusal, not an ambiguous duplicate: 422 so the app drops its
        # stored retry key (lib/spendOutcome.ts treats every 409 as "unknown" and
        # keeps the key). As a 409 "duplicate", a payment that came back pending and
        # later failed made every identical payment after it replay this refusal and
        # show "could not confirm" - for good, since nothing cleared the key.
        return fail("This request already failed — please start a new one", status=422,
                    code="previous_attempt_failed", duplicate=True)
    if prior.transaction_status == Transaction.PENDING:
        # A duplicate key proves only that we already accepted this ATTEMPT. It
        # does not prove that the provider delivered it. Reporting every
        # non-failed row as success turned a retry during an ambiguous rail
        # timeout into a false receipt while the immutable ledger still said
        # Pending. Keep the same 200/pending contract as the original request;
        # `duplicate` describes why no second debit/provider call happened, not
        # the financial outcome.
        return ok(
            pending=True,
            reference=prior.reference,
            message=("This request is still processing. Its final status will be updated "
                     "after the provider confirms the outcome."),
            duplicate=True,
        )
    if prior.transaction_status == Transaction.SUCCESS:
        # Purchased value must survive a lost first response. These are the only
        # provider-returned secrets the original success endpoints expose; raw
        # provider payloads and unrelated metadata are never replayed.
        extra = {}
        # Restore original prices and separately charged bank fees after a lost response.
        if getattr(prior, "amount", None) is not None:
            extra["debited_amount"] = str(prior.amount)
        if meta.get("transfer_fee") is not None:
            extra["fee"] = str(meta["transfer_fee"])
        service = str(getattr(prior, "service", "")).casefold()
        if service.startswith("exam pin "):
            from exams.receipts import purchased_pins

            extra["pins"] = purchased_pins(meta)
        if service.startswith("electricity"):
            from wallet.electricity import is_postpaid, prepaid_token

            token = prepaid_token(meta)
            if (not token and not is_postpaid(meta.get("meter_type"))
                    and str(meta.get("vas_rail") or "").strip().casefold() in ("", "wema")):
                token = meta.get("provider_reference")
            if token:
                extra["token"] = str(token)
        return ok(success=True, reference=prior.reference, message="Already processed",
                  duplicate=True, **extra)
    # Transaction.status has model choices, but fail closed if legacy or corrupt
    # data contains another value: an unknown outcome must never become a success
    # receipt merely because the idempotency key already exists.
    return ok(
        pending=True,
        unknown=True,
        message="This request was already submitted, but its status could not be confirmed.",
        code="duplicate_unknown",
        duplicate=True,
        reference=prior.reference,
    )


def evaluate_transaction_pin(user, raw_pin):
    """Brute-force-protected PIN check shared by HTTP views and the WhatsApp
    router. Returns ``(ok, code, message)``: ok=True on a correct PIN; otherwise
    code is one of ``no_pin`` / ``pin_locked`` / ``pin_incorrect`` with a
    user-facing message.

    The failure count and lockout live on the user row and are updated under a
    row lock, so concurrent guesses (across channels) can't slip past the cap.
    The lock state is mirrored back onto the CALLER's `user` instance before
    returning — see `_sync_lock_state`.
    """
    from django.db import transaction as db_transaction

    from accounts.models import User

    if not user.transaction_pin:
        return False, "no_pin", "No transaction PIN set on this account"

    with db_transaction.atomic():
        u = User.objects.select_for_update().get(pk=user.pk)
        if u.pin_locked:
            _sync_lock_state(user, u)
            return False, "pin_locked", _pin_lock_message(u)
        if u.check_transaction_pin((raw_pin if isinstance(raw_pin, str) else "").strip()):
            # Correct PIN: clear any accumulated failures / stale lock, AND the
            # escalation strikes. Proving you know the PIN is what separates a
            # customer who forgot it from someone working through the keyspace,
            # so it is what resets the ladder back to the one-hour tier.
            if u.pin_failed_attempts or u.pin_locked_until or u.pin_lockout_strikes:
                u.pin_failed_attempts = 0
                u.pin_locked_until = None
                u.pin_lockout_strikes = 0
                u.save(update_fields=["pin_failed_attempts", "pin_locked_until",
                                      "pin_lockout_strikes"])
            _sync_lock_state(user, u)
            return True, None, None
        u.pin_failed_attempts += 1
        if u.pin_failed_attempts >= User.PIN_MAX_ATTEMPTS:
            u.pin_failed_attempts = 0  # reset the counter; the lock is the gate now
            # Escalate: five wrong guesses is a forgotten PIN, sitting out the
            # first lock and burning five more is not. Strikes only advance while
            # no correct PIN has been entered in between (see above).
            u.pin_lockout_strikes += 1
            minutes = (User.PIN_LOCKOUT_MINUTES if u.pin_lockout_strikes < 2
                       else User.PIN_LOCKOUT_ESCALATED_MINUTES)
            u.pin_locked_until = timezone.now() + timedelta(minutes=minutes)
            u.save(update_fields=["pin_failed_attempts", "pin_locked_until",
                                  "pin_lockout_strikes"])
            # Security event: a locked PIN means repeated wrong guesses against the
            # second factor that gates money movement — worth surfacing in logs.
            log.warning("transaction_pin_locked user=%s strike=%s minutes=%s",
                        u.pk, u.pin_lockout_strikes, minutes)
            _sync_lock_state(user, u)
            return False, "pin_locked", _pin_lock_message(u)
        u.save(update_fields=["pin_failed_attempts"])
        _sync_lock_state(user, u)
        left = User.PIN_MAX_ATTEMPTS - u.pin_failed_attempts
        return False, "pin_incorrect", f"Incorrect transaction PIN. {left} attempt(s) left before lock."


def _sync_lock_state(user, u) -> None:
    """Mirror the lock fields from the row-locked copy back onto the caller's
    instance.

    Every write above lands on `u`, which `select_for_update()` fetched fresh —
    a SEPARATE object from the `user` the caller handed in. Without this the
    caller still holds pre-call values, so any code running after this call that
    reads `user.pin_locked`, `.pin_locked_until` or `.pin_lockout_strikes` would
    see stale state on the very request that just changed it.

    In-memory only. It deliberately does not save — `user` may be carrying the
    caller's own unsaved edits, and this function's business is the three fields
    it just read back.
    """
    if user is u:
        return
    user.pin_failed_attempts = u.pin_failed_attempts
    user.pin_locked_until = u.pin_locked_until
    user.pin_lockout_strikes = u.pin_lockout_strikes


def _pin_lock_message(u) -> str:
    """One wording for a locked PIN, whether the lock was just applied or is
    being re-hit later, so the customer is never told two different things about
    the same lock.

    Always states the remaining time rather than the tier's nominal length: a
    customer coming back mid-lock needs to know when they can act, not what the
    policy is. And always names the way out — a reset clears ANY lock outright
    (see User.set_transaction_pin) and is reachable regardless of tier, so
    withholding the offer on the first lock only made a customer who forgot
    their PIN sit out an hour before learning they never had to. The wording used
    to reserve this for the 24-hour escalated tier, on the theory that a first
    lock is more likely an honest slip than a forgotten PIN — but "you can reset
    it" costs nothing to say even then, and the customer is the one who knows
    which is true.
    """
    remaining = (u.pin_locked_until or timezone.now()) - timezone.now()
    minutes = max(1, int(remaining.total_seconds() // 60) + 1)
    if minutes >= 120:
        when = f"about {round(minutes / 60)} hours"
    elif minutes >= 60:
        when = "about an hour"
    else:
        when = f"{minutes} minute{'' if minutes == 1 else 's'}"
    return (f"Transaction PIN locked after too many wrong attempts. Try again in {when}. "
            "You can reset your PIN instead — we'll confirm it's you first, and a new "
            "PIN unlocks payments straight away.")


def verify_transaction_pin(user, raw_pin):
    """HTTP wrapper around `evaluate_transaction_pin`: returns an error
    JsonResponse on a bad/locked/missing PIN, otherwise None. The PIN is the
    second factor gating every money-movement endpoint, so a stolen session
    token isn't enough to guess it."""
    ok, code, message = evaluate_transaction_pin(user, raw_pin)
    if ok:
        return None
    if code == "no_pin":
        return fail(message, status=403)
    status = 429 if code == "pin_locked" else 403
    return fail(message, status=status, code=code)


def provider_purchase_response(status, txn, result, *, success_message, **success_extra):
    """Map a wallet.services.run_provider_purchase outcome to a JSON response.

    success -> 200 with the success message (plus any extra fields, e.g. a meter
               token or exam PINs); pending -> 200 with pending=True and a
               'processing' note (the money is held while reconciliation confirms
               or refunds it later); failed -> 422 with the provider's message,
               reference, and an explicit terminal code.
    """
    if status in {"pending", "quarantined"}:
        return ok(
            pending=True,
            under_review=status == "quarantined",
            reference=txn.reference,
            message=(
                "Your purchase is under review. Do not pay again; we will update "
                "its final status after reconciliation."
                if status == "quarantined"
                else
                "Your purchase is processing. Its final status will be updated "
                "after the provider confirms the outcome."
            ),
            **success_extra,
        )
    if status != "success":
        # Same reason as the WhatsApp path: a provider's "insufficient balance"
        # is about our float, and reads to the customer as their own money having
        # gone. See wallet.services.customer_safe_failure.
        from wallet.services import customer_safe_failure

        return fail(
            customer_safe_failure(result, service=txn.service, reference=txn.reference,
                                  fallback="Transaction failed"),
            status=422,
            code="purchase_failed",
            reference=txn.reference,
            refunded=True,
        )
    return ok(success=True, message=success_message, reference=txn.reference, **success_extra)


def mask_pii(value: str) -> str:
    """Redact a login identifier for logs and audit rows: keep just enough to
    correlate repeated attempts, hide the rest. A failed-login trail must not
    become a plaintext list of real emails/phones that anyone with audit read
    can harvest. `jane@zitch.ng` -> `j***@zitch.ng`; `08012345678` ->
    `0801***78`; short values collapse to `***`. Never longer than AuditLog.target:
    an endless "domain" made a failed staff sign-in a 500 with no audit row."""
    v = (value or "").strip()
    if not v:
        return ""
    if "@" in v:
        local, _, domain = v.partition("@")
        return f"{(local[:1] or '')}***@{domain}"[:120]
    if len(v) <= 4:
        return "***"
    return f"{v[:4]}***{v[-2:]}"


def id_type(kind) -> str:
    """Which identity a log line is about: one of three words, never what was passed."""
    if kind == "bvn":
        return "bvn"
    return "nin" if kind == "nin" else "other"


def fail(message, status=400, **extra):
    return JsonResponse({"message": message, **extra}, status=status)


def text_field(data, key) -> str:
    """data[key] when it is a string, else "".

    JSON bodies are typed: {"pin": 1234} or {"refresh_token": 5} would make a
    bare .strip() raise and answer an HTML 500. A non-string credential is
    treated as missing, so the caller answers its normal 400/401.
    """
    value = data.get(key) if hasattr(data, "get") else None
    return value if isinstance(value, str) else ""


def whole_number(value):
    """A JSON value as a whole number: an int, or a string of the digits 0 to 9, else None.

    Not str.isdigit(): it accepts "\u00b2", which int() refuses, and int() also refuses
    a string of more than 4,300 digits. Either was an HTML 500.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value.strip()):
        return int(value.strip())
    return None


def id_field(data, key):
    """data[key] as a row id (an int, or a string of digits), else None.

    A list, dict, bool or float reaching .filter(id=...) raises TypeError (an
    HTML 500); a missing or malformed id is treated as "no such row".
    """
    return whole_number(data.get(key) if hasattr(data, "get") else None)


def check_confirmed_price(data, amount, *, field="expected_amount"):
    """Do not charge more or less than a current client explicitly confirmed.

    Older clients omit this field; current purchase screens send the displayed
    total. Call only AFTER replaying an existing idempotency key, so a catalogue
    price change cannot hide a payment that already happened.
    """
    if field not in data:
        return None
    expected = parse_amount(data[field])
    if expected is None:
        return fail("Refresh the price and confirm this purchase again.",
                    code="invalid_expected_amount")
    if expected != amount:
        return fail(
            f"The price has changed to ₦{amount:,.2f}. Review the new price before paying.",
            status=409, code="price_changed", current_price=str(amount))
    return None


def parse_json_object(request, *, limit: int | None = None):
    """Return ``(dict, None)`` or ``(None, error_response)`` for JSON input.

    The customer and operator APIs share this parser so the privileged back
    office cannot drift from the public API's size and content-type boundary.
    """
    limit = int(limit or getattr(settings, "API_MAX_BODY_BYTES", 4 * 1024 * 1024))
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        declared = 0
    if declared > limit:
        return None, fail("Payload too large", status=413)
    try:
        body = request.body or b""
    except RequestDataTooBig:
        return None, fail("Payload too large", status=413)
    if len(body) > limit:
        return None, fail("Payload too large", status=413)
    content_type = (request.content_type or "").lower()
    if body and not (content_type == "application/json" or content_type.endswith("+json")):
        return None, fail("Content-Type must be application/json", status=415)
    try:
        data = json.loads(body or b"{}")
    except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
        # RecursionError: a body of nothing but "[" nests past the parser.
        return None, fail("Invalid JSON body", status=400)
    if not isinstance(data, dict):
        return None, fail("Invalid request body", status=400)
    # PostgreSQL cannot store or compare a NUL character; one anywhere in the
    # body became a database error at whichever query met it first.
    if b"\\u0000" in body or b"\x00" in body:
        return None, fail("Invalid request body", status=400)
    # Nor half an emoji, which is what a length limit leaves when it cuts one in
    # two. Only a body with a surrogate in it, written either way, is worth checking.
    if b"\\ud" in body.lower() or b"\xed" in body:
        try:
            json.dumps(data, ensure_ascii=False).encode()
        except (UnicodeEncodeError, RecursionError):
            return None, fail("Remove the last emoji you typed and try again.", status=400)
    return data, None


def api(view):
    """POST-only, size-bounded JSON parsed into ``request.data``."""

    @csrf_exempt
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method != "POST":
            return fail("Method not allowed", status=405)
        request.data, error = parse_json_object(request)
        if error is not None:
            return error
        return view(request, *args, **kwargs)

    return wrapper


def resolve_token(request) -> str:
    """Resolve a bearer token; body fallback is non-production compatibility."""
    auth = request.headers.get("Authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    if getattr(settings, "ALLOW_BODY_ACCESS_TOKEN", False):
        return (getattr(request, "data", None) or {}).get("access_token", "")
    return ""


def require_user(view):
    """Decorator: resolves the request's access token (Bearer header or body)
    to a User.

    Apply *below* @api so request.data is available for non-production legacy
    compatibility. Injects `request.user_obj`.
    """

    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        from accounts.models import AccessToken

        # App tokens issued by current clients are bound to the install identifier
        # that performed authentication.  Passing an empty value is deliberate: a
        # caller cannot bypass the binding by stripping the header.
        device_id = (request.headers.get("X-Zitch-Device") or "").strip()[:64]
        # App scope only. A staff console token is never bound to a device and
        # is issued to a browser; resolved here it acted as that staff member's
        # own customer account on every customer endpoint, with the device
        # binding above skipped. The staff surfaces already refuse app tokens.
        user = AccessToken.resolve(resolve_token(request), required_scope=AccessToken.APP,
                                   device_id=device_id)
        if user is None:
            return fail("Invalid or expired session", status=401)
        request.user_obj = user
        # Hang the calling device on the user so money code can see it without every
        # signature growing a `request` parameter. This is the single place every
        # authenticated request passes through with both objects in hand. Parsing only
        # — no database write, because this runs on every API call.
        from common.risk import attach_device
        attach_device(request, user)
        return _answer_for_every_copy(view, request, *args, **kwargs)

    return wrapper


#: Longer than any request runs, so a copy whose worker died is forgotten.
_COPY_SECONDS = 300


def _count_copy(name, step) -> int:
    from django.core.cache import cache

    try:
        cache.add(name, 0, _COPY_SECONDS)
        return cache.incr(name, step)
    except Exception:  # noqa: BLE001 - without the cache, only the ledger is asked
        return 0


def _answer_for_every_copy(view, request, *args, **kwargs):
    """Refuse a payment only when that answer holds for every copy of it.

    After a timeout or a dropped connection the app sends the payment again with
    the same retry key, and the first request can still be running. The app drops
    the key when a copy is refused, so the customer's next try is a new payment. A
    copy that is refused (name enquiry down, a limit, the balance) is therefore
    answered with the payment another copy has made meanwhile, or with a 409, on
    which the app keeps the key, while another copy is still running. The 409 also
    answers a copy that was refused before the view looked at its key, when that
    key has already paid.
    """
    raw = (getattr(request, "data", None) or {}).get("idempotency_key")
    if not raw:
        return view(request, *args, **kwargs)
    from wallet.models import Transaction
    from wallet.services import existing_for_key

    user = request.user_obj
    user.request_key, user.request_spend = raw, None
    name = "copies:" + hashlib.sha256(json.dumps([user.pk, raw]).encode()).hexdigest()
    counted = _count_copy(name, 1)
    try:
        response = view(request, *args, **kwargs)
    finally:
        # Before the ledger is read: a copy that ends in between has its row there.
        others = counted and _count_copy(name, -1)
    spend = user.request_spend
    if response.status_code < 400 or getattr(spend, "seen", False):
        return response
    made = existing_for_key(user, spend or _ledger_key(raw))
    if made is None:
        final = others <= 0
    else:
        final = made.transaction_status == Transaction.FAILED
    if final:
        return response
    if made is not None and spend:
        return idempotent_replay(made)
    return fail("This request may already have gone through. Check your history before trying again.",
                status=409, code="duplicate", duplicate=True)
