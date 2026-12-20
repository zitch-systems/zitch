"""Show a customer's new deposit when they ask for their balance.

Wema sends Zitch no deposit notification. A transfer into a customer's account
reaches the ledger only when something reads that account's statement: the
``reconcile_wema`` cron every 10 minutes, and the WhatsApp worker's recent-credit
poll (``reconciliation.poll_recent_wema_credits``), which reads one account at a
time in turn. With many accounts, that poll is rarely reading the account of the
customer who has just sent money and is now asking for their balance.

So a balance request reads that customer's recent statement first, through the
same reader and the same once-only ledger guard as the poll (the bank's
per-transaction reference, credited under a wallet row lock). Reading it here,
there and in the cron at the same moment cannot credit a deposit twice. It also
shares the poll's backoff after a read the bank refused or did not answer.
"""
import logging
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import connections
from django.utils import timezone

from utility import wema

log = logging.getLogger("wallet")

#: Set by the worker poll (and here) after a statement read the bank refused
#: or did not answer readably. See reconciliation.note_statement_read.
BACKOFF_KEY = "wema:recent-credit:backoff"


def _setting(name, default):
    try:
        return float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return float(default)


def statement_live() -> bool:
    """Whether this process can read account statements (the gate get_transactions uses)."""
    return wema._product_live("acct_mgt")


def _backing_off() -> bool:
    try:
        return bool(cache.get(BACKOFF_KEY))
    except Exception:  # noqa: BLE001 - a cache outage must not stop deposits
        return False


def _claim_account(wallet_pk) -> bool:
    """True for the first balance-request read of this account in the throttle window."""
    try:
        return bool(cache.add(f"zitch:wema-deposit-sync:{wallet_pk}", 1,
                              timeout=int(max(5.0, _setting("WEMA_DEPOSIT_SYNC_MIN_INTERVAL_SECONDS", 15)))))
    except Exception:  # noqa: BLE001 - a cache outage must not stop deposits
        log.warning("wema_deposit_sync_throttle_unavailable wallet=%s", wallet_pk)
        return True


def _read_statement(wallet) -> int:
    """Credit confirmed deposits from yesterday and today. Returns how many."""
    from wallet.reconciliation import note_statement_read, reconcile_recent_credits

    today = timezone.localdate()
    credited, error = reconcile_recent_credits(wallet, today - timedelta(days=1), today)
    note_statement_read(error)
    return credited


#: Reads started by refresh_deposits_briefly in this process, by wallet pk. The
#: app asks for the balance and the transaction list at the same moment; the
#: second request waits on the first one's read instead of answering before it,
#: so the list never lags a balance that already includes a new deposit.
_inflight = {}
_inflight_guard = threading.Lock()


def _customer_account(user):
    from wallet.services import wema_provisioned_wallets

    return wema_provisioned_wallets().select_related("user").filter(user_id=user.pk).first()


def _read_customer_statement(wallet, user_pk) -> int:
    try:
        credited = _read_statement(wallet)
    except Exception:  # noqa: BLE001 - a balance check must not fail on the bank
        log.exception("wema_deposit_sync_failed user=%s", user_pk)
        return 0
    if credited:
        log.info("wema_deposit_sync user=%s credited=%s", user_pk, credited)
    return credited


def sync_wallet_deposits(user) -> int:
    """Read one customer's recent statement now, inline. Returns deposits credited; never raises."""
    try:
        if not statement_live() or _backing_off():
            return 0
        wallet = _customer_account(user)
        if wallet is None or not _claim_account(wallet.pk):
            return 0
    except Exception:  # noqa: BLE001 - a balance check must not fail on the bank
        log.exception("wema_deposit_sync_failed user=%s", getattr(user, "pk", None))
        return 0
    return _read_customer_statement(wallet, user.pk)


def refresh_deposits_briefly(user, wait_seconds=None, *, max_wait_seconds=None):
    """Check the customer's statement, but hold their reply for a few seconds at most.

    The bank's timeout is 30 seconds. Waiting for that inline would freeze a
    balance reply while the bank is slow. The read runs on its own thread
    instead: if it finishes within ``WEMA_DEPOSIT_SYNC_WAIT_SECONDS`` (5 by
    default) the reply includes whatever it credited; if not, the reply shows the
    balance as it stands and the read carries on. A deposit it finds later still
    gets its alert.

    Returns the number credited, or None while the read is still running (or
    when ``WEMA_DEPOSIT_SYNC_WAIT_SECONDS`` is 0, which turns this off).
    """
    wait = _setting("WEMA_DEPOSIT_SYNC_WAIT_SECONDS", 5) if wait_seconds is None else float(wait_seconds)
    # A chat client can cap the foreground wait without changing the bank
    # request, overriding a shorter operator limit or enabling a disabled sync.
    if max_wait_seconds is not None:
        wait = min(wait, float(max_wait_seconds))
        if wait <= 0:
            return None
    if getattr(settings, "TESTING", False) and wait_seconds is None:
        # Deterministic in tests: the thread below would read through its own
        # database connection, outside the test's transaction.
        return sync_wallet_deposits(user)
    if wait <= 0:
        return None
    try:
        if not statement_live() or _backing_off():
            return 0
        wallet = _customer_account(user)
    except Exception:  # noqa: BLE001 - a balance check must not fail on the bank
        log.exception("wema_deposit_sync_failed user=%s", getattr(user, "pk", None))
        return 0
    if wallet is None:
        return 0
    start = False
    with _inflight_guard:
        pending = _inflight.get(wallet.pk)
        if pending is None:
            if not _claim_account(wallet.pk):
                return 0  # read moments ago, or being read by another process
            pending = {"done": threading.Event(), "credited": None}
            _inflight[wallet.pk] = pending
            start = True
    if start:
        def run():
            try:
                pending["credited"] = _read_customer_statement(wallet, user.pk)
            finally:
                with _inflight_guard:
                    _inflight.pop(wallet.pk, None)
                pending["done"].set()
                connections.close_all()

        threading.Thread(target=run, name="wema-deposit-refresh", daemon=True).start()
    pending["done"].wait(wait)
    return pending["credited"]


#: Accounts whose owner is expecting money: wallet pk -> unix time to stop.
#: One shared entry, so every API and worker process sees the same list.
WATCH_KEY = "wema:expecting-deposit"
_WATCH_LIMIT = 200
_WATCH_LOCK_KEY = "wema:expecting-deposit:lock"
_WATCH_LOCK_TRIES = 10
_WATCH_LOCK_WAIT = 0.02


def expect_deposit(user=None, *, wallet=None, minutes=None) -> None:
    """Read this customer's statement every few seconds for a while.

    Called when the customer has just been shown how to pay in (the app's
    Add money screen, the chat's account details) and when a new account
    number is issued. Their transfer then reaches the ledger, and their alert
    goes out, within WEMA_EXPECTED_DEPOSIT_POLL_SECONDS of Wema posting it,
    instead of waiting for the account's turn in the minute poll or the cron.
    Never raises: the reply the customer is waiting for matters more.
    """
    try:
        if wallet is None:
            wallet = _customer_account(user)
        if wallet is None or not getattr(wallet, "account_number", ""):
            return
        minutes = _setting("WEMA_EXPECTED_DEPOSIT_MINUTES", 15) if minutes is None else float(minutes)
        if minutes <= 0:
            return
        # The list is one shared entry, read, changed and written back. Two
        # customers opening Add money together would otherwise each write a
        # list without the other. A short lock serialises the update; if it
        # cannot be had promptly the update goes ahead, as it did before.
        locked = False
        for _ in range(_WATCH_LOCK_TRIES):
            if cache.add(_WATCH_LOCK_KEY, 1, timeout=5):
                locked = True
                break
            time.sleep(_WATCH_LOCK_WAIT)
        try:
            now = time.time()
            watched = {pk: until for pk, until in (cache.get(WATCH_KEY) or {}).items() if until > now}
            watched[wallet.pk] = max(now + minutes * 60, watched.get(wallet.pk, 0))
            if len(watched) > _WATCH_LIMIT:
                watched = dict(sorted(watched.items(), key=lambda item: item[1])[-_WATCH_LIMIT:])
            cache.set(WATCH_KEY, watched, timeout=int(max(watched.values()) - now) + 60)
        finally:
            if locked:
                cache.delete(_WATCH_LOCK_KEY)
    except Exception:  # noqa: BLE001 - the minute poll and the cron still read it
        log.warning("wema_expected_deposit_watch_unavailable")


def poll_expected_deposits(max_reads=2) -> int:
    """Read the statement of each watched account at most once per interval.

    The worker calls this every couple of seconds. Most recently watched first,
    at most ``max_reads`` accounts per call, and nothing at all while the
    statement readers are backing off after a refused read. Returns how many
    deposits were credited.
    """
    from wallet.services import wema_provisioned_wallets

    try:
        if not statement_live() or _backing_off():
            return 0
        now = time.time()
        watched = cache.get(WATCH_KEY) or {}
    except Exception:  # noqa: BLE001 - the minute poll and the cron still read them
        return 0
    interval = int(max(5.0, _setting("WEMA_EXPECTED_DEPOSIT_POLL_SECONDS", 10)))
    credited = reads = 0
    for pk in sorted((pk for pk, until in watched.items() if until > now),
                     key=lambda pk: watched[pk], reverse=True):
        if reads >= max_reads or _backing_off():
            break
        try:
            if not cache.add(f"wema:expecting-deposit:read:{pk}", 1, timeout=interval):
                continue
        except Exception:  # noqa: BLE001 - without the throttle, stop for this round
            break
        wallet = wema_provisioned_wallets().select_related("user").filter(pk=pk).first()
        if wallet is None:
            continue
        reads += 1
        found = _read_customer_statement(wallet, wallet.user_id)
        if found:
            log.info("wema_expected_deposit_credited wallet=%s credits=%s", pk, found)
        credited += found
    return credited
