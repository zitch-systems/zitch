"""Tell the operator when a customer runs into a problem.

The money and infrastructure alerts in ``utility.alerts`` say when a job or the
books go wrong. This module covers what a customer sees:

- a request to the API, the WhatsApp webhook or the Flow endpoint that crashed
  (HTTP 500) is emailed at once, one email per kind of crash per alert window;
- every crash, failed payment, and chat reply or Flow screen that says
  "Something went wrong" is stored as a ``CustomerIssue`` row, and the
  ``customer_issue_digest`` job emails the new rows together every 15 minutes.

Batching keeps a busy hour to a few emails, and keeps customer problems from
using up the hourly email limit that the money alerts rely on.

Recording never raises: it runs on paths that are already failing.
"""
import logging
import re

log = logging.getLogger("zitch")

#: The words a reply or screen uses when we could not do what the customer asked.
ERROR_WORDING = re.compile(r"something went wrong|try again later", re.I)
_LIMITS = {"reference": 80, "summary": 300}
#: An account number, a phone number or a BVN in a reply. The last four are enough.
_LONG_NUMBER = re.compile(r"\d{5,}(?=\d{4})")


def record(kind: str, *, user_id=None, reference: str = "", summary: str = "") -> None:
    """Store one customer issue for the next digest. Never raises."""
    try:
        from django.db import transaction

        from .models import CustomerIssue

        fields = {"kind": kind, "user_id": user_id,
                  "reference": str(reference or "")[:_LIMITS["reference"]],
                  "summary": _LONG_NUMBER.sub("…", " ".join(str(summary or "").split()))[
                      :_LIMITS["summary"]]}
        # The summary can name who was paid and how much: it stays in the row.
        log.warning("customer_issue kind=%s user_id=%s reference=%s",
                    kind, user_id, fields["reference"])
        # After the surrounding transaction commits (at once when there is none),
        # so a rolled-back change does not report a problem that never happened,
        # and a failed insert cannot break the caller's transaction.
        transaction.on_commit(lambda: _insert(CustomerIssue, fields))
    except Exception:  # noqa: BLE001 — reporting must never break the caller
        log.exception("customer_issue_record_failed kind=%s", kind)


def _insert(model, fields) -> None:
    try:
        model.objects.create(**fields)
    except Exception:  # noqa: BLE001
        log.exception("customer_issue_insert_failed kind=%s", fields.get("kind"))


def record_error_text(kind: str, text: str, *, user_id=None, reference: str = "",
                      where: str = "") -> None:
    """Record ``text`` when it tells the customer something went wrong."""
    try:
        if text and ERROR_WORDING.search(text):
            summary = f"{where}: {text}" if where else text
            record(kind, user_id=user_id, reference=reference, summary=summary)
    except Exception:  # noqa: BLE001
        log.exception("customer_issue_text_check_failed")


def on_request_exception(sender, request=None, **kwargs) -> None:
    """Django's got_request_exception: a customer request crashed (HTTP 500)."""
    try:
        import sys

        from .alerts import alert

        error = sys.exc_info()[1]
        error_name = type(error).__name__ if error is not None else "unknown"
        path = getattr(request, "path", "") or ""
        method = getattr(request, "method", "") or ""
        user = getattr(request, "user", None)
        user_id = getattr(user, "pk", None) if getattr(user, "is_authenticated", False) else None
        # Digits folded so /users/12/ and /users/13/ are the same crash.
        route = re.sub(r"\d+", "#", path)[:120]
        record(CustomerIssueKinds.REQUEST_CRASH, user_id=user_id,
               summary=f"{method} {route} raised {error_name}")
        # "customer" rather than "user_id": many customers hitting the same crash
        # is one incident and one email, not one email each.
        alert("A customer request crashed (HTTP 500)", level="error", exc=True,
              route=f"{method} {route}", error=error_name, customer=user_id,
              dedupe=f"crash:{method}:{route}:{error_name}")
    except Exception:  # noqa: BLE001
        log.exception("customer_issue_request_exception_failed")


def on_transaction_saved(sender, instance=None, created=False, update_fields=None, **kwargs) -> None:
    """A customer's payment became Failed (it is refunded where that applies)."""
    try:
        if instance is None or instance.transaction_status != sender.FAILED:
            return
        if not created and (update_fields is None or "transaction_status" not in update_fields):
            return
        reference = str(getattr(instance, "reference", "") or "")
        if reference.endswith("-FEE"):
            return  # the fee row follows its payout, which is reported itself
        meta = getattr(instance, "meta", None) or {}
        reason = meta.get("failure", "") if isinstance(meta, dict) else ""
        service = getattr(instance, "service", "") or "payment"
        summary = f"{service} of NGN {getattr(instance, 'amount', '')} failed"
        if reason:
            summary += f": {reason}"
        record(CustomerIssueKinds.PAYMENT_FAILED, user_id=getattr(instance, "user_id", None),
               reference=reference, summary=summary)
    except Exception:  # noqa: BLE001
        log.exception("customer_issue_transaction_hook_failed")


class CustomerIssueKinds:
    REQUEST_CRASH = "request_crash"
    PAYMENT_FAILED = "payment_failed"
    CHAT_ERROR = "chat_error"
    FLOW_ERROR = "flow_error"
