"""The partner bank's fee on a transfer to another bank, paid by the customer.

Wema takes its NIP charge plus 7.5% VAT from the sender's own account for every
transfer to another bank: ₦10 + ₦0.75 on a transfer of up to ₦5,000. The app
quoted that charge (``/api/transfers/charge/``) but the send flow never debited
it, so each transfer left the Zitch balance ₦10.75 above what the bank held,
and a customer sending their whole Zitch balance would be refused by the bank.

The fee is its own "Transfer fee" ledger row, written in the same database
transaction as the transfer's debit, so the balance has to cover both. It then
follows the transfer:

- transfer Successful -> fee Successful (no balance change);
- transfer Failed (refunded by any route) -> fee returned and marked Failed;
- transfer Pending, or held for review -> fee left as it is.

The payout state functions in ``wallet.services`` settle the fee as they change
the transfer. ``reconcile_transfer_fees`` (run by the Wema cron) catches any
route that changes a transfer without them. Lock order everywhere: transfer row,
then fee row, then wallet — the same transfer-before-wallet order every payout
transition already uses.

Fee rows never carry the keys that mark a bank payout (``bank``, ``account``,
``wema_transfer``...), so the payout poller never asks the bank about them, and
they are silent: the transfer's own alert names the fee.
"""
import logging
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import transaction as db_transaction

log = logging.getLogger("wallet")

FEE_SERVICE = "Transfer fee"
FEE_FOR_KEY = "transfer_fee_for"
PAYOUT_FEE_KEY = "transfer_fee"
_KOBO = Decimal("0.01")

#: The standard NIP tariff, used only when the bank's own schedule cannot be read:
#: (upper bound inclusive, charge before VAT). The bank charges its actual fee
#: either way; refusing every transfer while its fee-schedule endpoint is down
#: would be worse than quoting the published tariff.
_FALLBACK_TARIFF = ((Decimal("5000"), Decimal("10")),
                    (Decimal("50000"), Decimal("25")),
                    (None, Decimal("50")))


def fee_reference(payout_reference: str) -> str:
    return f"{payout_reference}-FEE"


#: From #631 to #636 (13 November 2026) the fee added VAT to the bank's own
#: VAT-inclusive figure. Each overcharged amount, and the fee the bank took.
DOUBLE_VAT_FEES = {
    Decimal("11.56"): Decimal("10.75"),
    Decimal("28.90"): Decimal("26.88"),
    Decimal("57.78"): Decimal("53.75"),
}
REFUND_SERVICE = "Transfer fee refund"
REFUND_FOR_KEY = "transfer_fee_refund_for"
REFUND_TAKEN_BACK_SERVICE = "Transfer fee refund reversed"


def overcharge_refund_reference(fee_ref: str) -> str:
    return f"FEEREFUND-{fee_ref}"


def _enabled() -> bool:
    return bool(getattr(settings, "TRANSFER_FEE_ENABLED", True))


def _free_destination(bank_code: str, bank_name: str) -> bool:
    """A transfer to another Wema account is on-us: Wema charges no NIP fee."""
    codes = {str(code).strip() for code in getattr(
        settings, "TRANSFER_FEE_FREE_BANK_CODES", ("035", "000017")) if str(code).strip()}
    if str(bank_code or "").strip() in codes:
        return True
    name = str(bank_name or "").casefold()
    return "wema" in name or "alat" in name


def _published_charge(amount: Decimal) -> Decimal:
    for upper, tariff in _FALLBACK_TARIFF:
        if upper is None or amount <= upper:
            return tariff
    return _FALLBACK_TARIFF[-1][1]


def _schedule_charge(amount: Decimal):
    """The bank's own figure for ``amount``, or None when its schedule cannot be read."""
    from utility.providers import payout_charge

    try:
        charge = payout_charge(amount)
    except Exception:  # noqa: BLE001 - fall back to the published tariff
        return None
    return None if charge is None else Decimal(str(charge))


def nip_fee(amount, bank_code: str = "", bank_name: str = "") -> Decimal:
    """The NIP fee the bank will take for sending ``amount`` to this bank, VAT included.

    The bank's schedule quotes what it debits: ₦10.75, ₦26.88, ₦53.75. Adding VAT
    to that again charged ₦11.56 for a ₦10.75 fee, and the bank's balance check on
    13 November found the bank holding ₦1.62 more than the ledger after two
    transfers. VAT is therefore added only to a bare tariff (₦10, ₦25, ₦50): the
    published one when the schedule cannot be read, or a schedule that lists it.
    """
    if not _enabled() or _free_destination(bank_code, bank_name):
        return Decimal("0.00")
    amount = Decimal(str(amount))
    if amount <= 0:
        return Decimal("0.00")
    vat = Decimal(str(getattr(settings, "TRANSFER_FEE_VAT_RATE", "0.075")))
    published = _published_charge(amount)
    charge = _schedule_charge(amount)
    if charge is None or charge == published:
        charge = published * (Decimal("1") + vat)
    return charge.quantize(_KOBO, rounding=ROUND_HALF_UP)


def stamp_duty(amount, bank_code: str = "", bank_name: str = "") -> Decimal:
    """The stamp duty the bank takes from the sender of ``amount``.

    ₦50 on a transfer of ₦10,000 or more, on top of the NIP fee. The bank posts
    it to the sender's account as its own debit, dated the next business day.
    Until 27 November 2026 the send flow did not debit it: from 18 November the
    six-hourly balance check found one customer's ledger ₦50 further above the
    bank's balance after each such transfer, ₦300 after six of them.

    Only transfers to another bank have been observed carrying it. A transfer
    to another Wema account is charged only when TRANSFER_STAMP_DUTY_ON_US is
    set; if the bank does take it there, the balance check reports the ledger
    above the bank by ₦50 and that setting is the fix.
    """
    if not _enabled():
        return Decimal("0.00")
    duty = Decimal(str(getattr(settings, "TRANSFER_STAMP_DUTY", "50.00") or "0"))
    threshold = Decimal(str(getattr(settings, "TRANSFER_STAMP_DUTY_THRESHOLD", "10000") or "0"))
    if duty <= 0 or Decimal(str(amount)) < threshold:
        return Decimal("0.00")
    if (_free_destination(bank_code, bank_name)
            and not getattr(settings, "TRANSFER_STAMP_DUTY_ON_US", False)):
        return Decimal("0.00")
    return duty.quantize(_KOBO, rounding=ROUND_HALF_UP)


def transfer_fee(amount, bank_code: str = "", bank_name: str = "") -> Decimal:
    """Everything the bank takes from the sender besides ``amount``: NIP fee and stamp duty.

    This is the one figure the customer is quoted and the fee row debits, so the
    Zitch balance and the bank's balance agree after the transfer.
    """
    return nip_fee(amount, bank_code, bank_name) + stamp_duty(amount, bank_code, bank_name)


def debit_transfer_fee(user, payout, fee: Decimal):
    """Write the fee row for ``payout``. Call inside the payout debit's transaction.

    Raises ``InsufficientFunds`` when the balance left after the transfer cannot
    cover the fee; the caller's transaction then rolls the transfer back too.
    """
    from wallet.services import debit

    return debit(
        user, fee, FEE_SERVICE,
        meta={FEE_FOR_KEY: payout.reference, "suppress_transaction_alert": True},
        reference=fee_reference(payout.reference),
        # The transfer itself already passed the spending checks and limits.
        enforce_limits=False,
    )


@db_transaction.atomic
def settle_transfer_fee(payout) -> str:
    """Make the fee row follow its transfer. Idempotent; safe from any route.

    Returns "none" (no fee), "confirmed", "recharged", "short", "released", "held"
    or "unchanged".
    """
    from wallet.models import Transaction, Wallet
    from wallet.services import _active_reversal_quarantine

    payout = Transaction.objects.select_for_update().get(pk=payout.pk)
    fee_row = (Transaction.objects.select_for_update()
               .filter(reference=fee_reference(payout.reference), user_id=payout.user_id,
                       direction=Transaction.OUT).first())
    if fee_row is None:
        return "none"
    if _active_reversal_quarantine(payout):
        return "held"
    if payout.transaction_status == Transaction.SUCCESS:
        if fee_row.transaction_status == Transaction.PENDING:
            fee_row.transaction_status = Transaction.SUCCESS
            fee_row.save(update_fields=["transaction_status"])
            return "confirmed"
        if fee_row.transaction_status == Transaction.FAILED:
            # The transfer was refunded (fee released with it) and later proved
            # delivered: the bank charged the fee, so the ledger takes it back,
            # mirroring the release exactly once by flipping the same row.
            wallet = Wallet.objects.select_for_update().get(user_id=payout.user_id)
            if wallet.balance < fee_row.amount:
                log.error("transfer_fee_recharge_short payout=%s fee=%s",
                          payout.reference, fee_row.amount)
                from utility.alerts import alert
                alert("Transfer confirmed delivered after refund, but the balance cannot "
                      "cover its fee", level="error", reference=payout.reference,
                      user_id=payout.user_id, fee=str(fee_row.amount))
                return "short"
            wallet.balance -= fee_row.amount
            wallet.save(update_fields=["balance", "updated"])
            fee_row.transaction_status = Transaction.SUCCESS
            fee_row.save(update_fields=["transaction_status"])
            log.info("transfer_fee_recharged payout=%s fee=%s", payout.reference, fee_row.amount)
            return "recharged"
        return "unchanged"
    if payout.transaction_status == Transaction.FAILED:
        if fee_row.transaction_status in (Transaction.PENDING, Transaction.SUCCESS):
            wallet = Wallet.objects.select_for_update().get(user_id=payout.user_id)
            wallet.balance += fee_row.amount
            wallet.save(update_fields=["balance", "updated"])
            fee_row.transaction_status = Transaction.FAILED
            fee_row.save(update_fields=["transaction_status"])
            log.info("transfer_fee_released payout=%s fee=%s", payout.reference, fee_row.amount)
            _take_back_overcharge_refund(fee_row)
            return "released"
        return "unchanged"
    return "unchanged"


def _take_back_overcharge_refund(fee_row) -> None:
    """The whole fee has just been returned, so a refund of part of it is taken back.

    Without this a transfer reversed after its overcharge was refunded would
    return that part twice. It is its own ledger row, so the books stay
    append-only. Runs inside settle_transfer_fee's locks.
    """
    from wallet.models import Transaction
    from wallet.services import debit

    refund = Transaction.objects.filter(
        reference=overcharge_refund_reference(fee_row.reference), user_id=fee_row.user_id,
        direction=Transaction.IN, transaction_status=Transaction.SUCCESS).first()
    if refund is None:
        return
    reference = f"{refund.reference}-REV"
    if Transaction.objects.filter(reference=reference).exists():
        return
    row = debit(fee_row.user, refund.amount, REFUND_TAKEN_BACK_SERVICE,
                meta={REFUND_FOR_KEY: fee_row.reference, "suppress_transaction_alert": True},
                reference=reference, enforce_limits=False)
    row.transaction_status = Transaction.SUCCESS
    row.save(update_fields=["transaction_status"])
    log.info("transfer_fee_refund_taken_back fee=%s amount=%s", fee_row.reference, refund.amount)


def reconcile_transfer_fees(limit: int = 500) -> dict:
    """Settle fee rows whose transfer was resolved by a route that did not settle them."""
    from wallet.models import Transaction

    from django.db.models import Exists, OuterRef, Q
    from django.db.models.fields.json import KeyTextTransform

    counts = {"confirmed": 0, "released": 0}
    # Only fees that are out of step with their transfer: a Pending fee whose
    # transfer has resolved, or a taken fee whose transfer failed. Selecting
    # every Pending-or-Successful fee oldest first meant that, once 500 fees had
    # settled normally, the window held only finished rows and no newer fee was
    # ever reached again.
    payouts = Transaction.objects.filter(
        reference=KeyTextTransform(FEE_FOR_KEY, OuterRef("meta")),
        user_id=OuterRef("user_id"), direction=Transaction.OUT)
    open_fees = (Transaction.objects
                 .filter(meta__has_key=FEE_FOR_KEY, direction=Transaction.OUT)
                 .filter(Q(Exists(payouts.filter(transaction_status__in=(
                               Transaction.SUCCESS, Transaction.FAILED))),
                           transaction_status=Transaction.PENDING)
                         | Q(Exists(payouts.filter(transaction_status=Transaction.FAILED)),
                             transaction_status=Transaction.SUCCESS))
                 .order_by("created")[:max(1, int(limit))])
    for fee_row in open_fees:
        payout = Transaction.objects.filter(
            reference=(fee_row.meta or {}).get(FEE_FOR_KEY), user_id=fee_row.user_id,
            direction=Transaction.OUT).first()
        if payout is None or payout.transaction_status == Transaction.PENDING:
            continue
        if (payout.transaction_status == Transaction.SUCCESS
                and fee_row.transaction_status == Transaction.SUCCESS):
            continue
        try:
            outcome = settle_transfer_fee(payout)
        except Exception:  # noqa: BLE001 - one row must not stop the rest
            log.exception("transfer_fee_settle_failed payout=%s", payout.reference)
            continue
        if outcome in counts:
            counts[outcome] += 1
    return counts
