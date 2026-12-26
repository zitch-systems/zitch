"""Reconcile inbound Wema/ALAT funding, payouts and VAS settlement.

Authenticated transaction notifications can prompt history checks. This scheduled
sweep recovers missed notifications and unresolved provider results:

1. FUNDING (credits): a bank transfer into a user's Wema NUBAN is confirmed from
   authenticated history. This sweeps each Wema-provisioned wallet's transaction history over a
   recent window and credits every inbound (``creditType == "Credit"``) deposit —
   idempotent on Wema's ``referenceId`` (stored under a ``WEMA-CR-`` ledger key), so
   re-polling the same window never double-credits.

2. PAYOUTS (settlement): a Wema transfer returned PENDING/PROCESSING has no
   disbursement webhook to settle it. This polls
   confirm_transfer_status for each PENDING bank payout and settles (SUCCESS) or
   reverses (FAILED) it — the settlement safety net behind the payout flow. Only runs when
   Wema is the payout rail.

3. VAS (settlement): an airtime/data/bill purchase that answered PROCESSING has no
   delivery webhook either. This requeries each PENDING VAS debit through
   providers.vas_requery and settles or refunds it. It is the ONLY automated
   settlement path for VAS -- this cron absorbed it when the retired rail's own
   sweep was deleted -- which is why the retired-rail guard lives inside
   vas_requery rather than at a call site, and why a purchase that could never be
   settled is refused at the point of sale instead (providers.vas_can_settle).

Schedule frequently (see render.yaml); each phase only does work when Wema
is the relevant rail, so it's harmless otherwise.
"""
import logging
import os
import secrets
from datetime import timedelta
from time import monotonic

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from utility import wema
from utility.providers import vas_requery
from utility.reconciliation import alert_due, claim_status_lookup, recorded_vas_outcome
from wallet.known_differences import known_differences
from wallet.models import Wallet, WemaFaceSession, WemaProvisioningAttempt
from wallet.reconciliation import reconcile_account_history
from wallet.services import (
    attach_existing_bank_account, pending_bank_payouts,
    pending_card_fundings,
    pending_vas_purchases, prepaid_meters_without_token, quarantined_bank_payouts,
    reverse_transfer,
    settle_or_refund, settle_payout,
    unmatched_reversal_evidence, wema_provisioned_wallets,
)

log = logging.getLogger("wallet")

#: Set for an hour after the statement probe (which spelling of `to` reaches today).
HISTORY_PROBE_KEY = "wema:history-probe:recent"

#: The pk of the last wallet Phase 1 started before its time budget ran out.
#: The next run starts with the wallet after it, so the tail of the list is never
#: starved by a slow head. Cleared once a run gets through every wallet.
PHASE1_CURSOR_KEY = "wema:reconcile:phase1-cursor"

#: Seconds Phases 0 and 1 (account recovery and the per-wallet statement sweep)
#: may use before the run moves on to settlement. utility/schedule.py kills the
#: whole job at 480s; without a budget, a slow bank or a growing wallet count
#: kept payouts and VAS purchases from ever being settled or refunded, and the
#: stuck-payout/VAS alerts from ever firing. A wallet already started is
#: finished, so leave headroom for one wallet's worth of bank calls.
DEFAULT_PHASE1_BUDGET_SECONDS = 180


def phase1_budget_seconds(value=None) -> float:
    """The Phase 0/1 time budget: the option, else the setting/env, else 180s."""
    for raw in (value,
                getattr(settings, "WEMA_RECONCILE_PHASE1_BUDGET_SECONDS", None),
                os.environ.get("WEMA_RECONCILE_PHASE1_BUDGET_SECONDS")):
        if raw in (None, ""):
            continue
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return seconds
    return float(DEFAULT_PHASE1_BUDGET_SECONDS)


def rotate_wallets(wallets, after_pk):
    """Wallets in pk order, starting with the first one after ``after_pk``.

    Deterministic, and a run cut short by the budget resumes where it stopped
    instead of re-reading the same head of the list every time.
    """
    if hasattr(wallets, "order_by"):
        wallets = wallets.order_by("pk")
    wallets = list(wallets)
    if after_pk is None:
        return wallets
    for index, wallet in enumerate(wallets):
        if wallet.pk > after_pk:
            return wallets[index:] + wallets[:index]
    return wallets


def coverage_review_context(rows) -> dict:
    """What the statement-coverage alert needs so a person can act on it.

    ``rows`` holds (wallet id, user id, error code) for each blocked wallet. The
    alert used to carry only a count ("wallets=1"), and it repeated every six
    hours for days with no way to tell from the email who was held or how to
    clear it.
    """
    rows = sorted(set(rows))
    review = sorted({user for _, user, code in rows if code == "history_opening_review"})
    other = sorted({user for _, user, code in rows if code != "history_opening_review"})
    steps = []
    for user in review[:5]:
        steps.append(
            f"User {user}: the account's opening balance is not yet proven, so spending "
            f"is held. Run `python manage.py approve_opening_balance --user-id {user} "
            f"--operator-reference \"<who checked, and against what>\"`. It is a dry run; "
            f"add --apply only when it reports that the Wema balance equals the ledger. "
            f"If they differ, run `python manage.py reconciliation_evidence --user-ids "
            f"{user}` to find the difference first.")
    if other:
        ids = ",".join(str(user) for user in other[:20])
        steps.append(
            f"User(s) {ids}: statement coverage is incomplete and is retried every run. "
            f"If this alert repeats, run `python manage.py reconciliation_evidence "
            f"--user-ids {ids}` to put the bank statement next to the ledger.")
    return {
        "blocked": "; ".join(f"wallet {wallet} (user {user}): {code}"
                             for wallet, user, code in rows[:20]),
        "next_step": " ".join(steps),
        # A newly blocked wallet is a new incident and is emailed at once; the
        # same set of wallets is emailed again only after the usual window.
        "dedupe": "statement-coverage:" + ",".join(str(wallet) for wallet, _, _ in rows),
    }


class Command(BaseCommand):
    help = "Reconcile Wema inbound deposits and unresolved payout/VAS settlement."

    def add_arguments(self, parser):
        parser.add_argument(
            "--fail-incomplete", action="store_true",
            default=getattr(settings, "WEMA_RECONCILE_FAIL_INCOMPLETE", False),
            help="Exit nonzero after completing all phases if coverage, recovery or settlement needs review.",
        )
        parser.add_argument(
            "--lookback-days", type=int, default=2,
            help="Overlap days after durable statement coverage (default: 2). Missing older days are recovered.",
        )
        parser.add_argument(
            "--payout-older-than-minutes", type=int, default=2,
            help="Only settle payouts at least this old (default: 2).",
        )
        parser.add_argument(
            "--account-recovery-limit", type=int, default=20,
            help="Maximum recent async account creations to recover per run (default: 20).",
        )
        parser.add_argument(
            "--phase1-budget-seconds", type=float, default=None,
            help="Seconds account recovery and the deposit sweep may use before "
                 "settlement runs (default: WEMA_RECONCILE_PHASE1_BUDGET_SECONDS or 180). "
                 "Wallets not reached are swept first on the next run.",
        )

    def handle(self, *args, **options):
        # A crashed reconcile cron is the single thing you most want paged: it is
        # the recovery path for missed notifications and pending results. Silent
        # failure can leave deposits uncredited and payouts unresolved. Capture + re-raise so both
        # Sentry and the platform's nonzero-exit alerting fire.
        from utility.alerts import alert
        try:
            self._run(**options)
        except Exception:  # noqa: BLE001 — observability wrapper; original error re-raised
            alert("reconcile_wema: run crashed", level="fatal", exc=True)
            raise

    def _run(self, **options):
        """Run reconciliation once across all processes and services.

        The scheduled Wema cron owns reconciliation in production. A WhatsApp
        worker may call this only through the explicit local/test override, so
        PostgreSQL advisory locks still provide a database-backed guard even when
        a Render service is missing or miswired to Redis; cache locking remains
        the fallback for local/test databases.
        """
        lock_key = "zitch:money-reconcile:lock"
        db_cursor = None
        lock_token = None
        acquired = False
        try:
            if connection.vendor == "postgresql":
                db_cursor = connection.cursor()
                db_cursor.execute(
                    "SELECT pg_try_advisory_lock(hashtext(%s))", [lock_key])
                acquired = bool(db_cursor.fetchone()[0])
            else:
                lock_token = secrets.token_urlsafe(16)
                acquired = cache.add(lock_key, lock_token, timeout=90)
        except Exception as exc:  # noqa: BLE001 - fail closed for money safety
            if db_cursor is not None:
                try:
                    db_cursor.close()
                except Exception:  # noqa: BLE001 - cleanup must not mask the result
                    pass
            # A lock backend outage must make the cron fail visibly. Returning
            # here makes Render report a successful run while no reconciliation
            # happened, which can leave deposits and settlements waiting until
            # the next scheduled attempt. Do not expose backend/provider details
            # in the command diagnostic.
            raise CommandError("reconcile_wema: distributed lock unavailable") from exc
        if not acquired:
            if db_cursor is not None:
                try:
                    db_cursor.close()
                except Exception:  # noqa: BLE001 - cleanup must not mask the result
                    pass
            self.stdout.write("Wema reconcile: skipped; another reconciliation is running")
            return
        try:
            return self._run_unlocked(**options)
        finally:
            try:
                if db_cursor is not None:
                    db_cursor.execute(
                        "SELECT pg_advisory_unlock(hashtext(%s))", [lock_key])
                    # Close the cursor the advisory lock was taken on. Without
                    # this the cron leaks one cursor per run, and a long-lived
                    # caller (the worker, if WHATSAPP_WORKER_RECONCILE is ever
                    # turned back on) leaks one every reconciliation.
                    db_cursor.close()
                elif lock_token is not None and cache.get(lock_key) == lock_token:
                    # The cache fallback is used by local/test databases. Keep
                    # ownership checking on release to reduce accidental removal
                    # of an expired lock that was acquired by another process.
                    # GET followed by DELETE is not atomic, so this fallback is
                    # not a distributed-lock guarantee; PostgreSQL advisory
                    # locking remains the cross-host safety mechanism.
                    cache.delete(lock_key)
            except Exception:  # noqa: BLE001 - cleanup must not mask the result
                pass
            finally:
                if db_cursor is not None:
                    try:
                        db_cursor.close()
                    except Exception:  # noqa: BLE001 - cleanup must not mask the result
                        pass

    def _run_unlocked(self, **options):
        started = monotonic()
        budget = phase1_budget_seconds(options.get("phase1_budget_seconds"))

        def over_budget():
            # Phases 0 and 1 only. Settlement (Phases 3 and 2) and the alerts
            # always run: they are what a killed run used to lose.
            return monotonic() - started >= budget

        today = timezone.localdate()
        # Without its own Wema channel id and wallet key this cron never reaches
        # the bank: every history read below comes back unconfigured in
        # microseconds, and that was reported as "Wema unreachable or auth
        # rejected" (2026-11-12/13: a day of uncredited deposits with the cause
        # hidden). Name the missing setting (codes only, never a value) where
        # operators look first.
        not_live = [] if wema.wema_live() else wema.not_live_reasons()
        if not_live:
            self.stderr.write(
                "reconcile_wema: Wema not live in this environment ("
                + ", ".join(not_live) + "); deposits cannot be detected until this "
                "service has the same Wema credentials as the API")

        # Phase 0 — recover NUBANs whose asynchronous Account Creation callback
        # was delayed or missed. Wema's OTP and face endpoints can return PENDING:
        # account generation completes later, and the documented callback is the
        # normal delivery path. A lost callback must not leave a verified customer
        # permanently numberless or make them disclose their BVN again.
        #
        # Only sessions that prove an account-creation attempt are eligible. This
        # avoids probing every verified customer forever, bounds gateway traffic,
        # and never needs the raw BVN/NIN (which we deliberately do not retain).
        recovery_limit = max(0, min(int(options["account_recovery_limit"]), 100))
        recovery_since = timezone.now() - timedelta(
            days=max(1, int(getattr(settings, "WEMA_ACCOUNT_RECOVERY_DAYS", 7) or 7)))
        candidates = []
        candidate_users = set()

        def add_candidate(row):
            if len(candidates) >= recovery_limit or row.user_id in candidate_users:
                return
            wallet = Wallet.objects.filter(user_id=row.user_id).only("account_number").first()
            if wallet is not None and wallet.account_number:
                return
            candidate_users.add(row.user_id)
            candidates.append((
                row.user, row.identity_type, type(row).__name__, row.pk,
                row.updated.isoformat(),
            ))

        for session in (WemaFaceSession.objects
                        .filter(status=WemaFaceSession.VERIFIED,
                                updated__gte=recovery_since)
                        .select_related("user").order_by("-updated")[:recovery_limit]):
            add_candidate(session)
        remaining = max(0, recovery_limit - len(candidates))
        if remaining:
            for attempt in (WemaProvisioningAttempt.objects
                            .filter(status=WemaProvisioningAttempt.PENDING,
                                    updated__gte=recovery_since)
                            .select_related("user").order_by("-updated")[:remaining]):
                add_candidate(attempt)

        recovery_checked = 0
        recovery_skipped = 0
        recovered_accounts = 0
        recovery_failures = 0
        # Recovery work left for the next run because the budget ran out. Not a
        # failure: nothing was tried, so it is retried exactly like a
        # rate-limited candidate (recovery_skipped), which also does not fail.
        recovery_deferred = 0
        for user, identity_type, source, attempt_id, attempt_version in candidates:
            if over_budget():
                # Before the retry guard is claimed, so the next run tries it.
                recovery_deferred += 1
                continue
            # A successful face callback can precede the bank making its account
            # number available.  The old behaviour queried the account-details
            # endpoint on *every* reconciliation tick for the same customer.  That
            # both hammers the bank and makes an unrecoverable/failed provisioning
            # attempt look permanently pending.  One bounded retry window is enough;
            # a new customer-led verification creates a new session and is never
            # blocked by this guard.
            recovery_key = (
                f"partner-bank-account-recovery:{source}:{user.pk}:"
                f"{identity_type}:{attempt_id}:{attempt_version}"
            )
            try:
                fresh = cache.add(recovery_key, True, timeout=15 * 60)
            except Exception:  # noqa: BLE001 - never let it stop the credit sweep
                # Without the cache this retry guard cannot work, and an uncaught
                # error here ended the whole run before a single deposit was read.
                # Recovery waits for the next run; credits do not.
                fresh = False
                self.stderr.write("wema_account_recovery_skipped reason=cache_unavailable")
            if not fresh:
                recovery_skipped += 1
                continue
            recovery_checked += 1
            recovered, detail = attach_existing_bank_account(
                user, using_bvn=identity_type == WemaProvisioningAttempt.BVN)
            if recovered is not None and recovered.account_number:
                try:
                    cache.delete(recovery_key)
                except Exception:  # noqa: BLE001 - the key expires on its own
                    pass
                recovered_accounts += 1
                # Attaching an account is not evidence of OTP or identity verification.
                self.stdout.write(
                    f"wema_account_recovered user={user.id} source={source}")
                # Nobody is in the chat when the sweep attaches an account; without
                # this the customer is never told their number. Never raises.
                from wallet.services import notify_funding_account_reconnected
                notify_funding_account_reconnected(user)
            else:
                recovery_failures += 1
                self.stderr.write(
                    f"wema_account_recovery_pending user={user.id} source={source} "
                    f"detail={detail}")

        # Include accounts already attached by a callback whose name lookup failed.
        from wallet.identity import finish_accepted_identity

        identity_pending = 0
        for attempt in (WemaProvisioningAttempt.objects.filter(
                status=WemaProvisioningAttempt.PENDING,
                otp_verified_at__isnull=False,
                user__wallet__account_number__gt="")
                .order_by("otp_verified_at")[:recovery_limit]):
            if over_budget():
                recovery_deferred += 1
                continue
            try:
                if finish_accepted_identity(attempt) not in {"verified", "ignored"}:
                    identity_pending += 1
            except Exception:  # noqa: BLE001 — one identity must not stop credits
                identity_pending += 1
                log.exception("wema_identity_completion_retry_failed attempt=%s", attempt.pk)

        # Phase 1 — inbound funding credits.
        scanned = 0
        credited = 0
        fetch_failures = 0
        failed_read_statuses = []
        history_blocked = 0
        # (wallet id, user id, error code) of each blocked wallet, so the alert
        # names who is affected and which command clears it, not just a count.
        history_blocked_rows = []
        history_backlog = 0
        history_windows = 0
        pnd_lifted = 0
        pnd_failures = 0
        address_checks = 0
        addresses_verified = 0
        address_failures = 0
        pending_address_wallets = set(Wallet.objects.filter(
            user__address_verification_pending=True).values_list("pk", flat=True))
        shape_logged = False

        def log_history_shape(row):
            nonlocal shape_logged
            if not shape_logged:
                self.stdout.write(f"transhistoryV2 row shape (field names only, "
                                  f"once per run): {sorted(row.keys())}")
                shape_logged = True

        window_logged = False

        def log_history_window(digest):
            # Counts and dates only. The newest row's date is the check that the
            # statement includes today: a day behind means deposits are waiting
            # for midnight.
            nonlocal window_logged
            if not window_logged:
                self.stdout.write(
                    "transhistoryV2 window (once per run): "
                    f"to={digest['to_form']} rows={digest['rows']} "
                    f"credits={digest['credits']} newest={digest['newest']} today={today}")
                window_logged = True

        def probe_due():
            # The spelling the probe finds is remembered for six hours, so once an
            # hour is plenty. Every run would add six statement requests, which on
            # a five-minute schedule is over 1,700 a day for one account.
            try:
                return bool(cache.add(HISTORY_PROBE_KEY, True, timeout=3600))
            except Exception:  # noqa: BLE001 - probe anyway when the cache is down
                return True

        def probe_history(wallet):
            # One account, every spelling of `to`, at most once an hour: which of
            # them returns today's rows. The reads that follow use the best one.
            try:
                found = wema.probe_history_to_forms(
                    wallet.account_number, (today - timedelta(days=1)).isoformat(),
                    today.isoformat())
            except Exception:  # noqa: BLE001 - a diagnostic must not stop the sweep
                log.exception("wema_history_probe_failed wallet=%s", wallet.pk)
                found = []
            if not any(entry.get("ok") for entry in found):
                try:
                    cache.delete(HISTORY_PROBE_KEY)   # nothing learned: probe next run
                except Exception:  # noqa: BLE001
                    pass
            for entry in found:
                self.stdout.write(
                    "transhistoryV2 probe: "
                    f"to={entry['form']} ok={entry['ok']} http={entry['http_status']} "
                    f"rows={entry['rows']} credits={entry['credits']} "
                    f"newest={entry['newest'] or 'none'} "
                    f"({entry.get('newest_transaction_date') or '-'}; "
                    f"{entry.get('newest_kind') or '-'}) today={today}"
                    f"{' <- used' if entry.get('chosen') else ''}")

        # Where each product's requests go from this cron, and with which key.
        # Compare with partnership_diagnostics on the API: the same fingerprint
        # means the same key, a different host or fingerprint means different config.
        try:
            self.stdout.write(f"wema connection: {wema.connection_summary()}")
        except Exception:  # noqa: BLE001 - a diagnostic must not stop the sweep
            log.exception("wema_connection_report_failed")

        try:
            resume_after = cache.get(PHASE1_CURSOR_KEY)
        except Exception:  # noqa: BLE001 - start from the first wallet instead
            resume_after = None
        wallets = rotate_wallets(wema_provisioned_wallets(), resume_after)
        wallets_deferred = 0
        last_started = None
        for position, wallet in enumerate(wallets):
            if over_budget():
                wallets_deferred = len(wallets) - position
                break
            last_started = wallet.pk
            scanned += 1
            if scanned == 1 and probe_due():
                probe_history(wallet)
            if wallet.pk in pending_address_wallets:
                from wallet.address_verification import refresh_address_verification

                address_checks += 1
                try:
                    if refresh_address_verification(wallet.user, wallet=wallet):
                        addresses_verified += 1
                except Exception:
                    address_failures += 1
                    log.exception("wema_address_retry_failed wallet=%s", wallet.pk)
            # Account creation and PND lifting are separate bank calls. A transient
            # failure in the second must not permanently strand outgoing funds.
            if not wallet.pnd_lifted:
                try:
                    pnd = wema.lift_debit_restriction(wallet.account_number)
                    if pnd.get("success"):
                        wallet.pnd_lifted = True
                        wallet.save(update_fields=["pnd_lifted", "updated"])
                        pnd_lifted += 1
                    else:
                        pnd_failures += 1
                        self.stderr.write(
                            f"wema_pnd_lift_retry_failed wallet={wallet.pk} "
                            f"attempts={wema.describe_pnd_attempts(pnd.get('attempts'))}")
                except Exception:
                    pnd_failures += 1
                    log.exception("wema_pnd_retry_failed wallet=%s", wallet.pk)
            try:
                res = reconcile_account_history(
                    wallet, today=today, overlap_days=options["lookback_days"],
                    on_shape=log_history_shape, on_window=log_history_window,
                    deadline=started + budget)
            except Exception:
                # Preserve retry coverage and continue other wallets/settlement
                # phases. The durable report and nonzero exit still expose this.
                fetch_failures += 1
                failed_read_statuses.append(None)
                log.exception("wema_history_retry_failed wallet=%s", wallet.pk)
                continue
            credited += res["credited"]
            history_windows += res["windows"]
            if res["backlog"]:
                history_backlog += 1
            if res["fetch_failed"]:
                fetch_failures += 1
                diag = res.get("diagnostic") or {}
                failed_read_statuses.append(diag.get("http_status"))
                self.stderr.write(
                    "wema_history_fetch_failed "
                    f"wallet={wallet.pk} "
                    f"http_status={diag.get('http_status')} "
                    f"gateway_status_code={diag.get('gateway_status_code')} "
                    f"gateway_code={diag.get('gateway_code')} "
                    f"gateway_successful={diag.get('gateway_successful')} "
                    f"error_code={res['error_code']}"
                )
                continue
            if res["error_code"]:
                history_blocked += 1
                history_blocked_rows.append((wallet.pk, wallet.user_id, res["error_code"]))
                self.stderr.write(
                    f"wema_history_coverage_blocked wallet={wallet.pk} "
                    f"error_code={res['error_code']}")

        if wallets_deferred or recovery_deferred:
            elapsed = monotonic() - started
            message = (
                f"wema_reconcile_budget_exhausted elapsed={elapsed:.0f}s budget={budget:.0f}s "
                f"wallets_deferred={wallets_deferred} wallets_swept={scanned} "
                f"recovery_deferred={recovery_deferred}; settlement continues and "
                f"deferred wallets are swept first next run")
            self.stderr.write(message)
            log.warning(message)
        try:
            if wallets_deferred and last_started is not None:
                cache.set(PHASE1_CURSOR_KEY, last_started, timeout=7 * 24 * 3600)
            elif not wallets_deferred and wallets:
                # A full pass: the next run starts from the first wallet again.
                cache.delete(PHASE1_CURSOR_KEY)
        except Exception:  # noqa: BLE001 - rotation is best effort
            log.warning("wema_reconcile_cursor_unavailable")

        # Phases 3 and 2 stay AFTER Phase 1 instead of moving ahead of it: the
        # deposit sweep can apply bank-return credits for payouts (reversal
        # evidence / quarantine), and the alerts below should see this run's
        # result. The budget above is what guarantees settlement still runs.
        #
        # Phase 3 - settle PENDING partner-bank VAS purchases. These are customer
        # debits whose provider response timed out or returned "processing"; the
        # same fast reconciler must resolve them so airtime/data/bill purchases do
        # not sit as Pending while the wallet has already been debited.
        vas_seen = 0
        vas_settled = 0
        vas_refunded = 0
        vas_still_pending = 0
        vas_status_failures = 0
        vas_cutoff = timezone.now() - timedelta(seconds=max(10, int(getattr(settings, "WEMA_VAS_REQUERY_AFTER_SECONDS", 10) or 10)))
        for txn in pending_vas_purchases(vas_cutoff):
            try:
                recorded = recorded_vas_outcome(txn)
                if recorded is None and not claim_status_lookup(txn):
                    continue
                vas_seen += 1
                meta = txn.meta or {}
                # Through providers.vas_requery, NOT wema.vas_status directly: this cron is
                # the only automated settlement path, so the retired-rail guard has to sit
                # on the route it actually takes. The row's meta is passed in because we
                # already hold it — no second query per row.
                res = recorded if recorded is not None else vas_requery(
                    txn.reference, meta, service=txn.service, created=txn.created)
                if res.get("pending"):
                    self.stdout.write(
                        "wema_vas_requery_pending "
                        f"ref={txn.reference} "
                        f"vas_type={meta.get('vas_type', '')} "
                        f"status={res.get('status', '')} "
                        f"message={res.get('message', '')}"
                    )
                if not res.get("success") and not res.get("pending") and not res.get("status"):
                    vas_status_failures += 1
                    continue
                outcome = settle_or_refund(txn, res)
                if outcome == "success":
                    vas_settled += 1
                elif outcome == "failed":
                    vas_refunded += 1
                else:
                    vas_still_pending += 1
            except Exception:
                vas_status_failures += 1
                log.exception("wema_bill_retry_failed transaction=%s", txn.pk)

        # Phase 2 — settle PENDING payouts. Always runs, like Phase 3: an archived
        # or paused partnership stops NEW payouts (payout_provider() then answers
        # "unavailable"), but transfers already sent still need their bank status
        # read, or their debits sit as Pending for good. Status reads are allowed
        # in archive mode (see providers.partnership_archived).
        settled = 0
        reversed_ = 0
        payouts_seen = 0
        status_failures = 0
        cutoff = timezone.now() - timedelta(minutes=max(0, options["payout_older_than_minutes"]))
        for txn in pending_bank_payouts(cutoff):
            try:
                if not claim_status_lookup(txn):
                    continue
                payouts_seen += 1
                transfer_meta = (txn.meta or {}).get("wema_transfer") or {}
                platform_reference = str(
                    transfer_meta.get("platform_reference") or "")
                st = wema.confirm_transfer_status(
                    txn.reference, platform_reference=platform_reference)
                status = (st.get("status") or "").upper()
                outcome = wema.classify_transfer_status(status, envelope_ok=True)
                if st.get("success") and outcome == "success":
                    if settle_payout(txn.reference) is not None:
                        settled += 1
                elif not st.get("pending") and outcome == "failed" and status:
                    # The status was read before the row lock; a success
                    # callback may have settled it since. Refund only a
                    # payout that is still pending.
                    if reverse_transfer(txn.reference, only_if_pending=True) is not None:
                        reversed_ += 1
                elif not st.get("pending") and not status:
                    status_failures += 1
                # Unknown/in-flight/unreachable: leave PENDING for the next run.
            except Exception:
                status_failures += 1
                log.exception("wema_payout_retry_failed transaction=%s", txn.pk)

        # Transfer fees follow their transfer. The payout state functions settle
        # them directly; this catches any route that resolved a transfer without
        # them (operator tooling, an older process during a rolling deploy).
        try:
            from wallet.transfer_fees import reconcile_transfer_fees

            fees = reconcile_transfer_fees()
            if fees["confirmed"] or fees["released"]:
                self.stdout.write(f"transfer_fees confirmed={fees['confirmed']} "
                                  f"released={fees['released']}")
        except Exception:  # noqa: BLE001 - fees retry on the next run
            log.exception("transfer_fee_reconcile_failed")

        from whatsapp.ops import record_audit
        record_audit("recon.wema_run", actor_type="system",
                     after={"wallets": scanned, "credited": credited,
                            "accounts_recovery_checked": recovery_checked,
                            "accounts_recovery_skipped": recovery_skipped,
                            "accounts_recovered": recovered_accounts,
                            "account_recovery_deferred": recovery_deferred,
                            "wallets_deferred": wallets_deferred,
                            "account_recovery_pending": recovery_failures,
                            "identity_completion_pending": identity_pending,
                            "payouts_settled": settled, "payouts_reversed": reversed_,
                            "vas_checked": vas_seen, "vas_settled": vas_settled,
                            "vas_refunded": vas_refunded,
                            "vas_pending": vas_still_pending,
                            "fetch_failures": fetch_failures, "status_failures": status_failures,
                            "vas_status_failures": vas_status_failures,
                            "history_windows": history_windows,
                            "history_blocked": history_blocked,
                            "history_backlog": history_backlog,
                            "address_checks": address_checks,
                            "address_failures": address_failures,
                            "addresses_verified": addresses_verified,
                            "pnd_lifted": pnd_lifted, "pnd_failures": pnd_failures})

        # Systemic-outage signal: individual transient failures are expected and
        # left PENDING for the next run, but when there was work to do and EVERY
        # gateway call failed, that's an auth/connectivity outage (not a quiet
        # no-op) — page it so "nothing is crediting" doesn't go unnoticed.
        from utility.alerts import alert
        # An account whose old difference was checked and left as it is keeps its
        # spending hold, but its opening review is not emailed every six hours.
        known = known_differences()
        new_blocked = [row for row in history_blocked_rows
                       if not (row[1] in known and row[2] == "history_opening_review")]
        if new_blocked:
            alert(
                "reconcile_wema: bank statement coverage or opening balance "
                "requires review; confirmed rows were applied, unresolved windows "
                "will be retried, and unknown opening balances cannot be spent",
                level="error", wallets=len(new_blocked),
                **coverage_review_context(new_blocked),
            )
        if scanned and fetch_failures == scanned:
            from utility.reconciliation import bank_read_failure_summary
            cause, statuses = bank_read_failure_summary(failed_read_statuses)
            if not_live:
                cause = "Wema not live in this environment (" + ", ".join(not_live) + ")"
            alert(f"reconcile_wema: all {scanned} wallet history fetches failed — "
                  f"{cause}; statement-based deposit checks unavailable",
                  level="error", wallets=scanned, http_status_counts=statuses,
                  not_live=",".join(not_live))
        # A payout stuck PENDING is invisible to every other control. It is a
        # pending DEBIT, so integrity_check counts it as owed, reconcile_balances
        # sees only the benign bank-over-ledger direction, and settlement_report
        # reads it as a surplus. Nothing anywhere says "this customer's money left
        # and never arrived", and the first signal is the customer complaining.
        #
        # Leaving an unrecognised status PENDING for the next run is right in the
        # minutes after a send and wrong after hours: by then the poller has had
        # dozens of attempts and is not going to resolve it on its own. This is
        # also the safety net under the settlement paths themselves, which is why
        # it is worth more than its frequency suggests.
        stuck_after = timedelta(hours=int(getattr(settings, "WEMA_PAYOUT_STUCK_HOURS", 2) or 2))
        stuck = list(pending_bank_payouts(timezone.now() - stuck_after)[:50])
        if stuck and alert_due("payout", [t.reference for t in stuck]):
            alert(f"reconcile_wema: {len(stuck)} bank payout(s) still PENDING after "
                  f"{stuck_after} - the customer is debited and the money has not "
                  f"settled or reversed; no other control reports this",
                  level="error", payouts=len(stuck),
                  references=[t.reference for t in stuck[:10]])

        # Reversal quarantines are a separate manual-review queue, not a flavour
        # of PENDING.  Some legitimate holds sit on payouts that had already
        # reached SUCCESS/FAILED before the returned credit appeared.  Remind on
        # every run (hourly de-duplicated) until an audited operator resolution
        # clears the durable marker; bank-history lookback expiry must not silence
        # the incident.
        quarantined = list(quarantined_bank_payouts()[:50])
        if quarantined and alert_due(
                "payout-quarantine", [t.reference for t in quarantined]):
            alert(
                f"reconcile_wema: {len(quarantined)} bank payout reversal "
                "quarantine(s) still require manual provenance review; no balance "
                "or payout status will change while the hold is active",
                level="error", payouts=len(quarantined),
                references=[t.reference for t in quarantined[:10]],
            )

        unmatched = list(unmatched_reversal_evidence()[:50])
        if unmatched and alert_due(
                "unmatched-reversal", [str(case.pk) for case in unmatched]):
            alert(
                f"reconcile_wema: {len(unmatched)} unmatched bank-return "
                "case(s) still require finance review; the provider rows are "
                "durably claimed and no customer balance was changed",
                level="error", cases=len(unmatched),
                evidence_ids=[case.pk for case in unmatched[:10]],
                references=[case.provider_reference for case in unmatched[:10]],
            )

        card_stuck_after = timedelta(
            hours=int(getattr(settings, "CARD_FUNDING_STUCK_HOURS", 2) or 2))
        card_stuck = list(pending_card_fundings(
            timezone.now() - card_stuck_after)[:50])
        if card_stuck and alert_due("card-funding", [t.reference for t in card_stuck]):
            alert(
                f"reconcile_wema: {len(card_stuck)} card funding attempt(s) still "
                f"unconfirmed after {card_stuck_after}; the wallet debit remains held "
                "until the issuer confirms whether the card was loaded",
                level="error", purchases=len(card_stuck),
                references=[t.reference for t in card_stuck[:10]],
            )

        # The same net under VAS, for the same reason and with the same blind spot:
        # a stuck airtime/data/bill purchase is a pending DEBIT, so every other
        # control reads it as benign (owed by integrity_check, bank-over-ledger by
        # reconcile_balances, surplus by settlement_report) and nobody is told the
        # customer paid for something that never arrived.
        #
        # It has a specific trigger now. ALAT answers a purchase with PROCESSING and
        # settles it only through a status check whose integer legend it does not
        # publish; on a deploy with no legend that row can never resolve, which is
        # why providers.vas_can_settle refuses such purchases up front. This alert is
        # the net under everything that got in before the refusal — the rows from the
        # retired rail included.
        # Reuses VTU_PURCHASE_STUCK_HOURS — the env var deploys already carry for this
        # exact threshold. It was left orphaned when the old VAS sweep was deleted.
        vas_stuck_after = timedelta(hours=int(getattr(settings, "VTU_PURCHASE_STUCK_HOURS", 2) or 2))
        vas_stuck = list(pending_vas_purchases(timezone.now() - vas_stuck_after)[:50])
        if vas_stuck and alert_due("vas", [t.reference for t in vas_stuck]):
            alert(f"reconcile_wema: {len(vas_stuck)} VAS purchase(s) still PENDING after "
                  f"{vas_stuck_after} - final delivery/payment outcome remains "
                  f"unconfirmed; reconciliation needs review",
                  level="error", purchases=len(vas_stuck),
                  references=[t.reference for t in vas_stuck[:10]],
                  # Only the bank's callback settles these. When it was lost, the
                  # operator settles the row on the customer's live bank balance.
                  next_step="python manage.py resolve_vas_purchase --reference <ref> "
                            "(dry run: shows the bank balance and any refused callback)")

        # A paid prepaid meter with no token is money spent on nothing the customer
        # can use: the token is what they type into the meter. The bank sends the
        # outcome, and possibly the token, in a callback after PayBill answers
        # "pending", so a purchase is given ten minutes before it is reported.
        # Reported for a day; nothing about the payment is changed.
        meters = prepaid_meters_without_token(timezone.now() - timedelta(minutes=10),
                                              since=timezone.now() - timedelta(hours=24))
        if meters and alert_due("meter-token", [t.reference for t in meters]):
            alert(f"reconcile_wema: {len(meters)} prepaid electricity purchase(s) paid with "
                  "no meter token recorded - check each purchase with its provider and send the token to the "
                  "customer", level="error", purchases=len(meters),
                  references=[t.reference for t in meters[:10]])

        # Never infer failure from age. Wema may have completed a payout even
        # when its status endpoint is unavailable or returns an unfamiliar value.
        # Such rows remain PENDING, are repeatedly queried, and stay covered by
        # the stuck-payout alert above until a terminal bank status is received.

        if payouts_seen and status_failures == payouts_seen:
            alert(f"reconcile_wema: all {payouts_seen} pending-payout status queries failed — "
                  f"settlement stalled", level="error", payouts=payouts_seen)

        self.stdout.write(
            f"Wema reconcile: accounts recovered {recovered_accounts}/"
            f"{recovery_checked} checked ({recovery_failures} still pending, "
            f"{recovery_skipped} rate-limited); "
            f"identity completion pending {identity_pending}; "
            f"{credited} credit(s) / {scanned} wallet(s), "
            f"{wallets_deferred} deferred to next run (budget), "
            f"recovery deferred {recovery_deferred}; "
            f"history windows {history_windows}, review {history_blocked}, "
            f"backlog {history_backlog}; "
            f"PND lifted {pnd_lifted}, retry failures {pnd_failures}; "
            f"payouts checked {payouts_seen}, settled {settled}, reversed {reversed_}; "
            f"VAS checked {vas_seen}, settled {vas_settled}, refunded {vas_refunded}, "
            f"still pending {vas_still_pending}")

        # Complete every settlement/alert phase before reporting an unhealthy
        # scheduled run. A successful process exit must not hide known gaps in
        # statement coverage or overdue money movements. Never infer a refund
        # or clear a financial hold just to make this operational signal green.
        # A full outage is already paged above (and fetch_failures is in this
        # list), so it fails the run only when no alert channel exists.
        if options.get("fail_incomplete") and any((
                fetch_failures, history_blocked, history_backlog, pnd_failures,
                recovery_failures, identity_pending, status_failures, vas_status_failures, address_failures,
                stuck, quarantined, unmatched, card_stuck, vas_stuck)):
            self.stderr.write("Wema reconcile: INCOMPLETE; financial review or provider recovery required.")
            raise SystemExit(1)
