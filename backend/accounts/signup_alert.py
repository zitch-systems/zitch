"""Email the team when a new customer signs up.

Goes to ``SIGNUP_ALERT_EMAILS``; with no address set, nothing is sent. The email
carries the name, where the account was opened and a masked phone number. The
rest of the customer's record stays in the console.
"""
import logging
import threading
import time

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from common.http import mask_pii

log = logging.getLogger("zitch")

_ATTEMPTS = 3


def announce(user) -> None:
    """Tell the team about an account that was just created.

    Sent after the account is saved, on its own thread: the customer never waits
    for the email, and an email that fails never fails the sign-up.
    """
    recipients = list(getattr(settings, "SIGNUP_ALERT_EMAILS", None) or [])
    if not recipients:
        return
    subject, body = _message(user)
    transaction.on_commit(lambda: _start(recipients, subject, body), robust=True)


def _message(user) -> tuple:
    # split() also drops line breaks: the customer typed this name.
    name = " ".join(f"{user.first_name} {user.last_name}".split())[:80] or "No name given"
    channel = "WhatsApp" if user.onboarded_via_whatsapp else "Zitch app"
    joined = user.date_joined or timezone.now()
    return f"New Zitch sign-up: {name}", "\n".join([
        "A new customer signed up on Zitch.", "",
        f"Name: {name}",
        f"Phone: {mask_pii(user.phone)}",
        f"Signed up on: {channel}",
        f"Time: {timezone.localtime(joined):%d %b %Y, %I:%M %p}",
        "", "Their full details are in the Zitch console.",
    ])


def _start(recipients, subject, body) -> None:
    try:
        threading.Thread(target=_send, args=(recipients, subject, body),
                         name="signup-alert", daemon=True).start()
    except RuntimeError:  # no thread to spare: the sign-up matters more
        log.warning("signup_alert_not_sent reason=no_thread")


def _send(recipients, subject, body) -> None:
    from utility.providers import send_email

    for address in recipients:
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                if send_email(address, subject, body, timeout=10).get("success"):
                    break
            except Exception:  # noqa: BLE001 - tried again below
                pass
            log.warning("signup_alert_not_sent attempt=%s", attempt)
            if attempt < _ATTEMPTS:
                time.sleep(3 * attempt)
