from wallet.electricity import is_postpaid, prepaid_token  # noqa: E402
from transfers import bank_resolver  # noqa: E402 - router_tail runs inside router's globals
from types import SimpleNamespace  # noqa: E402
from exams import views as exam_rules  # noqa: E402
from utility import data_bundles  # noqa: E402



def _advance_transfer(pa: PendingAction, user, msisdn: str, text: str) -> None:
    state = pa.state

    if state == "amount":
        amount = _amount_answer(text)
        if amount is None:
            return _reroute_or_reprompt(
                pa, msisdn, text,
                f"Please enter a valid amount, at least ₦{MIN_TRANSFER:,.0f} (e.g. 5000 or 5k).")
        if amount < MIN_TRANSFER:
            return reply(msisdn, f"Please enter a valid amount, at least ₦{MIN_TRANSFER:,.0f} (e.g. 5000 or 5k).")
        limit_msg = send_limit_error(user, amount) or daily_limit_error(user, amount, "transfer")
        if limit_msg:
            _clear_actions(msisdn)
            return _limit_reply(msisdn, user, limit_msg)
        if _insufficient(user, amount):
            return reply(msisdn, f"Insufficient balance. You have {_money(_fresh_wallet_balance(user))} available. "
                                 "Enter a lower amount, or \"cancel\".")
        pa.payload["amount"] = str(amount)
        acct = pa.payload.get("account") or ""
        if acct:
            # The message that opened this already gave the account and named the
            # bank ("Transfer to access 2000000121 brightway enterprise"); only the
            # amount was missing. Carry on from there instead of asking again.
            known = Bank.objects.filter(code=pa.payload.get("bank_slug") or "",
                                        active=True).first()
            if known is not None:
                return _resolve_and_confirm(pa, user, msisdn, known)
            return _offer_bank(pa, user, msisdn, _bank_resolution(
                pa.payload.get("bank_query") or "", acct,
                whole_answer=bool(pa.payload.get("bank_is_name"))))
        _touch(pa, state="account", payload=pa.payload)
        return reply(msisdn, "Enter the recipient's 10-digit account number.")

    if state == "account":
        acct = re.sub(r"\D", "", text)
        if len(acct) != 10:
            # A sentence, not a bare number: "Send 3100 to 5476951723 moniepoint".
            # Joining all its digits gave a 14-digit "account" and the customer was
            # told their real account number was not 10 digits. Read the one
            # account number out of it, and the bank and amount it names too.
            found = re.findall(r"(?<!\d)\d{10}(?!\d)", text or "")
            if len(found) != 1:
                return _reroute_or_reprompt(
                    pa, msisdn, text,
                    "That doesn't look like a 10-digit account number. Please try again.")
            acct = found[0]
            _, amount = _paste_parts(text)
            if amount is not None and amount >= MIN_TRANSFER:
                pa.payload["amount"] = str(amount)
            pa.payload["account"] = acct
            _touch(pa, state="bank", payload=pa.payload)
            return _offer_bank(pa, user, msisdn, _bank_resolution(text, acct))
        pa.payload["account"] = acct
        _touch(pa, state="bank", payload=pa.payload)
        if re.search(r"[a-z]{2}", text or "", re.I):
            # "it's 5476951723 opay": the bank came with the number.
            res = _bank_resolution(text, acct)
            if res.bank is not None or res.named:
                return _offer_bank(pa, user, msisdn, res)
        if pa.payload.get("bank_query"):
            # "send 1k to my opay": the bank was already given, only the account
            # number was missing.
            return _offer_bank(pa, user, msisdn, _bank_resolution(
                pa.payload["bank_query"], acct, whole_answer=True))
        return reply(msisdn, "Which bank? Type the bank name (e.g. GTBank, Access, Opay).")

    if state == "bank":
        matches = _narrow_by_account(_match_banks(text), text, pa.payload.get("account") or "")
        if not matches:
            return _reroute_or_reprompt(pa, msisdn, text,
                                       "I couldn't find that bank. Type the name again, or \"cancel\".")
        if len(matches) > 1:
            shown = matches[:6]
            pa.payload["bank_choices"] = [b.code for b in shown]
            _touch(pa, state="bank_pick", payload=pa.payload)
            # The list caps at 6; with the full bank catalogue a loose name can
            # match more, so when we truncate, tell the user how to narrow it
            # instead of silently hiding the rest.
            prompt = ("I found a few banks - pick yours:" if len(matches) <= 6
                      else f"I found {len(matches)} banks - here are the first 6. "
                           "Reply a number, or type the bank's exact name:")
            return reply_list(msisdn, prompt,
                              [(str(i + 1), b.name[:24], "") for i, b in enumerate(shown)],
                              button_label="Banks")
        return _resolve_and_confirm(pa, user, msisdn, matches[0])

    if state == "bank_pick":
        choices = pa.payload.get("bank_choices", [])
        try:
            idx = int(text.strip()) - 1
        except ValueError:
            # The prompt offers "type the bank's name" - so a name that names one
            # bank is the bank, listed or not ("gt", "first", "Access Bank").
            named = _narrow_by_account(_match_banks(text), text, pa.payload.get("account") or "")
            if len(named) == 1:
                return _resolve_and_confirm(pa, user, msisdn, named[0])
            if named and not _names_another_intent(text):
                pa.payload["bank_choices"] = [b.code for b in named[:6]]
                _touch(pa, state="bank_pick", payload=pa.payload)
                lines = "\n".join(f"{i + 1}  {b.name}" for i, b in enumerate(named[:6]))
                return reply(msisdn, "Which of these? Reply with the number:\n" + lines)
            return _reroute_or_reprompt(pa, msisdn, text,
                                       "Reply with the number of the bank from the list, or type "
                                       "its name - or \"cancel\".")
        if not (0 <= idx < len(choices)):
            return _reroute_or_reprompt(pa, msisdn, text,
                                       "That number isn't on the list. Try again, or \"cancel\".")
        bank = Bank.objects.filter(code=choices[idx], active=True).first()
        if bank is None:
            _clear_actions(msisdn)
            return reply(msisdn, "Something went wrong picking that bank. Reply \"menu\" to start over.")
        return _resolve_and_confirm(pa, user, msisdn, bank)

    if state == RECIPIENT_STATE:
        return _answer_which_recipient(pa, user, msisdn, text)

    if state == NAME_RETRY_STATE:
        return _retry_name_check(pa, user, msisdn, text)

    if state == "pin":
        return _try_pin(pa, user, msisdn, text)

    _clear_actions(msisdn)
    return send_menu(msisdn)


def _match_banks(text: str) -> list:
    """The banks an answer to "which bank?" names: the chat's bank question, the
    pick list, the form's Bank field. Short names count ("gt", "tg", "first",
    "access"), so do typos of them and half-typed names. See
    transfers.bank_resolver; a sentence goes through _bank_resolution instead.
    """
    return bank_resolver.match_banks(text, Bank.objects.filter(active=True))


def _bank_resolution(text: str, acct: str, *, whole_answer: bool = False):
    """Which bank a whole message means for this account number: what its words
    name, narrowed by the account number's check digit."""
    banks = list(Bank.objects.filter(active=True))
    nuban = nuban_bank_candidates(acct, banks) if len(acct or "") == 10 else None
    return bank_resolver.resolve(text, banks, account=acct, nuban=nuban,
                                 whole_answer=whole_answer)


def listed_accounts(text: str, reply_text: str = ""):
    """The accounts a picture showed, carried in a message (media._several).

    (message, [(account, bank, name)]): the message with the chosen account in
    place of the list once the customer has said which one - by its number, its
    place in the list, or its bank - else "" with the list to ask from. A
    message without a list comes back as it is, with []. `reply_text` is the
    customer's latest answer, which `text` ends with: a place in the list is read
    from it alone, so "2" still counts after an answer that named no account.
    """
    from .media import LISTED_ACCOUNTS, LISTED_LEAD
    from .people import list_position

    found = LISTED_ACCOUNTS.search(text or "")
    if not found:
        return text, []
    listed = []
    for part in found.group(1).split(";"):
        m = re.match(r"(\d{10})([^()]*+)(?:\(([^)]*+)\))?+$", part.strip())
        if m:
            listed.append((m[1], m[2].strip(), (m[3] or "").strip()))
    if not listed:
        return re.sub(r"\s+", " ", LISTED_ACCOUNTS.sub(" ", text)).strip(), []

    def without_lead(words):
        return " ".join(re.sub(re.escape(LISTED_LEAD), " ", words, flags=re.I).split())

    before = without_lead(text[:found.start()])
    after = text[found.end():].strip()
    said = f"{before} {after}".strip()

    def chosen(picks, words):
        if len(picks) != 1:
            return None
        account, bank, _name = picks[0]
        return " ".join(p for p in (words, account, bank) if p)

    # "2" answers "which one?" and nothing else: kept in the message, it was read
    # as the amount.
    latest = " ".join((reply_text or after).split())
    place = list_position(latest, len(listed))
    if place is not None:
        # On its own "first" is also how people say First Bank. When one is
        # further down the list, ask again rather than choose.
        if latest.lower() == "first" and any(
                {"first", "fbn", "fcmb"} & set(bank_resolver.tokens(bank))
                for _account, bank, _name in listed[1:]):
            return None, listed
        earlier = after[:-len(latest)] if after.endswith(latest) else ""
        return chosen([listed[place]], f"{before} {earlier}".strip()), listed
    # A number is matched as it was typed: joined up, "5000 0123456789" is one
    # long number that holds a different ten digits.
    typed = {re.sub(r"\D", "", n): n
             for n in re.findall(r"(?<!\d)\d(?:[ -]?\d){9}(?!\d)", said)}
    by_number = [row for row in listed if row[0] in typed]
    if by_number:
        words = said
        for row in by_number:
            words = words.replace(typed[row[0]], " ")
        return chosen(by_number, " ".join(words.split())), listed
    # Every bank the words name, not only the strongest: "palmpay or nombank"
    # names two, and is not a choice.
    banks = list(Bank.objects.filter(active=True))
    index = bank_resolver.BankIndex(banks)
    named = {pk for m in bank_resolver.find_mentions(said, index)
             for pk, (_bank, strength) in m.banks.items() if strength == bank_resolver.STRONG}
    words = set(bank_resolver.tokens(said)) - bank_resolver._STOPWORDS

    def meant(bank_name):
        if not bank_name:
            return False
        res = bank_resolver.resolve(bank_name, banks, whole_answer=True)
        pks = {res.bank.pk} if res.bank is not None else {b.pk for b in res.choices}
        # A bank we do not carry under that name still has a distinctive word
        # ("nombank") the customer may have typed.
        return bool(pks & named) or bool(
            set(bank_resolver._core(bank_resolver.tokens(bank_name))) & words)

    return chosen([row for row in listed if meant(row[1])], said), listed


def _ask_which_listed(user, msisdn: str, text: str, listed: list, *, rounds: int = 0) -> None:
    """Ask which of the accounts a picture showed to send to."""
    lines = "\n".join(
        f"{i}. {bank or 'Bank not shown'} {account}" + (f" ({name})" if name else "")
        for i, (account, bank, name) in enumerate(listed, start=1))
    if len(listed) == 1:
        question = (f"I could read only one of the accounts in the picture:\n{lines}\n"
                    "Reply 1 to send to it, or send the account number and bank you want.")
    else:
        question = (f"The picture shows {len(listed)} accounts:\n{lines}\n"
                    "Which one should I send to? Reply with its number or its bank.")
    if rounds >= _MAX_FOLLOW_UPS:
        return reply(msisdn, "I still can't tell which account you mean. Send the account "
                             "number and bank, e.g. 0123456789 GTBank 5000.\n\n" + menu_text())
    _new_flow(user, msisdn, "clarify", "answer",
              {"text": text[-1500:], "question": question[:1000], "rounds": rounds + 1})
    return reply(msisdn, f"{question}\n\nReply \"menu\" for options, or \"cancel\".")


def _narrow_by_account(matches: list, text: str, acct: str) -> list:
    """Of the banks an answer names, the ones this account number can be at.

    Only ever a narrowing: when none of them fits, the answer stands (a bank the
    customer named is an instruction, the check digit a hint) - except that a word
    with a second reading which DOES fit offers both ("first" with an FCMB number).
    """
    if not matches or len(acct or "") != 10:
        return matches
    fit = {b.pk for b in nuban_bank_candidates(acct)}
    narrowed = [b for b in matches if b.pk in fit]
    if narrowed:
        return narrowed
    if len(matches) == 1:
        others = bank_resolver.alternates(text, Bank.objects.filter(active=True), fit,
                                          bank=matches[0])
        return matches + [b for b in others if b.pk != matches[0].pk]
    return matches


def _shortlist(res) -> list:
    """The banks worth listing for the customer to pick from.

    All of them when there are a few. From a long list, only when the message
    named something (weakly - its candidates come first); otherwise the check
    digit alone allows a tenth of a thousand banks, and an alphabetical page of
    microfinance banks starting with "AAA Finance" is noise, not a choice. Then
    the popular ones it allows, or nothing: ask for the name.
    """
    if len(res.choices) <= 6 or res.phrase:
        return res.choices[:6]
    return [b for b in res.choices if getattr(b, "popular", False)][:6]


def _offer_bank(pa: PendingAction, user, msisdn: str, res) -> None:
    """Confirm the bank the message meant, or ask which one it is."""
    acct = pa.payload["account"]
    if res.bank is not None:
        return _resolve_and_confirm(pa, user, msisdn, res.bank)
    shown = _shortlist(res)
    if shown:
        pa.payload["bank_choices"] = [b.code for b in shown]
        _touch(pa, state="bank_pick", payload=pa.payload)
        lines = "\n".join(f"{i + 1}  {b.name}" for i, b in enumerate(shown))
        return reply(msisdn, f"Which bank is {acct} with? Reply with the number, "
                             f"or type the bank's name:\n{lines}")
    _touch(pa, state="bank", payload=pa.payload)
    return reply(msisdn, f"Which bank is {acct} with? Type the bank's name "
                         "(e.g. GTBank, Access, OPay).")


def _bank_items(candidates=None, query: str = "") -> list:
    """Dropdown data for the transfer form: {id, title} per active bank, popular
    first. When `candidates` (Bank rows) is given they lead the list - the
    NUBAN-narrowed suggestions - with everything else after, because a checksum
    match is a suggestion and the customer must stay able to pick any bank.

    `query` narrows the list to name matches. It exists because a Flow JSON
    Dropdown cannot be searched on the device - there is no filter property and
    no way for a TextInput to narrow one client-side - so the only place a bank
    list of this length can be searched at all is here, on a submit. Substring
    and case-insensitive: people look for "kuda" and "opay" in lower case, and
    for "ibom" as readily as they type the first letters.

    A query that matches NOTHING returns the full list rather than an empty one.
    A Dropdown bound to an empty array does not render at all - the customer gets
    a blank sheet with no way forward, which this repo has already been bitten by
    once (#357) - so a bad search must degrade to "no narrowing", never to a
    screen with nothing on it.
    """
    banks = list(Bank.objects.filter(active=True).order_by("-popular", "name")[:200])
    q = " ".join(str(query or "").split()).lower()
    if q:
        hits = [b for b in banks if q in b.name.lower()]
        if hits:
            banks = hits
    if candidates:
        heads = [b for b in banks if b.code in {c.code for c in candidates}]
        banks = heads + [b for b in banks if b.code not in {c.code for c in candidates}]
    return [{"id": b.code, "title": b.name} for b in banks[:200]]


def nuban_bank_candidates(account: str, banks=None) -> list:
    """The active banks this 10-digit NUBAN is checksum-valid for.

    The CBN algorithm bakes the bank code into the check digit: weights 3,7,3
    cycling over bank_code + the 9-digit serial, check = (10 - sum mod 10) mod
    10. Running it against every bank's code narrows hundreds to a handful -
    which is why this SUGGESTS an ordering and never picks silently when more
    than one matches: a wrong guess is money at the wrong institution.
    """
    from transfers.nuban import nuban_valid

    digits = "".join(ch for ch in str(account or "") if ch.isdigit())
    if len(digits) != 10:
        return []
    return [bank for bank in (banks if banks is not None else Bank.objects.filter(active=True))
            if nuban_valid(digits, bank.bank_code)]


def name_check_stamp(account, bank_code) -> dict:
    """When, and for exactly which account, the bank last gave a holder's name."""
    return {"at": int(time.time()), "for": f"{bank_code}:{account}"}


def name_check_is_fresh(payload: dict, bank_code) -> bool:
    """Whether the name on the confirm card came from the bank for this same
    account within WHATSAPP_NAME_CHECK_FRESH_SECONDS.

    Anything unclear (no stamp, another account or bank, a clock that went
    backwards) is not fresh, and the bank is asked again. 0 always asks again."""
    window = float(getattr(settings, "WHATSAPP_NAME_CHECK_FRESH_SECONDS", 0) or 0)
    stamp = payload.get("name_checked")
    if window <= 0 or not isinstance(stamp, dict):
        return False
    if stamp.get("for") != f"{bank_code}:{payload.get('account')}":
        return False
    try:
        age = time.time() - float(stamp.get("at"))
    except (TypeError, ValueError):
        return False
    return -1 <= age <= window


#: Shown, and kept with the recipient, when the bank gave no holder's name.
UNNAMED_HOLDER = "Bank recipient"


def _changed_hands(user, acct: str, bank, name: str) -> str:
    """The holder this customer knows the account by, when the bank now names someone
    else, else "". A phone-number account passes to a new owner with the number, and
    "Paying Mum" over a card naming a stranger reads as the bot vouching for them."""
    from django.db.models import Q

    known = [n for n in user.beneficiaries.filter(
        Q(bank_code=bank.bank_code) | Q(bank_name__iexact=bank.name), account_number=acct)
        .values_list("name", flat=True) if n.strip() and n != UNNAMED_HOLDER]
    return "" if any(_names_match(n, name) for n in known) else next(iter(known), "")


def _resolve_and_confirm(pa: PendingAction, user, msisdn: str, bank) -> None:
    """Name-enquiry against the bank, then show the confirm card and await PIN."""
    acct = pa.payload["account"]
    typing_while_waiting()
    res = payout_resolve_account(acct, bank.bank_code)
    if not res.get("success"):
        if res.get("unreachable"):
            return _name_check_unavailable(pa, msisdn, bank)
        _touch(pa, state="account")
        return reply(msisdn, f"Couldn't verify that account at {bank.name}. "
                             "Re-enter the 10-digit account number, or \"cancel\".")
    name = (res.get("name") or "").strip() or UNNAMED_HOLDER
    known = "" if res.get("mock") or name == UNNAMED_HOLDER else _changed_hands(user, acct, bank, name)
    if known:
        reply(msisdn, f"⚠️ This account now belongs to {name.upper()}, not {known.upper()}, "
                      "who you paid before. Check before you approve.")
    amount = Decimal(pa.payload["amount"])
    # Quoted once, here: the fee the customer sees before confirming is the fee
    # the transfer debits, and the funds check before the PIN covers both.
    from wallet.transfer_fees import transfer_fee

    fee = transfer_fee(amount, bank.bank_code, bank.name)
    pa.payload.update({"bank_code": bank.bank_code, "bank_name": bank.name, "name": name,
                       "fee": str(fee), "name_checked": name_check_stamp(acct, bank.bank_code)})
    if not _arm_confirm(pa, user):
        return
    cost = (f"\nBank fee {_money(fee)} • Total {_money(amount + fee)}" if fee > 0 else "")
    _send_confirm(pa, msisdn,
                  "Confirm transfer\n"
                  f"{_money(amount)} -> {name.upper()}\n"
                  f"{bank.name} • {acct}{cost}")


#: A transfer waiting to ask the bank for the account name again, after the
#: bank's name check was unavailable.
NAME_RETRY_STATE = "name_retry"

_NAME_CHECK_DOWN = ("The bank name check is temporarily unavailable. Nothing was sent - "
                    "your transfer details are saved.")


def _name_check_unavailable(pa: PendingAction, msisdn: str, bank) -> None:
    """The bank could not be asked whose account this is. Keep the transfer and
    offer to ask again, as the send-money form does ("Tap Continue to try
    again"). Deleting it made the customer type every detail again once the
    bank was back.

    Kept only while it is still the draft this check started from: the check
    can take seconds, and a message handled meanwhile may have replaced it.
    """
    pa.payload["retry_bank"] = bank.code
    kept = PendingAction.objects.filter(pk=pa.pk, state=pa.state).update(
        state=NAME_RETRY_STATE, payload=pa.payload,
        expires_at=_flow_deadline(NAME_RETRY_STATE, pa.payload))
    if not kept:
        return reply(msisdn, "The bank name check is temporarily unavailable. "
                             "Nothing was sent. Try sending the transfer request again shortly.")
    pa.state = NAME_RETRY_STATE
    return reply_buttons(
        msisdn, f"{_NAME_CHECK_DOWN}\n\nTap *Try again* in a minute, or reply \"cancel\".",
        [("continue", "Try again")],
        fallback=f"{_NAME_CHECK_DOWN}\n\nReply *continue* in a minute to try again, "
                 "or \"cancel\".")


def _retry_name_check(pa: PendingAction, user, msisdn: str, text: str) -> None:
    """The NAME_RETRY_STATE step: "continue" (or the Try again button) asks the
    bank again with the saved details; a new request starts that instead."""
    low = (text or "").strip().lower()
    if low in ("try again", "retry", "again") or _pending_reply_kind(text) == "proceed":
        bank = Bank.objects.filter(code=pa.payload.pop("retry_bank", ""), active=True).first()
        if bank is not None:
            return _resolve_and_confirm(pa, user, msisdn, bank)
        _touch(pa, state="bank", payload=pa.payload)
        return reply(msisdn, "Which bank? Type the bank name (e.g. GTBank, Access, Opay).")
    return _reroute_or_reprompt(pa, msisdn, text,
                                "Reply *continue* to check the account name with the bank "
                                "again, or \"cancel\".")


def _flow_pin_ok(pa: PendingAction, user, msisdn: str, text: str) -> bool:
    """Allow a chat PIN only in local development and tests."""
    if pa.payload.get("app_approval_only"):
        reply(msisdn, _confirm_prompt(pa))
        return False
    if pa.payload.get("otp_hash") or not _pin_in_chat_allowed():
        _clear_actions(msisdn)
        reply(msisdn, "For your security, your PIN can't be used in this chat. "
                      "Nothing was sent - please start again.")
        return False
    ok, code, message = evaluate_transaction_pin(user, text)
    if ok:
        return True
    if code == "pin_locked":
        _clear_actions(msisdn)
        # The shared message already says a reset is possible; here it also has
        # to say what to TYPE - said on every lock, not only the 24-hour one, so
        # the way out is offered from the first lock rather than an hour later.
        message += " Reply *reset pin* to choose a new one."
        reply(msisdn, message)
        return False
    attempts = int(pa.payload.get("pin_attempts", 0)) + 1
    if attempts >= PIN_FLOW_ATTEMPTS:
        _clear_actions(msisdn)
        reply(msisdn, "Too many wrong PIN attempts. Cancelled - reply \"menu\" to start over.")
        return False
    pa.payload["pin_attempts"] = attempts
    _touch(pa, payload=pa.payload)
    reply(msisdn, f"{message} Reply with your PIN, or \"cancel\".")
    return False


def _try_pin(pa: PendingAction, user, msisdn: str, text: str) -> None:
    if not _flow_pin_ok(pa, user, msisdn, text):
        return
    return _exec_transfer(pa, user, msisdn)


#: How often the settle wait re-reads the ledger. Short enough that a fast rail
#: is caught almost immediately, long enough that a 3-second budget is a handful
#: of queries rather than hundreds.
_SETTLE_POLL = 0.1

#: The three things that can have happened to money by the time a Flow closes,
#: plus the untagged default. The Flow's terminal screen shows one of them as its
#: heading, so "we tried" and "it worked" stop looking identical to the customer.
OUTCOME_SUCCESS = "success"
OUTCOME_PENDING = "pending"
OUTCOME_FAILED = "failed"


class Outcome(str):
    """An executor's closing line, tagged with what actually happened to the money.

    A plain `str` everywhere one is already used - the chat line, the approve
    API's `message`, the existing assertions - with one extra attribute the Flow
    endpoint reads to pick its terminal heading. A subclass rather than a tuple
    precisely so nothing that consumes these strings has to change, and so an
    executor that returns a bare string still renders correctly: untagged reads
    as `done`, which is what it has always meant.
    """

    status = "done"

    def __new__(cls, text: str, status: str = "done"):
        obj = super().__new__(cls, text)
        obj.status = status
        return obj


def _stored_provider_result(txn) -> dict:
    """Rebuild the safe, durable part of a provider result for a replay.

    ``settle_or_refund`` deliberately persists provider outcome fields on the
    ledger row (and stores a refusal as ``failure``).  A duplicate WhatsApp
    submission must read that row; it must never call the provider again or
    guess that "duplicate" means success.
    """
    result = dict(txn.meta or {})
    if result.get("failure") and not result.get("message"):
        result["message"] = result["failure"]
    return result


def _transfer_outcome(pa: PendingAction, user, msisdn: str, txn, *, replay: bool = False) -> Outcome:
    """Tell the customer what the transfer ledger says *now*.

    This is shared by the first response and an idempotent replay.  In
    particular, a duplicate key is only request identity: the durable row may
    still be Pending or may have failed and been refunded.
    """
    from wallet.alerts import mark_awaiting_settlement
    from wallet.models import Transaction

    txn.refresh_from_db(fields=["transaction_status", "meta", "reference"])
    _clear_actions(msisdn)
    amount = Decimal(pa.payload["amount"])
    who = pa.payload["name"].upper()

    from wallet.review_state import transaction_review_map
    if txn.pk in transaction_review_map([txn]):
        # A conflicting returned-funds row is awaiting maker/checker review.
        # Regardless of the payout row's pre-existing status, never issue a
        # success receipt or invite another payment while that hold is active.
        mark_awaiting_settlement(txn)
        lead = "That transfer" if replay else "Your transfer"
        line = (f"⏳ {lead} of {_money(amount)} to {who} is under review. "
                f"Do not send it again; we'll confirm after reconciliation. "
                f"Ref {txn.reference}.")
        reply(msisdn, line)
        return Outcome(line, OUTCOME_PENDING)

    if txn.transaction_status == Transaction.FAILED:
        result = _stored_provider_result(txn)
        reason = customer_safe_failure(
            result, service="transfer", fallback="the bank did not complete it")
        if reason == DAILY_LIMIT_MESSAGE:
            reply(msisdn, reason)
            return Outcome(reason, OUTCOME_FAILED)
        lead = "That earlier transfer" if replay else "Your transfer"
        line = (f"❌ {lead} of {_money(amount)} to {who} failed: {reason}. "
                f"Any held amount was returned. Ref {txn.reference}.")
        reply(msisdn, line)
        return Outcome(line, OUTCOME_FAILED)

    if txn.transaction_status == Transaction.PENDING:
        # "processing" is not an outcome, so the settlement alert has to be let
        # through when the row finally resolves.
        mark_awaiting_settlement(txn)
        lead = "That transfer" if replay else "Your transfer"
        line = (f"⏳ {lead} of {_money(amount)} to {who} is still processing - "
                f"we'll confirm once it settles. Ref {txn.reference}.")
        reply(msisdn, line)
        return Outcome(line, OUTCOME_PENDING)

    if txn.transaction_status != Transaction.SUCCESS:
        line = (f"That {_money(amount)} transfer to {who} has an unrecognised ledger "
                f"status. Do not send it again; contact support with ref {txn.reference}.")
        reply(msisdn, line)
        return Outcome(line, OUTCOME_PENDING)

    # Only a durable Successful row gets a receipt.  Replaying the receipt is
    # safe; replaying the payout is not, which is why this helper is reached only
    # after the idempotency lookup.
    wallet = get_or_create_wallet(user)
    reply_receipt(msisdn, "Transfer receipt", _transfer_rows(pa, txn),
                  ref=txn.reference, user=user, balance_after=wallet.balance)
    if not replay:
        _offer_to_save(user, msisdn, getattr(txn, "beneficiary_id", None))
    if replay:
        return Outcome(f"That {_money(amount)} transfer to {who} was already completed - "
                       "the receipt is in your chat.", OUTCOME_SUCCESS)
    return Outcome(f"{_money(amount)} sent to {who} - the receipt is in your chat.",
                   OUTCOME_SUCCESS)


_ENQUIRY_RETRY_WAIT = 1.0


def _bank_down_after_pin(pa: PendingAction, user, msisdn: str, bank) -> Outcome:
    """The PIN was right but the bank could not be asked whose account this is,
    so nothing was paid. Said as an outage - "check the account details" blamed
    the customer for the bank being down - and the details are kept for a retry.

    Kept as a NEW draft waiting on the name check (NAME_RETRY_STATE), never as
    this action: "continue" asks the bank again, shows the confirm card and takes
    a fresh PIN. This approval is spent; a later attempt cannot ride on it.
    """
    amount = Decimal(pa.payload["amount"])
    who = pa.payload["name"].upper()
    keep = {"pin_attempts": 0, "amount": str(amount), "account": pa.payload["account"],
            "retry_bank": bank.code}
    if pa.payload.get("narration"):
        keep["narration"] = pa.payload["narration"]
    _new_flow(user, msisdn, "transfer", NAME_RETRY_STATE, keep)
    line = (f"⚠️ The bank is unavailable right now, so your {_money(amount)} transfer to {who} "
            "was not sent and you were not charged.")
    reply_buttons(
        msisdn, f"{line}\n\nYour details are saved - tap *Try again* in a minute and confirm "
                "with your PIN.",
        [("continue", "Try again")],
        fallback=f"{line}\n\nYour details are saved - reply *continue* in a minute to try "
                 "again (you'll confirm with your PIN), or \"cancel\".")
    return Outcome("The bank is unavailable right now. Your transfer was not sent and you "
                   "were not charged. Your details are saved in the chat to try again.",
                   OUTCOME_FAILED)


def _exec_transfer(pa: PendingAction, user, msisdn: str) -> str:
    """Execute a PIN-confirmed transfer (called by the chat PIN path AND the
    secure Flow endpoint). Sends the chat receipt and returns a short outcome
    line for the Flow success screen."""
    from wallet.models import Transaction

    # Replay the actual ledger outcome before mutable bank/enquiry/limit state.
    # A disabled bank or an outage must not relabel an existing payment failed
    # and invite the customer to send it again with a new reference.
    prior = Transaction.objects.filter(user=user, idempotency_key=f"wa-{pa.pk}").first()
    if prior is not None:
        return _transfer_outcome(pa, user, msisdn, prior, replay=True)
    if velocity_exceeded(user):  # same fraud brake the app enforces (parity)
        _clear_actions(msisdn)
        msg = "Too many transactions in a short time. Please wait a few minutes and try again."
        reply(msisdn, msg)
        return Outcome(msg, OUTCOME_FAILED)
    amount = Decimal(pa.payload["amount"])
    bank = Bank.objects.filter(bank_code=pa.payload["bank_code"], active=True).first()
    if bank is None:
        _clear_actions(msisdn)
        msg = f"Something went wrong with your {_money(amount)} transfer. Reply \"menu\" to start over."
        reply(msisdn, msg)
        return Outcome(msg, OUTCOME_FAILED)
    # Re-run the name enquiry immediately before paying, exactly as the app does
    # (transfers.views.bank_transfer). The name shown at the "bank" step can be
    # minutes old by the time the PIN comes back, and routing is purely by
    # {account_number, bank_code} - if the account now resolves to someone else,
    # paying against the stale name sends money to the wrong real person.
    #
    # Not when the bank gave that name moments ago (see name_check_is_fresh): the
    # second enquiry then repeats the first, and on 22 Dec 2026 a transfer spent
    # over five seconds before reaching the bank, so its screen said "Pending".
    confirmed_name = pa.payload["name"]
    if name_check_is_fresh(pa.payload, bank.bank_code):
        fresh = {"success": True, "name": confirmed_name}
    else:
        fresh = payout_resolve_account(pa.payload["account"], bank.bank_code)
    if not fresh.get("success") or not str(fresh.get("name") or "").strip():
        # A read, so asking again is safe. On 27 Nov 2026 the bank answered one
        # enquiry with no name for an account it had named two minutes earlier,
        # and that single blank cancelled a payment the customer had authorised.
        time.sleep(_ENQUIRY_RETRY_WAIT)
        fresh = payout_resolve_account(pa.payload["account"], bank.bank_code)
    if not fresh.get("success") or not str(fresh.get("name") or "").strip():
        _clear_actions(msisdn)
        if fresh.get("unreachable"):
            return _bank_down_after_pin(pa, user, msisdn, bank)
        msg = ("We couldn't verify the recipient with the bank. Your transfer was not sent "
               "and you were not charged. Check the account details and try again shortly.")
        reply(msisdn, msg)
        return Outcome(msg, OUTCOME_FAILED)
    if fresh.get("success"):
        fresh_name = (fresh.get("name") or "").strip()
        # Only enforce on a LIVE enquiry: the mock returns a fixed stub, which
        # would false-block every sandbox transfer.
        if not fresh.get("mock") and fresh_name and not _names_match(confirmed_name, fresh_name):
            _clear_actions(msisdn)
            msg = (f"This account now belongs to {fresh_name}, not {confirmed_name.upper()}. "
                   f"Your {_money(amount)} transfer was not sent - please check the account "
                   "number and start again.")
            reply(msisdn, msg)
            return Outcome(msg, OUTCOME_FAILED)
        confirmed_name = fresh_name or confirmed_name
    try:
        # Stable key per flow: a re-sent "pin" message can't double-pay.
        txn = execute_payout(
            user, amount, pa.payload["account"], bank, confirmed_name,
            # The customer's own words on the beneficiary's statement. Falls back
            # inside execute_payout to "Transfer to <name>" when it is blank,
            # which is what every transfer sent before narration existed.
            note=_narration(pa),
            idempotency_key=f"wa-{pa.id}", channel="whatsapp",
            # The fee shown on the confirm card; older pending actions have none
            # stored and are quoted afresh.
            fee=Decimal(pa.payload["fee"]) if pa.payload.get("fee") is not None else None,
        )
    except PayoutError as exc:
        who = pa.payload["name"].upper()
        if (exc.kind in ("provider", "limit_exceeded")
                and (exc.message == DAILY_LIMIT_MESSAGE or is_account_type_limit_message(exc.message))):
            _clear_actions(msisdn)
            reply(msisdn, DAILY_LIMIT_MESSAGE)
            return Outcome(DAILY_LIMIT_MESSAGE, OUTCOME_FAILED)
        if exc.kind == "insufficient":
            _clear_actions(msisdn)
            fee = Decimal(str(pa.payload.get("fee") or "0"))
            and_fee = f" and its {_money(fee)} bank fee" if fee > 0 else ""
            msg = (f"Insufficient balance for the {_money(amount)} transfer to {who}"
                   f"{and_fee} - cancelled.")
            reply(msisdn, msg)
            return Outcome(msg, OUTCOME_FAILED)
        if exc.kind == "duplicate":
            # Duplicate means only that this action's key already has a ledger
            # row.  It does *not* mean the rail settled successfully.  Read the
            # row and render its actual terminal/pending state without sending
            # another payout.
            from wallet.models import Transaction

            prior = Transaction.objects.filter(
                user=user, idempotency_key=f"wa-{pa.id}").first()
            if prior is not None:
                return _transfer_outcome(pa, user, msisdn, prior, replay=True)
            _clear_actions(msisdn)
            msg = (f"That {_money(amount)} transfer to {who} was submitted before, but its "
                   "status is not available yet. Do not send it again; contact support so "
                   "we can confirm it.")
            reply(msisdn, msg)
            return Outcome(msg, OUTCOME_PENDING)
        if exc.kind == "state_conflict":
            # The bank said it paid but the ledger disagrees: the money has
            # probably left. Never a failure that invites a second payout - the
            # same under-review answer the app gives (transfers.views).
            from wallet.alerts import mark_awaiting_settlement
            from wallet.models import Transaction

            _clear_actions(msisdn)
            prior = Transaction.objects.filter(
                user=user, idempotency_key=f"wa-{pa.id}").first()
            if prior is not None:
                mark_awaiting_settlement(prior)
            ref = f" Ref {prior.reference}." if prior is not None else ""
            msg = (f"⏳ Your transfer of {_money(amount)} to {who} is under review. "
                   f"Do not send it again; we'll confirm after reconciliation.{ref}")
            reply(msisdn, msg)
            return Outcome(msg, OUTCOME_PENDING)
        _clear_actions(msisdn)
        msg = f"Transfer of {_money(amount)} to {who} failed: {exc.message}"
        reply(msisdn, msg)
        return Outcome(msg, OUTCOME_FAILED)

    return _finish_transfer(pa, user, msisdn, txn)


def _finish_transfer(pa: PendingAction, user, msisdn: str, txn) -> Outcome:
    # The bank usually confirms within seconds of answering "processing". Wait
    # for that, so the customer gets the receipt instead of "still processing"
    # followed by a second message. The receipt is made during the wait.
    from transfers.services import await_payout_settlement
    from wallet.models import Transaction

    if (txn.transaction_status == Transaction.PENDING
            and getattr(settings, "PAYOUT_SETTLE_WAIT_SECONDS", 0) > 0):
        try:
            prepare_receipt("Transfer receipt", _transfer_rows(pa, txn),
                            ref=txn.reference, user=user)
        except Exception:  # noqa: BLE001 - only a head start; the payment goes on
            log.exception("wa_receipt_ahead_not_started ref=%s", txn.reference)
    await_payout_settlement(txn)
    return _transfer_outcome(pa, user, msisdn, txn)


def _transfer_rows(pa: PendingAction, txn) -> list:
    """What a transfer's receipt says, the same before and after it settles."""
    amount = Decimal(pa.payload["amount"])
    rows = [
        ("To", pa.payload["name"].upper()),
        ("Bank", pa.payload["bank_name"]),
        ("Account", pa.payload["account"]),
        ("Amount", _money(amount)),
    ]
    charged = (txn.meta or {}).get("transfer_fee")
    if charged:
        rows.append(("Bank fee", _money(Decimal(str(charged)))))
        rows.append(("Total debited", _money(amount + Decimal(str(charged)))))
    rows += [("Reference", txn.reference),
             ("Date", timezone.localtime(txn.created).strftime("%d %b %Y, %H:%M"))]
    return _with_narration(pa, rows)


# ---------------------------------------------------------------------------
# Saved people - keeping a recipient, naming them, and paying them by name
# ---------------------------------------------------------------------------

BENEFICIARY_STATE = "beneficiary_menu"   # list shown, waiting for a row number
BENEFICIARY_PICK_STATE = "beneficiary_pick"   # row chosen, waiting for an action
BENEFICIARY_NAME_STATE = "beneficiary_name"   # waiting for the nickname itself

# How long a "not now" is respected. A customer who pays their landlord every
# month should be asked once, not after every rent payment: an offer that cannot
# be refused permanently is a nag, and this one rides on a metered channel.
_SAVE_DECLINE_TTL = 180 * 24 * 3600

# "send 5k to mum", "pay 2000 to landlord". Deliberately narrow: an amount, the
# word to, and a name. Anything carrying an account number is a paste and is
# handled by _start_transfer_from_paste, which is why the digit guard below
# refuses this path outright rather than trying to be clever about both.
#
# What people put around it is allowed for ("abeg send me 2k to ada", "transfer
# N2,000 naira give ada"), and so is the other order ("send ada 2k"). On 22 Dec
# 2026 the "me" in "Send me 1k to adetayo opay" was enough to miss this.
_ASK = r"^(?:(?:please|pls|plz|kindly|abeg|can\s+you|could\s+you|help\s+me|i\s+want\s+to)\s+)*"
_AMOUNT_WORD = r"(?P<amount>(?:₦|#|n|ngn)?\s*[\d,.]+\s*[km]?)(?:\s*naira)?"
_WHO = r"(?P<who>[a-z][a-z'\u2019 .\-]{0,59}?)"
_SEND_TO_NAME = re.compile(
    _ASK + r"(?:send|pay|transfer|trf|move)\s+(?:me\s+)?" + _AMOUNT_WORD
    + r"\s+(?:to|give)\s+" + _WHO + r"(?:\s+(?:please|pls|plz|abeg))?[.!]*$", re.I)
_SEND_NAME_AMOUNT = re.compile(
    _ASK + r"(?:send|pay|transfer|trf)\s+(?!me\b|money\b)" + _WHO + r"\s+" + _AMOUNT_WORD
    + r"(?:\s+(?:please|pls|plz|abeg))?[.!]*$", re.I)
#: Longer than anything the two can match: a name is 60 characters at most.
_NAMED_SEND_MAX = 200


def _named_send(text: str):
    """The match when `text` pays someone by name ("send 5k to mum"), else None.

    Only ever run on single-spaced, short text. Several parts of these patterns
    can take the same run of spaces, so "send ada", 100 spaces, "1", 100 spaces and
    an "x" took seconds to refuse and a full-length message hours, with every other
    customer of the process waiting behind it.
    """
    clean = " ".join(text.split())
    if len(clean) > _NAMED_SEND_MAX:
        return None
    return _SEND_TO_NAME.match(clean) or _SEND_NAME_AMOUNT.match(clean)


def _decline_key(pk: int) -> str:
    return f"wa:bene:no:{pk}"


def _offer_to_save(user, msisdn: str, beneficiary_id) -> None:
    """After a settled transfer, offer to keep the recipient.

    Silent when there is nothing to offer: an already-saved recipient, or one the
    customer has declined before. The offer is a question about their address
    book, and asking it again every month is how a helpful prompt turns into
    something people learn to ignore.
    """
    if not beneficiary_id:
        return
    row = user.beneficiaries.filter(pk=beneficiary_id).first()
    # Ask only after the third transfer and only once. Automatic recipient
    # memory remains private unless the customer accepts or reaches 51 transfers.
    if row is None or row.saved or row.transfer_count < 3 or row.save_offer_sent or cache.get(_decline_key(row.pk)):
        return
    row.save_offer_sent = True
    row.save(update_fields=["save_offer_sent"])
    reply_buttons(
        msisdn,
        f"⭐ Save *{row.name.upper()}* so you can pay them by name next time?",
        [(f"bene:save:{row.pk}", "Save"), (f"bene:no:{row.pk}", "Not now")])


def _handle_save_button(user, msisdn: str, low: str) -> bool:
    """A tap on the save offer. True when this message was one.

    Resolved through the customer's OWN related manager, so the row id in the
    button - which travels through WhatsApp and which anybody could simply type
    back into the chat - can only ever name a recipient of theirs. A guessed id
    belonging to somebody else finds nothing and says so.

    Note what this does NOT do: open a pending action. _new_flow would clear the
    customer's actions first, and these buttons stay tappable in the history
    forever, so a tap on last month's offer would delete an in-flight payment's
    only row while it was executing. Saving somebody needs no flow.
    """
    if not low.startswith(("bene:save:", "bene:no:")):
        return False
    decision, _, raw = low.partition(":")[2].partition(":")
    row = user.beneficiaries.filter(pk=raw if raw.isdigit() else 0).first()
    if row is None:
        reply(msisdn, "That recipient is no longer in your list.")
        return True
    if decision == "no":
        cache.set(_decline_key(row.pk), 1, _SAVE_DECLINE_TTL)
        reply(msisdn, "No problem - I won't ask about them again.")
        return True
    row.saved = True
    row.save(update_fields=["saved"])
    _new_flow(user, msisdn, "beneficiary", BENEFICIARY_NAME_STATE, {"id": row.pk})
    reply(msisdn, f"⭐ Saved. What should I call {row.name.upper()}? "
                  "Reply with a short name like \"Mum\", or *skip* to keep the bank's name.")
    return True


def _looks_like_a_name(text: str) -> bool:
    """Whether this reads as what somebody is CALLED, rather than a request.

    Names are short, made of letters, and carry no account number. Instructions
    carry amounts, account numbers and bank names. The two are far enough apart
    that shape decides it, which is what keeps "Elizabeth" a name while
    "2k to. Yahaya 0998787776 polaris" is a payment somebody is waiting for.

    Digits are not banned outright - "Flat 3B" and "Ada 2" are things people
    genuinely call each other - but a run of four or more is an account number,
    a phone number or an amount, and none of those is a name.
    """
    t = " ".join(str(text or "").split())
    if not t or len(t) > 40 or len(t.split()) > 4:
        return False
    if re.search(r"\d{4,}", t):
        return False
    if not re.fullmatch(r"[A-Za-z0-9' .\-]+", t):
        return False
    # At least one real word. "3B" alone, or ". -", names nobody.
    return bool(re.search(r"[A-Za-z]{2,}", t))


def _beneficiary_lines(rows) -> str:
    return "\n".join(
        f"{i}. *{r.display_name}* - {r.bank_name} {r.account_number}"
        for i, r in enumerate(rows, start=1))


def _saved_rows(user):
    return list(user.beneficiaries.filter(saved=True)[:20])


def _do_beneficiaries(user, msisdn: str) -> None:
    """Item 12 - the customer's address book."""
    rows = _saved_rows(user)
    if not rows:
        return reply(msisdn, "⭐ *My saved people*\n\nYou haven't saved anyone yet. "
                             "After your next transfer I'll offer to keep the recipient, "
                             "and then you can pay them by name - \"send 5k to mum\".")
    _new_flow(user, msisdn, "beneficiary", BENEFICIARY_STATE,
              {"ids": [r.pk for r in rows]})
    reply(msisdn, "⭐ *My saved people*\n\n" + _beneficiary_lines(rows) +
                  "\n\nReply with a number to rename or remove someone, "
                  "or just say \"send 5k to " + rows[0].display_name.lower() + "\".")


def _advance_beneficiary(pa: PendingAction, user, msisdn: str, text: str) -> None:
    low = text.strip().lower()
    if pa.state == BENEFICIARY_NAME_STATE:
        row = user.beneficiaries.filter(pk=pa.payload.get("id") or 0).first()
        if row is None:
            _clear_actions(msisdn)
            return reply(msisdn, "That recipient is no longer in your list.")
        if low in ("skip", "no", "none"):
            _clear_actions(msisdn)
            return reply(msisdn, f"Kept as {row.name.upper()}.")
        # A person's name, or something else entirely? This prompt sits in the way
        # of the whole chat, so whatever arrives next is at least as likely to be
        # a new instruction as an answer - "2k to. Yahaya 0998787776 polaris" was
        # accepted as somebody's name, which is nonsense on its face and, worse,
        # ate the payment the customer was asking for.
        #
        # Decided by SHAPE rather than by keyword. _names_another_intent matches
        # substrings, so "Elizabeth" contains "bet" and "Ricardo" contains "card":
        # asking it first would make ordinary names unusable. Asking what a name
        # looks like has neither failure - a name has letters and no account
        # number, and an instruction almost always carries digits.
        if not _looks_like_a_name(text):
            # Optional step: anything that is not a name is the customer moving on
            # ("Recharge 4505... Ikeja electric 500" was refused here). Keep the
            # bank's name and hand the message to the normal router/AI instead of
            # stonewalling with "that doesn't look like a name".
            _clear_actions(msisdn)
            reply(msisdn, f"Kept as {row.name.upper()}.")
            from .router import handle_inbound
            return handle_inbound(msisdn, text)
        nickname, problem = clean_nickname(text)
        if problem:
            return reply(msisdn, f"{problem} Or reply *skip*.")
        if not nickname:
            return _reroute_or_reprompt(pa, msisdn, text,
                                        "What should I call them? Or reply *skip*.")
        if user.beneficiaries.filter(nickname__iexact=nickname).exclude(pk=row.pk).exists():
            return reply(msisdn, f"You already have someone called {nickname}. "
                                 "Try another name, or reply *skip*.")
        row.nickname = nickname
        # Naming somebody is itself an act of keeping them. Without this a
        # recipient named in the chat would stay unsaved, and paying by name only
        # ever reads saved rows - so the customer would have named someone they
        # then could not pay by that name.
        row.saved = True
        row.save(update_fields=["nickname", "saved"])
        _clear_actions(msisdn)
        return reply(msisdn, f"⭐ Saved as *{nickname}*. Next time just say "
                             f"\"send 5k to {nickname.lower()}\".")

    rows = list(user.beneficiaries.filter(pk__in=pa.payload.get("ids") or []))
    order = {pk: i for i, pk in enumerate(pa.payload.get("ids") or [])}
    rows.sort(key=lambda r: order.get(r.pk, 0))

    if pa.state == BENEFICIARY_PICK_STATE:
        row = user.beneficiaries.filter(pk=pa.payload.get("id") or 0).first()
        if row is None:
            _clear_actions(msisdn)
            return reply(msisdn, "That recipient is no longer in your list.")
        if low in ("1", "rename", "name"):
            pa.state = BENEFICIARY_NAME_STATE
            pa.payload = {"id": row.pk}
            pa.save(update_fields=["state", "payload"])
            return reply(msisdn, f"What should I call {row.name.upper()}? "
                                 "Reply with a short name, or *skip*.")
        if low in ("2", "remove", "delete"):
            label = row.display_name
            row.delete()
            _clear_actions(msisdn)
            return reply(msisdn, f"Removed *{label}*.")
        return _reroute_or_reprompt(pa, msisdn, text,
                                    "Reply *1* to rename or *2* to remove.")

    if low.isdigit() and 1 <= int(low) <= len(rows):
        row = rows[int(low) - 1]
        pa.state = BENEFICIARY_PICK_STATE
        pa.payload = {"id": row.pk}
        pa.save(update_fields=["state", "payload"])
        return reply(msisdn, f"*{row.display_name}* - {row.bank_name} {row.account_number}\n\n"
                             "Reply *1* to rename, or *2* to remove.")
    return _reroute_or_reprompt(pa, msisdn, text,
                                "Reply with a number from the list above.")


def _start_transfer_to_saved(user, msisdn: str, text: str) -> bool:
    """"send 5k to mum", "send 3k to queen danjuma" - pay someone by name.

    Returns True when it opened a transfer or asked which of several people was
    meant. A miss returns False on purpose, so the ordinary guided form
    underneath still runs: "send 5k to Ada" has always ended in a transfer form,
    and answering it with "I don't know an Ada" and nothing else would be a dead
    end where there used to be a working payment.

    A saved nickname matched exactly goes first. Otherwise the name is matched,
    word by word and allowing a small misspelling, against every account the
    customer has paid before (`people.matching_recipients`). Only ONE matching
    account opens a transfer; two or more are listed and the customer is asked to
    say which, because the one safe answer about where money goes when a name
    fits two accounts is to stop and ask. Either way the payment still goes
    through the bank's own name check and the PIN on the confirm card, so the
    customer sees exactly who is being paid before it moves.
    """
    m = _named_send(text)
    if not m:
        return False
    # Anything carrying an account number is a paste, not a name.
    if re.search(r"\d{10,}", text):
        return False
    who = " ".join(m.group("who").split())
    amount = parse_amount(m.group("amount"))
    if amount is None:
        return False
    return _pay_named(user, msisdn, amount, who)


#: A transfer to someone the customer has paid before, waiting to hear which of
#: their accounts was meant.
RECIPIENT_STATE = "recipient"
_RECIPIENTS_LISTED = 5


def _pay_named(user, msisdn: str, amount, who: str, bank: str = "") -> bool:
    """Open a transfer to the account `who` names among the people this customer
    has paid; see _start_transfer_to_saved.

    `bank` is the bank when it was given apart from the name (the model returns
    them apart). It used to be dropped here, so "adetayo" + "OPay" was asked about
    as a bare "adetayo". `amount` None means it was not said: it is asked for,
    with the person kept.
    """
    from .people import find_recipients

    who = " ".join(str(who or "").split())[:60]
    if not who or _NOT_A_TRANSFER.search(who):
        return False
    if not bank:
        named = list(user.beneficiaries.filter(saved=True).exclude(nickname="")
                     .filter(nickname__iexact=who)[:2])
        if len(named) == 1:
            return _pay_recipient(user, msisdn, amount, named[0])
    found = find_recipients(user, who, bank)
    if found.own and not found.rows:
        return _ask_own_account(user, msisdn, amount, found.bank)
    if not found.rows:
        return False
    if len(found.rows) == 1 and not found.other_banks:
        return _pay_recipient(user, msisdn, amount, found.rows[0])
    if _blocked_from_spending(user, msisdn):
        return True
    lead = ""
    if found.other_banks:
        lead = (f"You haven't sent to your {found.bank} account from here before. "
                if found.own else f"You haven't paid them at {found.bank} before. ")
    _ask_which_recipient(user, msisdn, amount, found.rows[:_RECIPIENTS_LISTED], lead)
    return True


def _bank_on_file(row):
    """The bank a known account is at, as it is listed now: the one its row names, else
    the one with its code, else the institution its name says. None when none of those
    is exactly one active bank.

    Rows keep the name they were saved with, and a bank may have been renamed or listed
    twice since ("Amucha Microfinance Bank", now Nombank MFB). Read as a customer's
    words instead, the name can mean another bank too: the rail lists FCMB and FCMB
    Microfinance Bank, and the account number then chose."""
    active = Bank.objects.filter(active=True)
    for kept in ({"name__iexact": row.bank_name}, {"bank_code": row.bank_code}):
        found = list(active.filter(**kept)[:2]) if all(kept.values()) else []
        if len(found) == 1:
            return found[0]
    same = [b for b in active if bank_resolver.same_name(b.name, row.bank_name)]
    return same[0] if len(same) == 1 else None


def _pay_recipient(user, msisdn: str, amount, row) -> bool:
    """The transfer to one known account. The bank still names the account holder
    and the customer still confirms with their PIN.

    The confirm card shows the holder's name, so it is the only message sent,
    unless the customer calls them something else: the card says "JOHN DOE", and
    only this line ties that to "mum"."""
    bank = _bank_on_file(row)
    where = bank.name if bank else row.bank_name
    if amount is None:
        return _ask_transfer_amount(
            user, msisdn, row.account_number, where, bank_is_name=True, bank=bank,
            question=f"How much would you like to send to *{row.display_name}* "
                     f"({where})? (e.g. 5000 or 5k)")
    if row.nickname:
        reply(msisdn, f"Paying *{row.display_name}* - {where} {row.account_number}.")
    return _begin_bank_transfer(user, msisdn, amount, row.account_number, where,
                                bank_is_name=True,
                                resolution=bank and bank_resolver.Resolution(bank=bank))


def _ask_own_account(user, msisdn: str, amount, bank: str) -> bool:
    """"send 1k to my opay" from someone who has never paid it: ask for the one
    thing missing, instead of answering with their Zitch account details."""
    if amount is None or not bank:
        return False
    if _blocked_from_spending(user, msisdn):
        return True
    _new_flow(user, msisdn, "transfer", "account",
              {"amount": str(amount), "bank_query": bank, "pin_attempts": 0})
    reply(msisdn, f"You haven't sent to your {bank} account from here before. What is its "
                  "10-digit account number? Next time you can just say \"my "
                  f"{bank.split()[0]}\".")
    return True


def _ask_which_recipient(user, msisdn: str, amount, rows, lead: str = "") -> None:
    """Ask which of several accounts is meant, and remember the question.

    It used to end "Say the full name and the bank" and keep nothing, so "Opay"
    in reply was read as a new message about nothing. The reply is now the answer:
    a tap, a number, the bank, the name or the last digits. Accounts are masked:
    this is a choice between people, not a directory of numbers.
    """
    _new_flow(user, msisdn, "transfer", RECIPIENT_STATE,
              {"amount": None if amount is None else str(amount),
               "ids": [r.pk for r in rows], "pin_attempts": 0})
    what = f"send {_money(Decimal(str(amount)))} to" if amount is not None else "pay"
    reply_list(msisdn, f"{lead}Which account should I {what}?",
               [(str(i), f"{r.bank_name[:13].strip()} ••{r.account_number[-4:]}",
                 r.display_name[:72])
                for i, r in enumerate(rows, 1)], button_label="Accounts")


def _answer_which_recipient(pa: PendingAction, user, msisdn: str, text: str) -> None:
    from .people import narrow_recipients

    if re.search(r"\d{10,}", text) or _named_send(text):
        _clear_actions(msisdn)          # a whole new instruction
        return handle_inbound(msisdn, text)
    ids = pa.payload.get("ids") or []
    known = user.beneficiaries.in_bulk(ids)
    rows = [known[pk] for pk in ids if pk in known]
    left = narrow_recipients(rows, text)
    raw = pa.payload.get("amount")
    amount = Decimal(raw) if raw else None
    # The words the customer gave the payment ("for rent") belong to the message
    # that opened it, so they are carried to the transfer it becomes.
    token = _ai_narration.set(pa.payload.get("narration") or "")
    try:
        if rows and len(rows) < len(ids):
            # Someone on it has been removed since, so a number on the list the
            # customer is looking at may now be somebody else's.
            return _ask_which_recipient(user, msisdn, amount, rows, "That list has changed. ")
        if len(left) == 1:
            _pay_recipient(user, msisdn, amount, left[0])
            return None
        if left and len(left) < len(rows):
            return _ask_which_recipient(user, msisdn, amount, left)
    finally:
        _ai_narration.reset(token)
    return _reroute_or_reprompt(
        pa, msisdn, text, "Tap an account above, or reply with its number or bank "
                          "(e.g. 1 or OPay). Or \"cancel\".")


#: "get queen danjuma account", "what is Ada's account number", "send me Tunde
#: account details". A request for SOMEONE ELSE's account: "my" never matches.
_PERSON_ACCOUNT = re.compile(
    r"^(?:(?:can|could)\s+you\s+)?(?:please\s+)?"
    r"(?:get|show|find|give|send\s+me|check|what(?:'s|\s+is)|whats)\s+(?:me\s+)?"
    r"(?P<who>[a-z][a-z' .\-]{1,40}?)(?:'s|s')?\s+"
    r"(?:account|acct|acc|aza|bank)(?:\s+(?:number|no|details|detail|info))?\s*\??$",
    re.I)
#: "search for queen danjuma", "find Ada", "look up Tunde".
_PERSON_SEARCH = re.compile(
    r"^(?:(?:can|could)\s+you\s+)?(?:please\s+)?"
    r"(?:search|find|look\s*up|lookup)(?:\s+for)?\s+(?P<who>[a-z][a-z' .\-]{1,40}?)"
    r"(?:\s+(?:in|from)\s+my\s+(?:history|transactions|records))?\s*\??$",
    re.I)
_NOT_A_PERSON = frozenset({"my", "mi", "me", "mine", "our", "your", "the", "a", "an", "this", "that",
                           "from", "in", "to", "into", "money", "cash", "funds"})


def person_lookup_intent(user, text: str) -> dict | None:
    """The find_person intent a message asks for, or None.

    An explicit request for someone's account always becomes the lookup, so
    "get queen danjuma account" is answered even when nobody matches. A bare
    "find X" or "search for X" only does when X names someone in the customer's
    records: "find my balance" and "search for data plans" are not about a
    person and must reach what they are about."""
    from .people import matching_recipients, matching_transactions, name_tokens
    from wallet.models import Transaction
    from wallet.services import customer_visible_transactions

    clean = " ".join(str(text or "").split())
    m = _PERSON_ACCOUNT.match(clean)
    explicit = bool(m)
    m = m or _PERSON_SEARCH.match(clean)
    if not m:
        return None
    who = m.group("who").strip(" .'-")
    # "send money to my gtbank account" is a transfer to themselves, not a
    # person called "money gtbank".
    if (any(w in _NOT_A_PERSON for w in who.lower().split()) or not name_tokens(who)
            or _NOT_A_TRANSFER.search(who)):
        return None
    if not explicit:
        qs = customer_visible_transactions(Transaction.objects.filter(user=user))
        if not (matching_recipients(user, who) or matching_transactions(qs, who, limit=1)):
            return None
    return {"name": "find_person", "input": {"name": who}}


def _do_find_person(user, msisdn: str, who: str | None) -> None:
    """Someone the customer has dealt with: the account they paid, and the
    payments either way. Only the customer's own records are read."""
    from .people import matching_recipients, matching_transactions
    from wallet.models import Transaction
    from wallet.services import customer_visible_transactions

    who = " ".join(str(who or "").split())[:40]
    if not who:
        return reply(msisdn, "Who are you looking for? Tell me their name, for example "
                             "*get Ada Okon account*.")
    accounts = matching_recipients(user, who)
    qs = customer_visible_transactions(Transaction.objects.filter(user=user))
    txns = matching_transactions(qs, who, limit=3)
    if not accounts and not txns:
        return reply(msisdn, f"🔍 I couldn't find anyone called *{who}* among the people "
                             "you've paid or received money from.\n\nCheck the spelling, or "
                             "send me their account number and bank.")
    parts = []
    if len(accounts) == 1:
        b = accounts[0]
        parts.append(f"👤 *{b.display_name}*" + (f" ({b.name})" if b.nickname else "")
                     + f"\n🏛️ {b.bank_name}\n🔢 *{b.account_number}*")
        parts.append(f"To pay them, say *send 5k to {b.display_name.title()}*.")
    elif accounts:
        parts.append("👥 More than one account fits that name:\n"
                     + "\n".join(f"• *{b.display_name}* - {b.bank_name} *{b.account_number}*"
                                 for b in accounts[:5]))
    else:
        parts.append(f"You've received money from *{who}*, but I only keep account numbers "
                     "for people you've paid. Ask them for theirs.")
    if txns:
        parts.append("*Recent payments*\n" + "\n".join(_txn_line(t) for t in txns))
        ConversationState.for_msisdn(msisdn).remember_txn(txns[0].reference)
    reply(msisdn, "\n\n".join(parts))


#: A message about airtime, data or a bill is not a bank transfer, whatever
#: numbers it carries. "send 500 airtime to 08031234567 mtn" names a phone and a
#: network; read as a paste it was a transfer to MoMo PSB on the confirm card.
_NOT_A_TRANSFER = re.compile(
    r"\b(?:airtime|recharge|load|top\s?-?\s?up|topup|data|bundle|electric|electricity|"
    r"light|bill|bills|nepa|phcn|disco|power|units|token|meter|prepaid|postpaid|"
    r"ikedc|ekedc|aedc|kedco|phed|phedc|jed|jedc|kaedco|eedc|ibedc|"
    r"dstv|gotv|startimes|cable|smartcard|decoder|betting|bet9ja|sportybet|waec|neco|jamb)\b",
    re.I)
#: Words that make an account number in a message an instruction to pay it.
_TRANSFER_VERB = re.compile(r"\b(?:send|transfer|trf|tranfer|transfar|pay|move|remit)\b", re.I)


def _paste_parts(text: str):
    """(account, amount) read off a one-line transfer, either possibly None.

    Each must be the only one of its kind in the message. Two different account
    or phone numbers ("call me on 08031234567, send 5k to 0123456789 gtb"), or two
    different amounts ("send 2000 to 0123456789 gtb for 2 bags"), are not guessed
    between: the first one used to be taken as the account and the last as the
    amount, which made "2" the amount there. The model reads such a message; failing
    that, the amount is asked for.
    """
    tokens = text.split()
    # 10 digits is a NUBAN; 11 is how the app-first banks address an account -
    # Moniepoint, OPay, PalmPay and Kuda all use the customer's phone number. Only
    # matching 10 meant "12300. Moniepoint 01827364728 cravings" fell through to
    # the guided form, which reads as the assistant ignoring a complete instruction.
    accounts, amounts = [], []
    for t in tokens:
        digits = re.sub(r"\D", "", t)
        if len(digits) in (10, 11):
            if digits not in accounts:
                accounts.append(digits)
            continue
        if len(digits) >= 10:          # longer than any account: neither
            continue
        amount = parse_amount(t)
        if amount is not None and amount not in amounts:
            amounts.append(amount)
    return (accounts[0] if len(accounts) == 1 else None,
            amounts[0] if len(amounts) == 1 else None)


def _own_account_number(user) -> str:
    from wallet.models import Wallet

    wallet = Wallet.objects.filter(user=user).only("account_number").first()
    return "".join(ch for ch in (getattr(wallet, "account_number", "") or "") if ch.isdigit())


def _start_transfer_from_paste(user, msisdn: str, text: str, *, last_resort: bool = False) -> bool:
    """Parse "0123456789 GTBank John Doe 5000" -> jump straight to name-enquiry.

    Read twice. First, before the model, only as a COMPLETE transfer: an account
    number, an amount, and either a bank (named, or the only one the check digit
    allows) or a word like "send". Anything less is the model's to read, because
    it reads what this cannot: "four thousand naira", context, intent.

    Then, with `last_resort`, after everything else has passed: an account number
    with a bank or "send" is a transfer missing its amount, and an account number
    with an amount is a transfer missing its bank, so ask for what is missing.
    "Transfer to access 2000000121 brightway enterprise" used to fall through to the
    model, whose "How much would you like to transfer?" was sent with the whole
    menu under it and remembered nothing - so the "1800" that answered it was read
    as a stray PIN.

    Returns True if handled as a transfer paste, else False."""
    if _NOT_A_TRANSFER.search(text):
        return False
    acct, amount = _paste_parts(text)
    if not acct or acct == _own_account_number(user):
        return False
    res = _bank_resolution(text, acct)
    says_transfer = bool(_TRANSFER_VERB.search(text))
    if not last_resort:
        if amount is None or not (res.bank is not None or res.named or says_transfer):
            return False
        return _begin_bank_transfer(user, msisdn, amount, acct, text, resolution=res)
    if amount is None:
        if not (res.named or says_transfer):
            return False
        return _ask_transfer_amount(user, msisdn, acct, text)
    # A bare "11 digits and an amount" is as likely a phone and an airtime amount.
    if not (res.bank is not None or res.named or says_transfer or len(acct) == 10):
        return False
    return _begin_bank_transfer(user, msisdn, amount, acct, text, resolution=res)


#: Words that can sit beside an amount in a reply to "how much?" without
#: changing it: "1800 naira", "make it 5k pls".
_AMOUNT_FILLER = frozenset((
    "naira", "ngn", "n", "pls", "please", "only", "abeg", "make", "it", "send", "just",
    "sir", "ma", "thanks", "ok", "okay", "is", "the", "amount", "of", "about",
    "try", "instead", "rather", "use", "let", "lets", "s", "do", "am", "be", "no", "change",
    "reduce", "to",
))


def _amount_answer(text: str):
    """The amount in a reply to "how much?", or None. A bare amount, or one amount
    among words that only frame it ("1800 naira", "make it 5k")."""
    amount = parse_amount(text)
    if amount is not None:
        return amount
    words = [w.strip(".,") for w in re.sub(r"[^\w₦.,]+", " ", (text or "").lower()).split()]
    if not words or len(words) > 6:
        return None
    found = [parse_amount(w) for w in words if w not in _AMOUNT_FILLER]
    found = [a for a in found if a is not None]
    others = [w for w in words if w not in _AMOUNT_FILLER and parse_amount(w) is None]
    return found[0] if len(found) == 1 and not others else None


#: What marks an amount under a payment card. A plain number there may be a PIN.
_NAIRA_MARK = re.compile(r"\d[km]\b|₦|\b(?:naira|ngn)\b|\bn\d|\d,\d{3}\b", re.I)
_CHANGES_IT = re.compile(r"\b(?:make|change|reduce|try|use|let|lets|do|just|only|instead|rather)\b", re.I)
_SPELT_AMOUNT = re.compile(r"\b(?:hundred|thousand|million)\b", re.I)


def _changed_amount(text: str):
    """The new amount for the transfer on the open card ("make it 3k", "₦3,000"), or
    None. "send 3k" with nothing else may be for someone else, and is left alone."""
    if not _NAIRA_MARK.search(text or ""):
        return None
    if re.search(r"\bsend\b", text, re.I) and not _CHANGES_IT.search(text):
        return None
    return _amount_answer(text)


def _reopen_transfer(pa: PendingAction, user, msisdn: str, amount: Decimal) -> None:
    """The person on the open card at a new amount, through every check again and to a
    new card. The old one is removed first, under a lock: if its PIN has passed it is
    being paid, and a second payment never starts."""
    p = pa.payload
    if amount == Decimal(str(p.get("amount") or 0)):
        return _resend_pin_card(pa, user, msisdn)
    bank = _bank_on_file(SimpleNamespace(bank_name=p.get("bank_name", ""),
                                         bank_code=p.get("bank_code", "")))
    if bank is None or not p.get("account"):
        return reply(msisdn, _CARD_WAITING)
    if _blocked_from_spending(user, msisdn):
        return None
    with db_transaction.atomic():
        live = PendingAction.objects.select_for_update().filter(pk=pa.pk).first()
        if live is not None and live.state == FLOW_PIN_STATE:
            live.delete()
    if live is None:
        return None                 # over, and already explained
    if live.state != FLOW_PIN_STATE:
        return reply(msisdn, PAYMENT_GOING_THROUGH)
    new = _new_flow(user, msisdn, "transfer", "amount",
                    {"account": p["account"], "bank_slug": bank.code, "pin_attempts": 0,
                     **({"narration": p["narration"]} if p.get("narration") else {})})
    return _advance_transfer(new, user, msisdn, str(amount))


def _low_balance(user, msisdn: str, balance: Decimal, needs: Decimal, acct: str, bank_query: str,
                 *, bank=None, bank_is_name: bool = True, name: str = "", note: str = "") -> None:
    """Too little for this transfer: say so, and keep the person for a lower amount.
    With too little for any transfer to them there is no amount to ask for."""
    from wallet.transfer_fees import transfer_fee

    said = (f"Insufficient balance. You have {_money(balance)}, but this payment needs "
            f"{_money(needs)}. You were not charged.")
    least = MIN_TRANSFER + (transfer_fee(MIN_TRANSFER, bank.bank_code, bank.name) if bank else 0)
    if balance < least:
        return reply(msisdn, f"{said}\n\nReply *6* to add money.")
    where = bank.name if bank else (bank_query if bank_is_name else "")
    who = (f"{name.upper()} ({where})" if name and name != UNNAMED_HOLDER and where
           else f"{where} {acct}".strip())
    _ask_transfer_amount(user, msisdn, acct, bank_query, bank_is_name=bank_is_name, bank=bank,
                         question=f"{said}\n\nEnter a lower amount to send to {who}, or reply "
                                  '"cancel".', note=note)


#: "send 2k to the same person": whoever the last transfer in this chat went to.
_SAME_PERSON = re.compile(
    r"\b(?:the\s+|that\s+)?same\s+(?:person|account|acct|recipient|guy|man|woman)\b", re.I)
_AGAIN = re.compile(r"\b(?:another|again|also|transfer|pay|give|i|want|wan)\b", re.I)


def _start_transfer_to_same(user, msisdn: str, text: str) -> bool:
    """A transfer to the person this chat last paid, within the time "it" still means
    that payment. The confirm card names them."""
    from wallet.models import Transaction

    if not _SAME_PERSON.search(text) or _NOT_A_TRANSFER.search(text):
        return False
    amount = _amount_answer(_AGAIN.sub(" ", _SAME_PERSON.sub(" ", text)))
    ref = ConversationState.for_msisdn(msisdn).referenced_txn()
    if amount is None or not ref:
        return False
    txn = Transaction.objects.filter(user=user, reference=ref, direction=Transaction.OUT,
                                     service__startswith="Transfer to ").first()
    acct, where = ((txn.meta or {}).get(k) or "" for k in ("account", "bank")) if txn else ("", "")
    if not (acct and where):
        return False
    bank = _bank_on_file(SimpleNamespace(bank_name=where, bank_code=""))
    return _begin_bank_transfer(user, msisdn, amount, acct, where, bank_is_name=True,
                                resolution=bank and bank_resolver.Resolution(bank=bank))


def _ask_transfer_amount(user, msisdn: str, acct: str, bank_query: str,
                         *, bank_is_name: bool = False, question: str | None = None,
                         bank=None, note: str = "") -> bool:
    """Open a transfer that knows its account (and maybe its bank), at the amount.

    The bank is resolved again once the amount arrives, from the same words, so
    nothing here has to be right yet - but naming it in the question shows the
    customer what was understood. `bank` is one already known for certain.
    """
    if _blocked_from_spending(user, msisdn):
        return True
    res = _bank_resolution(bank_query, acct, whole_answer=bank_is_name)
    _new_flow(user, msisdn, "transfer", "amount",
              {"account": acct, "bank_query": str(bank_query or "")[:300],
               "bank_is_name": bool(bank_is_name),
               "bank_slug": bank.code if bank else "", "pin_attempts": 0,
               **({"narration": note} if note else {})})
    where = f"{res.bank.name} {acct}" if res.bank is not None else acct
    reply(msisdn, question or f"How much would you like to send to {where}? (e.g. 5000 or 5k)")
    return True


def _begin_bank_transfer(user, msisdn: str, amount: Decimal, acct: str, bank_query: str,
                         *, bank_is_name: bool = False, resolution=None) -> bool:
    """Validate then open a transfer at the bank step - shared by the paste path
    and the LLM. Returns False only when there is no bank at all to send to
    (caller decides).

    `bank_query` is the whole message on the paste path and only a bank's name on
    the others (`bank_is_name`): the model's bank_name, a saved recipient's bank.

    The NUBAN carries its own bank code in the check digit, so a message that
    names no bank is not missing anything - "send 1000 to Mutumin 2217940528" was
    answered with the guided form purely because it had no bank name in it, which
    reads as the assistant ignoring a complete instruction. The checksum resolves
    it, and the name enquiry before the confirm card is the real safety net either
    way. When neither the words nor the checksum settle it, the customer is asked
    which bank, here in the chat, with the amount and account kept.
    """
    if _blocked_from_spending(user, msisdn):
        return True
    if not Bank.objects.filter(active=True).exists():
        return False
    res = resolution or _bank_resolution(bank_query, acct, whole_answer=bank_is_name)
    if amount < MIN_TRANSFER:
        reply(msisdn, f"Minimum transfer is ₦{MIN_TRANSFER:,.0f}.")
        return True
    limit_msg = send_limit_error(user, amount) or daily_limit_error(user, amount, "transfer")
    if limit_msg:
        _limit_reply(msisdn, user, limit_msg)
        return True
    if _insufficient(user, amount):
        from wallet.transfer_fees import transfer_fee

        fee = transfer_fee(amount, res.bank.bank_code, res.bank.name) if res.bank else 0
        _low_balance(user, msisdn, _fresh_wallet_balance(user), amount + fee, acct, bank_query,
                     bank=res.bank, bank_is_name=bank_is_name)
        return True
    pa = _new_flow(user, msisdn, "transfer", "bank",
                   {"amount": str(amount), "account": acct, "pin_attempts": 0})
    _offer_bank(pa, user, msisdn, res)
    return True


# --------------------------------------------------------------------------- #
# VTU + bills (airtime / data / electricity / cable) - reuse run_provider_purchase
# --------------------------------------------------------------------------- #
NETWORK_PROMPT = "Which network?\n" + "\n".join(f"{k}  {v}" for k, v in NETWORK_NAMES.items())
DISCO_PROMPT = "Which disco?\n" + "\n".join(f"{k}  {v}" for k, v in DISCO_NAMES.items())
#: The disco list as designed: "Ikeja Electric" with its abbreviation under it.
_DISCO_SHORT = {"1": "IKEDC", "2": "EKEDC", "3": "AEDC", "4": "KEDCO", "5": "PHED",
                "6": "JED", "7": "KAEDCO", "8": "EEDC", "9": "IBEDC",
                "10": "APLE", "11": "BEDC", "12": "YEDC"}
_DISCO_ROWS = [(k, f"{v} Electric", _DISCO_SHORT.get(k, "")) for k, v in DISCO_NAMES.items()]
CABLE_PROMPT = "Which provider?\n" + "\n".join(f"{k}  {v}" for k, v in CABLE_NAMES.items())

# What customers actually call their disco. DISCO_NAMES holds the short label the
# menu shows ("Ikeja"), but nobody says that: they say IKEDC, or "Ikeja Electric",
# and a bill arrives with the abbreviation on it. Without these, naming your disco
# in the message got you the same "Which disco?" list as saying nothing at all.
#
# Note what is deliberately ABSENT: "nepa" (and "phcn"). Both mean electricity in
# general, not a company - "load my nepa bill" says nothing about which disco, and
# guessing one from it would put the wrong meter in front of a payment.
DISCO_ALIASES = {
    "ikedc": "1", "ikejaelectric": "1", "ikejaelectricity": "1", "ikejadisco": "1",
    "ikejadistribution": "1", "ikejaelectriccompany": "1",
    "ekedc": "2", "ekoelectric": "2", "ekoelectricity": "2", "ekodisco": "2",
    "ekodistribution": "2", "ekoelectricitydistributioncompany": "2",
    "aedc": "3", "abujaelectric": "3", "abujaelectricity": "3", "abujadisco": "3",
    "abujadistribution": "3",
    "kedco": "4", "kanoelectric": "4", "kanoelectricity": "4", "kanodisco": "4",
    "kanodistribution": "4",
    "phed": "5", "phedc": "5", "portharcourtelectric": "5", "portharcourtdisco": "5",
    "portharcourtelectricity": "5", "phdisco": "5", "phelectric": "5",
    "jed": "6", "jedc": "6", "jedplc": "6", "joselectric": "6", "josdisco": "6",
    "joselectricity": "6",
    "kaedco": "7", "kadunaelectric": "7", "kadunadisco": "7", "kadunaelectricity": "7",
    "eedc": "8", "enuguelectric": "8", "enugudisco": "8", "enuguelectricity": "8",
    "ibedc": "9", "ibadanelectric": "9", "ibadandisco": "9", "ibadanelectricity": "9",
    "aple": "10", "abedc": "10", "abaelectric": "10", "abaelectricity": "10",
    "bedc": "11", "beninelectric": "11", "beninelectricity": "11",
    "yedc": "12", "yolaelectric": "12", "yolaelectricity": "12",
}
# The cable equivalents. "gotv"/"dstv" already match CABLE_NAMES exactly; these are
# the spellings and parent-brand names that do not.
CABLE_ALIASES = {
    "go": "1", "gotvnigeria": "1", "multichoicegotv": "1",
    "dstvnigeria": "2", "multichoice": "2", "dstvng": "2",
    "startime": "3", "startimesnigeria": "3", "startimestv": "3",
}


def _alias_id(text, names: dict, aliases: dict) -> str | None:
    """Resolve a biller the customer NAMED to its menu id - the number, the menu
    label, or any of the names the thing is actually known by."""
    direct = _choice_id(str(text or ""), names)
    if direct is not None:
        return direct
    key = re.sub(r"[^a-z0-9]", "", str(text or "").lower())
    return aliases.get(key) if key else None


def _disco_id(text) -> str | None:
    return _alias_id(text, DISCO_NAMES, DISCO_ALIASES)


def _cable_id(text) -> str | None:
    return _alias_id(text, CABLE_NAMES, CABLE_ALIASES)


def _meter_type(text) -> str | None:
    """Prepaid or postpaid, however it arrives: the menu digit, the word typed
    out, or the LLM's `variation` field ("prepaid meter", "POSTPAID")."""
    raw = str(text or "").strip().lower()
    if raw in ("1", "2"):
        return "prepaid" if raw == "1" else "postpaid"
    t = re.sub(r"[^a-z]", "", raw)
    if "postpaid" in t:
        return "postpaid"
    if "prepaid" in t:
        return "prepaid"
    return None


#: The narration the CURRENT message asked for, for the duration of dispatching
#: it. Set once by dispatch_intent and read once by _new_flow.
#:
#: A context variable rather than a parameter because the alternative is
#: threading an optional string through every _begin_*/_start_* entry point and
#: every _new_flow call inside them - eight signatures to carry one word that
#: only the AI path can supply, where each new money flow added later is another
#: chance to forget it. Scoped to one dispatch and cleared in a finally, so it
#: cannot leak into the next message; a ContextVar (not a global) so concurrent
#: requests on the same worker cannot read each other's.
_ai_narration: contextvars.ContextVar[str] = contextvars.ContextVar("ai_narration", default="")

#: The bank the CURRENT message named, for the length of dispatching it.
#:
#: Same mechanism and same reason as the narration above. A customer who says
#: "send 5k to my Kuda account" has already told us the bank; opening the transfer
#: form on the full list of every Nigerian bank asks them again, which is the
#: channel telling them it did not read their message. The AI extracts bank_name
#: whenever it is stated, and _start_transfer used to throw it away - the same
#: discard that lost the narration on this exact path.
_ai_bank: contextvars.ContextVar[str] = contextvars.ContextVar("ai_bank", default="")

#: Action types with money and a receipt behind them - the only ones a narration
#: means anything for. An unlock or a PIN reset has nothing to narrate.
_NARRATABLE = ("transfer", "airtime", "data", "electricity", "cable", "exam")


def _new_flow(user, msisdn: str, action_type: str, state: str, payload: dict | None = None) -> PendingAction:
    _clear_actions(msisdn)
    payload = payload if payload is not None else {"pin_attempts": 0}
    note = _ai_narration.get("")
    if note and action_type in _NARRATABLE and "narration" not in payload:
        # Stamped at birth, before anything arms a confirm: the Flow's send
        # payload is built from this payload, so a narration attached afterwards
        # would be missing from the very screen it exists to appear on.
        payload = {**payload, "narration": note}
    return PendingAction.objects.create(
        user=user, msisdn=msisdn, action_type=action_type, state=state,
        payload=payload, expires_at=_flow_deadline(state, payload),
    )


def _own_phone(user) -> str | None:
    """The linked account phone in the familiar local form VTU inputs show."""
    return normalize_nigerian_mobile(getattr(user, "phone", "") or "")


def _phone_from(text: str, user) -> str | None:
    """Resolve ``me`` or validate a Nigerian mobile destination."""
    if text.strip().lower() in ("me", "self", "mine"):
        return _own_phone(user)
    return normalize_nigerian_mobile(text)


def _insufficient(user, amount: Decimal) -> bool:
    return _fresh_wallet_balance(user) < amount


def _vtu_detail(pa: PendingAction, amount: Decimal) -> str:
    """The amount + who/what this VTU purchase was for, as one parenthetical -
    the same recipient/details the confirm screen showed. Every outcome line
    (pending, failed, or an early refusal) quotes this so a customer reading
    only the LAST message in the thread still knows what was being paid for,
    not just that something was."""
    fields = _flow_fields(pa)
    recip = " · ".join(x for x in (fields.get("recipient", ""), fields.get("details", "")) if x)
    return f"{_money(amount)}{' - ' + recip if recip else ''}"


def _await_vtu_settlement(txn) -> None:
    """Give the bank a few seconds to confirm a purchase before calling it pending.

    The partner bank usually settles airtime/data/bills by callback a second or
    two after accepting them. Announcing "still processing" in that gap showed
    customers a Pending screen for purchases that had in fact succeeded, so poll
    the ledger briefly and only fall through to pending if it is still open.
    Kept short: the WhatsApp Flow endpoint must answer within Meta's timeout.
    """
    import time

    from django.conf import settings as dj_settings
    from wallet.models import Transaction

    grace = float(getattr(dj_settings, "VTU_PENDING_GRACE_SECONDS", 5) or 0)
    from .flows import flow_time_left, settle_wait_slot
    left = flow_time_left()
    if left is not None:
        grace = min(grace, left - 0.5)
    with settle_wait_slot() as may_wait:
        deadline = time.monotonic() + (max(0.0, grace) if may_wait else 0.0)
        while time.monotonic() < deadline:
            time.sleep(0.5)
            txn.refresh_from_db(fields=["transaction_status", "meta", "reference"])
            if txn.transaction_status != Transaction.PENDING:
                return


def _vtu_outcome(pa: PendingAction, user, msisdn: str, amount: Decimal, label: str,
                 txn, result: dict, receipt, *, replay: bool = False) -> Outcome:
    """Render a VAS purchase from the ledger's durable state.

    Provider calls can time out after accepting a purchase, so a duplicate key
    cannot be treated as either success or failure by itself.  This function
    refreshes the row and is used for both the original response and a replay.
    """
    from wallet.models import Transaction

    txn.refresh_from_db(fields=["transaction_status", "meta", "reference"])
    if txn.transaction_status == Transaction.PENDING and not replay:
        _await_vtu_settlement(txn)
    result = {**(result or {}), **_stored_provider_result(txn)}
    _clear_actions(msisdn)
    detail = _vtu_detail(pa, amount)

    from wallet.review_state import transaction_review_map
    if txn.pk in transaction_review_map([txn]):
        from wallet.alerts import mark_awaiting_settlement

        mark_awaiting_settlement(txn)
        line = (f"Your {label} is under review. Do not pay again. "
                f"We will confirm the outcome in this chat. Ref {txn.reference}.")
        reply(msisdn, line)
        return Outcome(line, OUTCOME_PENDING)

    if txn.transaction_status == Transaction.SUCCESS:
        title, rows = receipt(txn, result)
        reply_receipt(msisdn, title, _with_narration(pa, rows), ref=txn.reference,
                      user=user, balance_after=_fresh_wallet_balance(user),
                      after=_vtu_paid_line(pa, result))
        lead = f"{label} was already completed" if replay else f"{label} successful"
        return Outcome(f"{lead} - the receipt is in your chat.", OUTCOME_SUCCESS)

    if txn.transaction_status == Transaction.PENDING:
        # The chat has only announced an intermediate state, so allow the later
        # settlement alert through when the reconciler learns the real outcome.
        from wallet.alerts import mark_awaiting_settlement

        mark_awaiting_settlement(txn)
        line = (f"⏳ Your {label} ({detail}) is still processing - we'll confirm shortly. "
                f"If it doesn't go through, your money will be returned to your Zitch "
                f"account automatically. Ref {txn.reference}.")
        reply(msisdn, line)
        return Outcome(line, OUTCOME_PENDING)

    if txn.transaction_status == Transaction.FAILED:
        # Failed is terminal and settle_or_refund has restored the held amount.
        # Use the persisted failure on a replay, not an invented provider result.
        reason = customer_safe_failure(result, service=pa.action_type, reference=txn.reference)
        line = (f"❌ {label} ({detail}) failed: {reason}. "
                f"You were not charged. Ref {txn.reference}.")
        reply(msisdn, line)
        return Outcome(line, OUTCOME_FAILED)

    line = (f"Your {label} ({detail}) has an unrecognised ledger status. Do not pay "
            f"again; contact support with ref {txn.reference}.")
    reply(msisdn, line)
    return Outcome(line, OUTCOME_PENDING)


def _vtu_paid_line(pa: PendingAction, result: dict) -> str:
    """The success message sent after the receipt, as the approved chat shows it:
    "✅ *Data sent*\n\n1.5GB · 30 days (MTN) to 0803...". A token or exam PIN is
    in it because nothing can be copied out of the receipt picture."""
    p, at = pa.payload or {}, pa.action_type
    net = NETWORK_NAMES.get(p.get("net", ""), "")
    try:
        if at == "airtime":
            what = f"{_money(Decimal(p['amount']))} {net} airtime"
            return f"✅ *Airtime sent*\n\n{what} to {p.get('phone', '')}"
        if at == "data":
            what = f"{_data_label(p)} ({net})"
            return f"✅ *Data sent*\n\n{what} to {p.get('phone', '')} · {_money(Decimal(p['price']))}"
        if at == "electricity":
            disco = f"{DISCO_NAMES.get(p.get('disco', ''), '')} Electric"
            amount = _money(Decimal(p["amount"]))
            token = "" if is_postpaid(p.get("meter_type")) else prepaid_token(result)
            units = str((result or {}).get("units") or "").strip()
            paid = f"✅ *Electricity paid*\n\n{amount} · {disco} · Meter {p.get('meter', '')}"
            if token:
                paid += f"\n\n🔑 *Token:* {token}" + (f"\n{units} kWh" if units else "")
            elif not is_postpaid(p.get("meter_type")):
                paid += "\n\nToken not available yet. Check History or contact support with the reference. Do not pay again."
            return paid
        if at == "cable":
            what = f"{_money(Decimal(p['price']))} · {cable_package(p.get('prov', ''), p.get('plan_name', ''))}"
            return f"✅ *Subscription paid*\n\n{what} · Smartcard {p.get('iuc', '')}"
        if at == "exam":
            from exams.receipts import purchased_pins

            pins = purchased_pins(result)
            if pins:        # one line, unformatted: the chat log hides a "PIN: " row
                return (f"✅ *{p['exam_name']} {p['description']}*\n\n"
                        f"PIN: {', '.join(pins)}")
    except (KeyError, InvalidOperation):
        pass
    return ""


def _catalogue_error(pa, amount):
    """Recheck the reviewed product only for a new purchase, after ledger replay."""
    p = pa.payload
    unavailable = "This product has changed or is unavailable. Nothing was charged. Choose a product again."
    changed = "The bill total changed. Nothing was charged. Start again to review the new total."
    if pa.action_type == "data":
        plan = DataPlan.available(network=p["net"], plan_code=p["plan_code"]).first()
        if (not plan or plan.name != p["plan_name"]
                or plan.validity != p.get("validity", plan.validity)):
            return unavailable
        if plan.price != amount:
            return changed
    elif pa.action_type == "cable":
        plan = CablePlan.available_for_provider(p["prov"]).filter(cable_plan_code=p["plan_code"]).first()
        if not plan or plan.name != p["plan_name"]:
            return unavailable
        fee = bill_charge(CABLE_NAMES[p["prov"]].lower(), {"variation_code": p["plan_code"]})
        if plan.price != Decimal(p["price"]) or plan.price + fee != amount:
            return changed
    elif pa.action_type == "exam":
        product = ExamProduct.objects.filter(code=p["exam_code"], active=True).first()
        qty = int(p["quantity"])
        if (not product or not exam_rules.exam_routable(product)
                or exam_rules._service(product) != p.get("service_id")
                or product.name != p["exam_name"] or product.description != p["description"]
                or not 1 <= qty <= exam_rules._max_quantity(product)
                or (exam_rules._is_jamb(product) and not exam_rules._profile_id(p.get("profile_id")))):
            return unavailable
        if product.price * qty != amount:
            return changed
    return ""


def _run_vtu(pa: PendingAction, user, msisdn: str, amount: Decimal, label: str,
             provider_call, receipt, *, current_total: Decimal | None = None) -> str:
    """Debit -> provider -> settle via the shared run_provider_purchase, then send
    the outcome. On success `receipt(txn, result)` returns ``(title, rows)`` and we
    send a branded, downloadable receipt JPEG. Returns the outcome text (also used
    verbatim on the secure Flow's success screen)."""
    from wallet.models import Transaction

    # Replay the ledger before anything that can have changed since the first
    # run, as _exec_transfer does. A retried job's own completed purchase now
    # counts toward the daily cap and the velocity brake; checking those first
    # called airtime the customer had received a failure.
    prior = Transaction.objects.filter(user=user, idempotency_key=f"wa-{pa.id}").first()
    if prior is not None:
        return _vtu_outcome(
            pa, user, msisdn, amount, label, prior,
            _stored_provider_result(prior), receipt, replay=True)
    line = _catalogue_error(pa, amount)
    if current_total is not None and current_total != amount:
        line = "The bill total changed. Nothing was charged. Start again to review the new total."
    if line:
        _clear_actions(msisdn)
        reply(msisdn, line)
        return Outcome(line, OUTCOME_FAILED)
    detail = _vtu_detail(pa, amount)
    # Enforce the per-txn tier ceiling + large-transfer face step-up here, so EVERY
    # VTU path is gated regardless of entry point (the AI-prefilled fast-paths reach
    # this without the guided flow's own send_limit_error check, which would
    # otherwise let a Tier-3-without-face user skip the >=₦100k face requirement).
    send_msg = send_limit_error(user, amount, biller=True)
    if send_msg:
        _clear_actions(msisdn)
        _limit_reply(msisdn, user, send_msg)
        return Outcome(send_msg, OUTCOME_FAILED)
    bill_limit_msg = daily_limit_error(user, amount, "bill")
    if bill_limit_msg:
        _clear_actions(msisdn)
        _limit_reply(msisdn, user, bill_limit_msg)
        return Outcome(bill_limit_msg, OUTCOME_FAILED)
    if velocity_exceeded(user):  # same fraud brake the app enforces (parity)
        _clear_actions(msisdn)
        msg = "Too many transactions in a short time. Please wait a few minutes and try again."
        reply(msisdn, msg)
        return Outcome(msg, OUTCOME_FAILED)
    try:
        # The note rides the ledger row so the settlement alert can quote it
        # later - by then the pending action is long gone, and the alert is
        # often the only thing the customer reads about a bill they paid.
        purchase_meta = {**pa.payload.get("meta", {}), "channel": "whatsapp"}
        if _narration(pa):
            purchase_meta["narration"] = _narration(pa)
        _, txn, result = run_provider_purchase(
            user, amount, label, purchase_meta, provider_call,
            idempotency_key=f"wa-{pa.id}",
        )
    except InsufficientFunds:
        _clear_actions(msisdn)
        line = f"Insufficient balance for {label} ({detail}) - cancelled."
        reply(msisdn, line)
        return Outcome(line, OUTCOME_FAILED)
    except LimitExceeded as exc:
        _clear_actions(msisdn)
        line = f"{exc} ({label}, {detail})"
        reply(msisdn, line)
        return Outcome(line, OUTCOME_FAILED)
    except DuplicateTransaction:
        prior = Transaction.objects.filter(
            user=user, idempotency_key=f"wa-{pa.id}").first()
        if prior is not None:
            return _vtu_outcome(
                pa, user, msisdn, amount, label, prior,
                _stored_provider_result(prior), receipt, replay=True)
        _clear_actions(msisdn)
        line = (f"That {label} ({detail}) was submitted before, but its status is not "
                "available yet. Do not pay again; contact support so we can confirm it.")
        reply(msisdn, line)
        return Outcome(line, OUTCOME_PENDING)
    # `status` is useful to callers of the lower-level service, but the ledger is
    # authoritative here.  A callback may have changed it between provider return
    # and this line, and `_vtu_outcome` refreshes before saying what happened.
    return _vtu_outcome(pa, user, msisdn, amount, label, txn, result, receipt)


# ---- service sub-menus (tap 1 or 2 - no need to type "airtime"/"data" etc.) ----
# Each entry: (prompt, [(id, label, desc), ...]). The row ids ("1"/"2") are what
# the router receives back from a tap or a typed number, mirroring the network menu.
SERVICE_MENUS = {
    "airtime_data": ("What would you like to buy?",
                     [("1", "Airtime", ""), ("2", "Data", "")]),
    "bill": ("Which bill would you like to pay?",
             [("1", "Electricity", ""), ("2", "Cable TV", "")]),
}


def _start_vtu(user, msisdn: str) -> None:
    """Menu 3 - airtime and data as ONE Flow instead of four chat round-trips.

    The chat ladder asked what to buy, then the network, then the number, then
    the amount, each its own message and each a place to get stuck; the customer
    in the screenshot was four taps in and still had two to go. The Flow asks the
    same four things as four pages of one session and chains into the PIN, so the
    whole purchase is one interaction.

    Same fallback as the transfer form: if the Flow cannot be sent, the guided
    chat sub-menu still works. Failing closed would take airtime away from every
    deploy without Flows configured, and nothing here is secret - the PIN is
    still collected on its own encrypted page either way.
    """
    if _blocked_from_spending(user, msisdn, biller=True):
        return None
    _clear_actions(msisdn)
    if vtu_one_screen_live():
        # Release 3: airtime or data on one page. If it cannot be sent, the
        # four-page ladder below (still published) is tried exactly as before.
        from .release3 import start_vtu_form

        if start_vtu_form(user, msisdn, "airtime"):
            return None
    if flows_live():
        # action_type is provisional: the FIRST page decides airtime vs data and
        # rewrites it, because the executor is chosen by action_type later.
        pa = _new_flow(user, msisdn, "airtime", FLOW_VTU_STATE,
                       {"vtu_step": "kind", "pin_attempts": 0})
        res = send_flow(
            msisdn, sign_flow_token(pa),
            header="Airtime & data",
            body="Pick what you need and we'll take it from there - your PIN stays private.",
            screen=VTU_SCREEN, screen_data={"error": ""},
            cta="Buy",
        )
        if res.get("success"):
            return reply(msisdn, "📱 Tap *Buy* on the secure form above.")
        log.warning("wa_vtu_flow_send_failed pa=%s detail=%r", pa.id, res.get("error_detail", ""))
        _clear_actions(msisdn)
    return _start_service_menu(user, msisdn, "airtime_data")


def _start_service_menu(user, msisdn: str, kind: str) -> None:
    """Open a category sub-menu so the user picks 1 or 2 (or taps the row) instead
    of having to type the word. Stored as a `pick_service` flow so a bare "1"/"2"
    is read as the sub-menu choice, not the main-menu balance/transfer number."""
    body, rows = SERVICE_MENUS[kind]
    _new_flow(user, msisdn, "pick_service", kind)
    reply_list(msisdn, body, rows, button_label="Choose")


def _advance_pick_service(pa: PendingAction, user, msisdn: str, text: str) -> None:
    """Route a sub-menu pick to the matching guided flow. Accepts the number
    (1/2) or the word, so a tap, a typed number and typed text all work. Each
    _start_* clears this pending action (via _new_flow) as it opens its own flow."""
    choice = text.strip().lower()
    if pa.state == "airtime_data":
        if choice in ("1", "airtime"):
            return _start_airtime(user, msisdn)
        if choice in ("2", "data"):
            return _start_data(user, msisdn)
        _, rows = SERVICE_MENUS["airtime_data"]
        return _reroute_or_reprompt(pa, msisdn, text, lambda: reply_list(
            msisdn, "Reply 1 for Airtime or 2 for Data.", rows, button_label="Choose"))
    if choice in ("1", "electricity", "light", "nepa", "power"):
        return _start_electricity(user, msisdn)
    if choice in ("2", "cable", "tv", "dstv", "gotv", "startimes"):
        return _start_cable(user, msisdn)
    _, rows = SERVICE_MENUS["bill"]
    return _reroute_or_reprompt(pa, msisdn, text, lambda: reply_list(
        msisdn, "Reply 1 for Electricity or 2 for Cable TV.", rows, button_label="Choose"))


#: A network named in a reply to an airtime/data question is still about this
#: purchase, though "mtn" and "glo" also start one from scratch.
_NETWORK_WORD_RE = re.compile(r"\b(?:mtn|glo|airtel|9mobile|etisalat)\b")


def _vtu_reprompt(pa: PendingAction, msisdn: str, text: str, prompt) -> None:
    """An airtime/data step that didn't get its answer. A different request
    ("send 5000 to 0123456789 gtb") starts that request, as the transfer steps
    do; a reply naming a network is asked again."""
    if _NETWORK_WORD_RE.search((text or "").lower()):
        return prompt() if callable(prompt) else reply(msisdn, prompt)
    return _reroute_or_reprompt(pa, msisdn, text, prompt)


def _choice_id(text: str, names: dict) -> str | None:
    """Resolve a menu reply to its id: the number itself ("1") or the option's
    name typed out ("MTN", "gotv", "Port Harcourt"). A tapped list row sends the
    id, but over the text fallback users type the name they can see - both must
    work (case/space-insensitive)."""
    t = text.strip()
    if t in names:
        return t
    tl = re.sub(r"\s", "", t.lower())
    for k, v in names.items():
        if tl and re.sub(r"\s", "", v.lower()) == tl:
            return k
    return None


# ---- airtime ----
def _start_airtime(user, msisdn: str) -> None:
    if _blocked_from_spending(user, msisdn, biller=True):
        return None
    phone = _own_phone(user)
    payload = {"pin_attempts": 0, **({"phone": phone} if phone else {})}
    _new_flow(user, msisdn, "airtime", "network", payload)
    _ask_network(msisdn)


def _advance_airtime(pa: PendingAction, user, msisdn: str, text: str) -> None:
    st = pa.state
    if st == "network":
        net = _choice_id(text, NETWORK_NAMES)
        if net is None:
            return _vtu_reprompt(pa, msisdn, text, lambda: _ask_network(msisdn))
        pa.payload["net"] = net
        # The number may already be known (the AI path collects it first when the
        # message named a person). Asking for it again reads as not listening.
        if pa.payload.get("phone"):
            _touch(pa, state="amount", payload=pa.payload)
            known = pa.payload.get("amount")
            if known:
                return _advance_airtime(pa, user, msisdn, known)
            return reply(msisdn, "How much airtime? Type the amount (e.g. 200). Minimum ₦50.")
        _touch(pa, state="phone", payload=pa.payload)
        return reply(msisdn, "What phone number? Reply \"me\" to use your own.")
    if st == "phone":
        phone = _phone_from(text, user)
        if not phone:
            return _vtu_reprompt(pa, msisdn, text, "Enter a valid phone number (or \"me\").")
        pa.payload["phone"] = phone
        # A number reached this rung from "recharge tobi 2k" - the amount was in
        # the message and the prefix names the network, so asking for either
        # again is asking twice for something already said.
        pa.payload.setdefault("net", _network_from_prefix(phone) or "")
        _touch(pa, state="amount", payload=pa.payload)
        known = pa.payload.get("amount")
        if known and pa.payload.get("net"):
            return _advance_airtime(pa, user, msisdn, known)
        if not pa.payload.get("net"):
            _touch(pa, state="network", payload=pa.payload)
            return _ask_network(msisdn)
        return reply(msisdn, "How much airtime? Type the amount (e.g. 200). Minimum ₦50.")
    if st == "amount":
        amount = parse_amount(text)
        if amount is None or amount < MIN_AIRTIME:
            return reply(msisdn, f"Enter a valid amount, at least ₦{MIN_AIRTIME:,.0f}.")
        if _insufficient(user, amount):
            return reply(msisdn, f"Insufficient balance ({_money(_fresh_wallet_balance(user))}).")
        # "bill", not "transfer" - airtime accrues against the bill cap, and
        # checking the wrong bucket both refused purchases the app allows and
        # let through ones it blocks (caught only later, after the OTP).
        limit_msg = send_limit_error(user, amount, biller=True) or daily_limit_error(user, amount, "bill")
        if limit_msg:
            _clear_actions(msisdn)
            return _limit_reply(msisdn, user, limit_msg)
        net = NETWORK_NAMES[pa.payload["net"]]
        pa.payload["amount"] = str(amount)
        pa.payload["meta"] = {"phone": pa.payload["phone"], "network": pa.payload["net"]}
        if not _arm_confirm(pa, user):
            return
        return _send_confirm(
            pa, msisdn,
            f"📱 *Confirm airtime*\n{_money(amount)} {net} -> {pa.payload['phone']}",
            logo=provider_logo(net))
    if st == "pin":
        if not _flow_pin_ok(pa, user, msisdn, text):
            return
        return _exec_airtime(pa, user, msisdn)
    _clear_actions(msisdn)
    return send_menu(msisdn)


def _exec_airtime(pa: PendingAction, user, msisdn: str) -> str:
    amount = Decimal(pa.payload["amount"])
    net = NETWORK_NAMES[pa.payload["net"]]
    phone = normalize_nigerian_mobile(pa.payload.get("phone"))
    if not phone:
        _clear_actions(msisdn)
        line = "That airtime destination is invalid, so the purchase was cancelled. No money was taken."
        reply(msisdn, line)
        return Outcome(line, OUTCOME_FAILED)
    pa.payload["phone"] = phone
    pa.payload.setdefault("meta", {})["phone"] = phone
    return _run_vtu(
        pa, user, msisdn, amount, f"Airtime - {net}",
        lambda ref: vtu_purchase(f"{net.lower()}-airtime",
                                 {"amount": str(amount), "phone": phone}, reference=ref),
        lambda txn, res: ("Airtime receipt", [
            ("Network", net), ("Phone", phone), ("Amount", _money(amount)),
            ("Reference", txn.reference), ("Date", timezone.localtime().strftime("%d %b %Y, %H:%M"))]),
    )


# ---- data ----
def _data_is_off(msisdn: str) -> bool:
    """Say so, before any question, when no network has a plan we can sell.

    The plans can all be off at once (none mapped to the bank's packages, or the
    provider paused). Asking for a network and a number first only led to "no
    plans" at the end, once per network the customer tried."""
    if DataPlan.available().exists():
        return False
    log.warning("wa_data_not_on_sale")
    _clear_actions(msisdn)
    reply(msisdn, "Data bundles aren't available right now. Please try again later.\n\n"
                  "You can still buy airtime: reply *airtime*.")
    return True


def _start_data(user, msisdn: str, phone=None, network=None) -> None:
    """Start data purchase with every safe detail already available.

    "Data for me" means the linked Zitch line, so asking for that number again is
    redundant. The number's Nigerian prefix can also preselect a network; number
    portability makes that a hint, not an authority, so an explicitly stated
    network always wins and the final confirmation still shows both values.
    Unknown prefixes continue to the network picker.
    """
    if _blocked_from_spending(user, msisdn, biller=True):
        return None
    if _data_is_off(msisdn):
        return None
    own_or_given = _phone_from(str(phone), user) if phone else _own_phone(user)
    payload = {"pin_attempts": 0, **({"phone": own_or_given} if own_or_given else {})}
    pa = _new_flow(user, msisdn, "data", "network", payload)
    net = _network_id(network) or _network_from_prefix(own_or_given)
    if net:
        # Reuse the normal network step so catalogue lookup, plan choices and all
        # later balance/limit/PIN checks stay on the exact same path.
        return _advance_data(pa, user, msisdn, net)
    return _ask_network(msisdn)


def _plan_line(plan) -> str:
    """The line under a plan's size: "N1,000.00 · plus 1GB YT Night"."""
    return _money(plan.price) + (f" · {plan.extras}" if plan.extras else "")


def _offer_plans(pa: PendingAction, msisdn: str, plans: list, ask: str) -> None:
    """A tap-to-pick list ("☰ Choose a plan"), as designed; the row ids are the
    numbers the typed path accepts, and "the 3GB one" still works."""
    pa.payload["plan_choices"] = [p.plan_code for p in plans]
    _touch(pa, state="plan", payload=pa.payload)
    rows = [(str(i + 1), f"{p.size} · {p.validity}"[:24], _plan_line(p)[:72])
            for i, p in enumerate(plans)]
    phone = pa.payload.get("phone") or ""
    head = f"{NETWORK_NAMES.get(pa.payload['net'], '')}{' · ' + phone if phone else ''}\n{ask}"
    return reply_list(msisdn, head, rows, button_label="Choose a plan")


def _plans_of_size(text: str, plans) -> list:
    """The plans whose main allowance is the size typed ("3GB", "3gb for 7 days")."""
    wanted, lasting = data_bundles.sizes(text)[:1], data_bundles.days(text)
    found = [p for p in plans if data_bundles.sizes(p.name)[:1] == wanted]
    return [p for p in found if data_bundles.days(p.validity) & lasting] or found


def _advance_data(pa: PendingAction, user, msisdn: str, text: str) -> None:
    st = pa.state
    if st == "network":
        net = _choice_id(text, NETWORK_NAMES)
        if net is None:
            return _vtu_reprompt(pa, msisdn, text, lambda: _ask_network(msisdn))
        everything = list(DataPlan.available(network=net))
        plans = data_bundles.short_list(everything, 8)
        if not plans:
            _clear_actions(msisdn)
            return reply(msisdn, "No data plans available for that network right now.")
        pa.payload["net"] = net
        ask = "Which plan?"
        if len(everything) > len(plans):
            ask += " For more, type a size, for example *3GB*."
        return _offer_plans(pa, msisdn, plans, ask)
    if st == "plan":
        if data_bundles.sizes(text):
            # The list shows a few of the network's plans; a typed size finds the rest.
            found = _plans_of_size(text, DataPlan.available(network=pa.payload["net"]))
            plan = _pick_described(text, found)
            if plan is None and found:
                return _offer_plans(pa, msisdn, data_bundles.short_list(found, 8), "Which of these?")
        else:
            plan = _pick(text, pa.payload.get("plan_choices", []), lambda c: DataPlan.available(network=pa.payload["net"], plan_code=c).first())
        if plan is None:
            return _reroute_or_reprompt(pa, msisdn, text,
                                       "Reply with a plan number from the list, or \"cancel\".")
        pa.payload.update({"plan_code": plan.plan_code, "price": str(plan.price), "plan_name": plan.name,
                           "validity": plan.validity})
        _touch(pa, state="phone", payload=pa.payload)
        if pa.payload.get("phone"):
            return _advance_data(pa, user, msisdn, pa.payload["phone"])
        return reply(msisdn, "What phone number? Reply \"me\" to use your own.")
    if st == "phone":
        phone = _phone_from(text, user)
        if not phone:
            return _vtu_reprompt(pa, msisdn, text, "Enter a valid phone number (or \"me\").")
        price = Decimal(pa.payload["price"])
        if _insufficient(user, price):
            _clear_actions(msisdn)
            return reply(msisdn, f"Insufficient balance ({_money(_fresh_wallet_balance(user))}).")
        limit_msg = send_limit_error(user, price, biller=True) or daily_limit_error(user, price, "bill")
        if limit_msg:
            _clear_actions(msisdn)
            return _limit_reply(msisdn, user, limit_msg)
        net = NETWORK_NAMES[pa.payload["net"]]
        pa.payload["phone"] = phone
        pa.payload["meta"] = {"phone": phone, "network": pa.payload["net"], "plan_code": pa.payload["plan_code"]}
        if not _arm_confirm(pa, user):
            return
        return _send_confirm(
            pa, msisdn,
            f"🌐 *Confirm data*\n{_data_label(pa.payload)} ({net}) -> {phone}\n{_money(price)}",
            logo=provider_logo(net))
    if st == "pin":
        if not _flow_pin_ok(pa, user, msisdn, text):
            return
        return _exec_data(pa, user, msisdn)
    _clear_actions(msisdn)
    return send_menu(msisdn)


def _exec_data(pa: PendingAction, user, msisdn: str) -> str:
    net = NETWORK_NAMES[pa.payload["net"]]
    phone = normalize_nigerian_mobile(pa.payload.get("phone"))
    if not phone:
        _clear_actions(msisdn)
        line = "That data destination is invalid, so the purchase was cancelled. No money was taken."
        reply(msisdn, line)
        return Outcome(line, OUTCOME_FAILED)
    pa.payload["phone"] = phone
    pa.payload.setdefault("meta", {})["phone"] = phone
    plan_code, price = pa.payload["plan_code"], Decimal(pa.payload["price"])
    return _run_vtu(
        pa, user, msisdn, price, f"Data - {net} {pa.payload['plan_name']}",
        lambda ref: vtu_purchase(f"{net.lower()}-data",
                                 {"billersCode": phone, "variation_code": plan_code, "phone": phone}, reference=ref),
        lambda txn, res: ("Data receipt", [
            ("Network", net), ("Plan", _data_label(pa.payload)), ("Phone", phone),
            ("Amount", _money(price)), ("Reference", txn.reference),
            ("Date", timezone.localtime().strftime("%d %b %Y, %H:%M"))]),
    )


# ---- electricity ----
def _start_electricity(user, msisdn: str) -> None:
    if _blocked_from_spending(user, msisdn, biller=True):
        return None
    pa = _new_flow(user, msisdn, "electricity", "disco")
    _electricity_next(pa, user, msisdn)


def _begin_electricity(user, msisdn: str, biller, customer_id, variation, amount) -> None:
    """Start an electricity payment from details the customer already gave.

    "Load my nepa bill. 2000010657 5,000 to IKEDC" names the disco, the meter and
    the amount in one line. Discarding all three and opening with "Which disco?"
    is the channel telling someone it did not read their message - so whatever
    arrives is put in the flow's payload up front and the flow asks only for what
    is genuinely still missing.

    Nothing is trusted for being pre-filled: the meter is verified with the
    provider exactly as a typed one is, the amount goes through the same minimum,
    balance and limit checks, and the payment still ends at the same confirm +
    PIN. Pre-filling changes which QUESTIONS get asked, never which CHECKS run.
    """
    if _blocked_from_spending(user, msisdn, biller=True):
        return None
    payload = {"pin_attempts": 0}
    disco = _disco_id(biller)
    if disco:
        payload["disco"] = disco
    mt = _meter_type(variation)
    if mt:
        payload["meter_type"] = mt
    meter = re.sub(r"\D", "", str(customer_id or ""))
    if len(meter) >= 6:
        payload["meter"] = meter
    amt = parse_amount(str(amount)) if amount is not None else None
    if amt is not None and amt >= MIN_ELECTRICITY:
        payload["amount"] = str(amt)
    pa = _new_flow(user, msisdn, "electricity", "disco", payload)
    _electricity_next(pa, user, msisdn)


def _electricity_next(pa: PendingAction, user, msisdn: str) -> None:
    """Ask for the first detail still missing - or, when nothing is, confirm.

    The order of the questions is unchanged; what changed is that each one is now
    conditional on not already knowing the answer. A customer who types every
    answer walks the same path they always did.
    """
    p = pa.payload
    if not p.get("disco"):
        _touch(pa, state="disco", payload=p)
        # A tap-to-pick list, as designed ("☰ Choose disco"); the row ids are the
        # numbers the typed path already accepts.
        return reply_list(msisdn, "Which disco?", _DISCO_ROWS, button_label="Choose disco")
    if not p.get("meter_type"):
        _touch(pa, state="meter_type", payload=p)
        question = f"{DISCO_NAMES.get(p['disco'], '')} Electric: Prepaid or postpaid?"
        kinds = [("1", "Prepaid"), ("2", "Postpaid")]
        return reply_buttons(
            msisdn, question, kinds, tag=_list_tag(msisdn, question, kinds),
            fallback="Prepaid or postpaid? Reply 1 Prepaid or 2 Postpaid.")
    if not p.get("meter"):
        _touch(pa, state="meter", payload=p)
        return reply(msisdn, "Enter the meter number.")

    note = ""
    if not p.get("meter_verified"):
        verified = electricity_verify_meter(p)
        if not verified:
            _touch(pa, state="meter", payload=p)
            # Plain re-prompt: this branch runs from _electricity_next, which has no
            # customer message in scope - the meter came from an earlier turn, so
            # there is nothing here that could be a new instruction.
            if verified is None:
                return reply(msisdn, METER_CHECK_DOWN + " Send the meter number again in a few "
                                                        "minutes, or \"cancel\".")
            return reply(msisdn, "Couldn't validate that meter. Check the number and try "
                                 "again, or \"cancel\".")
        # The owner's name and address, each on its own line, before any money
        # moves - how a mistyped meter number is caught.
        lines = ["Meter verified", p.get("customer", ""),
                 p.get("customer_address") or "Address not provided by the disco"]
        note = "\n".join(x for x in lines if x) + "\n\n"

    if not p.get("amount"):
        _touch(pa, state="amount", payload=p)
        return reply(msisdn, note + "How much do you want to buy? (e.g. 5000)")
    return _electricity_confirm(pa, user, msisdn, note)


#: Said when the provider could not be asked at all: an outage, not a wrong
#: number. "Check the number" sent customers hunting for a typo that wasn't there.
METER_CHECK_DOWN = "Meter checks are unavailable right now. Nothing was charged."
SMARTCARD_CHECK_DOWN = "Smartcard checks are unavailable right now. Nothing was charged."


def electricity_verify_meter(p: dict) -> bool | None:
    """Verify the payload's meter with the provider; the ONE check both the chat
    ladder and the secure bill form (release2) run, so they cannot disagree on
    what a valid meter is. On success the provider's name and address are stored
    on the payload; on failure the meter is dropped.

    True when verified, False when the provider refused the number, and None
    when the provider could not be reached - so the caller can say the service
    is down instead of blaming the number."""
    disco = DISCO_NAMES[p["disco"]].lower()
    res = vtu_verify_customer(f"{disco}-electric", p["meter"], p["meter_type"])
    if not res.get("success"):
        # Drop the number that failed. Keeping it would re-verify the same bad
        # meter on the next message and never let the customer past it.
        p.pop("meter", None)
        return None if res.get("unreachable") else False
    p.update({"customer": res.get("customer_name", ""),
              "customer_address": res.get("customer_address", ""),
              "meter_verified": True})
    return True


def electricity_check_amount(pa: PendingAction, user) -> tuple[str, bool]:
    """Every money check on an electricity amount, shared by the chat ladder and
    the secure bill form: ("", False) when payable (and the payload's amount and
    ledger meta are set), else (why, is_limit). A limit ends the flow; the other
    refusals drop the amount so the customer can name another."""
    p = pa.payload
    amount = parse_amount(p.get("amount", ""))
    if amount is None or amount < MIN_ELECTRICITY:
        p.pop("amount", None)
        return f"Enter a valid amount, at least ₦{MIN_ELECTRICITY:,.0f}.", False
    # The bank's charge rides on top of the bill and leaves the same account, so
    # every check below is on the total the customer will actually be debited.
    charge = bill_charge(f"{DISCO_NAMES[p['disco']].lower()}-electric",
                         {"variation_code": p.get("meter_type"), "amount": str(amount)})
    total = amount + charge
    if _insufficient(user, total):
        # Asked-for amounts stay recoverable: drop it and let them name another
        # rather than end the flow they are halfway through.
        p.pop("amount", None)
        return f"Insufficient balance ({_money(_fresh_wallet_balance(user))}).", False
    limit_msg = send_limit_error(user, total, biller=True) or daily_limit_error(user, total, "bill")
    if limit_msg:
        return limit_msg, True
    p["amount"] = str(amount)
    p["charge"] = str(charge)
    p["meta"] = {"meter": p["meter"], "disco": p["disco"], "meter_type": p["meter_type"],
                 "customer_name": p.get("customer", ""),
                 "customer": p.get("customer", ""),
                 "customer_address": p.get("customer_address", ""),
                 "address": p.get("customer_address", "")}
    return "", False


def _electricity_confirm(pa: PendingAction, user, msisdn: str, note: str = "") -> None:
    """The amount is known: run every money check, then arm the confirm."""
    p = pa.payload
    problem, is_limit = electricity_check_amount(pa, user)
    if problem and is_limit:
        _clear_actions(msisdn)
        return _limit_reply(msisdn, user, problem)
    if problem:
        _touch(pa, state="amount", payload=p)
        return reply(msisdn, problem)
    amount = Decimal(p["amount"])
    disco_name = DISCO_NAMES[p["disco"]]
    if not _arm_confirm(pa, user):
        return
    cust = p.get("customer") or "-"
    address = p.get("customer_address") or "Not provided by electricity provider"
    return _send_confirm(
        pa, msisdn,
        note +
        f"💡 *Confirm electricity*\n{disco_name} ({p['meter_type']}) • "
        f"Meter {p['meter']}\nCustomer: {cust}\nAddress: {address}\n{_money(amount)}")


def _advance_electricity(pa: PendingAction, user, msisdn: str, text: str) -> None:
    st = pa.state
    if st == "disco":
        # Named, not just numbered: "IKEDC" at this prompt now works too.
        d = _disco_id(text)
        if d is None:
            return reply(msisdn, "Reply with the disco number.\n" + DISCO_PROMPT)
        pa.payload["disco"] = d
        return _electricity_next(pa, user, msisdn)
    if st == "meter_type":
        mt = _meter_type(text)
        if not mt:
            return reply(msisdn, "Reply 1 Prepaid or 2 Postpaid.")
        pa.payload["meter_type"] = mt
        return _electricity_next(pa, user, msisdn)
    if st == "meter":
        meter = re.sub(r"\s", "", text)
        if len(meter) < 6:
            return reply(msisdn, "Enter a valid meter number.")
        pa.payload.update({"meter": meter, "meter_verified": False})
        return _electricity_next(pa, user, msisdn)
    if st == "amount":
        amount = parse_amount(text)
        if amount is None or amount < MIN_ELECTRICITY:
            return reply(msisdn, f"Enter a valid amount, at least ₦{MIN_ELECTRICITY:,.0f}.")
        pa.payload["amount"] = str(amount)
        return _electricity_confirm(pa, user, msisdn)
    if st == "pin":
        if not _flow_pin_ok(pa, user, msisdn, text):
            return
        return _exec_electricity(pa, user, msisdn)
    _clear_actions(msisdn)
    return send_menu(msisdn)


#: What the receipt prints in place of a name when the biller returned none. It is
#: a phrase for a human to read, never a name to file a bill under.
_UNNAMED_HOLDER = {"verified customer", "not provided by electricity provider"}


def _bill_contact(user, msisdn: str, holder: str = "") -> dict:
    """Customer contact details the partner bank's PayBill expects with every bill.

    ``holder`` is the name the biller gave when the meter or smartcard was
    verified — the person the bill belongs to, who is often not the person
    paying it (a landlord's meter, a parent's, a shop's). That is the name the
    biller files the payment against, so it is the name we send. The payer still
    supplies the email and phone, because those are how WE reach them about it.
    Without a verified holder the payer is named, as before.
    """
    payer = " ".join(filter(None, [getattr(user, "first_name", ""), getattr(user, "last_name", "")])).strip()
    named = str(holder or "").strip()
    if named.lower() in _UNNAMED_HOLDER:
        named = ""
    return {"email": (getattr(user, "email", "") or "").strip(), "phone": msisdn,
            "name": named or payer}


def _bill_total(pa: PendingAction, amount: Decimal) -> Decimal:
    """The bill plus the bank's charge recorded when it was confirmed."""
    return amount + Decimal(str(pa.payload.get("charge") or 0))


def _fee_rows(pa: PendingAction, amount: Decimal) -> list:
    charge = Decimal(str(pa.payload.get("charge") or 0))
    if charge <= 0:
        return [("Amount", _money(amount))]
    return [("Amount", _money(amount)), ("Bank fee", _money(charge)),
            ("Total", _money(amount + charge))]


def _exec_electricity(pa: PendingAction, user, msisdn: str) -> str:
    amount = Decimal(pa.payload["amount"])
    disco = DISCO_NAMES[pa.payload["disco"]].lower()
    disco_name = DISCO_NAMES[pa.payload["disco"]]
    meter, mt = pa.payload["meter"], pa.payload["meter_type"]
    service_id = f"{disco}-electric"
    bill = {"billersCode": meter, "variation_code": mt, "amount": str(amount)}

    def _receipt_rows(txn, res):
        token = "" if is_postpaid(mt) else prepaid_token(res)
        rows = [("Disco", disco_name), ("Meter", f"{meter} ({mt})"),
                ("Customer", pa.payload.get("customer") or "Verified customer"),
                ("Address", pa.payload.get("customer_address")
                            or "Not provided by electricity provider"),
                *_fee_rows(pa, amount)]
        if token:
            rows.append(("Token", token))
        rows += [("Reference", txn.reference), ("Date", timezone.localtime().strftime("%d %b %Y, %H:%M"))]
        return ("Electricity receipt", rows)

    return _run_vtu(
        pa, user, msisdn, _bill_total(pa, amount), f"Electricity - {disco_name}",
        lambda ref: vtu_purchase(service_id, {**bill, **_bill_contact(
            user, msisdn, holder=pa.payload.get("customer"))}, reference=ref),
        _receipt_rows,
        current_total=amount + bill_charge(service_id, bill),
    )


# ---- cable ----
def _start_cable(user, msisdn: str) -> None:
    if _blocked_from_spending(user, msisdn, biller=True):
        return None
    _new_flow(user, msisdn, "cable", "provider")
    reply(msisdn, CABLE_PROMPT)


def _begin_cable(user, msisdn: str, biller, customer_id) -> None:
    """Cable's half of the same courtesy: a named provider skips the provider
    list, and a smartcard number given up front is not asked for again. The
    package still has to be chosen - it carries the price - and the card is still
    verified with the provider before anything is confirmed."""
    if _blocked_from_spending(user, msisdn, biller=True):
        return None
    payload = {"pin_attempts": 0}
    card = re.sub(r"\D", "", str(customer_id or ""))
    if len(card) >= 6:
        payload["iuc_given"] = card
    prov = _cable_id(biller)
    pa = _new_flow(user, msisdn, "cable", "provider", payload)
    if not prov:
        return reply(msisdn, CABLE_PROMPT)
    return _cable_packages(pa, user, msisdn, prov)


def _cable_packages(pa: PendingAction, user, msisdn: str, prov: str) -> None:
    """Show the chosen provider's packages (the step every cable payment reaches,
    whether the provider was tapped from the list or named in the message)."""
    plans = list(CablePlan.available_for_provider(prov)[:8])
    if not plans:
        _clear_actions(msisdn)
        return reply(msisdn, "No packages available for that provider right now.")
    pa.payload["prov"] = prov
    pa.payload["plan_choices"] = [pl.cable_plan_code for pl in plans]
    _touch(pa, state="plan", payload=pa.payload)
    lines = "\n".join(f"{i+1}  {pl.name} • {_money(pl.price)}" for i, pl in enumerate(plans))
    return reply(msisdn, "Choose a package:\n" + lines)


def _advance_cable(pa: PendingAction, user, msisdn: str, text: str) -> None:
    st = pa.state
    if st == "provider":
        p = _cable_id(text)
        if p is None:
            return reply(msisdn, "Reply with the provider number.\n" + CABLE_PROMPT)
        return _cable_packages(pa, user, msisdn, p)
    if st == "plan":
        available = CablePlan.available_for_provider(pa.payload["prov"])
        plan = _pick(text, pa.payload.get("plan_choices", []),
                     lambda c: available.filter(cable_plan_code=c).first())
        if plan is None:
            return _reroute_or_reprompt(pa, msisdn, text,
                                       "Reply with a package number from the list, or \"cancel\".")
        pa.payload.update({"plan_code": plan.cable_plan_code, "price": str(plan.price), "plan_name": plan.name})
        _touch(pa, state="iuc", payload=pa.payload)
        given = pa.payload.get("iuc_given")
        if given:
            # Already told us the card - verify it now instead of asking again.
            return _advance_cable(pa, user, msisdn, given)
        return reply(msisdn, "Enter your smartcard / IUC number.")
    if st == "iuc":
        iuc = re.sub(r"\s", "", text)
        if len(iuc) < 6:
            return reply(msisdn, "Enter a valid smartcard / IUC number.")
        # A card that fails verification must not be re-tried from the payload on
        # the customer's next message.
        pa.payload.pop("iuc_given", None)
        prov = CABLE_NAMES[pa.payload["prov"]].lower()
        res = vtu_verify_customer(prov, iuc, pa.payload["plan_code"])
        if not res.get("success"):
            if res.get("unreachable"):
                return reply(msisdn, SMARTCARD_CHECK_DOWN + " Send the card number again in a "
                                                            "few minutes, or \"cancel\".")
            return _reroute_or_reprompt(pa, msisdn, text,
                                       "Couldn't validate that smartcard. Check the number and try again, or \"cancel\".")
        price = Decimal(pa.payload["price"])
        charge = bill_charge(prov, {"variation_code": pa.payload["plan_code"]})
        pa.payload["charge"] = str(charge)
        if _insufficient(user, price + charge):
            _clear_actions(msisdn)
            return reply(msisdn, f"Insufficient balance ({_money(_fresh_wallet_balance(user))}).")
        limit_msg = (send_limit_error(user, price + charge, biller=True)
                     or daily_limit_error(user, price + charge, "bill"))
        if limit_msg:
            _clear_actions(msisdn)
            return _limit_reply(msisdn, user, limit_msg)
        prov_name = CABLE_NAMES[pa.payload["prov"]]
        cust = res.get("customer_name", "")
        pa.payload.update({"iuc": iuc, "customer": cust})
        pa.payload["meta"] = {"iuc": iuc, "provider": pa.payload["prov"], "plan_code": pa.payload["plan_code"]}
        if not _arm_confirm(pa, user):
            return
        cust = cust or "-"
        return _send_confirm(
            pa, msisdn,
            f"📺 *Confirm cable*\n{cable_package(pa.payload['prov'], pa.payload['plan_name'])}\n"
            f"Card {iuc} • {cust} • {_money(price)}",
            logo=provider_logo(prov_name))
    if st == "pin":
        if not _flow_pin_ok(pa, user, msisdn, text):
            return
        return _exec_cable(pa, user, msisdn)
    _clear_actions(msisdn)
    return send_menu(msisdn)


def _exec_cable(pa: PendingAction, user, msisdn: str) -> str:
    prov = CABLE_NAMES[pa.payload["prov"]].lower()
    prov_name = CABLE_NAMES[pa.payload["prov"]]
    iuc, plan_code, price = pa.payload["iuc"], pa.payload["plan_code"], Decimal(pa.payload["price"])
    return _run_vtu(
        pa, user, msisdn, _bill_total(pa, price), f"Cable - {cable_package(pa.payload['prov'], pa.payload['plan_name'])}",
        lambda ref: vtu_purchase(prov, {"billersCode": iuc, "variation_code": plan_code,
                                        **_bill_contact(user, msisdn,
                                                        holder=pa.payload.get("customer"))}, reference=ref),
        lambda txn, res: ("Cable receipt", [
            ("Provider", prov_name), ("Package", pa.payload["plan_name"]), ("Smartcard", iuc),
            *_fee_rows(pa, price), ("Reference", txn.reference),
            ("Date", timezone.localtime().strftime("%d %b %Y, %H:%M"))]),
    )


# ---- exam PINs ----
def _start_exam(user, msisdn: str) -> None:
    if _blocked_from_spending(user, msisdn, biller=True):
        return None
    # Only what the active rail can sell, as the app's list does: an exam the
    # rail has no route for would be debited and then refunded.
    products = [p for p in ExamProduct.objects.filter(active=True).order_by("name")
                if exam_rules.exam_routable(p)][:8]
    if not products:
        return reply(msisdn, exam_rules.EXAM_UNAVAILABLE)
    pa = _new_flow(user, msisdn, "exam", "product", {
        "pin_attempts": 0,
        "product_choices": [product.code for product in products],
    })
    lines = "\n".join(
        f"{index + 1}  {product.name} · {product.description} · {_money(product.price)}"
        for index, product in enumerate(products)
    )
    _touch(pa, state="product", payload=pa.payload)
    return reply(msisdn, "🎓 *Buy an Exam PIN*\nChoose a product:\n" + lines)


def _exam_product(text: str, choices: list[str]):
    products = ExamProduct.objects.filter(active=True, code__in=choices).in_bulk(field_name="code")
    wanted = re.sub(r"\s", "", text.lower())
    if not wanted:
        return None
    if not wanted.rstrip(".)").isdecimal():
        matches = [item for item in products.values()
                   if wanted in (re.sub(r"\s", "", item.code.lower()),
                                 re.sub(r"\s", "", item.name.lower()))]
        if matches:
            return matches[0] if len(matches) == 1 else None
    return _pick(text, choices, products.get)


def _advance_exam(pa: PendingAction, user, msisdn: str, text: str) -> None:
    state = pa.state
    if state == "product":
        product = _exam_product(text, pa.payload.get("product_choices", []))
        if product is None:
            return _reroute_or_reprompt(pa, msisdn, text,
                                       "Reply with an exam product number from the list, or \"cancel\".")
        pa.payload.update({
            "exam_code": product.code,
            "exam_name": product.name,
            "description": product.description,
            "unit_price": str(product.price),
            # The app's rules, not a copy: JAMB needs a Profile ID and JAMB/WAEC
            # registration PINs are one per candidate on VTpass.
            "service_id": exam_rules._service(product),
            "is_jamb": exam_rules._is_jamb(product),
            "max_quantity": exam_rules._max_quantity(product),
        })
        if pa.payload["is_jamb"]:
            _touch(pa, state="profile", payload=pa.payload)
            return reply(msisdn, "Enter the candidate's 10-digit JAMB Profile ID.")
        if pa.payload["max_quantity"] <= 1:
            return _exam_ask_phone(pa, user, msisdn, 1)
        _touch(pa, state="quantity", payload=pa.payload)
        return reply(msisdn, f"How many PINs? Reply with a number from 1 to {pa.payload['max_quantity']}.")
    if state == "profile":
        profile = exam_rules._profile_id(text)
        if not profile:
            return _reroute_or_reprompt(pa, msisdn, text,
                                       "A JAMB Profile ID is 10 digits. Enter it again, or \"cancel\".")
        # Check it before any money moves: VTpass refuses an unknown one only
        # after the purchase is under way.
        if exam_rules.vtpass.selected("exam"):
            check = exam_rules.vtu_verify_customer(pa.payload["service_id"], profile)
            if not check.get("success"):
                return reply(msisdn, (check.get("message") or "Could not verify this JAMB Profile ID")
                             + ". Check it and enter it again, or \"cancel\".")
        pa.payload["profile_id"] = profile
        return _exam_ask_phone(pa, user, msisdn, 1)
    if state == "quantity":
        most = int(pa.payload.get("max_quantity") or 10)
        try:
            quantity = int(text.strip())
        except (TypeError, ValueError):
            quantity = 0
        if not 1 <= quantity <= most:
            return reply(msisdn, f"Enter a quantity from 1 to {most}.")
        return _exam_ask_phone(pa, user, msisdn, quantity)
    if state == "phone":
        phone = _phone_from(text, user)
        if not phone:
            return reply(msisdn, "Enter a valid phone number, or reply \"me\".")
        quantity = int(pa.payload["quantity"])
        amount = Decimal(pa.payload["unit_price"]) * quantity
        if _insufficient(user, amount):
            return reply(msisdn, f"Insufficient balance ({_money(_fresh_wallet_balance(user))}).")
        limit_msg = send_limit_error(user, amount, biller=True) or daily_limit_error(user, amount, "bill")
        if limit_msg:
            _clear_actions(msisdn)
            return _limit_reply(msisdn, user, limit_msg)
        pa.payload.update({
            "phone": phone,
            "amount": str(amount),
            "meta": {"exam": pa.payload["exam_code"], "exam_service": pa.payload["service_id"],
                     "phone": phone, "quantity": quantity,
                     **({"profile_id": pa.payload["profile_id"]}
                        if pa.payload.get("profile_id") else {})},
        })
        if not _arm_confirm(pa, user):
            return None
        return _send_confirm(
            pa, msisdn,
            f"🎓 *Confirm Exam PIN*\n{pa.payload['exam_name']} · "
            f"{pa.payload['description']} ×{quantity}\nTo {phone}\n{_money(amount)}")
    if state == "pin":
        if not _flow_pin_ok(pa, user, msisdn, text):
            return None
        return _exec_exam(pa, user, msisdn)
    _clear_actions(msisdn)
    return send_menu(msisdn)


def _exam_ask_phone(pa: PendingAction, user, msisdn: str, quantity: int) -> None:
    pa.payload["quantity"] = quantity
    own = _own_phone(user)
    if own:
        pa.payload["phone"] = own
    _touch(pa, state="phone", payload=pa.payload)
    return reply(msisdn, "What phone number should receive the PIN details? Reply \"me\" to use your own.")


def _exec_exam(pa: PendingAction, user, msisdn: str) -> str:
    amount = Decimal(pa.payload["amount"])
    quantity = int(pa.payload["quantity"])
    phone = pa.payload["phone"]
    name = pa.payload["exam_name"]
    service_id = pa.payload.get("service_id") or f"{pa.payload['exam_code']}-pin"
    profile = pa.payload.get("profile_id") or ""

    def receipt(txn, result):
        from exams.receipts import purchased_pins

        pin_text = ", ".join(purchased_pins(result)) or "Contact support with this reference."
        return ("Exam PIN receipt", [
            ("Exam", name), ("Product", pa.payload["description"]),
            ("Quantity", str(quantity)), ("Phone", phone),
            ("PIN", pin_text), ("Amount", _money(amount)),
            ("Reference", txn.reference),
            ("Date", timezone.localtime().strftime("%d %b %Y, %H:%M")),
        ])

    return _run_vtu(
        pa, user, msisdn, amount, f"Exam PIN - {name} x{quantity}",
        lambda ref: vtu_purchase(service_id, {
            "billersCode": profile or phone, "quantity": quantity, "phone": phone,
            "profile_id": profile,
        }, reference=ref),
        receipt,
    )


def _pick(text: str, choices: list, fetch):
    """Map a '1'-based reply to an item via `fetch(code)`; None if out of range.

    Customers describe a plan as often as they number it - "go with the
    cheapest", "the 1k one", "3GB" - and answering those with "reply with a
    plan number" reads as the bot not listening. A reply that is not a number
    is matched against the listed items themselves (see _pick_described).
    """
    try:
        idx = int(text.strip().rstrip(".)")) - 1
    except ValueError:
        items = [item for item in (fetch(code) for code in choices) if item is not None]
        return _pick_described(text, items)
    if not (0 <= idx < len(choices)):
        return None
    return fetch(choices[idx])


_CHEAPEST_WORDS = re.compile(
    r"\b(cheap(est|er)?|lowest|least|smallest|minimum|min|lowest price|least expensive|"
    r"small(est)? one|budget)\b")
_BIGGEST_WORDS = re.compile(
    r"\b(biggest|largest|highest|most expensive|maximum|max|largest one)\b")
#: An amount as customers write it: "5k", "5,000", "₦55", "55 naira", and "55naira" with no
#: space. Never a part of one: "10,000naira" was read as 10, "50,000airtime" as 50. It reads
#: whole messages, so it takes a run of digits once: 4,096 zeros held the service for a second.
_AMOUNT_TYPED = re.compile(
    r"(?<!\d)(?<!\d,)(\d++(?:,++\d++)*+(?:\.\d++)?+)"
    r"(?:\s*+(k|m)(?:\s*+(?:naira|ngn))?\b|(?:naira|ngn)?\b)", re.I)


def _pick_described(text: str, items: list):
    """The ONE listed plan a free-text reply describes, or None when it is not
    exactly one. Never guesses between two candidates: a wrong plan is money."""
    low = (text or "").strip().lower()
    if not low or not items:
        return None
    price = lambda item: Decimal(str(getattr(item, "price", 0) or 0))  # noqa: E731
    if _CHEAPEST_WORDS.search(low):
        cheapest = min(price(i) for i in items)
        found = [i for i in items if price(i) == cheapest]
        return found[0] if len(found) == 1 else None
    # "Max" was a GOtv package until November 2026: on a TV list it is a name, not
    # "the dearest one".
    named_max = isinstance(items[0], CablePlan) and re.search(r"\bmax\b", low)
    if _BIGGEST_WORDS.search(low) and not named_max:
        dearest = max(price(i) for i in items)
        found = [i for i in items if price(i) == dearest]
        return found[0] if len(found) == 1 else None
    if data_bundles.sizes(low):
        # The main allowance, compared as an amount: "5GB" is not "1.5GB", and "1GB"
        # is not the night bonus on another plan. A price in the message can still
        # tell two plans of that size apart, but never pick one of another size.
        items = _plans_of_size(low, items)
        lasting = data_bundles.days(low)
        if lasting and not any(data_bundles.days(i.validity) & lasting for i in items):
            return None  # right size, but not for as long as they asked: offer, don't choose
        amounts = {parse_amount(n + thousands) for n, thousands in
                   _AMOUNT_TYPED.findall(data_bundles.without_sizes(low))}
        found = items if len(items) == 1 else [i for i in items if price(i) in amounts]
        return found[0] if len(found) == 1 else None
    typed = _AMOUNT_TYPED.search(low)
    amount = parse_amount(typed[1] + (typed[2] or "")) if typed else None
    if amount:
        found = [i for i in items if price(i) == amount]
        if len(found) == 1:
            return found[0]
    # A plan named outright ("DStv Compact", "Compact Plus").
    named = [i for i in items if str(getattr(i, "name", "")).strip().lower() in low]
    if len(named) == 1:
        return named[0]
    return None


# --------------------------------------------------------------------------- #
# AI intent layer - the LLM proposes; these map its intent to the SAME flows
# --------------------------------------------------------------------------- #
NET_BY_NAME = {v.lower(): k for k, v in NETWORK_NAMES.items()}  # "mtn" -> "1"


def ai_active(link: WhatsAppLink, convo: ConversationState) -> bool:
    """AI runs only if all scopes are on: an LLM key is set, the global kill
    switch is on, this user's AI is enabled, and this conversation's AI is on
    (handover turns the conversation scope off)."""
    return (ai.llm_available()
            and SystemSetting.get_bool("ai_enabled_global", False)
            and link.ai_enabled
            and convo.ai_enabled)


def _record_intent(msisdn: str, intent: dict) -> None:
    """Attach the parsed intent to the inbound row (for QA / the monitor)."""
    from .models import WebhookEvent
    from .providers import note, noted

    # The message this job is answering: another may have arrived while the model
    # was reading it. Outside a job, the newest from the number.
    rows = WaMessageLog.objects.filter(msisdn=msisdn, direction=WaMessageLog.IN)
    pk = noted().get("row") if noted().get("msisdn") == msisdn else None
    row = (rows.filter(pk=pk).first() if pk else None) or rows.order_by("-created").first()
    if row is not None:
        note(intent=True)
        # Store the MASKED input (tokens, not identifiers): intent_json feeds the
        # ops console's intent list, and a re-hydrated copy would put customer
        # account numbers on a screen that only needs to show routing quality.
        logged = {"name": intent.get("name"),
                  "input": intent.get("masked_input", intent.get("input", {}))}
        row.intent_json = WebhookEvent.redact(logged)
        row.save(update_fields=["intent_json"])


def _network_id(network) -> str | None:
    return NET_BY_NAME.get(str(network).strip().lower()) if network else None


#: "2 days ago", "3days ago", "2 dayssgo" (the typo in the report), "yesterday",
#: "today". Tolerant of the missing space and the doubled letter, because this
#: exists precisely for the messages a tidier parser would miss.
_DAYS_HINT = re.compile(
    r"\b(?:(\d+)\s*d[ae]y?s?\s*s?\s*a?go|(yesterday)|(today))\b", re.I)
_KIND_HINT = (
    ("transfer", r"\b(?:transfer|sent|send|paid to|payment to)\b"),
    ("airtime", r"\bairtime|recharge|top.?up\b"),
    ("data", r"\bdata|bundle|gb\b"),
    ("bill", r"\belectric|power|nepa|disco|cable|dstv|gotv|bill\b"),
    ("funding", r"\bfund(?:ing|ed)?|deposit\b"),
)


def lookup_hints(text: str) -> dict:
    """Amount / how-many-days-ago / type, read straight from the message.

    The model is asked for these and usually returns them, but "usually" is not
    a contract: a weaker provider, a rate-limited retry or a typo-laden sentence
    ("I sent 5k to someone 2 dayssgo") can come back with the right TOOL and no
    parameters at all - and a transaction_history call with nothing in it is the
    generic list-and-statement dump this whole change exists to stop.

    So the deterministic layer reads the message too, and its answers are used
    only to fill blanks the model left. Never to override it: when the model did
    extract a value it saw the whole sentence, and this regex saw a fragment.
    """
    low = str(text or "").lower()
    out: dict = {}

    m = _DAYS_HINT.search(low)
    if m:
        out["days_ago"] = 0 if m.group(3) else 1 if m.group(2) else int(m.group(1))

    # The amount must not swallow the "2" out of "2 days ago", nor a phone
    # number: only a figure with a currency mark, a k/m suffix, or a thousands
    # separator reads as money in these sentences.
    for raw, suffix in _AMOUNT_TYPED.findall(low):
        digits = raw.replace(",", "")
        if not digits:
            continue
        try:
            value = Decimal(digits)
        except InvalidOperation:
            continue
        if suffix:
            value *= 1000 if suffix.lower() == "k" else 1_000_000
        elif "," not in raw and value < 100:
            continue          # "2" in "2 days ago" is not an amount
        elif len(digits) >= 10:
            continue          # a phone or account number, not a price
        out["amount"] = float(value)
        break

    for kind, pattern in _KIND_HINT:
        if re.search(pattern, low):
            out["kind"] = kind
            break
    return out


#: A Nigerian line as customers write it. Matched and REMOVED before the amount is
#: read, so "recharge 08012345678 with 500" cannot price the top-up at 8 billion.
_VAS_PHONE_RE = re.compile(r"(?:\+?234|0)\d{10}\b")
#: The same line typed with spaces or dashes, as people read it off a contact:
#: "0803 000 0123", "0803-000-0123", "+234 803 000 0123". Squeezed into one number
#: before anything else is read, or "0803" would be taken as the amount.
_VAS_SPACED_PHONE_RE = re.compile(r"(?<![\d+])(?:\+?234|0)(?:[ \t-]?\d){10}(?!\d)")
#: A data SIZE, not a price ("1gb", "500 mb") — removed before the amount too.
_VAS_SIZE_RE = re.compile(r"\b\d[\d.,]*\s*(?:gb|mb)\b", re.I)
_VAS_DATA_RE = re.compile(r"\b(?:data|bundle)\b|\d\s*(?:gb|mb)\b", re.I)
#: Airtime as it is typed, misspellings included: "airtym", "airtme", "air time",
#: "rechage", "recharg", "top up". Each still needs an amount beside it.
_VAS_AIRTIME_RE = re.compile(
    r"\b(?:air\s?-?\s?t[iy]?me?|airtyme|re?char?g\w*|rechage|top\s?-?\s?up|topup)\b", re.I)
#: Asking ABOUT a top-up is not asking to buy one, and opening a money flow off a
#: question is worse than the menu. "How much is 2k airtime?" stays a question.
_VAS_QUESTION_RE = re.compile(
    r"^\s*(?:how|what|why|when|where|which|can|could|does|do|is|are|did)\b|\?\s*$", re.I)
#: Above any real top-up, and far below a balance worth guessing at.
_VAS_MAX_AMOUNT = Decimal("100000")


#: Words that make a message about electricity even when the disco is named only
#: by its city ("Ikeja", "Eko"). With one of them, "Ikeja 45058723664 1050" is a
#: bill; without one, "Ikeja" might be an address.
_ELECTRIC_WORD_RE = re.compile(
    r"\b(?:electric\w*|light|meter|prepaid|postpaid|nepa|phcn|disco|token|units?|power|bill)\b",
    re.I)
#: A meter number: 6 to 13 digits standing alone (an 11-digit prepaid meter looks
#: like a phone number to anything that does not know the disco was named).
_METER_RE = re.compile(r"(?<!\d)\d{6,13}(?!\d)")


def _named_disco(text: str) -> str | None:
    """The disco a message names, by any of the names it is known by: IKEDC,
    "Ikeja Electric", "ikeja electricity", "Eko disco". A bare city counts only
    beside an electricity word."""
    words = re.findall(r"[a-z]+", (text or "").lower())
    for size in (4, 3, 2, 1):
        for i in range(len(words) - size + 1):
            key = "".join(words[i:i + size])
            if key in DISCO_ALIASES:
                return DISCO_ALIASES[key]
    if _ELECTRIC_WORD_RE.search(text or ""):
        for word in words:
            found = _choice_id(word, DISCO_NAMES)
            if found is not None and not word.isdigit():
                return found
        joined = " ".join(words)
        if "port harcourt" in joined:
            return "5"
    return None


def bill_text_intent(text: str):
    """An electricity bill read without the model: a named disco and a meter.

    "Recharge 45058723664 Ikeja electric 1050" (16 Nov 2026) went to the model,
    which offered airtime "for 45058723664" - a number no Nigerian phone has the
    shape of - because "recharge" is an airtime word and nothing here knew a disco
    when it saw one. A message that names the disco is a bill, whatever verb it
    uses. The meter is then verified with the provider and the amount checked,
    exactly as when the customer types them into the flow one by one.
    """
    raw = str(text or "").strip()
    if not raw or len(raw) > 200 or _VAS_QUESTION_RE.search(raw):
        return None
    disco = _named_disco(raw)
    if disco is None:
        return None
    meters = _METER_RE.findall(raw)
    if len(meters) != 1:
        return None
    meter = meters[0]
    amount = None
    for digits, suffix in _AMOUNT_TYPED.findall(_METER_RE.sub(" ", raw)):
        try:
            value = Decimal(digits.replace(",", ""))
        except InvalidOperation:
            continue
        if suffix:
            value *= 1000 if suffix.lower() == "k" else 1_000_000
        if value > 0:
            amount = value
            break
    return {"name": "pay_bill",
            "input": {"category": "electricity", "biller": DISCO_NAMES[disco],
                      "customer_id": meter, "variation": _meter_type(raw),
                      "amount": str(amount) if amount is not None else None}}


def vas_text_intent(text: str):
    """A "2k airtime" / "recharge me 55 naira airtime" message, read without the LLM.

    Every menu promises 'just type what you want - "send 5k to Ada", "2k airtime"',
    and that promise was only ever kept while the AI layer was up. ai_active() also
    requires the ``ai_enabled_global`` SystemSetting, which reads with a default of
    False, so on a deploy where nobody had flipped it EVERY natural-language top-up
    answered "Sorry, I didn't get that" — including the menu's own worked example,
    printed one line above the customer's attempt. The screenshots that prompted this
    are exactly that: "Recharge me 55 naira airtime", twice, both times the menu back.

    Returns an intent in the same shape the model produces, so it leaves through
    dispatch_intent and there is still only one route into the money flows.

    Both a product word AND an amount are required. Anything less falls through to
    the menu on purpose: a parser that opened a money flow off half a sentence would
    be a worse failure than the one it replaces. Inferring the amount is safe here
    for the same reason it is safe in _begin_airtime — it lands on the confirm
    screen, which shows what was inferred and still needs biometrics or the PIN
    before a naira moves.
    """
    raw = str(text or "").strip()
    # A long message is prose, not a command, and is the model's to read.
    if not raw or len(raw) > 160 or _VAS_QUESTION_RE.search(raw):
        return None
    raw = _VAS_SPACED_PHONE_RE.sub(lambda m: re.sub(r"[ \t-]", "", m.group(0)), raw)
    is_data = bool(_VAS_DATA_RE.search(raw))
    if not is_data and not _VAS_AIRTIME_RE.search(raw):
        return None
    if _named_disco(raw) is not None:
        return None     # "recharge ... Ikeja electric": a bill, never airtime

    phone_match = _VAS_PHONE_RE.search(raw)
    hunting = _VAS_SIZE_RE.sub(" ", _VAS_PHONE_RE.sub(" ", raw))

    amount = None
    for digits, suffix in _AMOUNT_TYPED.findall(hunting):
        try:
            value = Decimal(digits.replace(",", ""))
        except InvalidOperation:
            continue
        if suffix:
            value *= 1000 if suffix.lower() == "k" else 1_000_000
        if MIN_AIRTIME <= value <= _VAS_MAX_AMOUNT:
            amount = value
            break
    if amount is None:
        # "data for 08166938327" (the design's own example) names no amount, and
        # data needs none: the price is the plan's, chosen next from the list.
        # A number is still required, so a bare "data?" stays the menu's.
        if is_data and phone_match:
            return {"name": "buy_data", "input": {"phone": phone_match.group(0)}}
        return None

    return {"name": "buy_data" if is_data else "buy_airtime",
            "input": {"amount": str(amount),
                      "phone": phone_match.group(0) if phone_match else None}}


#: Model intents that read what _SENSITIVE_READS protects, with the keyword each
#: one would have been typed as.
_GATED_INTENTS = {
    "check_balance": "balance",
    "transaction_history": "history",
    "account_details": "account details",
    # Lists recent transactions (or the matched ones) - a history read.
    "report_problem": "report a problem",
    # Reads the accounts this customer has paid and their payments with them.
    "find_person": "history",
    # What they spent and received, and how much of today's limit is used.
    "money_summary": "history",
    "account_limits": "limits",
}


#: How long "and last month?" still means the money question before it.
_MONEY_QUESTION_TTL = 15 * 60


def _money_question_key(user, msisdn: str) -> str:
    return f"wa:money-question:{user.pk}:" + opaque_cache_identifier("wa-money", msisdn)


def money_question_intent(user, msisdn: str, text: str) -> dict | None:
    """A question about the customer's spending, receipts or limits, or a follow-up
    ("and last month?") to the one just answered."""
    from .money_questions import read_follow_up, read_question

    return read_question(text) or read_follow_up(
        text, cache.get(_money_question_key(user, msisdn)))


def _do_money_summary(user, msisdn: str, params: dict) -> None:
    """What they spent, received, or their highest payment, added up from the ledger."""
    from .money_questions import summary_text

    text, reference = summary_text(user, params)
    cache.set(_money_question_key(user, msisdn), params, _MONEY_QUESTION_TTL)
    if reference:
        # The answer is about one payment, so "report it" means that one.
        ConversationState.for_msisdn(msisdn).remember_txn(reference)
    return reply(msisdn, text)


def dispatch_intent(user, msisdn: str, intent: dict, text: str = "") -> bool:
    """Map one LLM tool call to a deterministic flow. Returns False for
    clarify/unknown so the caller shows the menu. Money still requires the
    flow's confirm + PIN - the LLM only routes here."""
    from .flows import clean_narration

    name = intent.get("name")
    p = intent.get("input", {}) or {}
    # Only the two READ tools get the deterministic fallback. A money-moving
    # intent must never have its amount or its recipient inferred from a regex:
    # those are confirmed on a screen the customer reads, and a guess that gets
    # that far is a guess someone might approve.
    if text and name in ("transaction_history", "report_problem"):
        for key, value in lookup_hints(text).items():
            if p.get(key) in (None, ""):
                p = {**p, key: value}
    if text and name == "money_summary":
        from .money_questions import with_period_from

        p = with_period_from(text, p)
    # The same idle gate the keywords pass through. "What's my balance?" reaches
    # the balance as surely as "balance" does, so it cannot skip the challenge
    # merely because the model, not the keyword table, recognised it. Savings
    # and loan reads gate themselves in savings_loans.
    if (name in _GATED_INTENTS and _needs_reauth(ConversationState.for_msisdn(msisdn))
            and not (name == "account_details" and user.transaction_pin)):
        _send_unlock(user, msisdn, _GATED_INTENTS[name], intent={"name": name, "input": p})
        return True
    # Cleaned here, at the boundary, so a model that returns a newline or 300
    # characters cannot put either into a payload, a bank statement or a
    # rendered receipt. Reset in the finally below: a narration is a fact about
    # ONE message, and one that outlived its dispatch would attach the last
    # customer's words to the next customer's payment.
    token = _ai_narration.set(clean_narration(p.get("narration")))
    bank_token = _ai_bank.set(" ".join(str(p.get("bank_name") or "").split())[:40])
    try:
        return _dispatch_intent(user, msisdn, name, p)
    finally:
        _ai_narration.reset(token)
        _ai_bank.reset(bank_token)


def _dispatch_intent(user, msisdn: str, name, p: dict) -> bool:

    if name == "check_balance":
        _do_balance(user, msisdn)
        return True
    if name == "add_money":
        _do_add_money(user, msisdn)
        return True
    if name == "transfer":
        amt, bank = p.get("amount"), str(p.get("bank_name") or "")
        acct = re.sub(r"\D", "", str(p.get("account_number") or ""))
        # No bank_name is no longer a reason to fall back to the guided form:
        # _begin_bank_transfer reads the bank off the account number's checksum
        # when the message didn't name one, and asks in the chat when even that
        # can't settle it. bank_name is the model's reading of the bank ("gt",
        # "Access Bank"), so it is matched as a name, not as a sentence.
        if acct:
            # The one money parser the app and the Flow form use: NaN/Infinity is
            # None rather than a crash on the comparison below, and a sub-kobo
            # amount is whole kobo before it reaches the confirm or the ledger.
            # Imported under its own name: this file runs in router's globals,
            # where `parse_amount` is the chat's shorthand reader.
            from common.http import parse_amount as parse_money

            amount = parse_money(amt) if amt not in (None, "", 0) else None
            if amount is not None and amount > 0:
                if _begin_bank_transfer(user, msisdn, amount, acct, bank, bank_is_name=True):
                    return True
            elif len(acct) in (10, 11):
                # The account and bank without a usable amount: ask only for the
                # amount - saying so when the one we were given was not a number.
                return _ask_transfer_amount(
                    user, msisdn, acct, bank, bank_is_name=True,
                    question=None if amt in (None, "", 0) else
                    f"Please enter a valid amount, at least ₦{MIN_TRANSFER:,.0f} (e.g. 5000 or 5k).")
        elif p.get("beneficiary_ref"):
            # A name and no account: someone they have paid before.
            from common.http import parse_amount as parse_money

            amount = parse_money(amt) if amt not in (None, "", 0) else None
            if (amount is None or amount > 0) and _pay_named(
                    user, msisdn, amount, str(p.get("beneficiary_ref")), bank):
                return True
        _start_transfer(user, msisdn)  # partial details -> guided flow
        return True
    if name == "buy_airtime":
        return _begin_airtime(user, msisdn, p.get("amount"), p.get("phone"),
                              p.get("network"), p.get("recipient_ref"))
    if name == "buy_data":
        # Keep the target/network the customer stated. When they said "me", the
        # model intentionally leaves phone null and _start_data uses the linked
        # Zitch line, then infers its network when the prefix is recognised.
        _start_data(user, msisdn, p.get("phone"), p.get("network"))
        return True
    if name == "pay_bill":
        cat = (p.get("category") or "").lower()
        # The model extracts biller/customer_id/variation/amount; this branch used
        # to throw all four away and open the flow at question one, which is how a
        # message naming the disco, the meter AND the amount still got "Which
        # disco?". Pass them on - the flows validate everything they are given.
        if "electric" in cat:
            _begin_electricity(user, msisdn, p.get("biller"), p.get("customer_id"),
                               p.get("variation"), p.get("amount"))
        elif "cable" in cat or "tv" in cat:
            _begin_cable(user, msisdn, p.get("biller"), p.get("customer_id"))
        else:
            _start_service_menu(user, msisdn, "bill")
        return True
    if name == "convert_currency":
        _start_convert(user, msisdn)
        return True
    if name == "transaction_history":
        _do_history(user, msisdn, p.get("count"),
                    amount=p.get("amount"), days_ago=p.get("days_ago"),
                    kind=p.get("kind"), recipient=p.get("recipient"),
                    status=p.get("status"), as_document=p.get("as_document"))
        return True
    if name == "money_summary":
        _do_money_summary(user, msisdn, p)
        return True
    if name == "account_limits":
        from .money_questions import limits_text

        reply(msisdn, limits_text(user, p.get("topic")))
        return True
    if name == "account_details":
        _do_account_details(user, msisdn)
        return True
    if name == "find_person":
        _do_find_person(user, msisdn, p.get("name"))
        return True
    if name == "verify_identity":
        _start_kyc(user, msisdn)
        return True
    if name == "reset_pin":
        # Opens the secure reset ladder. The PIN itself is never collected in
        # the chat - same path the "reset pin" keyword takes.
        _start_pin_reset(user, msisdn)
        return True
    if name == "continue_signup":
        from . import signup_web

        if user.transaction_pin:
            reply(msisdn, "✅ Your Zitch account is already set up. Reply \"menu\" to see what you can do.")
        elif not signup_web.nudge(user, msisdn, "trouble"):
            _start_kyc(user, msisdn)
        return True
    # Routes with no money in them: the model picks one, answers.py writes the reply.
    if name == "account_status":
        return ((p.get("topic") == "when"
                 and answers.status(user, msisdn, ConversationState.for_msisdn(msisdn)))
                or answers.ready(user, msisdn))
    if name == "resend_link":
        return answers.fresh_link(user, msisdn, sure=True)
    if name == "set_language":
        return answers.language(user, msisdn, str(p.get("language") or ""))
    if name == "about_app":
        return answers.small(user, msisdn, "get_app" if p.get("topic") == "download" else "app")
    if name == "contact_support":
        _do_support(msisdn)
        return True
    if name == "check_loan_balance":
        _do_loan_balance(user, msisdn)
        return True
    if name == "check_savings_balance":
        _do_savings_balance(user, msisdn)
        return True
    if name == "report_problem":
        _do_report_problem(user, msisdn, amount=p.get("amount"), days_ago=p.get("days_ago"),
                           kind=p.get("kind"), recipient=p.get("recipient"),
                           reference=p.get("reference"), reason=p.get("reason"),
                           detail=p.get("detail"))
        return True
    return False  # clarify / unknown


#: Nigerian mobile prefixes by network, national form. Used only to fill in a
#: network the customer did not state - never to override one they did.
_NETWORK_PREFIXES = {
    "1": ("0803", "0806", "0703", "0706", "0813", "0816", "0810", "0814", "0903", "0906", "0913", "0916"),
    "2": ("0805", "0807", "0705", "0815", "0811", "0905", "0915"),
    "3": ("0802", "0808", "0708", "0812", "0701", "0902", "0901", "0904", "0907", "0912"),
    "4": ("0809", "0817", "0818", "0908", "0909"),
}
_PREFIX_TO_NETWORK = {p: net for net, prefixes in _NETWORK_PREFIXES.items() for p in prefixes}


def _network_from_prefix(phone) -> str | None:
    """The network a Nigerian mobile number belongs to, or None if unrecognised.

    Ported numbers make this a guess, not a fact - which is why it only ever
    pre-fills a confirm screen the customer still has to approve, and why a
    network they stated always wins.
    """
    digits = re.sub(r"\D", "", str(phone or ""))
    if digits.startswith("234"):
        digits = "0" + digits[3:]
    return _PREFIX_TO_NETWORK.get(digits[:4]) if len(digits) >= 10 else None


def _begin_airtime(user, msisdn: str, amount, phone, network, recipient_ref=None) -> bool:
    """LLM airtime: if amount + network + phone are all known, jump to confirm;
    otherwise start the guided flow."""
    if _blocked_from_spending(user, msisdn, biller=True):
        return True
    # "recharge tobi 2k" names WHO, not what number. Falling through to the
    # default below would have read the missing number as "me" and topped up the
    # sender's own line - the wrong number, already paid for, and nothing on the
    # confirm card to reveal it was wrong because the card shows the number it
    # guessed. Zitch cannot read the phone's contacts, so the only honest move is
    # to ask.
    if recipient_ref and not phone:
        who = str(recipient_ref)[:40]
        payload = {"pin_attempts": 0, "recipient_ref": who}
        try:
            if amount is not None:
                payload["amount"] = str(Decimal(str(amount)))
        except (InvalidOperation, TypeError):
            pass
        netid = _network_id(network)
        if netid:
            payload["net"] = netid
        _new_flow(user, msisdn, "airtime", "phone", payload)
        reply(msisdn, f"I can't look up {who}'s number - Zitch can't read your contacts. "
                      "What number should I recharge?")
        return True
    # "2k airtime for me" carries neither a number nor a network. Falling back to
    # the guided flow for that made the AI look useless on the single most common
    # sentence customers actually send - so both are inferred rather than asked
    # for: no target means the customer's own line, and a Nigerian number's
    # prefix names its network. Neither guess moves money; the confirm screen
    # still shows what was inferred and still needs biometrics or the PIN.
    ph = _phone_from(str(phone), user) if phone else _own_phone(user)
    if phone and not ph:
        payload = {"pin_attempts": 0}
        try:
            if amount is not None:
                payload["amount"] = str(Decimal(str(amount)))
        except (InvalidOperation, TypeError):
            pass
        netid = _network_id(network)
        if netid:
            payload["net"] = netid
        _new_flow(user, msisdn, "airtime", "phone", payload)
        reply(msisdn, "That isn't a valid Nigerian mobile number. What number should I recharge?")
        return True
    netid = _network_id(network) or _network_from_prefix(ph)
    try:
        amt = Decimal(str(amount)) if amount is not None else None
    except (InvalidOperation, TypeError):
        amt = None
    if amt and amt >= 50 and netid and ph:
        if _insufficient(user, amt):
            reply(msisdn, f"Insufficient balance ({_money(_fresh_wallet_balance(user))}).")
            return True
        limit_msg = send_limit_error(user, amt, biller=True) or daily_limit_error(user, amt, "bill")
        if limit_msg:   # said now, not after they have entered their PIN
            _limit_reply(msisdn, user, limit_msg)
            return True
        net = NETWORK_NAMES[netid]
        pa = _new_flow(user, msisdn, "airtime", "pin",
                       {"pin_attempts": 0, "net": netid, "phone": ph, "amount": str(amt.quantize(Decimal("0.01"))),
                        "meta": {"phone": ph, "network": netid}})
        if not _arm_confirm(pa, user):   # failure is already explained in-chat
            return True
        _send_confirm(pa, msisdn, f"Confirm airtime\n{_money(amt)} {net} -> {ph}")
        return True
    _start_airtime(user, msisdn)
    return True


# --------------------------------------------------------------------------- #
# currency conversion (FX) - quote -> PIN-within-TTL -> settle (Fincra rail)
# --------------------------------------------------------------------------- #
CONVERT_CCYS = ["NGN", "USD", "GBP", "CAD"]  # settle-able; CNY is quote-only (blocked)


def _start_convert(user, msisdn: str) -> None:
    if not product_available("fx"):
        from .savings_loans import COMING_SOON

        return reply(msisdn, COMING_SOON["fx"])
    if _blocked_from_spending(user, msisdn):
        return None
    _new_flow(user, msisdn, "convert", "from")
    reply(msisdn, "Convert currency.\nWhich currency are you selling? (NGN, USD, GBP, CAD)")


def _advance_convert(pa: PendingAction, user, msisdn: str, text: str) -> None:
    if not product_available("fx"):
        _clear_actions(msisdn)
        return reply(msisdn, PRODUCT_MESSAGES["fx"])
    st = pa.state
    if st == "from":
        c = text.strip().upper()
        if c not in CONVERT_CCYS:
            return reply(msisdn, "Reply a currency code: NGN, USD, GBP or CAD.")
        pa.payload["from"] = c
        _touch(pa, state="to", payload=pa.payload)
        return reply(msisdn, "Which currency do you want to receive?")
    if st == "to":
        c = text.strip().upper()
        if c not in CONVERT_CCYS:
            return reply(msisdn, "Reply a currency code: NGN, USD, GBP or CAD.")
        if c == pa.payload["from"]:
            return reply(msisdn, "Pick a different currency to receive.")
        pa.payload["to"] = c
        _touch(pa, state="amount", payload=pa.payload)
        return reply(msisdn, f"How much {pa.payload['from']} do you want to sell?")
    if st == "amount":
        amount = parse_amount(text)
        if amount is None or amount <= 0:
            return reply(msisdn, "Enter a valid amount.")
        try:
            quote = create_fx_quote(user, pa.payload["from"], pa.payload["to"], amount)
        except FxError as exc:
            _clear_actions(msisdn)
            return reply(msisdn, exc.message)
        pa.payload["quote_ref"] = quote.quote_ref
        if not _arm_confirm(pa, user):
            return
        secs = max(1, int((quote.expires_at - timezone.now()).total_seconds()))
        return _send_confirm(
            pa, msisdn,
            "Confirm conversion\n"
            f"Sell {quote.sell_amount:,.2f} {quote.from_currency} -> "
            f"Receive {quote.receive_amount:,.2f} {quote.to_currency}\n"
            f"Rate {quote.rate:.4f} • expires in {secs}s")
    if st == "pin":
        if not _flow_pin_ok(pa, user, msisdn, text):
            return
        return _exec_convert(pa, user, msisdn)
    _clear_actions(msisdn)
    return send_menu(msisdn)


def _exec_convert(pa: PendingAction, user, msisdn: str) -> str:
    try:
        quote = execute_fx(user, pa.payload["quote_ref"],
                           idempotency_key=f"wa-fx-{pa.id}", channel="whatsapp")
    except FxError as exc:
        _clear_actions(msisdn)
        reply(msisdn, exc.message)
        # Tagged, like every other executor. Untagged fell through to the neutral
        # "Done" heading, so a refused conversion closed the Flow on the same word
        # a successful one did - the exact tell-them-apart-at-a-glance failure the
        # status heading was added to end, still live on this one path.
        return Outcome(exc.message, OUTCOME_FAILED)
    _clear_actions(msisdn)
    new_bal = currency_balance(user, quote.to_currency)
    line = (f"✅ Converted. -{quote.sell_amount:,.2f} {quote.from_currency} / "
            f"+{quote.receive_amount:,.2f} {quote.to_currency}. "
            f"New {quote.to_currency} balance: {new_bal:,.2f}.")
    reply(msisdn, line)
    return Outcome(line, OUTCOME_SUCCESS)


# --------------------------------------------------------------------------- #
# Secure-Flow execution dispatch - the Flows endpoint (whatsapp.flows) calls this
# AFTER verifying the PIN, so a Flow-confirmed action runs the exact same money
# path as the chat PIN path.
# --------------------------------------------------------------------------- #
_UNLINKED_CHANNEL = ("This WhatsApp number is no longer connected to your Zitch account, "
                     "so nothing was sent and you were not charged.")


_EDITED = ("This payment was changed while you were confirming it, so nothing was sent. "
           "Check it in the chat, then confirm it again.")


def _edited_since(live: PendingAction, pa: PendingAction) -> bool:
    """Whether the form changed this payment while the PIN for it was being checked."""
    return live.state != EXECUTING_STATE and _flow_summary(live) != _flow_summary(pa)


def authorise_flow_execution(pa: PendingAction, user) -> str:
    """The PIN just passed. Get the money OFF Meta's clock.

    A Flows data-exchange must be answered within 10 seconds or the customer is
    shown "Couldn't load content. Try again later." - and executing a transfer
    here means a name enquiry, a payout to the bank rail, a rendered receipt, a
    media upload and two Graph sends, all in sequence. That is routinely more
    than ten seconds, so the customer was shown a failure for a payment that had
    in fact gone through, with the money already gone.

    So the endpoint answers as soon as the PIN is verified, and the payment runs
    where every chat-confirmed payment has always run: the durable queue, with
    its lease, retries and dead-letter. The outcome arrives in the chat, which is
    where the receipt was always going to land.

    Inline mode (dev, tests, and any host with no background execution at all)
    keeps running it in-process, exactly as the webhook does - see
    WHATSAPP_PROCESS_INLINE.
    """
    if (getattr(settings, "WHATSAPP_PROCESS_INLINE", False)
            and getattr(settings, "WHATSAPP_FLOW_INLINE", True)):
        return run_flow_execution(pa, user)
    from .jobs import dispatch_flow_execution, drain_in_background, enqueue_flow_execution
    proof = (getattr(pa, "_unlock_proof", None) or pa.payload
             if pa.action_type == "unlock" else {})

    # Claim and persist the work in ONE transaction. Committing `executing`
    # before the queue insert strands an authorised payment if encryption,
    # insertion or the process fails between them. Re-read the action under a
    # lock as well: cancellation/expiry must win if it happened during PIN
    # verification, and stale duplicate submissions must not resurrect it.
    with db_transaction.atomic():
        live = PendingAction.objects.select_for_update().filter(
            pk=pa.pk, user_id=user.pk, msisdn=pa.msisdn,
            state__in=(FLOW_PIN_STATE, "pin", EXECUTING_STATE),
        ).first()
        if live is not None and is_retired_setup(live):
            live.delete()
            return Outcome(RETIRED_SETUP_MESSAGE, OUTCOME_FAILED)
        if live is None or (live.expired and live.state != EXECUTING_STATE):
            return Outcome("This request expired or was cancelled. Start again in the chat.",
                           OUTCOME_FAILED)
        if _edited_since(live, pa):
            return Outcome(_EDITED, OUTCOME_FAILED)
        current = get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        if current is None or not current.is_active:
            return Outcome("Your Zitch account is currently suspended. Please contact support.",
                           OUTCOME_FAILED)
        if not _channel_linked(current, live.msisdn):
            if live.state != EXECUTING_STATE:
                live.delete()
            return Outcome(_UNLINKED_CHANNEL, OUTCOME_FAILED)
        if live.state != EXECUTING_STATE:
            live.state = EXECUTING_STATE
            live.expires_at = timezone.now() + EXECUTION_TTL
            # An unlock resumes sensitive reads, so its proof belongs to this
            # exact channel and credential snapshot, even if the worker is slow.
            if live.action_type == "unlock":
                from .auth_proof import credentials
                if (not secrets.compare_digest(str(proof.get("unlock_credentials") or ""), credentials(current))
                        or not WhatsAppLink.objects.filter(pk=proof.get("unlock_link_id"),
                            user=current, wa_msisdn=live.msisdn, status=WhatsAppLink.ACTIVE).exists()):
                    live.delete()
                    return Outcome("This sign-in changed. Request your details again in the chat.", OUTCOME_FAILED)
                live.payload.update({key: proof[key] for key in ("unlock_link_id", "unlock_credentials")})
            else:
                _mark_verified(live.msisdn)
            live.save(update_fields=["state", "expires_at", "payload"])
        enqueue_flow_execution(live)
        pa, user = live, current
    # The worker may finish after this exchange times out. Keep a short-lived,
    # token-scoped pointer so the published RESULT screen's Done exchange can
    # re-read the ledger instead of closing on stale Pending.
    from .flows import PAYMENT_PROCESSING, remember_pending
    if pa.action_type != "unlock":
        remember_pending(pa, user)
    # Same safety net the webhook uses for a worker that isn't running, and off
    # the request thread so Meta's answer is not held up by it. Not under the
    # test runner, where the suite drives the queue itself and a second thread
    # would only race it.
    if not getattr(settings, "TESTING", False):
        # On its own thread when one is free: behind a busy drain the payment
        # waited for the worker's next look, on the clock the customer watches.
        db_transaction.on_commit(lambda: dispatch_flow_execution(pa.pk) or drain_in_background())
    # Unlock is an authentication result, not a money movement. There is no
    # transaction row for _await_settlement to find, so sending it through the
    # payment-status fallback mislabeled every successful unlock as "Pending".
    # The requested account/details command still runs on the durable worker;
    # report only what is already true here: identity was confirmed.
    if pa.action_type == "unlock":
        from .flows import forget_pending, sign_flow_token
        forget_pending(sign_flow_token(pa))
        return Outcome("Identity confirmed - your requested details will appear "
                       "in the chat.", "done")

    # Give the rail a moment to answer before closing the Flow. Without this,
    # "Successful" was unreachable in production: every money Flow closed on
    # "Pending" because the endpoint replied the instant the job was queued, so
    # the customer's last word from the Flow was always about a payment that had
    # not been attempted yet.
    settled = _await_settlement(pa.id, user, pa.action_type, success=_success_sentence(pa))
    if settled is not None:
        from .flows import forget_pending, sign_flow_token
        if getattr(settled, "status", "") != OUTCOME_PENDING:
            forget_pending(sign_flow_token(pa), status=settled.status)
        return settled
    # Still working. PENDING, emphatically not success: the rail has not answered
    # yet, and a tick here would read as "done" for a payment that may still
    # fail - the one thing a banking channel must never say. The receipt in the
    # chat remains the authoritative outcome.
    return Outcome(PAYMENT_PROCESSING, OUTCOME_PENDING)


#: What the settled screen calls each action. "Sent" is true of a transfer and
#: false of everything else - a meter token or a data bundle is bought, not sent -
#: and this screen is the one place the customer is told the money moved, so it
#: should not describe their electricity payment as something posted to someone.
_SETTLED_VERB = {
    "transfer": "Sent",
    "airtime": "Airtime purchased",
    "data": "Data bundle purchased",
    "electricity": "Electricity paid",
    "cable": "Subscription paid",
    "exam": "Exam PIN purchased",
    "convert": "Converted",
    "savings_create": "Fixed Save created",
    "loan_repay": "Loan repayment completed",
}


def _success_sentence(pa: PendingAction) -> str:
    """What the approved "Request status" page says once a payment settles:
    "₦3,000.00 sent to ADA OBI · OPay 8166938327", "₦5,000.00 paid to Ikeja
    Electric for meter 45058723664". "" when the action is not itemised."""
    p, at = pa.payload or {}, pa.action_type
    try:
        if at == "transfer":
            return (f"{_money(Decimal(p['amount']))} sent to {p.get('name', 'the recipient').upper()}"
                    f" · {p.get('bank_name', '')} {p.get('account', '')}".rstrip(" ·"))
        if at == "airtime":
            return (f"{_money(Decimal(p['amount']))} {NETWORK_NAMES.get(p.get('net', ''), '')} "
                    f"airtime sent to {p.get('phone', '')}")
        if at == "data":
            return (f"{p.get('plan_name', 'Data')} ({NETWORK_NAMES.get(p.get('net', ''), '')}) "
                    f"sent to {p.get('phone', '')} · {_money(Decimal(p['price']))}")
        if at == "electricity":
            disco = DISCO_NAMES.get(p.get("disco", ""), "")
            return (f"{_money(Decimal(p['amount']))} paid to {disco} Electric "
                    f"for meter {p.get('meter', '')}")
        if at == "cable":
            return (f"{_money(Decimal(p['price']))} paid to {CABLE_NAMES.get(p.get('prov', ''), '')} "
                    f"{p.get('plan_name', '')} for smartcard {p.get('iuc', '')}")
    except (KeyError, InvalidOperation):
        pass
    return ""


def _await_settlement(action_id: int, user, action_type: str = "", success: str = ""):
    """Poll the ledger for this action's outcome, briefly. Returns a tagged
    Outcome once the row is terminal, or None if it is still processing.

    The worker continues independently and sends the final result in chat.
    Only a result already confirmed by the ledger may show as successful.
    """
    from .flows import settlement_wait_budget, settle_wait_slot

    budget = settlement_wait_budget()
    if budget <= 0:
        return None
    # The key every executor stamps its ledger row with - except FX, which has
    # always used its own prefix. Polling `wa-<id>` for a conversion therefore
    # matched nothing and timed out into "Pending" every single time, however
    # fast the rail answered.
    key = f"wa-fx-{action_id}" if action_type == "convert" else f"wa-{action_id}"
    # No free wait slot (flows.SETTLE_WAIT_SLOTS): read once and answer.
    with settle_wait_slot() as may_wait:
        return _poll_settlement(user, key, action_id, action_type, success,
                                time.monotonic() + (budget if may_wait else 0))


def _poll_settlement(user, key, action_id, action_type, success, deadline):
    from wallet.models import Transaction

    while True:
        # .only() because this runs on the request thread and the ledger row is
        # wide; the status and the reference are all that is read.
        txn = (Transaction.objects.filter(user=user, idempotency_key=key)
               .only("transaction_status", "reference", "meta").first())
        if txn is not None and txn.transaction_status in (Transaction.SUCCESS, Transaction.FAILED):
            from wallet.review_state import transaction_review_map
            if txn.pk in transaction_review_map([txn]):
                return Outcome("This payment is under review. Do not send it again; "
                               "we will confirm its final outcome in the chat.", OUTCOME_PENDING)
            if txn.transaction_status == Transaction.SUCCESS:
                verb = _SETTLED_VERB.get(action_type, "Done")
                line = success or verb
                if action_type == "electricity":
                    token = prepaid_token(txn.meta)
                    if token:
                        line += f".\n\nYour token: {token}"
                    elif not is_postpaid((txn.meta or {}).get("meter_type")):
                        return Outcome(f"{line}. Token not available yet. Check History or contact "
                                       "support with the reference. Do not pay again.", OUTCOME_SUCCESS)
                return Outcome(f"{line} - the receipt is in your chat.", OUTCOME_SUCCESS)
            # A failure is worth waiting for too: it is the one outcome the
            # customer should see BEFORE the screen closes, not only in a chat
            # message they may scroll past.
            return Outcome("That payment was not completed. Check your balance and the chat "
                           "for any reversal details before trying again.", OUTCOME_FAILED)
        if txn is None:
            # Ended before any money moved: say why instead of "processing".
            from .flows import unsent_outcome
            unsent = unsent_outcome(action_id)
            if unsent:
                return Outcome(unsent, OUTCOME_FAILED)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(_SETTLE_POLL, remaining))


@in_chat()
def run_flow_execution(pa: PendingAction, user) -> str:
    # Token resolution and PIN verification happen before this call. Re-read and
    # lock both records briefly so a concurrent cancel, replay, expiry or account
    # freeze cannot race past the final execution boundary.
    #
    # Do NOT wrap the provider call below in this transaction. Wema's debit-wallet
    # rail calls our Authentication Callback while ProcessClientTransfer is still
    # in flight. If the PENDING ledger row is created inside an outer transaction
    # that has not committed yet, the callback cannot see it and correctly denies
    # the payout as "unknown_reference", which Wema surfaces as "Authentication
    # Failed". Keep only the claim/eligibility check atomic; the executor's own
    # debit() transaction then commits the row before the Wema network call.
    with db_transaction.atomic():
        live = PendingAction.objects.select_for_update().filter(
            pk=pa.pk,
            user_id=user.pk,
            msisdn=pa.msisdn,
            state__in=(FLOW_PIN_STATE, "pin", EXECUTING_STATE),
        ).first()
        if live is not None and is_retired_setup(live):
            live.delete()
            return Outcome(RETIRED_SETUP_MESSAGE, OUTCOME_FAILED)
        if live is None:
            return Outcome("This request expired or was cancelled. Start again in the chat.",
                           OUTCOME_FAILED)
        # An action already authorised is past the point where expiry means anything:
        # the PIN was accepted inside the window, and the clock that ran out was the
        # one measuring how long the customer had to confirm. Dropping it here would
        # discard a payment the customer was told was on its way.
        if live.expired and live.state != EXECUTING_STATE:
            live.delete()
            return Outcome("This request expired or was cancelled. Start again in the chat.",
                           OUTCOME_FAILED)

        if _edited_since(live, pa):
            return Outcome(_EDITED, OUTCOME_FAILED)
        live_user = get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        if live_user is None or not live_user.is_active:
            live.delete()
            return Outcome("Your Zitch account is currently suspended. Please contact support.",
                           OUTCOME_FAILED)
        # Unlinking cuts off the phone that armed this. An already-authorised
        # payment still completes; an unconfirmed one does not.
        if (live.state != EXECUTING_STATE or live.action_type == "unlock") and not _channel_linked(live_user, live.msisdn):
            live.delete()
            return Outcome(_UNLINKED_CHANNEL, OUTCOME_FAILED)

        # Claim it before the lock is released. The app hand-off (and inline
        # mode) arrives here still armed, and the bank call below takes seconds:
        # a chat message handled meanwhile by the worker must see an authorised
        # payment, not an unconfirmed action that "cancel" may delete and answer
        # "cancelled", or a timeout may announce as "nothing was charged".
        was_executing = live.state == EXECUTING_STATE
        if not was_executing:
            live.state = EXECUTING_STATE
            live.expires_at = timezone.now() + EXECUTION_TTL
            live.save(update_fields=["state", "expires_at"])

        proof = getattr(pa, "_unlock_proof", None)
        if proof is not None:
            live._unlock_proof = proof
        pa = live
        user = live_user
    # Getting here means the PIN or a verified biometric just passed, so it
    # starts the re-auth window: someone who just authorised a payment should
    # not be challenged again to read their own balance.
    # Unlock also binds the proof to the exact active WhatsApp link
    # and credential snapshot. Its executor marks the session only after those
    # checks, so a revoked old link cannot authenticate a replacement link.
    if (pa.action_type != "unlock" and not was_executing
            and _channel_linked(user, pa.msisdn)):
        _mark_verified(pa.msisdn)
    executors = {
        "transfer": _exec_transfer, "airtime": _exec_airtime, "data": _exec_data,
        "electricity": _exec_electricity, "cable": _exec_cable, "convert": _exec_convert,
        "exam": _exec_exam,
        "unlock": _exec_unlock,
        "savings_create": savings_loans.execute_product,
        "loan_repay": savings_loans.execute_product,
    }
    fn = executors.get(pa.action_type)
    if fn is None:
        PendingAction.objects.filter(pk=pa.pk).delete()
        return Outcome("Sorry, this action can't be completed here. Please try again in the chat.",
                       OUTCOME_FAILED)
    outcome = fn(pa, user, pa.msisdn) or "Done ✅"
    # Inline execution has no authorise_flow_execution wrapper to record the
    # delayed-status pointer. Record it here if the rail is still processing.
    if getattr(outcome, "status", "") == OUTCOME_PENDING:
        from .flows import remember_pending
        remember_pending(pa, user)
    # Remember how this ended, keyed on the action id. The confirm card that armed
    # it is still sitting in the thread with a live "Use PIN instead" button -
    # WhatsApp cannot take that back - so tapping it afterwards has to be able to
    # say "already paid" instead of "expired". Best-effort: a cache miss costs
    # wording on a stale button, never the payment.
    if getattr(outcome, "status", "") == OUTCOME_SUCCESS:
        from .flows import remember_settled

        remember_settled(pa, str(outcome))
    if getattr(outcome, "status", "") == OUTCOME_FAILED:
        from .flows import remember_unsent

        remember_unsent(pa, str(outcome))
    # Only the executor may retire an authorised action. Chat cancel/menu cannot
    # erase a queued payment or misreport cancellation after PIN confirmation.
    PendingAction.objects.filter(pk=pa.pk, user_id=user.pk).delete()
    return outcome
