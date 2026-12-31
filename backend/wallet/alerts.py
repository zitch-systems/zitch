"""Credit and debit alerts — the "₦5,000 debit on your account" message.

Wired to a `post_save` signal on `Transaction` rather than to each money path.
A debit is marked Successful in a dozen places (transfers, VTU, cards, savings,
loans, FX, funding callbacks) and new ones get added; hooking each is a list that
silently goes out of date, and the one path someone forgets is a customer who
never hears that their money moved. One hook on the ledger row covers every
mover, present and future — the ledger is what "money moved" *means*.

Three properties this has to hold:

* **Only on Successful.** `debit()` writes a PENDING row and the caller flips it
  later, so alerting at debit time would announce spends that then fail and
  reverse.
* **Only once.** The signal fires on every save of the row — the status flip is
  itself a save, and later saves (settlement, reconciliation) touch it again.
* **Never on a rolled-back transaction, and never hold up a payment response.**
  Outbox rows persist with the ledger. Production sends run in the existing
  worker's background alert sweep, so slow notification providers cannot keep
  the payment response open after its money committed. Local/test callbacks
  run after commit for synchronous development feedback.
"""
import logging
import re
import threading
from contextlib import contextmanager
from html import escape
import secrets
from datetime import timedelta
from decimal import Decimal
from time import monotonic
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connections, transaction as db_transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

log = logging.getLogger("zitch")
_LAGOS_TZ = ZoneInfo("Africa/Lagos")


def _alert_timestamp(value, format_string: str) -> str:
    """Render customer-facing financial timestamps in Lagos time with its label.

    Transaction datetimes are timezone-aware UTC values in production. Formatting
    them directly bypasses Django's display timezone and made alerts disagree with
    the receipt shown to a Lagos customer.
    """
    return f"{timezone.localtime(value, _LAGOS_TZ):{format_string}} WAT"

#: Rows the customer did not do and should not be pinged about. Matched against
#: `Transaction.service` as a prefix.
_SILENT_SERVICES = ("reversal", "settlement", "adjustment", "sweep")


def _silent_transaction(txn) -> bool:
    return (bool(_meta(txn).get("suppress_transaction_alert"))
            or str(txn.service or "").casefold().startswith(_SILENT_SERVICES))


def _money(amount, currency: str = "NGN") -> str:
    symbol = "₦" if currency == "NGN" else f"{currency} "
    return f"{symbol}{amount:,.2f}"


def _alerts_on(channel: str) -> bool:
    """Per-channel switch. SMS is off unless turned on: at Nigerian per-message
    rates an alert on every transaction is a real recurring cost, and that is a
    business decision rather than a default we should make silently. Email costs
    effectively nothing and is on."""
    cfg = getattr(settings, "TXN_ALERTS", {}) or {}
    on = bool(cfg.get(channel.upper(), channel == "email"))
    if on and not _provider_ready(channel):
        # Switched on with no provider key (TXN_ALERTS_SMS=true, no TERMII_API_KEY):
        # nothing can ever be sent. Queuing every transaction for it built a pile
        # that waited six hours and emailed the operator about each batch, so the
        # channel counts as off until the key is set, with one warning per process.
        if channel not in _UNCONFIGURED_WARNED:
            _UNCONFIGURED_WARNED.add(channel)
            log.warning("txn_alert_channel_on_without_provider channel=%s: set its provider key "
                        "or switch TXN_ALERTS_%s off", channel, channel.upper())
        return False
    return on


_UNCONFIGURED_WARNED: set = set()


def _provider_ready(channel: str) -> bool:
    """Whether opt-in SMS has a provider key. Local and test runs use mocks.

    Only SMS: it is off by default and paid per message, so "on without a key"
    is a configuration slip. Email and WhatsApp are core channels; a missing key
    there is an outage, which still waits for the fix and pages the operator."""
    if channel != "sms" or settings.DEBUG or getattr(settings, "TESTING", False):
        return True
    from utility.providers import sms_live

    return sms_live()


def _narration_line(txn) -> str:
    """The customer's own note for this payment, as its own alert line.

    Read from the ledger row's meta, where both money paths already put it:
    `note` for a bank transfer (execute_payout) and `narration` for a bill or a
    top-up (run_provider_purchase). Two keys because the two paths named it
    differently long before there was a narration field to fill either.

    Empty string when there is no note, so the alert closes up around it — a
    "For:" line with nothing after it reads as a rendering fault on the one
    message customers check for fraud.

    Deliberately NOT on the reversal body: a reversal is about money coming back,
    and repeating what the customer meant to buy would put their own words in a
    sentence about a payment that did not happen.
    """
    meta = _meta(txn)
    note = str(meta.get("note") or meta.get("narration") or "").strip()
    recipient = str(meta.get("recipient_name") or "").strip()
    if recipient and note.casefold() == f"transfer to {recipient}".casefold():
        # The default narration, filled in when the customer wrote none. It says
        # only what the "To:" line already does.
        return ""
    return f"For: {note[:60]}\n" if note else ""


def _detail_lines(txn) -> str:
    """Safe transaction context for app-originated WhatsApp debit alerts.

    The alert is often the only thing the linked WhatsApp chat receives for an
    app purchase. Keep provider secrets out, but include enough ledger
    metadata to identify the transfer, top-up, or meter payment unambiguously.

    A prepaid meter's token is not a provider secret: it is what the customer
    paid for and types into the meter. The bank answers PayBill "pending" and
    reports the outcome later, so for most prepaid purchases this alert is the
    only message that can carry it. The push notification shows only the subject.
    """
    meta = _meta(txn)
    service = " ".join(str(getattr(txn, "service", "") or "").split())[:90]
    low = service.lower()
    lines = []

    def add(label, value, limit=120):
        text = " ".join(str(value or "").split())[:limit]
        if text:
            lines.append(f"{label}: {text}")

    if "transfer" in low or meta.get("bank") or meta.get("account"):
        add("To", meta.get("recipient_name"))
        add("Bank", meta.get("bank"))
        account = meta.get("account")
        if account:
            add("Account", _mask_account(account))
        if meta.get("transfer_fee"):
            # The fee is its own silent ledger row; this alert is where it is named.
            add("Bank fee", _money(Decimal(str(meta["transfer_fee"])), txn.currency))
    elif "electric" in low or meta.get("meter"):
        add("Service", service)
        add("Customer", meta.get("customer_name") or meta.get("customer"))
        add("Meter", meta.get("meter"))
        add("Type", meta.get("meter_type"))
        add("Token", _meter_token(txn))
        add("Address", meta.get("customer_address") or meta.get("address"), 180)
    elif any(word in low for word in ("airtime", "data")) or meta.get("phone"):
        add("Service", service)
        add("Phone", meta.get("phone"))
    elif service:
        add("Service", service)

    return "".join(f"{line}\n" for line in lines)


def _meter_token(txn) -> str:
    """The token of a paid prepaid electricity purchase, or "" for anything else."""
    from .electricity import prepaid_token

    if (getattr(txn, "transaction_status", None) != txn.SUCCESS
            or not str(getattr(txn, "service", "") or "").casefold().startswith("electricity")):
        return ""
    return prepaid_token(_meta(txn))[:64]


def _balance_rows(txn) -> list[tuple[str, str]]:
    """Use the spending boundary, not an aggregate that includes retained funds."""
    from .services import customer_funding_account, wallet_balance_payload

    try:
        balances = wallet_balance_payload(txn.user)
        total = balances["balance"]
        available = balances["available_balance"]
        historical = balances["historical_balance"]
        if available != total or historical:
            lines = [("Total NGN wallet balance", _money(total)),
                     ("Available balance", _money(available))]
            if historical:
                lines.append(("Funds under review", _money(historical)))
            return lines
        return [("Available balance", _money(available))]
    except Exception:  # noqa: BLE001 — balance reads must never prevent a payment alert
        return []


NOT_YOU = "Not you? Contact Zitch support immediately."


def _describe(txn, *, reversal: bool = False) -> tuple:
    """(subject, body) for the alert, with bounded non-secret transaction detail."""
    credit = txn.direction == txn.IN
    word = "Reversal" if reversal else ("Credit" if credit else "Debit")
    amount = _money(txn.amount, txn.currency)

    meta = _meta(txn)
    counterparty = meta.get("recipient_name") or meta.get("counterparty") or ""
    where = f" {'from' if credit else 'to'} {counterparty}" if counterparty else ""
    # A WhatsApp request that returned PROCESSING already told the customer
    # that it was processing. When the bank later settles that same row, the
    # follow-up must say SUCCESSFUL explicitly; a second generic "Debit alert"
    # looks like a second charge and was the source of the confusing screenshots.
    service = str(getattr(txn, "service", "") or "").lower()
    settled_after_pending = (
        not reversal
        and bool(meta.get("wa_awaiting_settlement"))
        and getattr(txn, "transaction_status", None) == txn.SUCCESS
    )
    if settled_after_pending:
        if "transfer" in service:
            settled_word = "Transfer successful"
        elif "airtime" in service:
            settled_word = "Airtime purchase successful"
        elif "data" in service:
            settled_word = "Data purchase successful"
        else:
            settled_word = "Payment successful"
        subject = f"{settled_word}: {amount}"
        body = (f"✅ {settled_word}: {amount}{where} on your Zitch account.\n"
                f"{_detail_lines(txn)}"
                f"{_narration_line(txn)}"
                f"Ref: {txn.reference}\n"
                f"{_alert_timestamp(txn.created, '%d %b %Y, %I:%M %p')}")
    elif reversal:
        subject = f"Reversal alert: {amount}"
        body = (f"The {amount} debit{where} did not go through and has been "
                f"returned to your Zitch account.\n"
                f"Ref: {txn.reference}\n"
                f"{_alert_timestamp(txn.created, '%d %b %Y, %I:%M %p')}")
    else:
        subject = f"{word} alert: {amount}"
        body = (f"{word} of {amount}{where} on your Zitch account.\n"
                f"{_detail_lines(txn)}"
                f"{_narration_line(txn)}"
                f"Ref: {txn.reference}\n"
                f"{_alert_timestamp(txn.created, '%d %b %Y, %I:%M %p')}")
    for label, value in _balance_rows(txn):
        body += f"\n{label}: {value}"
    body += f"\n\n{NOT_YOU}"
    return subject, body


def send_transaction_alert(txn, *, reversal: bool = False) -> None:
    """Resume due outbox channels; accepted channels are never sent again."""
    for delivery_pk in _enqueue_alert(txn.pk, reversal=reversal):
        _dispatch_alert(delivery_pk)


def _push_alert(txn, subject: str) -> dict:
    """Send a privacy-bounded native app notification to every live install.

    The lock-screen body carries the direction/amount but no recipient account,
    phone number, balance, or narration. Full details remain behind app auth.
    Invalid Expo tokens are removed immediately so every later ledger movement
    does not retry a handset that uninstalled the app.
    """
    if not _alerts_on("push"):
        return {"success": False, "not_dispatched": True, "code": "channel_disabled"}
    return push_to_user(txn.user, subject, "Tap to view the transaction securely in Zitch.",
                        {"screen": "notifications", "reference": txn.reference},
                        log_ref=txn.reference)


def push_to_user(user, title: str, body: str, data: dict, *, log_ref: str = "") -> dict:
    """Send one app notification to every live install of ``user``.

    Shared by transaction alerts and the customer notices in ``wallet.notices``.
    The caller keeps the lock-screen text free of account numbers, balances and
    names. Invalid Expo tokens are removed immediately so later sends do not
    retry a handset that uninstalled the app.
    """
    try:
        import requests
        from accounts.models import PushDevice

        devices = list(user.push_devices.filter(enabled=True).only("id", "token")[:100])
        if not devices:
            return {"success": False, "not_dispatched": True, "code": "no_push_device"}
        payload = [{
            "to": device.token,
            "title": title,
            "body": body,
            "sound": "default",
            "priority": "high",
            # The one Android channel the app creates (lib/notifications.ts).
            "channelId": "transactions",
            "data": data,
        } for device in devices]
        response = requests.post("https://exp.host/--/api/v2/push/send",
                                 json=payload, timeout=5)
        response.raise_for_status()
        results = response.json().get("data") or []
        if isinstance(results, dict):
            results = [results]
        invalid_ids = [device.id for device, result in zip(devices, results)
                       if result.get("status") == "error"
                       and (result.get("details") or {}).get("error") == "DeviceNotRegistered"]
        if invalid_ids:
            PushDevice.objects.filter(id__in=invalid_ids).update(enabled=False)
        # Partial acceptance cannot be retried as one batch without duplicating
        # the devices that accepted it. Keep that case visible for review.
        passed = (isinstance(results, list) and len(results) == len(devices)
                  and all(isinstance(result, dict) and result.get("status") == "ok"
                          for result in results))
        return {"success": passed, "uncertain": not passed, "code": "push_partial_or_unknown"}
    except Exception:  # noqa: BLE001 — an alert can never fail a settled payment
        log.warning("txn_alert_push_failed ref=%s", log_ref)
        return {"success": False, "uncertain": True, "code": "push_dispatch_unknown"}


def send_whatsapp_transaction_alert(txn, *, reversal: bool = False) -> bool:
    """Resume only the WhatsApp outbox channel; return provider acceptance.

    Independent state lets the worker retry an explicit refusal without
    repeating any accepted email, SMS, push or WhatsApp delivery.
    """
    return any(_dispatch_alert(pk) for pk in _enqueue_alert(
        txn.pk, reversal=reversal, whatsapp_only=True))


def _deliver_claimed_whatsapp_alert(txn, *, reversal: bool = False):
    """Deliver a WhatsApp alert after its durable row claim was acquired."""
    subject, body = _describe(txn, reversal=reversal)
    return _whatsapp_alert(txn, subject, body, reversal=reversal)


def _whatsapp_claim_flag(reversal: bool) -> str:
    """Return the legacy acceptance mirror; the outbox is authoritative."""
    return "whatsapp_reversal_alerted" if reversal else "whatsapp_alerted"


def _whatsapp_alert(txn, subject: str, body: str, *, reversal: bool = False):
    """Alert the customer where they actually bank, for a WhatsApp customer.

    Costs nothing per message and lands in the thread they already use, which
    for this channel's customers is the one place they will see it — an email
    alert to someone who signed up on WhatsApp and has never opened the app is a
    notification nobody reads.

    The original debit/credit notice is skipped when the transaction itself was
    done ON WhatsApp: the flow that ran the transfer/purchase already sent a
    receipt and a "balance is now" line into that same chat (see `reply_receipt`
    in whatsapp/router.py), so this alert would just be the same movement
    announced twice in one thread. A transaction started elsewhere (the app, the
    operator console) still gets this — it is the only notice that customer sees
    in WhatsApp. A REVERSAL is never skipped, even on a WhatsApp-channel
    transaction: it happens later, out of band (a settlement callback, a
    reconciler), and nothing else in the original chat ever told the customer
    their money came back. Neither is a row the chat could only announce as
    "⏳ … processing" — see `mark_awaiting_settlement`.

    Best-effort in every direction: no link, no send; a failure is logged and
    never propagates, because an alert must not be able to roll back the ledger
    write that triggered it.

    Sent as free-form text, which WhatsApp delivers only inside the customer's
    24-hour service window. Outside it — the usual case for an app transaction or
    a late-settling payout — Meta refuses the text and the send falls back to a
    pre-approved UTILITY template (`_whatsapp_alert_via_template`), the only
    proactive message the platform allows there.
    """
    if not _alerts_on("whatsapp"):
        return {"success": False, "not_dispatched": True, "code": "channel_disabled"}
    meta = _meta(txn)
    if (not reversal and meta.get("channel") == "whatsapp"
            and not meta.get("wa_awaiting_settlement")):
        return {"success": False, "not_dispatched": True, "code": "chat_already_announced"}
    try:
        from whatsapp.models import WhatsAppLink
        from whatsapp.router import reply

        link = WhatsAppLink.objects.filter(user=txn.user, status=WhatsAppLink.ACTIVE).first()
        if link is None:
            log.info("txn_alert_whatsapp_no_active_link ref=%s user=%s",
                     txn.reference, txn.user_id)
            return {"success": False, "not_dispatched": True, "code": "no_active_link"}
        icon = "💰" if txn.direction == txn.IN else "💸"
        result = None
        if txn.direction == txn.IN and not reversal:
            result = _whatsapp_credit_image(txn, link.wa_msisdn)
        elif not reversal and _settled_transfer(txn):
            result = _whatsapp_transfer_image(txn, link.wa_msisdn)
        if result is None:
            result = reply(link.wa_msisdn,
                           _whatsapp_text(txn, icon, subject, body, reversal=reversal))
        elif result.get("success"):
            _whatsapp_balance(txn, link.wa_msisdn)
        if isinstance(result, dict) and result.get("success") is True:
            if txn.direction == txn.IN and not reversal:
                from whatsapp.add_money import after_deposit

                after_deposit(txn, link.wa_msisdn)
            return result
        # Free-form text is delivered only INSIDE WhatsApp's 24-hour
        # customer-service window. Meta refuses it once that window closes
        # (re-engagement error 131047) — and that is the normal state for the
        # alert this channel exists to send: a transaction the customer did in the
        # app, or a payout that settles hours after they last chatted, when they
        # have not messaged the bot at all. A pre-approved UTILITY template is the
        # only message the platform still delivers then, so fall back to it.
        #
        # ONLY on the window-closed codes: any other rejection (a transient Meta
        # error, an undeliverable number) is left owed and retried as free-form on
        # the next ledger touch or the WhatsApp-worker retry sweep — the customer may be back
        # inside the window by then, and escalating a transient blip to a paid
        # template every time would be both wasteful and a duplicate once the text
        # goes through. The in-window path already returned above, so a template
        # is spent only when the text was genuinely refused for being out-of-window.
        if _window_closed(result):
            return _whatsapp_alert_via_template(txn, link.wa_msisdn, reversal=reversal)
        log.warning("txn_alert_whatsapp_not_delivered ref=%s user=%s code=%s",
                    txn.reference, txn.user_id, (result or {}).get("error_code"),
                    )
        return result
    except Exception:  # noqa: BLE001
        log.warning("txn_alert_whatsapp_failed ref=%s", txn.reference)
        return {"success": False, "uncertain": True, "code": "whatsapp_dispatch_unknown"}


# Wema writes an inward NIP transfer as "NIP:<origin>-<remark>": the origin is
# the account name the sending bank put on the transfer, and the remark is the
# payer's narration, which their bank fills with "Transfer from <name>" when it
# is left empty.
_NIP_PREFIX = re.compile(r"^\s*NIP\s*:\s*", re.IGNORECASE)
_TRANSFER_FROM = re.compile(r"^(?:transfer|trf)\s+from\s+(?P<name>.+)$", re.IGNORECASE)
# An origin that reads like a bank or payment company rather than an account
# holder. Never named as the payer, even if that leaves a company payer unnamed.
_INSTITUTION = re.compile(
    r"\b(?:BANK|MFB|MICROFINANCE|PSB|PLC|LTD|LIMITED|DIGITAL|SERVICES|PAYMENTS?|FINANCE)\b"
    r"|(?:PAY|MONIEPOINT|KUDA)\b", re.IGNORECASE)


def _nip_parts(text: str) -> tuple[str, str]:
    """(origin, remark) from Wema's "NIP:<origin>-<remark>", or ("", "")."""
    match = _NIP_PREFIX.match(text)
    if not match:
        return "", ""
    rest = text[match.end():]
    # A hyphenated surname must not split the origin: cut before the default
    # remark when there is one, else at the first hyphen.
    cut = rest.lower().find("-transfer from")
    if cut < 0:
        cut = rest.find("-")
    if cut < 0:
        return rest.strip(), ""
    return rest[:cut].strip(" -"), rest[cut + 1:].strip()


def _plausible_name(text: str) -> bool:
    words = text.split()
    return (1 <= len(words) <= 6 and sum(ch.isalpha() for ch in text) >= 3
            and not any(ch.isdigit() for ch in text) and not _INSTITUTION.search(text))


def deposit_sender(meta) -> tuple[str, str, str]:
    """(who paid, how, the payer's narration) for a deposit's receipt.

    A transfer from another Zitch customer names them, as the ledger recorded
    it. A bank deposit carries only the bank's words (`statement_note`). Its
    payer is named from a structured sender field, or from the origin of
    Wema's "NIP:<origin>-<remark>": the account name the sending bank put on
    the transfer.

    The remark is the payer's narration. It is shown, but never read for a
    name: "transfer from friend" names nobody. An origin that reads like a bank
    or payment company is not named either. Any other wording names nobody and
    is shown as the bank wrote it. A receipt that names the wrong person as
    having paid is worse than one that quotes the bank and names nobody.
    """
    meta = meta if isinstance(meta, dict) else {}
    counterparty = " ".join(str(meta.get("counterparty") or "").split())
    if counterparty:
        return counterparty.upper(), "Zitch", " ".join(str(meta.get("narration") or "").split())
    note = meta.get("statement") if isinstance(meta.get("statement"), dict) else {}
    title = " ".join(str(note.get("title") or "").split())
    narration = " ".join(str(note.get("narration") or "").split())
    text = narration or title
    sender = " ".join(str(note.get("sender") or "").split())
    if _plausible_name(sender):
        return sender.upper(), "", text
    origin, remark = _nip_parts(title) if _NIP_PREFIX.match(title) else _nip_parts(narration)
    if origin and _plausible_name(origin):
        return origin.upper(), "Bank transfer", remark
    return "", "", text


def _deposit_narration(name: str, description: str) -> str:
    """The bank's words for a deposit, or "" when they only repeat who paid."""
    leftover = description.upper().replace(name, "") if name else description
    if " ".join(leftover.replace("/", " ").split()).strip(" -:.").upper() in (
            "", "FROM", "TRANSFER FROM", "TRF FROM", "TRANSFER", "NIP TRANSFER FROM"):
        return ""
    return description


def credit_receipt_rows(txn) -> list:
    """The rows of a deposit's receipt: whose account it reached, who paid, the
    bank's description, the reference and the time."""
    from .models import Wallet

    rows = [("Amount", _money(txn.amount, txn.currency))]
    wallet = (Wallet.objects.filter(user_id=txn.user_id)
              .only("account_name", "bank_name").first())
    holder = ((getattr(wallet, "account_name", "") or "").strip()
              or (txn.user.get_full_name() or "").strip()).upper()
    if holder:
        rows.append(("To", holder))
        number = _transaction_account_number(txn)
        if number:
            if getattr(wallet, "bank_name", ""):
                rows.append(("Bank", wallet.bank_name))
            rows.append(("Account", _mask_account(number)))
    name, how, description = deposit_sender(_meta(txn))
    if name:
        rows.append(("From", name))
        if how:
            rows.append(("Sender", how))
    narration = _deposit_narration(name, description)
    if narration:
        rows.append(("Narration", narration))
    rows += [("Reference", txn.reference),
             ("Date", _alert_timestamp(txn.created, "%d %b %Y, %I:%M %p"))]
    return rows


def _whatsapp_balance(txn, msisdn: str) -> None:
    """The balance after a receipt picture, as a message of its own.

    A forwarded WhatsApp picture takes its caption with it, so anything written
    under a receipt goes to whoever the customer sends the receipt to. Never
    raises: the receipt has gone and must not be sent again.
    """
    from whatsapp.router import reply

    try:
        rows = _balance_rows(txn)
        if len(rows) == 1:
            lines = [f"💰 Your Zitch balance is now {rows[0][1]}."]
        else:
            lines = [f"{'' if i else '💰 '}{label}: {value}"
                     for i, (label, value) in enumerate(rows)]
        reply(msisdn, "\n".join([*lines, "", NOT_YOU]).strip())
    except Exception:  # noqa: BLE001
        log.warning("txn_alert_whatsapp_balance_failed txn=%s", txn.pk, exc_info=True)


def _whatsapp_text(txn, icon: str, subject: str, body: str, *, reversal: bool) -> str:
    """The alert as one WhatsApp message, for when there is no receipt picture,
    with each fact said once.

    The body opens with a sentence that repeats the heading ("Transfer
    successful: ₦53.00" twice) and names the other party a second time. Here the
    heading stands alone and the other party gets a single "To:" / "From:" line.
    A reversal keeps its sentence: it is the explanation, not a repeat.
    """
    lines = body.split("\n")
    if reversal or len(lines) < 2:
        return f"{icon} *{subject}*\n\n{body}"
    rest = lines[1:]
    if not any(line.startswith(("To: ", "From: ")) for line in rest):
        meta = _meta(txn)
        who = " ".join(str(meta.get("recipient_name") or meta.get("counterparty")
                           or "").split())[:120]
        if who:
            rest.insert(0, f"{'From' if txn.direction == txn.IN else 'To'}: {who}")
    return f"{icon} *{subject}*\n" + "\n".join(rest)


def _settled_transfer(txn) -> bool:
    """A transfer out that has succeeded: the alert that should carry a receipt."""
    service = str(getattr(txn, "service", "") or "").lower()
    return (txn.direction == txn.OUT and "transfer" in service
            and getattr(txn, "transaction_status", None) == txn.SUCCESS
            and bool(_meta(txn).get("recipient_name")))


def transfer_receipt_rows(txn) -> list:
    """The rows of a sent transfer's receipt, from its ledger row."""
    from whatsapp.router import _sender_rows

    meta = _meta(txn)
    rows = list(_sender_rows(txn.user))
    rows.append(("To", str(meta.get("recipient_name") or "").upper()))
    if meta.get("bank"):
        rows.append(("Bank", str(meta["bank"])))
    if meta.get("account"):
        rows.append(("Account", str(meta["account"])))
    rows.append(("Amount", _money(txn.amount, txn.currency)))
    if meta.get("transfer_fee"):
        fee = Decimal(str(meta["transfer_fee"]))
        rows.append(("Bank fee", _money(fee, txn.currency)))
        rows.append(("Total debited", _money(txn.amount + fee, txn.currency)))
    note = _narration_line(txn).removeprefix("For: ").strip()
    if note:
        rows.append(("Narration", note))
    rows += [("Reference", txn.reference),
             ("Date", _alert_timestamp(txn.created, "%d %b %Y, %I:%M %p"))]
    return rows


def _whatsapp_transfer_image(txn, msisdn: str) -> dict | None:
    """The transfer receipt as an image, for a transfer the chat has not shown one
    for: one that settled after "processing", or one made in the app."""
    try:
        rows = transfer_receipt_rows(txn)
    except Exception:  # noqa: BLE001 - the text alert still goes out
        log.exception("txn_alert_transfer_rows_failed txn=%s", txn.pk)
        return None
    return _whatsapp_receipt_image(txn, msisdn, "Transfer receipt", rows,
                                   f"Zitch-Receipt-{txn.reference}.jpg")


def _whatsapp_credit_image(txn, msisdn: str) -> dict | None:
    """Try an inline credit receipt. Fall back only before delivery or on refusal."""
    try:
        rows = credit_receipt_rows(txn)
    except Exception:  # noqa: BLE001 - the receipt falls back to the bare facts
        log.exception("txn_alert_credit_rows_failed txn=%s", txn.pk)
        rows = [("Amount", _money(txn.amount, txn.currency)), ("Reference", txn.reference),
                ("Date", _alert_timestamp(txn.created, "%d %b %Y, %I:%M %p"))]
    return _whatsapp_receipt_image(txn, msisdn, "Credit received", rows,
                                   "Zitch-Credit.jpg")


def _whatsapp_receipt_image(txn, msisdn: str, title: str, rows: list,
                            filename: str) -> dict | None:
    """Send a receipt as a picture with no text on it, or None to fall back to text."""
    from whatsapp.providers import send_image_media, upload_media, wa_live
    from whatsapp.receipt import render_receipt
    from whatsapp.router import _log_out, _receipt

    if not wa_live():
        return None
    try:
        media = render_receipt(title, rows, txn.reference)
        media_id = upload_media(media, "image/jpeg", filename)
    except Exception:
        log.exception("txn_alert_credit_image_preparation_failed txn=%s", txn.pk)
        return None
    if not media_id:
        log.warning("txn_alert_credit_image_upload_failed txn=%s", txn.pk)
        return None

    result = send_image_media(msisdn, media_id)
    said = _receipt(title, rows)        # the chat log keeps what the picture says
    if result.get("success") or _window_closed(result):
        _log_out(msisdn, said, result)
        return result
    if result.get("uncertain") is False and result.get("retryable") is not True:
        log.warning("txn_alert_credit_image_refused txn=%s code=%s", txn.pk, result.get("error_code"))
        return None
    _log_out(msisdn, said, result)
    return result


#: Meta error codes that mean WhatsApp's 24-hour customer-service window has
#: closed, so the free-form text was refused and only a template can reach the
#: customer. 131047 is the Cloud API "re-engagement message" code; 470 is the
#: older Graph code for the same condition, still returned by some versions.
_WINDOW_CLOSED_CODES = frozenset({131047, 470})


def _window_closed(result) -> bool:
    """True when a send was refused specifically for being outside the 24-hour
    window. `error_code` is Meta's int, but `_message_result` can fall back to an
    HTTP status or the string "provider_error", so coerce defensively."""
    try:
        return int((result or {}).get("error_code")) in _WINDOW_CLOSED_CODES
    except (TypeError, ValueError):
        return False


#: How long after the customer's last message free-form text still lands. Meta's
#: window is 24 hours; the margin leaves room for the send itself.
SERVICE_WINDOW = timedelta(hours=23, minutes=45)


def whatsapp_window_open(msisdn: str) -> bool:
    """Whether this customer wrote to us recently enough for free-form text.

    Read from the inbound audit log, which records every message they send.
    Wrong only in the safe direction: with no row to go on the window counts as
    closed, and a template sent inside an open window is still delivered."""
    from whatsapp.models import WaMessageLog

    return bool(msisdn) and WaMessageLog.objects.filter(
        msisdn=msisdn, direction=WaMessageLog.IN,
        created__gte=timezone.now() - SERVICE_WINDOW).exists()


def _active_msisdn(user_id) -> str:
    from whatsapp.models import WhatsAppLink

    return (WhatsAppLink.objects.filter(user_id=user_id, status=WhatsAppLink.ACTIVE)
            .exclude(wa_msisdn="").values_list("wa_msisdn", flat=True).first() or "")


def _whatsapp_template_due(user_id, error_code) -> bool:
    """Whether a WhatsApp retry has to go as the template, not free-form text.

    Always after a window-closed refusal. Also after any other failure Meta
    reported once it had accepted the send, while the customer still has not
    written in the window: that send was most often the template itself (a
    132000 parameter refusal, a paused template), and dropping back to text
    would only fail with 131047, reopen as a window refusal and send the
    template again, bouncing between the two until the tries ran out."""
    if error_code == WINDOW_CLOSED:
        return True
    if not str(error_code or "").startswith(DELIVERY_FAILED):
        return False
    msisdn = _active_msisdn(user_id)
    return bool(msisdn) and not whatsapp_window_open(msisdn)


def _oneline(text) -> str:
    """One-line form for a WhatsApp template parameter.

    Meta rejects a template variable that contains a newline, a tab, or four or
    more consecutive spaces, so every value substituted into the alert template
    is flattened first. Whitespace is collapsed rather than merely stripped, so a
    name or narration carrying an embedded newline cannot slip a rejection
    through and silently drop the whole alert."""
    return " ".join(str(text or "").split())


def _whatsapp_template_summary(txn, *, reversal: bool) -> str:
    """The single-line headline for the template's ``{{1}}``.

    Carries the same facts the free-form alert leads with — direction, amount,
    counterparty, resulting balance — flattened onto one line, because a template
    variable cannot hold the line breaks the free-form body uses.
    """
    credit = reversal or txn.direction == txn.IN
    amount = _money(txn.amount, txn.currency)
    counterparty = _meta(txn).get("recipient_name") or _meta(txn).get("counterparty") or ""
    if reversal:
        where = f" to {counterparty}" if counterparty else ""
        summary = f"Reversal: {amount}{where} returned to your Zitch account."
    else:
        word = "Credit" if credit else "Debit"
        where = f" {'from' if credit else 'to'} {counterparty}" if counterparty else ""
        summary = f"{word} of {amount}{where} on your Zitch account."
    for label, value in _balance_rows(txn):
        summary += f" {label}: {value}."
    return _oneline(summary)


def _whatsapp_alert_via_template(txn, msisdn: str, *, reversal: bool = False):
    """Deliver the alert through the pre-approved UTILITY template.

    A template is the only message WhatsApp will send outside the 24-hour window,
    so this is the fallback ``_whatsapp_alert`` reaches for when the free-form
    send is refused. Two body variables, both single-line: ``{{1}}`` the summary,
    ``{{2}}`` the reference (see ``WHATSAPP["TXN_ALERT_TEMPLATE"]`` and
    ``docs/whatsapp-production-operations.md`` for the exact template to create and approve).
    A blank template name disables the fallback — in-window free-form still works.

    Best-effort, like every other leg: a refused or unconfigured template is
    logged with the fix and never raised, so it cannot break the ledger write
    that triggered the alert. Returns the bounded provider outcome.
    """
    return send_alert_template(msisdn, _whatsapp_template_summary(txn, reversal=reversal),
                               txn.reference, log_ref=txn.reference)


def send_alert_template(msisdn: str, summary: str, reference: str, *, log_ref: str = ""):
    """Send ``{{1}}`` summary and ``{{2}}`` reference through the alert template.

    The approved body reads "Zitch: {{1}}" then "Ref {{2}} — open the Zitch app
    for full details. Not you? Contact Zitch support immediately." It is the
    only UTILITY template on the account, so every message that has to reach a
    customer outside the 24-hour window goes through it: transaction alerts and
    the customer notices in ``wallet.notices``. A failed result is marked
    ``template`` so the outbox retries it as the template again.
    """
    cfg = getattr(settings, "WHATSAPP", {}) or {}
    template = str(cfg.get("TXN_ALERT_TEMPLATE") or "").strip()
    if not template:
        return {"success": False, "not_dispatched": True, "code": "template_unconfigured"}
    lang = str(cfg.get("TXN_ALERT_TEMPLATE_LANG") or "en_US").strip() or "en_US"
    from whatsapp.router import reply_template

    result = reply_template(msisdn, template, [_oneline(summary), _oneline(reference)], lang=lang)
    if isinstance(result, dict) and result.get("success") is True:
        log.info("txn_alert_whatsapp_template_sent ref=%s template=%s", log_ref, template)
        return result
    log.warning(
        "txn_alert_whatsapp_template_not_delivered ref=%s template=%s code=%s — the "
        "out-of-window fallback needs a two-variable UTILITY template named %r, APPROVED in "
        "WhatsApp Manager (see docs/whatsapp-production-operations.md); set WHATSAPP_TXN_ALERT_TEMPLATE to "
        "rename it, or blank to disable the fallback",
        log_ref, template, (result or {}).get("error_code"), template)
    return {**result, "template": True} if isinstance(result, dict) else result


def mark_awaiting_settlement(txn) -> None:
    """Record that the WhatsApp chat could only tell the customer "processing".

    The channel de-dupe above rests on one assumption: that the chat already
    announced the outcome. That holds for a transfer or purchase which settled
    synchronously — the chat sent a receipt and a balance line. It does NOT hold
    for a row that came back PENDING: the chat said "⏳ … is processing", the row
    settles minutes later out of band (a payout webhook, the reconciler), and the
    settlement save is the ONLY moment an alert could fire. Suppressed there, the
    last thing the customer ever heard about their money was "processing" —
    strictly worse than the duplicate the de-dupe exists to prevent.

    Merges onto what is in the DB rather than the in-memory copy, for the same
    reason `_defer` does: `meta` carries provider payload another writer may have
    added since this instance was loaded.
    """
    from .models import Transaction

    terminal_status = None
    with db_transaction.atomic():
        row = (Transaction.objects.select_for_update()
               .filter(pk=txn.pk).first())
        if row is None:
            return
        merged = dict(_meta(row))
        if merged.get("wa_awaiting_settlement"):
            return
        merged["wa_awaiting_settlement"] = True
        # The row lock serializes this merge with settlement writes, preserving
        # provider metadata and ensuring the terminal save sees the marker.
        Transaction.objects.filter(pk=txn.pk).update(meta=merged)
        terminal_status = row.transaction_status

    # A bank response can settle between the provider call and this marker. In
    # that case the post-save signal may already have run without knowing that
    # the customer only heard "processing". Repair the terminal outcome now,
    # using the same durable claims as the normal signal path.
    if terminal_status == Transaction.FAILED:
        _defer(txn, "reversal_alerted", reversal=True)
    elif terminal_status == Transaction.SUCCESS:
        _defer(txn, "whatsapp_alerted", reversal=False, whatsapp_only=True)


def _meta(txn) -> dict:
    """`meta` is a free-form JSONField, so a caller can and does put a bare string
    in it. This runs on every ledger write — it must not be the thing that raises."""
    value = getattr(txn, "meta", None)
    return value if isinstance(value, dict) else {}


@receiver(post_save, sender="wallet.Transaction", dispatch_uid="wallet_txn_alert")
def _alert_on_settled_transaction(sender, instance, **kwargs):
    # Callers often set only transaction_status on an instance whose `meta` was
    # loaded before mark_awaiting_settlement merged the provider response. Read
    # the database row so the pending marker and alert claims are authoritative.
    from .models import Transaction

    txn = Transaction.objects.filter(pk=instance.pk).first() or instance
    if _silent_transaction(txn):
        return

    # A reversal does not create a ledger row — `refund` and the disbursement
    # webhook flip the existing one to Failed and credit the balance back. So a
    # debit that settled and later reversed would alert once, saying money left,
    # and never say it came back. That is worse than not alerting at all.
    if txn.transaction_status == txn.FAILED:
        # "was this row already announced?" is answered against the DB inside
        # _fire, not here: the flag is written with .update(), so the in-memory
        # instance the caller is holding never sees it and would always say no.
        requires = "" if _meta(txn).get("wa_awaiting_settlement") else "alerted"
        _defer(txn, "reversal_alerted", reversal=True, requires=requires)
        return

    if txn.transaction_status != txn.SUCCESS:
        return
    _defer(txn, "alerted", reversal=False)


def _whatsapp_retry_due(txn, *, reversal: bool = False) -> bool:
    """Whether a terminal row still owes a WhatsApp transaction alert."""
    if not _alerts_on("whatsapp"):
        return False
    if reversal:
        return True
    meta = _meta(txn)
    if meta.get("channel") == "whatsapp" and not meta.get("wa_awaiting_settlement"):
        return False
    return True


def retry_pending_whatsapp_alerts(*, since=None, limit: int = 50) -> int:
    """Resume the bounded notification outbox from the existing worker hook.

    Every enabled channel now has independent durable state. Historical boolean
    claims carry no acceptance evidence and are not replayed or marked delivered.
    Expired preparation is safe to resume; expired dispatch needs review.
    """
    return sum(_dispatch_alert(pk) for pk in pending_alert_delivery_ids(limit=limit))


def pending_alert_delivery_ids(*, limit, exclude=()):
    from .models import TransactionAlertDelivery
    from django.db.models import F, Q

    now = timezone.now()
    due = Q(state__in=(TransactionAlertDelivery.READY, TransactionAlertDelivery.RETRY)) & (
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
    stale = Q(state__in=(TransactionAlertDelivery.PREPARING, TransactionAlertDelivery.DISPATCHING),
              lease_expires_at__lte=now)
    # Fresh work has no next-attempt time and goes first. A long-lived missing
    # contact/route must not monopolize each bounded sweep and starve new alerts.
    qs = TransactionAlertDelivery.objects.filter(due | stale).exclude(pk__in=exclude).order_by(
        F("next_attempt_at").asc(nulls_first=True), "created", "pk")
    # Enqueued jobs stay owed even when the transaction ages outside the worker's
    # lookback. `since` is retained for API compatibility, not used to drop work.
    return list(qs.values_list("pk", flat=True)[:max(0, int(limit or 0))])


#: Sends per alert before it is given up and reported. With the capped backoff
#: below that is about 85 minutes of trying: long enough to ride out a provider
#: incident or a token rotation, where five tries used to run out in fifteen.
MAX_ALERT_ATTEMPTS = 12
#: How long a claimed alert is left to the worker that claimed it. A worker that is
#: still sending renews its claim every LEASE_RENEW_SECONDS; one that was killed does
#: not, and the alert is sent again. It was a flat five minutes, which is how long a
#: customer waited on 28 December 2026 for an alert its worker had died on.
ALERT_LEASE = timedelta(seconds=30)
LEASE_RENEW_SECONDS = 8
#: A send still running after this long has hung. Its claim is left to run out.
LONGEST_SEND_SECONDS = 300
#: The longest wait between two tries of one alert.
MAX_ALERT_BACKOFF = timedelta(minutes=10)
#: How long to wait before re-sending an alert whose first send ended without a
#: clear answer (a timeout, a 5xx), in case the provider did take it.
UNKNOWN_OUTCOME_WAIT = timedelta(seconds=90)
#: Contact routes that a customer may add later but usually never does. An alert
#: waiting on one of them is dropped after this long instead of being re-checked
#: every minute forever, ahead of alerts that can be sent.
ROUTE_WAIT = timedelta(minutes=30)
_CONTACT_ROUTE_REASONS = frozenset({"email_unverified", "phone_unverified", "no_push_device",
                                    "no_active_link"})
#: A channel switched on but not set up (no SMS provider, no WhatsApp keys or
#: template). Its alerts wait this long for the setup to be fixed, then are
#: dropped: an alert sent days late is noise, and a pile that never sends is
#: re-checked every minute ahead of nothing.
CHANNEL_SETUP_WAIT = timedelta(hours=6)


def _retry_delay(attempts: int) -> timedelta:
    return min(timedelta(seconds=60 * 2 ** max(0, attempts - 1)), MAX_ALERT_BACKOFF)


def _enqueue_alert(txn_pk, *, reversal=False, requires="", whatsapp_only=False):
    """Persist channels inside the ledger transaction, before on_commit sends."""
    from .models import Transaction, TransactionAlertDelivery

    with db_transaction.atomic():
        txn = Transaction.objects.select_for_update().filter(pk=txn_pk).first()
        if txn is None or _silent_transaction(txn):
            return []
        meta = _meta(txn)
        if requires and not meta.get(requires) and not txn.alert_deliveries.filter(reversal=False).exists():
            return []
        if ((reversal and txn.transaction_status != txn.FAILED)
                or (not reversal and txn.transaction_status != txn.SUCCESS)):
            return []
        marker = "reversal_alerted" if reversal else "alerted"
        legacy_event = bool(meta.get(marker)) and not txn.alert_deliveries.filter(reversal=reversal).exists()
        channels = ("whatsapp",) if whatsapp_only else ("email", "sms", "push", "whatsapp")
        ids = []
        for channel in channels:
            if not _alerts_on(channel) or (channel == "whatsapp" and not _whatsapp_retry_due(txn, reversal=reversal)):
                continue
            # An old pre-send flag cannot prove acceptance or non-delivery. Surface
            # it for review rather than retroactively claiming a successful send.
            legacy = legacy_event or bool(meta.get(_whatsapp_claim_flag(reversal)) if channel == "whatsapp"
                                          else meta.get(marker))
            delivery, _created = TransactionAlertDelivery.objects.get_or_create(
                transaction=txn, reversal=reversal, channel=channel,
                defaults={"state": TransactionAlertDelivery.REVIEW if legacy else TransactionAlertDelivery.READY,
                          "error_code": "legacy_delivery_unknown" if legacy else ""},
            )
            ids.append(delivery.pk)
        merged = dict(meta)
        merged[marker] = True  # Event queued, not proof any channel accepted it.
        Transaction.objects.filter(pk=txn.pk).update(meta=merged)
        return ids


def _channel_available(txn, channel, *, reversal=False):
    """No dispatch/attempt is spent while a route or proved contact is absent."""
    from utility.providers import email_live, sms_live
    from whatsapp.models import WhatsAppLink
    from whatsapp.providers import wa_live

    local = settings.DEBUG or getattr(settings, "TESTING", False)
    if not _alerts_on(channel):
        return "channel_disabled"
    if channel == "email" and (not txn.user.email or not txn.user.email_verified):
        return "email_unverified"
    if channel == "sms" and (not txn.user.phone or not txn.user.phone_verified):
        return "phone_unverified"
    if not local and channel == "email" and not email_live():
        return "email_unconfigured"
    if not local and channel == "sms" and not sms_live():
        return "sms_unconfigured"
    if channel == "whatsapp":
        if not _whatsapp_retry_due(txn, reversal=reversal):
            return "chat_already_announced"
        if not WhatsAppLink.objects.filter(user_id=txn.user_id, status=WhatsAppLink.ACTIVE).exists():
            return "no_active_link"
        if not local and not wa_live():
            return "whatsapp_unconfigured"
    if channel == "push" and not txn.user.push_devices.filter(enabled=True).exists():
        return "no_push_device"
    return ""


def _prepare_alert(pk):
    from .models import TransactionAlertDelivery

    now = timezone.now()
    with db_transaction.atomic():
        # Enqueue takes ledger -> outbox locks. Lock only this outbox row while
        # reading the joined ledger/user, never acquire the inverse order.
        row = (TransactionAlertDelivery.objects.select_for_update(of=("self",))
               .select_related("transaction__user", "notice__user").filter(pk=pk).first())
        if row is None or row.state in (row.ACCEPTED, row.REVIEW, row.EXHAUSTED, row.SKIPPED):
            return None
        if row.state == row.DISPATCHING:
            if row.lease_expires_at and row.lease_expires_at <= now:
                # The process that claimed this send went away mid-dispatch: a
                # deploy, a restart or a crash. This used to park the row for
                # review, where nothing ever retried it, and on 14 November 2026
                # all nine alerts for three deposits were dropped that way when a
                # deploy restarted the worker one second after the credit.
                #
                # A customer who is never told about money is worse off than one
                # told twice, so the send is retried. Only a process that died
                # after the provider accepted the message, and before recording
                # it, can produce a duplicate. The attempt cap still applies.
                exhausted = row.attempts >= MAX_ALERT_ATTEMPTS
                row.state = row.EXHAUSTED if exhausted else row.RETRY
                row.error_code = "dispatch_lease_expired"
                row.next_attempt_at = None if exhausted else now
                row.lease_expires_at = None
                row.save(update_fields=["state", "error_code", "next_attempt_at", "lease_expires_at",
                                        "updated"])
                log.warning("txn_alert_redispatch delivery=%s channel=%s attempts=%s state=%s "
                            "reason=dispatch_lease_expired", row.pk, row.channel, row.attempts, row.state)
                if exhausted:
                    db_transaction.on_commit(
                        lambda: _report_alert_attention(row.channel, row.EXHAUSTED, "dispatch_lease_expired"))
            return None
        if row.state == row.PREPARING and row.lease_expires_at and row.lease_expires_at > now:
            return None
        if row.next_attempt_at and row.next_attempt_at > now:
            return None
        txn = row.transaction
        if row.notice_id is not None:
            # A customer notice, not a ledger movement (wallet.notices): its own
            # route and "still owed?" check, then the same retry rules below.
            from .notices import NOTICE_SKIP_REASONS, notice_unavailable

            reason = notice_unavailable(row)
            if reason in NOTICE_SKIP_REASONS:
                row.state, row.error_code = row.SKIPPED, reason
                row.save(update_fields=["state", "error_code", "updated"])
                return None
        elif (_silent_transaction(txn) or (row.reversal and txn.transaction_status != txn.FAILED)
                or (not row.reversal and txn.transaction_status != txn.SUCCESS)):
            row.state, row.error_code = row.SKIPPED, "outcome_changed"
            row.save(update_fields=["state", "error_code", "updated"])
            return None
        else:
            # A terminal ledger flag can coexist with a disputed outcome.
            # Leave the alert due for a later sweep without spending a send attempt.
            from .review_state import transaction_review_map

            reason = ("transaction_under_review" if txn.pk in transaction_review_map([txn])
                      else _channel_available(txn, row.channel, reversal=row.reversal))
        if (row.channel == "whatsapp" and row.error_code == "template_unconfigured"
                and not (getattr(settings, "WHATSAPP", {}) or {}).get("TXN_ALERT_TEMPLATE")):
            reason = "template_unconfigured"
        if reason == "channel_disabled" or (
                reason and reason.endswith("_unconfigured")
                and row.created <= now - CHANNEL_SETUP_WAIT):
            # Switched off (TXN_ALERTS_SMS=false and the like): the operator chose
            # not to send these, so they are dropped now, not re-checked forever.
            row.state, row.error_code = row.SKIPPED, reason
            row.save(update_fields=["state", "error_code", "updated"])
            return None
        if reason and reason in _CONTACT_ROUTE_REASONS and row.created <= now - ROUTE_WAIT:
            # Nothing to send it to: no verified email, no push device, no linked
            # chat. Dropped rather than re-checked every minute forever, where a
            # growing pile of these sorts ahead of alerts that can be sent.
            row.state, row.error_code = row.SKIPPED, reason
            row.save(update_fields=["state", "error_code", "updated"])
            return None
        if reason:
            first_failure = row.error_code != reason
            row.state, row.error_code = row.READY, reason
            row.next_attempt_at = now + timedelta(seconds=60)
            row.save(update_fields=["state", "error_code", "next_attempt_at", "updated"])
            if first_failure and reason.endswith("_unconfigured"):
                db_transaction.on_commit(lambda: _report_alert_route_unavailable(reason))
            return None
        if row.attempts >= MAX_ALERT_ATTEMPTS:
            row.state, row.error_code = row.EXHAUSTED, "retry_limit"
            row.save(update_fields=["state", "error_code", "updated"])
            return None
        previous_state, previous_token = row.state, row.claim_token
        token = secrets.token_hex(32)
        # Conditional update closes the weaker-database race as well as the
        # production row lock. Only this token can cross the dispatch boundary.
        changed = TransactionAlertDelivery.objects.filter(
            pk=row.pk, state=previous_state, claim_token=previous_token,
        ).update(state=row.PREPARING, claim_token=token,
                 lease_expires_at=now + ALERT_LEASE, updated=now)
        if not changed:
            return None
        row.state, row.claim_token = row.PREPARING, token
        return row


def _send_alert_channel(row):
    from utility.providers import send_email, send_sms

    if row.notice_id is not None:
        from .notices import send_notice

        return send_notice(row)
    txn = row.transaction
    if row.channel == "whatsapp" and _whatsapp_template_due(txn.user_id, row.error_code):
        return _whatsapp_template_for_owner(txn, reversal=row.reversal)
    subject, body = _describe(txn, reversal=row.reversal)
    if row.channel == "email":
        return send_email(
            txn.user.email, subject, body,
            html=_email_alert_html(txn, reversal=row.reversal),
            attachments=_email_receipt_attachments(txn, reversal=row.reversal),
        )
    if row.channel == "sms":
        return send_sms(txn.user.phone, _sms_alert(txn, reversal=row.reversal))
    if row.channel == "push":
        return _push_alert(txn, subject)
    return _deliver_claimed_whatsapp_alert(txn, reversal=row.reversal)


#: error_code of a WhatsApp alert Meta accepted and later failed because the
#: customer's 24-hour window had closed: the next try goes as the template.
WINDOW_CLOSED = "window_closed"
#: error_code prefix of one Meta accepted and later failed for any other reason.
DELIVERY_FAILED = "delivery_failed_"


def _whatsapp_template_for_owner(txn, *, reversal=False):
    from whatsapp.models import WhatsAppLink

    link = WhatsAppLink.objects.filter(user=txn.user, status=WhatsAppLink.ACTIVE).first()
    if link is None:
        return {"success": False, "not_dispatched": True, "code": "no_active_link"}
    return _whatsapp_alert_via_template(txn, link.wa_msisdn, reversal=reversal)


def confirm_whatsapp_delivery(message_id: str) -> bool:
    """A delivery/read supersedes a refusal for the same send, up to dispatch."""
    from .models import TransactionAlertDelivery as Delivery

    if not message_id or len(message_id) > 128:
        return False
    now = timezone.now()
    # The conditional transition also prevents an already prepared retry from
    # crossing the dispatch boundary. Never cancel an unrelated/newer attempt.
    changed = Delivery.objects.filter(
        channel="whatsapp", provider_reference=message_id, delivery_confirmed_at__isnull=True,
        state__in=(Delivery.ACCEPTED, Delivery.RETRY, Delivery.PREPARING, Delivery.EXHAUSTED),
    ).update(state=Delivery.ACCEPTED, delivery_confirmed_at=now, error_code="",
             next_attempt_at=None, lease_expires_at=None, updated=now)
    return bool(changed)


def whatsapp_alert_failed(message_id: str, error_code=None) -> bool:
    """Meta accepted a WhatsApp alert and then reported it undelivered.

    The send API answers 200 with a message id even when the customer's 24-hour
    service window has closed; the refusal (131047) arrives later on the status
    webhook. The alert was recorded ACCEPTED and the template fallback never ran,
    so a customer who had not written to us in a day was never told about their
    money. Such an alert is reopened: sent as the template straight away when the
    window had closed, and retried as usual for any other failure — as the
    template again while the window is still closed (`_whatsapp_template_due`).
    """
    from .models import TransactionAlertDelivery

    if not message_id:
        return False
    try:
        code = int(error_code)
    except (TypeError, ValueError):
        code = None
    now = timezone.now()
    window = code in _WINDOW_CLOSED_CODES
    billing = code in _BILLING_CODES
    if window:
        wait = timedelta(0)
    elif billing:
        # Every paid template fails the same way until someone fixes the
        # account's payment method, so a try a minute only spends the retries.
        # The alert goes sooner if the customer writes in and the free window
        # opens (`release_window_alerts`).
        wait = MAX_ALERT_BACKOFF
    else:
        wait = timedelta(seconds=60)
    changed = TransactionAlertDelivery.objects.filter(
        channel="whatsapp", provider_reference=str(message_id),
        state=TransactionAlertDelivery.ACCEPTED, delivery_confirmed_at__isnull=True,
    ).update(state=TransactionAlertDelivery.RETRY,
             error_code=WINDOW_CLOSED if window else f"{DELIVERY_FAILED}{code or 'unknown'}"[:64],
             next_attempt_at=now + wait, updated=now)
    if changed:
        log.warning("txn_alert_delivery_failed_after_acceptance code=%s window_closed=%s",
                    code, window)
    return bool(changed)


#: Meta codes for a message refused because of the WhatsApp Business account's
#: payment method. Free-form replies inside the 24-hour window still go; every
#: paid template (alerts to customers who have not written in a day) does not.
#: The operator is emailed about it by whatsapp.delivery_watch, for every message.
_BILLING_CODES = frozenset({131042})


def release_window_alerts(msisdn: str) -> int:
    """The customer just wrote to us, so their 24-hour window is open again.

    A WhatsApp alert held back because the window was closed, or because Meta
    refused the paid template, can go now as a free message instead of waiting
    out its backoff. Best-effort: it never breaks the inbound message."""
    from django.db.models import Q

    from whatsapp.models import WhatsAppLink
    from .models import TransactionAlertDelivery

    if not msisdn:
        return 0
    try:
        users = list(WhatsAppLink.objects.filter(wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE)
                     .values_list("user_id", flat=True)[:5])
        if not users:
            return 0
        now = timezone.now()
        return TransactionAlertDelivery.objects.filter(
            Q(transaction__user_id__in=users) | Q(notice__user_id__in=users),
            channel="whatsapp", state=TransactionAlertDelivery.RETRY,
            next_attempt_at__gt=now,
        ).filter(Q(error_code=WINDOW_CLOSED) | Q(error_code__startswith=DELIVERY_FAILED)
                 ).update(next_attempt_at=now, updated=now)
    except Exception:  # noqa: BLE001
        log.warning("txn_alert_window_release_failed")
        return 0


def _report_alert_route_unavailable(reason):
    from django.core.cache import cache
    from utility.alerts import alert

    try:
        if cache.add(f"transaction-alert-route:{reason}", True, timeout=3600):
            alert("Transaction alerts are queued because a delivery route is unconfigured",
                  reason=reason)
    except Exception:
        log.warning("txn_alert_route_unavailable reason=%s", reason)


def _renew_lease(row) -> bool:
    """Claim the alert for a little longer. False when it is no longer ours to send."""
    from .models import TransactionAlertDelivery

    now = timezone.now()
    return bool(TransactionAlertDelivery.objects.filter(
        pk=row.pk, state=row.DISPATCHING, claim_token=row.claim_token,
    ).update(lease_expires_at=now + ALERT_LEASE, updated=now))


@contextmanager
def _claim_kept(row):
    """Renew the claim on `row` for as long as this process is busy sending it."""
    done = threading.Event()

    def renew():
        give_up = monotonic() + LONGEST_SEND_SECONDS
        try:
            while not done.wait(LEASE_RENEW_SECONDS) and monotonic() < give_up:
                try:
                    if not _renew_lease(row):
                        return
                except Exception:  # noqa: BLE001 - the next renewal tries again
                    log.warning("txn_alert_renew_failed delivery=%s", row.pk)
        finally:
            connections.close_all()

    keeper = threading.Thread(target=renew, name="alert-claim", daemon=True)
    keeper.start()
    try:
        yield
    finally:
        done.set()
        keeper.join(timeout=1)


def _dispatch_alert(pk):
    from .models import TransactionAlertDelivery

    row = _prepare_alert(pk)
    if row is None:
        return False
    now = timezone.now()
    started = monotonic()
    if not TransactionAlertDelivery.objects.filter(
            pk=row.pk, state=row.PREPARING, claim_token=row.claim_token,
    ).update(state=row.DISPATCHING, attempts=row.attempts + 1,
             lease_expires_at=now + ALERT_LEASE, updated=now):
        return False
    row.attempts += 1
    try:
        with _claim_kept(row):
            result = _send_alert_channel(row)
    except Exception:
        # An exception after the persisted boundary cannot prove non-delivery.
        result = {"success": False, "uncertain": True, "code": "dispatch_exception"}
    accepted = _finish_alert(row, result)
    if accepted:
        log.info("txn_alert_accepted delivery=%s channel=%s queue_ms=%d dispatch_ms=%d",
                 row.pk, row.channel, (now - row.created).total_seconds() * 1000,
                 (monotonic() - started) * 1000)
    if accepted and row.channel == "whatsapp" and row.transaction_id is not None:
        _set_accepted_whatsapp_flag(row.transaction_id, row.reversal)
    return accepted


def _finish_alert(row, result):
    from .models import TransactionAlertDelivery

    # bool results exist only in legacy test doubles. Real rails return bounded
    # outcome dictionaries; unknown/malformed results require review.
    if result is True:
        result = {"success": True}
    elif result is False:
        result = {"success": False, "uncertain": False}
    result = result if isinstance(result, dict) else {}
    now = timezone.now()
    raw = result.get("raw") if isinstance(result.get("raw"), dict) else {}
    reference = result.get("message_id") or raw.get("id", "")
    if not isinstance(reference, str):
        reference = ""
    accepted = result.get("success") is True and result.get("uncertain") is not True
    missing_acceptance_id = (accepted and row.channel in ("email", "sms", "whatsapp")
                             and not reference.strip()
                             and not (settings.DEBUG or getattr(settings, "TESTING", False)))
    if missing_acceptance_id:
        accepted = False
    undispatched = result.get("not_dispatched") is True or (
        result.get("mock") and not (settings.DEBUG or getattr(settings, "TESTING", False)))
    refused = (result.get("uncertain") is not True
               and (result.get("uncertain") is False or result.get("retryable") is True
                    or bool(result.get("error_code"))))
    exhausted = row.attempts >= MAX_ALERT_ATTEMPTS
    if undispatched:
        state, reason = row.READY, str(result.get("code") or "route_unavailable")[:64]
        next_attempt = now + timedelta(seconds=60)
    elif accepted:
        state, reason, next_attempt = row.ACCEPTED, "", None
    elif missing_acceptance_id:
        # "Accepted" with no message id is a provider integration answering
        # wrongly, the same way every time. Retrying it would repeat the alert on
        # every try, so a person looks at it.
        state, reason, next_attempt = row.REVIEW, "dispatch_outcome_unknown", None
    elif exhausted:
        state, reason, next_attempt = row.EXHAUSTED, "retry_limit", None
    elif refused:
        state, reason, next_attempt = row.RETRY, "provider_refused", now + _retry_delay(row.attempts)
    else:
        # No clear answer: a timeout, a dropped connection, a 5xx. The provider
        # may or may not have taken it. This used to park the alert for review,
        # where nothing sent it again, so one Meta 5xx was a customer never told
        # about their money. It is sent again after a wait instead: an alert that
        # arrives twice is better than one that never arrives.
        state, reason = row.RETRY, "outcome_unknown"
        next_attempt = now + max(UNKNOWN_OUTCOME_WAIT, _retry_delay(row.attempts))
    if state == row.RETRY and result.get("template") is True:
        # The template itself failed. It was sent because the window is closed,
        # so the next try is the template again, after the same wait: free-form
        # text there would only fail with 131047 and bounce back.
        reason = WINDOW_CLOSED
    # A very slow accepted response can resolve our expired-dispatch review only
    # while it still carries the exact winning token. No new sender can claim it.
    changed = TransactionAlertDelivery.objects.filter(
        pk=row.pk, claim_token=row.claim_token, state__in=(row.DISPATCHING, row.REVIEW),
    ).update(state=state, error_code=reason, provider_reference=reference[:128],
             next_attempt_at=next_attempt, lease_expires_at=None,
             attempts=max(0, row.attempts - 1) if undispatched else row.attempts, updated=now)
    if changed and state in (row.REVIEW, row.EXHAUSTED):
        log.warning("txn_alert_attention delivery=%s channel=%s state=%s reason=%s", row.pk, row.channel, state, reason)
        _report_alert_attention(row.channel, state, reason)
    return bool(changed and state == row.ACCEPTED)


def _report_alert_attention(channel, state, reason):
    """Tell the operator, at most once an hour per channel and reason, that a
    transaction alert stopped short of the customer and needs a person.

    These rows are not retried on their own (the outcome is unknown, or the
    retries ran out), so a log line nobody reads is how a customer goes without
    an alert for good. ``requeue_transaction_alerts`` sends them again.
    """
    from django.core.cache import cache
    from utility.alerts import alert

    try:
        if cache.add(f"transaction-alert-attention:{channel}:{state}:{reason}", True, timeout=3600):
            alert("A transaction alert did not reach the customer and needs review; "
                  "run requeue_transaction_alerts to send it again",
                  level="error", channel=channel, state=state, reason=reason)
    except Exception:  # noqa: BLE001 - the warning log above already records it
        log.warning("txn_alert_attention_report_failed channel=%s state=%s", channel, state)


def _set_accepted_whatsapp_flag(txn_pk, reversal):
    from .models import Transaction

    # The outbox already committed acceptance. This compatibility mirror is
    # deliberately separate: never take ledger -> outbox locks in reverse order.
    with db_transaction.atomic():
        txn = Transaction.objects.select_for_update().filter(pk=txn_pk).first()
        if txn:
            merged = dict(_meta(txn))
            merged[_whatsapp_claim_flag(reversal)] = True
            Transaction.objects.filter(pk=txn.pk).update(meta=merged)


def _defer(txn, flag: str, *, reversal: bool, requires: str = "",
           whatsapp_only: bool = False) -> None:
    """Queue durable channels, then dispatch after the ledger commits.

    `requires` accepts prior queued debit state or its legacy marker so an
    already announced debit can receive a distinct reversal notice.
    """

    deliveries = _enqueue_alert(txn.pk, reversal=reversal, requires=requires, whatsapp_only=whatsapp_only)

    # The durable outbox is already part of the ledger commit. An on_commit
    # callback still executes on the request/interactive WhatsApp thread; serial
    # email/SMS/Meta timeouts there could hide a committed payment from its user.
    # Production delivery belongs to the existing background worker sweep.
    if not settings.DEBUG and not getattr(settings, "TESTING", False):
        return

    def _fire():
        try:
            for delivery_pk in deliveries:
                _dispatch_alert(delivery_pk)
        except Exception:  # noqa: BLE001 — an alert must never break a payment
            log.warning("txn_alert_callback_failed ref=%s flag=%s", txn.reference, flag)

    db_transaction.on_commit(_fire)


#: Nigerian bank alerts all follow one shape, and customers read them by
#: position rather than by reading them: direction and amount on line one, the
#: masked account, the description, the balance, the timestamp. Matching it
#: means a Zitch alert is scanned the same way as the one from their bank
#: sitting directly above it, instead of asking them to learn a second format.
_SMS_MAX = 160          # one GSM-7 segment; a multi-part alert costs multiples


def _sms_money(amount, currency: str = "NGN") -> str:
    """Amounts for SMS, written the way the bank writes them: "NGN 4,300.00".

    Not cosmetic. "₦" is outside GSM-7, and one character outside it forces the
    ENTIRE message into UCS-2, where a segment is 70 characters rather than 160
    — so a single naira sign turns every alert into two billable messages. This
    is very likely why the bank's own alerts spell out NGN.
    """
    return f"{currency} {amount:,.2f}"


def _mask_account(number: str) -> str:
    """0228565772 -> 0228****72, the masking the bank's own alerts use."""
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())
    if len(digits) < 6:
        return digits or "—"
    return f"{digits[:4]}****{digits[-2:]}"


def _transaction_account_number(txn) -> str:
    """Resolve this movement's account without relabelling historical funds."""
    from .models import BillFundingBinding, RetiredFundingArchive, Wallet
    from .funding_holds import transaction_has_funding_hold
    from .partnership import partnership_account_number

    try:
        if (transaction_has_funding_hold(txn)
                or RetiredFundingArchive.objects.filter(transaction_id=txn.pk).exists()):
            return ""
        binding = BillFundingBinding.objects.filter(transaction_id=txn.pk).first()
        if binding is not None:
            if txn.direction != txn.OUT or txn.currency != "NGN":
                return ""
            number = binding.source_account
        else:
            number = Wallet.objects.filter(user_id=txn.user_id).values_list("account_number", flat=True).first()
        return number if partnership_account_number(number) else ""
    except Exception:  # noqa: BLE001 — omit unknown provenance; never guess a funding account
        return ""


def _sms_alert(txn, *, reversal: bool = False) -> str:
    """The alert in the bank's own format.

    A reversal is a CR whatever the row's direction says — the customer is being
    given money back, and calling it a debit because the original was one would
    be the single most alarming way to phrase good news.
    """
    from .services import customer_funding_account, get_or_create_wallet, wallet_balance_payload

    credit = reversal or txn.direction == txn.IN
    balance_label = "Bal"
    try:
        wallet = get_or_create_wallet(txn.user)
        balances = wallet_balance_payload(txn.user, wallet=wallet)
        balance = _sms_money(balances["available_balance"])
        if balances["available_balance"] != balances["balance"] or balances["historical_balance"]:
            balance_label = ("Avail" if customer_funding_account(txn.user).get("account_setup_state")
                             in {"bank_history_review", "legacy_funding_review"} else "Available")
    except Exception:  # noqa: BLE001 — an alert must never depend on reading a wallet
        balance = ""
    account = _transaction_account_number(txn)

    desc = (_meta(txn).get("recipient_name") or _meta(txn).get("counterparty")
            or (txn.service or "").strip() or ("Credit" if credit else "Debit"))
    if reversal:
        desc = f"REVERSAL-{desc}"

    head = (f"{'CR' if credit else 'DR'}:{_sms_money(txn.amount, txn.currency)}\n"
            f"Acct No:{_mask_account(account)}\n")
    tail = f"\n{balance_label} :{balance}\n{_alert_timestamp(txn.created, '%d-%m-%Y %H:%M:%S')}"
    # Trim the description rather than the balance or the timestamp: those are
    # what the customer checks, and a second segment costs a second message.
    room = _SMS_MAX - len(head) - len(tail) - len("Desc :")
    return head + "Desc :" + desc[:max(room, 0)].strip() + tail


def _email_alert_entries(txn, *, reversal: bool = False) -> list:
    """(label, value, detail) for each line of the alert's ticket, in order.

    The other party is one entry, as on the receipt: a named recipient with
    their bank and masked account, or whoever paid a deposit. Anything else is
    described by its service. The customer's own account, a bank fee, the
    narration and the reference follow.
    """
    meta = _meta(txn)
    credit = reversal or txn.direction == txn.IN
    word = "Reversal" if reversal else ("Credit" if credit else "Debit")

    def clean(value, limit=120):
        return " ".join(str(value or "").split())[:limit]

    recipient = clean(meta.get("recipient_name"))
    counterparty = clean(meta.get("counterparty"))
    described = recipient or counterparty or clean(txn.service, 90) or word
    entries, narration = [], ""
    if reversal:
        entries.append(("Description", described, ""))
    elif not credit and recipient:
        account = _mask_account(meta["account"]) if meta.get("account") else ""
        entries.append(("Recipient", recipient,
                        " · ".join(x for x in (clean(meta.get("bank")), account) if x)))
        narration = _narration_line(txn).removeprefix("For: ").strip()
    elif credit:
        name, how, description = deposit_sender(meta)
        payer = recipient or counterparty or name
        entries.append(("Sender", payer, how) if payer else ("Description", described, ""))
        narration = _deposit_narration(name, description)
    else:
        entries.append(("Description", described, ""))
        narration = _narration_line(txn).removeprefix("For: ").strip()

    entries.append(("Account", _mask_account(_transaction_account_number(txn)), ""))
    token = "" if credit else _meter_token(txn)
    if token:
        entries.append(("Token", token, ""))
    if not credit and meta.get("transfer_fee"):
        try:
            fee = Decimal(str(meta["transfer_fee"]))
            entries += [("Bank fee", _money(fee, txn.currency), ""),
                        ("Total debited", _money(txn.amount + fee, txn.currency), "")]
        except (ArithmeticError, ValueError):
            pass
    if narration:
        entries.append(("Narration", clean(narration), ""))
    entries.append(("Reference", txn.reference, ""))
    return entries


#: The receipt's WhatsApp tile (whatsapp/receipt.py), served from the marketing
#: site like the logo, so the email carries no attachment.
_WHATSAPP_TILE_URL = "https://zitch.ng/assets/brand/whatsapp-tile.png"


def _email_whatsapp_panel() -> str:
    """The receipt's Zitch WhatsApp Banking panel, as table rows. The banking
    number is a link that opens the chat, where the receipt prints a code."""
    from common.emails import RECEIPT_DIM, RECEIPT_INK, _FONT

    try:
        from whatsapp.receipt import (
            _PROMO_BODY, _PROMO_HEADLINE, _PROMO_LABEL, whatsapp_start)
        link, number = whatsapp_start()
    except Exception:  # noqa: BLE001 - the alert goes out without the panel
        return ""
    site = ((getattr(settings, "ZITCH_LINKS", {}) or {}).get("WEBSITE") or "https://zitch.ng")
    contact = (f'<a href="{escape(site, quote=True)}" style="color:#066e66;font-weight:700;'
               f'text-decoration:none">zitch.ng</a>')
    if link:
        contact += (f' &nbsp;&middot;&nbsp; <a href="{escape(link, quote=True)}" '
                    f'style="color:{RECEIPT_DIM};text-decoration:none">{escape(number)}</a>')
    return f"""
  <tr><td style="padding:16px 14px 0">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
           style="border:1px solid #a9e8c3;border-radius:16px">
      <tr>
        <td width="48" valign="top" style="padding:16px 0 16px 16px">
          <img src="{_WHATSAPP_TILE_URL}" alt="WhatsApp" width="44" height="44"
               style="display:block;border-radius:13px;background:#25d366">
        </td>
        <td valign="top" style="padding:15px 16px 16px 14px;{_FONT}">
          <p style="margin:0;color:#128c7e;font-size:11px;font-weight:700;letter-spacing:.1em">{_PROMO_LABEL}</p>
          <p style="margin:5px 0 0;color:{RECEIPT_INK};font-size:17px;font-weight:700">{_PROMO_HEADLINE}</p>
          <p style="margin:5px 0 0;color:{RECEIPT_DIM};font-size:13px;line-height:1.5">{_PROMO_BODY}</p>
          <p style="margin:9px 0 0;font-size:13px">{contact}</p>
        </td>
      </tr>
    </table>
  </td></tr>"""


def _email_receipt_attachments(txn, *, reversal: bool = False) -> list:
    """Attach the shared receipt artwork while retaining the readable alert."""
    if reversal or txn.transaction_status != txn.SUCCESS:
        return []

    from whatsapp.receipt import render_receipt

    title = ("Credit received" if txn.direction == txn.IN
             else "Transfer receipt" if _settled_transfer(txn) else "Debit receipt")
    try:
        rows = [
            ("Amount", _money(txn.amount, txn.currency)),
            ("Description", _meta(txn).get("recipient_name")
             or _meta(txn).get("counterparty") or txn.service),
            ("Account", _mask_account(_transaction_account_number(txn))),
            ("Date", _alert_timestamp(txn.created, "%d %b %Y, %I:%M %p")),
        ]
        return [{"filename": "Zitch-Receipt.jpg",
                 "content": render_receipt(title, rows, txn.reference)}]
    except Exception:  # The alert must still reach the customer if rendering fails.
        log.exception("txn_alert_email_receipt_failed txn=%s", txn.pk)
        return []


def _email_alert_html(txn, *, reversal: bool = False) -> str:
    """The alert laid out as the receipt: the amount, the outcome in a pill and
    the time on a white ticket under the Zitch header, then one entry per party
    and a row for everything else. The plain-text body stays as the fallback,
    so clients that refuse HTML lose the layout and nothing else."""
    from common.emails import (
        RECEIPT_DIM, RECEIPT_INK, RECEIPT_LINE, RECEIPT_TEAR, _FONT, receipt_shell)

    credit = reversal or txn.direction == txn.IN
    word = "Reversal" if reversal else ("Credit" if credit else "Debit")
    colour = "#0f9c93" if credit else "#b8402f"
    sign = "+" if credit else "−"
    # The receipt's own pill colours (whatsapp/receipt.py _status_art, _status_ink).
    # An alert is only sent for a settled movement, so there are two outcomes.
    if reversal:
        pill = ('<span style="display:inline-block;background:#fdf3e0;color:#966008;'
                'border-radius:999px;padding:7px 16px;font-size:14px;font-weight:700">Reversed</span>')
    else:
        pill = ('<span style="display:inline-block;background:#e8f6ee;color:#128c4a;'
                'border-radius:999px;padding:6px 16px 6px 8px;font-size:14px;font-weight:700">'
                '<span style="display:inline-block;width:20px;height:20px;line-height:20px;'
                'border-radius:10px;background:#00b51d;color:#ffffff;font-size:12px;'
                'text-align:center;vertical-align:middle;margin-right:7px">&#10003;</span>'
                '<span style="vertical-align:middle">Successful</span></span>')

    lines = _email_alert_entries(txn, reversal=reversal)
    lines += [(label, value, "") for label, value in _balance_rows(txn)]

    def row(index, label, value, detail):
        edge = f"border-top:1px solid {RECEIPT_LINE};" if index else ""
        under = (f'<br><span style="color:{RECEIPT_DIM};font-size:13px;font-weight:400">'
                 f'{escape(str(detail))}</span>') if detail else ""
        # The label keeps to one line; a long reference breaks inside its own cell.
        return (f'<tr><td valign="top" style="{edge}padding:13px 12px 13px 0;color:{RECEIPT_DIM};'
                f'font-size:14px;line-height:1.45;white-space:nowrap;{_FONT}">{escape(str(label))}</td>'
                f'<td align="right" valign="top" style="{edge}padding:13px 0;color:{RECEIPT_INK};'
                f'font-size:14px;font-weight:700;line-height:1.45;word-break:break-word;'
                f'overflow-wrap:anywhere;{_FONT}">{escape(str(value))}{under}</td></tr>')

    ticket = f"""
      <tr><td align="center" style="padding:30px 22px 24px;{_FONT}">
        <p style="margin:0;color:{colour};font-size:38px;line-height:1.15;font-weight:800;
                  letter-spacing:-.5px">{sign}{_money(txn.amount, txn.currency)}</p>
        <p style="margin:14px 0 0">{pill}</p>
        <p style="margin:14px 0 0;color:{RECEIPT_DIM};font-size:14px">
          {_alert_timestamp(txn.created, "%d %b %Y, %I:%M %p")}</p>
      </td></tr>
      <tr><td style="padding:0 22px">
        <div style="border-top:2px dashed {RECEIPT_TEAR};height:0;font-size:0;line-height:0">&nbsp;</div>
      </td></tr>
      <tr><td style="padding:4px 22px 8px">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
          {"".join(row(i, *line) for i, line in enumerate(lines))}
        </table>
      </td></tr>"""
    below = _email_whatsapp_panel() + f"""
  <tr><td style="padding:20px 20px 0;text-align:center;{_FONT}">
    <p style="margin:0;color:{RECEIPT_DIM};font-size:13px;line-height:1.6">
      Didn’t make this transaction? Contact
      <a href="mailto:support@zitch.ng" style="color:#066e66;font-weight:700;text-decoration:none">support@zitch.ng</a> immediately.
    </p>
    <p style="margin:6px 0 0;color:{RECEIPT_DIM};font-size:12px">Keep this email for your records.</p>
  </td></tr>"""
    return receipt_shell(f"{word} alert", ticket, below=below,
                         preheader=f"{word} of {_money(txn.amount, txn.currency)} on your Zitch account")
