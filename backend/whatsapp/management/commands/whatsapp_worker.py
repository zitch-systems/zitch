import hashlib
import json
import re
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import InterfaceError, OperationalError, close_old_connections, connections

from whatsapp.jobs import RollingWork, process_once
from whatsapp.providers import wa_live

#: Longest pause between attempts while the database is unreachable.
DB_RETRY_MAX_SECONDS = 30.0
#: An outage this long is emailed once. A routine restart (Render's database
#: maintenance on 10 December 2026 took under two minutes) is only logged.
DB_OUTAGE_ALERT_SECONDS = 300.0


class DatabaseOutage:
    """Ride out a database restart instead of exiting.

    On 10 December 2026 Render restarted the database for maintenance. The
    worker let the first OperationalError escape, exited, and was restarted five
    times into `migrate --check` against a database that was still down, while
    customers' messages waited. Now it closes its connections, waits 1, 2, 4 ...
    up to 30 seconds, tries again, and says so in the log; only an outage longer
    than five minutes is emailed, once.
    """

    def __init__(self, stderr, clock=time.monotonic):
        self.stderr = stderr
        self.clock = clock
        self.since = None
        self.failures = 0
        self.alerted = False

    def failed(self, exc) -> float:
        """Record a failed attempt; return the seconds to wait before the next."""
        now = self.clock()
        if self.since is None:
            self.since = now
        self.failures += 1
        try:
            connections.close_all()
        except Exception:  # noqa: BLE001 - a broken connection may not close cleanly
            pass
        delay = min(DB_RETRY_MAX_SECONDS, 2.0 ** min(self.failures - 1, 5))
        down = now - self.since
        # The exception's type only: its text can carry the database host.
        self.stderr.write(
            f"whatsapp_worker_database_unavailable failures={self.failures} "
            f"down_seconds={int(down)} retry_in={delay:g} error={type(exc).__name__}")
        if not self.alerted and down >= DB_OUTAGE_ALERT_SECONDS:
            self.alerted = True
            try:
                from utility.alerts import alert

                alert("The WhatsApp worker cannot reach the database: chat replies and "
                      "transaction alerts are waiting until it is back",
                      level="error", minutes_down=int(down // 60),
                      error=type(exc).__name__, dedupe="whatsapp-worker-database")
            except Exception:  # noqa: BLE001 - alerting must never stop the retry
                pass
        return delay

    def recovered(self) -> None:
        if self.since is None:
            return
        self.stderr.write(
            f"whatsapp_worker_database_recovered failures={self.failures} "
            f"down_seconds={int(self.clock() - self.since)}")
        self.since, self.failures, self.alerted = None, 0, False


def _local_flow_digest():
    try:
        asset = Path(__file__).resolve().parents[2] / "flow_assets" / "pin_flow.json"
        document = json.loads(asset.read_bytes())
        return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    except (OSError, ValueError, TypeError):
        return "unreadable"


def _dispatch_alerts_until_stopped(stop, interval, concurrency, stderr):
    from wallet.alerts import _dispatch_alert, pending_alert_delivery_ids

    def dispatch(pk):
        close_old_connections()
        try:
            return _dispatch_alert(pk)
        finally:
            close_old_connections()

    in_flight = {}
    try:
        with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="transaction-alert") as pool:
            while not stop.is_set():
                for pk, future in list(in_flight.items()):
                    if future.done():
                        del in_flight[pk]
                        if future.exception() is not None:
                            stderr.write("transaction alert dispatch failed; outbox recovery remains active")
                try:
                    available = concurrency - len(in_flight)
                    if available:
                        close_old_connections()
                        for pk in pending_alert_delivery_ids(limit=available, exclude=in_flight):
                            in_flight[pk] = pool.submit(dispatch, pk)
                except Exception:
                    stderr.write("transaction alert outbox lookup failed; retrying")
                stop.wait(interval)
    finally:
        connections.close_all()


def _check_scheduler():
    try:
        close_old_connections()
        from utility.watchdog import check_scheduler

        check_scheduler()
    except Exception:  # noqa: BLE001 - the watchdog must never stop the worker
        pass
    finally:
        connections.close_all()


class Command(BaseCommand):
    help = "Process durable WhatsApp messages and retry terminal transaction alerts."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--batch-size", type=int, default=20)
        parser.add_argument("--poll-seconds", type=float, default=1.0)
        parser.add_argument(
            "--settlement-interval-seconds",
            type=float,
            default=10.0,
            help="Run money reconciliation in the background at this interval.",
        )
        parser.add_argument(
            "--account-repair-interval-seconds",
            type=float,
            default=30.0,
            help="Read back missing partner-bank funding accounts at this interval.",
        )
        parser.add_argument(
            "--alert-retry-interval-seconds",
            type=float,
            default=settings.WHATSAPP_ALERT_RETRY_INTERVAL_SECONDS,
            help="Check the transaction alert outbox at this interval.",
        )
        parser.add_argument(
            "--alert-retry-lookback-days",
            type=int,
            default=int(getattr(settings, "WHATSAPP_ALERT_RETRY_LOOKBACK_DAYS", 2)),
            help="Legacy option. Alerts remain queued regardless of transaction age.",
        )
        parser.add_argument(
            "--alert-retry-limit",
            type=int,
            default=int(getattr(settings, "WHATSAPP_ALERT_RETRY_LIMIT", 50)),
            help="Upper bound on concurrent alert sends, capped at eight.",
        )

    def handle(self, *args, **options):
        # A misconfigured production worker must never consume commands, execute
        # money movement and then discover that it cannot send the receipt. Local
        # sandbox/test runs remain supported for deterministic E2E verification.
        if not getattr(settings, "DEBUG", False) and not getattr(settings, "TESTING", False):
            if not wa_live():
                raise CommandError("Production WhatsApp worker requires WHATSAPP_MODE=live")
            if not getattr(settings, "WHATSAPP_QUEUE_KEY", ""):
                raise CommandError("Production WhatsApp worker requires WHATSAPP_QUEUE_KEY")

        from common.memory import return_large_buffers

        return_large_buffers()
        selected = str((getattr(settings, "WHATSAPP_FLOW", {}) or {}).get("FLOW_ID") or "")
        selected = selected if re.fullmatch(r"[0-9]{1,40}", selected) else "unset"
        # Evidence from the running worker, not only an API candidate build.
        # No Graph calls, phone/channel identifiers, keys or tokens are logged.
        self.stdout.write(f"whatsapp_worker_flow flow_id={selected} contract_sha256={_local_flow_digest()}")
        self.stdout.flush()

        stopped = threading.Event()
        reconcile_lock = threading.Lock()
        account_repair_lock = threading.Lock()
        credit_poll_lock = threading.Lock()
        expected_deposit_lock = threading.Lock()

        def stop(*_args):
            stopped.set()

        def reconcile_money():
            # This is the safety net for missed bank callbacks. Keep this pass out
            # of the message-processing loop so a slow provider request cannot
            # delay customer replies. The lock prevents a slow pass and the next
            # tick from running concurrently and double-applying a credit.
            if not reconcile_lock.acquire(blocking=False):
                return
            try:
                close_old_connections()
                from utility.management.commands.reconcile_wema import Command as WemaCommand

                WemaCommand()._run(
                    lookback_days=2,
                    payout_older_than_minutes=2,
                    account_recovery_limit=0,
                )
            except Exception:  # noqa: BLE001 - reconciliation retries on next tick
                self.stderr.write("background money reconciliation failed; retrying")
            finally:
                connections.close_all()
                reconcile_lock.release()

        def repair_accounts():
            # A verified BVN with no returned NUBAN is a provider-side partial
            # completion, not a reason to ask the customer for their BVN again.
            # This only performs the safe read-back/attach operation and is
            # serialized so a slow provider cannot make overlapping requests.
            if not account_repair_lock.acquire(blocking=False):
                return
            try:
                close_old_connections()
                from wallet.services import repair_missing_funding_accounts

                repair_missing_funding_accounts(limit=20)
            except Exception:  # noqa: BLE001 - retry on the next scheduled pass
                self.stderr.write("background partner-bank account repair failed; retrying")
            finally:
                connections.close_all()
                account_repair_lock.release()

        def poll_recent_credits():
            if not credit_poll_lock.acquire(blocking=False):
                return
            try:
                close_old_connections()
                from wallet.reconciliation import poll_recent_wema_credits

                poll_recent_wema_credits(credit_poll_interval)
            except Exception:
                self.stderr.write("Wema recent-credit check failed; retrying")
            finally:
                connections.close_all()
                credit_poll_lock.release()

        def poll_expected_deposits():
            # Accounts whose owner was just shown how to pay in. Cheap when there
            # are none: one cache read.
            if not expected_deposit_lock.acquire(blocking=False):
                return
            try:
                close_old_connections()
                from wallet.deposit_sync import poll_expected_deposits as poll

                poll()
            except Exception:  # noqa: BLE001 - the minute poll and the cron still run
                self.stderr.write("expected-deposit check failed; retrying")
            finally:
                connections.close_all()
                expected_deposit_lock.release()

        face_result_lock = threading.Lock()

        def notify_face_results():
            # Tier 2 face checks started from WhatsApp: send the result to the
            # chat as soon as Prembly confirms it, so nobody has to come back
            # and ask. One sweep at a time.
            if not face_result_lock.acquire(blocking=False):
                return
            try:
                close_old_connections()
                from whatsapp.verification_web import check_sent_tier2
                from whatsapp.verification_web import notify_face_results as sweep

                sweep()
                check_sent_tier2()
            except Exception:  # noqa: BLE001 - the next sweep retries
                self.stderr.write("face result check failed; retrying")
            finally:
                connections.close_all()
                face_result_lock.release()

        how_to_lock = threading.Lock()

        def send_how_to_videos():
            if not how_to_lock.acquire(blocking=False):
                return
            try:
                close_old_connections()
                from whatsapp.how_to_video import send_due

                send_due()
            except Exception:  # noqa: BLE001 - the next pass retries
                self.stderr.write("how-to video check failed; retrying")
            finally:
                connections.close_all()
                how_to_lock.release()

        reminder_lock = threading.Lock()

        def send_signup_reminders():
            if not reminder_lock.acquire(blocking=False):
                return
            try:
                close_old_connections()
                from whatsapp.add_money import queue_due
                from whatsapp.signup_reminder import send_due, send_forms_due

                try:
                    send_due()
                finally:
                    try:
                        send_forms_due()
                    finally:
                        queue_due()
            except Exception:  # noqa: BLE001 - the next pass retries
                self.stderr.write("sign-up reminder check failed; retrying")
            finally:
                connections.close_all()
                reminder_lock.release()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        batch = max(1, min(int(options["batch_size"]), 200))
        poll = max(0.2, min(float(options["poll_seconds"]), 30.0))
        interval = max(
            5.0,
            min(float(options["settlement_interval_seconds"]), 60.0),
        )
        account_repair_interval = max(
            30.0,
            min(float(options["account_repair_interval_seconds"]), 3600.0),
        )
        alert_retry_interval = max(0.1, min(float(options["alert_retry_interval_seconds"]), 3600.0))
        alert_concurrency = max(1, min(8, int(options["alert_retry_limit"])))
        credit_poll_interval = settings.WEMA_RECENT_CREDIT_POLL_SECONDS
        # Money reconciliation belongs to the dedicated cron. It can still be
        # enabled explicitly for a single-process local/test worker, but keeping
        # it off by default prevents several worker processes from sweeping and
        # notifying the same settled transaction.
        run_reconcile = bool(getattr(settings, "WHATSAPP_WORKER_RECONCILE", False))
        next_reconcile = time.monotonic()
        next_account_repair = time.monotonic()
        next_credit_poll = time.monotonic()
        next_expected_poll = time.monotonic()
        next_face_check = time.monotonic()
        next_how_to = time.monotonic()
        next_reminder = time.monotonic()
        next_heartbeat = time.monotonic()
        next_scheduler_check = time.monotonic() + 300
        expected_poll_interval = 2.0 if settings.WEMA_EXPECTED_DEPOSIT_MINUTES > 0 else 0

        outage = DatabaseOutage(self.stderr)
        work = None if options["once"] else RollingWork()
        alert_thread = None
        if not options["once"]:
            alert_thread = threading.Thread(
                target=_dispatch_alerts_until_stopped,
                args=(stopped, alert_retry_interval, alert_concurrency, self.stderr),
                name="transaction-alert-outbox",
                daemon=True,
            )
            alert_thread.start()

        while not stopped.is_set():
            now = time.monotonic()
            if run_reconcile and not options["once"] and now >= next_reconcile:
                threading.Thread(
                    target=reconcile_money,
                    name="money-reconcile",
                    daemon=True,
                ).start()
                next_reconcile = now + interval

            if not options["once"] and now >= next_account_repair:
                threading.Thread(
                    target=repair_accounts,
                    name="partner-bank-account-repair",
                    daemon=True,
                ).start()
                next_account_repair = now + account_repair_interval

            if credit_poll_interval and not options["once"] and now >= next_credit_poll:
                threading.Thread(
                    target=poll_recent_credits,
                    name="wema-recent-credits",
                    daemon=True,
                ).start()
                next_credit_poll = now + credit_poll_interval

            if expected_poll_interval and not options["once"] and now >= next_expected_poll:
                threading.Thread(
                    target=poll_expected_deposits,
                    name="wema-expected-deposits",
                    daemon=True,
                ).start()
                next_expected_poll = now + expected_poll_interval

            if not options["once"] and now >= next_face_check:
                threading.Thread(target=notify_face_results, name="face-results",
                                 daemon=True).start()
                next_face_check = now + 15

            if not options["once"] and now >= next_how_to:
                threading.Thread(target=send_how_to_videos, name="how-to-videos",
                                 daemon=True).start()
                next_how_to = now + 5

            if not options["once"] and now >= next_reminder:
                threading.Thread(target=send_signup_reminders, name="signup-reminders",
                                 daemon=True).start()
                next_reminder = now + 60

            if not options["once"] and now >= next_heartbeat:
                from utility.watchdog import beat_worker

                beat_worker()
                next_heartbeat = now + 30
            if not options["once"] and now >= next_scheduler_check:
                threading.Thread(target=_check_scheduler, name="scheduler-watchdog",
                                 daemon=True).start()
                next_scheduler_check = now + 300

            try:
                inbound, outbound = (process_once(batch) if work is None
                                     else process_once(batch, work=work))
            except (OperationalError, InterfaceError) as exc:
                if options["once"]:
                    raise
                # Jobs are claimed durably, so whatever this pass had claimed
                # is picked up again once the database is back, exactly as
                # after a restart, without exiting and restarting.
                stopped.wait(outage.failed(exc))
                continue
            outage.recovered()
            if options["once"]:
                self.stdout.write(f"inbound={inbound} outbound={outbound}")
                return
            if inbound == 0 and outbound == 0:
                time.sleep(poll)
        if work is not None:
            work.close()
        if alert_thread is not None:
            alert_thread.join(timeout=45)
