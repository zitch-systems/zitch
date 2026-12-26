"""Recognising "reset my PIN" however the customer words it.

Only the exact words "reset pin" used to work without the AI. "I don't remember
my pin" typed under a payment card was read as "don't": it cancelled the payment
and said nothing about the PIN.
"""
import re

_NOT_WORDS = re.compile(r"[^a-z0-9]+")
#: Next to "pin", either side: "reset my pin", "my pin is locked".
_ASKS = frozenset((
    "reset", "resets", "resetting", "reseting", "rest", "change", "changing", "update", "replace",
    "recover", "unlock", "unblock", "forgot", "forget", "forgotten", "forgetting", "fogot",
    "lost", "locked", "blocked", "set", "create"))
#: "I don't remember my pin", "I no know my pin".
_KNOWS = frozenset(("remember", "recall", "know"))
_NOT = frozenset(("dont", "cant", "cannot", "not", "no", "didnt", "never", "couldnt"))
#: Someone else's PIN product, or a report that needs a person rather than a reset.
_OTHER = frozenset((
    "exam", "waec", "neco", "jamb", "nabteb", "card", "atm", "sim", "scratch", "token",
    "someone", "somebody", "hacked", "stolen", "stole", "scammed", "fraud"))
_NEAR = 5
_MAX_WORDS = 20


def asks_pin_reset(text: str) -> bool:
    low = (text or "").lower().replace("'", "").replace("’", "")
    words = _NOT_WORDS.sub(" ", low).split()
    if "pin" not in words or len(words) > _MAX_WORDS or _OTHER.intersection(words):
        return False
    if any(len(w) >= 10 and w.isdigit() for w in words):
        return False            # an account or phone number: a payment, not a reset
    at = words.index("pin")
    if at and words[at - 1] == "new":
        return True
    for i, word in enumerate(words):
        if abs(i - at) > _NEAR:
            continue
        denied = bool(_NOT.intersection(words[max(0, i - 2):i]))
        if (word in _ASKS and not denied) or (word in _KNOWS and denied):
            return True
    return False
