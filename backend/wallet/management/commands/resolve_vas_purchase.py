"""Settle a bank purchase whose callback never arrived, on the bank's own balance.

Airtime, data and bill purchases on the customer's Wema account settle only on
the bank's authenticated transaction callback (utility.providers.vas_requery):
the gateway publishes no status check for them. When that callback is lost,
nothing else settles the row, and reconcile_wema reports it on every run. On
2 Dec 2026 the bank sent ZTCHB98D79847563's callback from a new gateway address
seven minutes before that address was allowed. The callback was refused, the
bank does not resend, and the ₦500 debit stayed Pending.

This command is the review. A dry run prints the evidence:

* the purchase, its age, and whether the bank authorised it;
* every callback recorded for its reference, and every bank callback refused in
  the half hour after it was made (a refused call is stored without its body,
  so only its time and source address are known);
* the customer's live bank balance against the ledger. The ledger counts a
  Pending debit as spent, so the difference shows whether the bank kept it.

``--apply`` settles the purchase only when that balance proves the outcome:

* ``--outcome delivered``: the bank kept the money, so its balance equals the
  ledger. The row becomes Successful. No money moves.
* ``--outcome failed``: the bank does not hold the money, so its balance is the
  ledger plus this amount. The row becomes Failed and the customer is refunded,
  which brings the ledger to the bank balance.

Either way the purchase must be past the stuck threshold, no recorded callback
may settle it already, it must be the customer's only Pending debit (a second
one would make the balance prove nothing), and the stored balance must equal
the ledger. A balance shows where the money is, not whether the network
delivered: confirm that with the customer or the network and say so in
--operator-reference.

    python manage.py resolve_vas_purchase --reference ZTCHB98D79847563
    python manage.py resolve_vas_purchase --reference ZTCHB98D79847563 \\
        --outcome delivered --operator-reference "customer confirmed airtime, approved by <name>" --apply
"""
import json
import re
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from utility import wema
from utility.reconciliation import recorded_vas_outcome
from wallet.models import Transaction, Wallet
from wallet.services import (
    is_bank_payout, is_vas_purchase, settle_or_refund, wallet_expected_balance,
)
from whatsapp.models import WebhookEvent
from whatsapp.ops import record_audit

#: Refused bank callbacks this long after a purchase are listed as possibly its
#: own. The bank asks to authorise within seconds and AUTH_MAX_AGE (15 minutes)
#: bounds how late it may; its transaction callback follows within a minute.
REFUSAL_WINDOW = timedelta(minutes=30)
_BANK_SOURCES = ("wema.auth", "wema.txn")
_REFUSED = (WebhookEvent.REJECTED_IP, WebhookEvent.REJECTED_TOKEN)
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{3,63}")
#: What settle_or_refund reports for each outcome, and the status it records.
OUTCOMES = {
    "delivered": ("success", "OPERATOR_CONFIRMED_DELIVERED"),
    "failed": ("failed", "OPERATOR_CONFIRMED_FAILED"),
}


def _money(value):
    # Two places on every database: SQLite returns an aggregate as Decimal("500").
    return format(value, ".2f") if value is not None else None


def _seconds_after(txn, moment):
    return int((moment - txn.created).total_seconds())


def purchase_evidence(txn) -> dict:
    """What the database holds about the purchase and the bank's calls about it."""
    meta = txn.meta if isinstance(txn.meta, dict) else {}
    recorded = WebhookEvent.objects.filter(source__in=_BANK_SOURCES, reference=txn.reference)
    # A refused call never had its body read, so it names no reference. Its time
    # and address are the only link to a purchase, and they are hints, not proof.
    refused = (WebhookEvent.objects
               .filter(source__in=_BANK_SOURCES, outcome__in=_REFUSED,
                       created__gte=txn.created - timedelta(minutes=1),
                       created__lte=txn.created + REFUSAL_WINDOW)
               .order_by("created")[:20])
    return {
        "reference": txn.reference, "user_id": txn.user_id, "service": txn.service,
        "amount": _money(txn.amount), "status": txn.transaction_status,
        "created": txn.created.isoformat(),
        "age_hours": round((timezone.now() - txn.created).total_seconds() / 3600, 1),
        "authorised_by_bank": bool(meta.get("wema_auth")) or recorded.filter(
            source="wema.auth", outcome=WebhookEvent.ACCEPTED).exists(),
        "callbacks_recorded": [
            {"source": event.source, "outcome": event.outcome, "http_status": event.http_status,
             "seconds_after_purchase": _seconds_after(txn, event.created)}
            for event in recorded.order_by("created")[:20]],
        "callbacks_refused_near_purchase": [
            {"source": event.source, "outcome": event.outcome, "ip": event.remote_ip,
             "seconds_after_purchase": _seconds_after(txn, event.created)}
            for event in refused],
    }


def _other_pending_debits(txn) -> int:
    return (Transaction.objects
            .filter(user_id=txn.user_id, direction=Transaction.OUT,
                    transaction_status=Transaction.PENDING)
            .exclude(pk=txn.pk).count())


def bank_evidence(txn, wallet) -> tuple:
    """(report, live bank balance or None). The report names what the balance shows."""
    account = wallet.account_number or ""
    report = {"account_suffix": account[-4:] or None}
    if not account:
        return {**report, "balance_shows": None, "reason": "this wallet has no bank account"}, None
    if not wema.wema_live():
        return {**report, "balance_shows": None, "reason": "the bank rail is not live"}, None
    read = wema.get_balance(account)
    bank = read.get("balance_naira") if read.get("success") and not read.get("mock") else None
    ledger = wallet_expected_balance(txn.user_id)
    other_pending = _other_pending_debits(txn)
    report.update(bank=_money(bank), ledger=_money(ledger),
                  stored_balance=_money(wallet.balance), other_pending_debits=other_pending)
    if bank is None:
        return {**report, "balance_shows": None,
                "reason": "the bank did not return a live balance"}, None
    difference = bank - ledger
    report["bank_minus_ledger"] = _money(difference)
    shows, reason = None, ""
    if wallet.balance != ledger:
        reason = "the stored balance does not equal the ledger; run integrity_check first"
    elif other_pending:
        reason = "another debit is Pending, so the balance cannot single this one out"
    elif difference == 0:
        shows = "delivered"
    elif difference == txn.amount:
        shows = "failed"
    else:
        reason = ("the bank differs from the ledger by neither 0 nor this amount; "
                  "find the other difference first (reconciliation_evidence)")
    report["balance_shows"] = shows
    if reason:
        report["reason"] = reason
    return report, bank


class Command(BaseCommand):
    help = ("Settle a Pending bank airtime, data or bill purchase whose callback was lost, "
            "when the live bank balance proves the outcome. Dry run by default.")

    def add_arguments(self, parser):
        parser.add_argument("--reference", required=True, help="The purchase's ledger reference")
        parser.add_argument("--outcome", choices=sorted(OUTCOMES),
                            help="What the evidence shows; required with --apply")
        parser.add_argument("--operator-reference", default="",
                            help="Who approved, and how delivery was confirmed")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **opts):
        reference = (opts["reference"] or "").strip()
        if not _REFERENCE.fullmatch(reference):
            raise CommandError("Give the purchase's reference (4-64 letters, digits, - or _); "
                               "nothing changed")
        outcome = opts["outcome"]
        note = (opts["operator_reference"] or "").strip()
        if opts["apply"]:
            if not outcome:
                raise CommandError("--outcome is required with --apply; nothing changed")
            if not note or len(note) > 160 or any(ord(char) < 32 for char in note):
                raise CommandError("A bounded --operator-reference (who approved, and how "
                                   "delivery was confirmed) is required; nothing changed")

        txn = Transaction.objects.filter(reference=reference).first()
        if txn is None:
            raise CommandError("No transaction has that reference; nothing changed")
        if txn.transaction_status != Transaction.PENDING:
            self.stdout.write(json.dumps({"reference": reference,
                                          "already_settled": txn.transaction_status}))
            return
        self._check_eligible(txn)

        wallet = Wallet.objects.filter(user_id=txn.user_id).first()
        if wallet is None:
            raise CommandError("That purchase has no wallet; nothing changed")
        evidence = purchase_evidence(txn)
        bank_report, bank = bank_evidence(txn, wallet)
        summary = {**evidence, "bank_evidence": bank_report}
        if outcome:
            summary["outcome"] = outcome
            summary["evidence_supports_outcome"] = bank_report.get("balance_shows") == outcome
        if not opts["apply"]:
            self.stdout.write(json.dumps({**summary, "dry_run": True}))
            return
        if bank_report.get("balance_shows") != outcome:
            raise CommandError(
                "The bank balance does not prove this outcome "
                f"({bank_report.get('reason') or 'it shows ' + str(bank_report.get('balance_shows'))}); "
                "nothing changed")
        self._settle(txn, wallet, bank, outcome, note, summary)

    @staticmethod
    def _check_eligible(txn):
        meta = txn.meta if isinstance(txn.meta, dict) else {}
        if txn.direction != Transaction.OUT or not is_vas_purchase(txn) or is_bank_payout(txn):
            raise CommandError("Only an airtime, data or bill purchase can be settled here; "
                               "nothing changed")
        if meta.get("vas_rail") == "vtpass":
            raise CommandError("VTpass purchases are settled by VTpass's own status check "
                               "(reconcile_wema); nothing changed")
        stuck_after = timedelta(hours=int(getattr(settings, "VTU_PURCHASE_STUCK_HOURS", 2) or 2))
        if timezone.now() - txn.created < stuck_after:
            raise CommandError(f"The purchase is younger than {stuck_after}; its callback may "
                               "still come. Nothing changed")
        if recorded_vas_outcome(txn) is not None:
            raise CommandError("A recorded bank callback already settles this purchase; "
                               "reconcile_wema applies it on its next run. Nothing changed")

    def _settle(self, txn, wallet, bank, outcome, note, summary):
        expected_difference = Decimal("0") if outcome == "delivered" else txn.amount
        reported, status = OUTCOMES[outcome]
        with transaction.atomic():
            locked = Wallet.objects.select_for_update().get(pk=wallet.pk)
            row = Transaction.objects.select_for_update().get(pk=txn.pk)
            if row.transaction_status != Transaction.PENDING:
                self.stdout.write(json.dumps({"reference": row.reference,
                                              "already_settled": row.transaction_status}))
                return
            # Read again under the wallet lock: a deposit or another debit landing
            # since the bank was asked would change what the balance proves.
            ledger = wallet_expected_balance(row.user_id)
            if (locked.account_number != wallet.account_number or locked.balance != ledger
                    or _other_pending_debits(row) or bank - ledger != expected_difference):
                raise CommandError("The wallet changed during the check; run it again. "
                                   "Nothing changed")
            result = {"success": outcome == "delivered", "pending": False, "status": status,
                      "reference": row.reference}
            if outcome == "failed":
                result["message"] = "Settled on operator review: the bank did not keep this payment"
            settled = settle_or_refund(row, result)
            if settled != reported:
                raise CommandError(f"The purchase settled as {settled!r}, not {outcome}; "
                                   "nothing changed")
            row.refresh_from_db()
            meta = dict(row.meta or {})
            meta["operator_resolution"] = {"outcome": outcome, "operator_reference": note,
                                           "bank": _money(bank), "ledger_before": _money(ledger)}
            row.meta = meta
            row.save(update_fields=["meta"])
            record_audit("wallet.vas_purchase_resolved", actor_type="operator",
                         target=f"user:{row.user_id}",
                         before={"reference": row.reference, "status": Transaction.PENDING,
                                 "bank": _money(bank), "ledger": _money(ledger)},
                         after={"reference": row.reference, "status": row.transaction_status,
                                "outcome": outcome, "amount": _money(row.amount),
                                "operator_reference": note})
        locked.refresh_from_db()
        self.stdout.write(json.dumps({
            **summary, "settled": outcome, "status": row.transaction_status,
            "stored_balance_after": _money(locked.balance),
            "ledger_matches_bank": wallet_expected_balance(row.user_id) == bank}))
