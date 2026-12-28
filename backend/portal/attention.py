"""Which WhatsApp chats need a person, read from the message log when asked.

The inbox badge, the "Needs attention" filter and the open chat all come from
``read``, so they cannot disagree. Nothing here writes."""
from datetime import datetime, timedelta

from django.db.models import Max, Q
from django.utils import timezone

from whatsapp.how_to_video import asked_to_stop
from whatsapp.login_flow import STATES as SIGN_IN_STEPS
from whatsapp.models import ConversationState, WaMessageLog, WaOnboarding, WhatsAppLink
from whatsapp.reply_facts import ERASED_NOTE, NOT_WRITTEN

from .filters import LAGOS

#: How far back a chat is judged, for the filter and the badge alike.
WINDOW = timedelta(days=30)
PENDING_FOR = timedelta(minutes=2)
SIGNUP_QUIET = timedelta(hours=1)
#: Buttons and forms have been in the chat log only since 26 Dec 2026, so before
#: this an unanswered message cannot be told from a button that was not logged.
REPLIES_LOGGED_FROM = datetime(2026, 12, 27, tzinfo=LAGOS)

LABELS = {"staff": "Waiting for staff", "error": "Error", "unclear": "Didn't understand",
          "no_reply": "No reply", "signup": "Sign-up not finished"}
PAYMENT_UNKNOWN = "Payment result unknown"
#: An unfinished sign-up has its own choice and is not part of "Unresolved".
UNRESOLVED = ("staff", "error", "unclear", "no_reply")
CHOICES = ("unresolved", *LABELS)

_IN = Q(direction=WaMessageLog.IN)
_OUT = Q(direction=WaMessageLog.OUT)
#: An inbound row a customer wrote.
REAL = (_IN & ~Q(wa_message_id__startswith="flowexec-") & ~Q(text__in=NOT_WRITTEN)
        & ~Q(processing_error="throttled"))
_DEAD = _IN & Q(processing_error__startswith="dead_letter")


def _newest(now) -> dict:
    """The times each rule compares, one column each."""
    settled = now - PENDING_FOR
    unanswered = Q(route="none") | Q(processed_at__isnull=True, created__lt=settled)
    # Rows from before the job noted whether anything was sent.
    unnoted = Q(route="", processed_at__isnull=False, created__lt=settled,
                created__gte=REPLIES_LOGGED_FROM)
    delivered = _OUT & Q(processing_error="") & ~ERASED_NOTE
    return {name: Max("created", filter=rule) for name, rule in (
        ("last_in", REAL),
        ("agent", delivered & Q(sent_by_agent=True)),
        ("unclear", REAL & Q(flagged=True)),
        ("error", _OUT & Q(flagged=True)),
        ("support", REAL & Q(intent_json__name="contact_support")),
        ("dead", _DEAD),
        ("dead_payment", _DEAD & Q(wa_message_id__startswith="flowexec-")),
        ("unanswered", REAL & unanswered),
        ("unnoted", REAL & unnoted),
        # Videos and templates go out on their own, so they answer nothing.
        ("answer", delivered & ~Q(text__startswith="[video]")
         & ~Q(text__startswith="[template]")),
    )}


def _unfinished(msisdns) -> set:
    """Numbers part way through a sign-up, leaving out those that said stop."""
    links = WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE)
    started = WaOnboarding.objects.exclude(step__in=SIGN_IN_STEPS).exclude(
        msisdn__in=links.values("wa_msisdn"))
    pending = links.filter(user__onboarded_via_whatsapp=True, user__is_active=True,
                           user__transaction_pin="")
    if msisdns is not None:
        started = started.filter(msisdn__in=msisdns)
        pending = pending.filter(wa_msisdn__in=msisdns)
    found = set(started.values_list("msisdn", flat=True))
    found |= set(pending.values_list("wa_msisdn", flat=True))
    return found - asked_to_stop(found) if found else found


def _reason(t: dict, status: str, unfinished: bool, now):
    """(code, label) or None. The first rule that holds wins."""
    last_in, agent = t["last_in"], t["agent"]

    def open_(when):
        return when is not None and (agent is None or agent < when)

    # A message given up on stays until staff act: neither the bot's own later
    # message nor the customer's clears it.
    if open_(t["dead"]):
        return "error", PAYMENT_UNKNOWN if t["dead_payment"] == t["dead"] else LABELS["error"]
    if last_in is None:
        code = "error" if open_(t["error"]) else None
    elif ((status == ConversationState.HUMAN and open_(last_in))
          or (open_(t["support"]) and t["support"] >= last_in)):
        code = "staff"
    elif status == ConversationState.HUMAN:
        code = None
    elif open_(t["error"]) and t["error"] > last_in:
        code = "error"
    elif open_(t["unclear"]) and t["unclear"] >= last_in:
        code = "unclear"
    elif open_(last_in) and (t["unanswered"] == last_in or (
            t["unnoted"] == last_in and (t["answer"] is None or t["answer"] < last_in))):
        code = "no_reply"
    elif unfinished and last_in <= now - SIGNUP_QUIET:
        code = "signup"
    else:
        code = None
    return (code, LABELS[code]) if code else None


def read(msisdns=None) -> dict:
    """``{msisdn: {"reason", "resolved", "last_in"}}`` for chats with a message in
    the window. A fixed number of queries however many chats."""
    now = timezone.now()
    messages = WaMessageLog.objects.filter(created__gte=now - WINDOW)
    if msisdns is not None:
        messages = messages.filter(msisdn__in=msisdns)
    rows = list(messages.order_by().values("msisdn").annotate(**_newest(now)))
    numbers = [row["msisdn"] for row in rows]
    states = {s["msisdn"]: s for s in ConversationState.objects.filter(msisdn__in=numbers)
              .values("msisdn", "status", "resolved_at")}
    unfinished = _unfinished(msisdns)
    out = {}
    for t in rows:
        state = states.get(t["msisdn"]) or {}
        seen = state.get("resolved_at")
        newest = max((t[k] for k in ("last_in", "error", "dead") if t[k]), default=None)
        resolved = bool(seen and (newest is None or newest <= seen))
        if seen and t["dead"] and t["dead"] <= seen:
            t["dead"] = None    # dealt with: only a newer failure shows
        reason = None if resolved else _reason(
            t, state.get("status"), t["msisdn"] in unfinished, now)
        out[t["msisdn"]] = {
            "reason": {"code": reason[0], "label": reason[1]} if reason else None,
            "resolved": resolved, "last_in": t["last_in"]}
    return out


def matching(choice: str) -> list:
    """The numbers a filter choice lists."""
    codes = UNRESOLVED if choice == "unresolved" else (choice,)
    return [msisdn for msisdn, chat in read().items()
            if chat["reason"] and chat["reason"]["code"] in codes]
