"""WhatsApp Cloud API egress + inbound signature check.

Mirrors the rest of Zitch: with no WHATSAPP_TOKEN the channel runs in MOCK mode
(outbound is logged, inbound signatures are accepted) so the whole flow is
testable without a Meta app. Real Graph API calls kick in once keys are set.
"""
import contextvars
import hashlib
import hmac
import logging
import threading
import time
from contextlib import contextmanager

import requests
from django.conf import settings

from common.http import mask_pii
from common.http_pool import pooled_session

log = logging.getLogger("whatsapp")


def _graph():
    """One pooled HTTPS connection pool for every Graph API call.

    Outbound sends used to build a throwaway session each time, paying a TCP and
    TLS handshake before every single WhatsApp message — and again for the second
    message whenever a command answers with two. See common.http_pool.
    """
    return pooled_session("whatsapp-graph")


def _cfg() -> dict:
    return settings.WHATSAPP


def wa_mode() -> str:
    mode = str(_cfg().get("MODE") or "").strip().lower()
    if mode in {"disabled", "sandbox", "live"}:
        return mode
    if _cfg().get("TOKEN") and _cfg().get("PHONE_NUMBER_ID"):
        return "live"
    return "sandbox" if (getattr(settings, "DEBUG", False)
                          or getattr(settings, "TESTING", False)) else "disabled"


def wa_enabled() -> bool:
    return wa_mode() != "disabled"


def wa_live() -> bool:
    return (wa_mode() == "live" and bool(_cfg().get("TOKEN"))
            and bool(_cfg().get("PHONE_NUMBER_ID")))


def _offline_result(kind: str, msisdn: str = "") -> dict:
    if wa_mode() == "disabled":
        return {"success": False, "disabled": True,
                "message": "WhatsApp banking is currently unavailable"}
    log.debug("wa_sandbox_send kind=%s recipient=%s", kind, mask_pii(msisdn))
    return {"success": True, "mock": True, "message_id": ""}


def flows_live() -> bool:
    """True when the secure PIN Flow is fully configured: the channel is live AND
    a published Flow ID + our decryption key are set. Until then the router falls
    back to the SMS confirmation code, so nothing breaks before Meta business
    verification is done (verify-before-live)."""
    flow = getattr(settings, "WHATSAPP_FLOW", {}) or {}
    return bool(wa_live() and flow.get("FLOW_ID") and flow.get("PRIVATE_KEY"))


def verify_signature(raw_body: bytes, header: str) -> bool:
    """Validate Meta's X-Hub-Signature-256 (HMAC-SHA256 of the raw body).

    With no APP_SECRET configured (mock mode) we accept, matching how the money-provider mocks (which accept
    unsigned in mock mode) behave â€” so tests and local runs work unsigned.
    """
    if wa_mode() == "disabled":
        return False
    secret = _cfg().get("APP_SECRET", "")
    if wa_mode() == "sandbox" and not secret:
        return bool(getattr(settings, "DEBUG", False) or getattr(settings, "TESTING", False))
    if not secret:
        # Accept unsigned ONLY when the channel is in mock mode (no live creds) â€”
        # then Meta isn't actually wired and there's no real callback to forge.
        # Once the channel is LIVE we fail closed (reject) on a missing secret, and
        # settings.py raises at boot if APP_SECRET is unset while live, so a
        # production WhatsApp channel can never silently accept a forged callback
        # that would impersonate a linked user's number. (Independent of DEBUG, so
        # the test runner â€” which forces DEBUG=False â€” still exercises mock mode.)
        return False
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    # Bytes, not str: compare_digest raises TypeError on a non-ASCII str, which
    # turned a forged header into a 500 instead of a refusal.
    return hmac.compare_digest(
        expected.encode(), header.split("=", 1)[1].encode("utf-8", "surrogatepass"))


def _message_result(response) -> dict:
    """Reduce a Graph response to the non-sensitive fields callers need."""
    try:
        data = response.json() if response.content else {}
    except (TypeError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    error = data.get("error") if isinstance(data.get("error"), dict) else {}
    status = int(getattr(response, "status_code", 0) or 0)
    messages = data.get("messages")
    first = messages[0] if isinstance(messages, list) and messages else None
    mid = first.get("id") if isinstance(first, dict) else None
    if response.ok and (not 200 <= status < 300 or error or not isinstance(mid, str)
                        or not mid.strip() or len(mid) > 128):
        # An untrackable acknowledgement cannot establish acceptance. The
        # sender may have succeeded, so do not issue an immediate second send.
        return {"success": False, "message_id": "", "uncertain": True,
                "retryable": False, "error_code": "invalid_acknowledgement",
                "message": "WhatsApp delivery could not be confirmed"}
    result = {
        "success": bool(response.ok),
        "message_id": mid if response.ok else "",
    }
    if not result["success"]:
        result.update({
            # Meta's own words. error_code alone (e.g. a bare 131009) has cost
            # DAYS across this project: the message and error_data.details name
            # the offending parameter — "screen not found", "invalid flow_id" —
            # and carry no customer data, so they are safe to log and return.
            "error_detail": "; ".join(str(x) for x in (
                error.get("message"),
                (error.get("error_data") or {}).get("details")
                if isinstance(error.get("error_data"), dict) else None,
            ) if x)[:300],
            "error_code": error.get("code") or status or "provider_error",
            "message": "WhatsApp provider rejected the request",
            # A 429 is an explicit refusal and is safe to retry. A 5xx may have
            # accepted the message before failing, so automatic retry could duplicate it.
            "retryable": status == 429,
            "uncertain": status >= 500 or status == 0,
        })
    return result


def _send_chat(url, payload, headers, msisdn):
    started = time.monotonic()
    try:
        response = _graph().post(url, json=payload, headers=headers, timeout=15)
        return _log_if_rejected(response, msisdn)
    except requests.RequestException as exc:
        log.warning("wa_send_failed recipient=%s error_type=%s",
                    mask_pii(msisdn), type(exc).__name__)
        from .delivery_watch import record_failure

        record_failure("send", "network", None,
                       message=f"Meta is not reachable ({type(exc).__name__})")
        return {"success": False, "message": "WhatsApp delivery failed"}
    finally:
        log.info("wa_graph_send ms=%d", (time.monotonic() - started) * 1000)
        spent("send_ms", started)
        note(sends=noted().get("sends", 0) + 1)


def send_text(msisdn: str, text: str) -> dict:
    """Send a plain-text WhatsApp message. Returns {success, message_id?, ...}."""
    if not wa_live():
        return _offline_result("text", msisdn)
    url = f"{_cfg()['BASE_URL']}/{_cfg()['PHONE_NUMBER_ID']}/messages"
    headers = {"Authorization": f"Bearer {_cfg()['TOKEN']}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": msisdn,
        "type": "text",
        "text": {"body": text[:4096]},
    }
    return _send_chat(url, payload, headers, msisdn)


def show_typing(message_id: str) -> bool:
    """Mark a customer's message read and show "typing..." while it is answered.

    WhatsApp clears the indicator when the reply arrives, or after 25 seconds.
    Cosmetic: a short timeout, never retried, and any failure is only logged at
    debug, because the reply itself does not depend on it."""
    if not wa_live() or not message_id:
        return False
    url = f"{_cfg()['BASE_URL']}/{_cfg()['PHONE_NUMBER_ID']}/messages"
    try:
        response = _graph().post(
            url, headers={"Authorization": f"Bearer {_cfg()['TOKEN']}"}, timeout=(2, 4),
            json={"messaging_product": "whatsapp", "status": "read",
                  "message_id": message_id, "typing_indicator": {"type": "text"}})
        return bool(response.ok)
    except requests.RequestException as exc:
        log.debug("wa_typing_not_shown error_type=%s", type(exc).__name__)
        return False


#: The WhatsApp id of the message being answered on this thread, until used.
_ANSWERING = contextvars.ContextVar("wa_answering", default="")


#: What is learnt while one message (or one form exchange) is handled: who
#: answered it, whether anything went out, and the waits. None outside one.
_NOTES = contextvars.ContextVar("wa_notes", default=None)
_WAITS = ("model_ms", "bank_ms", "send_ms", "sends")


@contextmanager
def measuring():
    """Collect notes and waits. A message handled inside a form request also
    counts its waits towards the form's."""
    outer, notes = _NOTES.get(), {}
    token = _NOTES.set(notes)
    try:
        yield notes
    finally:
        _NOTES.reset(token)
        if outer is not None:
            for key in _WAITS:
                if key in notes:
                    outer[key] = outer.get(key, 0) + notes[key]


def note(**facts) -> None:
    """Keep a fact about the message being handled. Nothing is written here: the
    job's final update and log line read it. Does nothing outside a job."""
    notes = _NOTES.get()
    if notes is not None:
        notes.update(facts)


def noted() -> dict:
    notes = _NOTES.get()
    return notes if notes is not None else {}


def spent(key: str, started: float) -> None:
    """Add the milliseconds since `started` (time.monotonic) to a wait."""
    notes = _NOTES.get()
    if notes is not None:
        notes[key] = notes.get(key, 0) + int((time.monotonic() - started) * 1000)


@contextmanager
def answering(message_id: str):
    token = _ANSWERING.set(str(message_id or ""))
    try:
        with measuring():
            yield
    finally:
        _ANSWERING.reset(token)


def typing_while_waiting() -> None:
    """Show "typing..." because the next step is a wait: the assistant's model or
    the bank. At most once per message, and on its own thread so the wait is not
    made longer.

    Only before a wait. WhatsApp clears the indicator when a reply arrives, so
    one that lands after a quick reply would stay up for 25 seconds."""
    message_id = _ANSWERING.get()
    if not message_id or not wa_live() or not getattr(settings, "WHATSAPP_TYPING_INDICATOR", True):
        return
    _ANSWERING.set("")
    try:
        threading.Thread(target=show_typing, args=(message_id,), name="wa-typing",
                         daemon=True).start()
    except RuntimeError:            # no more threads: the reply matters, this does not
        log.debug("wa_typing_not_started")


def _log_if_rejected(response, msisdn: str) -> dict:
    """Reduce the response AND, unlike a bare `_message_result` call, make a
    non-2xx failure observable. It never raises, so `reply()` and the inbound job
    both read "no exception" as success — without this log line, Meta refusing a
    send (expired WHATSAPP_TOKEN, recipient not on the app's allowed-testers list,
    etc.) leaves no trace anywhere: not in the logs, not in WaMessageLog, not in
    any health counter."""
    result = _message_result(response)
    if not result["success"]:
        log.warning("wa_send_rejected recipient=%s status=%s error_code=%s detail=%r",
                    mask_pii(msisdn), getattr(response, "status_code", 0),
                    result.get("error_code"), result.get("error_detail", ""))
        from .delivery_watch import record_failure

        record_failure("send", result.get("error_code"), None,
                       message=result.get("error_detail"))
    return result


def _send_payload(msisdn: str, payload: dict, mock_note: str, *, address: str = "to") -> dict:
    """POST an arbitrary message payload to the Cloud API (shared by the
    interactive senders). MOCK mode logs and returns success. ``address`` is the
    field that says who it is for: "to" takes a number, "recipient" a user ID."""
    if not wa_live():
        return _offline_result(str(payload.get("type") or "interactive"), msisdn)
    url = f"{_cfg()['BASE_URL']}/{_cfg()['PHONE_NUMBER_ID']}/messages"
    headers = {"Authorization": f"Bearer {_cfg()['TOKEN']}", "Content-Type": "application/json"}
    return _send_chat(url, {"messaging_product": "whatsapp", address: msisdn, **payload},
                      headers, msisdn)


def ask_for_number(user_id: str, body: str) -> dict:
    """A message with WhatsApp's own "share my phone number" button, for a customer
    WhatsApp names only by a user ID (see usernames.py)."""
    return _send_payload(user_id, {
        "recipient_type": "individual", "type": "interactive", "interactive": {
            "type": "request_contact_info", "body": {"text": body[:1024]},
            "action": {"name": "request_contact_info"}}}, "[ask for number]", address="recipient")


def send_buttons(msisdn: str, body: str, buttons: list, tag: str = "",
                 video_id: str = "") -> dict:
    """Interactive reply-buttons message (max 3). ``buttons`` = [(id, title), ...] â€”
    tapping one delivers the id back to the webhook, so ids should be the exact
    text the router already understands (e.g. "airtime"). ``video_id`` puts an
    uploaded video above the text."""
    payload = {"type": "interactive", "interactive": {
        "type": "button", "body": {"text": body[:1024]},
        "action": {"buttons": [{"type": "reply", "reply": {"id": str(bid)[:200] + tag, "title": str(title)[:20]}}
                               for bid, title in buttons[:3]]}}}
    if video_id:
        payload["interactive"]["header"] = {"type": "video", "video": {"id": video_id}}
    return _send_payload(msisdn, payload, f"[buttons] {body} {[b[0] for b in buttons]}")


def _record_button(msisdn: str, header: str, body: str, cta: str, result: dict) -> None:
    """Put a button message in the chat log, so the console shows it (26 Dec 2026:
    every "Verify your identity" button was sent and none could be seen there).
    The label only - the link and the form's token are never written. Never raises."""
    try:
        from django.db import transaction

        from .router import _log_out

        with transaction.atomic():
            _log_out(msisdn, "\n".join(p for p in (header, body, f"[button: {cta}]") if p), result)
    except Exception:  # noqa: BLE001 - the message has gone; a missing log line is not a failure
        log.warning("wa_button_log_failed", exc_info=True)


def send_cta_url(msisdn: str, body: str, url: str, cta: str = "Open",
                 header: str = "", footer: str = "",
                 allow_text_fallback: bool = True) -> dict:
    """Interactive CTA-URL message — a labelled BUTTON that opens `url`.

    Used instead of pasting the link into the body. A bare https:// URL in a bank's
    chat is the exact shape of a phishing message, and one carrying the customer's
    own BVN in its query string is worse: WhatsApp renders it as tappable text with
    the whole query visible, and it stays in their history. The CTA button shows the
    label and hides the target, and it opens in WhatsApp's own in-app browser rather
    than handing the customer to whatever app claims https.

    Falls back to a plain text message if the Cloud API rejects the interactive type
    (older API versions do), because a link the customer can still tap beats a step
    that silently never arrives — but ONLY when the caller allows it. A URL whose
    query string carries a secret or an identity number must never be pasted into a
    thread as a consolation prize: that is the harm the button was preventing, and a
    fallback that undoes it on an unrelated API error is worse than no message.
    """
    interactive = {"type": "cta_url",
                   "body": {"text": body[:1024]},
                   "action": {"name": "cta_url",
                              "parameters": {"display_text": (cta or "Open")[:20], "url": url}}}
    if header:
        interactive["header"] = {"type": "text", "text": header[:60]}
    if footer:
        interactive["footer"] = {"text": footer[:60]}
    res = _send_payload(msisdn, {"type": "interactive", "interactive": interactive},
                        f"[cta_url] {cta} -> {url}")
    if res.get("success"):
        _record_button(msisdn, header, body, cta or "Open", res)
        return res
    if not allow_text_fallback:
        log.warning("wa_cta_url_rejected recipient=%s — no text fallback (sensitive URL)",
                    mask_pii(msisdn))
        _record_button(msisdn, header, body, cta or "Open", res)
        return res
    log.warning("wa_cta_url_rejected recipient=%s — falling back to a text link",
                mask_pii(msisdn))
    res = send_text(msisdn, f"{body}\n\n{url}")
    _record_button(msisdn, header, body, cta or "Open", res)
    return res


def send_list(msisdn: str, body: str, rows: list,
              button_label: str = "Choose", section_title: str = "Options",
              tag: str = "") -> dict:
    """Interactive list message (max 10 rows). ``rows`` = [(id, title, description)] â€”
    tapping a row delivers its id to the webhook (ids = text the router expects)."""
    payload = {"type": "interactive", "interactive": {
        "type": "list", "body": {"text": body[:1024]},
        "action": {"button": button_label[:20], "sections": [{
            "title": section_title[:24],
            "rows": [{"id": str(rid)[:180] + tag, "title": str(title)[:24],
                      "description": str(desc or "")[:72]}
                     for rid, title, desc in rows[:10]]}]}}}
    return _send_payload(msisdn, payload, f"[list] {body} {[r[0] for r in rows]}")


def send_flow(msisdn: str, flow_token: str, header: str, body: str,
              screen: str, screen_data: dict, cta: str = "",
              on_open: str = "navigate", footer: str = "") -> dict:
    """Send an interactive Flow message - the secure PIN pad.

    `on_open` decides WHO picks the first screen when the customer taps the
    button, and the difference matters more than it looks:

    * ``navigate`` bakes `screen` and `screen_data` INTO the message. WhatsApp
      renders them on the device with no request to us, so the card opens
      instantly and opens even if our endpoint is down. It also means the card
      never stops opening. A WhatsApp message cannot be recalled, expired or
      disabled by the business that sent it, so a card from last week still
      opens with last week's amount - and the customer can type their PIN into a
      payment that has already completed before anything tells them otherwise.
    * ``data_exchange`` sends no screen at all. Tapping the button calls our
      endpoint (action ``INIT``) and OUR reply picks the screen, so server state
      decides: a card whose payment is finished answers with the terminal screen
      instead of a PIN pad.

    The money confirm therefore uses data_exchange; everything else keeps
    navigate. The trade is that opening the card now needs the endpoint, so if it
    is down the card will not open. That is not a NEW dependency - the endpoint
    has always been required to complete a payment - it just fails before a PIN
    is typed instead of after, which is the better half of the same outage.

    `screen` is still passed either way: rejection logging is keyed on it, and
    the fields the caller persisted are what INIT answers with.
    """
    cfg = getattr(settings, "WHATSAPP_FLOW", {}) or {}
    parameters = {
        "flow_message_version": "3",
        "flow_token": flow_token,
        "flow_id": cfg.get("FLOW_ID", ""),
        "flow_cta": (cta or cfg.get("CTA", "Confirm with PIN"))[:30],
        "flow_action": on_open,
    }
    if on_open == "navigate":
        # Only legal for navigate. Naming a screen alongside data_exchange is a
        # contradiction - the endpoint is the thing being asked which screen to
        # show - and Meta rejects the message for it.
        parameters["flow_action_payload"] = {"screen": screen, "data": screen_data}
    payload = {"type": "interactive", "interactive": {
        "type": "flow",
        "body": {"text": body[:1024]},
        "action": {"name": "flow", "parameters": parameters},
    }}
    if header:
        # Optional: the approved "Tap X to use the secure form" cards carry their
        # title in bold inside the body instead.
        payload["interactive"]["header"] = {"type": "text", "text": header[:60]}
    if footer:
        # WhatsApp's small grey line under the card - the only small text a
        # chat message can carry (max 60 characters).
        payload["interactive"]["footer"] = {"text": footer[:60]}
    res = _send_payload(msisdn, payload, f"[flow] {header} -> {screen}")
    if not res.get("success"):
        _record_flow_rejection(screen, res)
    _record_button(msisdn, header, body, parameters["flow_cta"], res)
    return res


#: Where the last Flow rejection is parked so /healthz can report it.
LAST_FLOW_ERROR_KEY = "wa_last_flow_error"


def _record_flow_rejection(screen: str, res: dict) -> None:
    """Park Meta's rejection where an operator can actually reach it.

    The reason is already logged, but reading it means shell access to the
    host's log stream while reproducing the failure — which is why diagnosing
    "the secure entry screen didn't go through" has repeatedly meant guessing
    from symptoms instead. The rejection is about OUR request (a screen name, a
    flow id, a parameter), so it carries no customer data; the recipient is
    deliberately not stored.
    """
    from django.utils import timezone

    try:
        from .models import SystemSetting

        SystemSetting.set(LAST_FLOW_ERROR_KEY, "|".join((
            timezone.now().isoformat(timespec="seconds"),
            str(screen),
            str(res.get("error_code", "")),
            str(res.get("error_detail", ""))[:150],
        ))[:255])
    except Exception:  # noqa: BLE001 — never let diagnostics break a send path
        log.debug("could not record flow rejection", exc_info=True)


def last_flow_error() -> dict:
    """The most recent Flow send Meta refused: when, which screen, and its own
    words. Empty when no Flow send has ever been rejected."""
    try:
        from .models import SystemSetting

        raw = SystemSetting.get(LAST_FLOW_ERROR_KEY, "")
    except Exception:  # noqa: BLE001
        return {}
    if not raw:
        return {}
    parts = (raw.split("|", 3) + ["", "", "", ""])[:4]
    return {"at": parts[0], "screen": parts[1], "code": parts[2], "detail": parts[3]}


def send_image(msisdn: str, image_url: str, caption: str = "") -> dict:
    """Send an image message (e.g. a biller/bank logo or the Zitch mark) with an
    optional caption. Meta fetches the image from `image_url`, so it must be a
    public URL. MOCK mode logs and returns success."""
    if not wa_live():
        return _offline_result("image", msisdn)
    url = f"{_cfg()['BASE_URL']}/{_cfg()['PHONE_NUMBER_ID']}/messages"
    headers = {"Authorization": f"Bearer {_cfg()['TOKEN']}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": msisdn,
        "type": "image",
        "image": {"link": image_url, "caption": caption[:1024]},
    }
    try:
        r = _graph().post(url, json=payload, headers=headers, timeout=15)
        return _log_if_rejected(r, msisdn)
    except requests.RequestException as exc:
        log.warning("wa_image_send_failed recipient=%s error_type=%s",
                    mask_pii(msisdn), type(exc).__name__)
        return {"success": False, "message": "WhatsApp delivery failed"}


def upload_media(data: bytes, mime: str, filename: str) -> str:
    """Upload bytes to the WhatsApp Cloud media store and return the media id
    (empty string on failure / mock). The id is single-account, short-lived, and
    referenced by a subsequent message send."""
    if not wa_live():
        if wa_mode() == "sandbox":
            log.debug("wa_sandbox_upload mime=%s bytes=%s", mime, len(data))
            return "mock-media-id"
        return ""
    url = f"{_cfg()['BASE_URL']}/{_cfg()['PHONE_NUMBER_ID']}/media"
    try:
        r = _graph().post(
            url,
            headers={"Authorization": f"Bearer {_cfg()['TOKEN']}"},
            data={"messaging_product": "whatsapp", "type": mime},
            files={"file": (filename, data, mime)},
            timeout=30,
        )
        return (r.json() if r.content else {}).get("id", "") if r.ok else ""
    except requests.RequestException as exc:
        log.warning("wa_media_upload_failed error_type=%s", type(exc).__name__)
        return ""


#: The most we will pull down for one inbound voice note or photo. Meta caps
#: uploads well above this (16MB audio, 5MB images), but we are about to hold the
#: bytes in memory on a worker and then base64 them into a model request, which
#: inflates them by a third. A customer cannot say anything about a payment that
#: needs more than this, and a cap is the difference between a big message and an
#: OOM on a dyno that is also serving /healthz.
MAX_INBOUND_MEDIA = 8 * 1024 * 1024


def download_media(media_id: str) -> tuple[bytes, str]:
    """Fetch an inbound media object by id -> (bytes, mime). ("", "") on failure.

    Two hops, both authenticated: Meta gives a short-lived, single-use URL from
    the id, and the URL itself still needs the bearer token — an unauthenticated
    GET of it returns 401, which is the trap this function exists to hide.

    Never raises. A voice note we cannot fetch is answered by asking the customer
    to type it, which is a far better outcome than a webhook retry storm.
    """
    if not media_id or not wa_live():
        return b"", ""
    auth = {"Authorization": f"Bearer {_cfg()['TOKEN']}"}
    try:
        meta = _graph().get(f"{_cfg()['BASE_URL']}/{media_id}", headers=auth, timeout=15)
        if not meta.ok:
            log.warning("wa_media_lookup_failed status=%s", meta.status_code)
            return b"", ""
        info = meta.json() if meta.content else {}
        url = info.get("url") or ""
        if not url:
            return b"", ""
        # Streamed and capped rather than read whole: `file_size` is Meta's claim
        # about the object, not a promise about the bytes on the wire, and this
        # runs on a shared worker.
        with _graph().get(url, headers=auth, timeout=30, stream=True) as resp:
            if not resp.ok:
                log.warning("wa_media_fetch_failed status=%s", resp.status_code)
                return b"", ""
            chunks, total = [], 0
            for chunk in resp.iter_content(64 * 1024):
                total += len(chunk)
                if total > MAX_INBOUND_MEDIA:
                    log.warning("wa_media_too_large bytes_over=%s", MAX_INBOUND_MEDIA)
                    return b"", ""
                chunks.append(chunk)
        mime = (info.get("mime_type") or resp.headers.get("Content-Type") or "").split(";")[0]
        return b"".join(chunks), mime.strip()
    except requests.RequestException as exc:
        log.warning("wa_media_download_failed error_type=%s", type(exc).__name__)
        return b"", ""


def send_image_media(msisdn: str, media_id: str, caption: str = "") -> dict:
    """Send a previously-uploaded image by media id, so it renders INLINE in the
    chat rather than as a file card. `send_image` posts a public link instead;
    this one is for bytes we generated ourselves and never published."""
    image = {"id": media_id}
    if caption:
        image["caption"] = caption[:1024]
    return _send_payload(msisdn, {"type": "image", "image": image}, "[image] receipt")


def send_video_media(msisdn: str, media_id: str, caption: str = "") -> dict:
    """Send a previously-uploaded MP4 by media id, so it plays INLINE in the chat.

    WhatsApp takes H.264 video with AAC sound up to 16 MB, and Android does not
    play the High profile or B-frames."""
    video = {"id": media_id}
    if caption:
        video["caption"] = caption[:1024]
    return _send_payload(msisdn, {"type": "video", "video": video}, "[video]")


def send_document(msisdn: str, media_id: str, filename: str, caption: str = "") -> dict:
    """Send a previously-uploaded document (e.g. a receipt JPEG) as a downloadable
    file with `filename` and an optional caption."""
    doc = {"id": media_id, "filename": filename[:240]}
    if caption:
        doc["caption"] = caption[:1024]
    return _send_payload(msisdn, {"type": "document", "document": doc},
                         f"[document] {filename}")


def send_template(msisdn: str, template_name: str, params: list | None = None, lang: str = "en_US") -> dict:
    """Send a pre-approved template message (used for broadcasts outside the
    24-hr window). MOCK mode logs and returns success."""
    if not wa_live():
        result = _offline_result("template", msisdn)
        if result.get("success"):
            result["message_id"] = "mock-template"
        return result
    components = (
        [{"type": "body", "parameters": [{"type": "text", "text": str(p)} for p in params]}]
        if params else []
    )
    payload = {
        "messaging_product": "whatsapp", "to": msisdn, "type": "template",
        "template": {"name": template_name, "language": {"code": lang}, "components": components},
    }
    try:
        r = _graph().post(
            f"{_cfg()['BASE_URL']}/{_cfg()['PHONE_NUMBER_ID']}/messages",
            json=payload,
            headers={"Authorization": f"Bearer {_cfg()['TOKEN']}", "Content-Type": "application/json"},
            timeout=15,
        )
        # Route through _log_if_rejected like every other send path. Without it
        # an HTTP-level refusal (unapproved/paused template, parameter-count
        # mismatch, expired token) produced no log line at all — only a
        # per-recipient error_code on the broadcast row — so a campaign failing
        # for a reason Meta spelled out was diagnosable only by querying rows.
        return _log_if_rejected(r, msisdn)
    except requests.RequestException as exc:
        log.warning("wa_template_send_uncertain recipient=%s error_type=%s",
                    mask_pii(msisdn), type(exc).__name__)
        return {"success": False, "uncertain": True,
                "message": "WhatsApp delivery status unknown"}


#: How long a Flow report stays good for. The thing it watches — a hand-publish
#: in WhatsApp Manager — changes on human timescales, so minutes of staleness
#: costs nothing and re-asking Meta on every probe costs a great deal (below).
FLOW_REPORT_TTL = 300

#: (monotonic_deadline, report). Process-local on purpose: the value is small,
#: cheap to recompute once per process, and must stay readable when Redis is the
#: thing that is broken.
_flow_report_cache: tuple[float, dict] | None = None
_flow_report_lock = threading.Lock()


def published_flow_report(*, force: bool = False, flow_id: str | None = None) -> dict:
    """Cached wrapper over :func:`_published_flow_report`.

    /healthz is unauthenticated — it has to be, the platform probes it without
    credentials — and this is the only reading on it that leaves the process.
    Uncached it made up to three Graph calls at a 15s timeout each, on a dyno
    running `--workers 1 --threads 8`: eight concurrent GETs of a public URL
    could hold every worker thread for the better part of a minute and take the
    API down without a single authenticated request. That is a denial of service
    with no attacker sophistication at all, and it can also happen by accident
    when Meta is slow and the platform's own health check retries.

    So: one refresh per TTL, and only ever one refresh in flight. A caller that
    arrives while another thread is asking Meta gets the previous answer (or
    `{"status": "refreshing"}` if there isn't one) rather than queueing behind
    the network. Tests and explicit callers pass force=True.
    """
    global _flow_report_cache

    # An operator inspecting a replacement draft must never receive the cached
    # report for the configured customer Flow, or replace that cached report.
    if flow_id is not None:
        return _published_flow_report(flow_id=flow_id)

    if force or getattr(settings, "TESTING", False):
        return _published_flow_report()

    now = time.monotonic()
    cached = _flow_report_cache
    if cached and now < cached[0]:
        return cached[1]

    # Non-blocking: whoever loses the race reports the stale value immediately
    # instead of holding a thread. This is what bounds the endpoint's cost to one
    # outbound round-trip per TTL no matter how hard it is hit.
    if not _flow_report_lock.acquire(blocking=False):
        return cached[1] if cached else {"status": "refreshing"}
    try:
        report = _published_flow_report()
        _flow_report_cache = (time.monotonic() + FLOW_REPORT_TTL, report)
        return report
    finally:
        _flow_report_lock.release()


def _published_flow_report(*, flow_id: str | None = None) -> dict:
    """What Meta's PUBLISHED Flow actually contains, versus what this code sends.

    This is the one reading nothing else provides. `whatsapp_flow_ready` says a
    Flow ID and a key are configured; it cannot say whether the Flow behind that
    ID has the screen a send names. When it doesn't, Meta rejects the send and
    the customer sees only "the secure entry screen didn't go through" — a
    symptom that looks identical to a bad token, an unverified business, or an
    expired session, and which has repeatedly cost days to tell apart.

    The failure is structural, not exotic: the Flow JSON lives in this repo but
    is *published by hand* in WhatsApp Manager, so every screen added here is
    missing on Meta's side until someone pastes and publishes. Screens added
    earliest (PIN_SCREEN) keep working while the newest ones (IDENTITY_SCREEN,
    TRANSFER_FORM) fail — which reads like "some features are broken" rather
    than "the Flow is one publish behind".

    Returns {status, published_screens, missing_screens, stale, ...}; never
    raises, because a health probe that raises is worse than no probe.
    """
    import json
    import hashlib
    from pathlib import Path

    flow = getattr(settings, "WHATSAPP_FLOW", {}) or {}
    flow_id = flow.get("FLOW_ID") if flow_id is None else flow_id
    if not (wa_live() and flow_id):
        return {"status": "unconfigured"}

    asset = Path(__file__).resolve().parent / "flow_assets" / "pin_flow.json"
    expected_props: dict = {}
    local_digest = ""
    try:
        local_document = json.loads(asset.read_text())
        local_digest = hashlib.sha256(json.dumps(local_document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        local_screens = local_document["screens"]
        expected = [s["id"] for s in local_screens]
        expected_props = {s["id"]: set((s.get("data") or {}).keys()) for s in local_screens}
    except Exception:  # noqa: BLE001
        expected = []

    base = _cfg().get("BASE_URL", "https://graph.facebook.com/v21.0")
    headers = {"Authorization": f"Bearer {_cfg()['TOKEN']}"}
    try:
        meta = _graph().get(f"{base}/{flow_id}",
                            params={"fields": "id,name,status,validation_errors,endpoint_uri"},
                            headers=headers, timeout=6)
        info = meta.json() if meta.content else {}
        if meta.status_code >= 400:
            err = (info.get("error") or {})
            return {"status": "error", "expected_screens": expected,
                    "detail": str(err.get("message") or meta.status_code)[:300]}
        validation_errors = info.get("validation_errors", [])
        if (not isinstance(validation_errors, list)
                or any(not isinstance(error, dict) for error in validation_errors)):
            return {"status": "error", "expected_screens": expected,
                    "detail": "Flow validation result could not be read"}

        # The published screens live in the FLOW_JSON asset, not on the node.
        assets = _graph().get(f"{base}/{flow_id}/assets", headers=headers, timeout=6)
        if assets.status_code >= 400:
            return {"status": "error", "expected_screens": expected,
                    "detail": "Flow assets could not be read"}
        published, published_props, published_digest = [], {}, ""
        for item in (assets.json().get("data") or []) if assets.content else []:
            if item.get("asset_type") != "FLOW_JSON" or not item.get("download_url"):
                continue
            body = _graph().get(item["download_url"], timeout=6)
            if body.status_code >= 400:
                return {"status": "error", "expected_screens": expected,
                        "detail": "Flow document could not be read"}
            published_document = body.json()
            published_digest = hashlib.sha256(json.dumps(published_document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            screens = published_document.get("screens") or []
            published = [s["id"] for s in screens]
            published_props = {s["id"]: set((s.get("data") or {}).keys()) for s in screens}
            break
    except Exception as exc:  # noqa: BLE001 — never raise from a probe
        return {"status": "unreachable", "expected_screens": expected,
                "detail": type(exc).__name__}

    missing = [s for s in expected if s not in published]
    unexpected = sorted(s for s in published if s not in expected)
    # A screen can be present on BOTH sides and still be one publish behind: the
    # endpoint must supply exactly the properties the published screen declares,
    # so adding one here (SUCCESS gaining `status`) makes Meta reject the answer
    # with the same "Couldn't load content" the customer sees for a timeout.
    # Comparing ids alone reported a perfectly healthy Flow through exactly that
    # outage, which is the whole reason this probe exists — so it compares the
    # declared property sets too. Both directions matter: a property the code
    # sends and Meta does not declare fails, and so does the reverse.
    drifted = sorted(
        sid for sid in expected
        if sid in published_props and expected_props.get(sid, set()) != published_props[sid]
    )
    return {
        "flow_id": str(info.get("id") or ""),
        "endpoint_uri": str(info.get("endpoint_uri") or ""),
        "local_contract_sha256": local_digest,
        "published_contract_sha256": published_digest,
        "contract_matches": bool(local_digest and local_digest == published_digest),
        "status": str(info.get("status") or "unknown").lower(),   # published | draft | ...
        "name": info.get("name"),
        "published_screens": published,
        "expected_screens": expected,
        # The actionable line: these screens exist in the code and NOT on Meta,
        # so every send naming one of them is rejected until a re-publish.
        "missing_screens": missing,
        # Present on both sides, but their `data` contracts disagree.
        "drifted_screens": drifted,
        # Retired screens must also disappear from the deployed contract.
        "unexpected_screens": unexpected,
        "stale": bool(missing or drifted or unexpected),
        "validation_errors": [e.get("error_type") or e.get("message")
                              for e in validation_errors][:5],
    }
