"""Balances in wallets without a bank account.

For operational reporting, positive wallet balances with a missing number
or a marked demo account are test funds. The original ledger and settlement
controls remain intact. Only verified evidence can justify an adjustment.

Each balance is split by the ledger credits that built it:

  simulated      simulation-deploy deposits (``WEMA-CR-SIM-``): fake money;
                 ``purge_simulation_data --confirm`` reverses them.
  retired        deposits to a retired provider, held as ``UnsettledFunding``;
                 ``archive_retired_balances`` isolates them.
  manual         operator manual credits.
  local_transfer wallet-to-wallet moves made while the bank rail was mocked.
  product        loan, savings, airtime-to-cash or fee-refund credits.
  other          anything else (reviewed by hand).

Output carries user ids and amounts only.
"""
from decimal import Decimal

from django.db.models import Count, Q, Sum

from .models import Transaction, UnsettledFunding, Wallet

SIM_CREDIT_PREFIX = "WEMA-CR-SIM-"
SIM_REVERSAL_PREFIX = "SIMREV-"

_PRODUCT_SERVICES = ("Loan disbursed", "Fixed Save matured", "Airtime → Cash", "Transfer fee refund")


def _origin(row, retired_ids) -> str:
    service = str(row.service or "")
    reference = str(row.reference or "")
    if reference.startswith(SIM_CREDIT_PREFIX):
        return "simulated"
    if row.pk in retired_ids:
        return "retired"
    if service.startswith("Manual credit"):
        return "manual"
    if service.startswith("Transfer from") and reference.startswith("ZTRF"):
        return "local_transfer"
    if service.startswith(_PRODUCT_SERVICES):
        return "product"
    return "other"


def _retired_credit_ids(user_id) -> set:
    ids = set()
    for evidence in UnsettledFunding.objects.filter(user_id=user_id).values_list("evidence", flat=True):
        for row in (evidence or {}).get("credits", []) if isinstance(evidence, dict) else []:
            if isinstance(row, dict) and row.get("transaction_id"):
                ids.add(row["transaction_id"])
    return ids


def next_step(origins: dict) -> str:
    """The reviewed command that resolves this wallet."""
    if origins.get("other", 0) > 0 or ("simulated" in origins and len(origins) > 1):
        return ("unverified origin: review ledger and bank evidence before any funding or "
                "write-off. Do not assume a test balance or customer money.")
    real = {k: v for k, v in origins.items() if k != "simulated" and v > 0}
    if not real:
        return "Simulation credits. Review the purge_simulation_data dry run before any action."
    if set(real) == {"retired"}:
        return "retired provider: python manage.py archive_retired_balances (see docs/retired-balance-archive.md)"
    return ("Check for customer funds before any write-off. Only consider "
            "prepare_settlement_funding if bank evidence confirms a genuine liability.")


def unbacked_wallets(*, user_id=None) -> list[dict]:
    """Every wallet holding money with no partner-bank account behind it.

    The balance is attributed to its most recent credits first (money spent is
    the oldest money), so ``origins`` sums to the balance.
    """
    wallets = Wallet.objects.filter(balance__gt=0).filter(
        Q(account_number="") | Q(account_number__isnull=True)).order_by("user_id")
    if user_id is not None:
        wallets = wallets.filter(user_id=user_id)
    out = []
    for wallet in wallets:
        retired_ids = _retired_credit_ids(wallet.user_id)
        reversed_refs = set(Transaction.objects.filter(
            user_id=wallet.user_id, reference__startswith=SIM_REVERSAL_PREFIX,
        ).values_list("reference", flat=True))
        credits = (Transaction.objects.filter(
            user_id=wallet.user_id, direction=Transaction.IN,
            transaction_status=Transaction.SUCCESS, currency="NGN")
            .only("pk", "amount", "service", "reference").order_by("-created", "-pk"))
        left = wallet.balance
        origins: dict[str, Decimal] = {}
        for row in credits:
            if left <= 0:
                break
            if SIM_REVERSAL_PREFIX + str(row.reference or "") in reversed_refs:
                continue
            take = min(left, row.amount)
            kind = _origin(row, retired_ids)
            origins[kind] = origins.get(kind, Decimal("0")) + take
            left -= take
        if left > 0:
            origins["other"] = origins.get("other", Decimal("0")) + left
        out.append({"user_id": wallet.user_id, "balance": wallet.balance,
                    "origins": origins, "next_step": next_step(origins)})
    return out


def wallet_reporting_totals() -> dict:
    """Split the stored NGN amount in one query, without changing the ledger.

    A missing bank response, a closed account or pending KYC is insufficient
    evidence. Match only absent numbers and explicitly marked demo accounts.
    """
    from .services import DEMO_ACCOUNT_MARKER

    test = Q(balance__gt=0) & (Q(account_number="") | Q(account_number__isnull=True)
                               | Q(bank_name__icontains=DEMO_ACCOUNT_MARKER))
    totals = Wallet.objects.aggregate(gross=Sum("balance"), testing=Sum("balance", filter=test),
                                      test_count=Count("pk", filter=test))
    gross = totals["gross"] or Decimal("0.00")
    testing = totals["testing"] or Decimal("0.00")
    return {"gross": gross, "testing": testing, "live": gross - testing,
            "test_count": totals["test_count"]}


def unbacked_total() -> tuple[int, Decimal]:
    row = Wallet.objects.filter(balance__gt=0).filter(
        Q(account_number="") | Q(account_number__isnull=True)).aggregate(total=Sum("balance"))
    count = Wallet.objects.filter(balance__gt=0).filter(
        Q(account_number="") | Q(account_number__isnull=True)).count()
    return count, row["total"] or Decimal("0")


def summary_line(entry: dict) -> str:
    parts = ", ".join(f"{k} {v:.2f}" for k, v in sorted(entry["origins"].items()))
    return f"user {entry['user_id']}: {entry['balance']:.2f} ({parts}) -> {entry['next_step']}"


# --------------------------------------------------------------------------- #
# Writing off a test or staff balance
# --------------------------------------------------------------------------- #
WRITE_OFF_SERVICE = "Test balance written off"
WRITE_OFF_PREFIX = "WRITEOFF-UNBACKED"
WRITE_OFF_NOTE_MAX = 160


class WriteOffRefused(Exception):
    """The write-off was refused and nothing changed. The message says why."""


def write_off_note(value) -> str:
    """The operator reference, or WriteOffRefused if it is missing or unbounded."""
    note = value.strip() if isinstance(value, str) else ""
    if not note or len(note) > WRITE_OFF_NOTE_MAX or any(ord(char) < 32 for char in note):
        raise WriteOffRefused("A bounded operator reference (who approved, and why) is "
                              "required; nothing changed")
    return note


def write_off_amount(value) -> Decimal:
    """The amount to write off as kobo-exact naira, or WriteOffRefused."""
    from decimal import InvalidOperation

    refused = WriteOffRefused("The amount must be the wallet's balance, e.g. 459.00; "
                              "nothing changed")
    try:
        amount = Decimal(str(value).strip())
        if not amount.is_finite() or amount <= 0:
            raise refused
        # Two decimal places always, so "459", "459.0" and "459.00" key the
        # same posting. Inside the try: quantize itself raises for an amount
        # too large to carry two places (1e30), which must be refused too.
        exact = amount.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise refused from exc
    if amount != exact:
        raise refused
    return exact


def write_off_reference(user_id, amount: Decimal, note: str) -> str:
    import hashlib

    digest = hashlib.sha256(f"{amount}|{note}".encode()).hexdigest()[:10].upper()
    return f"{WRITE_OFF_PREFIX}-{user_id}-{digest}"


def origins_text(entry: dict) -> dict:
    return {k: str(v) for k, v in sorted(entry["origins"].items())}


def write_off_unbacked_balance(user_id, amount, note, *, apply=False, actor=None,
                               approval=None, expected_origins=None) -> dict:
    """Take a test or staff balance with no bank account behind it off the ledger.

    The only path that does this, for the management command and for the
    console's second-operator approval alike:

    * only a wallet with NO bank account and a positive balance qualifies;
    * ``amount`` must equal the balance now, so a balance that moved since it
      was reviewed is not written off unseen;
    * a wallet with a Pending transaction, or whose stored balance disagrees
      with its ledger, is refused;
    * ``expected_origins`` (the evidence a maker saw) must still describe the
      balance when it is given;
    * one SUCCESS debit for the whole balance, keyed so it posts once, and an
      audit row naming the operator reference and where the balance came from.

    A dry run (``apply=False``) runs every check under the same lock and posts
    nothing. Raises WriteOffRefused, with nothing changed, on any refusal.
    """
    from django.db import IntegrityError, transaction

    from whatsapp.ops import record_audit

    from .services import InsufficientFunds, debit, wallet_expected_balance

    note = write_off_note(note)
    amount = write_off_amount(amount)
    with transaction.atomic():
        # Lock before reviewing eligibility. A newly issued bank account, a
        # pending debit or a changed balance must invalidate the old decision.
        wallet = (Wallet.objects.select_for_update(of=("self",)).filter(user_id=user_id)
                  .select_related("user").first())
        if wallet is None:
            raise WriteOffRefused("No wallet for that user; nothing changed")
        reference = write_off_reference(user_id, amount, note)
        if Transaction.objects.filter(reference=reference).exists():
            return {"user_id": user_id, "reference": reference, "already_posted": True}
        entry = next(iter(unbacked_wallets(user_id=user_id)), None)
        if entry is None:
            raise WriteOffRefused("That wallet has a bank account or no balance, so it is not "
                                  "an unbacked balance; reconcile it against its bank statement "
                                  "instead. Nothing changed")
        if UnsettledFunding.objects.filter(user_id=user_id, archive__isnull=True).exists():
            # Real customer money from a retired provider, not a test balance.
            # Writing it off here would leave its hold unresolved, and
            # archive_retired_balances then refuses every customer's balance.
            raise WriteOffRefused("This balance holds deposits to a retired provider, which are "
                                  "customer money: resolve it with archive_retired_balances, then "
                                  "write_off_retired_funding. Nothing changed")
        if wallet.balance != amount:
            raise WriteOffRefused(f"The balance is now {wallet.balance:.2f}, not {amount:.2f}; "
                                  "review it again. Nothing changed")
        if Transaction.objects.filter(user_id=user_id,
                                      transaction_status=Transaction.PENDING).exists():
            raise WriteOffRefused("This wallet has a Pending transaction; wait for it to settle. "
                                  "Nothing changed")
        if wallet_expected_balance(user_id) != wallet.balance:
            raise WriteOffRefused("Stored balance and ledger disagree. Reconcile before "
                                  "writing off. Nothing changed")
        origins = origins_text(entry)
        if expected_origins is not None and origins != expected_origins:
            raise WriteOffRefused("Where this balance came from has changed since the request "
                                  "was made; review it again. Nothing changed")
        summary = {"user_id": user_id, "amount": str(amount), "service": WRITE_OFF_SERVICE,
                   "origins": origins, "next_step": entry["next_step"],
                   "balance_before": str(wallet.balance), "balance_after": "0.00",
                   "reference": reference}
        if not apply:
            return {**summary, "dry_run": True}

        approval_meta = {}
        if approval is not None:
            approval_meta = {"approval_id": approval.pk,
                             "requested_by": approval.requested_by_id,
                             "approved_by": getattr(actor, "id", None)}
        try:
            with transaction.atomic():
                row = debit(wallet.user, amount, WRITE_OFF_SERVICE,
                            meta={"write_off": "unbacked_test_balance",
                                  "operator_reference": note, "origins": origins,
                                  **approval_meta},
                            reference=reference, enforce_limits=False)
                row.transaction_status = Transaction.SUCCESS
                row.save(update_fields=["transaction_status"])
                record_audit("wallet.unbacked_balance_written_off", actor=actor,
                             actor_type="admin" if actor is not None else "system",
                             target=f"user:{user_id}",
                             before={"balance": summary["balance_before"]},
                             after={"amount": str(amount), "reference": reference,
                                    "origins": origins, "operator_reference": note,
                                    **approval_meta})
        except InsufficientFunds as exc:
            raise WriteOffRefused("The balance moved below the amount; nothing changed") from exc
        except IntegrityError as exc:
            raise WriteOffRefused("Write-off or audit failed. Nothing changed.") from exc
        wallet.refresh_from_db()
        if wallet.balance != 0 or wallet_expected_balance(user_id) != 0:
            # Raised inside the outer atomic block, so the debit rolls back too.
            raise WriteOffRefused("Write-off did not reconcile. Nothing changed.")
        return {**summary, "posted": True, "balance_after": str(wallet.balance),
                "ledger_agrees": True}
