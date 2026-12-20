"""Find someone the customer has dealt with, by the name they type.

"Send 3k to queen danjuma", "get queen danjuma account", "search for queen
dajuma": the customer names a person, often misspelt, and means someone they
have paid or been paid by. Only their own records are searched: the recipients
they have paid (`Beneficiary`, one row per account) and the names on their own
transactions. Nobody else's customers are ever looked up.

Matching is by word, so word order and a title do not matter, and each word the
customer typed must match a word of the name: exactly, as the start of it, or
within a letter or two ("dajuma" for "danjuma"). A name that matches more than
one account is never chosen between; the caller lists them and asks.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

#: Words that are never part of the name being looked for.
_STOP = frozenset({
    "mr", "mrs", "miss", "ms", "dr", "the", "to", "for", "my", "me", "of", "and",
    "account", "acct", "acc", "details", "detail", "number", "no", "bank", "please",
})
_WORD = re.compile(r"[a-z]+")
#: How close a misspelt word must be to count: "dajuma"/"danjuma" is 0.92.
_CLOSE = 0.8
#: Recent rows read per lookup. Enough for any customer's working memory of who
#: they deal with, and a fixed cost per message.
_SCAN = 400


def name_tokens(text) -> list[str]:
    return [w for w in _WORD.findall(str(text or "").lower()) if w not in _STOP]


def _word_score(word: str, candidates: list[str]) -> float:
    best = 0.0
    for c in candidates:
        if c == word:
            return 1.0
        if len(word) >= 3 and c.startswith(word):
            best = max(best, 0.9)
        elif len(word) >= 4 and len(c) >= 4:
            ratio = SequenceMatcher(None, word, c).ratio()
            if ratio >= _CLOSE:
                best = max(best, ratio)
    return best


def name_score(query, candidate) -> float:
    """0 when `candidate` is not the person `query` names, else how well it matches.

    Every word of the query must match; a query shorter than three letters in
    all names nobody."""
    words = name_tokens(query)
    if not words or sum(len(w) for w in words) < 3:
        return 0.0
    candidates = name_tokens(candidate)
    if not candidates:
        return 0.0
    scores = [_word_score(w, candidates) for w in words]
    if min(scores) == 0:
        return 0.0
    return sum(scores) / len(scores)


def _best(scored: list) -> list:
    """The rows that match best. A clearly better match wins over a near miss,
    so "queen danjuma" is not made ambiguous by a "queen danjumah" typo row."""
    if not scored:
        return []
    top = max(s for s, _ in scored)
    return [row for s, row in sorted(scored, key=lambda x: -x[0]) if s >= top - 0.05]


def matching_recipients(user, query) -> list:
    """Accounts this customer has paid whose name, nickname or bank matches.

    The bank is matched too, so "queen danjuma wema" picks between two Queen
    Danjumas at different banks."""
    from django.db.models import F

    rows = (user.beneficiaries.order_by(F("last_sent_at").desc(nulls_last=True), "-created")
            [:_SCAN])
    words = name_tokens(query)
    scored = []
    for b in rows:
        score = name_score(query, f"{b.nickname} {b.name} {b.bank_name}")
        # At least one word must be the person's: "send 5k to gtbank" names a
        # bank, not the one person this customer happens to have paid there.
        person = name_tokens(f"{b.nickname} {b.name}")
        if score and any(_word_score(w, person) for w in words):
            scored.append((score, b))
    return _best(scored)


def transaction_names(txn) -> str:
    """Every name a transaction carries: its label, who it went to, who paid it."""
    from wallet.alerts import deposit_sender

    meta = txn.meta if isinstance(txn.meta, dict) else {}
    parts = [txn.service or "", str(meta.get("recipient_name") or ""),
             str(meta.get("counterparty") or "")]
    if txn.direction == txn.IN:
        try:
            parts.append(deposit_sender(meta)[0])
        except Exception:  # noqa: BLE001 - a malformed row just names nobody
            pass
    return " ".join(p for p in parts if p)


def matching_transactions(queryset, query, limit: int = 6) -> list:
    """The customer's transactions with that person, sent or received, newest first."""
    rows = list(queryset.order_by("-created")[:_SCAN])
    scored = [(name_score(query, transaction_names(t)), t) for t in rows]
    return [t for s, t in scored if s][:limit]
