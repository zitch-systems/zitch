"""Ledger <-> BANK (Wema NUBAN) balance reconciliation — the EXTERNAL integrity check.

``integrity_check`` compares each wallet's stored balance against its own
append-only ledger (internal vs internal). This command goes one step further and
compares the ledger against what the BANK actually holds in the user's Wema NUBAN
(internal vs external) — the check that catches float leaks, double-credits, and
any drift between our books and the bank that a purely-internal check cannot see.

Direction matters, so the two are reported separately:

  * ledger > bank  — we think the user has MORE than their NUBAN holds. The
    dangerous direction (a double-credit, or a debit that never reached the bank).
    This PAGES via Sentry.
  * bank > ledger  — the NUBAN holds more than our books show. It can be a
    transient deposit between sweeps, but a six-hour reconciliation is too late
    to dismiss as harmless. It is escalated for operator review (rate-limited by
    the exact discrepancy), without ever changing a customer balance.

Read-only; safe to run any time. It only does work when Wema is LIVE — in
simulation/mock ``get_balance`` returns 0.00, which would flag every funded wallet
as diverging, so it no-ops there instead of flooding false positives. Schedule it
less often than the funding sweep (e.g. hourly/daily). ``--fail-nonzero`` exits 1
on ANY divergence beyond ``--tolerance`` or incomplete bank reads for cron/CI alerting.
"""
import logging
from decimal import Decimal, InvalidOperation
from time import monotonic

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError

from utility import wema
from utility.management.commands.reconcile_wema import rotate_wallets
from wallet.services import wallet_expected_balance, wema_provisioned_wallets
from wallet.funding_holds import reconciliation_scope
from wallet.known_differences import known_differences

log = logging.getLogger("wallet")

#: Seconds a run keeps asking the bank for balances. utility/schedule.py kills the job at
#: 900, and a killed run reports nothing it found: at a second and a half a balance, that
#: would be every run from about 600 customers on.
BUDGET_SECONDS = 720
#: The pk of the last wallet a run read before its time was up. The next run starts with
#: the wallet after it.
CURSOR_KEY = "wema:reconcile-balances:cursor"


class Command(BaseCommand):
    help = ("Reconcile each Wema-provisioned wallet's ledger balance against the real "
            "NUBAN balance at the bank; escalate any non-zero divergence without "
            "changing money or payment state.")

    def add_arguments(self, parser):
        parser.add_argument(
            "--tolerance", default="0.00",
            help="Naira delta to treat as noise, e.g. rounding (default: 0.00).")
        parser.add_argument(
            "--fail-nonzero", action="store_true",
            help="Exit 1 on ANY divergence beyond tolerance (over or under), or an incomplete "
                 "bank read — for CI/manual audit.")
        parser.add_argument(
            "--fail-over", action="store_true",
            help="Legacy alias for the non-zero reconciliation gate: exit 1 on either "
                 "discrepancy direction or an incomplete bank read. It never changes a "
                 "customer balance or payment outcome.")
        parser.add_argument(
            "--budget-seconds", type=float, default=BUDGET_SECONDS,
            help=f"Stop reading balances after this many seconds and start the next run "
                 f"with the wallets left (default: {BUDGET_SECONDS}; 0 reads every wallet).")

    def handle(self, *args, **options):
        from utility.alerts import alert

        try:
            tolerance = Decimal(options["tolerance"])
        except (InvalidOperation, TypeError, ValueError):
            raise CommandError("Tolerance must be a finite nonnegative amount.") from None
        if not tolerance.is_finite() or tolerance < 0:
            raise CommandError("Tolerance must be a finite nonnegative amount.")

        legacy_scope = reconciliation_scope()
        if legacy_scope["legacy_funding_required"]:
            self.stdout.write(
                "Historical funding reconciliation INCOMPLETE: bank collection balance and "
                "transaction-search contract are unverified. Migrated wallets require "
                "manual reconciliation; they are not compared with old individual NUBANs.")
            alert("reconcile_balances: Historical funding reconciliation requires verified bank evidence",
                  level="error", **legacy_scope)

        # Only meaningful against live NUBANs. In simulation/mock, get_balance
        # returns 0.00 for everyone, which would mark every funded wallet as
        # diverging — so no-op with a clear message instead of paging noise.
        if not wema.wema_live():
            self.stdout.write("reconcile_balances: Wema not live (" + ", ".join(wema.not_live_reasons())
                              + ") — no real NUBAN balances to compare. Skipping.")
            if legacy_scope["legacy_funding_required"] and (options["fail_over"] or options["fail_nonzero"]):
                raise SystemExit(1)
            return

        checked = 0
        unreachable = 0
        unreachable_users = []
        failed_read_statuses = []
        over = []   # ledger > bank  (dangerous — float risk)
        under = []  # bank > ledger  (operator review; no automatic correction)
        # A migrated wallet can contain historical credits and late legacy credits.
        # Exact asset attribution is not established by its aggregate balance.
        # Preserve the independent legacy history sweep; this comparison must
        # fail as incomplete rather than invent a ledger-over-bank discrepancy.
        from wallet.partnership import legacy_funding_blockers
        budget, started, deferred, last = options["budget_seconds"], monotonic(), 0, None
        try:
            resume_after = cache.get(CURSOR_KEY)
        except Exception:  # noqa: BLE001 - without the cache, start from the first wallet
            resume_after = None
        wallets = rotate_wallets(wema_provisioned_wallets().select_related("user"), resume_after)
        for position, w in enumerate(wallets):
            if position and budget and monotonic() - started >= budget:
                deferred = len(wallets) - position
                break
            last = w.pk
            if legacy_funding_blockers(w.user):
                continue
            checked += 1
            res = wema.get_balance(w.account_number)
            bank = res.get("balance_naira") if res.get("success") else None
            if bank is None:
                unreachable += 1
                unreachable_users.append(w.user_id)
                failed_read_statuses.append((res.get("diagnostic") or {}).get("http_status"))
                continue
            ledger = wallet_expected_balance(w.user_id)
            delta = ledger - bank  # +ve => ledger exceeds bank
            row = {"user": w.user_id, "ledger": str(ledger), "bank": str(bank), "delta": str(delta)}
            if delta > tolerance:
                over.append(row)
            elif -delta > tolerance:
                under.append(row)

        try:
            if deferred:
                cache.set(CURSOR_KEY, last, timeout=None)
            else:
                cache.delete(CURSOR_KEY)
        except Exception:  # noqa: BLE001
            log.warning("reconcile_balances_cursor_unavailable")

        from whatsapp.ops import record_audit
        record_audit("recon.balance_check", actor_type="system",
                     after={**legacy_scope, "wallets": checked, "unreachable": unreachable,
                            "deferred": deferred,
                            "tolerance": str(tolerance),
                            "ledger_over_bank": len(over), "bank_over_ledger": len(under),
                            "over_sample": over[:25], "under_sample": under[:25]})

        # Old differences someone already checked are printed and audited, not emailed.
        known = known_differences()

        def is_known(row):
            return known.get(row["user"]) == Decimal(row["delta"])

        for row in over:
            self.stderr.write(f"OVER  user={row['user']} ledger={row['ledger']} "
                              f"bank={row['bank']} delta=+{row['delta']}"
                              + (" (known)" if is_known(row) else ""))
        for row in under:
            self.stdout.write(f"under user={row['user']} ledger={row['ledger']} "
                              f"bank={row['bank']} delta={row['delta']}"
                              + (" (known)" if is_known(row) else ""))

        # Ledger exceeding bank is an immediate float risk. Bank exceeding
        # ledger is not safe to ignore either once it survives to this
        # six-hour job: it can be a missed funding credit or other provenance
        # break. Both incidents only alert; neither branch changes money,
        # refunds, or resolves a pending transaction.
        new_over = [row for row in over if not is_known(row)]
        new_under = [row for row in under if not is_known(row)]
        if new_over:
            users = ",".join(str(row["user"]) for row in new_over[:10])
            alert("reconcile_balances: ledger exceeds bank NUBAN balance (possible float leak "
                  "or double-credit)", level="error",
                  wallets=checked, over=len(new_over), sample=new_over[:10],
                  # The usual cause has been a charge the bank took that Zitch never
                  # recorded (stamp duty, SMS alerts). Name the way to find and post it.
                  next=(f"read the bank's debits: python manage.py reconciliation_evidence "
                        f"--user-ids {users}; post charges Zitch never recorded with "
                        f"post_statement_correction --kind bank-charges (dry run first)"))
        if new_under:
            from utility.reconciliation import alert_due
            fingerprint = [
                f"{row['user']}:{row['ledger']}:{row['bank']}"
                for row in new_under
            ]
            if alert_due("balance-bank-over-ledger", fingerprint):
                users = ",".join(str(row["user"]) for row in new_under[:10])
                alert("reconcile_balances: bank NUBAN balance exceeds ledger; "
                      "operator provenance review required and no correction was applied",
                      level="error", wallets=checked, under=len(new_under), sample=new_under[:10],
                      # This alert repeated for days with no way forward in the
                      # email (user 29, Dec 2026). Name the evidence to read.
                      next=(f"read the bank statement next to the ledger: python manage.py "
                            f"reconciliation_evidence --user-ids {users}. Bank above ledger is "
                            f"a deposit Zitch never recorded, or a debit Zitch recorded that "
                            f"the bank never took (e.g. a purchase the bank refused); nothing "
                            f"is corrected automatically"))
        # Total outage (every balance read failed) is its own signal.
        if checked and unreachable == checked:
            from utility.reconciliation import bank_read_failure_summary
            cause, statuses = bank_read_failure_summary(failed_read_statuses)
            alert(f"reconcile_balances: all {checked} NUBAN balance reads failed — {cause}",
                  level="error", wallets=checked, http_status_counts=statuses)
        elif unreachable:
            # A partial failure used to be visible only as a bare exit code: the
            # wallets it skipped were never compared, so a real divergence on one
            # of them stayed hidden until a run happened to read it. Name them.
            from utility.reconciliation import alert_due
            if alert_due("balance-unreadable", [str(u) for u in unreachable_users]):
                alert(f"reconcile_balances: {unreachable} of {checked} NUBAN balance reads "
                      f"failed; those wallets were not compared this run", level="warning",
                      wallets=checked, unreachable=unreachable,
                      sample=unreachable_users[:25],
                      next="nothing to correct; if the same wallets keep failing, check "
                           "their account numbers with Wema")

        self.stdout.write(
            f"Balance recon: {checked} wallet(s), {len(over)} over / {len(under)} under / "
            f"{unreachable} unreachable (tolerance {tolerance})"
            + (f"; time was up, {deferred} left for the next run" if deferred else ""))
        incomplete = unreachable > 0 or legacy_scope["legacy_funding_required"]
        if ((incomplete or over or under)
                and (options["fail_over"] or options["fail_nonzero"])):
            raise SystemExit(1)
