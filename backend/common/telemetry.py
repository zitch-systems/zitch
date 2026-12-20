"""Error-telemetry scrubbing.

The bank's server-to-server callbacks authenticate with a token in the URL path
(/webhooks/wema/<kind>/<token>, see wallet/wema_urls.py). Sentry records the full
request URL on every event, so an exception inside a callback would copy that
token into the error tracker, where everyone with access can read it. These
hooks replace the path segment before an event leaves the process.

The customer's one-time WhatsApp links carry their credential the same way
(/wa/approve|verify|face/<token>, /scan/<token>, and the short /a/<code> and
/s/<code> links). gunicorn.conf.py already drops it from the access log, but
Django's own "Service Unavailable: <path>" line went through here untouched, so
a verify page answering 503 printed the customer's live link in the log stream.
"""
import re

_FILTERED = "[Filtered]"
# Every path whose last segment is a credential (or, for the face callback, a
# live session state that should not be browsable either). Keep in step with
# _CREDENTIAL_PATH in gunicorn.conf.py; common/test_telemetry.py checks both.
_CALLBACK_SEGMENT = re.compile(
    r"(/webhooks/wema/(?:account|authorize|transaction|notification|address|face)/"
    r"|/wa/(?:approve|verify|face)/|/scan/)[^/?#\s]+"
)
# /a/ and /s/ are too short to match anywhere in a path ("/api/s/keep" is a real
# route), so they count only where a path starts: the start of the text, after
# whitespace (a log line), or straight after the host of a full URL.
_SHORT_LINK = re.compile(r"((?:^|(?<=\s)|https?://[^/\s]+)/[as]/)[^/?#\s]+")


def scrub_text(value):
    if not isinstance(value, str) or "/" not in value:
        return value
    value = _CALLBACK_SEGMENT.sub(r"\g<1>" + _FILTERED, value)
    return _SHORT_LINK.sub(r"\g<1>" + _FILTERED, value)


def _scrub_breadcrumbs(event):
    crumbs = event.get("breadcrumbs")
    values = crumbs.get("values") if isinstance(crumbs, dict) else crumbs
    for crumb in values or ():
        if not isinstance(crumb, dict):
            continue
        crumb["message"] = scrub_text(crumb.get("message"))
        data = crumb.get("data")
        if isinstance(data, dict):
            for key in ("url", "http.url", "path"):
                if key in data:
                    data[key] = scrub_text(data[key])


def scrub_event(event, _hint=None):
    """sentry_sdk before_send / before_send_transaction hook. Never raises."""
    try:
        request = event.get("request")
        if isinstance(request, dict):
            request["url"] = scrub_text(request.get("url"))
        event["transaction"] = scrub_text(event.get("transaction"))
        _scrub_breadcrumbs(event)
    except Exception:  # noqa: BLE001 - telemetry must never drop the app's error
        pass
    return event
