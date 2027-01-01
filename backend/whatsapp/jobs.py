"""Durable database-backed work queues for the WhatsApp channel.

Inbound command text is encrypted at rest and erased after processing. Outbound
recipients are materialised before Meta is called, so a worker crash cannot lose
the campaign or silently resend a provider-ambiguous request.
"""

import base64
import hashlib
import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import timedelta

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import IntegrityError, connections, transaction as db_transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .models import Broadcast, BroadcastRecipient, WaMessageLog
from .ops import record_audit
from .providers import note, noted, send_template, spent
from .reply_facts import job_facts
from .router import handle_inbound, reply

log = logging.getLogger("whatsapp.worker")

INBOUND_LEASE = timedelta(minutes=5)
OUTBOUND_LEASE = timedelta(minutes=5)
MAX_ATTEMPTS = 5


def _fernet(secret: str | None = None) -> Fernet:
    secret = str(secret if secret is not None
                 else getattr(settings, "WHATSAPP_QUEUE_KEY", "") or "")
    if not secret:
        raise RuntimeError("WHATSAPP_QUEUE_KEY is not configured")
    digest = hashlib.sha256(b"zitch-whatsapp-queue-v1\0" + secret.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _encrypt(payload: dict) -> bytes:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    return _fernet().encrypt(raw)


def _decrypt(value: bytes) -> dict:
    secrets = [getattr(settings, "WHATSAPP_QUEUE_KEY", "")]
    previous = getattr(settings, "WHATSAPP_QUEUE_KEY_PREV", "")
    if previous and previous not in secrets:
        secrets.append(previous)
    for secret in secrets:
        if not secret:
            continue
        try:
            raw = _fernet(secret).decrypt(bytes(value or b""))
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise InvalidToken
            return payload
        except (InvalidToken, json.JSONDecodeError, UnicodeDecodeError):
            continue
    raise InvalidToken


def enqueue_inbound(*, message_id: str, msisdn: str, logged_text: str,
                    payload: dict) -> tuple[WaMessageLog, bool]:
    """Persist one Meta message idempotently; never overwrite an existing job."""
    try:
        with db_transaction.atomic():
            row, created = WaMessageLog.objects.get_or_create(
                wa_message_id=message_id,
                defaults={
                    "msisdn": msisdn,
                    "direction": WaMessageLog.IN,
                    "text": logged_text,
                    "processing_payload": _encrypt(payload),
                },
            )
    except IntegrityError:
        # A concurrent insert can win after get_or_create's read on databases
        # with weaker isolation. The unique message id remains the authority.
        row = WaMessageLog.objects.get(wa_message_id=message_id)
        created = False
    if created and not message_id.startswith(FLOW_EXECUTION_PREFIX):
        from wallet.alerts import release_window_alerts

        release_window_alerts(msisdn)
    return row, created


def enqueue_flow_execution(pa) -> tuple[WaMessageLog, bool]:
    """Queue an authorised payment for the worker.

    Rides the inbound queue rather than inventing a second one: the lease, the
    backoff, the attempt cap and the dead-letter are exactly what money movement
    needs, and they are already written and tested here.

    Keyed on the pending action, so a Flow submitted twice — a customer tapping
    Confirm again after Meta showed them an error — enqueues ONE job. (The payout
    is separately idempotent on the same id; this stops the second job existing
    at all rather than relying on that.)
    """
    return enqueue_inbound(
        message_id=f"{FLOW_EXECUTION_PREFIX}{pa.pk}",
        msisdn=pa.msisdn,
        # No customer text: this row is an instruction to ourselves, and the log
        # is read by operators.
        logged_text=f"[flow] execute {pa.action_type}",
        payload={"execute_action": pa.pk, "user_id": pa.user_id},
    )


def discard_inbound(*, message_id: str, msisdn: str, logged_text: str,
                    reason: str) -> WaMessageLog:
    """Record a deliberately dropped message as terminal (for rate-limit evidence)."""
    row, _ = WaMessageLog.objects.get_or_create(
        wa_message_id=message_id,
        defaults={
            "msisdn": msisdn,
            "direction": WaMessageLog.IN,
            "text": logged_text,
            "processed_at": timezone.now(),
            "processing_error": reason[:64],
        },
    )
    return row


FLOW_EXECUTION_PREFIX = "flowexec-"
DEAD_EXECUTION_MESSAGE = (
    "⚠️ We couldn't confirm whether your payment went through. Please check your "
    "balance (reply *1*) and history (reply *9*) before trying again - if money left your "
    "wallet without arriving, it will be resolved and you'll hear from us. "
    "Our team has been alerted.")


def _retire_dead_flow_execution(row) -> None:
    """Release the chat when an authorised payment's job is abandoned.

    The action stays EXECUTING until its job records a result, and while it does
    every message is answered "your payment is going through". A dead letter
    never records one, so the customer was stuck with that answer for good.
    The outcome is unknown (the payout may have run before the failure), so the
    message says to check rather than promising anything; the ledger and its
    reconciliation own the money, and operators were paged.

    Never raises: it runs on the path that is already giving up.
    """
    try:
        message_id = str(getattr(row, "wa_message_id", "") or "")
        if not message_id.startswith(FLOW_EXECUTION_PREFIX):
            return
        from .models import PendingAction
        from .router import EXECUTING_STATE, reply

        pk = int(message_id[len(FLOW_EXECUTION_PREFIX):])
        if PendingAction.objects.filter(pk=pk, state=EXECUTING_STATE).delete()[0]:
            reply(row.msisdn, DEAD_EXECUTION_MESSAGE)
    except Exception:  # noqa: BLE001
        log.exception("wa_dead_execution_release_failed id=%s", getattr(row, "pk", None))


def _page_dead_letter(row, reason: str) -> None:
    """Page when an inbound message is abandoned for good.

    A dead letter has no confirmed processing outcome. A provider operation may
    already have completed before a reply or final status write failed, so the
    alert must never claim that no payment ran. `whatsapp_diagnostics` carries a
    cumulative `dead_lettered` count, but only for somebody who thinks to open the
    page, and a running total is not a signal that a NEW one just happened.

    Never raises: giving up on a message must not also crash the worker that is
    giving up on it. The number is masked — an alert trail should not become a
    list of customer phone numbers.
    """
    try:
        from common.http import mask_pii
        from utility.alerts import alert

        alert("whatsapp dead letter: an inbound customer message was abandoned after "
              "repeated failures; completion is unconfirmed. Check transaction and "
              "verification status before retrying", level="error", message_id=row.pk,
              msisdn=mask_pii(getattr(row, "msisdn", "")), reason=reason[:64],
              attempts=getattr(row, "processing_attempts", None))
    except Exception:  # noqa: BLE001 — alerting must never break the worker
        log.exception("wa_dead_letter_alert_failed id=%s", getattr(row, "pk", "?"))


def _claim_inbound(pk: int):
    now = timezone.now()
    with db_transaction.atomic():
        row = WaMessageLog.objects.select_for_update().filter(
            pk=pk, direction=WaMessageLog.IN,
        ).first()
        if row is None or row.processed_at is not None:
            return None, "done"
        # Preserve the state machine's per-sender order even when several worker
        # processes claim the global queue concurrently. A later reply must not
        # overtake an earlier command and mutate the same PendingAction first.
        earlier_pending = WaMessageLog.objects.filter(
            direction=WaMessageLog.IN,
            msisdn=row.msisdn,
            processed_at__isnull=True,
        ).filter(
            Q(created__lt=row.created) | Q(created=row.created, pk__lt=row.pk),
        ).exists()
        if earlier_pending:
            return None, "sender_busy"
        if row.next_attempt_at and row.next_attempt_at > now:
            return None, "deferred"
        if row.processing_started_at and row.processing_started_at > now - INBOUND_LEASE:
            return None, "busy"
        if row.processing_attempts >= MAX_ATTEMPTS:
            row.processed_at = now
            row.processing_started_at = None
            row.processing_error = row.processing_error or "dead_letter:max_attempts"
            # A dead letter is terminal: retain the non-sensitive error and audit
            # metadata, but erase the encrypted command text/identifier payload.
            # There is no legitimate reason to retain a PIN/BVN indefinitely after
            # automatic recovery has been exhausted.
            row.processing_payload = b""
            row.save(update_fields=[
                "processed_at", "processing_started_at", "processing_error",
                "processing_payload",
            ])
            _page_dead_letter(row, "max_attempts")
            _retire_dead_flow_execution(row)
            _log_reply(row, "unknown", time.monotonic(), "dead_letter")
            return None, "dead_letter"
        row.processing_started_at = now
        row.processing_attempts += 1
        row.next_attempt_at = None
        row.processing_error = ""
        row.save(update_fields=["processing_started_at", "processing_attempts",
                                "next_attempt_at", "processing_error"])
        return row, "claimed"


def _execute_authorised_action(action_id: int, user_id) -> None:
    """Run a payment whose PIN already passed in the secure Flow.

    A missing action is success, not failure: it means the payment already ran
    (this job replayed after its lease, or the customer's Confirm reached us
    twice). Raising there would retry a completed payment, and the whole point of
    doing this in the queue is that a retry is cheap and safe.
    """
    from django.contrib.auth import get_user_model

    from .models import PendingAction
    from .router import run_flow_execution

    pa = PendingAction.objects.filter(pk=action_id).first()
    if pa is None:
        log.info("wa_flow_execution_already_done action=%s", action_id)
        return
    from .retired_setup import is_retired_setup, RETIRED_SETUP_MESSAGE
    if is_retired_setup(pa):
        pa.delete()
        reply(pa.msisdn, RETIRED_SETUP_MESSAGE)
        return
    user = get_user_model().objects.filter(pk=user_id or pa.user_id).first()
    if user is None:
        log.warning("wa_flow_execution_no_user action=%s", action_id)
        return
    run_flow_execution(pa, user)


def _welcome_first(msisdn: str) -> bool:
    """A voice note, picture or sticker as the first message from a number with no
    account and no sign-up open: the one welcome, as "hi" gets, in place of a line
    about linking and a video after it. False once they were written to today."""
    from .router import _current_onboarding, active_link_for

    if (active_link_for(msisdn) is not None or _current_onboarding(msisdn) is not None
            or WaMessageLog.objects.filter(
                msisdn=msisdn, direction=WaMessageLog.OUT,
                created__gte=timezone.now() - timedelta(hours=24)).exists()):
        return False
    handle_inbound(msisdn, "")
    return True


def process_inbound_message(pk: int, *, raise_errors=False) -> str:
    from .providers import answering

    message_id = (WaMessageLog.objects.filter(pk=pk).values_list("wa_message_id", flat=True)
                  .first() or "")
    with answering("" if message_id.startswith(FLOW_EXECUTION_PREFIX) else message_id):
        return _process_inbound_message(pk, raise_errors=raise_errors)


def _log_reply(row, kind: str, started: float, outcome: str) -> None:
    """The one timing line for a message: numbers and fixed words only."""
    notes = noted()
    claimed = row.processing_started_at or timezone.now()
    log.info("wa_reply kind=%s queue_ms=%d total_ms=%d model_ms=%d bank_ms=%d send_ms=%d "
             "sends=%d attempt=%d outcome=%s", kind,
             max(0, (claimed - row.created).total_seconds() * 1000),
             (time.monotonic() - started) * 1000, notes.get("model_ms", 0),
             notes.get("bank_ms", 0), notes.get("send_ms", 0), notes.get("sends", 0),
             row.processing_attempts, outcome)


def _kind(payload: dict) -> str:
    for key, kind in (("execute_action", "flow_job"), ("flow_reply", "flow_reply"),
                      ("media_id", "media"), ("list_reply", "button"), ("tapped", "button")):
        if payload.get(key):
            return kind
    return "text"


def _process_inbound_message(pk: int, *, raise_errors=False) -> str:
    from . import media

    started = time.monotonic()
    row, disposition = _claim_inbound(pk)
    if row is None:
        return disposition
    note(row=row.pk, msisdn=row.msisdn)
    kind = "unknown"
    try:
        payload = _decrypt(row.processing_payload)
        kind = _kind(payload)
        if payload.get("media_id"):
            from .retired_setup import retired_setup_pending
            if retired_setup_pending(row.msisdn):
                # A media job can arrive before setup starts, then be claimed
                # after the private form opens. Recheck before any download or
                # AI call, and replace the job before replying so even a retry
                # cannot resurrect its media reference or caption.
                payload = {"retired_setup_input": True}
                WaMessageLog.objects.filter(pk=row.pk).update(
                    processing_payload=_encrypt(payload), text="[private setup input]")
        if payload.get("execute_action"):
            _execute_authorised_action(int(payload["execute_action"]), payload.get("user_id"))
        elif payload.get("flow_reply"):
            # The money in a PIN form already moved through the data-exchange
            # endpoint; only a finished sign-up form has something to add: its
            # link button again, under the form's own reply.
            from .signup_web import follow_up_after_form, live

            if live():
                follow_up_after_form(row.msisdn)
        elif payload.get("retired_setup_input") or payload.get("vas_private_input"):
            from .retired_setup import RETIRED_SETUP_MESSAGE
            from .router import _DELETE_TIP
            reply(row.msisdn, RETIRED_SETUP_MESSAGE + _DELETE_TIP)
        elif payload.get("media_id"):
            # Here, not in the webhook: this downloads bytes from Meta and calls
            # a model, which together are the slowest thing the channel does, and
            # Meta retries a webhook it considers slow to acknowledge.
            from .models import ConversationState
            from .router import active_link_for, ai_active, model_allowed, spoken

            link = active_link_for(row.msisdn)
            convo = ConversationState.for_msisdn(row.msisdn) if link is not None else None
            if link is None:
                # Nothing is downloaded or sent to a model for a number that is
                # not linked to an account.
                if not _welcome_first(row.msisdn):
                    reply(row.msisdn, media.UNLINKED)
            elif not link.user.is_active or convo.status == ConversationState.HUMAN:
                # A suspended account gets its usual notice; a chat an agent has
                # taken over stays silent (the console shows the media marker).
                # Neither downloads the media or calls a model.
                handle_inbound(row.msisdn, "")
            else:
                consented = ai_active(link, convo)
                interpreting = time.monotonic()
                said, instead, scanned = media.interpret(
                    str(payload.get("media_kind") or ""), str(payload["media_id"]),
                    str(payload.get("media_caption") or ""),
                    allow_model=consented and model_allowed(row.msisdn))
                spent("model_ms", interpreting)
                if consented and instead in media.MODEL_OFF.values():
                    instead = media.MODEL_LIMIT
                if scanned:
                    # A payment QR is an instruction with an exact meaning, so it
                    # goes to its own handler rather than through the text router.
                    from .router import handle_scanned_qr

                    handle_scanned_qr(row.msisdn, scanned)
                elif said:
                    # Routed as if typed — same parsing, same redaction before the
                    # intent call, same confirm card, same PIN. Media buys the
                    # customer a way to say something, never a way to skip a step.
                    with spoken(payload.get("media_kind") in media.AUDIO_TYPES):
                        handle_inbound(row.msisdn, said)
                else:
                    reply(row.msisdn, instead)
        elif payload.get("silent"):
            pass
        elif payload.get("moved"):
            from .linking import number_moved

            number_moved(row.msisdn)
        elif not payload.get("is_text"):
            if not _welcome_first(row.msisdn):
                reply(row.msisdn, media.CANNOT_READ["other"])
        elif payload.get("list_reply"):
            handle_inbound(row.msisdn, str(payload.get("body") or ""), list_reply=True,
                           list_tag=str(payload.get("list_tag") or ""))
        else:
            handle_inbound(row.msisdn, str(payload.get("body") or ""))
    except Exception as exc:  # noqa: BLE001 — durable retry/dead-letter boundary
        error = f"{type(exc).__name__}"[:48]
        terminal = isinstance(exc, (InvalidToken, json.JSONDecodeError)) or row.processing_attempts >= MAX_ATTEMPTS
        updates = {
            "processing_started_at": None,
            "processing_error": ("dead_letter:" if terminal else "") + error,
        }
        if terminal:
            updates["processed_at"] = timezone.now()
            updates["processing_payload"] = b""
        else:
            updates["next_attempt_at"] = timezone.now() + timedelta(
                seconds=min(300, 2 ** row.processing_attempts),
            )
        WaMessageLog.objects.filter(pk=row.pk).update(**updates)
        log.exception("wa_inbound_job_failed id=%s attempt=%s", row.pk, row.processing_attempts)
        _log_reply(row, kind, started, "dead_letter" if terminal else "retry")
        if terminal:
            _page_dead_letter(row, error)
            _retire_dead_flow_execution(row)
        if raise_errors:
            raise
        return "dead_letter" if terminal else "retry"

    WaMessageLog.objects.filter(pk=row.pk).update(
        processed_at=timezone.now(), processing_started_at=None,
        next_attempt_at=None, processing_error="", processing_payload=b"",
        **job_facts(row, payload, noted()),
    )
    _log_reply(row, kind, started, "processed")
    return "processed"


def _inbound_concurrency() -> int:
    """How many inbound messages to process at once.

    Bounded and configurable rather than unlimited: every worker thread can hold
    a DB connection and an outbound HTTP socket, so the ceiling here is really a
    statement about the database connection pool. Defaults to 4, which is enough
    that one slow media message stops blocking everyone without meaningfully
    changing the connection footprint.

    Forced to 1 under TESTING so the suite keeps its deterministic, serial
    ordering — concurrency here would make assertions about processing order
    flaky for no benefit in a test.
    """
    if getattr(settings, "TESTING", False):
        return 1
    try:
        return max(1, min(16, int(getattr(settings, "WHATSAPP_WORKER_CONCURRENCY", 4))))
    except (TypeError, ValueError):
        return 4


def ready_inbound_ids(limit=20, exclude=()) -> list:
    """The messages that can be claimed now, oldest first: one per sender."""
    now = timezone.now()
    stale = now - INBOUND_LEASE
    # Only each sender's oldest unprocessed message is claimable (_claim_inbound
    # refuses the rest as sender_busy). Selecting later rows let one sender's
    # backlog fill every batch and starve everyone else's replies.
    earlier_same_sender = WaMessageLog.objects.filter(
        direction=WaMessageLog.IN, processed_at__isnull=True,
        msisdn=OuterRef("msisdn"),
    ).filter(Q(created__lt=OuterRef("created"))
             | Q(created=OuterRef("created"), pk__lt=OuterRef("pk")))
    return list(
        WaMessageLog.objects.filter(
            direction=WaMessageLog.IN, processed_at__isnull=True,
        ).exclude(pk__in=list(exclude)).filter(~Exists(earlier_same_sender)).filter(
            # Rows still under the attempt budget, OR a row that was claimed for
            # its FINAL attempt and never finished. _claim_inbound increments the
            # counter and commits BEFORE the work runs, so a hard kill (deploy,
            # OOM, SIGKILL — not a Python exception, which is handled) leaves
            # attempts == MAX with a stale lease. Filtering on attempts < MAX
            # alone excluded exactly those rows forever: never retried, never
            # dead-lettered, so the customer got no reply and the encrypted
            # payload (which can hold a PIN/BVN) was never erased — defeating the
            # erasure guarantee the dead-letter branch exists to provide. Letting
            # them back in hands them to that branch, which finalises and wipes.
            Q(processing_attempts__lt=MAX_ATTEMPTS)
            | Q(processing_attempts__gte=MAX_ATTEMPTS, processing_started_at__lte=stale),
        ).filter(
            Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now),
        ).filter(
            Q(processing_started_at__isnull=True) | Q(processing_started_at__lte=stale),
        ).order_by("created").values_list("pk", flat=True)[:limit]
    )


class RollingWork:
    """The worker's work, without anybody waiting for somebody else's.

    process_once answers a batch, waits for ALL of it, then sends up to a batch of
    broadcast messages one after another, about half a second each, before it
    looks for new messages. So one transfer waiting on the bank, one voice note or
    one campaign held every message that arrived meanwhile, whoever sent it.

    Here a free thread takes the next message at once, and broadcasts go out on
    one thread of their own. Per-sender order is unchanged: the claim enforces it
    (_claim_inbound), not the batch.
    """

    def __init__(self):
        from concurrent.futures import ThreadPoolExecutor

        self.workers = _inbound_concurrency()
        self._inbound = ThreadPoolExecutor(self.workers, thread_name_prefix="wa-inbound")
        self._outbound = ThreadPoolExecutor(1, thread_name_prefix="wa-broadcast")
        self._running: dict = {}
        self._sending = None

    @staticmethod
    def _own_connection(fn, *args):
        try:
            return fn(*args)
        finally:
            connections.close_all()     # a pool thread never crosses a request boundary

    def step(self, limit: int) -> tuple[int, int]:
        """Start what can start now. Returns how many (messages, broadcast batches)."""
        for pk, future in list(self._running.items()):
            if future.done():
                del self._running[pk]
                # A failed message is recorded on its own row. What reaches here is
                # the claim failing, e.g. a database restart: the worker's to handle.
                future.result()
        started = 0
        free = self.workers - len(self._running)
        if free > 0:
            for pk in ready_inbound_ids(free, exclude=self._running):
                self._running[pk] = self._inbound.submit(
                    self._own_connection, process_inbound_message, pk)
                started += 1
        sent = 0
        if self._sending is not None and self._sending.done():
            future, self._sending = self._sending, None
            sent = future.result()
        if self._sending is None and (sent or _outbound_ready()):
            self._sending = self._outbound.submit(
                self._own_connection, process_outbound_batch, limit)
        return started, sent

    def close(self) -> None:
        """Finish what is running and start nothing new."""
        for pool in (self._inbound, self._outbound):
            pool.shutdown(wait=True, cancel_futures=True)


def process_inbound_batch(limit=20) -> int:
    ids = ready_inbound_ids(limit)
    if not ids:
        return 0
    workers = _inbound_concurrency()
    if workers <= 1 or len(ids) == 1:
        processed = 0
        for pk in ids:
            processed += int(process_inbound_message(pk) in {"processed", "dead_letter"})
        return processed

    # Process different senders at the same time.
    #
    # This loop used to be strictly serial, which made the slowest message in the
    # queue everybody's problem: a voice note (media download + transcription can
    # run to ~50s) or a chat-PIN transfer waiting on the bank rail (up to 30s)
    # held the single worker, and every other customer's reply sat behind it. That
    # is the whole shape of the "sometimes slow" report — the bot is instant until
    # someone ahead of you sends a photo.
    #
    # Safe because ordering is already enforced per SENDER, not globally:
    # _claim_inbound refuses a row while an earlier unprocessed row from the same
    # msisdn exists ("sender_busy"), so one customer's messages can never be
    # reordered by this. A skipped row is simply picked up on the next poll,
    # exactly as it already is when several worker processes race the queue.
    from concurrent.futures import ThreadPoolExecutor

    def _run(pk: int) -> bool:
        try:
            return process_inbound_message(pk) in {"processed", "dead_letter"}
        finally:
            # Each thread opens its own DB connection. Django only cleans those up
            # on request boundaries, which a worker thread never crosses, so
            # without this the pool leaks a connection per thread per batch until
            # Postgres refuses new ones.
            connections.close_all()

    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix="wa-inbound") as pool:
        return sum(int(done) for done in pool.map(_run, ids))


def _claim_outbound(pk: int):
    """Returns ``(row, reason)`` — mirroring _claim_inbound — so the caller can
    tell a dead-letter apart from an ordinary skip. That distinction matters:
    a dead-letter changes the recipient's terminal state and therefore has to
    trigger a broadcast count refresh, which a plain skip must not."""
    now = timezone.now()
    with db_transaction.atomic():
        row = (BroadcastRecipient.objects.select_for_update()
               .select_related("broadcast").filter(pk=pk).first())
        if row is None or row.processed_at is not None or row.status != BroadcastRecipient.QUEUED:
            return None, "skipped"
        if row.next_attempt_at and row.next_attempt_at > now:
            return None, "skipped"
        if row.processing_started_at and row.processing_started_at > now - OUTBOUND_LEASE:
            return None, "skipped"
        if row.processing_attempts >= MAX_ATTEMPTS:
            # Dead-letter on claim, mirroring _claim_inbound. Without this a
            # recipient whose FINAL send was interrupted by a hard kill stayed
            # QUEUED with processed_at NULL forever: refresh_broadcast_counts
            # treats any such row as still active, so the whole broadcast was
            # pinned in SENDING and never reached DONE — no completion audit, no
            # final counts. There is no operator recovery action on the outbound
            # side (unlike the inbound admin "Process now"), so nothing else
            # would ever finalise it.
            row.status = BroadcastRecipient.FAILED
            row.processed_at = now
            row.processing_started_at = None
            row.error = row.error or "dead_letter:max_attempts"
            row.save(update_fields=["status", "processed_at", "processing_started_at", "error"])
            return None, "dead_letter"
        row.processing_started_at = now
        row.processing_attempts += 1
        row.next_attempt_at = None
        row.error = ""
        row.save(update_fields=["processing_started_at", "processing_attempts",
                                "next_attempt_at", "error"])
        if row.broadcast.status in {Broadcast.QUEUED, Broadcast.DRAFT}:
            Broadcast.objects.filter(pk=row.broadcast_id).update(status=Broadcast.SENDING)
        return row, "claimed"


def refresh_broadcast_counts(broadcast_id: int) -> None:
    completed = None
    with db_transaction.atomic():
        broadcast = Broadcast.objects.select_for_update().get(pk=broadcast_id)
        qs = broadcast.recipients
        sent = qs.filter(status__in=[BroadcastRecipient.SENT, BroadcastRecipient.DELIVERED,
                                     BroadcastRecipient.READ]).count()
        delivered = qs.filter(status=BroadcastRecipient.DELIVERED).count()
        read = qs.filter(status=BroadcastRecipient.READ).count()
        failed = qs.filter(status=BroadcastRecipient.FAILED).count()
        unknown = qs.filter(status=BroadcastRecipient.UNKNOWN).count()
        active = qs.filter(status=BroadcastRecipient.QUEUED, processed_at__isnull=True).exists()
        old_status = broadcast.status
        broadcast.count_sent = sent
        broadcast.count_delivered = delivered
        broadcast.count_read = read
        broadcast.count_failed = failed
        broadcast.count_unknown = unknown
        broadcast.status = Broadcast.SENDING if active else Broadcast.DONE
        broadcast.save(update_fields=[
            "count_sent", "count_delivered", "count_read", "count_failed",
            "count_unknown", "status",
        ])
        if old_status != Broadcast.DONE and broadcast.status == Broadcast.DONE:
            completed = {
                "queued": broadcast.count_queued, "sent": sent,
                "failed": failed, "unknown": unknown,
            }
    if completed is not None:
        record_audit(
            "broadcast.completed", actor_type="system",
            target=f"broadcast:{broadcast_id}", after=completed,
        )


def process_outbound_recipient(pk: int) -> str:
    row, disposition = _claim_outbound(pk)
    if row is None:
        if disposition == "dead_letter":
            # The claim itself moved the recipient to a terminal FAILED state, so
            # the broadcast's counts and status are now stale. Every other path
            # that finalises a recipient refreshes them; skipping it here would
            # leave the broadcast pinned in SENDING with nothing left to process
            # — the exact wedge the dead-letter branch exists to clear. Re-read
            # the FK rather than returning the locked row, so a caller that only
            # checks `row is None` can never mistake a dead letter for a claim.
            broadcast_id = (BroadcastRecipient.objects.filter(pk=pk)
                            .values_list("broadcast_id", flat=True).first())
            if broadcast_id is not None:
                refresh_broadcast_counts(broadcast_id)
        return disposition
    try:
        result = send_template(
            row.wa_msisdn, row.broadcast.template_name, row.broadcast.body_params,
        )
    except Exception as exc:  # defensive boundary around provider adapters
        log.exception("wa_outbound_provider_crashed recipient_id=%s", row.pk)
        result = {"success": False, "uncertain": True, "message": type(exc).__name__}

    now = timezone.now()
    if result.get("success"):
        status = BroadcastRecipient.SENT
        updates = {
            "status": status, "wa_message_id": str(result.get("message_id") or "")[:128],
            "error": "", "processed_at": now, "processing_started_at": None,
            "next_attempt_at": None,
        }
    elif result.get("retryable") and row.processing_attempts < MAX_ATTEMPTS:
        updates = {
            "processing_started_at": None,
            "next_attempt_at": now + timedelta(seconds=min(300, 2 ** row.processing_attempts)),
            "error": str(result.get("error_code") or "retryable_provider_error")[:200],
        }
        status = "retry"
    else:
        status = (BroadcastRecipient.UNKNOWN if result.get("uncertain")
                  else BroadcastRecipient.FAILED)
        updates = {
            "status": status, "processed_at": now, "processing_started_at": None,
            "next_attempt_at": None,
            "error": str(result.get("error_code") or result.get("message")
                         or "provider_rejected")[:200],
        }
    BroadcastRecipient.objects.filter(pk=row.pk).update(**updates)
    if status == BroadcastRecipient.FAILED and _is_template_level(result.get("error_code")):
        # Meta rejected a property of the TEMPLATE, not of this recipient, so
        # every remaining recipient will be rejected identically. Without this the
        # campaign burned one Graph call per recipient to collect N copies of the
        # same refusal, and the operator was left reading N identical error_codes
        # off recipient rows to work out that the template was the problem.
        _abandon_broadcast(row.broadcast_id, str(result.get("error_code")),
                           result.get("error_detail", ""))
    refresh_broadcast_counts(row.broadcast_id)
    return status


#: Graph error codes that describe the TEMPLATE rather than the recipient — the
#: same for everyone in the audience, so retrying the rest is pure waste. Kept
#: deliberately narrow: a recipient-level code (131026 undeliverable, 131047
#: re-engagement, 131049 per-user quality) must NOT abandon a whole campaign, so
#: anything not unambiguously a template property is left off this list.
_TEMPLATE_LEVEL_ERRORS = {
    132000,   # number of parameters does not match the template's variables
    132001,   # template does not exist for this name + language
    132005,   # hydrated text too long / translation not approved
    132007,   # template format character-policy violation
    132012,   # parameter format mismatch
    132015,   # template is paused
    132016,   # template is disabled
}


def _is_template_level(error_code) -> bool:
    """`error_code` is Meta's int, but `_message_result` falls back to an HTTP
    status or the string "provider_error", so this must not assume a number."""
    try:
        return int(error_code) in _TEMPLATE_LEVEL_ERRORS
    except (TypeError, ValueError):
        return False


def _abandon_broadcast(broadcast_id: int, error_code: str, detail: str = "") -> int:
    """Fail every not-yet-claimed recipient of a broadcast whose template Meta
    refused. Returns how many were abandoned.

    Only rows with no live lease are touched: a recipient another worker is
    mid-send on resolves itself, and if it hits the same refusal it lands back
    here (this is idempotent). Stealing its row would let this update race the
    worker's own write and report a genuinely sent message as failed.
    """
    abandoned = (BroadcastRecipient.objects
                 .filter(broadcast_id=broadcast_id, status=BroadcastRecipient.QUEUED,
                         processed_at__isnull=True, processing_started_at__isnull=True)
                 .update(status=BroadcastRecipient.FAILED, processed_at=timezone.now(),
                         next_attempt_at=None,
                         error=f"abandoned:template_error:{error_code}"[:200]))
    if abandoned:
        log.warning("wa_broadcast_abandoned broadcast=%s error_code=%s abandoned=%s detail=%r",
                    broadcast_id, error_code, abandoned, str(detail)[:200])
        record_audit(
            "broadcast.abandoned", actor_type="system",
            target=f"broadcast:{broadcast_id}",
            after={"error_code": str(error_code), "abandoned": abandoned,
                   "detail": str(detail)[:200]},
        )
    return abandoned


def _outbound_ready() -> bool:
    return BroadcastRecipient.objects.filter(
        status=BroadcastRecipient.QUEUED, processed_at__isnull=True).exists()


def process_outbound_batch(limit=20) -> int:
    now = timezone.now()
    stale = now - OUTBOUND_LEASE
    ids = list(
        BroadcastRecipient.objects.filter(
            status=BroadcastRecipient.QUEUED, processed_at__isnull=True,
        ).filter(
            # Same reclaim rule as the inbound sweep: a recipient claimed for its
            # final attempt and then hard-killed sits at attempts == MAX with a
            # stale lease, and filtering on attempts < MAX alone stranded it in
            # QUEUED forever — wedging its broadcast in SENDING. Re-selecting it
            # hands it to _claim_outbound's dead-letter branch above.
            Q(processing_attempts__lt=MAX_ATTEMPTS)
            | Q(processing_attempts__gte=MAX_ATTEMPTS, processing_started_at__lte=stale),
        ).filter(
            Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now),
        ).filter(
            Q(processing_started_at__isnull=True) | Q(processing_started_at__lte=stale),
        ).order_by("created").values_list("pk", flat=True)[:limit]
    )
    for pk in ids:
        process_outbound_recipient(pk)
    return len(ids)


def process_once(limit=20, work: RollingWork | None = None) -> tuple[int, int]:
    """One pass: started through `work` when given, else run to the end here."""
    if work is not None:
        return work.step(limit)
    return process_inbound_batch(limit), process_outbound_batch(limit)


# --------------------------------------------------------------------------- #
# web-service safety net
# --------------------------------------------------------------------------- #
# Replies are the worker's job. But the worker is a SEPARATE Render service, and
# when it is not running — never created, crashed at boot on a missing credential,
# OOM-killed, suspended for billing — the webhook still stores the message and
# still answers Meta 200, so the channel looks healthy from every angle while the
# customer gets nothing back. A chat product whose entire delivery path hangs on
# one process that fails silently is a bad bet.
#
# So the web service drains the queue too, opportunistically, on the one event
# that proves work exists: an inbound webhook. It changes no semantics. Rows are
# claimed with SELECT FOR UPDATE and a lease, so a running worker and this thread
# cannot process the same message — whichever claims it first wins and the other
# skips. With a healthy worker this thread finds nothing and costs nothing.
#
# It is deliberately bounded: one drain at a time per process, a small batch, and
# every failure swallowed. This is a safety net, not a second worker — it must
# never become the reason an HTTP worker thread is unavailable to serve requests.
# One slot is reserved for the common greeting, so a full house of slower
# messages cannot hold up "hi". Everything else a customer types gets a slot of
# its own too: it used to wait for the shared drain below, which one payment or
# voice note can hold for ten seconds or more. Only a durable PK crosses the
# thread boundary; the normal claim still enforces per-sender order and
# deduplication, and a message that finds no slot waits in the queue as before.
_GREETING_SLOT = threading.Lock()
#: Messages this process answers at once beside the greeting slot. Small on
#: purpose: each holds a database connection, on the dyno that serves the app.
DISPATCH_SLOTS = 3
_MESSAGE_SLOTS = threading.BoundedSemaphore(DISPATCH_SLOTS)

# These threads are invisible to gunicorn, which replaces the web process every
# couple of thousand requests and on every deploy. A job killed with its process
# keeps its claim until INBOUND_LEASE runs out, so gunicorn.conf.py asks here first.
_running = 0
_running_changed = threading.Condition()


@contextmanager
def _job_running():
    global _running
    with _running_changed:
        _running += 1
    try:
        yield
    finally:
        with _running_changed:
            _running -= 1
            _running_changed.notify_all()


def jobs_running() -> int:
    """Messages this process is answering on threads of its own right now."""
    return _running


def wait_until_idle(seconds: float) -> bool:
    """Wait for those to finish, at most `seconds`. Whether they did."""
    with _running_changed:
        return _running_changed.wait_for(lambda: _running <= 0, timeout=seconds)


def _run_dispatched(pk: int, slot) -> None:
    try:
        with _job_running():
            if process_inbound_message(pk) == "sender_busy":
                drain_in_background()
    except Exception:
        log.exception("wa_dispatch_failed")
    finally:
        try:
            connections.close_all()
        finally:
            slot.release()


def _dispatch(pk: int, slot, name: str) -> bool:
    if not getattr(settings, "WHATSAPP_WEB_DRAIN", True) or not slot.acquire(blocking=False):
        return False
    try:
        threading.Thread(target=_run_dispatched, args=(pk, slot), name=name,
                         daemon=True).start()
        return True
    except Exception:
        slot.release()
        log.exception("wa_dispatch_start_failed")
        return False


def dispatch_greeting(pk: int) -> bool:
    return _dispatch(pk, _GREETING_SLOT, "wa-greeting")


def dispatch_message(pk: int) -> bool:
    """Answer one queued message now, on its own thread. False when every slot is
    busy: the message is durably queued, and the drain or the worker has it."""
    return _dispatch(pk, _MESSAGE_SLOTS, "wa-message")


def dispatch_flow_execution(action_id: int) -> bool:
    """Start an authorised payment's queued job now, as dispatch_message does."""
    pk = (WaMessageLog.objects.filter(wa_message_id=f"{FLOW_EXECUTION_PREFIX}{action_id}")
          .values_list("pk", flat=True).first())
    return pk is not None and dispatch_message(pk)


_DRAIN_LOCK = threading.Lock()
WEB_DRAIN_BATCH = 5


def _drain_worker(batch: int) -> None:
    from django.db import connections

    try:
        with _job_running():
            process_inbound_batch(batch)
    except Exception:  # noqa: BLE001 — a safety net must never raise into nothing
        log.exception("wa_web_drain_failed")
    finally:
        try:
            # Connections are thread-local and this thread is outside the
            # request/response cycle, so Django never reaps them. Leaking one per
            # webhook would exhaust the Postgres connection limit within a day of
            # ordinary traffic. close_all() only touches THIS thread's.
            connections.close_all()
        except Exception:  # noqa: BLE001
            log.exception("wa_web_drain_cleanup_failed")
        finally:
            # Released last, so the next webhook cannot start a drain while this
            # one is still tearing down.
            _DRAIN_LOCK.release()


def drain_in_background(batch: int = WEB_DRAIN_BATCH) -> bool:
    """Kick off a bounded queue drain off the request thread. Returns whether one
    started — False means a drain is already running in this process, which is
    not an error: the message is durably queued and the running drain (or the
    worker, or the next webhook) will pick it up."""
    if not getattr(settings, "WHATSAPP_WEB_DRAIN", True):
        return False
    if not _DRAIN_LOCK.acquire(blocking=False):
        return False
    try:
        # daemon: a restart waits for this only as long as gunicorn.conf.py's
        # worker_exit allows. A thread killed mid-flight leaves the row claimed but unprocessed, and the five-minute
        # lease returns it to the queue — the same recovery a crashed worker gets.
        threading.Thread(target=_drain_worker, args=(batch,),
                         name="wa-web-drain", daemon=True).start()
        return True
    except Exception:  # noqa: BLE001 — e.g. thread limit reached
        _DRAIN_LOCK.release()
        log.exception("wa_web_drain_start_failed")
        return False
