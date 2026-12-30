"""Meta refusing or failing our WhatsApp messages: log why, and email the operator.

30 Dec 2026: Meta stopped delivering from the number for hours over the Business
account's payment method (error 131042). Only transaction alerts left a trace.
Ordinary replies were accepted by the send API and then dropped, and nobody was
told. Every refusal now writes one log line with Meta's own code and words, and
a failure that is about the account rather than one customer emails the operator.

Two ways a message fails, and both come through `record_failure`:
  * "send"   — the send API itself refused it (a non-2xx answer, a 5xx, or no answer);
  * "status" — Meta accepted it and then reported it undelivered on the status webhook.

The email is the only alert: nothing here pages Sentry or messages anyone.
"""
import logging
import re

from django.core.cache import cache

from utility.alerts import email_operator

log = logging.getLogger("whatsapp")

#: Codes that say the WhatsApp Business account, the number or our access is the
#: problem, so every customer is affected. One of these emails the operator at
#: once. The text says what it means and where to look.
ACCOUNT_CODES = {
    131042: ("the account's payment method",
             ("Open Meta Business Settings and check the payment method, currency and time "
              "zone of the WhatsApp Business account, then Business Support Home for a "
              "payment or compliance hold. Until it is fixed customers may get no replies "
              "and no alerts.")),
    131031: ("the account is locked",
             ("Open Business Support Home to see why the WhatsApp Business account is "
              "locked, and appeal.")),
    131037: ("the display name needs approval",
             "Open WhatsApp Manager and check the display name of the number."),
    131045: ("the number is not registered",
             "Open WhatsApp Manager, Phone numbers, and check the number's registration."),
    133010: ("the number is not registered",
             "Open WhatsApp Manager, Phone numbers, and check the number's registration."),
    131048: ("Meta is limiting our messages as spam",
             "Open WhatsApp Manager and check the number's quality rating."),
    190: ("our access token has expired or was revoked",
          ("Create a new access token in Meta and update the WhatsApp token setting on "
           "the api and bot worker services.")),
}

#: One customer's problem, not Meta's or the account's: a number not on WhatsApp,
#: the 24-hour window closed, a test-list refusal. They are logged and nothing more.
ONE_CUSTOMER_CODES = frozenset({
    131026, 131047, 131049, 131051, 131052, 131053, 131056, 131021, 131030, 130472,
})

#: Any other failure (a template Meta refuses, Meta down, no answer) emails the
#: operator when this many happen within the window.
FAILURES_TO_ALERT = 5
WINDOW_SECONDS = 600
_COUNTER_KEY = "whatsapp-delivery-failures"
#: A burst of failures asks to email once a minute per incident, not once each: the
#: alert module keeps the emails down to one per repeat window, this keeps the
#: calls into it down.
_ASK_EVERY_SECONDS = 60

_HOW = {
    "status": "Meta accepted the message and then reported it undelivered.",
    "send": "Meta refused the send.",
}
_NUMBERS = re.compile(r"\d{7,}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _clean(value, limit=200) -> str:
    """Meta's own words, safe to log and email: one line, no long digit runs (a
    phone number would be one), never longer than `limit`."""
    if not isinstance(value, (str, int)):
        return ""
    text = str(value).replace("\r", " ").replace("\n", " ")   # by name: what CodeQL recognises
    return _CONTROL.sub(" ", _NUMBERS.sub("#", " ".join(text.split())))[:limit]


def _as_int(code):
    try:
        return int(code)
    except (TypeError, ValueError):
        return None


def record_failure(source: str, code, title=None, *, message=None) -> None:
    """Log one failed message and, when Meta is failing, email the operator.

    ``source`` is "send" or "status". Nothing about the customer is passed in or
    written. Never raises: it runs inside the webhook and inside every send."""
    try:
        _record(source, code, title, message)
    except Exception:  # noqa: BLE001 — watching must never break a send or a callback
        log.warning("wa_delivery_watch_failed")


def _record(source, code, title, message):
    number = _as_int(code)
    shown = number if number is not None else _clean(code, 40) or "unknown"
    words, detail = _clean(title), _clean(message)
    log.warning("wa_delivery_failed source=%s code=%s title=%r detail=%r",
                _clean(source, 20), shown, words, detail)
    if number in ONE_CUSTOMER_CODES:
        return
    if number in ACCOUNT_CODES:
        meaning, todo = ACCOUNT_CODES[number]
        _email(f"WhatsApp is not delivering our messages: {meaning}", source, shown, words,
               detail, todo, dedupe=f"whatsapp-delivery-{number}")
        return
    if _count_failure() >= FAILURES_TO_ALERT:
        _email("WhatsApp messages keep failing", source, shown, words, detail,
               "Open WhatsApp Manager (Insights, error messages) and Business Support "
               "Home, and check the status of Meta's WhatsApp Business Platform.",
               dedupe="whatsapp-delivery-failures")


def _count_failure() -> int:
    """Failures in the current window, across every service. 0 when the shared
    cache is down: an unknown code is then only logged, and an account-level code
    still emails."""
    try:
        if cache.add(_COUNTER_KEY, 1, timeout=WINDOW_SECONDS):
            return 1
        try:
            return int(cache.incr(_COUNTER_KEY))
        except ValueError:          # expired between the two calls
            cache.add(_COUNTER_KEY, 1, timeout=WINDOW_SECONDS)
            return 1
    except Exception:  # noqa: BLE001
        return 0


def _email(message, source, code, words, detail, todo, *, dedupe):
    try:
        if not cache.add(f"whatsapp-delivery-asked:{dedupe}", 1, timeout=_ASK_EVERY_SECONDS):
            return
    except Exception:  # noqa: BLE001 — a cache outage must not hide the alert
        log.warning("wa_delivery_watch_cache_down")
    email_operator(message, level="error", dedupe=dedupe, meta_error=code,
                   meta_title=words or "-", meta_message=detail or "-",
                   how=_HOW.get(source, "Meta failed the message."),
                   what_to_do=todo)
