"""Multi-currency balances + FX conversion settlement (Fincra rail).

Corridor-aware: only currencies Fincra can actually settle get wallets and may
be converted; CNY is quote/display-only (China capital controls — §13), so a
conversion touching it is blocked with a clear message. NGN lives in the primary
Wallet; other currencies in CurrencyWallet. Conversion is atomic and the quote
is time-boxed, so a stale rate is never settled.
"""
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from common.http import (FX_NGN_VALUE_KEY, daily_limit_error, send_limit_error, unverified_error,
                         velocity_exceeded)
from common.products import MESSAGES, product_available

from django.db import transaction as db_transaction
from django.utils import timezone

from utility.providers import fx_execute, fx_quote

from .models import CurrencyWallet, FxQuote, Transaction, Wallet
from .services import customer_ngn_total, get_or_create_wallet, make_reference

SETTLEABLE = {"NGN", "USD", "GBP", "CAD"}   # hold + convert + settle
QUOTE_ONLY = {"CNY"}                         # we can show a rate, but not settle
SUPPORTED = SETTLEABLE | QUOTE_ONLY


class FxError(Exception):
    """A conversion couldn't proceed; `message` is safe to show the user."""

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


def currency_balance(user, ccy: str) -> Decimal:
    if ccy == "NGN":
        return customer_ngn_total(get_or_create_wallet(user))
    cw = CurrencyWallet.objects.filter(user=user, currency=ccy).first()
    return cw.balance if cw else Decimal("0")


def all_balances(user) -> dict:
    """Funded balances by currency (NGN always present)."""
    out = {"NGN": currency_balance(user, "NGN")}
    for cw in user.currency_wallets.all():
        if cw.balance > 0:
            out[cw.currency] = cw.balance
    return out


def _fx_margin() -> Decimal:
    from whatsapp.models import SystemSetting
    try:
        return Decimal(SystemSetting.get("fx_margin_bps", "0") or "0")
    except Exception:  # noqa: BLE001
        return Decimal("0")


def _assert_conversion_allowed(user, frm: str, sell: Decimal, ngn_equiv=None) -> Decimal:
    """Every money-out gate a conversion has to clear. Raises FxError on the first
    that refuses.

    Conversion reaches the ledger through `_move` rather than `debit()`, so it
    inherits none of `spend_limit_error`'s gates and has to state each one. Shared
    by quote creation and settlement because checking only at quote time makes
    these advisory in exactly the way `debit()`'s docstring warns about: nothing
    is debited when a quote is priced, so N quotes taken before any is settled all
    read the same "spent today" and all pass. Re-running the gates at settlement
    is what makes the cap a cap. Pass `ngn_equiv` when the caller already knows the
    naira value, to avoid re-pricing over the network.
    """
    # Identity first: without this an unverified account could still move value
    # by converting it.
    unverified = unverified_error(user)
    if unverified:
        raise FxError(unverified)

    # The compromised-account brake applies to EVERY conversion, including
    # foreign->foreign. It is about the rate of money-out attempts, not the
    # currency: without it, someone holding a stolen PIN could drain a foreign
    # balance through back-to-back USD->GBP->CAD hops, the one money-out path
    # that never tripped the brake every other flow enforces.
    if velocity_exceeded(user):
        raise FxError("Too many transactions in a short time. Please wait a few minutes and try again.")

    # Tier / large-transfer (AML face) ceiling — converting NGN out of the
    # regulated ledger must respect the same limit as a transfer or bill spend.
    # Every other money-out flow calls this; FX must too.
    if frm == "NGN":
        # An NGN→foreign conversion counts against the same daily "transfer"
        # ceiling as a bank transfer (both move value out of the NGN ledger), so
        # FX can't be used to move more per day than that cap.
        capped = sell
    else:
        # Foreign->foreign still moves value and still deserves a ceiling. The
        # tier limit is denominated in NGN, so compare the NGN equivalent of the
        # sale rather than the raw foreign figure — otherwise "1000" of a strong
        # currency slips under a cap written for naira. A rate we cannot price
        # fails CLOSED: an uncapped conversion is exactly what this guards.
        capped = _ngn_equivalent(frm, sell) if ngn_equiv is None else ngn_equiv
        if capped is None:
            raise FxError("Couldn't price that conversion right now. Try again shortly.")
    reason = send_limit_error(user, capped)
    if reason:
        raise FxError(reason)
    daily = daily_limit_error(user, capped, "transfer")
    if daily:
        raise FxError(daily)
    return capped


def create_fx_quote(user, frm: str, to: str, sell_amount) -> FxQuote:
    """Validate the pair + funds, get a provider rate, apply the margin, and
    persist a time-boxed quote. Raises FxError on anything the user must fix."""
    if not product_available("fx"):
        raise FxError(MESSAGES["fx"])
    frm, to = frm.upper(), to.upper()
    if frm not in SUPPORTED or to not in SUPPORTED or frm == to:
        raise FxError("Pick two different supported currencies (NGN, USD, GBP, CAD).")
    blocked = QUOTE_ONLY & {frm, to}
    if blocked:
        c = blocked.pop()
        raise FxError(f"{c} is display-only for now — we can quote it but can't settle {c} yet.")
    from whatsapp.models import SystemSetting
    for c in {frm, to} - {"NGN"}:
        if SystemSetting.get(f"fx_corridor_{c.lower()}_enabled", "true") == "false":
            raise FxError(f"The {c} corridor is paused right now. Try again later.")
    sell = Decimal(str(sell_amount))
    if sell <= 0:
        raise FxError("Enter a valid amount.")
    if currency_balance(user, frm) < sell:
        raise FxError(f"Insufficient {frm} balance.")
    sell = sell.quantize(Decimal("0.01"), rounding=ROUND_DOWN)   # what is debited is what is priced

    _assert_conversion_allowed(user, frm, sell)

    q = fx_quote(frm, to, sell)
    if not q.get("success"):
        raise FxError(q.get("message", "Couldn't get a rate right now. Try again shortly."))
    # Our spread over the provider's mid-rate (we credit the user the lower amount).
    rate = Decimal(str(q["rate"])) * (Decimal("1") - _fx_margin() / Decimal("10000"))
    # Rounded down: half a cent rounded up was worth twice what it cost.
    receive = (sell * rate).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if receive <= 0:
        raise FxError("Amount too small to convert.")
    return FxQuote.objects.create(
        user=user, quote_ref=q["quote_ref"], from_currency=frm, to_currency=to,
        sell_amount=sell, receive_amount=receive, rate=rate,
        expires_at=timezone.now() + timedelta(seconds=int(q.get("ttl_seconds", 90))),
    )


def _move(user, ccy: str, delta: Decimal) -> None:
    """Adjust a locked balance by `delta` (NGN -> Wallet, else CurrencyWallet).
    Raises FxError if a debit would overdraw."""
    if ccy == "NGN":
        w = Wallet.objects.select_for_update().get(user=user)
        from wallet.services import customer_spendable_balance
        if delta < 0 and customer_spendable_balance(user, wallet=w) + delta < 0:
            raise FxError("Insufficient NGN balance.")
        if delta > 0:
            from wallet.services import UnbackedCredit, assert_backed_credit
            try:
                assert_backed_credit(w)
            except UnbackedCredit as exc:
                raise FxError(str(exc)) from exc
        w.balance += delta
        w.save(update_fields=["balance", "updated"])
    else:
        CurrencyWallet.objects.get_or_create(user=user, currency=ccy)
        cw = CurrencyWallet.objects.select_for_update().get(user=user, currency=ccy)
        if cw.balance + delta < 0:
            raise FxError(f"Insufficient {ccy} balance.")
        cw.balance += delta
        cw.save(update_fields=["balance", "updated"])


@db_transaction.atomic
def _ngn_equivalent(currency: str, amount: Decimal):
    """`amount` of `currency` expressed in NGN, or None if it cannot be priced.
    Used to apply NGN-denominated tier/daily ceilings to a foreign-source
    conversion; None means the caller must refuse rather than skip the cap."""
    if currency == "NGN":
        return amount
    q = fx_quote(currency, "NGN", amount)
    if not q.get("success"):
        return None
    try:
        return (amount * Decimal(str(q["rate"]))).quantize(Decimal("0.01"))
    except (TypeError, ValueError, InvalidOperation):
        return None


@db_transaction.atomic
def execute_fx(user, quote_ref: str, idempotency_key: str = "", channel: str = "") -> FxQuote:
    """Settle a quote within its TTL: debit source, credit target, write the
    ledger pair. The quote is locked + single-use, so a retry/race can't convert
    twice and an expired quote is never settled at the stale rate.

    `channel`, when "whatsapp", is stamped on BOTH ledger rows so the post-save
    alert knows the customer already saw the outcome in that chat — the same
    contract execute_payout and run_provider_purchase use. Without it a chat
    conversion sends the in-thread "✅ Converted…" line AND a separate debit
    alert (and a credit alert) for one movement the customer already saw."""
    if not product_available("fx"):
        raise FxError(MESSAGES["fx"])
    # Only the deliberate simulation rail is available. Serialize source-wallet
    # funds and daily caps across all quotes, not just each quote independently.
    Wallet.objects.select_for_update().get(user=user)
    quote = FxQuote.objects.select_for_update().filter(quote_ref=quote_ref, user=user).first()
    if quote is None:
        raise FxError("Quote not found — please request a fresh one.")
    if quote.used:
        raise FxError("This conversion was already completed.")
    if quote.expired:
        raise FxError("This rate has expired — send the request again for a fresh quote.")

    # Re-assert every money-out gate HERE, holding the quote row lock, and before
    # the provider call so nothing is executed upstream that we then refuse.
    # Checking only at quote time leaves the caps advisory: pricing a quote debits
    # nothing, so two quotes taken before either settles both read the same "spent
    # today" and both pass, and settling both moves twice the daily cap. Same
    # reasoning debit() gives for re-checking under the wallet lock — FX was the
    # one money-out path still doing it once, up front.
    #
    # A foreign-source quote already carries its naira value when the target is
    # NGN, so pass it rather than re-pricing over the network under the lock.
    ngn_value = _assert_conversion_allowed(
        user, quote.from_currency, quote.sell_amount,
        ngn_equiv=quote.receive_amount if quote.to_currency == "NGN" else None)

    # Move the balances first, inside this transaction: a balance that no longer
    # covers the sale (or an unbacked NGN credit) is refused before the provider
    # converts anything. A provider refusal raises and rolls both moves back.
    _move(user, quote.from_currency, -quote.sell_amount)
    _move(user, quote.to_currency, quote.receive_amount)

    result = fx_execute(quote_ref)
    if not result.get("success"):
        raise FxError(result.get("message", "Conversion failed at the provider."))
    quote.used = True
    quote.save(update_fields=["used"])

    ref = make_reference("ZFX")
    label = f"Convert {quote.from_currency}→{quote.to_currency}"
    Transaction.objects.create(
        user=user, service=label, amount=quote.sell_amount, currency=quote.from_currency,
        direction=Transaction.OUT, transaction_status=Transaction.SUCCESS, reference=ref,
        idempotency_key=idempotency_key,
        meta={"to": quote.to_currency, "receive": str(quote.receive_amount),
              "rate": str(quote.rate), "channel": channel,
              # The naira value the daily transfer cap counts this sale at
              # (common.http._fx_ngn_spent) when it is not sold from NGN.
              FX_NGN_VALUE_KEY: str(ngn_value)},
    )
    Transaction.objects.create(
        user=user, service=label, amount=quote.receive_amount, currency=quote.to_currency,
        direction=Transaction.IN, transaction_status=Transaction.SUCCESS, reference=f"{ref}-C",
        meta={"from": quote.from_currency, "rate": str(quote.rate), "channel": channel},
    )
    return quote
