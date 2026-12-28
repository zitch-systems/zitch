"""What the staff console needs to know about each message, worked out from what
was noted while answering it (``providers.note``). Nothing here runs a query on
the usual reply path, and nothing here writes."""
import re

from django.db.models import Q

from utility.customer_issues import ERROR_WORDING

from .how_to_video import STOP
from .models import WaMessageLog
from .providers import note

#: The words after the button's name when the sign-up form goes out. The console
#: reads them back as "chose Create account" (portal/onboarding.py).
FORM_SENT_LINE = "on the secure form above to get started"

#: Failures told to a customer that the operator digest's pattern does not cover.
_MORE_ERRORS = re.compile(
    r"couldn't open your sign-up page|signup is temporarily unavailable"
    r"|couldn't confirm whether your payment", re.I)
#: "Your PIN is locked. Try again later." is the right answer, not a failure.
_NOT_ERRORS = re.compile(r"\bpin\b[^.\n]*\blocked\b", re.I)

#: The log row an erasure leaves: our own note, never sent to anyone.
ERASED_MARK = "[account erased]"
ERASED_NOTE = Q(direction=WaMessageLog.OUT, text=ERASED_MARK)
#: Rows the log holds as inbound that no customer wrote.
NOT_WRITTEN = ("[flow completed]", "[reaction]", "[system]")


def is_error_reply(text: str) -> bool:
    text = text or ""
    return bool((ERROR_WORDING.search(text) or _MORE_ERRORS.search(text))
                and not _NOT_ERRORS.search(text))


def note_welcome_again(msisdn: str) -> None:
    """A number that was answered before and now gets the welcome for a message
    that is no greeting and no opt-out was not understood."""
    from wallet.notices import WELCOME_VIDEO_CAPTION

    inbound = WaMessageLog.objects.filter(msisdn=msisdn, direction=WaMessageLog.IN)
    if (WaMessageLog.objects.filter(msisdn=msisdn, direction=WaMessageLog.OUT)
            .exclude(text__in=(f"[video] {WELCOME_VIDEO_CAPTION}", ERASED_MARK)).exists()
            and not inbound.filter(text__iregex=STOP).exists()):
        note(unclear=True)


def job_facts(row, payload: dict, notes: dict) -> dict:
    """The fields the job's final update also writes on the message it handled."""
    if (payload.get("execute_action") or payload.get("flow_reply") or payload.get("silent")
            or payload.get("moved") or row.text in NOT_WRITTEN):
        return {}
    route = notes.get("route") or "menu"
    if route != "staff":
        if payload.get("media_id"):
            route = "media"
        if not notes.get("sent"):
            route = "none"
    facts = {"route": route}
    if row.processing_attempts == 1:        # a retry's wait includes the failed try
        facts["queue_ms"] = max(0, int(
            (row.processing_started_at - row.created).total_seconds() * 1000))
    if "model_ms" in notes:
        facts["model_ms"] = notes["model_ms"]
    # An assistant that was down or out of allowance did not misunderstand.
    if notes.get("unclear") and notes.get("route") not in ("model_failed", "model_limit"):
        facts["flagged"] = True
    if notes.get("support") and not notes.get("intent"):
        facts["intent_json"] = {"name": "contact_support", "input": {}}
    return facts
