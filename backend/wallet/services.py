"""Wallet ledger operations — the heart of the money logic.

Every debit/credit goes through here so balance changes and ledger rows are
always written together, atomically, with row locking to prevent double-spend.
"""
import hashlib
import json
import logging
import re
import secrets
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction as db_transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from .models import (
    BillFundingBinding,
    BillFundingRefund,
    FundingIntent,
    ReversalEvidence,
    ReversalEvidenceObservation,
    ReversalEvidenceResolution,
    Transaction,
    Wallet,
)

log = logging.getLogger("wallet")
INTERNAL_EVIDENCE_META_KEY = "internal_evidence"
DAILY_LIMIT_MESSAGE = "Limit exceeded."


class InsufficientFunds(Exception):
    pass


class LimitExceeded(Exception):
    """A spend cap was breached, detected while holding the wallet row lock.

    Views check the same caps up front and answer with a proper 403, so reaching
    this means two spends raced: both read the same "spent today", both passed, and
    the lock serialised them here. Carries the user-facing message so the caller can
    surface it verbatim rather than inventing a second wording.
    """


class DuplicateTransaction(Exception):
    """A spend was retried with an idempotency key already used — the caller
    should replay the original outcome instead of debiting again."""


class UnbackedCredit(Exception):
    """A credit to a wallet with no partner-bank account while money is live.

    Every naira a live customer holds must sit in their own Wema account; the
    settlement report adds those accounts up and compares them with the ledger.
    A credit to a wallet without one creates a balance that no bank holds: a
    settlement shortfall nothing can reconcile (settlement_report "customer
    balances with no Wema account behind them"). So it is refused, and the
    caller tells the customer to open their account first.
    """


UNBACKED_CREDIT_MESSAGE = ("Your Zitch bank account isn't open yet, so money can't be added. "
                           "Open it first, then try again. Nothing was credited.")


def wallet_holds_live_money(wallet) -> bool:
    """True when this wallet has a real partner-bank account to hold its balance."""
    return bool(re.fullmatch(r"\d{10}", wallet.account_number or "")) and not is_demo_account(wallet)


def assert_backed_credit(wallet) -> None:
    """Refuse, on a live deploy, any credit that no bank account would hold."""
    from utility import wema

    if wema.wema_live() and not wallet_holds_live_money(wallet):
        log.warning("unbacked_credit_refused user=%s", wallet.user_id)
        raise UnbackedCredit(UNBACKED_CREDIT_MESSAGE)


def existing_for_key(user, key: str) -> Transaction | None:
    """The prior ledger row for this user + idempotency key, if any."""
    if not key:
        return None
    prior = Transaction.objects.filter(user=user, idempotency_key=str(key)).first()
    previous = str(getattr(key, "previous", "") or "")
    if prior is None and previous:
        # A server-derived key from the adjacent time bucket: the same spend
        # submitted a moment earlier, just across the bucket boundary.
        prior = Transaction.objects.filter(user=user, idempotency_key=previous).first()
    if prior is not None:
        prior._requested_idempotency_fingerprint = getattr(key, "fingerprint", "")
        if hasattr(key, "seen"):
            key.seen = True
    return prior


def with_idempotency_fingerprint(meta: dict | None, key) -> dict:
    """Copy metadata and bind it to the material request represented by ``key``."""
    out = dict(meta or {})
    fingerprint = str(getattr(key, "fingerprint", "") or "")
    if fingerprint:
        out["idempotency_fingerprint"] = fingerprint
    return out


def customer_visible_transactions(queryset):
    """Remove internal control/evidence rows from customer-facing queries."""
    # ``exclude(meta__internal_evidence=True)`` is subtly wrong on JSON columns:
    # a missing key evaluates to SQL NULL, and ``NOT (NULL = true)`` is still NULL,
    # so SQLite (and some Postgres query shapes) drop ordinary rows too.  Select
    # missing/null keys explicitly, plus values that are present but not true.
    lookup = f"meta__{INTERNAL_EVIDENCE_META_KEY}"
    return queryset.filter(
        Q(**{f"{lookup}__isnull": True}) | ~Q(**{lookup: True})
    )


@db_transaction.atomic
def merge_transaction_meta(txn: Transaction, updates: dict, *, remove=()) -> dict:
    """Merge metadata into the latest locked ledger row.

    Provider calls deliberately run without a database lock.  A callback or
    reconciler can therefore add safety metadata while that network request is in
    flight.  Saving a caller's stale ``txn.meta`` afterwards would erase those
    fields — including an active reversal quarantine.  Every post-network or
    annotation-only metadata write should use this helper so it locks, rereads and
    merges instead of replacing the current JSON document.
    """
    current = Transaction.objects.select_for_update().get(pk=txn.pk)
    meta = dict(current.meta or {})
    for key in remove:
        meta.pop(key, None)
    meta.update(dict(updates or {}))
    current.meta = meta
    current.save(update_fields=["meta"])
    txn.meta = meta
    return meta


def make_reference(prefix: str = "ZTCH") -> str:
    return f"{prefix}{secrets.token_hex(6).upper()}"


def get_or_create_wallet(user) -> Wallet:
    wallet, _ = Wallet.objects.get_or_create(user=user)
    return wallet


BANK_HISTORY_REVIEW_MESSAGE = (
    "Your account balance needs review before you can spend. "
    "Please contact Zitch Support. Incoming transfers and refunds "
    "can still reach your account.")


UNBACKED_REVIEW_MESSAGE = (
    "Complete bank account setup to use live funds. Test funds cannot be spent.")


def live_test_balance(wallet) -> bool:
    """Only positive historical balances with no account or a marked demo account.

    A failed bank query says nothing about the account's existence. Never use
    provider availability, KYC status or customer age to infer a test wallet.
    """
    from utility import wema

    return (wallet.balance > 0 and (not wallet.account_number or is_demo_account(wallet))
            and wema.wema_live())


def customer_ngn_total(wallet) -> Decimal:
    return Decimal("0.00") if live_test_balance(wallet) else wallet.balance


def unbacked_balance_held(wallet) -> bool:
    """Keep the accounting total intact without treating it as live purchasing power."""
    from utility import wema

    return (wallet.balance > 0 and not wallet_holds_live_money(wallet)
            and wema.wema_live())


def bank_history_review_required(wallet) -> bool:
    """Mirror the opening-balance spend hold without changing review evidence.

    An absent checkpoint has the same unverified opening as the checkpoint the
    authoritative spend guard would create. Reads must show that hold before a
    customer enters a payment, while keeping the attached funding account usable.
    """
    from utility import wema
    from .models import BankHistoryCheckpoint

    if not wallet.account_number or not wema.wema_live():
        return False
    return not BankHistoryCheckpoint.objects.filter(
        wallet_id=wallet.pk, account_number=wallet.account_number,
        opening_review_required=False,
    ).exists()


def customer_funding_account(user) -> dict:
    """Return only usable Partnership details; never relabel retired accounts."""
    from utility.providers import partnership_new_business_allowed
    from wallet.partnership import (REVIEW_MESSAGE, first_partnership_setup,
                                    legacy_funding_blockers, partnership_account_number)

    wallet = get_or_create_wallet(user)
    review = bool(legacy_funding_blockers(user))
    from utility import wema
    valid_account = partnership_account_number(wallet.account_number) and not (
        is_demo_account(wallet) and wema.wema_live())
    # A retained retired number in Wallet is evidence to review, not a new NUBAN.
    invalid_account = bool(wallet.account_number) and not valid_account
    review = review or invalid_account
    allowed = user.is_active and not review and partnership_new_business_allowed(user)
    has_account = allowed and valid_account
    history_review = has_account and bank_history_review_required(wallet)
    unbacked = unbacked_balance_held(wallet)
    spending = allowed and not history_review and not unbacked
    account_state = ("legacy_funding_review" if review else
                     "bank_history_review" if history_review else
                     "partnership_unavailable" if not allowed else "ready" if has_account else "")
    return {"account_number": wallet.account_number if has_account else "",
            "account_name": wallet.account_name if has_account else "",
            "bank_name": wallet.bank_name if has_account else "",
            # The singular bank-confirmed account is the only active funding source.
            "bank_accounts": ([{"account_number": wallet.account_number,
                               "account_name": wallet.account_name,
                               "bank_name": wallet.bank_name}] if has_account else []),
            "bank_tier": wallet.bank_tier if has_account else 0,
            "has_account": has_account, "provider": "partnership",
            "available": has_account, "can_fund": has_account,
            "legacy_funding_review": review,
            "bill_payments_available": spending and biller_spending_available(user),
            "transfers_available": spending, "spending_available": spending,
            "migration_message": (REVIEW_MESSAGE if review else
                                  UNBACKED_REVIEW_MESSAGE if unbacked else
                                  BANK_HISTORY_REVIEW_MESSAGE if history_review else ""),
            **({"account_setup_state": account_state} if account_state else {}),
            "partnership_setup_required": allowed and first_partnership_setup(user)}


def wallet_expected_balance(user_id) -> Decimal:
    """The balance implied by the append-only ledger for this user.

    The ledger state machine:  expected = sum(IN, Successful) - sum(OUT, Pending
    or Successful). Debits deduct at PENDING (a FAILED debit is refunded back);
    credits are only ever written Successful. This is the single source of truth
    for both integrity checks: the internal one (ledger vs stored balance) and the
    external one (ledger vs the bank's NUBAN balance).

    Filtered to NGN, matching settlement_report._owed. Both callers compare this
    against a NAIRA figure — Wallet.balance and the Wema NUBAN balance — so summing
    an FX row into it is comparing two different currencies as though they were one
    number. The first customer to convert any currency would make integrity_check
    and reconcile_balances go red permanently, and a permanently-red alarm hides the
    real double-credit it exists to catch. Non-NGN holdings live in their own
    per-currency wallets (see CurrencyWallet).
    """
    credits = (Transaction.objects
               .filter(user_id=user_id, direction=Transaction.IN,
                       transaction_status=Transaction.SUCCESS, currency="NGN")
               .aggregate(s=Sum("amount"))["s"] or Decimal("0"))
    debits = (Transaction.objects
              .filter(user_id=user_id, direction=Transaction.OUT, currency="NGN")
              .filter(Q(transaction_status=Transaction.PENDING)
                      | Q(transaction_status=Transaction.SUCCESS))
              .aggregate(s=Sum("amount"))["s"] or Decimal("0"))
    return credits - debits


def wallet_balance_payload(user, wallet=None) -> dict:
    """Keep historical funds visible without making them Partnership money."""
    from wallet.partnership import partnership_allowed, partnership_account_number

    wallet = wallet or get_or_create_wallet(user)
    total = customer_ngn_total(wallet)
    from wallet.models import UnsettledFunding
    historical = UnsettledFunding.objects.filter(user_id=user.pk, archive__isnull=True).aggregate(
        value=Sum("amount"))["value"] or Decimal("0.00")
    invalid_account = bool(wallet.account_number) and not partnership_account_number(wallet.account_number)
    held = (not user.is_active or not partnership_allowed(user) or invalid_account
            or unbacked_balance_held(wallet) or bank_history_review_required(wallet))
    available = Decimal("0.00") if held else max(Decimal("0.00"), total)
    return {"balance": total, "available_balance": available,
            "historical_balance": max(Decimal("0.00"), total - available),
            "legacy_funding_balance": historical}


def customer_spendable_balance(user, *, wallet=None) -> Decimal:
    return wallet_balance_payload(user, wallet=wallet)["available_balance"]


def ensure_reserved_account(user, bvn: str = "", nin: str = "") -> Wallet:
    """Reserve a dedicated virtual account for the user's wallet, exactly once.

    Idempotent: returns immediately if the wallet already carries a number, so it
    is safe to call from every KYC path. Best-effort — a provider failure leaves
    the wallet numberless (the caller logs) and it is retried on the next KYC
    action. Wema needs a BVN/NIN to mint a dedicated account, so pass the raw value
    while it is still in hand at verification time.
    """
    from utility.providers import (funding_account_get, funding_account_reserve,
                                   partnership_new_business_allowed)

    wallet = get_or_create_wallet(user)
    if not partnership_new_business_allowed(user):
        wallet.reserve_error = "Bank account setup is temporarily unavailable. Please contact support."
        return wallet
    if wallet.account_number:
        return wallet

    reference = wema_account_reference(user)
    name = (user.get_full_name() or user.phone or "Zitch user").strip()
    email = user.email or f"{user.phone}@zitch.app"

    result = funding_account_reserve(reference, name, email, name, bvn=bvn, nin=nin)
    if not result.get("success"):
        # A duplicate accountReference means a prior attempt reserved the account
        # but we never persisted it — fetch rather than re-create (which the rail
        # rejects). If that also fails, leave the wallet numberless to retry later.
        existing = funding_account_get(reference)
        if not existing.get("success"):
            # Stash the provider's real reason on the (unsaved) instance so the caller can
            # surface it — a bad key vs a BVN/name mismatch vs "not configured"
            # turns a dead end into a fixable signal.
            wallet.reserve_error = result.get("message", "") or existing.get("message", "")
            return wallet
        result = existing

    wallet.account_number = result.get("account_number", "")
    wallet.bank_name = result.get("bank_name", "")
    wallet.account_name = result.get("account_name", "") or name
    wallet.account_reference = result.get("reference", "") or reference
    wallet.bank_accounts = result.get("accounts", []) or []
    wallet.save(update_fields=[
        "account_number", "bank_name", "account_name", "account_reference",
        "bank_accounts", "updated",
    ])
    return wallet


@db_transaction.atomic
def debit(user, amount, service: str, meta: dict | None = None, reference: str | None = None,
          idempotency_key: str = "", enforce_limits: bool = True) -> Transaction:
    """Atomically debit the wallet and write a PENDING ledger row.

    Raises InsufficientFunds if the balance can't cover `amount`. With an
    `idempotency_key`, a duplicate (same user + key) raises DuplicateTransaction
    and the debit is rolled back, so a retried/raced request never debits twice.
    The caller flips the row to Successful/Failed after the provider responds.

    Raises LimitExceeded when a spend cap is breached. That check runs HERE, inside
    the row lock, and not only in the view: read outside a lock, the daily caps and
    the velocity brake are advisory, because two concurrent requests both read the
    same "spent today" and both pass. The lock the balance check already relies on
    serialises them, so the same reasoning that prevents an overdraw now also
    prevents a cap being raced. Pass enforce_limits=False only for a movement that
    is not customer-initiated spend (a reversal, a settlement, an operator action).
    """
    amount = Decimal(str(amount))
    wallet = Wallet.objects.select_for_update().get(user=user)
    if existing_for_key(user, idempotency_key) is not None:
        # A retry that overlapped its first request. The first is already off the
        # balance and in today's total, so the checks below would refuse a payment
        # that went through. Answered here, it also never waits on the first row
        # while holding this lock.
        raise DuplicateTransaction(idempotency_key)
    bill_source = None
    if enforce_limits:
        if is_biller_service(service):
            bill_source = _biller_funding_context(user, amount, wallet=wallet, rail=(meta or {}).get("vas_rail"))
        else:
            assert_customer_spending_available(user)
    if wallet.balance < amount:
        raise InsufficientFunds("Insufficient wallet balance")
    if enforce_limits:
        from common.http import spend_limit_error   # local: common.http imports from here
        breach = spend_limit_error(user, amount, service)
        if breach:
            raise LimitExceeded(breach)
    wallet.balance -= amount
    wallet.save(update_fields=["balance", "updated"])
    try:
        with db_transaction.atomic():  # savepoint: contain the unique violation
            txn = Transaction.objects.create(
                user=user,
                service=str(service)[:80],  # the column is 80 wide; a long plan name raised
                amount=amount,
                direction=Transaction.OUT,
                transaction_status=Transaction.PENDING,
                reference=reference or make_reference(),
                meta=with_idempotency_fingerprint(meta, idempotency_key),
                idempotency_key=idempotency_key,
            )
            if bill_source is not None:
                source, approval = bill_source
                BillFundingBinding.objects.create(transaction=txn, source_account=source,
                                                  approval_reference=approval)
            return txn
    except IntegrityError:
        if idempotency_key:
            raise DuplicateTransaction(idempotency_key)
        raise


@db_transaction.atomic
def credit(user, amount, service: str, meta: dict | None = None, reference: str | None = None,
           idempotency_key: str = "", *, expected_account: str | None = None) -> Transaction | None:
    """Atomically credit the wallet and write a Successful inbound ledger row.

    With an `idempotency_key`, a duplicate (same user + key) raises
    DuplicateTransaction and the credit is rolled back, so a retried/raced
    request never credits twice. Server-originated credits (settlements,
    funding) pass no key and are unconstrained.

    On a live deploy the wallet must have its own partner-bank account
    (UnbackedCredit otherwise): a balance no bank holds is a shortfall.
    """
    amount = Decimal(str(amount))
    wallet = Wallet.objects.select_for_update().get(user=user)
    if expected_account is not None and wallet.account_number != expected_account:
        return None
    assert_backed_credit(wallet)
    wallet.balance += amount
    wallet.save(update_fields=["balance", "updated"])
    try:
        with db_transaction.atomic():  # savepoint: contain the unique violation
            return Transaction.objects.create(
                user=user,
                service=service,
                amount=amount,
                direction=Transaction.IN,
                transaction_status=Transaction.SUCCESS,
                reference=reference or make_reference("ZFND"),
                meta=with_idempotency_fingerprint(meta, idempotency_key),
                idempotency_key=idempotency_key,
            )
    except IntegrityError:
        if idempotency_key:
            raise DuplicateTransaction(idempotency_key)
        raise


def _follow_transfer_fee(txn) -> None:
    """Settle a bank transfer's fee row after the transfer's own state changed.

    Only transfers that were charged a fee carry ``meta.transfer_fee``, so VAS
    and bill transitions pay no extra query. Runs inside the caller's
    transaction, after the transfer row lock (see wallet.transfer_fees).
    """
    if (txn.meta or {}).get("transfer_fee"):
        from wallet.transfer_fees import settle_transfer_fee

        settle_transfer_fee(txn)


@db_transaction.atomic
def refund(txn: Transaction) -> bool:
    """Reverse a PENDING debit exactly once and mark it Failed.

    The transaction row is the state-machine lock. Locking only the wallet lets
    two failure handlers both credit it, and lets a stale request refund a row a
    callback already settled Successful. Returns True only for the caller that
    actually performed the transition.
    """
    _lock_bill_funding_wallet(txn.pk)
    current = Transaction.objects.select_for_update().select_related("user").get(pk=txn.pk)
    if current.transaction_status != Transaction.PENDING:
        return False
    if _active_reversal_quarantine(current):
        # The same hold settle_or_refund and reverse_transfer honour: a payout whose
        # bank return is under review must not be refunded a second way.
        return False
    wallet = Wallet.objects.select_for_update().get(user=current.user)
    wallet.balance += current.amount
    wallet.save(update_fields=["balance", "updated"])
    current.transaction_status = Transaction.FAILED
    current.save(update_fields=["transaction_status"])
    _release_bill_funding(current)
    _follow_transfer_fee(current)
    txn.transaction_status = Transaction.FAILED
    return True


@db_transaction.atomic
def settle_or_refund(txn: Transaction, result: dict) -> str:
    """Resolve a PENDING provider-backed debit from the provider's result.

    Returns one of:
      "success" — provider delivered; row marked Successful.
      "pending" — outcome unknown (e.g. a send timeout); row left Pending and
                  flagged ``meta.reconcile`` so the reconcile job requeries it.
                  The money stays debited — we never refund a maybe-delivered
                  purchase, which would leak money if it actually went through.
      "failed"  — definitive failure; wallet refunded, row marked Failed.

    Locks the row and guards on its status, so a later reconcile call can't
    double-settle (credit twice / mark a delivered purchase failed).
    """
    _lock_bill_funding_wallet(txn.pk)
    txn = Transaction.objects.select_for_update().get(pk=txn.pk)
    if _active_reversal_quarantine(txn):
        # A correlated bank-history row says this payout cannot safely be
        # settled/refunded automatically (partial return or a return previously
        # credited as funding).  Callback, portal and cron paths all converge on
        # this state-machine guard, so none can bypass the hold.
        return "quarantined"
    if txn.transaction_status == Transaction.SUCCESS:
        return "success"
    if txn.transaction_status == Transaction.FAILED:
        if result.get("success") and is_bank_payout(txn):
            # A refund (including an exact bank-history return) won the row lock,
            # then an in-flight provider call reported delivery. Neither fact may
            # overwrite the other. Re-open/create a durable conflict and keep the
            # retry key non-terminal until two operators classify it.
            _hold_provider_success_after_refund_locked(txn)
            return "quarantined"
        if result.get("success"):
            _note_delivery_after_refund_locked(txn, result)
        return "failed"

    meta = dict(txn.meta or {})
    if result.get("success"):
        meta.pop("reconcile", None)
        meta.update({k: v for k, v in result.items() if k != "raw"})
        txn.meta = meta
        txn.transaction_status = Transaction.SUCCESS
        txn.save(update_fields=["transaction_status", "meta"])
        _follow_transfer_fee(txn)
        # A purchase delivered late (callback, requery) is a delivery too: it
        # ends a run of refusals of its product (_note_refusal_run).
        service = txn.service
        db_transaction.on_commit(lambda: _end_refusal_run(service), robust=True)
        return "success"
    if result.get("pending"):
        changed = False
        if not meta.get("reconcile"):
            meta["reconcile"] = True
            changed = True
        # Persist the fulfilling rail so reconcile requeries against the SAME rail
        # against the partner-bank VAS status endpoint.
        for k in ("vas_rail", "vas_type"):
            if k in result and meta.get(k) != result[k]:
                meta[k] = result[k]
                changed = True
        if changed:
            txn.meta = meta
            txn.save(update_fields=["meta"])
        return "pending"

    # Definitive failure: refund and mark Failed.
    wallet = Wallet.objects.select_for_update().get(user=txn.user)
    wallet.balance += txn.amount
    wallet.save(update_fields=["balance", "updated"])
    meta.pop("reconcile", None)
    meta["failure"] = result.get("message", "")
    if result.get("status"):
        meta["failure_status"] = result["status"]
    txn.meta = meta
    txn.transaction_status = Transaction.FAILED
    txn.save(update_fields=["transaction_status", "meta"])
    _release_bill_funding(txn)
    _follow_transfer_fee(txn)
    return "failed"


def _note_delivery_after_refund_locked(txn: Transaction, result: dict) -> None:
    """Record a provider reporting delivery of a purchase the ledger already refunded.

    The provider call runs with no lock held, so a failure (a callback, a refusal,
    a requery) can refund the row before a success for the same reference arrives.
    The customer then holds the airtime, data or bill payment and the refund. A
    bank payout in that position is quarantined for two operators (above). A
    purchase left no trace at all: this function answered "failed" and the bank's
    callback logged "already_Failed".

    The ledger is not moved here. Taking the money back is an operator's decision,
    made against the provider's own record. The row is stamped once, under the lock
    ``settle_or_refund`` already holds, and the operator is emailed the reference.
    """
    meta = dict(txn.meta or {})
    if meta.get("delivered_after_refund"):
        return
    provider_status = str(result.get("status") or "")[:64]
    meta["delivered_after_refund"] = {
        "at": timezone.now().isoformat(),
        "status": provider_status,
        "provider_reference": str(result.get("reference") or "")[:64],
    }
    txn.meta = meta
    txn.save(update_fields=["meta"])
    reference, service, amount = txn.reference, txn.service, str(txn.amount)
    log.error("purchase_delivered_after_refund reference=%s status=%s", reference,
              provider_status)

    def _tell_operator():
        from utility.alerts import alert

        alert("A purchase was reported delivered after it had been refunded",
              level="error", reference=reference, service=service, amount=amount,
              provider_status=provider_status or "(none)",
              next_step=("The customer may hold both the purchase and the refund. "
                         "Confirm the delivery with the provider by this reference "
                         "before correcting the wallet. Nothing was changed "
                         "automatically."),
              dedupe=f"delivered-after-refund:{reference}")

    db_transaction.on_commit(_tell_operator, robust=True)


def _release_bill_funding(txn):
    """Called only within the existing once-only refund transaction."""
    binding = BillFundingBinding.objects.filter(transaction=txn).first()
    if binding is not None:
        BillFundingRefund.objects.get_or_create(binding=binding)


def _lock_bill_funding_wallet(transaction_id):
    """Bound bill paths share wallet -> transaction order with bank authorization."""
    user_id = BillFundingBinding.objects.filter(transaction_id=transaction_id).values_list(
        "transaction__user_id", flat=True).first()
    if user_id is not None:
        Wallet.objects.select_for_update().get(user_id=user_id)


#: A provider saying "insufficient balance" is ALWAYS talking about our float.
#:
#: run_provider_purchase debits the customer BEFORE it calls the provider, and
#: debit() raises InsufficientFunds when their wallet cannot cover the amount. So
#: by the time a provider answers at all, the customer's money has already moved.
#: A balance complaint coming back from that call is therefore, by construction,
#: about the balance WE hold with them — it cannot be the customer's.
_PROVIDER_FLOAT_RE = re.compile(
    r"""(
        insufficient                    # "insufficient balance" / "...funds"
      | \blow\s+balance\b
      | \bbalance\s+is\s+(too\s+)?low\b
      | \bwallet\s+is\s+empty\b
      | \btop[\s-]?up\s+your\b
    )""",
    re.I | re.X,
)

#: What the customer is told instead. It does three things the raw text did not:
#: names it as ours, does not assert any balance, and does not imply they did
#: anything wrong. The caller appends "You were not charged."
PROVIDER_FLOAT_MESSAGE = (
    "this is temporarily unavailable on our side, not a problem with your account"
)

#: The gateway refusing us the PRODUCT, in the second person again. ALAT answers an
#: un-entitled product with "You've not been profiled to use this service" — "you"
#: being Zitch, not the customer, who reads it as their own account being ineligible
#: and has no way to act on it. Same harm as the float sentence above and the same
#: remedy: it is an entitlement fault only we can clear, so say so plainly.
_PROVIDER_REFUSED_RE = re.compile(
    r"""(
        \bnot\s+(been\s+)?profiled\b
      | \bnot\s+subscribed\b
      | \bsubscription\s+(key\s+)?(is\s+)?(invalid|not\s+found)\b
      | \b(access\s+denied|unauthori[sz]ed|not\s+authori[sz]ed|forbidden)\b
      # "Authentication Failed" reached a customer verbatim on a ₦55 top-up. It is
      # OUR credentials the bank is rejecting, but it reads as the customer's own
      # sign-in having failed on a screen they reached by passing their PIN — so it
      # is the most alarming of the lot and the least actionable.
      | \bauthentication\s+fail(ed|ure)\b
      | \binvalid\s+credentials?\b
    )""",
    re.I | re.X,
)
PROVIDER_REFUSED_MESSAGE = (
    "this service is temporarily unavailable on our side, not a problem with your "
    "account"
)


def is_account_type_limit_message(message) -> bool:
    return (str(message or "").strip().rstrip(".").casefold()
            == "transfer limit for this account type exceeded")


#: A provider "reason" that only restates the failure. Everything here is a word
#: the customer has already been told; none of it says what to do next.
#: Each part keeps the blanks it takes (common.test_slow_patterns): with a shared
#: ``\s*`` between them, three parts can share one run and divide it every possible
#: way before giving up, which is slow on a long line from a rail we do not control.
_SAYS_ONLY_FAILED_RE = re.compile(
    r"^(?:(?:your|the)\s*+)?+"
    r"(?:(?:transaction|transfer|payment|request|operation|txn)\s*+)?+"
    r"(?:(?:has|have|was|were|is|are|been)\s*+)*+"
    r"(?:not\s++successful|unsuccessful|unsuccessfull|failed|failure|declined|error)"
    r"(?:\s++(?:occurred|occured))?+$", re.I)


def customer_safe_failure(result: dict, *, service: str = "", reference: str = "",
                          fallback: str = "please try again") -> str:
    """The reason a purchase failed, in terms that are TRUE FOR THE CUSTOMER.

    Relaying the provider's own sentence verbatim was actively harmful here.
    partner-bank VAS phrases an empty float in the second person — "Your wallet balance
    (NGN12.25) is insufficient to make this airtime purchase of NGN100" — so a
    customer who had just been shown "Available balance ₦1,000.00" on the confirm
    card was told, seconds later and by their bank, that they had ₦12.25. Both
    numbers were real; only one was theirs. On a money product there is very
    little worse to say by accident, and it was said on every attempt while our
    provider float sat empty.

    The raw text is not lost: settle_or_refund keeps it on the row as
    meta["failure"], the operator console renders that, and an exhausted float
    pages from here, because it is an outage someone has to act on — a top-up,
    not a code change. It is only the CUSTOMER who must never be handed it.

    Every other provider message still passes through unchanged. "Invalid phone
    number for MTN" or "meter not found" is the customer's to act on, and
    replacing those with something vague would trade one bad failure for another.
    """
    message = str((result or {}).get("message") or "").strip()
    if is_account_type_limit_message(message):
        return DAILY_LIMIT_MESSAGE
    if message and _PROVIDER_FLOAT_RE.search(message):
        rail = service or (result or {}).get("vas_rail") or "?"
        # Paged, not just logged. An exhausted float fails EVERY airtime, data and
        # bill purchase on the platform, and it fails them quietly: each customer
        # is refunded and sees one message, so nothing accumulates into a signal
        # and the first real report is a customer complaining. It is also the one
        # class of failure no code change can clear — somebody has to top the
        # account up. Same helper the WhatsApp dead-letter path pages through, and
        # the same rule: alerting must never break the purchase that found it.
        try:
            from utility.alerts import alert

            alert("VAS provider float is exhausted - every airtime/data/bill "
                  "purchase is failing until the provider account is topped up",
                  level="error", rail=rail, provider_said=message[:200])
        except Exception:  # noqa: BLE001
            log.exception("vas_float_alert_failed rail=%s", rail)
        return PROVIDER_FLOAT_MESSAGE
    if message and _PROVIDER_REFUSED_RE.search(message):
        try:
            from utility.alerts import alert

            alert("Wema refused a payment during authentication or access checks",
                  level="error", service=service or "?",
                  payment_reference=reference or "?",
                  provider_status=str(result.get("status") or "")[:40],
                  provider_said=message[:200],
                  next_step=("Trace the payment with Wema and verify the request fields, "
                             "product access and authorization callback delivery."))
        except Exception:  # noqa: BLE001
            log.exception("vas_refused_alert_failed service=%s", service)
        return PROVIDER_REFUSED_MESSAGE
    if _SAYS_ONLY_FAILED_RE.match(" ".join(message.split()).strip(" .!")):
        # The rail answered "Your transaction Failed." and the chat read it back
        # inside its own sentence: "... failed: Your transaction Failed.. Any held
        # amount was returned." (31 Dec 2026). It names nothing the customer can
        # act on, repeats the word at them, and lands two full stops together.
        # The caller's fallback says it once, in our voice; the raw text stays on
        # the row for the operator console either way.
        return fallback
    # Our callers read the reason inside a sentence that supplies its own stop.
    return message.rstrip(".").strip() or fallback


_PRODUCT_KIND_RE = re.compile(r"^(airtime|data|cable|electricity|remita|betting|exam)\b", re.I)


def _refusal_pause_key(service) -> str:
    match = _PRODUCT_KIND_RE.match(str(service or "").strip())
    return f"vas:refused:{match.group(1).lower()}" if match else ""


def _refusal_pause_seconds() -> int:
    return max(0, int(getattr(settings, "VAS_REFUSED_PAUSE_SECONDS", 900) or 0))


def product_refusal_paused(service) -> bool:
    """True while this product is paused because the bank refused it at authentication.

    From 16 to 26 November 2026 the bank answered "Authentication Failed" to
    every electricity payment. Nothing stopped the next one: each customer was
    debited, refused, refunded and told to try again. A refusal of that kind is
    about the product, not the customer, so it now stops the product taking
    payments for VAS_REFUSED_PAUSE_SECONDS. The first payment after the pause
    finds out whether the bank has fixed it.
    """
    key = _refusal_pause_key(service)
    if not key or not _refusal_pause_seconds():
        return False
    try:
        return bool(cache.get(key))
    except Exception:  # noqa: BLE001 - a cache that is down pauses nothing
        return False


def _note_product_refusal(service, status, result) -> None:
    """Start the pause on a bank refusal; end it early on a delivered payment."""
    key = _refusal_pause_key(service)
    seconds = _refusal_pause_seconds()
    if not key or not seconds:
        return
    try:
        if status == "success":
            cache.delete(key)
        elif status == "failed" and _PROVIDER_REFUSED_RE.search(
                str((result or {}).get("message") or "")):
            cache.set(key, True, timeout=seconds)
            log.warning("vas_product_paused product=%s seconds=%s", key.rsplit(":", 1)[-1], seconds)
    except Exception:  # noqa: BLE001 - the pause must never break a settled purchase
        log.exception("vas_product_pause_failed")


#: A refusal the CUSTOMER can put right: a mistyped number, an unknown meter or
#: smartcard. It says nothing about whether the product works. It must name the
#: customer's detail: "Something went wrong" and "Invalid request" are the bank's
#: or ours, and are exactly the refusals the run below exists to catch.
_CUSTOMER_FIXABLE_RE = re.compile(
    r"""(
        \b(invalid|incorrect|wrong|unknown)\s+(phone|mobile|msisdn|meter|smart\s*card
            |iuc|decoder|customer|account|beneficiary|recipient|number)\b
      | \b(phone|mobile|meter|smart\s*card|iuc|decoder|customer|account)(\s+number)?
            \s+(is\s+)?(invalid|incorrect|not\s+valid|not\s+found|does\s+not\s+exist)\b
      | \bnot\s+a\s+valid\s+(phone|mobile|meter|number)\b
    )""",
    re.I | re.X,
)
#: How long a run of refusals is remembered with no purchase of that product at all.
_REFUSAL_RUN_SECONDS = 7 * 24 * 3600


def _refusal_run_threshold() -> int:
    return max(0, int(getattr(settings, "VAS_REFUSAL_RUN_ALERT", 3) or 0))


def _refusal_run_key(service) -> str:
    """The cache key of a product's refusal run, or "" for a non-product row."""
    match = _PRODUCT_KIND_RE.match(str(service or "").strip())
    return f"vas:refusal-run:{match.group(1).lower()}" if match else ""


def _end_refusal_run(service) -> None:
    """A delivered purchase ends its product's run of refusals."""
    key = _refusal_run_key(service)
    if not key:
        return
    try:
        cache.delete(key)
    except Exception:  # noqa: BLE001 - a cache outage must not touch a settlement
        log.warning("vas_refusal_run_reset_failed")


def _note_refusal_run(service, status, result, txn) -> None:
    """Email the operator when every purchase of one product is being refused.

    From 6 to 9 December 2026 Wema answered every airtime purchase with HTTP 400
    "Something went wrong. Please try again", within about 30 ms of our
    authorization callback approving the debit. Each customer was refunded and
    shown the bank's words, and nothing added up to a signal: eight purchases
    failed over three days without one email, because the wording matched
    neither the empty-float alert nor the authentication alert above.

    A run of refusals of one product with nothing delivered in between is the
    product failing, whatever the bank calls it. Once the run reaches
    VAS_REFUSAL_RUN_ALERT refusals (3; 0 switches this off) the operator is
    emailed, once per six hours per product, with the references to give the
    bank. A delivered purchase ends the run. Refusals the customer can fix, and
    those the two alerts above already email, neither add to it nor end it.
    """
    key = _refusal_run_key(service)
    if not _refusal_run_threshold() or not key or txn is None:
        return
    kind = key.rsplit(":", 1)[1]
    if status == "success":
        _end_refusal_run(service)
        return
    try:
        if status != "failed":
            return
        said = str((result or {}).get("message") or "").strip()
        if (_CUSTOMER_FIXABLE_RE.search(said) or _PROVIDER_REFUSED_RE.search(said)
                or _PROVIDER_FLOAT_RE.search(said)):
            return
        run = cache.get(key) or {}
        run = {
            "count": int(run.get("count") or 0) + 1,
            "since": run.get("since") or timezone.now().strftime("%Y-%m-%d %H:%M UTC"),
            "references": [*(run.get("references") or []), txn.reference][-5:],
            "customers": sorted({*(run.get("customers") or []), txn.user_id})[-50:],
            "said": said[:200] or run.get("said", ""),
        }
        cache.set(key, run, timeout=_REFUSAL_RUN_SECONDS)
        if run["count"] < _refusal_run_threshold():
            return
        from utility.alerts import alert

        rail = str(((txn.meta or {}).get("vas_rail")) or "wema")
        alert(f"Every {kind} purchase since {run['since']} has been refused "
              f"({run['count']} in a row, none delivered)",
              level="error", product=kind, rail=rail, refusals=run["count"],
              customers=len(run["customers"]), recent_references=run["references"],
              provider_said=run["said"] or "(no message)",
              next_step=("Customers were refunded automatically. Unless the provider's "
                         "words are about the customer's own details, send these "
                         "references to the provider and ask why they were refused."),
              dedupe=f"vas-refusal-run:{kind}")
    except Exception:  # noqa: BLE001 - alerting must never break a settled purchase
        log.exception("vas_refusal_run_failed product=%s", kind)


def run_provider_purchase(user, amount, service: str, meta: dict, provider_call,
                          idempotency_key: str = ""):
    """Debit the wallet (PENDING) → call the provider → settle the row.

    ``provider_call(reference)`` receives the ledger reference to use as the
    provider's idempotency key and returns the provider result dict. The network
    call runs OUTSIDE the debit transaction, so no row lock is held during I/O.
    With an `idempotency_key`, a duplicate request raises DuplicateTransaction
    before any debit or provider call. Returns ``(status, txn, result)`` where
    status is the settle_or_refund code. Raises InsufficientFunds (-> 402).

    The debit is flagged ``meta.reconcile`` up front — committed atomically with
    the wallet deduction, BEFORE the provider call. The debit commits on its own
    (this function isn't wrapped in an outer transaction, by design, so no lock is
    held across I/O), so if the worker dies during the provider call or the
    settle write (a window up to the provider timeout), the committed PENDING row
    would otherwise carry no reconcile flag and the sweep — which filters on
    ``meta__reconcile=True`` — would never find it: money debited, never settled
    or refunded, stuck forever. Pre-flagging makes every orphan discoverable; the
    happy path clears the flag in ``settle_or_refund`` on a definite outcome.
    """
    # Replay an existing request even if the bank's current entitlement is down.
    # debit still arbitrates concurrent requests via its unique idempotency key.
    if existing_for_key(user, idempotency_key) is not None:
        raise DuplicateTransaction(idempotency_key)
    if product_refusal_paused(service):
        from utility.providers import _VAS_UNAVAILABLE

        raise LimitExceeded(_VAS_UNAVAILABLE)
    reconcile_meta = {**(meta or {}), "reconcile": True,
                      "provider_purchase": True}
    vas_type = biller_transaction_type(service)
    if vas_type:
        from utility.providers import _VAS_UNAVAILABLE, vas_can_settle, vas_provider

        product = {"data": "airtime", "bill": "bills"}.get(vas_type, vas_type)
        # A read-only status probe runs before any ledger mutation and outside
        # wallet locks. The provider boundary checks again before sending money.
        rail = "wema" if vas_type == "remita" else vas_provider(service)
        can_settle, _reason = vas_can_settle(product, rail=rail)
        if not can_settle:
            raise LimitExceeded(_VAS_UNAVAILABLE)
        # Commit the status route with the reservation. A worker can stop after
        # submitting the bill and before receiving or saving the bank's reply.
        # Whether the bank must authorise it, and how long it has to ask, goes
        # with it: only this service can tell (providers.bank_auth_window_stamp).
        # A caller's meta never supplies it.
        from utility.providers import BANK_AUTH_WINDOW_KEY, bank_auth_window_stamp

        reconcile_meta.pop(BANK_AUTH_WINDOW_KEY, None)
        reconcile_meta.update(vas_type=vas_type, vas_rail=rail)
        # A live VTpass order collects its money with a Wema transfer that the
        # bank must authorise through the same callback, under the same age
        # limit, so it records the same window. Without it the reconcile cron,
        # which has no callback settings, could never release an order whose
        # collection never reached the bank: the customer's money stayed held
        # until an operator retried it by hand.
        reconcile_meta.update(bank_auth_window_stamp())
        if rail != "wema":
            from utility import vtpass

            reconcile_meta["vtpass_mode"] = vtpass.mode()
    txn = debit(user, amount, service, meta=reconcile_meta, idempotency_key=idempotency_key)
    result = provider_call(txn.reference)
    status = settle_or_refund(txn, result)
    _note_product_refusal(service, status, result)
    _note_refusal_run(service, status, result, txn)
    return status, txn, result


# The mock rail stamps the NUBANs it invents with this (utility.wema._mock_account),
# which is the only durable trace that an account number was never minted at the bank.
DEMO_ACCOUNT_MARKER = "(demo)"


def is_demo_account(wallet) -> bool:
    """True when this wallet's NUBAN was invented by the MOCK rail.

    Such a number exists nowhere at the bank. It is harmless while the rail is
    mocked, but once live keys are set it is still sitting on the wallet and gets
    sent as the `sourceAccountNumber` of every payout — where the rail's own
    enquiry rejects it, reporting (as ever) that an account number is invalid.
    Nothing about the destination is wrong in that case, which makes it a
    thoroughly misleading failure to debug.
    """
    return DEMO_ACCOUNT_MARKER in (getattr(wallet, "bank_name", "") or "").lower()


def attach_existing_bank_account(user, *, using_bvn: bool | None = None) -> tuple:
    """Read callback-provisioned state; escalate stalled issuance without recreating.

    There is no confirmed phone-only recovery endpoint for this wallet product.
    Do not call account creation again, invent a NUBAN, or imply that a no-op polled
    the bank. The authenticated account callback remains the attachment mechanism.
    """
    from django.core.cache import cache
    from utility.alerts import alert
    from .models import WemaFaceSession

    wallet = get_or_create_wallet(user)
    if wallet.account_number:
        return wallet, "This wallet already has an account number."
    recovered, detail = _attach_after_accepted_code(user)
    if recovered is not None:
        return recovered, detail
    sessions = WemaFaceSession.objects.filter(user=user)
    if using_bvn is not None:
        sessions = sessions.filter(identity_type="bvn" if using_bvn else "nin")
    session = sessions.order_by("-created", "-pk").first()
    if session and session.account_failure_category == "existing_customer":
        recovered, detail = _attach_existing_customer_account(user, session)
        if recovered is not None:
            return recovered, detail
    else:
        # 2 Dec 2026: four verified customers from Aug-Sep had accounts at the
        # bank that were never attached. Their callbacks never arrived and every
        # lookup used the 234... spelling the bank does not file under (#791), so
        # this sweep waited for a callback that would never come. Ask the bank,
        # and attach only on the existing-customer rules (verified identity,
        # holder-name match, opening review kept).
        for kind in ("bvn", "nin"):
            if getattr(user, f"{kind}_verified", False):
                recovered, detail = _attach_verified_customer_account(
                    user, kind, session_id=session.pk if session else None)
                if recovered is not None or "does not match" in detail:
                    # A holder-name mismatch needs a person; say so, not "waiting".
                    return recovered, detail
                break
    if (session and session.account_state == "awaiting_callback"
            and session.updated >= timezone.now() - timedelta(hours=1)):
        return None, "Account creation was accepted; awaiting the bank's account callback."
    # Legacy verified sessions have UNKNOWN issuance, not evidence of acceptance.
    # Alert even for that branch, which previously bypassed the WhatsApp alert and
    # silently looped every fifteen minutes forever. Not for a check that ended on
    # the bank's page: only the customer can do that again, so there is nothing for
    # a person to review, and it was paging every hour (22 Dec 2026).
    if (session and not session.opened_nothing
            and (session.status != WemaFaceSession.PENDING or session.expired)):
        try:
            first_report = cache.add(f"wema-account-review:{user.pk}", True, timeout=60 * 60)
        except Exception:  # noqa: BLE001 - a cache outage must not stop the cron
            first_report = False
        if first_report:
            alert("Funding account requires review; no automatic recovery was performed",
                  level="error", user_id=user.pk, session_id=session.pk,
                  account_state=session.account_state,
                  failure_category=session.account_failure_category or "legacy_unknown")
        return None, "Account setup requires review; bank account creation is not confirmed."
    return None, "No funding account is available; waiting for a confirmed bank account callback."


def _attach_after_accepted_code(user) -> tuple:
    """Read back an account the bank created after accepting the customer's SMS code.

    Accepting the code is the bank accepting account creation; the number follows
    in the account callback and, on the bank's side, in the account-details read.
    On 2 Dec 2026 the bank created an account and its callback was quarantined
    (fixed since), and recovery never asked the bank again because only the
    face-check route read accounts back. This is the same read and the same
    attachment the code-check request makes (wallet.views), with the same later
    holder-name check (finish_accepted_identity, run by the reconcile job).
    It never asks the bank to create anything. Returns (None, detail) when there
    is no accepted code or the bank has no account to give yet.
    """
    from utility import wema as wema_provider
    from whatsapp.models import AuditLog
    from .models import WemaProvisioningAttempt

    # Any identity: callers pass using_bvn=user.bvn_verified, which is still False
    # for a BVN customer until this very account lets the identity finish.
    attempt = (WemaProvisioningAttempt.objects
               .filter(user=user, status=WemaProvisioningAttempt.PENDING,
                       otp_verified_at__isnull=False)
               .order_by("-otp_verified_at", "-pk").first())
    if attempt is None:
        return None, "No accepted SMS code to recover from."
    kind_bvn = attempt.identity_type == WemaProvisioningAttempt.BVN
    lookup = wema_provider.get_account_details(user.phone or "", bvn=kind_bvn)
    number = str(lookup.get("account_number") or "").strip()
    if lookup.get("mock") or not lookup.get("success") or not re.fullmatch(r"[0-9]{10}", number):
        log.info("wema_accepted_code_lookup_unresolved user=%s attempt=%s state=%s",
                 user.pk, attempt.pk, lookup.get("account_lookup_state", "unknown"))
        return None, "The bank has not returned the new account yet."
    wallet, outcome = provision_wema_account(
        user, account_number=number, account_name=lookup.get("account_name", ""),
        bank_name=lookup.get("bank_name", ""), source="otp_recovery")
    if outcome not in ("provisioned", "already"):
        log.warning("wema_accepted_code_attach_refused user=%s outcome=%s", user.pk, outcome)
        return None, "The new bank account could not be attached."
    try:
        pnd = wema_provider.lift_debit_restriction(number, bvn=kind_bvn)
        if not pnd.get("success"):
            log.warning("wema_pnd_lift_failed_recovery user=%s", user.pk)
    except Exception:  # noqa: BLE001 - the account is attached; the hold is retried later
        log.exception("wema_pnd_lift_error_recovery user=%s", user.pk)
    AuditLog.objects.create(
        actor_type="system", actor_id="accepted_code_recovery",
        action="wema_account_recovered_after_code", target=f"user:{user.pk}",
        after={"account_suffix": number[-4:], "identity_type": attempt.identity_type,
               "attempt_id": attempt.pk})
    return wallet, "Your new account was found and attached."


def _name_tokens(value) -> set:
    return {t for t in re.split(r"[^a-z]+", str(value or "").lower()) if len(t) >= 2}


def _attach_existing_customer_account(user, session) -> tuple:
    """Wema refused a new account because this customer already has one.

    Read that account back from Wema's Partnership account-details lookup (the
    same Step 3 read the OTP path uses; it only returns accounts opened under
    Zitch's own channel for this phone) and attach it, but only when:
      - the customer's identity is verified for the session's identity type,
      - the bank's holder name shares the customer's first AND last name,
      - the number is not retired and not on another wallet.
    The attachment carries an opening review, because an account that existed
    before this wallet may already hold money or history.
    """
    return _attach_verified_customer_account(user, session.identity_type, session_id=session.pk)


def _attach_verified_customer_account(user, kind, *, session_id=None) -> tuple:
    """Attach the account the bank holds for a verified customer, on a name match.

    The rules of _attach_existing_customer_account, which this serves: the
    identity is verified, the bank's holder name shares the customer's first and
    last name, the number is not retired or on another wallet, and the account
    keeps an opening-balance review because it may predate this wallet.
    """
    from utility import wema as wema_provider
    from whatsapp.models import AuditLog

    if kind not in ("bvn", "nin") or not getattr(user, f"{kind}_verified", False):
        return None, "Identity is not verified for this account lookup."
    lookup = wema_provider.get_account_details(user.phone or "", bvn=kind == "bvn")
    number = str(lookup.get("account_number") or "").strip()
    if lookup.get("mock") or not lookup.get("success") or not re.fullmatch(r"[0-9]{10}", number):
        log.info("wema_existing_customer_lookup_unresolved user=%s state=%s",
                 user.pk, lookup.get("account_lookup_state", "unknown"))
        return None, "The bank did not return the existing account."
    holder = _name_tokens(lookup.get("account_name"))
    first, last = _name_tokens(user.first_name), _name_tokens(user.last_name)
    if not (first and last and holder & first and holder & last):
        log.warning("wema_existing_customer_name_mismatch user=%s", user.pk)
        return None, "The bank's account holder name does not match this customer."
    wallet, outcome = provision_wema_account(
        user, account_number=number, account_name=lookup.get("account_name", ""),
        bank_name=lookup.get("bank_name", ""), source="existing_customer_lookup")
    if outcome != "provisioned" and outcome != "already":
        log.warning("wema_existing_customer_attach_refused user=%s outcome=%s", user.pk, outcome)
        return None, "The existing bank account could not be attached."
    AuditLog.objects.create(
        actor_type="system", actor_id="existing_customer_lookup",
        action="wema_existing_account_attached", target=f"user:{user.pk}",
        after={"account_suffix": number[-4:], "identity_type": kind, "session_id": session_id})
    return wallet, "Your existing Wema account was found and attached."


def notify_funding_account_reconnected(user) -> None:
    """Tell a customer the account number that was attached with nobody in the chat.

    The bank's account callback, the repair sweep and the face callback attach
    accounts while the customer waits on "we'll message you here as soon as
    it's ready". The message goes through the notification outbox
    (``wallet.notices``): once per account number however often this runs, and
    as the approved template when the customer's 24-hour WhatsApp window has
    closed. Never raises: the account is already attached.
    """
    try:
        from whatsapp.models import PendingAction

        from .notices import queue_account_ready

        # A setup action left open would read the customer's next message as
        # identity input for an account that now exists.
        PendingAction.objects.filter(user=user, action_type="add_account").delete()
        queue_account_ready(user)
    except Exception:  # noqa: BLE001
        log.warning("funding_account_reconnect_notify_failed user=%s", user.pk, exc_info=True)


def repair_missing_funding_accounts(*, email: str = "", limit: int = 20) -> dict:
    """Check callback-provisioned accounts and escalate stalled issuance.

    Does not re-submit identities or promise an unsupported bank-side lookup.
    """
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    User = get_user_model()
    requested = (email or "").strip().lower()
    users = User.objects.filter(is_active=True).filter(
        Q(bvn_verified=True) | Q(nin_verified=True)
    ).filter(
        Q(wallet__isnull=True) | Q(wallet__account_number="")
    ).order_by("id")
    if requested:
        users = users.filter(email__iexact=requested)

    from django.core.cache import cache

    # A fixed first page starves later customers when the first accounts
    # remain pending. Rotate the bounded scan, retaining the per-user lease.
    page_size = max(1, min(int(limit or 20), 100))
    cursor_key = "partner-bank-account-repair:cursor"
    cursor = 0 if requested else cache.get(cursor_key, 0)
    page = list(users.filter(pk__gt=cursor)[:page_size])
    if not page and cursor:
        page = list(users[:page_size])
    if page and not requested:
        cache.set(cursor_key, page[-1].pk, timeout=None)

    checked = repaired = failed = skipped = 0
    for user in page:
        # A read-back is useful when a provider callback was missed; repeatedly
        # calling the same endpoint for an account the provider has not minted is
        # not. The customer-facing face recovery route clears this cache by using
        # a new, explicit bank creation path.
        key = f"partner-bank-account-repair:{user.pk}"
        if not cache.add(key, True, timeout=15 * 60):
            skipped += 1
            continue
        checked += 1
        try:
            wallet, detail = attach_existing_bank_account(user, using_bvn=user.bvn_verified)
        except Exception:  # noqa: BLE001 - one bank timeout must not stop the sweep
            failed += 1
            log.exception("partner_bank_account_repair_failed user=%s", user.pk)
            continue
        if wallet is not None and wallet.account_number:
            repaired += 1
            cache.delete(key)
            log.info("partner_bank_account_repaired user=%s", user.pk)
            notify_funding_account_reconnected(user)
        else:
            log.info("partner_bank_account_not_ready user=%s detail=%s",
                     user.pk, str(detail or "")[:160])

    return {"checked": checked, "repaired": repaired, "failed": failed, "skipped": skipped}


BANK_PAYOUT_META_FILTER = (
    Q(meta__has_key="bank")
    | Q(meta__has_key="wema_transfer")
    | Q(meta__has_key="account")
    | Q(meta__has_key="recipient_account")
    | Q(meta__has_key="recipient_account_number")
)


def is_bank_payout(txn) -> bool:
    """True for a bank-transfer (Wema payout) payout, as opposed to a VAS purchase.

    Payout rows used to be identified only by ``meta.bank``. That stranded real
    pending transfers whenever another caller or older deploy persisted the bank
    details under a different durable key, and it also let those rows fall into
    the VAS requery sweep. Treat the Wema transfer marker and recipient account
    fields as bank-payout evidence too; terminal state changes remain idempotent.
    """
    meta = txn.meta or {}
    return bool(
        meta.get("bank")
        or meta.get("wema_transfer")
        or meta.get("account")
        or meta.get("recipient_account")
        or meta.get("recipient_account_number")
    )


VAS_SERVICE_PREFIXES = (
    "airtime", "data", "cable", "electricity", "remita", "betting", "exam",
)


def is_vas_purchase(txn) -> bool:
    """Whether this pending provider debit belongs to the VTU/VAS status rail."""
    meta = txn.meta if isinstance(getattr(txn, "meta", None), dict) else {}
    if meta.get("provider_purchase") is True:
        return True
    # Backward-compatible classifier for rows created before provider_purchase
    # was stamped. Keep it explicit: a generic reconcile flag is shared by bank
    # payouts, card loads and funding and is never sufficient evidence by itself.
    service = str(getattr(txn, "service", "") or "").strip().lower()
    return service.startswith(VAS_SERVICE_PREFIXES)


def pending_vas_purchases(cutoff):
    """PENDING outbound partner-bank VAS purchases due for requery, EXCLUDING bank-transfer
    payouts. The reconcile sweep (cron + on-demand) requeries each row via
    partner-bank VAS requery, which is only correct for partner-bank VAS purchases; bank payouts are
    settled by the reconcile_wema poller, so they must not be swept here."""
    legacy_services = Q()
    for prefix in VAS_SERVICE_PREFIXES:
        legacy_services |= Q(service__istartswith=prefix)
    queryset = Transaction.objects.filter(
        transaction_status=Transaction.PENDING,
        direction=Transaction.OUT,
        meta__reconcile=True,
        created__lte=cutoff,
    ).filter(Q(meta__provider_purchase=True) | legacy_services)
    return queryset.exclude(BANK_PAYOUT_META_FILTER)


def prepaid_meters_without_token(cutoff, *, since, limit=200) -> list:
    """Paid prepaid electricity purchases with no meter token recorded.

    A prepaid purchase is worth nothing to the customer without its token: it is
    what they type into the meter. The bank answers PayBill "pending" and reports
    the outcome, and possibly the token, in a later callback, so rows paid after
    ``cutoff`` are left alone while that callback can still arrive. A postpaid
    bill has no token. Bounded to purchases created since ``since``.
    """
    from itertools import islice

    from .electricity import is_postpaid, prepaid_token

    # Cap the missing-token report, not the first page of purchases.
    rows = (Transaction.objects
            .filter(transaction_status=Transaction.SUCCESS, direction=Transaction.OUT,
                    service__istartswith="electricity", created__gte=since, created__lte=cutoff)
            .only("reference", "meta", "created").order_by("created", "pk"))

    def missing():
        for txn in rows.iterator(chunk_size=200):
            meta = txn.meta if isinstance(txn.meta, dict) else {}
            if not is_postpaid(meta.get("meter_type")) and not prepaid_token(meta):
                yield txn

    return list(islice(missing(), limit))


def pending_card_fundings(cutoff):
    """Ambiguous card-load POSTs awaiting issuer/operator confirmation."""
    return Transaction.objects.filter(
        transaction_status=Transaction.PENDING,
        direction=Transaction.OUT,
        meta__reconcile=True,
        meta__card_funding=True,
        created__lte=cutoff,
    )


@db_transaction.atomic
def reverse_transfer(reference: str, *, only_if_pending: bool) -> Transaction | None:
    """Refund a settled outbound transfer the provider later failed/reversed.

    Bank payouts are settled optimistically on send, so the disbursement webhook
    is the safety net. Locks the row and guards on status, so only the first
    call (while the row is still Successful/Pending) credits the money back and
    marks it Failed — duplicate webhooks can't double-refund. Returns the row if
    this call performed the reversal, else None.

    `only_if_pending` is for callers acting on a status they read BEFORE taking
    this lock (the reconcile cron). Between its read and this lock a verified
    success callback may have settled the row; refunding it then would pay the
    customer back for money that did reach the recipient. Such a row is left as
    it is and logged for review instead.

    The argument has no default on purpose. With ``False`` this refunds a payout
    already marked Successful, so every caller has to say which it means.
    """
    txn = (
        Transaction.objects.select_for_update()
        .filter(reference=reference, direction=Transaction.OUT)
        .first()
    )
    if (txn is None or txn.transaction_status == Transaction.FAILED
            or _active_reversal_quarantine(txn)):
        return None
    if only_if_pending and txn.transaction_status != Transaction.PENDING:
        log.warning("payout_failure_after_settlement_held reference=%s status=%s",
                    reference, txn.transaction_status)
        return None
    wallet = Wallet.objects.select_for_update().get(user=txn.user)
    wallet.balance += txn.amount
    wallet.save(update_fields=["balance", "updated"])
    txn.transaction_status = Transaction.FAILED
    txn.save(update_fields=["transaction_status"])
    _follow_transfer_fee(txn)
    return txn


@db_transaction.atomic
def settle_payout(reference: str) -> Transaction | None:
    """Mark a PENDING outbound transfer Successful once the rail confirms it.

    Payouts the provider returns as PENDING (queued / awaiting authorization) are
    kept PENDING rather than optimistically settled, so the user is never told
    "sent" for money that might not have moved. The disbursement webhook calls
    this on a success/completed event. Locks the row and guards on status, so only
    the first call settles it (a duplicate webhook is a no-op) and a row that was
    already reversed (Failed) is never resurrected. Returns the row if this call
    settled it, else None.
    """
    txn = (
        Transaction.objects.select_for_update()
        .filter(reference=reference, direction=Transaction.OUT)
        .first()
    )
    if txn is None:
        return None
    if txn.transaction_status == Transaction.FAILED:
        if is_bank_payout(txn):
            # The status poll fetched success before a bank-history refund won
            # this row lock. Retain both facts as a conflict instead of silently
            # discarding the provider success or resurrecting a refunded debit.
            _hold_provider_success_after_refund_locked(txn)
        return None
    if (txn.transaction_status != Transaction.PENDING
            or _active_reversal_quarantine(txn)):
        return None
    meta = dict(txn.meta or {})
    meta.pop("reconcile", None)
    txn.meta = meta
    txn.transaction_status = Transaction.SUCCESS
    txn.save(update_fields=["transaction_status", "meta"])
    _follow_transfer_fee(txn)
    return txn


FUNDING_REVIEW_DISPOSITIONS = frozenset({
    "confirm_paid",
    "mark_failed",
    # Classify a late conflict on a payment whose exact credit already exists.
    # This disposition records evidence only; it never moves wallet money.
    "confirm_existing_credit",
})


def _funding_evidence(evidence) -> dict:
    """Keep only bounded, non-secret settlement correlation fields."""
    if not isinstance(evidence, dict):
        return {}
    return {
        key: str(evidence.get(key) or "")[:160]
        for key in ("source", "provider_reference", "event_id", "evidence_reference")
        if evidence.get(key) is not None
    }


def _verified_funding_amount(value) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return amount if amount.is_finite() and amount > 0 else None


def _mark_funding_review_locked(intent: FundingIntent, *, reason: str,
                                observed_amount=None, observed_currency="",
                                evidence=None) -> FundingIntent:
    """Persist why a locked funding intent was refused automatic settlement."""
    meta = dict(intent.meta or {})
    marker = meta.get("funding_review")
    marker = dict(marker) if isinstance(marker, dict) else {}
    reasons = list(marker.get("reasons") or [])
    clean_reason = str(reason or "funding_verification_failed")[:80]
    if clean_reason not in reasons:
        reasons.append(clean_reason)
    marker.update({
        "active": True,
        "reason": clean_reason,
        "reasons": reasons,
        "expected_amount": str(intent.amount),
        "observed_amount": (str(observed_amount)[:80]
                            if observed_amount is not None else ""),
        "currency": str(observed_currency or "")[:12],
        "last_event_at": timezone.now().isoformat(),
        "event_count": int(marker.get("event_count") or 0) + 1,
    })
    clean_evidence = _funding_evidence(evidence)
    if clean_evidence:
        marker["evidence"] = clean_evidence
    meta["funding_review"] = marker
    intent.meta = meta
    intent.save(update_fields=["meta", "updated"])
    return intent


@db_transaction.atomic
def hold_funding_review(reference: str, *, reason: str, observed_amount=None,
                        observed_currency="", evidence=None) -> FundingIntent | None:
    """Public fail-closed path for a provider verification that cannot settle."""
    intent = (FundingIntent.objects.select_for_update()
              .filter(reference=str(reference or "")).first())
    if intent is None:
        return intent
    return _mark_funding_review_locked(
        intent, reason=reason, observed_amount=observed_amount,
        observed_currency=observed_currency, evidence=evidence,
    )


def funding_review_evidence(intent: FundingIntent) -> dict:
    """Stable snapshot bound into a maker/checker funding resolution."""
    meta = intent.meta if isinstance(intent.meta, dict) else {}
    review = meta.get("funding_review")
    return {
        "reference": intent.reference,
        "user_id": intent.user_id,
        "amount": str(intent.amount),
        "status": intent.status,
        "credited": bool(intent.credited),
        "provider": str(meta.get("provider") or ""),
        "provider_reference": str(meta.get("provider_reference") or ""),
        "review": dict(review) if isinstance(review, dict) else {},
    }


def _settle_funding_locked(intent: FundingIntent, *, verified_amount,
                           verified_currency, evidence=None,
                           allow_active_review=False) -> Transaction | None:
    if intent.credited:
        return None

    if intent.status == FundingIntent.FAILED and not allow_active_review:
        # A prior definitive rejection or an operator's mark-failed decision is
        # part of the state machine.  A delayed success is conflicting evidence,
        # not permission to resurrect the intent automatically after the customer
        # may already have started another charge.
        _mark_funding_review_locked(
            intent, reason="success_after_failed",
            observed_amount=verified_amount,
            observed_currency=verified_currency,
            evidence=evidence,
        )
        return None

    existing_review = (intent.meta or {}).get("funding_review") or {}
    if (isinstance(existing_review, dict)
            and existing_review.get("active") is True
            and not allow_active_review):
        # Conflicting provider evidence is sticky.  A later automatic callback
        # cannot silently overrule it; only the maker/checker resolver below may
        # settle while this hold is active.
        log.warning("funding_settlement_held_for_review ref=%s", intent.reference)
        return None

    meta_now = intent.meta if isinstance(intent.meta, dict) else {}
    if str(meta_now.get("provider") or "") == "mono" and not allow_active_review:
        # A linked-bank (DirectPay) payment settles into Zitch's Mono account, not
        # the customer's partner-bank account, so it may credit spendable balance
        # only while explicitly enabled on a real Mono rail; a simulated payment
        # never does. Otherwise it is held for an operator to refund or confirm.
        from utility import mono

        reason = ("simulated_directpay" if meta_now.get("mock")
                  else "" if mono.directpay_funding_enabled(intent.user)
                  else "directpay_funding_disabled")
        if reason:
            _mark_funding_review_locked(
                intent, reason=reason, observed_amount=verified_amount,
                observed_currency=verified_currency, evidence=evidence,
            )
            from utility.alerts import alert

            alert("banklink_directpay_held: a linked-bank payment was held for review, "
                  "not credited; refund it through Mono or confirm it in the "
                  "funding-review queue", level="error", reference=intent.reference,
                  reason=reason, amount=str(intent.amount))
            log.error("banklink_directpay_held ref=%s reason=%s", intent.reference, reason)
            return None

    amount = _verified_funding_amount(verified_amount)
    currency = str(verified_currency or "").strip().upper()
    if amount is None:
        log.warning("funding_settlement_invalid_amount ref=%s amount=%r",
                    intent.reference, verified_amount)
        _mark_funding_review_locked(
            intent, reason="invalid_verified_amount",
            observed_amount=verified_amount, observed_currency=currency,
            evidence=evidence,
        )
        return None
    if currency != "NGN":
        log.warning("funding_settlement_invalid_currency ref=%s currency=%r",
                    intent.reference, verified_currency)
        _mark_funding_review_locked(
            intent, reason="currency_mismatch", observed_amount=amount,
            observed_currency=currency, evidence=evidence,
        )
        return None
    if amount != intent.amount:
        log.warning("funding_settlement_amount_mismatch ref=%s expected=%s observed=%s",
                    intent.reference, intent.amount, amount)
        _mark_funding_review_locked(
            intent, reason="amount_mismatch", observed_amount=amount,
            observed_currency=currency, evidence=evidence,
        )
        return None

    meta = dict(intent.meta or {})
    clean_evidence = _funding_evidence(evidence)
    settlement = {
        "provider": str(meta.get("provider") or ""),
        "provider_reference": str(
            clean_evidence.get("provider_reference")
            or meta.get("provider_reference") or intent.reference
        )[:160],
        "verified_amount": str(amount),
        "currency": currency,
        "settled_at": timezone.now().isoformat(),
        **clean_evidence,
    }
    txn = credit(
        intent.user, amount, "Wallet top-up",
        meta={"reference": intent.reference, "funding_settlement": settlement},
        reference=intent.reference,
    )

    review = meta.get("funding_review")
    if isinstance(review, dict):
        review = dict(review)
        review["active"] = False
        review["resolved_at"] = timezone.now().isoformat()
        review["resolution"] = "verified_exact_payment"
        meta["funding_review"] = review
    meta["funding_settlement"] = settlement
    intent.meta = meta
    intent.status = FundingIntent.PAID
    intent.credited = True
    # ``amount`` is the customer's immutable requested amount.  Never rewrite
    # it with provider input; exact equality above is the settlement boundary.
    intent.save(update_fields=["status", "credited", "meta", "updated"])
    return txn


@db_transaction.atomic
def settle_funding(reference: str, verified_amount=None, *,
                   verified_currency=None, evidence=None) -> Transaction | None:
    """Credit one intent only for an exact, verified NGN payment, exactly once."""
    intent = (FundingIntent.objects.select_for_update()
              .filter(reference=str(reference or "")).first())
    if intent is None:
        return None
    return _settle_funding_locked(
        intent, verified_amount=verified_amount,
        verified_currency=verified_currency, evidence=evidence,
    )


@db_transaction.atomic
def resolve_funding_review(reference: str, *, disposition: str, reason: str,
                           confirmed_amount=None, evidence_reference: str,
                           evidence_snapshot: dict, actor,
                           approval_id: int) -> dict:
    """Resolve held wallet funding only after maker/checker evidence review."""
    disposition = str(disposition or "").strip()
    reason = str(reason or "").strip()
    evidence_reference = str(evidence_reference or "").strip()[:160]
    if disposition not in FUNDING_REVIEW_DISPOSITIONS:
        raise ValueError("Invalid funding-review disposition")
    if len(reason) < 12:
        raise ValueError("Resolution reason must be at least 12 characters")
    if len(evidence_reference) < 4:
        raise ValueError("A provider evidence reference is required")
    if not isinstance(approval_id, int) or approval_id <= 0:
        raise ValueError("A valid approval id is required")

    intent = (FundingIntent.objects.select_for_update()
              .filter(reference=str(reference or "")).first())
    if intent is None:
        raise ValueError("Funding intent no longer exists")
    if funding_review_evidence(intent) != (evidence_snapshot or {}):
        raise ValueError(
            "Funding evidence changed after submission; create a new approval"
        )
    review = (intent.meta or {}).get("funding_review") or {}
    if not isinstance(review, dict) or review.get("active") is not True:
        raise ValueError("This funding intent is no longer awaiting resolution")

    already_credited = bool(intent.credited or intent.status == FundingIntent.PAID)
    if already_credited and disposition != "confirm_existing_credit":
        raise ValueError(
            "An already-credited funding conflict requires confirm_existing_credit"
        )
    if not already_credited and disposition == "confirm_existing_credit":
        raise ValueError("No existing wallet credit is available to confirm")

    actor_label = (getattr(actor, "email", "") or getattr(actor, "username", "")
                   or str(getattr(actor, "pk", actor)))
    resolution = {
        "disposition": disposition,
        "reason": reason[:300],
        "evidence_reference": evidence_reference,
        "actor": actor_label,
        "approval_id": approval_id,
        "resolved_at": timezone.now().isoformat(),
    }
    txn = None
    if disposition == "confirm_paid":
        amount = _verified_funding_amount(confirmed_amount)
        if amount is None or amount != intent.amount:
            raise ValueError("Confirmed amount must exactly match the funding request")
        txn = _settle_funding_locked(
            intent, verified_amount=amount, verified_currency="NGN",
            evidence={
                "source": "operator_resolution",
                "evidence_reference": evidence_reference,
            },
            allow_active_review=True,
        )
        if txn is None:
            raise ValueError("Funding could not be credited")
        intent.refresh_from_db()
    elif disposition == "mark_failed":
        intent.status = FundingIntent.FAILED
    else:  # confirm_existing_credit
        amount = _verified_funding_amount(confirmed_amount)
        if amount is None or amount != intent.amount:
            raise ValueError("Confirmed amount must exactly match the funding request")
        if not intent.credited or intent.status != FundingIntent.PAID:
            raise ValueError(
                "Funding flags are inconsistent; reconcile them before confirming the credit"
            )
        txn = (Transaction.objects.select_for_update()
               .filter(reference=intent.reference, user_id=intent.user_id,
                       direction=Transaction.IN,
                       transaction_status=Transaction.SUCCESS,
                       amount=intent.amount)
               .first())
        if txn is None:
            raise ValueError(
                "The existing wallet credit ledger row was not found; no-balance confirmation is unsafe"
            )
        resolution["balance_movement"] = "0.00"
        resolution["existing_credit_reference"] = txn.reference

    meta = dict(intent.meta or {})
    marker = dict(meta.get("funding_review") or {})
    marker["active"] = False
    marker["resolution"] = resolution
    meta["funding_review"] = marker
    intent.meta = meta
    update_fields = ["meta", "updated"]
    if disposition == "mark_failed":
        update_fields.append("status")
    intent.save(update_fields=update_fields)
    return {
        "reference": intent.reference,
        "disposition": disposition,
        "credited": bool(intent.credited),
        "transaction_reference": txn.reference if txn is not None else "",
        "balance_movement": "0.00" if disposition == "confirm_existing_credit" else "",
    }


@db_transaction.atomic
def settle_reserved_funding(transaction_reference: str, amount, user, *,
                            expected_account: str | None = None,
                            statement: dict | None = None) -> Transaction | None:
    """Credit a wallet for an inbound bank transfer to its reserved account, once.

    Keyed on the provider's transaction_reference (unique per payment): the ledger
    row's unique `reference` is the idempotency guard, so a redelivered webhook
    is a no-op rather than a double-credit. Returns the credit row, or None if
    the payment was already applied (or the inputs are incomplete).

    `statement` is what the bank's statement row said about the payment (see
    `statement_note`), kept on the row so its receipt can name who paid.
    """
    if not transaction_reference or amount is None:
        log.warning("reserved_funding_incomplete txref=%r amount=%r", transaction_reference, amount)
        return None
    existing = (
        Transaction.objects
        .filter(reference=transaction_reference)
        .select_related("user")
        .only("id", "user_id", "amount", "direction", "transaction_status", "service", "meta")
        .first()
    )
    if existing is not None:
        meta = existing.meta or {}
        log.warning(
            "reserved_funding_duplicate txref=%s target_user=%s existing_user=%s "
            "existing_amount=%s incoming_amount=%s existing_direction=%s "
            "existing_status=%s existing_service=%s existing_channel=%s",
            transaction_reference,
            getattr(user, "id", None),
            existing.user_id,
            existing.amount,
            amount,
            existing.direction,
            existing.transaction_status,
            existing.service,
            meta.get("channel") or meta.get("provider") or "",
        )
        return None
    try:
        meta = {"reference": transaction_reference, "channel": "reserved_account"}
        if statement:
            meta["statement"] = dict(statement)
        return credit(
            user, amount, "Wallet funding",
            meta=meta,
            reference=transaction_reference,
            expected_account=expected_account,
        )
    except IntegrityError:
        # Raced duplicate webhook slipped past the exists() check — the unique
        # reference rejected it; the balance bump is rolled back to the savepoint.
        return None


# Account-reference prefix for Wema/ALAT wallets included in deposit reconciliation.
WEMA_ACCOUNT_REF_PREFIX = "WEMA-WALLET-"


def wema_account_reference(user) -> str:
    return f"{WEMA_ACCOUNT_REF_PREFIX}{user.id}"


def wema_provisioned_wallets():
    """Wallets whose funding account lives on Wema and must be swept for deposits.

    Older reserved-account code could store either the generic ``ZITCH-WALLET-``
    reference or incomplete bank metadata even though the number was minted on
    Wema. Those accounts look valid in the app and on WhatsApp, but the funding
    reconciler skipped them because it only scanned ``WEMA-WALLET-`` references.
    Include real Wema-style ``045`` NUBANs so existing customers' deposits are
    polled without needing a manual data repair; demo/mock accounts stay
    excluded.
    """
    from wallet.funding_holds import DestinationDigest
    from wallet.models import UnsettledFunding
    from wallet.partnership import retired_wallet_markers

    return (Wallet.objects
            .filter(Q(account_reference__startswith=WEMA_ACCOUNT_REF_PREFIX)
                    | (Q(account_reference__startswith="ZITCH-WALLET-")
                       & Q(bank_name__icontains="Wema"))
                    | Q(account_number__regex=r"^045[0-9]{7}$"))
            .exclude(account_number="")
            .exclude(account_number__startswith="711")
            .exclude(retired_wallet_markers())
            .alias(destination_digest=DestinationDigest("account_number"))
            .exclude(destination_digest__in=UnsettledFunding.objects.values("destination_digest"))
            .exclude(bank_name__icontains=DEMO_ACCOUNT_MARKER))


def _reversal_lookback_start():
    """How far back a returned credit is matched to a payout without an exact index."""
    days = int(getattr(settings, "WEMA_REVERSAL_LOOKBACK_DAYS", 30) or 30)
    return timezone.now() - timedelta(days=days)


def self_payout_references(user) -> list[str]:
    """Recent references of this user's outbound bank-transfer payouts.

    Use the same durable metadata shapes as :func:`is_bank_payout`; older app and
    WhatsApp releases did not always store ``meta.bank``.  The returned set is
    matched against inbound polled credit rows to spot a payout that BOUNCED BACK
    into the sender's own NUBAN.

    Bounded to the last ``WEMA_REVERSAL_LOOKBACK_DAYS`` (default 30). Unbounded,
    this grows without limit for the customer, and the caller substring-scans the
    whole list against every polled credit row — so the cost of one reconcile
    sweep is payouts-ever x credit-rows, which is fine today and quietly becomes
    the slowest thing in the cron as accounts age. ``apply_wema_credit`` performs
    a bounded, indexed exact lookup for reference-shaped values in a row when the
    recent set misses, so a late reversal remains safe without loading all payout
    references for every account."""
    payouts = (Transaction.objects
               .filter(BANK_PAYOUT_META_FILTER, user=user,
                       direction=Transaction.OUT, created__gte=_reversal_lookback_start())
               .only("reference", "meta"))
    return [txn.reference for txn in payouts
            if txn.reference and is_bank_payout(txn)]


def _reversal_reference(tx: dict, references) -> str | None:
    """The payout reference this credit-history row is a reversal of, or None.

    Matched by substring over the WHOLE raw row (any field — referenceId,
    narration, remarks…), so it doesn't depend on Wema's undocumented reversal
    shape. Ledger references are long unique tokens, so a hit can only mean the
    row relates to that payout. Only the wallet owner's OWN payout references are
    ever passed in: an inbound credit carrying ANOTHER user's payout reference is
    a genuine deposit (their payout arriving here) and must still credit."""
    if not references:
        return None
    try:
        blob = json.dumps(tx, default=str).upper()
    except (TypeError, ValueError):
        blob = str(tx).upper()
    for ref in references:
        if ref.upper() in blob:
            return ref
    return None


# Fields of a history row whose text the SENDER chooses (or the bank copies from
# the sender), as opposed to identifiers the bank assigns.
_SENDER_TEXT_KEYS = frozenset({
    "narration", "narrative", "remark", "remarks", "description", "memo", "note",
    "notes", "title", "details", "paymentdetails", "purpose", "sender", "sendername",
})


def _without_sender_text(value, _depth=0):
    """A copy of a history row with the sender-written text fields removed."""
    if _depth > 6:
        return None
    if isinstance(value, dict):
        return {k: _without_sender_text(v, _depth + 1) for k, v in value.items()
                if str(k).replace("_", "").casefold() not in _SENDER_TEXT_KEYS}
    if isinstance(value, list):
        return [_without_sender_text(v, _depth + 1) for v in value[:64]]
    return value


# Provider history rows are small JSON objects.  When a row misses the bounded
# recent-reference set above, extract at most this many reference-shaped tokens
# from its VALUES (never its field names) and resolve them through the globally
# indexed Transaction.reference column.  This is bounded by the row, rather than
# by the lifetime number of payouts on the account.
_REFERENCE_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9_-]{3,63}(?![A-Za-z0-9_-])")
# Production references made by ``make_reference`` are a four-letter prefix plus
# twelve hex characters.  Find that exact fragment even when the provider glues a
# label to it (``REV-ZTCH...`` / ``REF_ZTCH...``), where the generic token above
# quite correctly sees one larger token that would not equal the indexed ledger
# reference.
_GENERATED_REFERENCE_FRAGMENT = re.compile(
    r"(?:ZTCH|ZTRF|ZPAY|ZFND)[A-F0-9]{12}", re.IGNORECASE)
_MAX_REFERENCE_CANDIDATES = 64
_MAX_REFERENCE_VALUE_CHARS = 4096


def _reference_candidates(tx: dict) -> list[str]:
    """Return a bounded set of exact-reference candidates found in row values."""
    candidates: list[str] = []
    seen: set[str] = set()
    stack = [tx]
    containers_seen: set[int] = set()

    while stack and len(candidates) < _MAX_REFERENCE_CANDIDATES:
        value = stack.pop()
        if isinstance(value, dict):
            marker = id(value)
            if marker in containers_seen:
                continue
            containers_seen.add(marker)
            stack.extend(reversed(list(value.values())))
            continue
        if isinstance(value, (list, tuple, set)):
            marker = id(value)
            if marker in containers_seen:
                continue
            containers_seen.add(marker)
            stack.extend(reversed(list(value)))
            continue
        if value is None:
            continue

        text = str(value)[:_MAX_REFERENCE_VALUE_CHARS]
        for match in _GENERATED_REFERENCE_FRAGMENT.finditer(text):
            candidate = match.group(0).upper()
            if candidate not in seen:
                seen.add(candidate)
                candidates.append(candidate)
                if len(candidates) >= _MAX_REFERENCE_CANDIDATES:
                    break
        if len(candidates) >= _MAX_REFERENCE_CANDIDATES:
            break
        for match in _REFERENCE_TOKEN.finditer(text):
            raw = match.group(0)
            # Zitch-generated references are uppercase.  Retain the provider's
            # spelling as well so exact, indexed lookup also handles legacy rows.
            for candidate in (raw, raw.upper()):
                if candidate in seen:
                    continue
                seen.add(candidate)
                candidates.append(candidate)
                if len(candidates) >= _MAX_REFERENCE_CANDIDATES:
                    break
    return candidates


def _historical_reversal_reference(user, tx: dict) -> str | None:
    """Resolve an embedded historical payout reference without an all-time scan.

    ``Transaction.reference`` is globally indexed and unique, so querying the
    bounded candidates extracted from this one provider row remains cheap even
    when the customer's payout history is large.  Ownership, direction, and the
    full bank-payout predicate prevent another customer's payout reference from
    turning their incoming transfer into this wallet's reversal.
    """
    candidates = _reference_candidates(tx)
    if not candidates:
        return None
    payouts = (Transaction.objects
               .filter(BANK_PAYOUT_META_FILTER, user=user,
                       direction=Transaction.OUT, reference__in=candidates)
               .only("reference", "meta"))
    for payout in payouts:
        if payout.reference and is_bank_payout(payout):
            return payout.reference
    # The bank also gives each transfer a reference of its own. It is kept on the
    # payout, and the bank has indexed some transfers under it alone (see
    # wema.confirm_transfer_status). A return naming only that one was credited as
    # a new deposit while the failed transfer was refunded as well. Labels glued to
    # it ("REV-<reference>") are split off. No index covers this key, so the search
    # keeps to the reversal lookback.
    parts = {part for name in candidates for part in re.split(r"[-_]", name) if len(part) >= 10}
    payout = (Transaction.objects
              .filter(user=user, direction=Transaction.OUT, created__gte=_reversal_lookback_start(),
                      meta__wema_transfer__platform_reference__in=[*candidates, *parts])
              .only("reference").first())
    return payout.reference if payout is not None else None


def _is_returned_transfer_fee(user, payout_reference: str, amount: Decimal) -> bool:
    """Whether a credit naming this transfer is its fee coming back, not its money.

    The bank takes the NIP fee and the stamp duty as postings of their own, so it
    can return them that way. ``meta.transfer_fee`` holds the two together.
    """
    payout = (Transaction.objects
              .filter(user=user, direction=Transaction.OUT, reference=payout_reference)
              .only("amount", "meta").first())
    fee = _reversal_amount((payout.meta or {}).get("transfer_fee")) if payout else None
    return fee is not None and amount <= fee and amount != payout.amount


def _own_bank_debit_purchase_reference(user, tx: dict) -> str | None:
    """This customer's own bill or partner-bank VAS purchase that ``tx`` quotes, or None.

    Bills and partner-bank airtime/data are paid from the customer's own account
    at the bank, like a transfer, so a purchase that fails can come back as a
    credit on the bank statement quoting its reference. The ledger has its own
    refund for a failed purchase (``settle_or_refund``), so such a credit must not
    also be paid out as new funding: that credited the same refund twice. Only
    payouts were recognised as returns before. Bounded like
    :func:`_historical_reversal_reference`: exact references taken from this row
    only, owned by this customer, outbound, and not a payout (payouts have their
    own matching above).
    """
    candidates = _reference_candidates(tx)
    if not candidates:
        return None
    rows = list(Transaction.objects
                .filter(user=user, direction=Transaction.OUT, reference__in=candidates)
                .exclude(BANK_PAYOUT_META_FILTER)
                .only("pk", "reference", "meta", "service"))
    if not rows:
        return None
    funded = set(BillFundingBinding.objects.filter(transaction__in=rows).values_list(
        "transaction_id", flat=True))
    for row in rows:
        meta = row.meta if isinstance(row.meta, dict) else {}
        if meta.get(INTERNAL_EVIDENCE_META_KEY) or meta.get("internal_movement"):
            continue
        if row.pk in funded or is_vas_purchase(row):
            return row.reference
    return None


#: Stamped on a bill/VAS purchase once a bank credit has been held as its return,
#: so one purchase holds at most one returned credit.
PURCHASE_RETURN_META_KEY = "wema_purchase_return"


def _purchase_debited_bank_account(row, *, account: str, funded: dict) -> bool:
    """Whether ``row`` is a transfer or bill/VAS purchase the bank took from ``account``.

    Evidence that the money actually left the customer's account at the bank is
    required: the bank asked us to authorize the debit (``_authorize_payout``
    stamps ``meta.wema_auth``). A purchase refused before it reached the bank
    moved nothing there, so nothing can come back for it. VTpass bills are left
    out: their refund leg carries its own settlement token (SettlementFunding).
    """
    meta = row.meta if isinstance(row.meta, dict) else {}
    if meta.get(INTERNAL_EVIDENCE_META_KEY) or meta.get("internal_movement"):
        return False
    if meta.get("vas_rail") == "vtpass" or not meta.get("wema_auth"):
        return False
    if is_bank_payout(row):
        # Its money may already have come back quoting it (_apply_matched_reversal).
        return not ReversalEvidence.objects.filter(payout=row, amount=row.amount).exists()
    if row.pk in funded:
        source = str(funded[row.pk] or "")
        return not source or not account or source == account
    return is_vas_purchase(row) and str(meta.get("vas_rail") or "wema") == "wema"


def _mark_purchase_returned(row: Transaction, *, inbound_reference: str,
                            amount: Decimal, basis: str) -> None:
    """Record on a LOCKED purchase row which bank credit was held as its return."""
    meta = dict(row.meta or {})
    if isinstance(meta.get(PURCHASE_RETURN_META_KEY), dict):
        return
    meta[PURCHASE_RETURN_META_KEY] = {
        "inbound_reference": str(inbound_reference)[:255],
        "amount": str(amount),
        "basis": basis,
        "held_at": timezone.now().isoformat(),
    }
    row.meta = meta
    row.save(update_fields=["meta"])


@db_transaction.atomic
def _claim_referenced_purchase_return(user, purchase_reference: str, *,
                                      inbound_reference: str, amount: Decimal) -> None:
    """Mark a purchase a credit QUOTED as returned, so an amount match skips it."""
    row = (Transaction.objects.filter(user=user, reference=purchase_reference,
                                      direction=Transaction.OUT)
           .only("pk").first())
    if row is None:
        return
    _lock_bill_funding_wallet(row.pk)
    row = Transaction.objects.select_for_update().get(pk=row.pk)
    _mark_purchase_returned(row, inbound_reference=inbound_reference, amount=amount,
                            basis="reference")


def _hold_unreferenced_purchase_return(wallet, *, inbound_reference: str,
                                       amount: Decimal):
    """Hold a credit that is most likely the bank returning a failed debit.

    The bank does not always quote the reference when it returns a failed
    transfer, bill or airtime/data debit, and its narration need not say
    "reversal". The ledger refunds the debit itself (``settle_or_refund``), so
    crediting that row as funding paid the same money twice. A credit is held when
    its amount equals a transfer or purchase this customer's account paid at the
    bank (the bank asked to authorize it) within ``WEMA_PURCHASE_RETURN_LOOKBACK_DAYS``,
    that is refunded on the ledger (or still pending: the bank can return the
    money before our requery refunds it) and has not already had a return held.
    The purchase is marked, so it holds one credit at most; a deposit of any
    other amount is untouched. Held rows go to the reversal-evidence queue
    operators already work (``unmatched_reversal_evidence``); nothing is dropped.

    Returns ``(purchase_reference, case, changed)`` when held, else None.
    """
    days = int(getattr(settings, "WEMA_PURCHASE_RETURN_LOOKBACK_DAYS", 3) or 3)
    since = timezone.now() - timedelta(days=days)
    candidates = list(
        Transaction.objects
        .filter(user=wallet.user, direction=Transaction.OUT, currency="NGN",
                amount=amount, created__gte=since,
                transaction_status__in=(Transaction.FAILED, Transaction.PENDING))
        .order_by("created", "pk")
        .only("pk", "reference", "meta", "service")[:20])
    if not candidates:
        return None
    funded = dict(BillFundingBinding.objects.filter(transaction__in=candidates)
                  .values_list("transaction_id", "source_account"))
    for candidate in candidates:
        if not _purchase_debited_bank_account(candidate, account=wallet.account_number,
                                              funded=funded):
            continue
        marker = (candidate.meta or {}).get(PURCHASE_RETURN_META_KEY)
        if isinstance(marker, dict) and marker.get("inbound_reference") != inbound_reference:
            continue
        with db_transaction.atomic():
            # Same lock order as refund(): the bill wallet, then the row, then
            # (inside _record_unmatched_reversal) the customer's wallet.
            _lock_bill_funding_wallet(candidate.pk)
            row = Transaction.objects.select_for_update().get(pk=candidate.pk)
            marker = (row.meta or {}).get(PURCHASE_RETURN_META_KEY)
            if isinstance(marker, dict) and marker.get("inbound_reference") != inbound_reference:
                continue  # Another credit claimed this purchase first.
            if row.transaction_status == Transaction.SUCCESS:
                continue  # Delivered meanwhile: nothing of it can come back.
            _mark_purchase_returned(row, inbound_reference=inbound_reference,
                                    amount=amount, basis="amount")
            case, changed = _record_unmatched_reversal(
                wallet, inbound_reference=inbound_reference, received_amount=amount,
                purchase_reference=row.reference)
            return row.reference, case, changed
    return None


_WEMA_REVERSAL_MARKER = re.compile(
    r"\b(?:REVERSAL|REVERSED|BOUNCED)\b|BOUNCE\s+BACK|RETURN\s+OF\s+FUNDS|RETURNED\s+TRANSFER",
    re.IGNORECASE,
)


def _looks_like_unmatched_reversal(tx: dict) -> bool:
    """Whether a Wema credit row carries an explicit reversal marker.

    Some Wema reversal rows omit the original payout reference. When the wallet
    has outbound payouts, treating such a row as fresh funding can double-credit
    the user once the payout poller also refunds it. These rows are quarantined
    for manual reconciliation instead of moving money automatically.  The marker
    itself is enough to quarantine: a missing recent-reference set can mean the
    payout is old or used a legacy metadata shape, not that the row is funding.
    """
    # Search free-text provider VALUES, plus truthy values on a narrow allowlist
    # of explicit boolean marker fields.  A perfectly ordinary row such as
    # {"reversal": false} must not be quarantined merely because its key names
    # the concept. Bound both traversal and text size so an unexpectedly large or
    # nested provider row cannot turn one sweep into unbounded work.
    explicit_marker_keys = {
        "reversal", "isreversal", "is_reversal", "reversed",
        "isreturned", "is_returned", "returned",
    }
    stack = [tx]
    containers_seen: set[int] = set()
    scalar_values_seen = 0
    while stack and scalar_values_seen < 256:
        value = stack.pop()
        if isinstance(value, dict):
            marker = id(value)
            if marker in containers_seen:
                continue
            containers_seen.add(marker)
            for key, item in value.items():
                normalized_key = re.sub(r"[^a-z_]", "", str(key).lower())
                if normalized_key in explicit_marker_keys:
                    if item is True:
                        return True
                    if isinstance(item, str) and item.strip().lower() in {
                            "true", "yes", "y", "1"}:
                        return True
                stack.append(item)
            continue
        if isinstance(value, (list, tuple, set)):
            marker = id(value)
            if marker in containers_seen:
                continue
            containers_seen.add(marker)
            stack.extend(reversed(list(value)))
            continue
        if value is None or isinstance(value, bool):
            continue
        scalar_values_seen += 1
        if _WEMA_REVERSAL_MARKER.search(str(value)[:_MAX_REFERENCE_VALUE_CHARS]):
            return True
    return False


def _masked_account(value: str) -> str:
    digits = str(value or "")
    return f"***{digits[-4:]}" if digits else "unset"


def _active_reversal_quarantine(txn: Transaction) -> bool:
    marker = (txn.meta or {}).get("wema_reversal_quarantine") or {}
    if isinstance(marker, dict) and marker.get("active") is True:
        return True
    if not getattr(txn, "pk", None):
        return False
    return ReversalEvidence.objects.filter(
        Q(payout_id=txn.pk) | Q(associated_payouts__pk=txn.pk),
        state__in=(ReversalEvidence.ACTIVE, ReversalEvidence.CONFLICT),
    ).distinct().exists()


def _quarantine_evidence(marker: dict) -> list[dict]:
    """Return normalized per-bank-row evidence, including legacy markers."""
    if not isinstance(marker, dict):
        return []
    entries = [dict(item) for item in (marker.get("evidence") or [])
               if isinstance(item, dict)]
    if entries:
        return entries
    # Markers written before evidence became a list carried one row at the top
    # level.  Upgrade it in memory so those live holds remain resolvable.
    if marker.get("ledger_reference") or marker.get("inbound_reference"):
        return [{
            "reason": str(marker.get("reason") or "legacy_quarantine"),
            "inbound_reference": str(marker.get("inbound_reference") or ""),
            "ledger_reference": str(marker.get("ledger_reference") or ""),
            "received_amount": str(marker.get("received_amount") or ""),
            "detected_at": marker.get("detected_at"),
            "last_seen_at": marker.get("last_seen_at"),
            "resolved": marker.get("active") is False and bool(marker.get("resolution")),
            "resolution": marker.get("resolution") or {},
        }]
    return []


def _evidence_snapshot(entry: dict) -> dict:
    """Immutable fields bound into a maker/checker request."""
    snapshot = {
        "reason": str(entry.get("reason") or ""),
        "inbound_reference": str(entry.get("inbound_reference") or ""),
        "ledger_reference": str(entry.get("ledger_reference") or ""),
        "received_amount": str(entry.get("received_amount") or ""),
        "detected_at": str(entry.get("detected_at") or ""),
    }
    # New approvals bind to the indexed evidence row and its material version.
    # Keep the legacy five-field shape above so an active pre-deploy JSON marker
    # can be adopted without making the operator recreate it by hand.
    if entry.get("evidence_id") is not None:
        snapshot.update({
            "evidence_id": int(entry["evidence_id"]),
            "version": int(entry.get("version") or 0),
            "state": str(entry.get("state") or ""),
            "initial_reason": str(entry.get("initial_reason") or
                                  entry.get("reason") or ""),
            "payout_reference": str(entry.get("payout_reference") or ""),
            "associated_payout_references": sorted(
                str(value) for value in
                (entry.get("associated_payout_references") or [])
            ),
            "observed_amounts": [str(value) for value in
                                 (entry.get("observed_amounts") or [])],
        })
    return snapshot


def _same_money(left, right) -> bool:
    """Compare provider/JSON money strings without formatting sensitivity."""
    try:
        left_value = Decimal(str(left))
        right_value = Decimal(str(right))
    except (InvalidOperation, TypeError, ValueError):
        return False
    return (left_value.is_finite() and right_value.is_finite()
            and left_value == right_value)


_ACTIVE_REVERSAL_STATES = (ReversalEvidence.ACTIVE, ReversalEvidence.CONFLICT)
_MAX_REVERSAL_AMOUNT = Decimal("999999999999.99")
_MAX_BIGINT = (2 ** 63) - 1
_CENT = Decimal("0.01")


def _reversal_amount(value) -> Decimal | None:
    """Return only values representable by the reversal/ledger money columns."""
    try:
        amount = Decimal(str(value))
        rounded = amount.quantize(_CENT)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if (not amount.is_finite() or amount <= 0 or amount > _MAX_REVERSAL_AMOUNT
            or rounded != amount):
        return None
    return rounded


def _approval_id(value) -> int | None:
    # Approval ids are serialized through JSON and must stay exact.  In
    # particular, bool is a subclass of int and int(1.2) silently truncates;
    # accepting either could bind a resolution to the wrong approval row.
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        parsed = int(value.strip())
    else:
        return None
    return parsed if 0 < parsed <= _MAX_BIGINT else None


def _reversal_provider_hash(inbound_reference: str) -> str:
    normalized = str(inbound_reference or "").strip().upper()
    return hashlib.sha256(f"wema\0{normalized}".encode()).hexdigest()


def _reversal_ledger_reference(inbound_reference: str) -> str:
    """A globally unique ledger key that always fits Transaction.reference."""
    readable = f"WEMA-CR-{str(inbound_reference or '').strip()}"
    if len(readable) <= 64:
        return readable
    digest = hashlib.sha256(str(inbound_reference or "").strip().encode()).hexdigest().upper()
    return f"WEMA-CR-H{digest[:47]}"


def _model_evidence_snapshot(evidence: ReversalEvidence) -> dict:
    observations = list(
        evidence.observations.order_by("amount").values_list("amount", flat=True)
    )
    payout_references = list(
        evidence.associated_payouts.order_by("reference").values_list(
            "reference", flat=True)
    )
    return _evidence_snapshot({
        "evidence_id": evidence.pk,
        "version": evidence.version,
        "state": evidence.state,
        "initial_reason": evidence.initial_reason,
        "reason": evidence.reason,
        "inbound_reference": evidence.provider_reference,
        "ledger_reference": evidence.ledger_reference,
        "received_amount": str(evidence.amount),
        "detected_at": evidence.first_seen.isoformat() if evidence.first_seen else "",
        "payout_reference": evidence.payout.reference if evidence.payout_id else "",
        "associated_payout_references": payout_references,
        "observed_amounts": [str(amount) for amount in observations],
    })


def _observe_reversal_amount(evidence: ReversalEvidence, amount: Decimal) -> bool:
    """Record a distinct provider amount; return True only for a new value."""
    observation, created = ReversalEvidenceObservation.objects.get_or_create(
        evidence=evidence,
        amount=amount,
    )
    if not created:
        ReversalEvidenceObservation.objects.filter(pk=observation.pk).update(
            sightings=F("sightings") + 1,
            last_seen=timezone.now(),
        )
    return created


def _mark_reversal_conflict(evidence: ReversalEvidence, reason: str) -> bool:
    """Reopen a case without erasing its immutable origin or resolution history."""
    if evidence.state == ReversalEvidence.CONFLICT and evidence.reason == reason:
        return False
    evidence.state = ReversalEvidence.CONFLICT
    evidence.reason = str(reason or "reversal_conflict")[:64]
    evidence.version += 1
    evidence.resolved_amount = None
    evidence.resolution_disposition = ""
    evidence.resolution_reason = ""
    evidence.resolution_approval_id = None
    evidence.resolved_by = None
    evidence.resolved_at = None
    evidence.save(update_fields=[
        "state", "reason", "version", "resolved_amount",
        "resolution_disposition", "resolution_reason",
        "resolution_approval_id", "resolved_by", "resolved_at", "last_seen",
    ])
    return True


@db_transaction.atomic
def _adopt_legacy_reversal_evidence(payout: Transaction) -> None:
    """Move a live pre-migration JSON hold into the indexed case ledger lazily."""
    payout = Transaction.objects.select_for_update().get(pk=payout.pk)
    if ReversalEvidence.objects.filter(
            Q(payout=payout) | Q(associated_payouts=payout)).exists():
        return
    marker = (payout.meta or {}).get("wema_reversal_quarantine") or {}
    for index, item in enumerate(_quarantine_evidence(marker)):
        amount = _reversal_amount(item.get("received_amount"))
        if amount is None:
            continue
        ledger_reference = str(item.get("ledger_reference") or "").strip()
        inbound_reference = str(item.get("inbound_reference") or "").strip()
        if not inbound_reference and ledger_reference.startswith("WEMA-CR-"):
            inbound_reference = ledger_reference[len("WEMA-CR-"):]
        if not inbound_reference:
            inbound_reference = f"legacy:{payout.reference}:{index}"
        provider_hash = _reversal_provider_hash(inbound_reference)
        ledger_row = (Transaction.objects.select_for_update().filter(
            reference=ledger_reference, user=payout.user,
        ).first() if ledger_reference else None)
        resolved = item.get("resolved") is True
        resolution = item.get("resolution") if isinstance(item.get("resolution"), dict) else {}
        approval_id = _approval_id(resolution.get("approval_id"))
        initial_reason = str(item.get("initial_reason") or item.get("reason") or
                             marker.get("reason") or "legacy_quarantine")[:64]
        ledger_owner = (ReversalEvidence.objects.select_for_update().filter(
            ledger_transaction=ledger_row,
        ).first() if ledger_row is not None else None)
        ledger_conflict = bool(
            ledger_owner is not None
            and ledger_owner.provider_reference_hash != provider_hash
        )
        created_state = (ReversalEvidence.CONFLICT if ledger_conflict else
                         ReversalEvidence.RESOLVED if resolved else
                         ReversalEvidence.ACTIVE)
        created_reason = ("ledger_reference_reused" if ledger_conflict
                          else initial_reason)
        evidence, created = ReversalEvidence.objects.get_or_create(
            provider=ReversalEvidence.WEMA,
            provider_reference_hash=provider_hash,
            defaults={
                "provider_reference": inbound_reference[:255],
                "ledger_reference": ledger_reference[:64],
                "user": payout.user,
                "payout": payout,
                "ledger_transaction": None if ledger_conflict else ledger_row,
                "amount": amount,
                "initial_reason": initial_reason,
                "reason": created_reason,
                "state": created_state,
                "resolved_amount": amount if created_state == ReversalEvidence.RESOLVED else None,
                "resolution_disposition": str(
                    resolution.get("disposition") or "legacy_resolved")[:48]
                    if created_state == ReversalEvidence.RESOLVED else "",
                "resolution_reason": (str(resolution.get("reason") or "")[:300]
                                      if created_state == ReversalEvidence.RESOLVED else ""),
                "resolution_approval_id": (approval_id
                                           if created_state == ReversalEvidence.RESOLVED
                                           else None),
                "resolved_at": (timezone.now()
                                if created_state == ReversalEvidence.RESOLVED else None),
            },
        )
        conflict_reason = ""
        if (evidence.user_id != payout.user_id
                or evidence.payout_id not in (None, payout.pk)):
            conflict_reason = "provider_reference_reused"
        elif not _same_money(evidence.amount, amount):
            conflict_reason = "evidence_amount_changed"
        elif ledger_conflict:
            conflict_reason = "ledger_reference_reused"
        if conflict_reason:
            evidence.state = ReversalEvidence.CONFLICT
            evidence.reason = conflict_reason
            evidence.version += 1
            evidence.resolved_amount = None
            evidence.resolution_disposition = ""
            evidence.resolution_reason = ""
            evidence.resolution_approval_id = None
            evidence.resolved_by = None
            evidence.resolved_at = None
            evidence.save(update_fields=[
                "state", "reason", "version", "resolved_amount",
                "resolution_disposition", "resolution_reason",
                "resolution_approval_id", "resolved_by", "resolved_at", "last_seen",
            ])
        elif not created:
            update_fields = []
            if evidence.payout_id is None:
                evidence.payout = payout
                update_fields.append("payout")
            if (evidence.ledger_transaction_id is None and ledger_row is not None
                    and not ReversalEvidence.objects.exclude(pk=evidence.pk).filter(
                        ledger_transaction=ledger_row).exists()):
                evidence.ledger_transaction = ledger_row
                evidence.ledger_reference = ledger_reference[:64]
                update_fields.extend(["ledger_transaction", "ledger_reference"])
            if update_fields:
                evidence.save(update_fields=[*update_fields, "last_seen"])
        if ledger_conflict and ledger_owner is not None:
            ledger_owner.state = ReversalEvidence.CONFLICT
            ledger_owner.reason = "ledger_reference_reused"
            ledger_owner.version += 1
            ledger_owner.resolved_amount = None
            ledger_owner.resolution_disposition = ""
            ledger_owner.resolution_reason = ""
            ledger_owner.resolution_approval_id = None
            ledger_owner.resolved_by = None
            ledger_owner.resolved_at = None
            ledger_owner.save(update_fields=[
                "state", "reason", "version", "resolved_amount",
                "resolution_disposition", "resolution_reason",
                "resolution_approval_id", "resolved_by", "resolved_at", "last_seen",
            ])
        evidence.associated_payouts.add(payout)
        _observe_reversal_amount(evidence, amount)
        if evidence.state == ReversalEvidence.RESOLVED and not ReversalEvidenceResolution.objects.filter(
                evidence=evidence).exists():
            ReversalEvidenceResolution.objects.create(
                evidence=evidence,
                payout=payout,
                disposition=evidence.resolution_disposition or "legacy_resolved",
                reason=evidence.resolution_reason,
                confirmed_amount=amount,
                approval_id=approval_id,
                payout_status_before=payout.transaction_status,
                payout_status_after=payout.transaction_status,
            )


def reversal_quarantine_evidence(payout: Transaction | None,
                                 evidence_reference: str = "") -> dict:
    """Select one unresolved evidence item for an operator resolution request.

    When multiple bank rows are held, callers must name one by its inbound or
    ledger reference; silently selecting the newest would make the approval UI
    apply a different amount than the operator intended.
    """
    wanted = str(evidence_reference or "").strip()
    if payout is not None:
        _adopt_legacy_reversal_evidence(payout)
        scope = Q(payout=payout) | Q(associated_payouts=payout)
        # An unmatched case can only be attached deliberately by naming it. Do
        # not silently offer the customer's sole unrelated case when an operator
        # opens a payout that has no evidence of its own.
        if wanted:
            scope |= Q(payout__isnull=True, user=payout.user)
        unresolved = list(
            ReversalEvidence.objects.select_related("payout")
            .filter(scope, state__in=_ACTIVE_REVERSAL_STATES)
            .distinct()
            .order_by("first_seen", "pk")
        )
    else:
        unresolved = list(
            ReversalEvidence.objects.select_related("payout")
            .filter(payout__isnull=True, state__in=_ACTIVE_REVERSAL_STATES)
            .order_by("first_seen", "pk")
        )
    if wanted:
        unresolved = [item for item in unresolved if wanted in {
            str(item.pk), item.ledger_reference, item.provider_reference,
        }]
    elif len(unresolved) > 1:
        raise ValueError("Multiple returned credits are awaiting review; choose an evidence reference")
    if len(unresolved) != 1:
        raise ValueError("Unresolved reversal evidence not found")
    return _model_evidence_snapshot(unresolved[0])


def _evidence_was_resolved(payout: Transaction, *, inbound_reference: str,
                           ledger_reference: str, received_amount: Decimal) -> bool:
    evidence = ReversalEvidence.objects.filter(
        provider=ReversalEvidence.WEMA,
        provider_reference_hash=_reversal_provider_hash(inbound_reference),
    ).filter(
        Q(payout=payout) | Q(associated_payouts=payout),
        state=ReversalEvidence.RESOLVED,
    ).distinct().first()
    if evidence is not None:
        return _same_money(evidence.resolved_amount or evidence.amount, received_amount)
    # A resolved marker created before this table existed is adopted on demand.
    _adopt_legacy_reversal_evidence(payout)
    return ReversalEvidence.objects.filter(
        provider=ReversalEvidence.WEMA,
        provider_reference_hash=_reversal_provider_hash(inbound_reference),
    ).filter(
        Q(payout=payout) | Q(associated_payouts=payout),
        state=ReversalEvidence.RESOLVED,
        resolved_amount=received_amount,
    ).distinct().exists()


def _upsert_reversal_evidence(*, user, payout: Transaction | None, reason: str,
                              inbound_reference: str, ledger_reference: str,
                              received_amount: Decimal,
                              ledger_transaction: Transaction | None = None,
                              force_conflict: bool = False) -> tuple[ReversalEvidence, bool]:
    """Claim one provider row and retain every conflicting amount immutably.

    The surrounding caller is atomic and holds the payout/wallet locks.  The
    provider-reference unique constraint is the final race backstop.
    """
    received_amount = _reversal_amount(received_amount)
    if received_amount is None:
        raise ValueError("Reversal evidence amount cannot be represented safely")
    provider_hash = _reversal_provider_hash(inbound_reference)
    evidence = (ReversalEvidence.objects.select_for_update()
                .filter(provider=ReversalEvidence.WEMA,
                        provider_reference_hash=provider_hash)
                .first())
    ledger_owner = (ReversalEvidence.objects.select_for_update().filter(
        ledger_transaction=ledger_transaction,
    ).first() if ledger_transaction is not None else None)
    ledger_conflict = bool(
        ledger_owner is not None
        and (evidence is None or ledger_owner.pk != evidence.pk)
    )
    if ledger_conflict:
        # One immutable ledger row cannot substantiate two different provider
        # events. Keep the readable ledger reference on both cases, but leave the
        # second OneToOne unset and hold both for provenance review.
        ledger_transaction = None
    changed = False
    if evidence is None:
        initial_reason = str(reason or "reversal_review")[:64]
        conflict_reason = (
            "ledger_reference_reused" if ledger_conflict else
            "provider_success_after_refund"
            if force_conflict and initial_reason == "provider_success_after_refund" else
            "provider_reference_reused" if force_conflict else
            initial_reason
        )
        try:
            # Savepoint is required: catching a uniqueness error directly in the
            # outer money transaction would leave that transaction unusable.
            with db_transaction.atomic():
                evidence = ReversalEvidence.objects.create(
                    provider=ReversalEvidence.WEMA,
                    provider_reference=str(inbound_reference or "")[:255],
                    provider_reference_hash=provider_hash,
                    ledger_reference=str(ledger_reference or "")[:64],
                    user=user,
                    payout=payout,
                    ledger_transaction=ledger_transaction,
                    amount=received_amount,
                    initial_reason=initial_reason,
                    reason=conflict_reason,
                    state=(ReversalEvidence.CONFLICT if force_conflict or ledger_conflict
                           else ReversalEvidence.ACTIVE),
                )
        except IntegrityError:
            evidence = (ReversalEvidence.objects.select_for_update()
                        .get(provider=ReversalEvidence.WEMA,
                             provider_reference_hash=provider_hash))
        else:
            if payout is not None:
                evidence.associated_payouts.add(payout)
            _observe_reversal_amount(evidence, received_amount)
            if ledger_conflict and ledger_owner is not None:
                _mark_reversal_conflict(ledger_owner, "ledger_reference_reused")
            return evidence, True

    if payout is not None:
        evidence.associated_payouts.add(payout)
    update_fields: set[str] = {"last_seen"}
    identity_conflict = evidence.user_id != user.pk
    if payout is not None:
        if evidence.payout_id is None and not identity_conflict:
            evidence.payout = payout
            update_fields.add("payout")
            changed = True
        elif evidence.payout_id not in (None, payout.pk):
            identity_conflict = True
    if ledger_transaction is not None:
        if evidence.ledger_transaction_id is None and not identity_conflict:
            evidence.ledger_transaction = ledger_transaction
            evidence.ledger_reference = ledger_transaction.reference
            update_fields.update({"ledger_transaction", "ledger_reference"})
            changed = True
        elif evidence.ledger_transaction_id not in (None, ledger_transaction.pk):
            identity_conflict = True

    new_amount = _observe_reversal_amount(evidence, received_amount)
    amount_conflict = not _same_money(evidence.amount, received_amount)
    if identity_conflict or amount_conflict or force_conflict or ledger_conflict:
        conflict_reason = (
            "provider_reference_reused" if identity_conflict else
            "ledger_reference_reused" if ledger_conflict else
            "provider_success_after_refund" if force_conflict else
            "resolved_evidence_changed" if evidence.state == ReversalEvidence.RESOLVED else
            "evidence_amount_changed"
        )
        if evidence.state != ReversalEvidence.CONFLICT or evidence.reason != conflict_reason:
            evidence.state = ReversalEvidence.CONFLICT
            evidence.reason = conflict_reason
            evidence.version += 1
            evidence.resolved_amount = None
            evidence.resolution_disposition = ""
            evidence.resolution_reason = ""
            evidence.resolution_approval_id = None
            evidence.resolved_by = None
            evidence.resolved_at = None
            update_fields.update({
                "state", "reason", "version", "resolved_amount",
                "resolution_disposition", "resolution_reason",
                "resolution_approval_id", "resolved_by", "resolved_at",
            })
            changed = True
        elif new_amount:
            # A distinct observation is material even when the case was already
            # conflicted; pending approvals must bind to the new evidence set.
            evidence.version += 1
            update_fields.add("version")
            changed = True
    elif evidence.state == ReversalEvidence.ACTIVE:
        # Preserve the first review reason on harmless repeat polling.  Relabeling
        # partial evidence as "existing quarantine" would invalidate approvals and
        # page on every sweep without adding information.
        pass
    evidence.save(update_fields=sorted(update_fields))
    if ledger_conflict and ledger_owner is not None:
        _mark_reversal_conflict(ledger_owner, "ledger_reference_reused")
    return evidence, changed


def _sync_reversal_quarantine_summary(payout: Transaction,
                                      latest: ReversalEvidence | None = None,
                                      *, resolution: dict | None = None) -> dict:
    """Keep only a bounded compatibility/status summary on the payout row."""
    active_qs = ReversalEvidence.objects.filter(
        Q(payout=payout) | Q(associated_payouts=payout),
        state__in=_ACTIVE_REVERSAL_STATES,
    ).distinct()
    active_count = active_qs.count()
    latest = latest or active_qs.order_by("-last_seen", "-pk").first()
    # A globally reused provider reference may be canonically attached to the
    # first payout while this payout is a second claimant. The explicit case still
    # makes this payout unsafe to settle; do not write an inactive summary merely
    # because the FK can point at only one payout.
    if latest is not None and latest.state in _ACTIVE_REVERSAL_STATES and not active_count:
        active_count = 1
    if latest is None:
        latest = ReversalEvidence.objects.filter(
            Q(payout=payout) | Q(associated_payouts=payout)
        ).distinct().order_by("-last_seen", "-pk").first()
    prior = (payout.meta or {}).get("wema_reversal_quarantine") or {}
    marker = {
        "active": bool(active_count),
        "active_count": active_count,
        "payout_amount": str(payout.amount),
    }
    if latest is not None:
        marker.update({
            "evidence_id": latest.pk,
            "evidence_version": latest.version,
            "state": latest.state,
            "initial_reason": latest.initial_reason,
            "reason": latest.reason,
            "inbound_reference": latest.provider_reference,
            "ledger_reference": latest.ledger_reference,
            "received_amount": str(latest.amount),
            "detected_at": latest.first_seen.isoformat() if latest.first_seen else "",
            "last_seen_at": latest.last_seen.isoformat() if latest.last_seen else "",
        })
    if isinstance(prior, dict) and prior.get("failed_refund_correction_applied"):
        marker["failed_refund_correction_applied"] = True
    if resolution:
        marker["resolved_at"] = resolution.get("resolved_at", "")
        marker["resolution"] = resolution
    elif isinstance(prior, dict) and isinstance(prior.get("resolution"), dict):
        marker["resolution"] = prior["resolution"]
        marker["resolved_at"] = prior.get("resolved_at", "")
    meta = dict(payout.meta or {})
    meta["wema_reversal_quarantine"] = marker
    payout.meta = meta
    payout.save(update_fields=["meta"])
    return marker


def _resolve_reversal_evidence_automatically(evidence: ReversalEvidence, *,
                                             payout: Transaction,
                                             amount: Decimal,
                                             status_before: str = "") -> None:
    """Close an exact bank return while retaining an append-only audit result."""
    before = status_before or payout.transaction_status
    now = timezone.now()
    evidence.state = ReversalEvidence.RESOLVED
    evidence.version += 1
    evidence.resolved_amount = amount
    evidence.resolution_disposition = "automatic_full_reversal"
    evidence.resolution_reason = "Exact reference-bound bank return"
    evidence.resolution_approval_id = None
    evidence.resolved_by = None
    evidence.resolved_at = now
    evidence.save(update_fields=[
        "state", "version", "resolved_amount", "resolution_disposition",
        "resolution_reason", "resolution_approval_id", "resolved_by",
        "resolved_at", "last_seen",
    ])
    if not ReversalEvidenceResolution.objects.filter(
            evidence=evidence,
            disposition="automatic_full_reversal",
            confirmed_amount=amount).exists():
        ReversalEvidenceResolution.objects.create(
            evidence=evidence,
            payout=payout,
            disposition="automatic_full_reversal",
            reason="Exact reference-bound bank return",
            confirmed_amount=amount,
            movement_amount=amount,
            movement_direction=Transaction.IN,
            payout_status_before=before,
            payout_status_after=Transaction.FAILED,
        )


def _hold_provider_success_after_refund_locked(payout: Transaction) -> ReversalEvidence:
    """Persist a provider-success/refund race without guessing which side is true.

    ``settle_or_refund`` already owns the payout row lock. The wallet remains in
    its refunded state and the payout remains FAILED until maker/checker review.
    """
    evidence = (ReversalEvidence.objects.select_for_update()
                .filter(payout=payout)
                .order_by("-last_seen", "-pk").first())
    if evidence is not None:
        inbound_reference = evidence.provider_reference
        ledger_reference = evidence.ledger_reference
        amount = evidence.resolved_amount or evidence.amount
        ledger_row = evidence.ledger_transaction
    else:
        inbound_reference = f"provider-success:{payout.reference}"
        ledger_reference = ""
        amount = payout.amount
        ledger_row = None
    evidence, _ = _upsert_reversal_evidence(
        user=payout.user,
        payout=payout,
        reason="provider_success_after_refund",
        inbound_reference=inbound_reference,
        ledger_reference=ledger_reference,
        received_amount=amount,
        ledger_transaction=ledger_row,
        force_conflict=True,
    )
    _sync_reversal_quarantine_summary(payout, evidence)
    return evidence


@db_transaction.atomic
def _apply_matched_reversal(wallet: Wallet, *, inbound_reference: str,
                            received_amount: Decimal,
                            payout_reference: str,
                            narration_only: bool = False) -> dict:
    """Apply one reference-bound bank-history reversal under durable locks.

    A FAILED inbound evidence row claims ``WEMA-CR-<provider ref>`` without
    crediting the wallet.  That gives the reversal path the same durable
    idempotency key as ordinary funding and, crucially, coordinates a rolling
    deploy: an older process can neither credit the row after this refund nor
    race a refund after it already credited the row.
    """
    payout = (Transaction.objects.select_for_update()
              .filter(user=wallet.user, reference=payout_reference,
                      direction=Transaction.OUT)
              .first())
    if payout is None or not is_bank_payout(payout):
        return {"outcome": "missing", "ledger_reference": ""}

    # Funding credits lock the wallet before writing their ledger row.  Use the
    # same lock here, after the payout-row lock used by every payout transition,
    # so the existence check and evidence claim are atomic against old/new code.
    locked_wallet = Wallet.objects.select_for_update().get(pk=wallet.pk)
    _adopt_legacy_reversal_evidence(payout)
    ledger_ref = _reversal_ledger_reference(inbound_reference)
    existing = Transaction.objects.select_for_update().filter(reference=ledger_ref).first()
    if existing is not None:
        if _evidence_was_resolved(
                payout, inbound_reference=inbound_reference,
                ledger_reference=ledger_ref, received_amount=received_amount):
            # Bank history is polled repeatedly.  A checked evidence row is a
            # permanent idempotency tombstone, not an orphan to quarantine anew.
            return {"outcome": "resolved_duplicate", "ledger_reference": ledger_ref,
                    "payout": payout}
        evidence = (existing.meta or {}).get("wema_reversal_evidence") or {}
        if (existing.transaction_status == Transaction.FAILED
                and isinstance(evidence, dict)
                and evidence.get("payout_reference") == payout.reference
                and existing.user_id == payout.user_id):
            active_case = ReversalEvidence.objects.filter(
                provider=ReversalEvidence.WEMA,
                provider_reference_hash=_reversal_provider_hash(inbound_reference),
                state__in=_ACTIVE_REVERSAL_STATES,
            ).first()
            already_reversed = bool((payout.meta or {}).get("wema_reversal"))
            reason = (
                active_case.reason if active_case is not None else
                "payout_already_reversed" if already_reversed else
                "orphaned_evidence"
            )
            case, changed = _upsert_reversal_evidence(
                user=payout.user,
                payout=payout,
                reason=reason,
                inbound_reference=inbound_reference,
                ledger_reference=ledger_ref,
                received_amount=received_amount,
                ledger_transaction=existing,
            )
            # Adopt an exact automatic reversal written by the immediately prior
            # release: payout metadata proves the balance/status transition and
            # the FAILED evidence row proves this provider event was claimed.
            reversal = (payout.meta or {}).get("wema_reversal") or {}
            if (already_reversed
                    and _same_money(received_amount, payout.amount)
                    and str(reversal.get("inbound_reference") or "")
                        == str(inbound_reference)):
                _resolve_reversal_evidence_automatically(
                    case, payout=payout, amount=received_amount)
                _sync_reversal_quarantine_summary(payout, case)
                return {"outcome": "resolved_duplicate", "ledger_reference": ledger_ref,
                        "payout": payout}
            marker = _sync_reversal_quarantine_summary(payout, case)
            return {"outcome": "quarantined", "reason": case.reason,
                    "ledger_reference": ledger_ref, "payout": payout,
                    "quarantine": marker, "quarantine_changed": changed}
        case, changed = _upsert_reversal_evidence(
            user=payout.user,
            payout=payout,
            reason="already_credited",
            inbound_reference=inbound_reference,
            ledger_reference=ledger_ref,
            received_amount=received_amount,
            ledger_transaction=existing if existing.user_id == payout.user_id else None,
            force_conflict=existing.user_id != payout.user_id,
        )
        marker = _sync_reversal_quarantine_summary(payout, case)
        return {"outcome": "quarantined", "reason": case.reason,
                "ledger_reference": ledger_ref, "payout": payout,
                "quarantine": marker, "quarantine_changed": changed}

    mismatch = received_amount != payout.amount
    active_hold = _active_reversal_quarantine(payout)
    # The reference was found only in text the SENDER wrote (narration, remarks).
    # Anyone the customer paid can quote a payout reference (it is on every
    # receipt) while sending the same amount back by hand. For a payout already
    # delivered, applying that as the bank's reversal marked the transfer failed
    # and refunded a fee the bank kept. Hold it for an operator instead.
    sender_text_only = narration_only and payout.transaction_status == Transaction.SUCCESS
    evidence_meta = {
        "channel": "reserved_account",
        INTERNAL_EVIDENCE_META_KEY: True,
        "suppress_transaction_alert": True,
        "wema_reversal_evidence": {
            "payout_reference": payout.reference,
            "inbound_reference": str(inbound_reference)[:255],
            "inbound_reference_hash": _reversal_provider_hash(inbound_reference),
            "received_amount": str(received_amount),
            "payout_amount": str(payout.amount),
            "matched": True,
            "created_at": timezone.now().isoformat(),
        },
    }
    # This FAILED row records/claims the provider event but is deliberately not a
    # wallet credit.  It prevents a mixed-version funding sweep from later
    # interpreting the same bank-history row as fresh money.
    evidence_row = Transaction.objects.create(
        user=payout.user,
        service="Payout reversal evidence",
        amount=received_amount,
        direction=Transaction.IN,
        transaction_status=Transaction.FAILED,
        reference=ledger_ref,
        meta=evidence_meta,
    )

    already_fully_reversed = bool((payout.meta or {}).get("wema_reversal"))
    reason = ("payout_already_reversed" if already_fully_reversed else
              "partial_amount" if mismatch else
              "existing_quarantine" if active_hold else
              "narration_reference_on_delivered_payout" if sender_text_only else
              "payout_already_reversed" if payout.transaction_status == Transaction.FAILED else
              "exact_return")
    case, changed = _upsert_reversal_evidence(
        user=payout.user,
        payout=payout,
        reason=reason,
        inbound_reference=inbound_reference,
        ledger_reference=ledger_ref,
        received_amount=received_amount,
        ledger_transaction=evidence_row,
    )

    if (mismatch or active_hold or sender_text_only
            or payout.transaction_status == Transaction.FAILED):
        marker = _sync_reversal_quarantine_summary(payout, case)
        return {"outcome": "quarantined", "reason": case.reason,
                "ledger_reference": ledger_ref, "payout": payout,
                "quarantine": marker, "quarantine_changed": changed}

    original_status = payout.transaction_status
    locked_wallet.balance += payout.amount
    locked_wallet.save(update_fields=["balance", "updated"])
    meta = dict(payout.meta or {})
    meta.pop("reconcile", None)
    meta["wema_reversal"] = {
        "inbound_reference": inbound_reference,
        "ledger_reference": ledger_ref,
        "amount": str(received_amount),
        "applied_at": timezone.now().isoformat(),
    }
    payout.meta = meta
    payout.transaction_status = Transaction.FAILED
    payout.save(update_fields=["transaction_status", "meta"])
    _resolve_reversal_evidence_automatically(
        case, payout=payout, amount=received_amount,
        status_before=original_status)
    _sync_reversal_quarantine_summary(payout, case)
    _follow_transfer_fee(payout)
    return {"outcome": "reversed", "ledger_reference": ledger_ref,
            "payout": payout}


@db_transaction.atomic
def _record_unmatched_reversal(wallet: Wallet, *, inbound_reference: str,
                               received_amount: Decimal,
                               purchase_reference: str = "") -> tuple[ReversalEvidence, bool]:
    """Claim an unmatched payout-shaped credit without moving customer money.

    ``purchase_reference`` names the bill/VAS purchase this credit is believed to
    return, kept on the evidence row so an operator sees what it was held against.
    """
    locked_wallet = Wallet.objects.select_for_update().get(pk=wallet.pk)
    ledger_ref = _reversal_ledger_reference(inbound_reference)
    ledger_row = (Transaction.objects.select_for_update()
                  .filter(reference=ledger_ref).first())
    if ledger_row is None:
        try:
            with db_transaction.atomic():
                ledger_row = Transaction.objects.create(
                    user=locked_wallet.user,
                    service="Payout reversal evidence",
                    amount=received_amount,
                    direction=Transaction.IN,
                    transaction_status=Transaction.FAILED,
                    reference=ledger_ref,
                    meta={
                        "channel": "reserved_account",
                        INTERNAL_EVIDENCE_META_KEY: True,
                        "suppress_transaction_alert": True,
                        "wema_reversal_evidence": {
                            "payout_reference": "",
                            "inbound_reference": str(inbound_reference)[:255],
                            "inbound_reference_hash": _reversal_provider_hash(inbound_reference),
                            "received_amount": str(received_amount),
                            "matched": False,
                            "created_at": timezone.now().isoformat(),
                            **({"purchase_reference": str(purchase_reference)[:64]}
                               if purchase_reference else {}),
                        },
                    },
                )
        except IntegrityError:
            # Another account/sweep claimed the globally unique provider row.
            # Re-read it and let the evidence case become an ownership conflict.
            ledger_row = (Transaction.objects.select_for_update()
                          .get(reference=ledger_ref))
    same_owner = ledger_row.user_id == locked_wallet.user_id
    reason = ("already_credited_unmatched"
              if same_owner and ledger_row.transaction_status == Transaction.SUCCESS
              else "unmatched_reversal")
    return _upsert_reversal_evidence(
        user=locked_wallet.user,
        payout=None,
        reason=reason,
        inbound_reference=inbound_reference,
        ledger_reference=ledger_ref,
        received_amount=received_amount,
        ledger_transaction=ledger_row if same_owner else None,
        force_conflict=not same_owner,
    )


SETTLEMENT_TOKEN_RE = re.compile(r"\bZSET[0-9A-Z]{8}\b")


def _match_settlement_funding(wallet, norm) -> bool:
    """True when this credit is Zitch backing a balance the ledger already holds.

    Matches only a PENDING SettlementFunding for this wallet and account whose
    token appears in the narration. The exact amount must match: a token with a
    different amount is held (not credited, not matched) and paged, because
    crediting it would double-pay and ignoring it would lose the difference.
    A replayed row whose reference is already matched is accounted for.
    """
    from utility.alerts import alert
    from .models import SettlementFunding

    if SettlementFunding.objects.filter(provider_reference=norm["reference"],
                                        status=SettlementFunding.MATCHED).exists():
        return True
    tokens = SETTLEMENT_TOKEN_RE.findall(str(norm.get("narration") or "").upper())
    if not tokens:
        return False
    with db_transaction.atomic():
        row = (SettlementFunding.objects.select_for_update()
               .filter(wallet=wallet, account_number=wallet.account_number,
                       token__in=tokens, status=SettlementFunding.PENDING).first())
        if row is None:
            return False
        if row.amount != norm["amount_naira"]:
            alert("Settlement transfer amount does not match its token; held for review",
                  level="error", wallet_id=wallet.pk, token=row.token,
                  expected=str(row.amount), received=str(norm["amount_naira"]))
            return True
        row.status = SettlementFunding.MATCHED
        row.provider_reference = norm["reference"]
        row.matched_at = timezone.now()
        row.save(update_fields=["status", "provider_reference", "matched_at"])
    log.info("wema_settlement_funding_matched wallet=%s token=%s", wallet.pk, row.token)
    return True


def apply_wema_credit(wallet, tx: dict, self_refs: list[str] | None = None) -> Transaction | None:
    """Credit `wallet` for one inbound Wema transaction-history row, exactly once.

    Skips non-credit / zero rows. Idempotent on Wema's per-transaction referenceId,
    stored under a ``WEMA-CR-`` prefix so the ledger key can NEVER collide with a
    payout (``ZTRF…``), funding (``ZPAY…``/``ZFND…``) or internal-transfer reference
    in the shared, globally-unique ``Transaction.reference`` namespace — a collision
    would otherwise make settle_reserved_funding treat a real deposit as 'already
    credited' and silently drop it. Returns the credit row if applied, else None.

    A credit row that references one of the user's OWN outbound payouts is a
    payout REVERSAL (the money bounced back into the sender's NUBAN), not a
    deposit. It is routed through ``reverse_transfer`` — which refunds at most
    once, ever, across this sweep and the payout-status poller — instead of being
    credited as funding. Without this, a bounced payout was counted twice: once
    here and once when the payout poller reversed the FAILED transfer.
    ``self_refs`` lets the sweep pass the user's payout references once per
    wallet; when omitted they are looked up.
    """
    from utility import wema

    # Retired account receipts cannot enter through the Partnership statement rail.
    from wallet.partnership import retired_funding_destination, retired_wallet_marker
    if (retired_funding_destination(wallet.account_number)
            or retired_wallet_marker(wallet.bank_name, wallet.account_reference)):
        return None
    norm = wema.normalize_transaction(tx)
    if not norm["is_credit"] or not norm["reference"]:
        return None
    if not norm["settled"]:
        # Incomplete Default rows have no posted-bank-record proof; Pending,
        # Failed and unknown statuses likewise cannot release customer funds.
        # Record only evidence-presence flags so an operator can distinguish a
        # bank status issue from a missing reference/balance without logging PII.
        if norm["status"] == "default":
            log.warning(
                "wema_credit_default_missing_evidence ref=%s tran_id=%s rrn_matches=%s "
                "posted_balance=%s account=%s",
                norm["reference"], bool(str(tx.get("tranId") or "").strip()),
                str(tx.get("rrn") or "").strip() == norm["reference"],
                wema._naira(tx.get("balance")) is not None,
                _masked_account(wallet.account_number),
            )
        log.info("wema_credit_unsettled ref=%s status=%s account=%s",
                 norm["reference"], norm["status"], _masked_account(wallet.account_number))
        return None
    if norm["amount_naira"] is None:
        # A credit row we can't price (unparseable amount) — never silently lose it.
        log.warning("wema_credit_unparseable_amount ref=%s raw_amount=%r account=%s",
                    norm["reference"], tx.get("amount"),
                    _masked_account(wallet.account_number))
        return None
    if norm["amount_naira"] <= Decimal("0"):
        return None
    if _match_settlement_funding(wallet, norm):
        return None

    refs = self_payout_references(wallet.user) if self_refs is None else self_refs
    matched = (_reversal_reference(tx, refs)
               or _historical_reversal_reference(wallet.user, tx))
    if matched and _is_returned_transfer_fee(wallet.user, matched, norm["amount_naira"]):
        # Claimed for an operator, but not against the transfer: a hold there would
        # keep the customer's own refund back until two operators cleared it. A
        # refunded transfer gives its fee back too, so nothing more is due then.
        case, changed = _record_unmatched_reversal(
            wallet,
            inbound_reference=norm["reference"],
            received_amount=norm["amount_naira"],
            purchase_reference=matched,
        )
        if changed:
            from utility.alerts import alert

            alert("wema_credit_transfer_fee_return_held: the bank gave back a transfer's fee; "
                  "dismiss it if the transfer was refunded (its fee went back with it), "
                  "credit it if the transfer was delivered", level="error",
                  reference=norm["reference"], payout=matched,
                  account=_masked_account(wallet.account_number),
                  amount=str(norm["amount_naira"]), evidence_id=case.pk)
        return None
    if matched:
        # Matching on the reference alone says "this row RELATES to that payout".
        # It does not say the payout came back whole, and reverse_transfer refunds
        # the payout's amount, not the amount that actually landed — so a related
        # row of a DIFFERENT size is refunded at the wrong value and its real money
        # is dropped at the same time. A beneficiary sending part of a transfer back
        # by hand, quoting the original reference in the narration, is enough to
        # trigger it: a partial return of a N1,000 payout credits the customer the
        # full N1,000 AND loses the deposit, leaving the bank and the ledger apart
        # by the difference with nothing to reconcile from. Anything but an exact
        # match is quarantined the same way an unmatched reversal is, below.
        structured = _without_sender_text(tx)
        in_bank_fields = bool(_reversal_reference(structured, [matched])
                              or _historical_reversal_reference(wallet.user, structured))
        result = _apply_matched_reversal(
            wallet, inbound_reference=norm["reference"],
            received_amount=norm["amount_naira"], payout_reference=matched,
            narration_only=not in_bank_fields)
        if (result.get("outcome") == "missing"
                or (result.get("outcome") == "quarantined"
                    and result.get("quarantine_changed"))):
            from utility.alerts import alert

            payout = result.get("payout")
            alert(
                "wema_credit_reversal_quarantined: a reference-bound returned credit "
                "could not be applied automatically; no balance or payout status was "
                "changed - reconcile by provenance",
                level="error", reference=norm["reference"], payout=matched,
                account=_masked_account(wallet.account_number),
                reason=result.get("reason") or result.get("outcome"),
                received=str(norm["amount_naira"]),
                payout_amount=str(getattr(payout, "amount", "unknown")),
            )
        log.warning(
            "wema_credit_payout_reversal ref=%s payout=%s outcome=%s account=%s",
            norm["reference"], matched, result.get("outcome"),
            _masked_account(wallet.account_number),
        )
        return None

    purchase = _own_bank_debit_purchase_reference(wallet.user, tx)
    if purchase:
        # The bank returning a bill or VAS debit. The purchase settles its own
        # refund exactly once (settle_or_refund / the reconcile requery), so this
        # row is claimed as evidence and held for an operator, never credited.
        case, changed = _record_unmatched_reversal(
            wallet,
            inbound_reference=norm["reference"],
            received_amount=norm["amount_naira"],
            purchase_reference=purchase,
        )
        _claim_referenced_purchase_return(wallet.user, purchase,
                                          inbound_reference=norm["reference"],
                                          amount=norm["amount_naira"])
        if changed:
            from utility.alerts import alert

            alert("wema_credit_purchase_return_held: a credit quoting this customer's own "
                  "bill or VAS purchase was held, not credited; the purchase refunds itself "
                  "once - reconcile by provenance", level="error",
                  reference=norm["reference"], purchase=purchase,
                  account=_masked_account(wallet.account_number),
                  amount=str(norm["amount_naira"]), evidence_id=case.pk)
        log.error(
            "wema_credit_purchase_return_held ref=%s purchase=%s account=%s amount=%s",
            norm["reference"], purchase, _masked_account(wallet.account_number),
            norm["amount_naira"],
        )
        return None

    ledger_ref = _reversal_ledger_reference(norm["reference"])
    if _looks_like_unmatched_reversal(tx):
        # Claim the row in the durable ledger and case queue.  Re-polls increment
        # observation sightings but do not create another row or another alert.
        case, changed = _record_unmatched_reversal(
            wallet,
            inbound_reference=norm["reference"],
            received_amount=norm["amount_naira"],
        )
        if changed:
            from utility.alerts import alert

            alert("wema_credit_unmatched_reversal_quarantined: a payout-shaped credit could "
                  "not be matched to any of this customer's own payout references — money is "
                  "held in the operator review queue", level="error",
                  reference=norm["reference"],
                  account=_masked_account(wallet.account_number),
                  amount=str(norm["amount_naira"]), evidence_id=case.pk)
        log.error(
            "wema_credit_unmatched_reversal_quarantined ref=%s account=%s amount=%s",
            norm["reference"], _masked_account(wallet.account_number), norm["amount_naira"],
        )
        return None
    if Transaction.objects.filter(reference=ledger_ref).exists():
        # Ordinary idempotent re-poll.  Reversal-shaped rows are handled above so
        # a historical SUCCESS credit cannot hide a newly discovered review case.
        return None
    held = _hold_unreferenced_purchase_return(
        wallet, inbound_reference=norm["reference"], amount=norm["amount_naira"])
    if held:
        # The bank returning a failed transfer or bill/VAS debit without quoting it.
        # Both the notification callback and the statement sweep arrive here, so
        # neither can pay the ledger's own refund a second time.
        purchase, case, changed = held
        if changed:
            from utility.alerts import alert

            alert("wema_credit_purchase_return_held: a credit matching the amount of this "
                  "customer's failed transfer, bill or VAS purchase was held, not credited; "
                  "that refunds itself once - reconcile by provenance and credit it "
                  "if it is a genuine deposit", level="error",
                  reference=norm["reference"], purchase=purchase, basis="amount",
                  account=_masked_account(wallet.account_number),
                  amount=str(norm["amount_naira"]), evidence_id=case.pk)
        log.error(
            "wema_credit_purchase_return_held_by_amount ref=%s purchase=%s account=%s amount=%s",
            norm["reference"], purchase, _masked_account(wallet.account_number),
            norm["amount_naira"],
        )
        return None
    return settle_reserved_funding(
        ledger_ref, norm["amount_naira"], wallet.user, expected_account=wallet.account_number,
        statement=statement_note(tx))


def statement_note(tx: dict) -> dict:
    """What a bank statement row says about a deposit, for its receipt.

    Wema's statement has no structured payer fields: who paid appears only in
    the bank's own `title` and `narration` text, and the rail in `type`. They
    are kept on the credit row, whitespace-collapsed and bounded, so the
    receipt can name the payer. Display text only: nothing keys or matches on
    it, and it is never logged.
    """
    note = {}
    for key in ("title", "narration", "type", "sender"):
        value = " ".join(str((tx or {}).get(key) or "").split())[:140]
        if value:
            note[key] = value
    return note


def pending_bank_payouts(cutoff):
    """PENDING outbound bank-transfer payouts due for settlement reconciliation.

    Wema exposes NO payout webhook, so a Wema transfer returned PENDING/PROCESSING
    would otherwise sit debited forever. Include all durable bank-payout metadata
    shapes, not only the newest ``meta.bank`` field, so old WhatsApp/app rows do
    not get stuck showing Processing.
    """
    return Transaction.objects.filter(
        BANK_PAYOUT_META_FILTER,
        transaction_status=Transaction.PENDING,
        direction=Transaction.OUT,
        created__lte=cutoff,
    )


def quarantined_bank_payouts():
    """Outbound payouts on a durable manual-review hold, in every status.

    A partial return can quarantine a PENDING payout, while an inbound row that
    older code already credited can quarantine one that is already SUCCESS or
    FAILED.  Restricting the operator reminder to ``pending_bank_payouts`` would
    make those terminal-status holds disappear from the review signal.
    """
    return Transaction.objects.filter(
        direction=Transaction.OUT,
    ).filter(
        Q(meta__wema_reversal_quarantine__active=True)
        | Q(reversal_evidence__state__in=_ACTIVE_REVERSAL_STATES)
        | Q(reversal_evidence_associations__state__in=_ACTIVE_REVERSAL_STATES)
    ).distinct().order_by("created")


def unmatched_reversal_evidence():
    """Durable unmatched returned-credit cases still awaiting operations."""
    return ReversalEvidence.objects.filter(
        payout__isnull=True,
        state__in=_ACTIVE_REVERSAL_STATES,
    ).select_related("user", "ledger_transaction").order_by("first_seen", "pk")


REVERSAL_RESOLUTION_DISPOSITIONS = {
    "credit_as_deposit",
    "retain_existing_as_deposit",
    "correct_duplicate_credit",
    "dismiss_duplicate_evidence",
    "confirm_provider_success",
    "confirm_partial_return",
    "confirm_existing_credit",
    "confirm_full_reversal",
}


@db_transaction.atomic
def resolve_reversal_quarantine(reference: str, *, disposition: str, reason: str,
                                evidence_snapshot: dict, actor, approval_id: int,
                                confirmed_amount=None) -> dict:
    """Resolve one indexed reversal case under immutable maker/checker evidence."""
    disposition = str(disposition or "").strip()
    reason = str(reason or "").strip()
    if disposition not in REVERSAL_RESOLUTION_DISPOSITIONS:
        raise ValueError("Invalid reversal-resolution disposition")
    if len(reason) < 12:
        raise ValueError("Resolution reason must be at least 12 characters")
    parsed_approval_id = _approval_id(approval_id)
    if parsed_approval_id is None:
        raise ValueError("A valid approval id is required")
    approval_id = parsed_approval_id
    if not isinstance(evidence_snapshot, dict):
        raise ValueError("The approved evidence snapshot is missing")
    evidence_id = _approval_id(evidence_snapshot.get("evidence_id"))
    if evidence_id is None:
        raise ValueError("The approved evidence snapshot is missing its case id")

    reference = str(reference or "").strip()
    hint = (ReversalEvidence.objects.filter(pk=evidence_id)
            .values("user_id", "payout_id").first())
    if hint is None:
        raise ValueError("This reversal evidence is no longer awaiting review")

    attach_dispositions = {
        "confirm_provider_success", "confirm_partial_return",
        "confirm_existing_credit", "confirm_full_reversal",
    }
    associated_ids = set(Transaction.objects.filter(
        reversal_evidence_associations__pk=evidence_id,
        user_id=hint["user_id"], direction=Transaction.OUT,
    ).values_list("pk", flat=True))
    if hint["payout_id"]:
        associated_ids.add(hint["payout_id"])

    selected_id = None
    if reference:
        selected_id = (Transaction.objects.filter(
            reference=reference, user_id=hint["user_id"], direction=Transaction.OUT,
        ).values_list("pk", flat=True).first())
        if selected_id is None:
            raise ValueError("Quarantined bank payout not found")
        if selected_id not in associated_ids:
            if associated_ids or disposition not in attach_dispositions:
                raise ValueError("The approved payout no longer matches this evidence")
            associated_ids.add(selected_id)
    elif hint["payout_id"]:
        selected_id = hint["payout_id"]
    elif len(associated_ids) == 1:
        selected_id = next(iter(associated_ids))

    # Lock every implicated payout in a stable order before the wallet/evidence.
    # This keeps two reviewers selecting different associations from deadlocking
    # or each applying the same provider event to a different payout.
    locked_payouts = list(
        Transaction.objects.select_for_update()
        .filter(pk__in=associated_ids).order_by("pk")
    )
    payout_by_id = {row.pk: row for row in locked_payouts}
    payout = payout_by_id.get(selected_id)
    if selected_id is not None and (payout is None or not is_bank_payout(payout)):
        raise ValueError("Quarantined bank payout not found")

    # Match the payout/reversal paths' lock order: payout -> wallet -> evidence.
    # The previous evidence -> payout -> wallet order could deadlock an automatic
    # bank sweep holding the payout/wallet while this resolver held the case.
    locked_wallet = Wallet.objects.select_for_update().get(user_id=hint["user_id"])
    evidence = (ReversalEvidence.objects.select_for_update()
                .filter(pk=evidence_id).first())
    if (evidence is None or evidence.state not in _ACTIVE_REVERSAL_STATES
            or evidence.user_id != hint["user_id"]):
        raise ValueError("This reversal evidence is no longer awaiting review")
    if _model_evidence_snapshot(evidence) != _evidence_snapshot(evidence_snapshot):
        raise ValueError(
            "Reversal evidence changed after this request was submitted; "
            "review the current evidence and create a new approval."
        )
    current_associated_ids = set(evidence.associated_payouts.filter(
        user_id=evidence.user_id, direction=Transaction.OUT,
    ).values_list("pk", flat=True))
    if evidence.payout_id:
        current_associated_ids.add(evidence.payout_id)
    if payout is not None and current_associated_ids and payout.pk not in current_associated_ids:
        raise ValueError(
            "Reversal evidence changed after this request was submitted; "
            "review the current evidence and create a new approval."
        )
    if evidence.payout_id is None and payout is not None:
        if disposition not in attach_dispositions:
            raise ValueError(
                "Do not attach this unmatched evidence to a payout for the chosen treatment"
            )
        evidence.payout = payout
        evidence.associated_payouts.add(payout)
        evidence.version += 1

    observed_amounts = set(evidence.observations.values_list("amount", flat=True))
    if evidence.state == ReversalEvidence.CONFLICT:
        received = _reversal_amount(confirmed_amount)
        if received is None:
            raise ValueError(
                "Conflicting evidence requires an explicitly confirmed observed amount"
            )
        if received not in observed_amounts:
            raise ValueError("Confirmed amount must match one of the observed bank amounts")
    else:
        received = evidence.amount
        if confirmed_amount not in (None, "") and not _same_money(confirmed_amount, received):
            raise ValueError("Confirmed amount does not match the reviewed evidence")

    ledger_reference = evidence.ledger_reference
    evidence_row = None
    if evidence.ledger_transaction_id:
        evidence_row = (Transaction.objects.select_for_update()
                        .filter(pk=evidence.ledger_transaction_id,
                                user=evidence.user, direction=Transaction.IN).first())
    elif ledger_reference:
        evidence_row = (Transaction.objects.select_for_update()
                        .filter(reference=ledger_reference, user=evidence.user,
                                direction=Transaction.IN).first())
    existing_credit = (evidence_row if evidence_row is not None
                       and evidence_row.transaction_status == Transaction.SUCCESS
                       else None)
    if evidence.reason.startswith("already_credited"):
        if existing_credit is None or not _same_money(existing_credit.amount, evidence.amount):
            raise ValueError(
                "The durable credited transaction no longer matches the approved evidence"
            )
    elif evidence_row is not None:
        evidence_meta = (evidence_row.meta or {}).get("wema_reversal_evidence")
        if (evidence_row.transaction_status != Transaction.FAILED
                or evidence_row.service != "Payout reversal evidence"
                or not _same_money(evidence_row.amount, evidence.amount)
                or not isinstance(evidence_meta, dict)
                or str(evidence_meta.get("inbound_reference_hash")
                       or _reversal_provider_hash(
                           evidence_meta.get("inbound_reference") or ""))
                    != evidence.provider_reference_hash):
            raise ValueError(
                "The durable reversal evidence no longer matches the approved evidence"
            )
    elif evidence.reason != "provider_success_after_refund":
        raise ValueError("The durable reversal evidence transaction is missing")

    resolution_digest = hashlib.sha256(
        f"{evidence.pk}|{approval_id}|{disposition}".encode()
    ).hexdigest().upper()
    resolution_reference = f"ZREV{resolution_digest[:40]}"
    if ReversalEvidenceResolution.objects.filter(approval_id=approval_id).exists():
        raise ValueError("This reversal approval has already been applied")

    movement = Decimal("0")
    movement_direction = ""
    movement_txn = None
    original_status = payout.transaction_status if payout else ""
    meta = dict(payout.meta or {}) if payout else {}
    prior_resolutions = ReversalEvidenceResolution.objects.none()
    other_unresolved = False
    prior_return_total = Decimal("0")
    fully_returned = False
    failed_refund_corrected = False
    if payout is not None:
        prior_resolutions = ReversalEvidenceResolution.objects.filter(
            Q(payout=payout)
            | Q(payout__isnull=True, evidence__payout=payout),
        ).distinct()
        fully_returned = bool(meta.get("wema_reversal")) or prior_resolutions.filter(
            disposition__in=("confirm_full_reversal", "automatic_full_reversal"),
        ).exists()
        prior_return_total = prior_resolutions.filter(
            disposition__in=("confirm_partial_return", "confirm_existing_credit"),
        ).aggregate(total=Sum("confirmed_amount"))["total"] or Decimal("0")
        other_unresolved = ReversalEvidence.objects.filter(
            Q(payout=payout) | Q(associated_payouts=payout),
            state__in=_ACTIVE_REVERSAL_STATES,
        ).exclude(pk=evidence.pk).exists()
        marker = meta.get("wema_reversal_quarantine") or {}
        failed_refund_corrected = (
            isinstance(marker, dict)
            and marker.get("failed_refund_correction_applied") is True
        ) or prior_resolutions.filter(
            disposition__in=("confirm_partial_return", "confirm_existing_credit"),
            movement_direction=Transaction.OUT,
        ).exists()

    def _record_adjustment(amount: Decimal, direction: str, service: str) -> None:
        nonlocal movement, movement_direction, movement_txn
        if amount <= 0:
            return
        if direction == Transaction.OUT:
            if locked_wallet.balance < amount:
                raise InsufficientFunds(
                    "The wallet no longer contains enough funds to apply this "
                    "reversal correction; keep the hold active and escalate recovery."
                )
            locked_wallet.balance -= amount
        else:
            locked_wallet.balance += amount
        locked_wallet.save(update_fields=["balance", "updated"])
        movement_txn = Transaction.objects.create(
            user=evidence.user,
            service=service,
            amount=amount,
            direction=direction,
            transaction_status=Transaction.SUCCESS,
            reference=resolution_reference,
            meta={
                "channel": "admin",
                "internal_movement": True,
                "reversal_resolution": True,
                "payout_reference": payout.reference if payout else "",
                "evidence_id": evidence.pk,
                "evidence_reference": ledger_reference,
                "disposition": disposition,
                "approval_id": approval_id,
            },
        )
        movement = amount
        movement_direction = direction

    payout_required = {
        "confirm_provider_success", "confirm_partial_return",
        "confirm_existing_credit", "confirm_full_reversal",
    }
    if disposition in payout_required and payout is None:
        raise ValueError("Attach this unmatched evidence to its payout before confirming a return")

    if disposition == "credit_as_deposit":
        if existing_credit is not None:
            raise ValueError("The returned credit is already present in the ledger")
        _record_adjustment(received, Transaction.IN,
                           "Bank credit released from reversal review")
    elif disposition == "retain_existing_as_deposit":
        if existing_credit is None or not _same_money(existing_credit.amount, received):
            raise ValueError("No matching successful ledger credit is recorded")
    elif disposition == "correct_duplicate_credit":
        if existing_credit is None or not _same_money(existing_credit.amount, received):
            raise ValueError("No matching successful ledger credit is recorded")
        _record_adjustment(received, Transaction.OUT,
                           "Duplicate returned-credit correction")
    elif disposition == "dismiss_duplicate_evidence":
        if existing_credit is not None:
            raise ValueError(
                "A successful ledger credit cannot be dismissed without an accounting correction"
            )
    elif disposition == "confirm_provider_success":
        if evidence.reason != "provider_success_after_refund":
            raise ValueError("This evidence is not a provider-success/refund conflict")
        if payout.transaction_status != Transaction.FAILED:
            raise ValueError("The payout refund is no longer present")
        # The fee was released with the refund; settle_transfer_fee takes it
        # again once the payout is SUCCESS, so the funds must cover both.
        from wallet.transfer_fees import fee_reference
        released_fee = (Transaction.objects.filter(
            reference=fee_reference(payout.reference), user_id=payout.user_id,
            direction=Transaction.OUT, transaction_status=Transaction.FAILED,
        ).values_list("amount", flat=True).first() or Decimal("0"))
        if locked_wallet.balance < payout.amount + released_fee:
            raise InsufficientFunds(
                "The refunded funds are no longer available; keep the hold active "
                "and escalate customer recovery."
            )
        # Do not add a second OUT ledger row: changing the original payout from
        # FAILED back to SUCCESS makes that original debit count again. The direct
        # wallet correction mirrors the status transition exactly once.
        locked_wallet.balance -= payout.amount
        locked_wallet.save(update_fields=["balance", "updated"])
        payout.transaction_status = Transaction.SUCCESS
        movement = payout.amount
        movement_direction = Transaction.OUT
        historical_return = meta.pop("wema_reversal", None)
        if historical_return:
            meta["wema_reversal_reviewed"] = {
                "evidence_id": evidence.pk,
                "reviewed_at": timezone.now().isoformat(),
            }
        meta.pop("reconcile", None)
    elif disposition == "confirm_partial_return":
        if fully_returned:
            raise ValueError(
                "This payout was already fully returned; classify the later row separately"
            )
        if received >= payout.amount:
            raise ValueError("Partial-return resolution requires less than the payout amount")
        if prior_return_total + received > payout.amount:
            raise ValueError(
                "Confirmed payout returns would exceed the original payout; "
                "classify any excess as a separate deposit."
            )
        if existing_credit is not None:
            raise ValueError("Use confirm_existing_credit for an already-credited return")
        if payout.transaction_status == Transaction.FAILED:
            if failed_refund_corrected:
                _record_adjustment(received, Transaction.IN,
                                   "Additional payout partial return")
            else:
                _record_adjustment(payout.amount - received, Transaction.OUT,
                                   "Payout partial-return correction")
                marker = meta.get("wema_reversal_quarantine") or {}
                marker = dict(marker) if isinstance(marker, dict) else {}
                marker["failed_refund_correction_applied"] = True
                meta["wema_reversal_quarantine"] = marker
        else:
            _record_adjustment(received, Transaction.IN, "Payout partial return")
            payout.transaction_status = Transaction.SUCCESS
            meta.pop("reconcile", None)
    elif disposition == "confirm_existing_credit":
        if fully_returned:
            raise ValueError(
                "This payout was already fully returned; the later credit needs a separate treatment"
            )
        if (existing_credit is None
                or not evidence.reason.startswith("already_credited")
                or not _same_money(existing_credit.amount, received)):
            raise ValueError("No matching successful ledger credit is recorded")
        if prior_return_total + received > payout.amount:
            raise ValueError(
                "Confirmed payout returns would exceed the original payout; "
                "classify any excess as a separate deposit."
            )
        if payout.transaction_status == Transaction.FAILED:
            if not failed_refund_corrected:
                _record_adjustment(payout.amount, Transaction.OUT,
                                   "Duplicate payout-refund correction")
                marker = meta.get("wema_reversal_quarantine") or {}
                marker = dict(marker) if isinstance(marker, dict) else {}
                marker["failed_refund_correction_applied"] = True
                meta["wema_reversal_quarantine"] = marker
        else:
            payout.transaction_status = Transaction.SUCCESS
            meta.pop("reconcile", None)
    elif disposition == "confirm_full_reversal":
        if fully_returned:
            raise ValueError(
                "This payout was already fully returned; use duplicate-evidence classification"
            )
        if received != payout.amount:
            raise ValueError("Full-reversal resolution requires the exact payout amount")
        if existing_credit is not None:
            raise ValueError("Use confirm_existing_credit for an already-credited return")
        if other_unresolved or prior_return_total:
            raise ValueError(
                "Resolve the payout's other returned-credit evidence before a full reversal"
            )
        if payout.transaction_status != Transaction.FAILED:
            locked_wallet.balance += payout.amount
            locked_wallet.save(update_fields=["balance", "updated"])
            payout.transaction_status = Transaction.FAILED
            movement = payout.amount
            movement_direction = Transaction.IN
        meta["wema_reversal"] = {
            "inbound_reference": evidence.provider_reference,
            "ledger_reference": ledger_reference,
            "amount": str(received),
            "applied_at": timezone.now().isoformat(),
            "approval_id": approval_id,
        }
        meta.pop("reconcile", None)

    actor_label = (getattr(actor, "email", "") or getattr(actor, "username", "")
                   or str(getattr(actor, "pk", actor)))
    resolved_time = timezone.now()
    resolution = {
        "disposition": disposition,
        "reason": reason[:300],
        "actor": actor_label,
        "approval_id": approval_id,
        "reference": movement_txn.reference if movement_txn else "",
        "movement": str(movement),
        "direction": movement_direction,
        "original_status": original_status,
        "final_status": payout.transaction_status if payout else "",
        "selected_payout": payout.reference if payout else "",
        "resolved_at": resolved_time.isoformat(),
    }
    ReversalEvidenceResolution.objects.create(
        evidence=evidence,
        payout=payout,
        disposition=disposition,
        reason=reason[:300],
        confirmed_amount=received,
        actor=actor,
        approval_id=approval_id,
        movement_transaction=movement_txn,
        movement_amount=movement if movement else None,
        movement_direction=movement_direction,
        payout_status_before=original_status,
        payout_status_after=payout.transaction_status if payout else "",
    )
    evidence.state = ReversalEvidence.RESOLVED
    evidence.version += 1
    evidence.resolved_amount = received
    evidence.resolution_disposition = disposition
    evidence.resolution_reason = reason[:300]
    evidence.resolution_approval_id = approval_id
    evidence.resolved_by = actor
    evidence.resolved_at = resolved_time
    evidence.save(update_fields=[
        "payout", "state", "version", "resolved_amount",
        "resolution_disposition", "resolution_reason", "resolution_approval_id",
        "resolved_by", "resolved_at", "last_seen",
    ])

    active = False
    if payout is not None:
        payout.meta = meta
        payout.save(update_fields=["transaction_status", "meta"])
    # Resolve compatibility holds for every same-wallet payout implicated by this
    # one provider event. Only the explicitly selected payout's balance/status was
    # changed; the others are released as alternate associations, not movements.
    for linked_payout in locked_payouts:
        if payout is not None and linked_payout.pk == payout.pk:
            linked_payout = payout
        marker = _sync_reversal_quarantine_summary(
            linked_payout, resolution=resolution)
        if payout is not None and linked_payout.pk == payout.pk:
            active = marker["active"]
    if payout is not None:
        # After the hold is synced: a still-active hold keeps the fee as it is.
        _follow_transfer_fee(payout)
    return {
        "reference": payout.reference if payout else evidence.provider_reference,
        "evidence_id": evidence.pk,
        "disposition": disposition,
        "status": payout.transaction_status if payout else "resolved",
        "movement": str(movement),
        "direction": movement_direction,
        "resolution_reference": movement_txn.reference if movement_txn else "",
        "resolved_at": resolved_time.isoformat(),
        "quarantine_active": active,
    }


def transfer(sender, recipient, amount, note: str = "", idempotency_key: str = "",
             channel: str = "") -> tuple[Transaction, Transaction | None]:
    """Send to an owned partner-bank account; credit it only from bank evidence.

    Live customer balances are held in individual NUBANs. Moving two local
    balances alone would leave the recipient with no bank cash to spend, so the
    live path uses the same durable payout as an ordinary bank transfer. The
    recipient's authenticated deposit callback/history posts the inbound row.
    Local wallet transfers are restricted to the existing fake-money policy.
    """
    from utility import wema
    from utility.providers import mock_disabled_in_prod, payout_resolve_account
    from transfers.models import Bank
    from transfers.services import PayoutError, execute_payout

    try:
        assert_customer_spending_available(sender)
    except LimitExceeded as exc:
        raise PayoutError("rail_unavailable", str(exc)) from exc
    if not wema.wema_live():
        if mock_disabled_in_prod():
            raise PayoutError(
                "rail_unavailable", "Transfers are temporarily unavailable. No money was taken.")
        return _local_transfer(sender, recipient, amount, note=note,
                               idempotency_key=idempotency_key, channel=channel)

    # Re-read mutable identity/account state, rather than a reverse relation
    # cached before a callback finished account setup in this request.
    from django.contrib.auth import get_user_model

    recipient = get_user_model().objects.get(pk=recipient.pk)
    recipient_wallet = Wallet.objects.filter(user_id=recipient.pk).first()
    source = Wallet.objects.filter(user_id=sender.pk).first()
    if source is None or not re.fullmatch(r"\d{10}", source.account_number or "") or is_demo_account(source):
        raise PayoutError(
            "source_missing", "Finish your account setup before sending money. No money was taken.")
    if (not recipient.is_active or not recipient.tier1_identity_verified
            or not recipient.phone_verified
            or recipient_wallet is None
            or not re.fullmatch(r"\d{10}", recipient_wallet.account_number or "")
            or is_demo_account(recipient_wallet)):
        raise PayoutError(
            "recipient_unavailable", "This recipient's Zitch account is not ready to receive this transfer. No money was taken.")
    bank = Bank.objects.filter(code="wema", active=True).exclude(bank_code="").first()
    if bank is None:
        raise PayoutError(
            "rail_unavailable", "Transfers are temporarily unavailable. No money was taken.")
    resolved = payout_resolve_account(recipient_wallet.account_number, bank.bank_code)
    resolved_name = str(resolved.get("name") or "").strip()
    if (not resolved.get("success") or resolved.get("mock")
            or str(resolved.get("bank_code") or bank.bank_code).strip() != bank.bank_code.strip()
            or wema.holder_name_mismatch(recipient.get_full_name(), resolved_name)):
        raise PayoutError(
            "recipient_unavailable", "We could not confirm this recipient's account with our partner bank. No money was taken.")
    # Account setup may have changed while name enquiry was in flight. Never
    # send to an account that is no longer attached to the confirmed recipient.
    if not Wallet.objects.filter(
            pk=recipient_wallet.pk, user_id=recipient.pk,
            account_number=recipient_wallet.account_number,
            user__is_active=True,
            user__phone_verified=True).filter(
                Q(user__bvn_verified=True) | Q(user__nin_verified=True)).exists():
        raise PayoutError(
            "recipient_unavailable", "This recipient's account changed. Review it again before sending. No money was taken.")
    outgoing = execute_payout(
        sender, Decimal(str(amount)), recipient_wallet.account_number, bank,
        resolved_name, note=note, idempotency_key=idempotency_key, channel=channel,
    )
    return outgoing, None


@db_transaction.atomic
def _local_transfer(sender, recipient, amount, note: str = "", idempotency_key: str = "",
                    channel: str = "") -> tuple[Transaction, Transaction]:
    """Move simulated funds between two Zitch wallets atomically.

    Both wallet rows are locked (in a stable order to avoid deadlocks) so the
    debit and credit either both happen or neither does. Raises InsufficientFunds
    if the sender can't cover the amount. With an `idempotency_key`, a duplicate
    send (same sender + key) raises DuplicateTransaction with nothing moved.
    Returns (debit_txn, credit_txn).
    """
    amount = Decimal(str(amount))

    # Make sure both wallet rows exist before we lock them. A recipient only gets
    # a wallet when they first authenticate, so a transfer to a user who exists
    # but has never signed in (admin-created/seeded account) would otherwise miss
    # from the locked read below and raise KeyError -> 500 with nothing moved.
    get_or_create_wallet(sender)
    get_or_create_wallet(recipient)

    # Lock both wallets in a deterministic order (by user id) to prevent
    # deadlocks when two users transfer to each other simultaneously.
    first, second = sorted([sender.id, recipient.id])
    wallets = {
        w.user_id: w
        for w in (Wallet.objects.select_for_update()
                  .filter(user_id__in=[first, second])
                  .order_by("user_id"))
    }
    sw = wallets[sender.id]
    rw = wallets[recipient.id]

    if sw.balance < amount:
        raise InsufficientFunds("Insufficient wallet balance")

    # `debit()` enforces these under its wallet lock. Internal P2P transfers
    # mutate both wallets directly, so they need the same check here or two
    # concurrent sends can both pass the view-level daily/velocity pre-check.
    from common.http import spend_limit_error
    recipient_name = (recipient.get_full_name() or recipient.phone or "Zitch user").strip()
    service = f"Transfer to {recipient_name}"
    breach = spend_limit_error(sender, amount, service)
    if breach:
        raise LimitExceeded(breach)

    ref = make_reference("ZTRF")
    sw.balance -= amount
    rw.balance += amount
    sw.save(update_fields=["balance", "updated"])
    rw.save(update_fields=["balance", "updated"])

    sender_name = (sender.get_full_name() or sender.phone or "Zitch user").strip()
    narration = " ".join(str(note or "").split())[:60] or f"Transfer to {recipient_name}"

    try:
        with db_transaction.atomic():  # savepoint: contain the unique violation
            debit_txn = Transaction.objects.create(
                user=sender, service=service, amount=amount,
                direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
                reference=ref, meta=with_idempotency_fingerprint(
                    {"to": recipient.phone, "recipient_name": recipient_name,
                     "note": narration, "narration": narration,
                     "channel": channel}, idempotency_key),
                idempotency_key=idempotency_key,
            )
            credit_txn = Transaction.objects.create(
                user=recipient, service=f"Transfer from {sender_name}", amount=amount,
                direction=Transaction.IN, transaction_status=Transaction.SUCCESS,
                reference=f"{ref}-C", meta={"from": sender.phone, "counterparty": sender_name,
                                            "note": narration, "narration": narration,
                                            "channel": channel},
            )
    except IntegrityError:
        if idempotency_key:
            raise DuplicateTransaction(idempotency_key)
        raise
    return debit_txn, credit_txn



# ---------------------------------------------------------------------------
# Wema account provisioning — shared by the OTP flow and the bank's
# Account Creation callback, so the two can never drift apart.
# ---------------------------------------------------------------------------
def provision_wema_account(user, *, account_number: str, account_name: str = "",
                           bank_name: str = "", source: str = "otp") -> tuple:
    """Attach a Wema NUBAN to ``user``'s wallet. Returns ``(wallet, outcome)``.

    outcome is one of:
      "provisioned" — newly attached
      "already"     — this wallet already had this exact NUBAN (idempotent replay)
      "conflict:owned"    — the NUBAN belongs to a DIFFERENT wallet
      "conflict:replaced" — this wallet already has a different NUBAN

    Both conflicts are refusals: silently overwriting a funding account would
    strand money already sent to the old NUBAN, and stealing one from another
    wallet would misdirect deposits. The caller decides how to surface them.

    ``account_reference`` is what makes the reconcile poller sweep the wallet for
    deposits (wema_provisioned_wallets), so it is always written together with the
    number — a NUBAN without it is invisible to reconciliation.
    """
    number = (account_number or "").strip()
    from wallet.partnership import retired_funding_destination
    if retired_funding_destination(number):
        return None, "conflict:retired"
    if not number:
        return None, "conflict:blank"
    with db_transaction.atomic():
        wallet = Wallet.objects.select_for_update().get(pk=get_or_create_wallet(user).pk)
        if wallet.account_number:
            return wallet, "already" if wallet.account_number == number else "conflict:replaced"
        if Wallet.objects.filter(account_number=number).exclude(pk=wallet.pk).exists():
            return wallet, "conflict:owned"
        wallet.account_number = number
        # Never persist a blank holder name — a funding account with no name can't be
        # safely paid into. Prefer the bank's name, else the registered legal name.
        wallet.account_name = ((account_name or "").strip()
                               or (user.get_full_name() or "").strip())
        wallet.bank_name = (bank_name or "").strip() or "Wema Bank"
        wallet.account_reference = wema_account_reference(user)
        try:
            wallet.save(update_fields=["account_number", "account_name", "bank_name",
                                       "account_reference", "updated"])
        except IntegrityError:
            log.warning("wema_account_persist_conflict user=%s account=%s source=%s",
                        user.id, number, source)
            return wallet, "conflict:owned"
        # A new bank-issued account begins recovery at this wallet's creation;
        # pre-existing/imported attachments must retain an opening review flag.
        from .models import BankHistoryCheckpoint

        checkpoint, _ = BankHistoryCheckpoint.objects.get_or_create(
            wallet=wallet, account_number=number,
            # "otp_recovery" is the same brand-new account as "otp", read back by
            # the reconcile job after the bank accepted the SMS code (2 Dec 2026).
            defaults={"opening_review_required":
                      wallet.balance > 0 or source not in {"otp", "otp_recovery", "callback"}},
        )
        # A newly issued number does not convert earlier test credits into cash.
        if wallet.balance > 0 and not checkpoint.opening_review_required:
            checkpoint.opening_review_required = True
            checkpoint.save(update_fields=["opening_review_required"])
    log.info("wema_account_provisioned user=%s account=%s source=%s", user.id, number, source)
    if wallet.balance > 0:
        # Keep any pre-existing amount on hold until its source is verified.
        from utility.alerts import alert

        alert("Customer opened a Wema account carrying a balance no bank holds yet",
              level="error", user_id=user.id, amount=str(wallet.balance),
              next_step="Verify pre-existing test credits and bank evidence before approving the opening balance.")
    # A customer given a new account number usually pays into it at once.
    from wallet.deposit_sync import expect_deposit
    expect_deposit(wallet=wallet, minutes=30)
    return wallet, "provisioned"


def sync_bank_tier(wallet) -> int:
    """Read the partner bank's tier for this NUBAN and store it. Returns the tier
    (0 when unknown/unreadable, which asserts no bank cap).

    The bank runs its own tier ladder with its own inflow/spend/balance caps, and it
    enforces them on the account regardless of our KYC tier — so knowing the real
    value is what lets us refuse a transfer the gateway would refuse anyway, with a
    useful message instead of a failed payout.
    """
    from utility import wema as wema_provider
    if not wallet.account_number:
        return 0
    res = wema_provider.get_kyc_status(wallet.account_number)
    if not isinstance(res, dict) or res.get("success") is not True or res.get("mock"):
        return wallet.bank_tier or 0
    from wallet.address_verification import bank_tier_number, refresh_address_verification

    tier = bank_tier_number(res.get("tier"))
    if tier and tier != wallet.bank_tier:
        wallet.bank_tier = tier
        wallet.save(update_fields=["bank_tier", "updated"])
        log.info("wema_bank_tier_synced wallet=%s account=%s tier=%s",
                 wallet.pk, wallet.account_number, tier)
    if wallet.user.address_verification_pending:
        refresh_address_verification(wallet.user, wallet=wallet, result=res)
    return tier or (wallet.bank_tier or 0)


def bank_spent_today(user) -> Decimal:
    """Total already sent OUT of the NUBAN today, against the bank's daily cap.

    Counts payouts and partner-bank VAS purchases: both debit the customer's
    NUBAN. Retired provider purchases and internal evidence do not consume that
    bank limit. Each original outbound ledger row is counted once; inbound bank
    history used to confirm it cannot add a second spend.

    PENDING rows count: a payout in flight can still settle, and excluding it would
    let a burst of concurrent transfers each see an empty day. FAILED rows do not —
    those are already refunded.

    The day boundary is local (Africa/Lagos), matching the bank's own.
    """
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = Transaction.objects.filter(
        user=user, direction=Transaction.OUT, currency="NGN", created__gte=start,
        transaction_status__in=(Transaction.PENDING, Transaction.SUCCESS),
    ).only("amount", "meta", "service")
    funding = set(BillFundingBinding.objects.filter(transaction__in=rows).values_list(
        "transaction_id", flat=True))
    def debits_bank(row):
        if row.pk in funding:
            return True
        meta = row.meta if isinstance(row.meta, dict) else {}
        if meta.get("internal_evidence") or meta.get("internal_movement"):
            return False
        partner_vas = (is_vas_purchase(row)
                       and (meta.get("vas_rail") == "wema"
                            or (meta.get("provider_purchase") is True
                                and not meta.get("vas_rail"))))
        return is_bank_payout(row) or partner_vas

    return sum((r.amount for r in rows if debits_bank(r)), Decimal("0"))


def assert_customer_spending_available(user) -> None:
    """Deny new spends while preserving historical settlement/refund paths."""
    from utility.providers import partnership_new_business_allowed, PARTNERSHIP_ARCHIVED_MESSAGE
    from wallet.partnership import REVIEW_MESSAGE, partnership_allowed, partnership_account_number

    wallet = Wallet.objects.get(user=user)
    if (not partnership_allowed(user)
            or (wallet.account_number and not partnership_account_number(wallet.account_number))):
        raise LimitExceeded(REVIEW_MESSAGE)
    if not user.is_active or not partnership_new_business_allowed(user):
        raise LimitExceeded(PARTNERSHIP_ARCHIVED_MESSAGE)
    if unbacked_balance_held(wallet):
        raise LimitExceeded(UNBACKED_REVIEW_MESSAGE)


def biller_transaction_type(service) -> str:
    """Map a stored utility service label to its Wema status request type."""
    match = re.match(r"^(airtime|data|cable|electricity|remita|betting|exam)\b",
                     str(service or "").strip(), re.I)
    if match is None:
        return ""
    kind = match.group(1).lower()
    return kind if kind in {"airtime", "data", "remita"} else "bill"


def is_biller_service(service) -> bool:
    """Only retained utility products; never cards, transfers or savings."""
    return bool(biller_transaction_type(service))


def _biller_funding_context(user, amount=Decimal("0"), *, wallet=None, rail=None):
    """Reserve new bills only against the customer's own Partnership account."""
    from utility.providers import biller_enabled, partnership_new_business_allowed
    from utility import vtpass, wema
    from wallet.partnership import REVIEW_MESSAGE, partnership_allowed, partnership_account_number

    rail = rail or ("vtpass" if vtpass.selected() else "wema")
    enabled = vtpass.ready() if rail == "vtpass" else biller_enabled()
    if not user.is_active or not enabled:
        raise LimitExceeded("Bill payments are temporarily unavailable.")
    if not partnership_allowed(user):
        raise LimitExceeded(REVIEW_MESSAGE)
    if not partnership_new_business_allowed(user):
        raise LimitExceeded("Bill payments are temporarily unavailable.")
    wallet = wallet or Wallet.objects.get(user=user)
    source = wallet.account_number
    if rail == "vtpass" and vtpass.mode() == "sandbox":
        if source and not is_demo_account(wallet):
            raise LimitExceeded("Use a sandbox wallet for VTpass sandbox payments.")
    if unbacked_balance_held(wallet):
        raise LimitExceeded(UNBACKED_REVIEW_MESSAGE)
    if partnership_account_number(source):
        return source, ""
    # A retained retired number can never become a simulation funding source.
    if source:
        raise LimitExceeded(REVIEW_MESSAGE)
    if ((settings.DEBUG or getattr(settings, "TESTING", False))
            and not wema.wema_live()):
        return None
    raise LimitExceeded("Your Partnership bank account is required for bill payments.")


def biller_spending_available(user) -> bool:
    try:
        _biller_funding_context(user)
    except (LimitExceeded, Wallet.DoesNotExist):
        return False
    return True


@db_transaction.atomic
def biller_source_for_transaction(reference, *, amount, source_account="") -> str:
    """Authorize only a canonical pending bill reservation, never mutable meta."""
    try:
        amount = Decimal(str(amount))
        if not amount.is_finite() or amount <= 0:
            raise ValueError
    except (InvalidOperation, TypeError, ValueError):
        raise LimitExceeded("Invalid bill amount.") from None
    binding = BillFundingBinding.objects.select_related("transaction__user").filter(
        transaction__reference=reference).first()
    if binding is None:
        raise LimitExceeded("A verified bill funding reservation is required.")
    txn = binding.transaction
    wallet = Wallet.objects.select_for_update().get(user_id=txn.user_id)
    txn.refresh_from_db(fields=["transaction_status"])
    if (txn.transaction_status != Transaction.PENDING or txn.direction != Transaction.OUT
            or txn.currency != "NGN" or not is_biller_service(txn.service)
            or txn.amount != amount or BillFundingRefund.objects.filter(binding=binding).exists()
            or (source_account and source_account != binding.source_account)):
        raise LimitExceeded("Bill funding does not match this payment.")
    current = _biller_funding_context(txn.user, wallet=wallet, rail=(txn.meta or {}).get("vas_rail") or "wema")
    if (current is None or current[0] != binding.source_account
            or current[1] != binding.approval_reference):
        raise LimitExceeded("Bill funding configuration changed; retry after review.")
    return binding.source_account


def bank_spend_error(user, amount, *, biller=False) -> str | None:
    """The partner bank's own DAILY ceiling on outbound spend, or None.

    Checked in ADDITION to our KYC-tier limit, never instead of it: the two ladders
    are independent and the customer is bound by whichever is tighter. A provisioned
    account whose tier has not synced yet is treated as Tier 1 (the conservative bank
    default), rather than silently allowing a transfer the bank is likely to reject.

    The cap is CUMULATIVE — ALAT publishes it as "Daily Max Spend", not a per-transfer
    limit. Comparing only the single amount would let N transfers each under the cap
    sum past it, and the gateway would refuse whichever one crossed: the debit-then-
    reverse this check exists to prevent. So today's spend counts toward it.
    """
    from utility import wema as wema_provider
    try:
        if biller:
            _biller_funding_context(user, amount)
        else:
            assert_customer_spending_available(user)
    except LimitExceeded as exc:
        return str(exc)
    wallet = Wallet.objects.filter(user=user).only("bank_tier", "account_number").first()
    if wallet is None or not wallet.account_number:
        return None
    if wema_provider.wema_live():
        from .models import BankHistoryCheckpoint

        checkpoint, _ = BankHistoryCheckpoint.objects.get_or_create(
            wallet=wallet, account_number=wallet.account_number)
        if checkpoint.opening_review_required:
            return (
                "Your bank account balance needs review before you can spend. "
                "Please contact Zitch Support. Incoming transfers and refunds "
                "can still reach your account.")
    bank_tier = wallet.bank_tier or 1
    cap = wema_provider.bank_tier_limit(bank_tier, "daily_spend")
    if cap is None:
        return None
    amount = Decimal(str(amount))
    remaining = cap - bank_spent_today(user)
    if amount > remaining:
        if bank_tier == 2:
            return DAILY_LIMIT_MESSAGE
        if remaining <= 0:
            return (f"You've reached your bank account's daily limit of ₦{cap:,.0f}. "
                    + bank_cap_hint(user, bank_tier))
        return (f"This would pass your bank account's daily limit of ₦{cap:,.0f} — "
                f"₦{remaining:,.0f} left today. " + bank_cap_hint(user, bank_tier))
    return None


def bank_cap_hint(user, bank_tier: int) -> str:
    """How the bank's daily cap goes up for this customer, in one line.

    20 Dec 2026: every refusal said "Complete the next verification step", which
    pointed a Tier 2 customer at an address they had already given at sign-up
    (and at a Tier 3 that could not be started). It now says where they stand.
    """
    from accounts.views import saved_address_parts, tier3_claim_state

    if user.tier < 2:
        return "Upgrade to Tier 2 to raise it."
    if bank_tier < 2:
        return "Your bank is still moving your account to Tier 2; the limit rises when it's done."
    state3 = tier3_claim_state(user)
    if state3 == "processing":
        from wallet.wema_callbacks import TIER3_BANK_OK

        if user.tier3_review == TIER3_BANK_OK:
            return ("Your bank reports your address is verified; the Tier 3 account "
                    "upgrade is awaiting bank confirmation.")
        return "Your bank is checking your address for Tier 3; the limit goes up once it's done."
    if state3 == "ready":
        return "Your bank has verified your address: upgrade to Tier 3 to lift it."
    if saved_address_parts(user.address):
        return ("Upgrade to Tier 3 to lift it. It uses the address you gave at sign-up, "
                "so there's nothing to fill in.")
    return "Add your home address for Tier 3 to lift it."
