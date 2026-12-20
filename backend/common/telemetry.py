"""Error-telemetry scrubbing.

The bank's server-to-server callbacks authenticate with a token in the URL path
(/webhooks/wema/<kind>/<token>, see wallet/wema_urls.py). Sentry records the full
request URL on every event, so an exception inside a callback would copy that
token into the error tracker, where everyone with access can read it. These
hooks replace the path segment before an event leaves the process.
"""
import re

_FILTERED = "[Filtered]"
# Every callback whose last path segment is a credential (or, for the face
# callback, a live session state that should not be browsable either).
_CALLBACK_SEGMENT = re.compile(
    r"(/webhooks/wema/(?:account|authorize|transaction|notification|address|face)/)[^/?#\s]+"
)


# The customer links whose last path segment is a one-time capability: the
# WhatsApp approve/verify/face pages, the scan page and the short /a/ and /s/
# links. gunicorn's access log already strips these (gunicorn.conf.py); Django's
# own "Service Unavailable: <path>" error lines and Sentry need the same.
_LINK_SEGMENT = re.compile(r"(/wa/(?:approve|verify|face)/|/scan/|(?:^|(?<=\s))/[as]/)[^/?#\s]+")
_MARKERS = ("/webhooks/wema/", "/wa/", "/scan/", "/a/", "/s/")


def scrub_text(value):
    if not isinstance(value, str) or not any(m in value for m in _MARKERS):
        return value
    value = _CALLBACK_SEGMENT.sub(r"\g<1>" + _FILTERED, value)
    return _LINK_SEGMENT.sub(r"\g<1>" + _FILTERED, value)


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
