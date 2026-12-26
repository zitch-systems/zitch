"""Daily settlement statement — the WHOLE float position, not per-wallet drift.

This is the third and outermost of the three reconciliation checks, and the one the
25 July audit recorded as missing ("prove ledger-to-bank settlement … as a two-rail
accounting system"). The other two answer narrower questions:

  * ``integrity_check``      stored wallet balance vs that wallet's own ledger
                             (internal vs internal, per wallet)
  * ``reconcile_balances``   a wallet's ledger vs that wallet's NUBAN at the bank
                             (internal vs external, per wallet)
  * ``settlement_report``    everything we OWE vs everything we HOLD, in total,
                             across every asset rail — including the one place
                             per-wallet checks cannot look: the pool account.

Why per-wallet checks cannot see the position
---------------------------------------------
Every per-wallet comparison can pass while the business is short, because not all
customer money sits in customer NUBANs. It also sits in the pool account, which no
per-wallet check has any reason to read: the pool funds customers who have no NUBAN
yet, absorbs VAS purchases for them, and is where an operator tops the business up.
A pool that has quietly drained is invisible to both narrower checks and is exactly
the kind of thing that turns into an outage with money apparently on hand.

So the identity this command reports is:

    held (bank NUBANs + pool)  -  owed (ledger liability)  =  position

  * position < 0  SHORTFALL. We owe customers more than we hold anywhere. This is
    a solvency signal and it pages, always.
  * position > 0  surplus. Expected — it is unswept margin and float. Reported
    every run so the number is watched, and paged only when it crosses
    ``--max-surplus`` (an unexplained surplus is also a bug — e.g. debits that
    never reached a provider).

There used to be a THIRD rail here, and removing it is why the identity above is
now this short. VAS ran on an external provider that we pre-funded, so a ₦1,000
airtime purchase dropped the ledger liability by ₦1,000 while the customer's NUBAN
kept its ₦1,000 and the provider's float — a pot at another company — fell instead.
That created a standing sweep obligation from the bank to the provider, invisible to
every per-wallet check, and it had to be read and held here. The partner-bank VAS
rail debits the BUYER'S OWN NUBAN (see utility.providers._vas_source_account), so the
money now leaves the same bank the ledger is measured against: held and owed fall
together, the position is unchanged by VAS volume, and there is no third pot to read
and no sweep to size. One fewer rail that can be unreadable, and one fewer way for
this report to be wrong.

Read-only: it takes no money decisions and writes nothing but an AuditLog row.
Runs from a cron daily; see docs/settlement-operating-model.md for thresholds and
who owns the response.
"""
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings as dj_settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Sum
from django.utils import timezone

from utility import wema
from wallet.models import Transaction, RetiredFundingArchive
from wallet.services import is_bank_payout, wallet_expected_balance, wema_provisioned_wallets
from wallet.funding_holds import reconciliation_scope
from wallet.known_differences import known_differences

# The label prefixes that identify which rail a day's movement went out on. These
# mirror common.http's daily-cap buckets; kept separate because this command
# classifies by ASSET rail (which pot the money left) rather than by spend cap.
_VAS_PREFIXES = ("Airtime", "Data", "Cable", "Electricity", "Betting", "Exam")


def _sum(qs) -> Decimal:
    return qs.aggregate(s=Sum("amount"))["s"] or Decimal("0")


class Command(BaseCommand):
    help = ("Daily settlement statement: total customer liability against total funds "
            "held across the bank NUBANs and the pool account.")

    def add_arguments(self, parser):
        parser.add_argument(
            "--max-shortfall", default="0.00",
            help="Naira of shortfall tolerated before paging (default 0.00 — any "
                 "shortfall pages). Raise only with a documented reason.")
        parser.add_argument(
            "--max-surplus", default="",
            help="Naira of surplus above which to page. Blank (default) never pages on "
                 "surplus. Set it once the normal float and margin are known, so an "
                 "abnormal surplus — debits that never reached a biller — surfaces.")
        parser.add_argument(
            "--fail-on-breach", action="store_true",
            help="Exit 1 when a threshold is breached, so the cron itself goes red.")

    # --- the two sides of the statement ------------------------------------

    def _owed(self) -> dict:
        """What we owe customers, from the append-only ledger.

        Aggregated in SQL over the whole ledger rather than by summing
        ``wallet_expected_balance`` per wallet: the per-wallet helper is the right
        tool for per-wallet drift, but N queries over every wallet is the wrong
        shape for a total, and the total must include users whose Wallet row and
        ledger disagree (which is exactly what integrity_check is for).
        """
        credits = _sum(Transaction.objects.filter(
            direction=Transaction.IN, transaction_status=Transaction.SUCCESS,
            currency="NGN"))
        debits = _sum(Transaction.objects.filter(
            direction=Transaction.OUT, currency="NGN",
            transaction_status__in=(Transaction.PENDING, Transaction.SUCCESS)))
        from wallet.unbacked import wallet_reporting_totals
        totals = wallet_reporting_totals()
        stored = totals["gross"]
        archived = RetiredFundingArchive.objects.filter(funding__resolution__isnull=True).aggregate(
            s=Sum("funding__amount"))["s"] or Decimal("0")
        return {"ledger_liability": credits - debits + archived,
                "stored_liability": stored + archived,
                "live_wallet_balance": totals["live"],
                "test_wallet_balance": totals["testing"],
                "test_wallet_count": totals["test_count"],
                "active_wallet_liability": credits - debits,
                "archived_liability": archived}

    def _held(self) -> dict:
        """What we hold, per asset rail. Unreadable rails are reported as None and
        excluded from the total, and the total is then marked incomplete — a
        settlement position computed over a rail we could not read is worse than no
        position at all, because it looks authoritative."""
        nuban_total = Decimal("0")
        wallets = unreachable = 0
        nuban_accounts = set()
        known, self._known_gap = known_differences(), Decimal("0")
        for w in wema_provisioned_wallets():
            wallets += 1
            nuban_accounts.add(w.account_number)
            res = wema.get_balance(w.account_number)
            bank = res.get("balance_naira") if res.get("success") else None
            if bank is None:
                unreachable += 1
                continue
            nuban_total += bank
            # Counted only while the gap is still the exact amount that was checked.
            if w.user_id in known and wallet_expected_balance(w.user_id) - bank == known[w.user_id]:
                self._known_gap += known[w.user_id]

        pool_account = str(dj_settings.WEMA.get("SOURCE_ACCOUNT") or "").strip()
        pool = None
        pool_failure = None
        pool_http_status = None
        from wallet.partnership import partnership_account_number
        if pool_account and not partnership_account_number(pool_account):
            pool_failure = "invalid_partnership_source"
        elif pool_account:
            res = wema.get_source_account_balance(pool_account)
            pool = res.get("balance_naira") if res.get("success") else None
            if pool is None:
                diagnostic = res.get("diagnostic") or {}
                status = diagnostic.get("http_status")
                if type(status) is int and 100 <= status <= 599:
                    pool_http_status = status
                if diagnostic.get("error_type"):
                    pool_failure = "connection_error"
                elif pool_http_status is not None and pool_http_status >= 400:
                    pool_failure = "http_error"
                elif res.get("success") is False:
                    pool_failure = "bank_rejected"
                else:
                    pool_failure = "missing_balance"

        return {"nuban_total": nuban_total, "nuban_wallets": wallets,
                "nuban_unreachable": unreachable,
                "pool_account_set": bool(pool_account), "pool_balance": pool,
                "pool_in_nuban_total": pool_account in nuban_accounts,
                "pool_failure": pool_failure, "pool_http_status": pool_http_status}

    def _day_movement(self) -> dict:
        """The last 24 hours' outflow split by what it was spent ON — the
        explanation for a change in the position, and the line an unexplained
        surplus is read against.

        A trailing 24 hours, not "since Lagos midnight": the report runs at
        06:15, so a since-midnight window only ever saw the quiet early hours
        and left out almost the whole previous trading day."""
        start = timezone.now() - timedelta(hours=24)
        today = Transaction.objects.filter(created__gte=start, currency="NGN").exclude(
            transaction_status=Transaction.FAILED)

        funded_in = _sum(today.filter(direction=Transaction.IN,
                                      transaction_status=Transaction.SUCCESS))
        out_rows = today.filter(direction=Transaction.OUT).only("amount", "meta", "service")
        # A bank payout and a VAS purchase both leave the NUBAN/pool (partner-bank VAS
        # debits the buyer's own account); an internal transfer leaves neither — it
        # moves liability between two of our own users and nets to zero at every bank.
        # VAS is still split out because it is the line that explains a day's outflow,
        # and because a VAS total that keeps climbing while the position does not move
        # is the signature of debits that never reached the biller.
        bank_out = Decimal("0")
        vas_out = Decimal("0")
        internal_out = Decimal("0")
        other_out = Decimal("0")
        for r in out_rows:
            if is_bank_payout(r):
                bank_out += r.amount
            elif str(r.service or "").startswith(_VAS_PREFIXES):
                vas_out += r.amount
            elif str(r.service or "").startswith("Transfer to"):
                internal_out += r.amount
            else:
                other_out += r.amount
        return {"funded_in": funded_in, "bank_payouts_out": bank_out,
                "vas_out": vas_out, "internal_transfers_out": internal_out,
                "other_out": other_out}

    # --- run ---------------------------------------------------------------

    def handle(self, *args, **options):
        from utility.alerts import alert
        from whatsapp.ops import record_audit

        def _money(raw):
            try:
                value = Decimal(raw)
            except (InvalidOperation, TypeError, ValueError):
                raise CommandError("Settlement thresholds must be finite nonnegative amounts.") from None
            if not value.is_finite() or value < 0:
                raise CommandError("Settlement thresholds must be finite nonnegative amounts.")
            return value

        max_shortfall = _money(options["max_shortfall"])
        max_surplus = _money(options["max_surplus"]) if options["max_surplus"] else None

        owed = self._owed()
        movement = self._day_movement()
        unbacked = self._report_unbacked()
        legacy_scope = reconciliation_scope()

        if not wema.wema_live():
            # Mock get_balance returns 0.00 for every account, so a position computed
            # here would report the entire liability as a shortfall and page. The
            # liability and movement halves are still real and worth printing.
            self.stdout.write(
                "settlement_report: Wema not live (" + ", ".join(wema.not_live_reasons())
                + ") — no real balances to hold against the ledger, so no position is computed.")
            self._print_owed(owed, movement)
            if legacy_scope["legacy_funding_required"]:
                snapshot = {**legacy_scope,
                            **{key: str(value) for key, value in owed.items()},
                            "held_total": None, "position": None, "incomplete": True}
                record_audit("recon.settlement_report", actor_type="system", after=snapshot)
                self.stdout.write("HISTORICAL FUNDING UNVERIFIED — complete position unavailable.")
                alert("settlement_report: Historical funding bank balance and transaction search are "
                      "unverified; no complete position can be stated", level="error", **legacy_scope)
                if options["fail_on_breach"]:
                    raise SystemExit(1)
            return

        held = self._held()
        # A configured source can also be a customer's NUBAN. It is one bank
        # asset even when it has two roles; counting it twice fabricates surplus.
        rails = [held["nuban_total"]]
        if not held["pool_in_nuban_total"]:
            rails.append(held["pool_balance"])
        # A rail we could not read makes the position unsound, not merely imprecise.
        incomplete = (legacy_scope["legacy_funding_required"] or held["nuban_unreachable"] > 0
                      or (held["pool_account_set"] and held["pool_balance"] is None))
        held_total = sum((r for r in rails if r is not None), Decimal("0"))
        position = None if incomplete else held_total - owed["ledger_liability"]

        snapshot = {**owed, **held, **movement, **legacy_scope,
                    "wallets_without_account_total": unbacked,
                    "known_held_total": held_total,
                    "held_total": None if incomplete else held_total,
                    "position": position,
                    "incomplete": incomplete}
        # Money is stored to a fixed 2dp so successive daily snapshots can be diffed
        # and compared directly; `5000 - 5000` would otherwise land as "0" one day
        # and "0.00" the next depending on the operands.
        snapshot = {k: (str(v.quantize(Decimal("0.01"))) if isinstance(v, Decimal) else v)
                    for k, v in snapshot.items()}
        record_audit("recon.settlement_report", actor_type="system", after=snapshot)

        self._print_owed(owed, movement)
        self.stdout.write(
            f"HELD    bank NUBANs ₦{held['nuban_total']:,.2f} over {held['nuban_wallets']} account(s)"
            + (f" ({held['nuban_unreachable']} unreachable)" if held["nuban_unreachable"] else ""))
        self.stdout.write(
            "        pool        " + (f"₦{held['pool_balance']:,.2f}" if held["pool_balance"] is not None
                                      else ("UNREADABLE" if held["pool_account_set"]
                                            else "not configured (WEMA_SOURCE_ACCOUNT)"))
            + (" (already included in NUBAN total)" if held["pool_in_nuban_total"] else ""))
        if held["pool_failure"]:
            self.stdout.write("        pool read   " + held["pool_failure"]
                              + (f" (HTTP {held['pool_http_status']})"
                                 if held["pool_http_status"] is not None else ""))
        if legacy_scope["legacy_funding_required"]:
            self.stdout.write("        Historical funding UNVERIFIED (bank balance/search contract pending)")
        if incomplete:
            self.stdout.write(f"        known assets ₦{held_total:,.2f} (incomplete)")
            reason = ("Historical funding balance is unverified" if legacy_scope["legacy_funding_required"]
                      else "one or more bank balances are unreadable")
            self.stdout.write(f"POSITION UNAVAILABLE — {reason}.")
        else:
            self.stdout.write(f"        total       ₦{held_total:,.2f}")
            self.stdout.write(
                f"POSITION {'+' if position >= 0 else '-'}₦{abs(position):,.2f} "
                f"({'surplus' if position >= 0 else 'SHORTFALL'})")

        breached = False
        if legacy_scope["legacy_funding_required"]:
            alert("settlement_report: Historical funding bank balance and transaction search are "
                  "unverified; no complete position can be stated", level="error", **legacy_scope)
            breached = True
        elif incomplete:
            # Not a solvency alert — an observability one. Say which rail.
            alert("settlement_report: unreadable rail — no complete position can be stated "
                  "until every rail reads", level="warning",
                  nuban_unreachable=held["nuban_unreachable"],
                  pool_readable=held["pool_balance"] is not None,
                  pool_failure=held["pool_failure"],
                  pool_http_status=held["pool_http_status"])
            breached = True

        # What the checked old differences (wallet/known_differences.py) account for.
        # The position itself is reported unchanged; only a gap beyond them pages.
        known_gap = self._known_unbacked + self._known_gap
        if known_gap and position is not None:
            self.stdout.write(f"        known differences account for ₦{known_gap:,.2f} of the gap")
        if position is not None and position < 0 and -position - max(known_gap, Decimal("0")) > max_shortfall:
            # Say how much of the gap is the unbacked wallets reported above, so
            # one cause does not read as two problems, and any gap BEYOND them
            # (money missing from accounts that do exist) stands out.
            cent = Decimal("0.01")
            unexplained = max(Decimal("0"), -position - unbacked).quantize(cent)
            explained = min(unbacked, -position).quantize(cent)
            alert("settlement_report: SHORTFALL — gross ledger including test balances exceeds assets",
                  level="error",
                  shortfall=str((-position).quantize(cent)), liability=str(owed["ledger_liability"].quantize(cent)),
                  held=str(held_total), incomplete=incomplete,
                  live_wallet_balance=str(owed["live_wallet_balance"].quantize(cent)),
                  test_wallet_balance=str(owed["test_wallet_balance"].quantize(cent)),
                  wallets_without_account_total=str(unbacked.quantize(cent)),
                  net_offset_elsewhere=str((unbacked - explained).quantize(cent)),
                  from_wallets_without_wema_account=str(explained),
                  unexplained=str(unexplained))
            breached = True
        elif position is not None and max_surplus is not None and position > max_surplus:
            alert("settlement_report: surplus above the configured ceiling — check for "
                  "debits that never reached a biller", level="warning",
                  surplus=str(position), ceiling=str(max_surplus),
                  vas_out_today=str(movement["vas_out"]))
            breached = True

        if breached and options["fail_on_breach"]:
            raise SystemExit(1)

    def _report_unbacked(self) -> Decimal:
        """A balance with no Wema account behind it is money no bank holds.

        Every such wallet is a settlement shortfall that no amount of
        reconciliation can close. New ones are refused at the source
        (wallet.services.assert_backed_credit); the ones that exist are named
        here with where their money came from and the reviewed command that
        resolves each (wallet.unbacked), and page while any remain.
        Returns the total, which the SHORTFALL line attributes.
        """
        from utility.alerts import alert
        from wallet.unbacked import summary_line, unbacked_wallets

        self._known_unbacked = Decimal("0")
        rows = unbacked_wallets()
        if not rows:
            return Decimal("0")
        known = known_differences()
        new = [r for r in rows if known.get(r["user_id"]) != r["balance"]]
        self._known_unbacked = total_known = sum(
            (r["balance"] for r in rows if r not in new), Decimal("0"))
        total = sum((r["balance"] for r in rows), Decimal("0"))
        self.stdout.write(f"UNBACKED {len(rows)} wallet(s) hold ₦{total:,.2f} with no Wema account")
        for r in rows:
            self.stdout.write("        " + summary_line(r))
        if new:
            alert("settlement_report: test balances excluded from live wallets, retained in gross ledger",
                  level="error", wallets=len(new), amount=str(total - total_known),
                  classification="test wallets",
                  wallet_detail=" | ".join(summary_line(r) for r in new))
        return total

    def _print_owed(self, owed, movement):
        self.stdout.write(f"OWED    ledger liability ₦{owed['ledger_liability']:,.2f} "
                          f"(stored balances ₦{owed['stored_liability'] - owed['archived_liability']:,.2f})")
        if owed["test_wallet_count"]:
            self.stdout.write(f"        live wallets ₦{owed['live_wallet_balance']:,.2f} | "
                              f"test funds ₦{owed['test_wallet_balance']:,.2f} "
                              f"({owed['test_wallet_count']} wallets). Gross ledger includes both.")
        if owed["archived_liability"]:
            self.stdout.write(f"        includes archived liability ₦{owed['archived_liability']:,.2f}; "
                              "excluded from active wallet balances, not settled or forgiven")
        self.stdout.write(
            f"LAST 24H in ₦{movement['funded_in']:,.2f} | bank out ₦{movement['bank_payouts_out']:,.2f} "
            f"| VAS out ₦{movement['vas_out']:,.2f} | internal ₦{movement['internal_transfers_out']:,.2f} "
            f"| other ₦{movement['other_out']:,.2f}")
