"""Old ledger/bank differences that were checked and left as they are.

``KNOWN_BALANCE_DIFFERENCES`` lists them as ``user id:amount``, the amount being
the Zitch ledger minus the bank: ``30:18.00`` (ledger 18 higher), ``29:-86.00``
(bank 86 higher), ``31:494.00`` (494 with no bank account). The scheduled checks
stop emailing about exactly that amount. Any other amount is emailed as before,
and every run still prints and audits all of them.
"""
import logging
from decimal import Decimal, InvalidOperation

from django.conf import settings

log = logging.getLogger("wallet")


def known_differences() -> dict:
    """{user id: ledger minus bank}. An entry that cannot be read mutes nothing."""
    known = {}
    for entry in str(getattr(settings, "KNOWN_BALANCE_DIFFERENCES", "") or "").split(","):
        if not entry.strip():
            continue
        user, _, amount = entry.partition(":")
        try:
            user_id, value = int(user), Decimal(amount.strip())
            if not value.is_finite() or value == 0:
                raise ValueError
        except (InvalidOperation, ValueError):
            log.warning("known_balance_difference_unreadable")
            continue
        known[user_id] = value
    return known
