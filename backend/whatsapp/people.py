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
from dataclasses import dataclass, field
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


def _recent_rows(user) -> list:
    from django.db.models import F

    return list(user.beneficiaries.order_by(F("last_sent_at").desc(nulls_last=True), "-created")
                [:_SCAN])


def _person_score(query, row) -> float:
    """How well `query` names the PERSON on a row: by the customer's own label,
    or by the holder name the bank gave."""
    return max(name_score(query, row.nickname), name_score(query, row.name),
               name_score(query, f"{row.nickname} {row.name}"))


def matching_recipients(user, query) -> list:
    """Accounts this customer has paid whose name or nickname fits.

    A bank in the words narrows them: "queen danjuma wema" picks between two
    Queen Danjumas at different banks. See find_recipients."""
    found = find_recipients(user, query)
    return [] if found.other_banks else found.rows


@dataclass
class Found:
    """Who a customer's words name, among the accounts they have already paid."""
    rows: list = field(default_factory=list)
    #: The bank the words named, as the customer knows it ("OPay"), or "".
    bank: str = ""
    #: True when the person was found, but only at banks other than `bank`. The
    #: rows are then offered, never paid: a named bank is part of the instruction.
    other_banks: bool = False
    #: True when the words meant the customer's own account ("my opay").
    own: bool = False


class _Banks:
    """Reads bank names, building the index of about a thousand banks only when a
    message needs it: most name one person and no bank."""

    def __init__(self):
        self._index = None

    @property
    def index(self):
        if self._index is None:
            from transfers.bank_resolver import BankIndex
            from transfers.models import Bank

            self._index = BankIndex(Bank.objects.filter(active=True))
        return self._index

    def named(self, phrase: str, *, is_bank: bool = False) -> dict:
        """{pk: bank} for a phrase that is, in full, the name of a bank.

        Words that only say "a bank" may be left over ("Kuda Microfinance Bank",
        "First Bank Nigeria"), as long as the bank found is that kind of bank:
        Access Microfinance Bank is not Access Bank. `is_bank` says the phrase is
        known to be a bank's name, so its one distinctive word is enough
        ("Aella")."""
        from transfers.bank_resolver import (
            GENERIC, STRONG, WEAK, find_mentions, same_institution, strongest, tokens)

        words = tokens(phrase)
        if not words:
            return {}
        mentions = find_mentions(phrase, self.index, whole_answer=True)
        read = {i for m in mentions for i in range(m.start, m.end)}
        left = [w for i, w in enumerate(words) if i not in read]
        if any(w not in GENERIC for w in left):
            return {}
        strength, banks, _phrase = strongest(mentions)
        if strength < (WEAK if is_bank else STRONG):
            return {}
        if left:
            banks = {pk: b for pk, b in banks.items() if same_institution(phrase, b)}
        return banks

    def of(self, row) -> tuple[set, str]:
        """The bank a saved row is at: ({pk}, bank code). Rows keep the bank's
        name as it was when they were written ("Wema/ALAT", "Wema Bank"), so the
        name is read the same way the customer's words are."""
        return set(self.named(row.bank_name)), str(row.bank_code or "")


def names_a_bank(words) -> bool:
    """Whether these words are, in full, the name of a bank ("opay", "first bank")."""
    return bool(_Banks().named(str(words or "")))


def _at_bank(row, wanted: dict, banks: _Banks) -> bool:
    pks, code = banks.of(row)
    return bool(pks & set(wanted)) or (
        bool(code) and code in {str(b.bank_code) for b in wanted.values()})


def _one_per_account(rows: list, banks: _Banks) -> list:
    """One row per real account. The same account can be stored under two spellings
    of its bank ("Wema/ALAT", "Wema Bank"); listing both asked the customer to
    choose between an account and itself. The same NUMBER at two different banks
    is two accounts: OPay and PalmPay both use the phone number."""
    kept: list = []
    for row in rows:
        twins = [k for k in kept if k.account_number == row.account_number]
        if twins:
            pks, code = banks.of(row)
            if any((code and code == other_code) or (pks & other_pks)
                   for other_pks, other_code in map(banks.of, twins)):
                continue
        kept.append(row)
    return kept


_OWN = re.compile(r"^(?:my\s*self|me|mine|my(?:\s+own)?)\b\s*", re.I)
#: Words that only join a person to a bank: "adetayo's opay", "ada on opay".
_JOIN = re.compile(r"(?:['\u2019]s?\b)|\b(?:on|at|in|with|via)\b", re.I)
_NOISE = re.compile(r"\b(?:account|acct|acc|aza|wallet|number|no)\b", re.I)


#: Words around the answer to "which one?": "the opay one", "use opay please".
_ANSWER_FILLER = re.compile(
    r"\b(?:the|one|please|pls|plz|abeg|use|send|pay|to|it|is|its|that|this|for|ok|okay|yes)\b", re.I)


#: Given as a bank, these name none: "her bank", "same bank".
_NO_BANK = frozenset({"null", "none", "unknown", "same", "usual", "my", "his", "her", "their"})


def _is_called(words: str, row) -> bool:
    """Whether each of these words is, in full, one of the names on a row."""
    return set(name_tokens(words)) <= set(name_tokens(f"{row.nickname} {row.name}"))


def _own_names(user) -> set:
    wallet = getattr(user, "wallet", None)
    names = (user.get_full_name() if hasattr(user, "get_full_name") else "",
             getattr(wallet, "account_name", ""), getattr(user, "name", ""))
    return {w for n in names for w in name_tokens(n) if len(w) > 1}


_ORDINALS = ("first", "second", "third", "fourth", "fifth")
_POSITION = re.compile(
    r"^(?:the\s+)?(?:(?:number|no|option)\.?\s*)?"
    r"(?:(?P<digits>\d{1,2})(?:st|nd|rd|th)?|(?P<word>first|second|third|fourth|fifth|last))"
    r"(?P<one>\s+(?:one|account|option))?(?:\s+(?:please|pls|abeg))?[.!]?$", re.I)


def list_position(answer: str, count: int):
    """The place in a numbered list an answer names, from 0: "2", "number 2", "the
    first one", "last". None when it names none, or one past the end."""
    m = _POSITION.match(" ".join(str(answer or "").split()))
    if not m:
        return None
    if m["digits"]:
        place = int(m["digits"]) - 1
    elif m["word"].lower() == "last":
        place = count - 1
    else:
        place = _ORDINALS.index(m["word"].lower())
    return place if 0 <= place < count else None


def _is_own(row, own: set) -> bool:
    """Whether a paid account is in the customer's own name: at least two of
    their names, so sharing a first name or a surname is not enough."""
    return len(own & set(name_tokens(row.name))) >= 2


def find_recipients(user, query, bank_name: str = "") -> Found:
    """Read "adetayo opay", "my opay", "queen danjuma" against the accounts this
    customer has paid.

    The words are a person, then maybe a bank. The bank can also arrive on its
    own (`bank_name`, the model's reading of it). A bank that was named must
    match: an account at a different bank is offered, never paid.
    """
    text = " ".join(_NOISE.sub(" ", _JOIN.sub(" ", str(query or ""))).split())
    own_words = _OWN.match(text)
    person = text[own_words.end():] if own_words else text
    rows = _recent_rows(user)
    if not rows and not own_words:
        return Found()
    banks = _Banks()
    bank_name = bank_name if set(name_tokens(bank_name)) - _NO_BANK else ""      # "bank", "her bank"
    wanted = banks.named(bank_name, is_bank=True) if bank_name else {}
    if own_words and person:
        named = banks.named(person)
        if named:
            wanted = named
        elif re.match(r"my\b", text, re.I):
            own_words = None                # "my mum": a person, not their own account
        else:
            return Found()
    if own_words:
        own = _own_names(user)
        matched = [r for r in rows if _is_own(r, own)]
    else:
        matched = _best([(s, r) for r in rows if (s := _person_score(person, r))])
        words = person.split()
        # The last words may be the bank: "adetayo opay", "ada first bank". They are
        # part of the name only when somebody is really called that: "opay" is also
        # how "Opayemi" starts, and "uba" how "Ubah" does.
        for n in range(min(4, len(words) - 1), 0, -1):
            last = " ".join(words[-n:])
            if any(_is_called(last, r) for r in matched):
                continue
            named = banks.named(last)
            if not named or (matched and wanted and not set(named) & set(wanted)):
                continue
            split = _best([(s, r) for r in rows
                           if (s := _person_score(" ".join(words[:-n]), r))])
            if split:
                matched, wanted = split, named
                break
    label = ""
    if wanted:
        from transfers.bank_resolver import rank

        label = rank(wanted.values())[0].name
    elif bank_name:
        label = " ".join(bank_name.split())[:40]
    if not matched:
        return Found(bank=label, own=bool(own_words))
    if wanted:
        there = [r for r in matched if _at_bank(r, wanted, banks)]
    elif bank_name:
        # A bank was named and we cannot tell which. Paying the account we do
        # know, at another bank, would ignore half of the instruction.
        from transfers.bank_resolver import same_name

        there = [r for r in matched if same_name(r.bank_name, bank_name)]
    else:
        there = matched
    return Found(rows=_one_per_account(there or matched, banks), bank=label,
                 other_banks=not there, own=bool(own_words))


def narrow_recipients(rows: list, answer: str) -> list:
    """The rows an answer to "which one?" leaves: a number on the list, the last
    digits of an account, a bank ("opay"), a name, or both."""
    low = " ".join(str(answer or "").split())
    place = list_position(low, len(rows))
    if place is not None:
        if low.lower() == "first" and place == 0:
            # On its own "first" is also how people say First Bank. When one is
            # further down the list, it is not ours to choose.
            banks = _Banks()
            first_bank = banks.named("first bank")
            also = [r for r in rows[1:] if first_bank and _at_bank(r, first_bank, banks)]
            return [rows[0], *also]
        return [rows[place]]
    if re.fullmatch(r"\d{1,2}", low):
        return []
    digits = re.sub(r"\D", "", low)
    if len(digits) >= 4 and re.fullmatch(r"[\d\s-]+", low):
        return [r for r in rows if r.account_number.endswith(digits)]
    text = " ".join(_ANSWER_FILLER.sub(" ", _NOISE.sub(" ", _JOIN.sub(" ", low))).split())
    banks = _Banks()
    wanted = banks.named(text)
    if wanted:
        return [r for r in rows if _at_bank(r, wanted, banks)]
    words = text.split()
    for n in range(min(4, len(words) - 1), 0, -1):
        wanted = banks.named(" ".join(words[-n:]))
        if wanted:
            person = " ".join(words[:-n])
            return [r for r in rows if _person_score(person, r) and _at_bank(r, wanted, banks)]
    return _best([(s, r) for r in rows if (s := _person_score(text, r))])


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
