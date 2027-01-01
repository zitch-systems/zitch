"""Production defaults even when a Render service has a bare gunicorn command.

The repository Blueprint supplies the same values explicitly, but the long-lived
Render service predates that Blueprint and currently starts with only
``gunicorn zitch_api.wsgi:application``. Gunicorn automatically reads this file from
the service working directory, so both deployment paths get the same bounded,
threaded process model without a dashboard-only command edit.
"""
import importlib
import logging
import os
import re
import sys


def _positive_int(name: str, default: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, maximum))


bind = f"0.0.0.0:{_positive_int('PORT', 10000, 65535)}"

# One process fits the current 512 MiB service and keeps a safe margin for image/
# provider payloads. Eight threads absorb slow upstream I/O without multiplying the
# Django/provider memory footprint. Shared Redis still backs cross-request controls.
workers = _positive_int("WEB_CONCURRENCY", 1, 4)
worker_class = "gthread"
threads = _positive_int("GUNICORN_THREADS", 8, 32)
timeout = _positive_int("GUNICORN_TIMEOUT", 60, 120)
graceful_timeout = _positive_int("GUNICORN_GRACEFUL_TIMEOUT", 30, 120)
keepalive = _positive_int("GUNICORN_KEEPALIVE", 5, 30)

# Recycle a process eventually so a slow native/provider leak cannot grow forever;
# jitter prevents synchronized restarts if the service is scaled later.
max_requests = _positive_int("GUNICORN_MAX_REQUESTS", 2000, 100000)
max_requests_jitter = _positive_int("GUNICORN_MAX_REQUESTS_JITTER", 200, 10000)

accesslog = "-"
errorlog = "-"
capture_output = True


# Some URLs carry their credential in the path: the bank callbacks' shared value,
# and the one-time WhatsApp approval, verification and scan links. The access log
# prints the request line, so each of those reached the log stream and every drain
# behind it. Keep the route, drop the last segment. The address callback carries
# the same shared value as the others and was missing from this list, as were the
# face-check link and the short approval and sign-up links. The line also ends with
# the Referer, and a browser fetching the favicon for a link page names that page.
_CREDENTIAL_PATH = re.compile(
    r"(/webhooks/wema/(?:account|authorize|transaction|notification|address|face)/"
    r"|/wa/(?:approve|verify|face)/|/scan/|(?:(?<=\s)|https?://[^/\s]+)/[as]/)[^/\s?]+")


class _RedactPathCredentials(logging.Filter):
    def filter(self, record):
        atoms = record.args
        if isinstance(atoms, dict):
            for key in ("r", "U", "f"):
                value = atoms.get(key)
                if isinstance(value, str):
                    atoms[key] = _CREDENTIAL_PATH.sub(r"\1[redacted]", value)
        return True


def on_starting(server):
    # Gunicorn's own access logger, before any worker is forked.
    server.log.access_log.addFilter(_RedactPathCredentials())
    # Load the slow libraries here, before any worker is forked: every worker then
    # starts with them already in (shared) memory. Loaded in the worker, each
    # recycle made the next customer who needed the assistant wait for the import,
    # nine seconds of a ten second reply on 1 January 2027. Nothing here opens a
    # connection or starts a thread, so it is safe to fork afterwards.
    for name in _LOAD_ONCE:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 - the worker imports it when needed
            server.log.warning("could not load %s ahead: %s", name, type(exc).__name__)


_LOAD_ONCE = ("anthropic", "requests", "PIL.Image", "PIL.ImageDraw", "PIL.ImageFont",
              "PIL.ImageFilter")

#: More than the request threads that may already be past pre_request (32 at most).
_RECYCLE_MARGIN = 64
#: Below graceful_timeout, after which the worker is killed anyway.
_FINISH_JOBS_SECONDS = 20


def _jobs():
    # Only if the app has loaded it: importing it here could fail in a hook.
    return sys.modules.get("whatsapp.jobs")


#: Recycle above this. The service has 512 MB; a fresh process uses about 130 and
#: the one that ran all of 31 December 2026 reached 300.
_MEMORY_LIMIT_MB = 340
#: Never for memory before this many requests, or a large start would loop.
_MEMORY_MIN_REQUESTS = 200
_HEALTH_CHECKS = ("/readyz", "/healthz")


def _memory_mb() -> float:
    try:
        with open("/proc/self/statm", encoding="ascii") as statm:
            return int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1024 ** 2
    except (OSError, ValueError, IndexError):
        return 0.0


def pre_request(worker, req):
    """Recycle for memory or real traffic, and never under a customer's message.

    Each recycle leaves the service unable to answer for over four seconds. Gunicorn
    counts every request, and Render's health check every five seconds used up the
    limit on its own ten times a day. Nor does gunicorn know about the threads that
    answer chat messages: recycling under one killed a transfer's job on 31 December
    2026, and its receipt came five minutes later.
    """
    if getattr(req, "path", "").rstrip("/") in _HEALTH_CHECKS:
        # Every few seconds, so this is also where memory is looked at.
        if worker.nr >= _MEMORY_MIN_REQUESTS and _memory_mb() > _MEMORY_LIMIT_MB:
            worker.nr = worker.max_requests
        elif worker.nr + 1 < worker.max_requests:
            worker.nr -= 1              # gunicorn adds it back: not counted
    jobs = _jobs()
    if (jobs is not None and worker.nr + _RECYCLE_MARGIN >= worker.max_requests
            and jobs.jobs_running()):
        worker.nr = worker.max_requests - 2 * _RECYCLE_MARGIN


def worker_exit(server, worker):
    """A deploy stops the worker regardless: let it finish what it is answering."""
    jobs = _jobs()
    if jobs is not None:
        jobs.wait_until_idle(min(_FINISH_JOBS_SECONDS, max(1, graceful_timeout - 5)))
