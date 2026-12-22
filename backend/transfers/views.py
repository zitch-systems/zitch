"""Bank transfer (payout) endpoints + saved beneficiaries.

Payout to external banks runs on Wema/ALAT; until keys are set this runs in MOCK
mode in dev/tests and resolves/settles automatically so the flow is testable (in
production it fails closed). Money still moves correctly out of the wallet ledger.
Wema exposes NO payout webhook — a PENDING transfer is settled/reversed by the
reconcile_wema poller (utility/management/commands/reconcile_wema.py).
"""
import re

from django.db.models import F

from common.http import (
    MIN_TRANSFER, api, check_confirmed_price, check_daily_limit, check_send_limits, fail, id_field, idempotent_replay, ok,
    parse_amount, require_user, spend_key, verify_transaction_pin,
)
from common.ratelimit import ratelimit
from utility.providers import payout_resolve_account
from wallet.models import Transaction
from wallet.services import existing_for_key
from wallet.transfer_fees import transfer_fee

from .bank_aliases import aliases_for, short_name
from .models import Bank
from .services import PayoutError, detect_account_banks, execute_payout, rank_account_matches


def _name_tokens(name: str) -> set:
    """Significant word tokens of a holder name, lowercased (drops 1-char bits
    and common prefixes), for tolerant comparison."""
    drop = {"mr", "mrs", "ms", "dr", "miss"}
    toks = re.sub(r"[^a-z ]", " ", (name or "").lower()).split()
    return {t for t in toks if len(t) > 1 and t not in drop}


def _names_match(shown: str, resolved: str) -> bool:
    """Whether the holder name the user confirmed matches the freshly-resolved
    account holder. Tolerant of word order, middle names and prefixes: matches if
    they share >=2 tokens, or one name's tokens are a subset of the other's."""
    a, b = _name_tokens(shown), _name_tokens(resolved)
    if not a or not b:
        return False
    return len(a & b) >= 2 or a <= b or b <= a


@api
def list_banks(request):
    """POST /api/transfers/banks/ -> {banks: [{code, name, color, logo}]}

    Popular (high-volume) banks lead the list so the picker shows the banks
    almost everyone sends to before the long alphabetical tail.
    """
    banks = Bank.objects.filter(active=True).order_by("-popular", "name")
    return ok(banks=[{"code": b.code, "name": b.name,
                      # What people call it, from the shared table rather than a
                      # short list inline here. The inline one carried only short
                      # forms for a dozen banks, so the names customers actually
                      # copy off a statement — "Guaranty Trust Bank", "United Bank
                      # for Africa" — still matched nothing, which reads as the
                      # bank not existing. It also keyed "first" to First Bank,
                      # which FCMB and FairMoney have an equal claim to.
                      "aliases": aliases_for(b.code), "short": short_name(b.code),
                      "color": b.color, "logo": b.logo} for b in banks])


def active_bank(requested):
    """The active bank the app named, by our slug ("wema") or by its NIBSS code
    ("035").

    A recent or saved recipient carries the NIBSS code (Beneficiary.bank_code is
    what the payout used), and the send screen passes it straight back as
    `bank`. Looking that up by slug alone found nothing, so paying a recent
    recipient failed with "Select a bank" before any money moved (5 Dec 2026).
    The slug wins when both could match.
    """
    value = str(requested or "").strip()
    if not value:
        return None
    return (Bank.objects.filter(code=value, active=True).first()
            or Bank.objects.filter(bank_code=value, active=True).exclude(bank_code="").order_by("-popular", "name").first())


def _beneficiary(b) -> dict:
    """One recipient, as the app reads it.

    The first six keys are what shipped builds already consume, with the values
    they already have — `name` stays the bank's holder name and `initials` stays
    derived from it. Everything after is additive, so a phone that has not
    updated keeps rendering exactly what it renders today.
    """
    return {
        "id": b.id, "name": b.name, "account_number": b.account_number,
        "bank_name": b.bank_name, "initials": b.initials, "color": b.color,
        "bank_code": b.bank_code, "nickname": b.nickname,
        "display_name": b.display_name, "saved": b.saved,
        "transfer_count": b.transfer_count,
        "frequent": b.transfer_count >= 3,
        "last_sent_at": b.last_sent_at.isoformat() if b.last_sent_at else None,
    }


def clean_nickname(raw) -> tuple:
    """(nickname, error). Shared with the WhatsApp rail so one label is legal in
    both places — a name a customer sets in the app has to be retypable in chat.

    Whitespace is collapsed rather than merely stripped, because "Mum " and
    "Mum" looking identical while comparing unequal is exactly how a nickname
    becomes ambiguous later, and an ambiguous name is one we refuse to pay.
    """
    text = " ".join(str(raw or "").split())
    if not text:
        return "", ""
    if len(text) > 80:
        return "", "That name is too long. Try something shorter."
    if text.isdigit():
        # A nickname of digits is indistinguishable from an account number in a
        # chat message, where both arrive as bare text.
        return "", "Give them a name rather than a number."
    return text, ""


@api
@require_user
def list_beneficiaries(request):
    """POST /api/transfers/beneficiaries/ {access_token}
    -> {beneficiaries: [{id, name, account_number, bank_name, initials, color,
                         bank_code, nickname, display_name, saved}]}

    Every recipient, saved and unsaved alike. Deliberately unfiltered: a saved
    recipient IS a recent, and the send screen's fast path — filling the bank and
    holder name for an account the customer has paid before, with no name-enquiry
    round trip — reads this same list.
    """
    # EVERY recipient, saved and unsaved alike, and deliberately so. This list is
    # what the send screen's fast path reads to fill in a bank and holder name
    # the moment a known account number is typed, with no name-enquiry round
    # trip, and what its "Sent before" suggestions are drawn from. Filtering it
    # to saved rows took that away from every app build already on a customer's
    # phone — those builds read this key and know no other — and took it away
    # even where the account was paid only once or twice, which is exactly the
    # case the fast path exists for.
    #
    # Which of these rows belongs in the ADDRESS BOOK is a different question,
    # answered by `saved` on each row and applied by the client. `frequent_recipients`
    # stays for callers that want the pre-filtered view.
    # Newest transfer first, so the send screen's "Recent transfers" reads in
    # order; rows from before last_sent_at existed follow, newest first.
    items = request.user_obj.beneficiaries.order_by(F("last_sent_at").desc(nulls_last=True), "-created")
    frequent = request.user_obj.beneficiaries.filter(transfer_count__gte=3).order_by("-created")
    return ok(
        beneficiaries=[_beneficiary(b) for b in items],
        frequent_recipients=[_beneficiary(b) for b in frequent],
    )


def _own_beneficiary(request):
    """(row, error_response). Always resolved through the caller's own related
    manager, so a guessed id belonging to somebody else is a 404 and never a
    read of another customer's recipient."""
    # id_field, not int(): int(float("inf")) raises OverflowError, and a float
    # or bool is not a row id.
    pk = id_field(request.data, "beneficiary_id") or 0
    row = request.user_obj.beneficiaries.filter(pk=pk).first() if pk else None
    if row is None:
        return None, fail("That recipient is no longer in your list.", status=404)
    return row, None


@api
@require_user
def save_beneficiary(request):
    """POST /api/transfers/beneficiaries/save/ {access_token, beneficiary_id, nickname?}
    -> {success, beneficiary}

    Keeps a recipient the customer has already paid. There is no way to add an
    account that was never paid: rows in this table are what the send screen
    treats as proof that money once reached that account, and manufacturing one
    would put an unverified account under a heading that reads "Sent before".
    """
    row, error = _own_beneficiary(request)
    if error:
        return error
    nickname, problem = clean_nickname(request.data.get("nickname"))
    if problem:
        return fail(problem)
    if nickname and request.user_obj.beneficiaries.filter(
            nickname__iexact=nickname).exclude(pk=row.pk).exists():
        return fail(f"You already have someone called {nickname}.", status=409)
    row.nickname = nickname or row.nickname
    row.saved = True
    row.save(update_fields=["nickname", "saved"])
    return ok(success=True, beneficiary=_beneficiary(row))


@api
@require_user
def rename_beneficiary(request):
    """POST /api/transfers/beneficiaries/rename/ {access_token, beneficiary_id, nickname}
    -> {success, beneficiary}

    An empty nickname clears the label and leaves the recipient saved under the
    bank's holder name. Naming someone is itself an act of keeping them, so a
    rename saves an unsaved row rather than quietly labelling a recent that the
    customer would then not find in their address book.
    """
    row, error = _own_beneficiary(request)
    if error:
        return error
    nickname, problem = clean_nickname(request.data.get("nickname"))
    if problem:
        return fail(problem)
    if nickname and request.user_obj.beneficiaries.filter(
            nickname__iexact=nickname).exclude(pk=row.pk).exists():
        return fail(f"You already have someone called {nickname}.", status=409)
    row.nickname = nickname
    row.saved = row.saved or bool(nickname)
    row.save(update_fields=["nickname", "saved"])
    return ok(success=True, beneficiary=_beneficiary(row))


@api
@require_user
def delete_beneficiary(request):
    """POST /api/transfers/beneficiaries/delete/ {access_token, beneficiary_id}
    -> {success}

    Removes the row outright rather than only clearing `saved`. The customer
    asked for the recipient to be gone, and leaving it behind as a recent would
    keep it visible on the send screen and keep the account answering to the
    typed-account fast path — which is not what "remove" means to anyone.
    """
    row, error = _own_beneficiary(request)
    if error:
        return error
    row.delete()
    return ok(success=True)


@api
@ratelimit("resolve_account", limit=20, window=60)
@require_user
def resolve_account(request):
    """POST /api/transfers/resolve/ {access_token, account_number, bank?}
    -> {success, name, bank, bank_name, matches}

    With ``bank`` (our slug) it resolves at that one bank. WITHOUT it, the bank is
    auto-detected: a name-enquiry runs across the active banks and the match(es)
    are returned, so the app fills the bank in automatically once a 10-digit
    account number is typed (``matches`` lists every hit; usually exactly one).
    """
    raw_account = request.data.get("account_number")
    acct = raw_account.strip() if isinstance(raw_account, str) else ""
    if not re.fullmatch(r"[0-9]{10}", acct):
        return fail("Enter a valid 10-digit account number")

    bank_slug = str(request.data.get("bank", "") or "").strip()
    if bank_slug:  # explicit bank (manual pick / override) — resolve at just that one
        bank = active_bank(bank_slug)
        if bank is None:
            return fail("Select a bank", status=404)
        res = payout_resolve_account(acct, bank.bank_code)
        if not res.get("success"):
            return _name_enquiry_failure(res)
        return ok(success=True, name=res.get("name", ""), bank=bank.code, bank_name=bank.name,
                  mock=bool(res.get("mock")),
                  matches=[{"bank": bank.code, "bank_name": bank.name, "name": res.get("name", "")}])

    matches = detect_account_banks(acct)  # auto-detect across banks
    if not matches and getattr(matches, "unreachable", False):
        # The rail could not be asked, so picking the bank by hand would fail
        # the same way: say the check is unavailable, not that no bank matched.
        return _name_enquiry_failure({"unreachable": True})
    # More than one bank: put the most probable first (this customer's own
    # history, the check digit, then where other customers send it).
    matches = rank_account_matches(request.user_obj, acct, matches)
    if not matches:
        return fail("Couldn't detect the bank for this account number — pick the bank manually.", status=404)
    top = matches[0]
    # `mock` => the name-enquiry rail isn't configured and `top` is a placeholder,
    # not a real detection. The app must not silently auto-fill it as verified.
    return ok(success=True, name=top["name"], bank=top["bank"], bank_name=top["bank_name"],
              mock=bool(top.get("mock")), matches=matches)


def _name_enquiry_failure(result):
    if result.get("unreachable"):
        return fail("The bank could not verify the recipient right now. Try again shortly.",
                    status=503, code="name_enquiry_unavailable")
    return fail(result.get("message") or "Could not verify this account number", status=400)


@api
@ratelimit("transfer_charge", limit=60, window=60)
@require_user
def transfer_charge(request):
    """POST /api/transfers/charge/ {access_token, amount, bank?} -> {fee, total}

    The fee the bank takes for sending ``amount`` to ``bank``, and the total the
    send flow will debit. ``bank`` is the same value /api/transfers/send/ takes
    (the bank's ``code``); a numeric bank code also works. It is the quote the send
    debits as its own "Transfer fee" row (wallet.transfer_fees): Wema's NIP charge
    plus VAT, nothing for a transfer to another Wema account. Without ``bank`` the
    quote assumes another bank.
    """

    amount = parse_amount(request.data.get("amount"))
    if amount is None:
        return fail("Enter a valid amount")
    requested = str(request.data.get("bank") or "").strip()
    bank = None
    if requested:
        bank = (Bank.objects.filter(code=requested).first()
                or Bank.objects.filter(bank_code=requested).first())
    fee = (transfer_fee(amount, bank.bank_code, bank.name) if bank is not None
           else transfer_fee(amount, requested))
    return ok(success=True, amount=str(amount), fee=str(fee), total=str(amount + fee))


@api
@require_user
@ratelimit("bank_transfer", limit=12, window=60)
def bank_transfer(request):
    """POST /api/transfers/send/
    {access_token, account_number, bank, name, amount, note?, transaction_pin}
    -> {success, wallet, reference}
    """
    user, data = request.user_obj, request.data
    raw_account = data.get("account_number")
    acct = raw_account.strip() if isinstance(raw_account, str) else ""
    if not re.fullmatch(r"[0-9]{10}", acct):
        return fail("Enter a valid 10-digit account number")
    bank_code = str(data.get("bank", ""))
    amount = parse_amount(data.get("amount"))
    if amount is None:
        return fail("Enter a valid amount")
    if amount < MIN_TRANSFER:
        return fail(f"Minimum transfer is ₦{MIN_TRANSFER:,.0f}")

    raw_key = data.get("idempotency_key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        return fail(
            "A stable idempotency key is required for bank transfers",
            status=400,
            code="idempotency_key_required",
        )
    key = spend_key(raw_key, user, "bank", acct, bank_code, amount)
    replay = idempotent_replay(existing_for_key(user, key))
    if replay:
        return replay
    shown_name, note = data.get("name") or "", data.get("note") or ""
    if not isinstance(shown_name, str) or not isinstance(note, str):
        return fail("Enter a valid recipient name and note.")
    shown_name = shown_name.strip()

    # Everything below authorizes or enriches a NEW payout. A lost-response
    # retry must replay before mutable PIN/limit/bank/name-enquiry state can make
    # the client discard its original key and submit a second transfer.
    pin_err = verify_transaction_pin(user, data.get("transaction_pin"))
    if pin_err:
        return pin_err
    bank = active_bank(bank_code)
    if bank is None:
        return fail("Select a bank", status=404)

    limit_err = check_send_limits(user, amount)
    if limit_err:
        return limit_err

    # Daily transfer cap (after replay so a retried transfer replays cleanly).
    daily_err = check_daily_limit(user, amount, "transfer")
    if daily_err:
        return daily_err

    # Resolve server-side for the authoritative account name (name enquiry at the
    # submitted bank), then ENFORCE that it matches the holder the user confirmed
    # in the app. Routing is purely by {account_number, bank_code}, so without this
    # a stale/auto-detected/wrong bank could send to a different real person while
    # the app showed the expected name — money leaves to the wrong account.
    resolved = payout_resolve_account(acct, bank.bank_code)
    if not resolved.get("success"):
        return _name_enquiry_failure(resolved)
    resolved_name = (resolved.get("name") or "").strip()
    # Only enforce on a LIVE enquiry. In mock mode (no live name-enquiry) the
    # resolved name is a fixed stub, so comparing it would false-block.
    if (not resolved.get("mock") and shown_name and resolved_name
            and not _names_match(shown_name, resolved_name)):
        # Block: the account resolves to someone other than who the user confirmed.
        return fail(
            f"This account belongs to {resolved_name}, not {shown_name}. "
            "Re-check the account number and bank before sending.",
            status=409, code="account_mismatch", resolved_name=resolved_name)
    name = resolved_name or shown_name or "Bank recipient"

    # Replays above keep their original outcome. Newer clients bind a new
    # transfer to the total they reviewed, including the bank fee.
    fee = None
    if "expected_total" in data:
        fee = transfer_fee(amount, bank.bank_code, bank.name)
        error = check_confirmed_price(data, amount + fee, field="expected_total")
        if error is not None:
            return error
    try:
        txn = execute_payout(user, amount, acct, bank, name, note=note,
                             idempotency_key=key, channel="app", fee=fee)
    except PayoutError as exc:
        if exc.kind == "duplicate":
            # Try to replay the original outcome (idempotent_replay returns ok(success=True, duplicate=True)).
            # If the prior row isn't found yet (race between debit write and this read),
            # return a clear duplicate signal with duplicate=True so the frontend treats it
            # as "already processed" instead of showing "Error / success".
            return idempotent_replay(existing_for_key(user, key)) or fail(
                "This transfer was already submitted. Check your transaction history.",
                status=409, code="duplicate", duplicate=True,
            )
        if exc.kind == "insufficient":
            # Names the bank fee when it is what tipped the balance over.
            return fail(exc.message or "Insufficient wallet balance", status=402)
        if exc.kind == "limit_exceeded":
            return fail(exc.message, status=403, code="limit_exceeded")
        if exc.kind == "state_conflict":
            prior = existing_for_key(user, key)
            return ok(
                pending=True,
                under_review=True,
                reference=prior.reference if prior is not None else "",
                message=("The bank response conflicted with the ledger. Your "
                         "transaction is under review; do not send it again."),
            )
        # Provider messages pass through to the user, but a bare status echo
        # ("success" when the API REQUEST succeeded) or an empty string would render
        # a nonsense "Error / success" dialog on app builds that show the message
        # raw — replace those with a real sentence.
        message = (exc.message or "").strip()
        if not message or message.lower() in ("success", "successful"):
            message = "Transfer could not be completed. Please try again."
        prior = existing_for_key(user, key)
        if exc.kind == "provider":
            from wallet.services import DAILY_LIMIT_MESSAGE, is_account_type_limit_message

            if is_account_type_limit_message(message):
                message = DAILY_LIMIT_MESSAGE
            return fail(
                message,
                status=422,
                code="transfer_failed",
                reference=prior.reference if prior is not None else "",
                refunded=True,
            )
        source_codes = {
            "source_unusable": "source_account_unusable",
            "source_missing": "source_account_missing",
            "source_restricted": "source_account_restricted",
        }
        return fail(
            message,
            status=422,
            code=source_codes.get(exc.kind, "transfer_failed"),
            reference=prior.reference if prior is not None else "",
        )

    from django.conf import settings as dj_settings

    from wallet.services import get_or_create_wallet

    from .services import await_payout_settlement

    await_payout_settlement(
        txn, min(5.0, float(getattr(dj_settings, "PAYOUT_SETTLE_WAIT_SECONDS", 0) or 0)))
    wallet = get_or_create_wallet(user)
    # The bank's transfer fee debited alongside (wallet.transfer_fees), for the receipt.
    fee = str((txn.meta or {}).get("transfer_fee") or "0.00")
    quarantine = (txn.meta or {}).get("wema_reversal_quarantine") or {}
    if (txn.transaction_status == Transaction.PENDING
            or (isinstance(quarantine, dict) and quarantine.get("active") is True)):
        # Rail queued it but hasn't confirmed — don't claim "sent".
        return ok(pending=True, wallet=str(wallet.balance), reference=txn.reference, name=name,
                  fee=fee, narration=(txn.meta or {}).get("narration", ""),
                  message=("Your transfer is under review. Do not send it again; "
                           "we will update its final status after reconciliation."
                           if isinstance(quarantine, dict) and quarantine.get("active") is True
                           else
                           "Your transfer is processing. Its final status will be updated "
                           "after the bank confirms the outcome."))
    if txn.transaction_status == Transaction.FAILED:
        # The bank refused it while we waited (its callback, or the status read in
        # await_payout_settlement, refunded the amount and fee). Never a receipt:
        # 422 like the provider refusal above, so the app drops its retry key and
        # shows the reason instead of "Money sent".
        from wallet.services import customer_safe_failure

        meta = txn.meta or {}
        return fail(
            customer_safe_failure(
                {"message": meta.get("message") or meta.get("failure") or ""},
                service="Transfer", fallback="the bank did not complete it"),
            status=422, code="transfer_failed", reference=txn.reference,
            wallet=str(wallet.balance), refunded=True)
    return ok(success=True, wallet=str(wallet.balance), reference=txn.reference, name=name,
              fee=fee, narration=(txn.meta or {}).get("narration", ""),
              # So the receipt can offer "save this recipient" and act on the tap
              # with an id, rather than posting an account number back and paying
              # for a second name enquiry to identify a row we just wrote.
              beneficiary_id=getattr(txn, "beneficiary_id", None),
              # Enough for the receipt to decide whether keeping this recipient is
              # worth offering, on the same terms the chat uses.
              beneficiary_transfers=getattr(txn, "beneficiary_transfers", 0),
              beneficiary_saved=bool(getattr(txn, "beneficiary_saved", False)),
              message="Money sent")
