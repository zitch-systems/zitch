"""WhatsApp webhook + account-linking endpoints.

The webhook is public (Meta calls it): GET does the verify handshake, POST takes
inbound messages — HMAC-verified, deduped on Meta's message id, acked 200 fast,
and processed inline by the deterministic router. Linking endpoints are the
app-side of the OTP-style link (a signed-in user gets a code to send from
WhatsApp).
"""
import functools
import json
import logging
import re
import secrets

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from common.http import api, evaluate_transaction_pin, fail, ok, require_user, text_field
from common.phones import whatsapp_number
from common.ratelimit import count_in_window, opaque_cache_identifier, ratelimit
from common.text import mask_emails, plain_letters, storable

from . import media, usernames
from .ai import _SHORT_CODE, BARE_CODE
from .flows import resolve_approve_token
from .linking import LINK_CODE_TTL
from .models import Broadcast, BroadcastRecipient, ConversationState, WhatsAppLink
from .ops import record_audit, validate_broadcast_spec
from .providers import verify_signature, wa_enabled, wa_live, wa_mode
from .router import (LIST_TAG, MAX_TYPED, is_awaiting_amount, is_awaiting_bvn, is_awaiting_pin,
                     reply)

WHATSAPP_WEBHOOK_BODY_MAX = 1024 * 1024
WHATSAPP_FLOW_BODY_MAX = 1024 * 1024


def _parse_meta_body(raw_body: bytes):
    """Read a webhook body as Meta writes it. Returns ``(event, problem)``.

    The standard reader refuses some bodies Meta does send: a raw control
    character inside a string (a customer's pasted text), a byte-order mark, or
    a byte that is not UTF-8. Each is retried leniently before giving up, so the
    customer's message still arrives. ``problem`` says, without quoting the
    body, why a body could not be read at all.
    """
    try:
        event = json.loads(raw_body)
    except (ValueError, TypeError) as strict_error:
        try:
            text = raw_body.decode("utf-8-sig", errors="replace")
            event = json.loads(text, strict=False)
        except (ValueError, TypeError) as error:
            position = getattr(error, "pos", None)
            detail = type(error).__name__
            if position is not None and position < len(text):
                detail += f" at character {position} (code {ord(text[position])})"
            return None, f"{detail}; strict reader: {type(strict_error).__name__}"
    if not isinstance(event, dict):
        return None, f"body is a JSON {type(event).__name__}, not an object"
    return event, ""


@csrf_exempt
def webhook(request):
    """GET /webhooks/whatsapp  — verify handshake.
    POST /webhooks/whatsapp — inbound messages + status callbacks.
    """
    if not wa_enabled():
        return HttpResponse(status=404)
    if request.method == "GET":
        p = request.GET
        # Constant-time compare, matching verify_signature and every flow-token
        # check: a plain "==" short-circuits on the first differing byte, which
        # is a (marginal, but avoidable) timing oracle on this public endpoint.
        expected = str(settings.WHATSAPP.get("VERIFY_TOKEN") or "")
        token_ok = bool(expected) and secrets.compare_digest(
            str(p.get("hub.verify_token") or "").encode("utf-8"), expected.encode("utf-8"),
        )
        if p.get("hub.mode") == "subscribe" and token_ok:
            # Echo as plain text: Meta reads the body as a string, and a browser
            # must never render a query parameter as HTML.
            return HttpResponse(p.get("hub.challenge", ""),
                                content_type="text/plain; charset=utf-8")
        return HttpResponse("forbidden", status=403)

    if request.method != "POST":
        return HttpResponse(status=405)

    from common.ratelimit import client_ip

    from .models import WebhookEvent
    from .ops import record_webhook

    try:
        declared_size = int(request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        declared_size = 0
    if declared_size > WHATSAPP_WEBHOOK_BODY_MAX:
        return JsonResponse({"success": False, "message": "Payload too large"}, status=413)
    raw_body = request.body or b"{}"
    if len(raw_body) > WHATSAPP_WEBHOOK_BODY_MAX:
        return JsonResponse({"success": False, "message": "Payload too large"}, status=413)

    if not verify_signature(raw_body, request.headers.get("X-Hub-Signature-256", "")):
        # Body deliberately not recorded: an unauthenticated caller must not be able
        # to write chosen content into a table operators read.
        record_webhook("whatsapp", outcome=WebhookEvent.REJECTED_SIGNATURE,
                       http_status=401, remote_ip=client_ip(request))
        return JsonResponse({"success": False, "message": "Invalid signature"}, status=401)
    event, problem = _parse_meta_body(raw_body)
    if problem:
        # Signature-verified, so it is Meta's own event: refusing it changes
        # nothing (the bytes are the same on every retry) except that Meta retries
        # it for days and backs off the endpoint, delaying live customer messages.
        # Acknowledged, recorded, and reported with where the reader stopped (never
        # the text: it can hold a PIN).
        record_webhook("whatsapp", outcome=WebhookEvent.BAD_BODY, verified=True,
                       http_status=200, remote_ip=client_ip(request), action="unreadable_body")
        from utility.alerts import alert

        alert("WhatsApp webhook: a signed event from Meta could not be read",
              level="error", problem=problem, body_bytes=len(raw_body))
        return JsonResponse({"success": True, "ignored": True}, status=200)
    if not _live_metadata_valid(event):
        # Signature-verified, so genuinely from Meta - just not for this number
        # (another number on the same app, or an account-level event with no
        # phone metadata). Still recorded as invalid_phone_number_id for the
        # health page, but ACKNOWLEDGED: a 4xx makes Meta retry it for days and
        # back off the endpoint, and production logs showed these 400s
        # interleaved with live customer traffic.
        record_webhook("whatsapp", outcome=WebhookEvent.BAD_BODY, verified=True,
                       http_status=200, remote_ip=client_ip(request),
                       action="invalid_phone_number_id")
        return JsonResponse({"success": True, "ignored": True}, status=200)

    # Persist commands before acknowledging. Production workers process the
    # encrypted queue; local/test mode can run that same job inline for a tight
    # development loop.
    messages = list(_iter_messages(event))
    statuses = list(_iter_statuses(event))
    hidden = [msg for value in _channel_values(event) for msg in _rows(value.get("messages"))
              if usernames.without_number(msg)]
    # A DESCRIPTOR, not the envelope. Unlike a bank callback, a WhatsApp body carries
    # the customer's message text — and the router accepts a PIN reply in chat, so the
    # raw body can contain a transaction PIN before we refuse it. Persisting that to a
    # table operators read would create the exact exposure the production
    # raw-PIN-in-chat block exists to prevent. Ids and types answer "did Meta deliver,
    # and what"; the text is not needed and is not kept. `from` is omitted for the same
    # reason — it is the customer's phone number.
    record_webhook("whatsapp", verified=True, remote_ip=client_ip(request),
                   payload={"messages": [{"id": m.get("id", ""), "type": m.get("type", "")}
                                         for m in messages],
                            "statuses": [{"id": s.get("id", ""), "status": s.get("status", "")}
                                         for s in statuses]},
                   action=f"messages:{len(messages)} statuses:{len(statuses)}"
                          + (f" without_number:{len(hidden)}" if hidden else ""))
    # Each message is queued on its own. One that cannot be must not cost the rest
    # of the batch theirs: its error is raised once they are safe (Meta then
    # redelivers, and the ones already queued are dropped as duplicates).
    queued, failure = [], None
    for message in messages:
        try:
            queued.append(_process(message))
        except Exception as exc:  # noqa: BLE001 - re-raised below
            failure = failure or exc
    for status in statuses:
        _apply_status(status)
    usernames.answer(hidden)
    if messages and not getattr(settings, "WHATSAPP_PROCESS_INLINE", False):
        # Safety net for a worker that isn't running. Off the request thread, so
        # the acknowledgement below is not delayed by it, and a no-op whenever the
        # worker is healthy (it will already hold the row's lease). See
        # jobs.drain_in_background. Skipped in inline mode: the message was just
        # handled in this request, and inline exists for hosts where a daemon
        # thread is reaped before it runs — spawning one there is pure noise.
        from .jobs import dispatch_greeting, dispatch_message, drain_in_background

        # One message (nearly every callback) is answered at once on its own
        # thread. A batch, or no free slot, is left to the drain and the worker.
        job = queued[0] if len(queued) == 1 else None
        if job is None or not (dispatch_greeting(job[0]) if job[1]
                               else dispatch_message(job[0])):
            drain_in_background()
    if failure is not None:
        raise failure
    return JsonResponse({"status": True})


@csrf_exempt
def flow_endpoint(request):
    """POST /webhooks/whatsapp/flow — the WhatsApp Flows data-exchange endpoint.

    Meta posts an encrypted body when the user submits the secure PIN screen (or
    for the periodic health-check ping). We decrypt with our private key, run the
    business logic (PIN verify + execute), and return the reply encrypted with the
    same AES key and the inverted IV. On a decryption failure we return 421, Meta's
    signal to refetch our public key.
    """
    if not wa_enabled():
        return HttpResponse(status=404)
    if request.method != "POST":
        return HttpResponse(status=405)

    try:
        declared_size = int(request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        declared_size = 0
    if declared_size > WHATSAPP_FLOW_BODY_MAX:
        return JsonResponse({"success": False, "message": "Payload too large"}, status=413)
    try:
        raw_body = request.body or b"{}"
    except RequestDataTooBig:
        return JsonResponse({"success": False, "message": "Payload too large"}, status=413)
    if len(raw_body) > WHATSAPP_FLOW_BODY_MAX:
        return JsonResponse({"success": False, "message": "Payload too large"}, status=413)

    # Meta signs Flows data-exchange requests exactly like webhook callbacks
    # (X-Hub-Signature-256 over the raw body, keyed on the app secret) — verify
    # them the same way. The envelope encryption alone doesn't authenticate the
    # sender (anyone holding our PUBLIC key can produce a decryptable body), so
    # without this check the endpoint accepts forged PIN submissions from any
    # origin. Mock mode (channel not live) accepts unsigned, as on the webhook.
    if not verify_signature(raw_body, request.headers.get("X-Hub-Signature-256", "")):
        record_flow_endpoint("?", "", "signature rejected")
        return JsonResponse({"success": False, "message": "Invalid signature"}, status=401)

    from .flows import form_over, handle_flow_request
    from .flows_crypto import FlowDecryptError, decrypt_request, encrypt_response

    try:
        body = json.loads(raw_body)
    except (ValueError, TypeError):
        record_flow_endpoint("?", "", "body was not JSON")
        return HttpResponse(status=400)
    if not isinstance(body, dict):
        record_flow_endpoint("?", "", "body was not an object")
        return HttpResponse(status=400)

    try:
        payload, aes_key, iv = decrypt_request(body)
    except FlowDecryptError as exc:
        # 421 => Meta refetches the endpoint's public key and retries. Recorded
        # because the customer sees only "Something went wrong" and this leaves
        # no other trace an operator can reach.
        record_flow_endpoint("?", "", f"decrypt failed: {exc}")
        return HttpResponse(status=421)

    action = str((payload or {}).get("action", "?"))[:24]
    over = ""
    try:
        response = handle_flow_request(payload)
        over = form_over(payload, response)
    except Exception as exc:  # noqa: BLE001
        # An exception here used to 500, which Meta renders to the customer as a
        # blank panel saying "Something went wrong. Try again later." — no screen,
        # no reason, and nothing recorded anywhere reachable. Answer with a real
        # sentence and keep the reason.
        logging.getLogger("whatsapp").exception("flow endpoint failed action=%s", action)
        record_flow_endpoint(action, "", f"{type(exc).__name__}: {exc}")
        # Built by the same helper every other ending uses, NOT by hand. The
        # hand-written version here omitted `status`, and SUCCESS declares both
        # `status` and `message` — a declared-but-absent property is precisely
        # the contract mismatch WhatsApp renders as "Couldn't load content. Try
        # again later." So the one screen whose job was to explain a failure in
        # words was itself unrenderable, and every exception on this endpoint
        # reached the customer as that message instead: no sentence, no reason,
        # and — because the payment is executed off this thread — often on a
        # payment that had already gone through.
        from .flows import _success_screen

        response = _success_screen(
            "Something went wrong on our side. Check your chat for the outcome — "
            "if you were charged and it didn't complete, it will auto-reverse.",
            status="failed")
    else:
        record_flow_endpoint(action, str(response.get("screen", ""))[:24])
    if over:
        # Encrypted like every other reply. Meta reads the 427, shows the sentence
        # and switches that button off.
        logging.getLogger("whatsapp").info("wa_form_over_shown")
        return HttpResponse(encrypt_response({"error_msg": over}, aes_key, iv),
                            content_type="text/plain", status=427)
    encrypted = encrypt_response(response, aes_key, iv)
    # Meta expects the raw base64 ciphertext as the body (not JSON-wrapped).
    return HttpResponse(encrypted, content_type="text/plain")


#: The last call Meta made to the Flows endpoint. Distinguishes the two halves of
#: "Something went wrong": if this timestamp does NOT move when the customer
#: reproduces, Meta never reached us (cold start, signature, networking); if it
#: moves and carries an error, the reason is right there.
FLOW_ENDPOINT_KEY = "wa_last_flow_endpoint"


#: The last CUSTOMER exchange (INIT/data_exchange), kept separately: Meta pings
#: the endpoint every couple of minutes, and a last-write-only record meant the
#: one interesting row — what we answered when a customer's Confirm failed —
#: was overwritten by routine pings within minutes of the incident it explained.
FLOW_EXCHANGE_KEY = "wa_last_flow_exchange"


def record_flow_endpoint(action: str, screen: str, error: str = "") -> None:
    """Park the last endpoint call where /healthz can report it. Carries the
    action, the screen answered, and any failure — never the decrypted payload,
    which is where the PIN and the identity numbers live."""
    from django.utils import timezone

    from .models import SystemSetting

    row = "|".join((timezone.now().isoformat(timespec="seconds"),
                    action or "?", screen or "", str(error)[:120]))[:255]
    try:
        SystemSetting.set(FLOW_ENDPOINT_KEY, row)
        if action not in ("ping", "?"):
            SystemSetting.set(FLOW_EXCHANGE_KEY, row)
    except Exception:  # noqa: BLE001 — diagnostics never break the endpoint
        logging.getLogger("whatsapp").debug("could not record flow endpoint call", exc_info=True)


def _rows(value) -> list:
    """value when it is a list, else nothing to iterate.

    The webhook's shape is Meta's to choose: {"entry": 1} made the loop raise.
    """
    return value if isinstance(value, list) else []


def _channel_values(event):
    """Route each change independently. A batch can span several numbers."""
    live = wa_live() or wa_mode() == "live"
    expected = str(settings.WHATSAPP.get("PHONE_NUMBER_ID") or "")
    for entry in _rows(event.get("entry")):
        if not isinstance(entry, dict):
            continue
        for change in _rows(entry.get("changes")):
            value = change.get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict):
                continue
            if live:
                metadata = value.get("metadata")
                if (not expected or not isinstance(metadata, dict)
                        or str(metadata.get("phone_number_id") or "") != expected):
                    continue
            yield value


def _live_metadata_valid(event):
    return wa_mode() != "live" or next(_channel_values(event), None) is not None


def _iter_messages(event):
    for value in _channel_values(event):
        for msg in _rows(value.get("messages")):
            if _valid_message(msg):
                yield msg


def _iter_statuses(event):
    for value in _channel_values(event):
        for st in _rows(value.get("statuses")):
            if (isinstance(st, dict) and _valid_id(st.get("id"))
                    and st.get("status") in ("sent", "delivered", "read", "failed")):
                yield st


def _valid_id(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and bool(value.strip())


def _valid_message(msg):
    # Reject malformed elements before logging or inserting them. An invalid
    # item must not make Meta replay a whole batch of valid messages.
    if not isinstance(msg, dict) or not _valid_id(msg.get("id")):
        return False
    sender, kind = msg.get("from"), msg.get("type", "")
    if not (isinstance(sender, str) and 0 < len(sender) <= 20 and sender.strip()
            and isinstance(kind, str)):
        return False
    if kind == "interactive":
        inter = msg.get("interactive")
        return isinstance(inter, dict) and all(
            not inter.get(k) or isinstance(inter[k], dict) for k in ("list_reply", "button_reply"))
    return not media.can_interpret(kind) or isinstance(msg.get(kind), dict)


def _apply_status(st: dict) -> None:
    """Delivery callback -> update the broadcast recipient + roll up counts.

    The rank comparison is a read-modify-write, so it has to happen under a row
    lock. Meta delivers "delivered" and "read" for the same message as separate
    webhook POSTs, which are handled inline on separate threads; unlocked, both
    can read the same stale status, both see their own value as an advance, and
    the later save clobbers the earlier — dropping "read" back to "delivered".
    Locking mirrors _claim_outbound and refresh_broadcast_counts in jobs.py.
    """
    from django.db import transaction as db_transaction

    mid, status = st.get("id", ""), st.get("status", "")
    if not mid or status not in ("sent", "delivered", "read", "failed"):
        return
    if status in ("delivered", "read"):
        from wallet.alerts import confirm_whatsapp_delivery

        if confirm_whatsapp_delivery(mid):
            return
    if status == "failed":
        # A transaction alert Meta accepted and then could not deliver, most
        # often because the customer's 24-hour window had closed: reopen it so
        # it goes again (as the template, for a closed window). Never allowed to
        # break the webhook, which Meta retries for every non-200.
        errors = _rows(st.get("errors"))
        first = errors[0] if errors and isinstance(errors[0], dict) else {}
        # Every failed message, whatever it was: one log line with Meta's code and
        # words, and an email to the operator when it is the account that is failing.
        from .delivery_watch import record_failure

        record_failure("status", first.get("code"), first.get("title"),
                       message=first.get("message"))
        try:
            from wallet.alerts import whatsapp_alert_failed

            if whatsapp_alert_failed(mid, first.get("code")):
                return
        except Exception:  # noqa: BLE001
            logging.getLogger("whatsapp").exception("txn_alert_status_failure_unhandled")
        try:
            from .how_to_video import first_reply_failed

            data = first.get("error_data")
            first_reply_failed(mid, first.get("code"), " ".join(str(x) for x in (
                first.get("title"), first.get("message"),
                data.get("details") if isinstance(data, dict) else None) if x))
        except Exception:  # noqa: BLE001
            logging.getLogger("whatsapp").exception("first_reply_status_failure_unhandled")

    broadcast_id = None
    with db_transaction.atomic():
        rec = (BroadcastRecipient.objects.select_for_update()
               .filter(wa_message_id=mid).first())
        if rec is None:
            return
        rank = {"queued": 0, "unknown": 0, "sent": 1, "delivered": 2, "read": 3}
        current_rank = rank.get(rec.status, 0)
        if status == "failed":
            # A late/out-of-order failure cannot undo confirmed delivery/read.
            if current_rank >= rank["delivered"]:
                return
        elif rank.get(status, 0) <= current_rank or (rec.status == "failed" and status == "sent"):
            return
        rec.status = status
        rec.error = ""
        if status == "failed":
            errors = _rows(st.get("errors"))
            first_error = errors[0] if errors and isinstance(errors[0], dict) else {}
            rec.error = str(first_error.get("code") or "delivery_failed")[:200]
        rec.save(update_fields=["status", "error"])
        broadcast_id = rec.broadcast_id

    # Outside the lock: it takes its own locks and does not need this row's.
    from .jobs import refresh_broadcast_counts
    refresh_broadcast_counts(broadcast_id)


# A bare 4-6 digit message is almost certainly a transaction PIN — redact it
# from the log regardless of flow state (an out-of-band or mistimed PIN would
# otherwise be persisted in clear and shown in the agent monitor).
# "123 456" too: a six-digit code read off an SMS is often typed in two halves.
_PIN_RE = BARE_CODE
# Same separator tolerance as the model sanitizer — see whatsapp/ai.py.
_LOG_IDENTIFIER_RE = re.compile(r"(?<![\d])\d(?:[ -]?\d){6,}(?![\d])")
_LOG_SHORT_CODE_RE = _SHORT_CODE
_LOG_CODE = "[code redacted]"


def _redact_chat_log(text: str, *, waiting: bool = False) -> str:
    """Minimise long-lived support-log PII while preserving conversation shape.

    Card numbers are collapsed first, however they are spaced — "4242 4242 4242
    4242" is four short groups, so neither the 7+-digit rule nor the bare-PIN
    mask would touch it, and a card in a support log is a card in every export
    of that log. Then, in a message that talks about a pin/otp/cvv, the digits said
    beside those words are masked too, and the amount beside them is kept.

    `waiting`: a sign-up, sign-in or payment page is open for a PIN or code, so
    any short number may be it. The words are kept: support has to be able to read
    what the customer asked for. When four digits or number words are still left after
    that, the message may be the PIN itself, and none of it is kept."""
    from .ai import _CARD_SHAPE, _luhn_ok
    from .pin_words import (SECRET_LENGTH, carries_code, mask_secrets, mask_while_waiting,
                            numbers_left, split_number_and_code)

    safe = str(text or "")
    if _PIN_RE.fullmatch(safe) or (waiting and carries_code(safe, form_open=True) == "bare"):
        return "[PIN]"
    # LINK is a short-lived banking-channel capability, even without a "PIN"
    # keyword. Keep it only in the encrypted work payload, never support logs.
    if re.fullmatch(r"(?:LINK\s+)?(?:[A-F0-9][ -]?){32,64}", safe.strip(), re.IGNORECASE):
        return "[WhatsApp link code]"

    def _card(m):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            return f"[card …{digits[-4:]}]"
        return m.group(0)

    safe = _CARD_SHAPE.sub(_card, safe)
    safe, unplaced = mask_secrets(safe, _LOG_CODE, form_open=waiting)
    safe = mask_emails(safe, lambda *_: "[email redacted]")
    if waiting:
        safe = split_number_and_code(safe, _LOG_CODE)

    def _ident(m):
        digits = re.sub(r"\D", "", m.group(0))
        if waiting and not re.fullmatch(r"0\d{10}|\d{10}", digits):
            return _LOG_CODE        # a PIN with a digit too many, or beside something else
        return f"[identifier …{digits[-4:]}]"

    safe = _LOG_IDENTIFIER_RE.sub(_ident, safe)
    if unplaced:
        safe = _LOG_SHORT_CODE_RE.sub(_LOG_CODE, safe)
    if not waiting:
        return safe
    safe = mask_while_waiting(safe, _LOG_CODE)
    return "[PIN]" if numbers_left(safe) >= SECRET_LENGTH else safe


def _logged_words(msisdn: str, said: str) -> str:
    """What the support log keeps of a typed message. Six digits on their own are
    hidden, unless the open question or form may have asked for an amount."""
    from .pin_words import hide_lone_code

    safe = _redact_chat_log(said, waiting=is_awaiting_pin(msisdn))
    hidden = hide_lone_code(safe, _LOG_CODE)
    return safe if hidden == safe or is_awaiting_amount(msisdn) else hidden


def _inbound_throttled(msisdn: str) -> bool:
    """Per-sender inbound throttle. Meta's source IP is shared, so the per-IP
    limiter can't help here — key on the sender number to bound link-code brute
    force and command/PIN flooding (30 msgs / minute / number). Honours
    RATELIMIT_ENABLE (off under tests) like the rest of the rate limiting."""
    if not getattr(settings, "RATELIMIT_ENABLE", True):
        return False
    key = f"wa:in:{opaque_cache_identifier('whatsapp-inbound', msisdn)}"
    return count_in_window(key, 60) > 30


def _number_changed(system) -> bool:
    """WhatsApp's notice that the customer on this number now uses another one. It
    has been named user_changed_number and customer_changed_number."""
    return isinstance(system, dict) and str(system.get("type")).endswith("_changed_number")


def _process(msg: dict) -> tuple[int, bool] | None:
    """Queue one message. Returns (row id, is a greeting) for a new message that
    was typed or tapped, for the caller to dispatch. A photo or voice note is
    left to the worker: it can take most of a minute."""
    mid = msg.get("id", "")
    frm = msg.get("from", "")
    # Real Meta messages always carry a stable id; without one we cannot dedupe,
    # so a forged/replayed payload (empty id slips past the partial-unique index)
    # would be processed repeatedly. Drop anything missing from/id.
    if not frm or not mid:
        return
    msg_type = msg.get("type") or ""
    is_text = msg_type == "text"
    text = msg.get("text")
    body = text.get("body", "") if is_text and isinstance(text, dict) else ""
    if msg_type == "button" and isinstance(msg.get("button"), dict):
        # A tap on a template's own button ("Stop promotions" under a campaign):
        # what the button says is what the customer said.
        body = msg["button"].get("text")
        is_text = isinstance(body, str) and bool(body)
    if not isinstance(body, str):
        body = ""
    is_flow_reply = False
    is_list_reply, list_tag = False, ""
    # A voice note or a photo is a message, not an unsupported event. Only the
    # REFERENCE is taken here — the id, and the caption a photo may carry. The
    # bytes are pulled in the worker, off the webhook thread, because Meta
    # retries a slow acknowledgement and a media download is the slowest thing
    # this channel does.
    media_id, media_caption = "", ""
    if media.can_interpret(msg_type):
        media_id = str((msg.get(msg_type) or {}).get("id") or "")
        media_caption = str((msg.get(msg_type) or {}).get("caption") or "")[:512]
    # Interactive replies (list rows / reply buttons) deliver an id we chose when
    # sending — the ids ARE the text the router understands ("1", "airtime", a
    # bank code…), so a tap is handled exactly like the user typing it.
    if msg.get("type") == "interactive":
        inter = msg.get("interactive") or {}
        if inter.get("type") == "nfm_reply" or inter.get("nfm_reply"):
            # A completed secure PIN Flow. The money already moved (and the receipt
            # was already sent) via the encrypted data-exchange endpoint — this is
            # just the "flow finished" callback, so record it and stop; never run
            # the text router or echo the flow payload.
            is_flow_reply = True
        else:
            picked = (inter.get("list_reply") or inter.get("button_reply") or {})
            if isinstance(picked.get("id"), str) and picked["id"]:
                body, _, list_tag = picked["id"].partition(LIST_TAG)
                is_text = True
                # A list row only means something to the picker that sent it;
                # the router must not read a stale "5" as the main menu's 5. A
                # list of three or fewer goes out as buttons, numbered the same.
                is_list_reply = bool(inter.get("list_reply")) or body.isdigit()
    # Cut before anything reads it (see MAX_TYPED). A NUL or half an emoji is legal in
    # Meta's JSON and cannot be stored: a message holding one could never be queued,
    # and every redelivery failed the same way.
    # Fancy-font letters are made ordinary here, so the log and its masking read them too.
    body = plain_letters(storable(body[:MAX_TYPED]))
    media_caption = plain_letters(storable(media_caption))
    # Mask a PIN before it ever touches the log/monitor — by flow state AND by
    # shape, so a PIN typed out-of-band is never stored in clear.
    looks_like_pin = bool(is_text and _PIN_RE.fullmatch(body or ""))
    if is_flow_reply:
        logged = "[flow completed]"
    elif looks_like_pin:
        logged = "[PIN]"
    elif is_awaiting_bvn(frm, body or media_caption):
        logged = "[BVN]"  # keep the BVN out of the message log, like the PIN
    elif media_id:
        # The transcript is NOT logged from here: it does not exist yet, and when
        # it does it goes through the same redaction every inbound body does.
        # What is recorded is that a voice note or a photo arrived.
        logged = f"[{msg_type}]" + (
            f" {_logged_words(frm, media_caption)}" if media_caption else "")
    else:
        logged = (_logged_words(frm, body) if body
                  else f"[{msg_type or 'non-text'}]")

    from .jobs import discard_inbound, enqueue_inbound, process_inbound_message

    # An old setup form can remain open on a customer's phone after retirement.
    # Discard its private input; a stale session must not leak it to chat or AI.
    private_setup_input = False
    if not is_flow_reply and (media_id or (is_text and len(re.sub(r"\D", "", body or "")) >= 4)):
        from .retired_setup import retired_setup_pending
        private_setup_input = retired_setup_pending(frm)
        if private_setup_input:
            body, logged = "", "[private setup input]"
            # Images, captions and voice notes can contain identity details too.
            # The private form has no media path: do not retain/download them or
            # send them to a transcription/vision provider while it is open.
            media_id, media_caption = "", ""

    if _inbound_throttled(frm):
        discard_inbound(
            message_id=mid, msisdn=frm, logged_text=logged, reason="throttled",
        )
        return
    try:
        row, _created = enqueue_inbound(
            message_id=mid, msisdn=frm, logged_text=logged,
            payload={"is_text": is_text, "body": body, "flow_reply": is_flow_reply,
                     "list_reply": is_list_reply, "list_tag": list_tag,
                     "tapped": msg_type in ("interactive", "button"),
                     # An emoji reaction to one of our messages (a thumbs-up on
                     # a receipt) is not a request: answering it with "I can only
                     # read text" is noise. Recorded, never answered.
                     "silent": msg_type == "reaction",
                     "moved": msg_type == "system" and _number_changed(msg.get("system")),
                     "retired_setup_input": private_setup_input,
                     "media_kind": msg_type if media_id else "",
                     "media_id": media_id, "media_caption": media_caption},
        )
    except Exception as exc:  # noqa: BLE001 — re-raised below; this is for visibility
        # A message that cannot even be QUEUED leaves no row anywhere, so the queue
        # looks empty and every diagnostic reports a healthy, idle channel while the
        # customer gets nothing. Record the failure before re-raising: the 500 is
        # correct (Meta retries; swallowing would lose the message outright), but it
        # must not be the only trace. The message text is deliberately not recorded.
        #
        # `accepted` with a 500 is the accurate pair: the callback itself was valid
        # (signed, well-formed, for our number) — we are the ones who failed it.
        from .ops import record_webhook

        record_webhook("whatsapp", verified=True, http_status=500,
                       action=f"enqueue_failed:{type(exc).__name__}")
        raise
    if getattr(settings, "WHATSAPP_PROCESS_INLINE", False):
        # raise_errors only outside production: in dev/tests a router bug should
        # blow up the request loudly. In production inline mode the job function
        # must swallow and RECORD the failure (attempts, processing_error, retry
        # lease) instead — a raise here would 500 the webhook, Meta would redeliver
        # for a row that is already queued and counted, and enough 500s get the
        # callback throttled. The row is durable either way; nothing is lost.
        process_inbound_message(
            row.pk,
            raise_errors=bool(getattr(settings, "DEBUG", False)
                              or getattr(settings, "TESTING", False)),
        )
    elif _created and is_text and body:
        return row.pk, (msg_type == "text"
                        and body.strip().lower() in ("hi", "menu", "hello", "start"))


# --------------------------------------------------------------------------- #
# linking (app side)
# --------------------------------------------------------------------------- #
@api
@ratelimit("whatsapp_link_start", limit=5, window=300)
@require_user
def link_start(request):
    """POST /api/whatsapp/link/start/ {access_token, transaction_pin}
    -> {success, code, wa_link, expires_in} — a code to send from WhatsApp.

    The PIN is required before a code is issued. A link grants a channel that can
    move money, so it is a privileged action, not a display: without this, anyone
    holding an unlocked phone (or a live session on a lost one) could bind their
    own WhatsApp to the account. The PIN check shares the app's brute-force
    lockout, so it cannot be ground down here either.
    """
    if not wa_enabled():
        return fail("WhatsApp banking is currently unavailable", status=503)
    user = request.user_obj
    from .auth_proof import credentials
    from .linking import issue_link

    credential_proof = credentials(user)
    pin_ok, pin_code, pin_message = evaluate_transaction_pin(
        user, text_field(request.data, "transaction_pin").strip())
    if not pin_ok:
        return fail(pin_message, status=429 if pin_code == "pin_locked" else 400)
    link = issue_link(user, credential_proof)
    if link is None:
        return fail("Your account details changed. Sign in again to connect WhatsApp.", status=409)
    code = link.link_code
    biz = settings.WHATSAPP.get("BUSINESS_NUMBER", "")
    wa_link = f"https://wa.me/{biz}?text=LINK%20{code}" if biz else ""
    return ok(success=True, code=code, wa_link=wa_link, pending_link_id=str(link.pk),
              expires_in=int(LINK_CODE_TTL.total_seconds()))


@api
@ratelimit("whatsapp_link_status", limit=30, window=300)
@require_user
def link_status(request):
    """POST /api/whatsapp/link/status/ {access_token} -> {success, linked, masked_number?}"""
    if not wa_enabled():
        return fail("WhatsApp banking is currently unavailable", status=503)
    link = request.user_obj.whatsapp_links.filter(status=WhatsAppLink.ACTIVE).first()
    if link is None:
        from .linking import pending_link_id

        return ok(success=True, linked=False, pending_link_id=pending_link_id(request.user_obj))
    n = link.wa_msisdn
    masked = ("•" * max(0, len(n) - 4) + n[-4:]) if n else ""
    return ok(success=True, linked=True, masked_number=masked, ai_enabled=link.ai_enabled)


@api
@require_user
def link_unlink(request):
    """POST /api/whatsapp/link/unlink/ {access_token} -> {success}

    Unlinking is how a customer cuts off a phone they no longer hold, so a
    payment that phone already armed must not stay confirmable from the
    secure Flow or the app hand-off after the link is gone."""
    from .linking import unlink

    unlink(request.user_obj)
    return ok(success=True, message="WhatsApp unlinked")


# --------------------------------------------------------------------------- #
# operator endpoints (staff only) — handover, agent reply, broadcast (§9-§11)
# --------------------------------------------------------------------------- #
# Role-gated like the rest of the operator surface: conversation actions need
# the `wa` capability, broadcasts the `broadcast` capability (portal.roles is
# the single role matrix both portals enforce server-side). A bare `is_staff`
# account without a role group resolves to read_only and is rejected here —
# previously any staff user could reply to chats or send broadcasts.
from portal.roles import require_cap


@api
@require_cap("wa")
def ops_handover(request):
    """POST /api/whatsapp/ops/handover/ {msisdn} — pause the bot, assign to agent."""
    msisdn = whatsapp_number(text_field(request.data, "msisdn"))
    if not msisdn:
        return fail("msisdn required")
    convo = ConversationState.for_msisdn(msisdn)
    before = {"status": convo.status, "ai_enabled": convo.ai_enabled}
    convo.status = ConversationState.HUMAN
    convo.ai_enabled = False
    convo.assigned_agent = request.user_obj
    convo.save()
    record_audit("conversation.handover", actor=request.user_obj, target=f"wa:{msisdn}",
                 before=before, after={"status": convo.status, "ai_enabled": False})
    return ok(success=True, status=convo.status)


@api
@require_cap("wa")
def ops_return_to_bot(request):
    """POST /api/whatsapp/ops/return-to-bot/ {msisdn} — re-enable the bot + AI."""
    msisdn = whatsapp_number(text_field(request.data, "msisdn"))
    if not msisdn:
        return fail("msisdn required")
    convo = ConversationState.for_msisdn(msisdn)
    convo.status = ConversationState.BOT
    convo.ai_enabled = True
    convo.assigned_agent = None
    convo.save()
    record_audit("conversation.return_to_bot", actor=request.user_obj, target=f"wa:{msisdn}")
    return ok(success=True, status=convo.status)


@api
@require_cap("wa")
def ops_reply(request):
    """POST /api/whatsapp/ops/reply/ {msisdn, text} — agent message to the user."""
    msisdn = whatsapp_number(text_field(request.data, "msisdn"))
    text = text_field(request.data, "text").strip()
    if not msisdn or not text:
        return fail("msisdn and text required")
    result = reply(msisdn, text, agent=True)
    if not result.get("success"):
        return fail(result.get("message", "WhatsApp delivery failed"), status=502)
    record_audit("conversation.agent_reply", actor=request.user_obj, target=f"wa:{msisdn}")
    return ok(success=True, message_id=result.get("message_id", ""))


@api
@require_cap("broadcast")
def ops_broadcast(request):
    """POST /api/whatsapp/ops/broadcast/ {template_name, category?, segment?, body_params?}
    -> holds the campaign for a different operator to approve."""
    from common import approvals

    if not wa_enabled():
        return fail("WhatsApp banking is currently unavailable", status=503)
    try:
        spec = validate_broadcast_spec(request.data)
        approval = approvals.submit(
            "whatsapp.broadcast", payload=spec, requested_by=request.user_obj,
            reason="WhatsApp template campaign",
        )
    except (ValueError, approvals.ApprovalError) as exc:
        return fail(str(exc))
    response = ok(
        success=True, pending_approval=True, approval_id=approval.pk,
        message="A second broadcast operator must approve this campaign.",
    )
    response.status_code = 202
    return response


# --------------------------------------------------------------------------- #
# Deep-link approval: authorise a pending WhatsApp action in the app
# --------------------------------------------------------------------------- #
def _resolve_approvable(request):
    """(pa, error_response). Shared by preview and execute so the two cannot
    drift on what a valid hand-off is.

    The cross-user check is the load-bearing line: the token rode through a chat
    message and an OS deep link, so possession proves nothing. Only a session
    belonging to the action's owner may see or approve it. The mismatch response
    is indistinguishable from "expired" — a wrong-user probe learns nothing
    about whether the token was real.
    """
    pa = resolve_approve_token(text_field(request.data, "token").strip())
    if pa is None or pa.user_id != request.user_obj.id:
        return None, fail("This request has expired or was already completed.", status=410)
    return pa, None


@api
@ratelimit("whatsapp_approve", limit=30, window=300)
@require_user
def approve_preview(request):
    """POST /api/whatsapp/approve/preview/ {access_token, token}
    -> {success, summary, action_type} — what the customer is about to authorise.

    The summary is built by the same function as the card in the chat, from the
    payment as it stands now. The copy kept from when the card was sent went on
    naming the first recipient after the form had been filled in for another.
    """
    if not wa_enabled():
        return fail("WhatsApp banking is currently unavailable", status=503)
    pa, err = _resolve_approvable(request)
    if err:
        return err
    from .router import _flow_summary

    # Where to send them BACK to. They came from a chat, approved with a
    # fingerprint, and were then left standing in the app — so the app needs the
    # thread's address to offer the return trip. Blank when the business number is
    # not configured, and the app falls back to opening WhatsApp itself.
    number = re.sub(r"\D", "", (settings.WHATSAPP or {}).get("BUSINESS_NUMBER", "") or "")
    return ok(success=True, action_type=pa.action_type,
              summary=_flow_summary(pa),
              return_to=f"https://wa.me/{number}" if number else "")


def _finish_in_worker(action_id: int) -> None:
    """An approval that raised after its PIN passed is an authorised action of
    unknown outcome (run_flow_execution claimed it before running it). Hand it to
    the durable worker, whose executors replay from the ledger by the action's
    key, so the customer gets the real result in the chat instead of an action
    that says "processing" until it is forgotten. An unlock moves no money and
    has no proof the worker could re-check: it is dropped and can be repeated."""
    import logging

    from .jobs import enqueue_flow_execution
    from .models import PendingAction
    from .router import EXECUTING_STATE

    try:
        live = PendingAction.objects.filter(pk=action_id, state=EXECUTING_STATE).first()
        if live is None:
            return
        if live.action_type == "unlock":
            live.delete()
            return
        enqueue_flow_execution(live)
        # The same safety net authorise_flow_execution uses for a worker that
        # is not running; the suite drives the queue itself.
        if not getattr(settings, "TESTING", False):
            from django.db import transaction as db_transaction

            from .jobs import drain_in_background
            db_transaction.on_commit(drain_in_background)
    except Exception:  # noqa: BLE001 — the 502 below must still reach the app
        logging.getLogger("whatsapp").exception("approve_execute could not queue pa=%s", action_id)


@api
@ratelimit("whatsapp_approve", limit=30, window=300)
@require_user
def approve_execute(request):
    """POST /api/whatsapp/approve/execute/ {access_token, token, transaction_pin}
    -> {success, message} — verifies the PIN and runs the armed action.

    The biometric happens on the DEVICE: a successful scan releases the cached
    transaction PIN from the OS keychain, exactly as in-app payments work. The
    server never trusts "a biometric happened" — it verifies the same PIN, with
    the same row-locked lockout, that every other surface verifies. This
    endpoint is therefore no weaker than the Flow it stands beside.

    Execution goes through run_flow_execution, so the freeze re-check and the
    idempotent executors are shared with the Flow path, and completing the
    action clears it — a hand-off token cannot be redeemed twice.
    """
    if not wa_enabled():
        return fail("WhatsApp banking is currently unavailable", status=503)
    pa, err = _resolve_approvable(request)
    if err:
        return err
    user = request.user_obj
    if pa.action_type == "unlock":
        from .router import _unlock_proof
        pa._unlock_proof = _unlock_proof(user, pa.msisdn)
    pin_ok, pin_code, pin_message = evaluate_transaction_pin(
        user, text_field(request.data, "transaction_pin").strip())
    if not pin_ok:
        return fail(pin_message, status=429 if pin_code == "pin_locked" else 400)
    from .router import run_flow_execution

    try:
        outcome = run_flow_execution(pa, user)
    except Exception:  # noqa: BLE001 — money paths are idempotent; never leak a stack
        import logging

        logging.getLogger("whatsapp").exception("approve_execute failed for pa=%s", pa.id)
        _finish_in_worker(pa.pk)
        return fail("We couldn't confirm the outcome yet. Check your transaction history before trying again, or contact support.",
                    status=502)
    # `success` means the approval was accepted and the action ran; `outcome` is
    # what happened to the money (success / pending / failed, or done when the
    # executor did not say). A failed transfer is still a completed approval, so
    # the app needs both to avoid showing "Payment approved" over a refusal.
    return ok(success=True, message=outcome, outcome=getattr(outcome, "status", "done"))


_EXPIRED_APPROVE_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>Zitch</title><style>body{margin:0;font-family:-apple-system,'Helvetica Neue',Roboto,sans-serif;
background:#EFF7F5;color:#0B1412;display:flex;min-height:100vh;align-items:center;justify-content:center;
text-align:center}.card{padding:40px 28px;max-width:340px}p{color:#3C4F4C;font-size:15px;line-height:1.55}
.mark{font-size:32px;font-weight:800;color:#066E66;letter-spacing:-.5px}</style></head><body><div class="card">
<div class="mark">Zitch</div><p>This approval link has expired or was already used. Go back to WhatsApp
and start again.</p></div></body></html>"""


def _approve_page(body: str, status: int = 200):
    """One of the two approval pages, allowed to run only the script and style in it."""
    nonce = secrets.token_urlsafe(24)
    for tag in ("script", "style"):
        body = body.replace(f"<{tag}>", f'<{tag} nonce="{nonce}">')
    response = HttpResponse(body, content_type="text/html; charset=utf-8", status=status)
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"     # this page's address is the link
    response["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    return response


@ratelimit("whatsapp_approve_short", limit=30, window=300)
def approve_short(request, code: str):
    """GET /a/<code> - the short approve link (zitch.ng/a/<code> forwards here).

    The code only points at a pending action; this rebuilds that action's signed
    hand-off and serves the same blank bounce page as /wa/approve/<...>. A code
    that is unknown, used or expired gets a page that says so and nothing else,
    so the short link reveals no more than the long one did.

    Rate limited per IP like the approve endpoints it leads to: the code is six
    characters, so without a limit the space could be swept for live codes."""
    from .flows import resolve_approve_token, sign_approve_token
    from .models import PendingAction

    if request.method != "GET":
        return HttpResponse(status=405)
    safe = re.sub(r"[^A-Za-z0-9]", "", code or "")[:12]
    pa = PendingAction.objects.filter(approve_code=safe).first() if safe else None
    handle = sign_approve_token(pa) if pa else ""
    if not handle or resolve_approve_token(handle) is None:
        return _approve_page(_EXPIRED_APPROVE_PAGE, status=404)
    return approve_handoff(request, handle)


def approve_handoff(request, token: str):
    """GET /wa/approve/<token> — the https bounce into the app.

    WhatsApp renders only http(s) links as tappable, so the chat cannot carry
    `zitch://` directly; this page immediately forwards into the app scheme and
    falls back to the store links for someone without the app.

    Deliberately unauthenticated and deliberately blank about the action: it
    renders no amount, no recipient, no state — anyone opening the link off a
    forwarded chat sees only a bounce page. The token is opaque here; every
    check (signature, expiry, session-user binding, PIN) happens in the
    authenticated API the app calls next.
    """
    import html

    if request.method != "GET":
        return HttpResponse(status=405)
    # The token is path material we reflect into a URL and into markup — keep
    # only the alphabet our tokens are made of so this page cannot be used to
    # smuggle arbitrary content into an app link.
    safe = re.sub(r"[^A-Za-z0-9._-]", "", token or "")[:128]
    app_url = html.escape(f"zitch://waapprove?token={safe}")
    links = getattr(settings, "ZITCH_LINKS", {}) or {}
    store = html.escape(links.get("APP") or "https://zitch.ng/app")
    body = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>Open Zitch</title>
<style>
  body{{margin:0;font-family:-apple-system,'Helvetica Neue',Roboto,sans-serif;
       background:#EFF7F5;color:#0B1412;display:flex;min-height:100vh;
       align-items:center;justify-content:center;text-align:center}}
  .card{{padding:40px 28px;max-width:340px}}
  .mark{{font-size:32px;font-weight:800;color:#066E66;letter-spacing:-.5px}}
  p{{color:#3C4F4C;font-size:15px;line-height:1.55}}
  a.btn{{display:inline-block;margin-top:14px;background:#066E66;color:#fff;
       text-decoration:none;font-weight:700;padding:14px 26px;border-radius:999px}}
  a.store{{display:block;margin-top:18px;color:#066E66;font-size:14px}}
</style></head><body><div class="card">
<div class="mark">Zitch</div>
<p>Opening the Zitch app to approve your payment…</p>
<a class="btn" href="{app_url}">Open the app</a>
<a class="store" href="{store}">Don't have the app? Get Zitch</a>
</div>
<script>
  // Paint the fallback before asking the in-app browser to hand off. An
  // immediate custom-scheme navigation left WhatsApp's webview on a blank
  // spinner on devices that block non-user-initiated app launches.
  window.setTimeout(function () {{ window.location.href = document.querySelector("a.btn").href; }}, 650);
</script>
</body></html>"""
    return _approve_page(body)
