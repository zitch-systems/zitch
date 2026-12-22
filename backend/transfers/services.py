"""Bank payout orchestration — shared by the HTTP API and the WhatsApp channel.

Keeps a single implementation of the money movement (debit -> provider payout ->
settle/refund -> save beneficiary) so both entry points behave identically.
Callers do their own auth / PIN / tier-limit checks and name-enquiry first, then
hand a resolved account name to `execute_payout`.
"""
import logging
from decimal import Decimal

from django.db import transaction as db_transaction
from django.db.models import F
from django.utils import timezone

from utility import wema as wema_provider
from utility.providers import payout_send
from utility.wema import classify_transfer_status
from wallet.models import Transaction
from wallet.services import (
    DuplicateTransaction,
    InsufficientFunds,
    LimitExceeded,
    debit,
    merge_transaction_meta,
    settle_or_refund,
)

from .models import Bank, Beneficiary

log = logging.getLogger("zitch")

# Generic words that carry no identity: dropping them lets "Moniepoint MFB" match
# "Moniepoint Microfinance Bank" while keeping "First Bank" != "Fidelity Bank".
# The joiners matter as much as the nouns: without them "First Bank" never meets
# "First Bank of Nigeria".
# "merchant" belongs with "microfinance": a licence class, not an identity — the
# rail may still carry Nova Bank under its former "Nova Merchant Bank" name. Words
# that DO distinguish real banks stay (e.g. "trust": Titan Trust != PremiumTrust).
_NAME_NOISE = {"bank", "banks", "plc", "ltd", "limited", "nigeria", "nigerian", "ng",
               "mfb", "microfinance", "merchant", "finance", "psb", "payment", "service",
               "services", "digital", "company", "co", "of", "for", "and", "the"}

# Banks whose legal name on the rail is nothing like the trade name we show in the
# picker — no amount of token normalization gets "GTBank" to "Guaranty Trust". Each
# group maps every spelling we have seen to one id; a bank is matched when both
# sides land on the same id. Keys are already normalized (tokens sorted), so
# "United Bank for Africa" appears here as "africa united".
#
# Deliberately explicit rather than fuzzy: these decide which bank a payout is
# routed to, and a plausible-but-wrong guess sends real money to the wrong bank.
_ALIAS_GROUPS = (
    ("gtb", ("gtbank", "gt", "guaranty trust", "guaranty")),
    ("uba", ("uba", "africa united")),
    ("fcmb", ("fcmb", "city first monument")),
    ("scb", ("scb", "chartered standard")),
    ("vfd", ("v vfd", "vfd", "v")),
    ("momo", ("momo mtn", "momo")),
    ("smartcash", ("airtel smartcash", "smartcash")),
    ("citi", ("citi", "citibank")),
    # Our picker says "Mint MFB"; the rail lists the licensed entity behind it,
    # "MINT-FINEX MFB" (090281). Confirmed against the rail's own leftover list —
    # it carries no other Mint.
    ("mint", ("mint", "finex mint", "mintfinex", "mintyn")),
    # Flutterwave bought Orokam MFB: the rail lists 090567 as "FLUTTERWAVE MFB",
    # and our row keeps the old name beside the new (transfers 0008).
    ("flutterwave", ("flutterwave", "orokam", "flutterwave orokam")),
)
_ALIASES = {key: canon for canon, keys in _ALIAS_GROUPS for key in keys}


def normalize_bank_name(name: str) -> str:
    """Identity-bearing tokens of a bank name, sorted and joined."""
    import re

    words = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower()).split()
    kept = [w for w in words if w not in _NAME_NOISE]
    return " ".join(sorted(kept or words))


def bank_name_keys(name: str) -> tuple:
    """The keys `name` can be matched on, most-precise first.

    1. the normalized token key            ("premium trust")
    2. the same with spaces squashed       ("premiumtrust") — one side writes the
       trade name as one word, the other as two
    3. an explicit alias id, for trade names that share no words at all
    """
    key = normalize_bank_name(name)
    squashed = key.replace(" ", "")
    alias = _ALIASES.get(key) or _ALIASES.get(squashed)
    return (key, squashed, f"alias:{alias}" if alias else None)


def _suggest(name: str, leftovers: list[dict], limit: int = 5) -> list:
    """Rail rows that plausibly ARE `name`, for a human to confirm.

    Shares a distinctive word with our name, or contains it as a prefix of one
    ("Mint" -> "MINT-FINEX"). Purely advisory — nothing is applied off a
    suggestion, because "plausibly the same bank" is not good enough to route
    money on.
    """
    ours = set(normalize_bank_name(name).split())
    if not ours:
        return []
    scored = []
    for row in leftovers:
        theirs = set(normalize_bank_name(row["name"]).split())
        shared = ours & theirs
        if not shared:
            # A word of ours that starts one of theirs (or vice versa) still counts,
            # so a hyphenated or run-together legal name is not missed.
            shared = {a for a in ours for b in theirs
                      if len(a) > 2 and (b.startswith(a) or a.startswith(b))}
        if shared:
            scored.append((len(shared), -len(theirs), row))
    scored.sort(key=lambda s: (-s[0], s[1], s[2]["name"]))
    return [r for _, _, r in scored[:limit]]


def nip_code(code: str) -> str:
    """The six-digit NIP code a rail code stands for: "90832" is "090832".

    Only a dropped leading zero is put back. A three-digit sort code belongs to
    another numbering: 011 is First Bank, 000011 is Unity Bank.
    """
    return code.zfill(6) if len(code) == 5 else code


def compare_bank_codes(remote: list[dict]) -> dict:
    """Classify our payout bank codes against the rail's own bank list.

    `remote` is `utility.wema.get_banks()["banks"]` — `[{bank_name, bank_code}]`.
    Returns `{agree, differ, ambiguous, unmatched, remote_count, ok}`, where the
    three problem lists carry `{name, ours, rail}` rows.

    We resolve recipients by `(account_number, bank_code)` in the RAIL's code
    space, but ours were seeded from a NIBSS/Paystack mirror (see seed_plans), so
    a code that differs there fails name enquiry for every account number a user
    types — and the gateway reports that as an invalid account number, never as a
    bank problem.

    A name matching more than one remote row is `ambiguous`, never resolved by
    guessing: writing the wrong code here misroutes real money. `rail_unmatched`
    lists the rail's own leftover names, which is what a human needs to close a
    gap by hand (or to extend _ALIAS_GROUPS).

    Matching runs key by key (see bank_name_keys) and stops at the first key that
    hits, so an exact name match is never overridden by a looser one. Each matched
    row records `via` — exact / squashed / alias — so every rewrite is auditable.
    """
    rows = [r for r in (remote or []) if r.get("bank_code")]
    indexes: list[dict] = [{}, {}, {}]
    for row in rows:
        for i, key in enumerate(bank_name_keys(row.get("bank_name", ""))):
            if key:
                indexes[i].setdefault(key, []).append(row)

    # The code is what a transfer sends, so a code the rail carries is payable
    # whatever either side calls the bank. The first live run (19 Dec 2026)
    # reported ~50 banks as "transfers will fail" that only spelt their name
    # differently ("Grant" / "GRANTS"), and 25 as ambiguous that the rail simply
    # lists twice, as 090832 and 90832, with ours already one of the two.
    by_code = {}
    by_number: dict[str, set] = {}
    for row in rows:
        by_code.setdefault(row["bank_code"], row)
        by_number.setdefault(nip_code(row["bank_code"]), set()).add(row["bank_code"])

    labels = ("exact", "squashed", "alias")
    out = {"agree": [], "differ": [], "ambiguous": [], "unmatched": [], "renamed": [],
           "rail_unmatched": [], "remote_count": len(rows)}
    claimed = set()
    for bank in Bank.objects.filter(active=True).order_by("name"):
        row = {"name": bank.name, "ours": bank.bank_code, "code": bank.code,
               "popular": bank.popular}
        ours = bank.bank_code or ""
        hits, via = [], ""
        for i, key in enumerate(bank_name_keys(bank.name)):
            if key and indexes[i].get(key):
                hits, via = indexes[i][key], labels[i]
                break
        if not hits:
            if ours in by_code:
                # Payable as it is; the name is only spelt differently. Listed so a
                # human can see the two names side by side, never changed.
                claimed.add(id(by_code[ours]))
                out["renamed"].append({**row, "rail_name": by_code[ours].get("bank_name", "")})
                continue
            forms = by_number.get(nip_code(ours))
            if forms and len(forms) == 1:
                # The same number with or without its leading zero ("90003" for
                # "090003"): the rail's spelling of our own code.
                code = next(iter(forms))
                claimed.add(id(by_code[code]))
                out["differ"].append({**row, "rail": code, "via": "code",
                                      "rail_name": by_code[code].get("bank_name", "")})
                continue
            out["unmatched"].append(row)
            continue
        claimed.update(id(h) for h in hits)
        codes = {h["bank_code"] for h in hits}
        if len(codes) > 1 and ours in codes:
            out["agree"].append(row)        # ours is one of the rail's own forms
        elif len(codes) > 1:
            out["ambiguous"].append({**row, "rail": sorted(codes), "via": via})
        elif hits[0]["bank_code"] == bank.bank_code:
            out["agree"].append(row)
        else:
            out["differ"].append({**row, "rail": hits[0]["bank_code"],
                                  "rail_name": hits[0].get("bank_name", ""), "via": via})

    # What the rail carries that we never matched. Reporting ALL of it was useless
    # in practice: the live rail returns ~1000 rows, nearly all microfinance banks
    # we do not list, so the answer for the two banks that mattered was buried in a
    # wall of names. Each unmatched bank instead carries its own shortlist — the
    # rail rows sharing one of its distinctive words — which is what a human needs
    # to close the gap (e.g. "Mint MFB" -> "MINT-FINEX MFB = 090281").
    leftovers = sorted(
        ({"name": r.get("bank_name", ""), "code": r["bank_code"]}
         for r in rows if id(r) not in claimed),
        key=lambda r: r["name"])
    for row in out["unmatched"]:
        row["suggestions"] = _suggest(row["name"], leftovers)
    out["rail_unmatched_count"] = len(leftovers)
    out["rail_unmatched"] = leftovers
    out["ok"] = not (out["differ"] or out["ambiguous"] or out["unmatched"])
    return out


def retire_banks(unmatched: list[dict]) -> list[str]:
    """Take banks the rail cannot pay out of the picker. Returns their names.

    Only `unmatched` rows from compare_bank_codes(): no name on the rail and no
    form of the code either, so every transfer to them fails name enquiry. A
    popular bank is never retired on this evidence alone - a rail outage that
    returned half a list must not take GTBank out of the app.
    """
    retired = []
    for row in unmatched or []:
        if row.get("popular"):
            continue
        if Bank.objects.filter(code=row["code"], active=True, popular=False).update(active=False):
            retired.append(row["name"])
    return retired


def apply_bank_codes(differ: list[dict]) -> int:
    """Write the rail's code onto the `differ` rows from compare_bank_codes()."""
    updated = 0
    for row in differ or []:
        bank = Bank.objects.filter(code=row["code"]).first()
        if bank and row.get("rail"):
            bank.bank_code = row["rail"]
            bank.save(update_fields=["bank_code"])
            updated += 1
    return updated


#: Seconds the bank auto-detection waits for the banks to answer.
DETECT_DEADLINE = 12


class AccountMatches(list):
    """The banks an account resolved at, and whether the sweep could ask them.

    ``unreachable`` is True when nothing matched and at least one bank could not
    be asked (the name-enquiry rail answered 502/503/504, refused the connection
    or did not answer by the deadline). "No match" then means "unknown", not
    "this account is at none of these banks".
    """

    unreachable = False


_UNREACHABLE = object()


def detect_account_banks(account_number: str) -> AccountMatches:
    """Auto-detect which bank(s) a 10-digit NUBAN belongs to.

    A NUBAN can't be mapped to a bank offline, so we run a name-enquiry across the
    active banks in parallel and keep the ones that resolve, returning
    ``[{"bank", "bank_name", "name"}]`` (``bank`` is our slug code). Usually one
    match; a number that's a valid account at two banks (different holders) returns
    both. Cached briefly per account number so a re-resolve/retry doesn't re-sweep.

    MOCK mode (no payout keys) returns a single deterministic match — fanning out
    there would make every bank "match" the stub — so the flow stays testable.
    """
    from concurrent.futures import ThreadPoolExecutor, wait

    from django.core.cache import cache

    from utility.providers import payout_live, payout_resolve_account

    ckey = f"acctdetect:{account_number}"
    cached = cache.get(ckey)
    if cached is not None:
        return AccountMatches(cached)

    # Sweep only the `popular` banks (the high-volume set covering nearly all
    # transfer traffic): each probe is a paid provider name-enquiry, and the
    # picker now lists ~40+ banks — fanning out to all of them for every typed
    # account would be slow and expensive. An account at a non-popular bank
    # just isn't auto-detected; the user picks the bank manually (which
    # resolves at that one bank). Falls back to every active bank if no bank
    # is flagged popular (e.g. a stale seed).
    banks = list(Bank.objects.filter(active=True, popular=True).exclude(bank_code=""))
    if not banks:
        banks = list(Bank.objects.filter(active=True).exclude(bank_code=""))
    if not payout_live():
        # No live name-enquiry rail: this is a placeholder, NOT a real detection.
        # Flag it `mock` so callers don't present the stub bank/name as verified.
        matches = AccountMatches([{"bank": banks[0].code, "bank_name": banks[0].name,
                                   "name": "ADEYEMI WILLIAM", "mock": True}]
                                 if banks else [])
        cache.set(ckey, matches, 60)
        return matches

    def probe(b):
        res = payout_resolve_account(account_number, b.bank_code)
        if res.get("success") and res.get("name"):
            return {"bank": b.code, "bank_name": b.name, "name": res["name"]}
        return _UNREACHABLE if res.get("unreachable") else None

    # Answer within DETECT_DEADLINE whatever the slowest bank does. One bank
    # that never answers held every customer on "Loading bank…" until its read
    # timed out (55 s on 5 Dec 2026, Access Bank). Banks still out at the
    # deadline are left running and ignored; the customer can still pick their
    # bank by hand, which asks that one bank.
    matches, complete = AccountMatches(), True
    if banks:
        ex = ThreadPoolExecutor(max_workers=min(8, len(banks)))
        futures = {ex.submit(probe, b): i for i, b in enumerate(banks)}
        try:
            done, pending = wait(futures, timeout=DETECT_DEADLINE)
            found = sorted(((futures[f], f.result()) for f in done if f.exception() is None), key=lambda x: x[0])
            unanswered = len(pending) + sum(1 for f in done if f.exception() is not None) \
                + sum(1 for _, r in found if r is _UNREACHABLE)
            complete = not unanswered
            matches = AccountMatches(r for _, r in found if r and r is not _UNREACHABLE)
            if unanswered:
                log.warning("account_detect_partial answered=%s unanswered=%s found=%s",
                            len(banks) - unanswered, unanswered, len(matches))
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    if not matches and not complete:
        # Nothing matched, but some banks were never asked. On 5 Dec 2026 the
        # rail answered every enquiry with 502 from 20:37 UTC, and this empty
        # sweep was kept for ten minutes: the customer was told to pick the bank
        # by hand, and still told so after the rail came back. Keep nothing.
        matches.unreachable = True
        return matches
    # A partial sweep is kept briefly, so a retry a minute later asks again.
    cache.set(ckey, list(matches), 600 if complete else 60)
    return matches


def rank_account_matches(user, account_number: str, matches: list[dict]) -> list[dict]:
    """The banks an account number matched, most probable first.

    A number can be a real account at more than one bank (different holders).
    The send screen lists them all and the customer picks, so the order is the
    guess. Best signal first:

    1. this customer has paid this exact account at that bank before (more
       transfers, then the most recent, wins);
    2. the number passes the NUBAN check digit for that bank's code;
    3. other Zitch customers pay this account at that bank (how many of them);
    4. the bank is one of the high-volume ones, then the original order.

    Only the order changes: nothing is dropped and no other customer's details
    are returned. The first row carries ``likely: True`` when a signal actually
    sets it apart, so the app can say "Most likely" without overclaiming.
    """
    from django.db.models import Count

    if len(matches) < 2:
        return matches
    from .nuban import nuban_valid

    slugs = [m.get("bank") for m in matches]
    banks = {b.code: b for b in Bank.objects.filter(code__in=slugs)}

    def keys(bank):
        out = set()
        if bank is None:
            return out
        if bank.bank_code:
            out.add(("code", bank.bank_code))
        if bank.name:
            out.add(("name", bank.name.strip().lower()))
        return out

    rows = Beneficiary.objects.filter(account_number=account_number)
    mine, crowd = {}, {}
    if user is not None and getattr(user, "pk", None):
        for r in rows.filter(user=user).only("bank_code", "bank_name", "transfer_count", "last_sent_at", "saved"):
            for k in (("code", r.bank_code), ("name", (r.bank_name or "").strip().lower())):
                if k[1]:
                    mine[k] = r
        rows = rows.exclude(user=user)
    for k_field, value_field in (("code", "bank_code"), ("name", "bank_name")):
        for row in rows.values(value_field).annotate(n=Count("user", distinct=True)):
            value = (row[value_field] or "").strip()
            if value:
                k = (k_field, value.lower() if k_field == "name" else value)
                crowd[k] = max(crowd.get(k, 0), row["n"])

    def score(item):
        index, m = item
        bank = banks.get(m.get("bank"))
        ks = keys(bank)
        own = next((mine[k] for k in ks if k in mine), None)
        paid = own is not None and (own.transfer_count or own.saved)
        last = own.last_sent_at.timestamp() if own is not None and own.last_sent_at else 0
        return (
            1 if paid else 0,
            (own.transfer_count or 0) if own is not None else 0,
            last,
            1 if bank is not None and nuban_valid(account_number, bank.bank_code) else 0,
            max((crowd.get(k, 0) for k in ks), default=0),
            1 if bank is not None and bank.popular else 0,
            -index,
        )

    scored = sorted(enumerate(matches), key=score, reverse=True)
    ranked = [dict(m) for _, m in scored]
    for m in ranked:
        m.pop("likely", None)
    if score(scored[0])[:-1] > score(scored[1])[:-1]:
        ranked[0]["likely"] = True
    return ranked


class PayoutError(Exception):
    """A payout could not be completed.

    `kind` is one of: ``duplicate`` (idempotency key already used),
    ``insufficient`` (balance too low), or ``provider`` (the rail rejected it,
    wallet already refunded). `message` is safe to show the user.
    """

    def __init__(self, kind: str, message: str):
        self.kind = kind
        self.message = message
        super().__init__(message)


def _note_source_restricted(user, wallet, txn, message) -> None:
    """The bank refused to debit the sender's own account because of a hold.

    The pre-debit check let this payout through on a lift, or on the bank's own
    account-status read saying there was no restriction. The refusal outranks
    both: put the account back behind the check, stop that status read vouching
    for it until a real lift succeeds (so retries are refused before any debit
    instead of debiting and refunding each time), and tell operations. The
    customer has already been refunded.
    """
    import re

    from django.utils import timezone

    from utility.alerts import alert
    from wallet.models import Wallet

    wema_provider.record_debit_refusal(wallet.account_number)
    Wallet.objects.filter(pk=wallet.pk).update(pnd_lifted=False, updated=timezone.now())
    alert("Bank refused a payout because the sender's account has a hold",
          level="error", user_id=getattr(user, "id", None),
          account_suffix=wallet.account_number[-4:], reference=txn.reference,
          bank_message=re.sub(r"\d{4,}", "#", str(message or ""))[:120])


def await_payout_settlement(txn, budget_seconds=None) -> None:
    """Give a PENDING bank transfer a few seconds to reach its outcome.

    The bank often answers the transfer request "processing" and confirms it
    moments later. This watches the ledger row, which the bank's callback or the
    poller may settle, and also asks the bank for the status itself. Only a
    confirmed SUCCESS is acted on here; a failure or anything unclear is left to
    the callback and the reconcile job, exactly as before. It never sends or
    re-sends money.
    """
    import time

    from django.conf import settings

    from wallet.services import settle_payout

    if budget_seconds is None:
        budget_seconds = getattr(settings, "PAYOUT_SETTLE_WAIT_SECONDS", 0)
    budget = max(0.0, min(float(budget_seconds or 0), 15.0))
    if budget <= 0 or txn is None:
        return
    started = time.monotonic()
    # The bank's callback settles the row, usually about three seconds in, and is
    # seen on the next read. Asking the bank for the status blocks this loop for
    # as long as the bank takes to answer (1.6 s on 22 Dec 2026), so asking early
    # only hid a callback that had just arrived and delayed the receipt. It is
    # the fallback for a callback that is late or lost.
    next_lookup = min(5.0, budget * 0.6)
    while True:
        txn.refresh_from_db(fields=["transaction_status", "meta"])
        if txn.transaction_status != Transaction.PENDING:
            return
        elapsed = time.monotonic() - started
        if elapsed >= budget:
            return
        if elapsed >= next_lookup:
            next_lookup = elapsed + 3.0
            try:
                transfer_meta = (txn.meta or {}).get("wema_transfer") or {}
                status = wema_provider.confirm_transfer_status(
                    txn.reference,
                    platform_reference=str(transfer_meta.get("platform_reference") or ""))
                outcome = classify_transfer_status(
                    (status.get("status") or "").upper(), envelope_ok=True)
                if status.get("success") and outcome == "success":
                    settle_payout(txn.reference)
                    continue
            except Exception:  # noqa: BLE001 - the reconcile job still settles it
                log.warning("payout_settle_wait_lookup_failed ref=%s", txn.reference)
        time.sleep(min(0.3, max(0.05, budget - elapsed)))


def execute_payout(user, amount: Decimal, account_number: str, bank, name: str,
                   note: str = "", idempotency_key: str = "", channel: str = "",
                   fee: Decimal | None = None) -> Transaction:
    """Debit the wallet, send the payout, settle/refund, and save the beneficiary.

    The caller must already have verified the PIN + tier limits and resolved
    `name` via the provider's name-enquiry. Raises PayoutError on a duplicate,
    insufficient funds, or a provider failure (wallet auto-refunded).

    Returns the ledger transaction — **which is not always Successful**. The
    "pending" branch below returns a row still marked Pending, both for an
    accepted-but-queued transfer and for the ambiguous send-timeout where Wema
    may or may not have paid. CHECK `transaction_status` before telling a
    customer their money arrived: this docstring used to promise a settled row,
    and the WhatsApp path believed it and issued receipts for transfers that had
    not gone through.

    `channel`, when set to "whatsapp", is stamped onto the ledger row's meta so
    the post-save alert knows the customer already saw a receipt and a balance
    line in that same chat and does not need a second "Debit alert" message.

    `fee` is the bank's transfer fee the customer was shown and confirmed (see
    wallet.transfer_fees); when omitted it is quoted here. It is debited as its
    own "Transfer fee" row in the same database transaction as the transfer, so
    the balance must cover both, and it follows the transfer from then on.
    """
    # A NUBAN minted while the rail was mocked exists nowhere at the bank, but it is
    # still on the wallet once live keys are set — and it is what we send as the
    # payout's sourceAccountNumber. The rail's enquiry then fails and blames "the
    # account number", which reads as the RECIPIENT's. Refuse before the debit:
    # otherwise every attempt debits, fails at the rail and refunds, leaving a trail
    # of reversals and a user watching money leave and come back.
    from utility.providers import payout_live
    from wallet.services import get_or_create_wallet, is_demo_account

    # Read the wallet from the DB rather than off `user`. The reverse one-to-one
    # accessor serves a cache pinned to this `user` INSTANCE, and any caller that
    # already touched the wallet earlier in the same request — provisioning the
    # NUBAN, lifting its PND, crediting it — holds a different Python object, so
    # the cached copy still shows the pre-mutation state. Every check below is a
    # source-account safety gate reading exactly the fields such a caller has just
    # written: a NUBAN that now exists still reads as missing, and a hold that has
    # just been lifted still reads as placed. The PND branch then also SAVES this
    # object, which would write the stale copy back over the fresh row.
    wallet = get_or_create_wallet(user)
    from wallet.services import assert_customer_spending_available
    try:
        assert_customer_spending_available(user)
    except LimitExceeded as exc:
        raise PayoutError("rail_unavailable", str(exc)) from exc
    if payout_live() and wallet is not None and is_demo_account(wallet):
        raise PayoutError(
            "source_unusable",
            "Your Zitch account number was issued in test mode and can't send money. "
            "Contact support to have it reissued — your balance is safe.")

    # No NUBAN of their own: there is no account to debit (Partnership never falls
    # back to a pool), so payout_send would refuse — but only AFTER the debit, and
    # with "Payouts are temporarily unavailable, please try again shortly". That reads
    # as a passing outage and invites exactly the one thing that cannot work: waiting.
    # The account is missing until someone finishes setting it up. Say so, and say it
    # before taking the money.
    if payout_live() and not getattr(wallet, "account_number", ""):
        log.warning("payout_no_source user=%s (no wallet NUBAN)", getattr(user, "id", "?"))
        raise PayoutError(
            "source_missing",
            "Your Zitch account number isn't set up yet, so there's nothing to send from. "
            "Finish account setup, then try again — your balance is safe.")

    # A freshly issued partnership NUBAN can receive before Wema has removed its
    # Post-No-Debit hold. Never create a ledger debit until that source account is
    # confirmed debit-ready. This also repairs accounts whose earlier background
    # retry used the wrong BVN/NIN product route.
    if (wema_provider.wema_live() and wallet is not None
            and getattr(wallet, "account_number", "") and not wallet.pnd_lifted):
        pnd = wema_provider.lift_debit_restriction(wallet.account_number)
        if not pnd.get("success"):
            log.warning("payout_source_pnd_not_lifted user=%s account=%s message=%s attempts=%s",
                        getattr(user, "id", "?"), wallet.account_number[-4:],
                        pnd.get("message", ""),
                        wema_provider.describe_pnd_attempts(pnd.get("attempts")))
            raise PayoutError(
                "source_restricted",
                "Your Zitch account is still being activated for transfers. "
                "Please try again shortly — your balance has not been debited.")
        wallet.pnd_lifted = True
        wallet.save(update_fields=["pnd_lifted", "updated"])

    narration = " ".join(str(note or "").split())[:60] or f"Transfer to {name}"
    from wallet.transfer_fees import debit_transfer_fee, transfer_fee

    fee = (transfer_fee(amount, bank.bank_code, bank.name) if fee is None
           else Decimal(str(fee)).quantize(Decimal("0.01")))
    meta = {"account": account_number, "bank": bank.name,
            "recipient_name": name, "note": narration, "narration": narration,
            "reconcile": True, "channel": channel}
    if fee > 0:
        meta["transfer_fee"] = str(fee)
        from wallet.transfer_fees import stamp_duty

        duty = stamp_duty(amount, bank.bank_code, bank.name)
        if 0 < duty <= fee:
            meta["stamp_duty"] = str(duty)

    try:
        # The transfer and its fee commit together or not at all: a balance
        # that covers the transfer but not the fee refuses both.
        with db_transaction.atomic():
            txn = debit(
                user, amount, f"Transfer to {name}"[:Transaction._meta.get_field("service").max_length],
                # Pre-flag `reconcile` ATOMICALLY with the debit, BEFORE the provider
                # call (mirroring run_provider_purchase). The debit commits on its own,
                # with no lock held across the network I/O, so a worker crash between the
                # send and the settle write would otherwise orphan a committed PENDING
                # row the payout sweep (filters meta__reconcile=True) could never find —
                # money debited, never settled or reversed. Cleared below only on a
                # definitively delivered result.
                meta=meta,
                idempotency_key=idempotency_key,
            )
            if fee > 0:
                debit_transfer_fee(user, txn, fee)
    except DuplicateTransaction:
        raise PayoutError("duplicate", "This request was already processed.")
    except InsufficientFunds:
        if fee > 0:
            raise PayoutError(
                "insufficient",
                f"Insufficient wallet balance for this transfer and its ₦{fee:,.2f} bank fee.")
        raise PayoutError("insufficient", "Insufficient wallet balance.")
    except LimitExceeded as exc:
        raise PayoutError("limit_exceeded", str(exc))

    # Wema per-user-balance model: debit the sender's own NUBAN.
    # Use the same freshly read account that passed the source-readiness checks.
    # user.wallet may be a cached copy from before provisioning/account repair.
    sender_source = wallet.account_number or ""
    result = payout_send(amount, txn.reference, narration,
                         bank.bank_code, account_number, name, bank_name=bank.name,
                         source_account=sender_source)

    # Wema callbacks may identify a transfer by its platform reference rather than
    # echoing our transactionReference. Persist both identifiers immediately so a
    # later authenticated callback can map to this exact debit.
    merge_transaction_meta(txn, {"wema_transfer": {
        "platform_reference": str(result.get("platform_reference") or ""),
        "status": str(result.get("status") or ""),
    }})

    if result.get("pending"):
        outcome = "pending"
    elif result.get("success"):
        # APIM accepting a request is not proof the recipient was paid.  Unknown
        # provider status strings are held for reconciliation; only the explicit
        # terminal-success legend can settle the ledger.
        outcome = classify_transfer_status(result.get("status"), envelope_ok=True)
    else:
        outcome = "failed"

    if outcome == "success":
        # Confirmed sent — settle through the locked state machine. A concurrent
        # callback/reconciler may already have resolved the row; never overwrite
        # its terminal state from this request's stale in-memory object.
        settled = settle_or_refund(txn, {"success": True, "status": result.get("status", "")})
        if settled == "quarantined":
            # A bank-history sweep found conflicting returned-funds evidence
            # while this provider response was in flight.  The debit remains on
            # a durable operator-review hold.  Return the row as under review so
            # callers preserve their retry key and never invite a second payout.
            txn.refresh_from_db()
            txn.provider_outcome = "quarantined"
            return txn
        if settled != "success":
            log.critical("payout_state_conflict ref=%s provider=success ledger=%s",
                         txn.reference, settled)
            raise PayoutError(
                "state_conflict",
                "The bank response conflicted with the ledger. Your transaction is under review.",
            )
    elif outcome == "pending":
        # Accepted-but-queued (PENDING/PROCESSING), OR an AMBIGUOUS outcome — a send
        # timeout / lost response on the non-idempotent transfer POST, where Wema may
        # already have paid the recipient. HOLD the debit: never refund a
        # maybe-delivered transfer (that would drain the float and, on retry, double-
        # pay). The row stays PENDING with the reconcile flag pre-set above; the
        # transfer webhook or the payout reconciler (verify_payout) settles it
        # (settle_payout) or reverses it (reverse_transfer) once the outcome is known.
        # The caller reports "processing", not "sent".
        pass
    else:
        # Definitive rejection (validation error / OTP-required misconfig): the
        # transfer was NOT executed, so refunding the sender is safe.
        #
        # Record WHY on the row first, the way settle_or_refund does for VAS. The
        # reason was previously raised to the user and logged, and nowhere else —
        # so after the fact, with no shell and no log access, a failed payout was
        # indistinguishable from any other failed payout. It is the single most
        # useful field when a rail starts rejecting transfers.
        settled = settle_or_refund(
            txn,
            {"success": False,
             "message": result.get("message", "") or "Transfer failed",
             "status": result.get("status", "")},
        )
        if settled == "quarantined":
            # A conflicting returned-credit record beats this stale provider
            # response. Keep the debit under review and make every caller render
            # it as non-terminal rather than clearing the durable retry key.
            txn.refresh_from_db()
            txn.provider_outcome = "quarantined"
            return txn
        # A verified callback/reconciler can win before this stale failure
        # response returns. Its success is authoritative; refunding would create
        # free money after the recipient was paid.
        if settled != "success":
            if sender_source and wema_provider.is_debit_restriction_message(result.get("message")):
                _note_source_restricted(user, wallet, txn, result.get("message", ""))
            raise PayoutError("provider", result.get("message", "Transfer failed"))

    # Record the recipient for next time. This is a RECENT, never a saved
    # beneficiary: `saved` and `nickname` are absent from `defaults` on purpose,
    # so a repeat payout to somebody the customer has already saved and named
    # cannot quietly undo either. Nothing in the payout path decides what belongs
    # in a customer's address book; only the customer does.
    row, _ = Beneficiary.objects.get_or_create(
        user=user, account_number=account_number, bank_name=bank.name,
        defaults={"name": name[:Beneficiary._meta.get_field("name").max_length],
                  "bank_code": bank.bank_code, "color": bank.color or "#0FA295"},
    )
    # Automatic recipient memory is separate from the explicit address book:
    # every successful/accepted transfer increments the private frequency counter.
    # After transfer #3 it becomes eligible for account-number search/autofill;
    # after transfer #51 it is promoted to Beneficiary (saved=True). This is
    # idempotent for retries because the payout itself is idempotent.
    Beneficiary.objects.filter(pk=row.pk).update(transfer_count=F("transfer_count") + 1,
                                                 last_sent_at=timezone.now())
    row.refresh_from_db(fields=["transfer_count", "saved", "name", "bank_code", "color", "nickname"])
    if row.transfer_count > 50 and not row.saved:
        row.saved = True
        row.save(update_fields=["saved"])
    txn.refresh_from_db()
    # Carried on the transaction so the caller can offer "save this recipient"
    # against the exact row we just wrote, rather than re-deriving it from an
    # account number — which would cost a second name enquiry to answer a
    # question we already know the answer to.
    txn.beneficiary_id = row.id
    # Carried so the receipt can ask the same question the chat asks, on the
    # same terms, rather than each surface inventing its own threshold.
    txn.beneficiary_transfers = row.transfer_count
    txn.beneficiary_saved = row.saved
    return txn
