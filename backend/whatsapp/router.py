"""Deterministic WhatsApp router (slice 1).

No LLM here - keyword + numbered-menu + slot-filling that drives the same money
services the app uses (balance, NGN bank transfer with name-enquiry, confirm,
PIN, idempotency). The LLM intent layer (later) sits *in front* of this and
hands it the same structured actions, so money never depends on the AI being up.
"""
import contextvars
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.db import connections, transaction as db_transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.crypto import salted_hmac

from accounts import signup_alert
# One per-hour cap on PIN reset SMS codes, shared with the app's forgot-PIN
# reset so switching channel does not double the allowance.
from accounts.pin_reset import PIN_RESET_SMS_PER_DAY, PIN_RESET_SMS_PER_HOUR  # noqa: F401
from accounts.pin_reset import pin_reset_sms_allowed as _pin_reset_sms_allowed
from common.http import (MIN_AIRTIME, MIN_ELECTRICITY, MIN_TRANSFER, daily_limit_error,
                         evaluate_transaction_pin, id_type, in_chat, mask_pii, send_limit_error,
                         velocity_exceeded)
from common.phones import normalize_nigerian_mobile
from common.products import MESSAGES as PRODUCT_MESSAGES, product_available
from common.ratelimit import count_in_window, opaque_cache_identifier
from common.text import plain_letters
from transfers.bank_aliases import aliases_for, slug_for_alias
from transfers.models import Bank
from transfers.views import _names_match, clean_nickname
from transfers.services import PayoutError, execute_payout
from exams.models import ExamProduct
from utility.models import CablePlan, DataPlan
from utility.providers import (bill_charge, email_live, payout_resolve_account, send_email, send_sms,
                               sms_live, verify_bvn, verify_nin, vtu_purchase,
                               vtu_verify_customer)
from utility.views import CABLE_NAMES, DISCO_NAMES, NETWORK_NAMES, cable_package
from utility import wema as wema_provider
from wallet import views as wallet_views
from wallet.forex import FxError, all_balances, create_fx_quote, currency_balance, execute_fx
from wallet.models import Wallet, WemaProvisioningAttempt
from wallet.notices import TIER2_ONGOING_LINE, TIER2_ONGOING_TEXT
from wallet.services import (
    DuplicateTransaction,
    DAILY_LIMIT_MESSAGE,
    InsufficientFunds,
    LimitExceeded,
    attach_existing_bank_account,
    bank_spend_error,
    customer_funding_account,
    customer_spendable_balance,
    wallet_balance_payload,
    customer_safe_failure,
    customer_visible_transactions,
    is_account_type_limit_message,
    get_or_create_wallet,
    run_provider_purchase,
)

from . import ai, answers, guidance, understanding
from .auth_proof import hash_chat_code
from .flows import (ACCOUNT_OTP, CODE_SCREEN, EMAIL_SCREEN, _identity_otp_screen, pin_contract,
                    FLOW_FORM_STATE, IDENTITY_CHAIN,
                    FLOW_ID_STATE, FLOW_PHONE_CODE_STATE, FLOW_PHONE_STATE, FLOW_PIN_STATE,
                    FLOW_PRIVACY_STATE,
                    FLOW_SIGNUP_STATE, FLOW_VTU_STATE, IDENTITY_SCREEN, PRIVACY_NOTICE,
                    SIGNUP_SCREEN,
                    TRANSFER_FORM, VTU_SCREEN,
                    PIN_SCREEN,
                    FLOW_BILL_STATE, FLOW_VERIFY_PW_STATE, SIGNUP_DETAILS,
                    bill_form_live, details_screen_live, menu_form_live,
                    privacy_screen_live, transfer_form_v2_live, vtu_one_screen_live,
                    sign_approve_token, sign_flow_token, sign_identity_token,
                    sign_onboarding_token)
from .models import AuditLog, ConversationState, PendingAction, SystemSetting, WaMessageLog, WaOnboarding, WhatsAppLink
from .reply_facts import FORM_SENT_LINE, is_error_reply, note_welcome_again
from .providers import (flows_live, send_buttons, send_cta_url, send_flow, send_image,
                        send_list, send_template, send_text, typing_while_waiting, note)
from . import savings_loans
from .pin_words import (BVN_IN_CHAT, PIN_IN_CHAT, PIN_OR_CODE_IN_CHAT, SECRET_LENGTH, asks_amount,
                        asks_pin_reset, carries_code, code_alone, numbers_left, said_in_numbers,
                        without_code)
from .retired_setup import is_retired_setup, RETIRED_SETUP_MESSAGE

User = get_user_model()
log = logging.getLogger("whatsapp")

FLOW_TTL = timedelta(minutes=5)        # idle window for an in-progress flow
PIN_TTL = timedelta(minutes=2)         # ...and once it is armed and waiting for the PIN
#: How long an AUTHORISED payment may take to settle. Not a customer-facing
#: window at all - it is the room the queue has to retry a slow rail before the
#: row is considered abandoned, so it is generous where the other two are tight.
EXECUTION_TTL = timedelta(minutes=30)
#: State of an action whose PIN passed and whose money is now moving in the
#: worker. Deliberately not one of _AWAITING_PIN_STATES: nothing more is being
#: asked of the customer.
EXECUTING_STATE = "executing"
PAYMENT_GOING_THROUGH = "Your payment is going through. We'll message you here shortly."
#: Finished, or closed elsewhere, while a message about it was being read.
PAYMENT_CLOSED = "That payment is no longer open. Check this chat for its result."
PIN_FLOW_ATTEMPTS = 2                   # 1 retry then cancel (spec §7)
#: Retained state name for choosing either identity's ownership proof.
BVN_METHOD_STATE = "bvn_method"
KYC_UPGRADE_STATE = "kyc_upgrade"
#: "The name on your BVN is ... Is this you?" is open. Nothing is armed and any
#: other message leaves it, so it can wait a day for a customer who steps away.
NAME_CHECK_STATE = "name_check"
NAME_CHECK_TTL = timedelta(hours=24)

def _links() -> dict:
    return getattr(settings, "ZITCH_LINKS", {}) or {}


def _support_wa_link() -> str:
    """wa.me deep link for customer care. Falls back to the business number, so
    the link always resolves once the channel is configured; blank when neither
    is set, in which case the caller omits the line rather than print a dead one."""
    num = (_links().get("SUPPORT_WA") or "").strip()
    if not num:
        num = ((getattr(settings, "WHATSAPP", {}) or {}).get("BUSINESS_NUMBER") or "").strip()
    digits = re.sub(r"\D", "", num)
    return f"https://wa.me/{digits}" if digits else ""


def _more_info_block() -> str:
    """The footer shown under the menu and by \"help\" - website and support.
    Each line is omitted when unconfigured, so the block never shows a dead link."""
    L = _links()
    lines = []
    if L.get("WEBSITE"):
        lines.append(f"🌐 More information: {L['WEBSITE']}")
    support = _support_block()
    if support:
        lines.extend(support.splitlines())
    return "\n".join(lines)


def _support_block() -> str:
    """Configured human recovery routes, without sending someone to another product."""
    lines = []
    wa = _support_wa_link()
    if wa:
        lines.append(f"💬 Chat with our customer support 24/7: {wa}")
    return "\n".join(lines)


def _chat_lock_tip() -> str:
    """How to put WhatsApp's OWN fingerprint/Face ID lock on this conversation.

    This is the only real "biometric on WhatsApp" that exists. Flows has no
    biometric component and the Cloud API has no way to request or verify a
    scan - Meta keeps biometrics entirely on-device, so a business never learns
    that one happened. Chat Lock is therefore something we can TEACH but never
    require, check, or treat as a control: it protects the thread from someone
    holding an unlocked phone, and nothing in the money path may depend on it.

    The payment itself is still authorised by the PIN, in the encrypted Flow or in
    the Zitch app, which we can prove.
    """
    return ("🔒 *Lock this chat with your fingerprint*\n"
            "WhatsApp can require your fingerprint or Face ID before this "
            "conversation will even open:\n"
            "• Tap our name at the top -> *Chat lock* -> turn it on.\n\n"
            "That protects your Zitch chat if someone gets hold of your unlocked "
            "phone. Payments still need your PIN.")


def _upgrade_block(user) -> str:
    """Give the next verification step without requiring an app install."""
    if user.tier >= 3:
        tail = ("You're on our highest tier. For a larger one-off payment, "
                "talk to us.")
    elif _kyc_outstanding(user):
        tail = ("Reply *8* to finish verifying your identity securely from WhatsApp. "
                "Your limit changes after verification is confirmed.")
    elif user.tier >= 2:
        from accounts.views import tier3_claim_state

        tail = ("Reply *8* to check your Tier 3 status." if tier3_claim_state(user) == "processing"
                else "Reply *8* and tap *Upgrade to Tier 3*.")
    else:
        tail = ("Reply *8* to review your verification status. "
                "Contact Zitch Support for help with higher limits.")
    block = _more_info_block()
    return tail + (f"\n\n{block}" if block else "")


def _limit_reply(msisdn: str, user, msg: str) -> None:
    """Send a limit refusal together with the way out of it. A bare "you've hit
    your limit" leaves the customer with nowhere to go, which is how a cap reads
    as a dead end rather than a step."""
    if msg == DAILY_LIMIT_MESSAGE:
        return reply(msisdn, msg)
    reply(msisdn, f"{msg}\n\n{_upgrade_block(user)}")


#: The main menu, in order. Numbers are assigned at render time from the items
#: actually on offer (see _menu_items), so the list never has gaps: a product
#: that is switched off disappears instead of leaving a hole or an "Existing ..."
#: placeholder. Core items keep fixed numbers 1-11 (chat replies quote them, e.g.
#: "reply *8*"); optional products follow, only while available. Exam PIN sits
#: right after Pay a bill, with the other purchases. QR scanning is not listed:
#: a photo of a code sent to the chat is read at any time, and typing "scan"
#: still opens the camera page.
MENU_CORE = (
    ("balance", "💰", "Check balance"),
    ("send money", "💸", "Send money"),
    ("3", "📱", "Airtime / Data"),
    ("bill", "💡", "Pay a bill"),
    ("exam", "🎓", "Exam PIN"),
    ("add money", "🏦", "Add money"),
    ("account details", "🧾", "My account details"),
    ("verify", "✅", "Verify my identity"),
    ("history", "📜", "Transaction history"),
    ("saved people", "⭐", "My saved people"),
    ("reset pin", "🔐", "Reset PIN"),
)
MENU_OPTIONAL = (
    ("convert", "💱", "Convert currency", "fx"),
    ("savings", "🏦", "Savings", "savings"),
    ("loan", "💳", "My loan / repayment", "loans"),
)
MENU_HEADER = "💚 *Zitch* - what would you like to do?\n\n"
MENU_FOOTER = (
    # "just type it" was a promise the channel could not keep: free-form routing
    # needs the customer's own AI consent, which defaults off and which nobody
    # guesses the phrase for. Name the phrase where the promise is made.
    "Or just type what you want - \"send 5k to Ada\", \"2k airtime\".\n"
    "Reply \"cancel\" anytime."
)


def _menu_items() -> list:
    """[(number, keyword, emoji, label)] for the menu as currently offered."""
    items = [(str(i), key, emoji, label) for i, (key, emoji, label) in enumerate(MENU_CORE, 1)]
    number = len(MENU_CORE)
    for key, emoji, label, product in MENU_OPTIONAL:
        number += 1
        if product_available(product):
            items.append((str(number), key, emoji, label))
    return items


def menu_keyword(low: str) -> str:
    """Translate a menu NUMBER into the keyword its branch already handles.

    Optional products keep their number (12-14) even while hidden, so a
    customer who types one is told it is unavailable rather than routed into
    something else. Anything that is not a menu number comes back unchanged.
    """
    if not re.fullmatch(r"\d{1,2}", low or ""):
        return low
    n = int(low)
    if 1 <= n <= len(MENU_CORE):
        return MENU_CORE[n - 1][0]
    extra = n - len(MENU_CORE) - 1
    if 0 <= extra < len(MENU_OPTIONAL):
        return MENU_OPTIONAL[extra][0]
    return low


def _menu_lines(*, transfers_live: bool = True) -> str:
    lines = []
    for number, key, emoji, label in _menu_items():
        if not transfers_live and key == "send money":
            label = "Transfers unavailable"
        lines.append(f"*{number}.*  {emoji}  {label}")
    return "\n".join(lines)


#: Kept for callers/tests that read the static menu; the live menu is menu_text().
MENU_BODY = MENU_HEADER + "\n".join(
    f"*{i}.*  {emoji}  {label}" for i, (_k, emoji, label) in enumerate(MENU_CORE, 1)
) + "\n\n" + MENU_FOOTER


def menu_text(header: bool = True) -> str:
    """The menu plus the links footer. Built per call, not frozen at import, so
    the links follow settings (which deployments and tests both override)."""
    from utility.providers import partnership_new_business_allowed

    transfers_live = partnership_new_business_allowed()
    footer = MENU_FOOTER
    if not transfers_live:
        # The collection-account product has no outgoing transfer rail yet:
        # do not invite a payment the shared spending guard must refuse.
        footer = footer.replace('"send 5k to Ada", "2k airtime".', '"check balance", "2k airtime".')
    # The approved menu: no partnership small print (it lives on the privacy
    # notice and zitch.ng/partnership), and no header when the ☰ Menu card above
    # already asks "What would you like to do?".
    body = (MENU_HEADER if header else "") + _menu_lines(transfers_live=transfers_live) + "\n\n" + footer
    block = _more_info_block()
    return body + (f"\n\n{block}" if block else "")


#: Small print under the menu: who holds the money, and who regulates them.
PARTNER_NOTICE = ("🛡️ _Zitch is in partnership with a CBN-licensed bank to provide secure banking "
                  "services, with deposits insured by the NDIC. All data is collected in line with "
                  "NDPC guidelines._\nhttps://zitch.ng/partnership")
WELCOME = "👋 Welcome to *Zitch* - banking right here on WhatsApp."
#: Said to thanks and the like.
ANYTIME = "👍 Reply \"menu\" whenever you need anything."
#: The first reply to a new number (``_send_welcome``).
WELCOME_INTRO = WELCOME + "\n\nSend money, buy airtime and data, and pay bills in this chat."
WELCOME_WATCH = " Watch the video to see how it works."
UNLINKED = (
    "👋 Welcome to *Zitch* - banking right here on WhatsApp.\n\n"
    "Reply *1* to create a new account, or *2* if you already have one."
)
UNLINKED_SIGNUP_UNAVAILABLE = (
    "👋 Welcome to *Zitch*. Secure account creation is unavailable here right now. "
    "Please try again later or contact Zitch support. If you already have an "
    "account, reply *2* to sign in securely here."
)
ONBOARD_TTL = timedelta(minutes=15)  # window to finish a WhatsApp signup

# Meta drops a Flow data_exchange that takes longer than ~10s and shows the
# customer an endless spinner ("Couldn't load content") rather than any error
# we control - it never even reaches our response. The signup form's submit
# handler sends an OTP synchronously before answering, so that send must
# leave enough of the ~10s budget for everything else in the request (DB
# lookups, encryption) to still finish in time. The default REQUEST_TIMEOUT
# (30s) alone can burn the entire budget on a single slow provider call.
FLOW_SEND_TIMEOUT = 6


def _chat_signup_allowed() -> bool:
    """Whether a brand-new number may open its account here. On unless a deploy
    turns it off - the PIN is kept out of the thread by `_pin_in_chat_allowed()`,
    which is a separate guard, so this switch is about where signup happens, not
    about whether a secret can land in the transcript."""
    cfg = getattr(settings, "WHATSAPP", {}) or {}
    return bool(cfg.get("ALLOW_CHAT_SIGNUP", True))


# What someone types when they mean "open an account". The menu answer is *1*,
# but almost nobody replies with a digit to a greeting - they say what they want
# ("i want to open account here"), and matching only an exact phrase list sent
# every one of those back the same welcome, which reads as the bot refusing.
# A verb near an account word in either order, plus the standalone asks.
_ACCOUNT_NOUN = r"(?:account|acct|wallet|profile)"
_CREATE_VERB = (r"(?:create|creating|open|opening|start|register|registration|new|make"
                r"|set\s*up|sign\s*up|signup|join|want|need)")
CREATE_INTENT = re.compile(
    rf"\b{_CREATE_VERB}\b[^.?!]{{0,30}}\b{_ACCOUNT_NOUN}\b"
    rf"|\b{_ACCOUNT_NOUN}\b[^.?!]{{0,20}}\b{_CREATE_VERB}\b"
    # Verbs that need no object to be unambiguous - "let me register", "how do
    # I sign up". LINK_INTENT is tried first, so "i have registered" still goes
    # to linking (and the past tense misses this \b-bounded match anyway).
    rf"|\b(?:sign\s*up|signup|register|get\s+started|onboard)\b",
    re.I,
)
# Checked FIRST, so "i already have an account" and "link my account" keep going
# to the linking answer rather than starting a signup they don't need.
LINK_INTENT = re.compile(
    r"\b(?:link|connect|attach)\b[^.?!]{0,30}\b(?:account|whatsapp|zitch|number)\b"
    r"|\b(?:i|we)\s+(?:already\s+)?have\s+(?:an?\s+|my\s+)?(?:zitch\s+)?(?:account|acct|wallet)\b"
    r"|\b(?:existing|old)\s+(?:zitch\s+)?(?:account|acct|wallet)\b"
    r"|\b(?:i|we)\s+(?:have\s+)?(?:already\s+)?(?:registered|signed\s*up)\b"
    r"|^\s*(?:log\s*in|login|sign\s*in|signin)\s*[.!]?\s*$",
    re.I,
)


def _local_phone(msisdn: str) -> str:
    """Normalise a WhatsApp MSISDN (234XXXXXXXXXX) to the local form (0XXXXXXXXXX)
    the app stores, so a WhatsApp-created account is consistent with app login,
    OTP and password reset."""
    d = re.sub(r"\D", "", msisdn or "")
    if d.startswith("234"):
        d = "0" + d[3:]
    return d


def _phone_forms(msisdn: str) -> list:
    """Every way an account may hold the number this WhatsApp chats from."""
    return [_local_phone(msisdn), msisdn, "+" + msisdn]

# Public biller logo URLs (served by the marketing site on Cloudflare). Meta
# fetches these when we send an image message. Function-level prompts use emoji
# icons; once a *specific* biller is chosen we show its real logo on the confirm
# screen and the receipt. Billers without a logo asset (electricity discos) and
# transfers send plain text - the Zitch brand shows as the WhatsApp Business
# profile picture in the chat header, not as a substitute logo in messages.
# The network logos use wide "-wa" banner variants: WhatsApp upscales any image
# to the chat-bubble width, so a square logo renders as a big square. The banners
# are short/wide (~2.6:1) so they render as a compact strip. Cable logos are
# already wide banners, so they keep their originals.
PROVIDER_LOGOS = {
    "mtn": "https://zitch.ng/assets/providers/mtn-wa.png",
    "glo": "https://zitch.ng/assets/providers/glo-wa.png",
    "airtel": "https://zitch.ng/assets/providers/airtel-wa.png",
    "9mobile": "https://zitch.ng/assets/providers/9mobile-wa.png",
    "gotv": "https://zitch.ng/assets/providers/gotv.png",
    "dstv": "https://zitch.ng/assets/providers/dstv.png",
    "startimes": "https://zitch.ng/assets/providers/startimes.png",
}


def provider_logo(name: str) -> str | None:
    """Map a biller display name (e.g. 'MTN', 'GOtv') to its public logo URL."""
    return PROVIDER_LOGOS.get(re.sub(r"\s", "", (name or "").lower()))


# --------------------------------------------------------------------------- #
# messaging + small parsers
# --------------------------------------------------------------------------- #
#: Set while a menu answer is being shown INSIDE the form (release2.submit_menu):
#: reply() collects the text instead of sending it to the chat.
_REPLY_SINK: contextvars.ContextVar = contextvars.ContextVar("wa_reply_sink", default=None)


def capture_replies(fn, *args) -> list:
    """Run `fn(*args)` and return the texts it would have replied, unsent."""
    sink: list = []
    marker = _REPLY_SINK.set(sink)
    try:
        fn(*args)
    finally:
        _REPLY_SINK.reset(marker)
    return sink


def reply(msisdn: str, text: str, *, agent: bool = False) -> dict:
    """Send a message and record it (the OUT audit row; never contains a PIN).

    A failed Graph call does not raise - reply() always returns normally, so the
    inbound job that called us marks the message "processed" either way. The OUT
    row is therefore the only place a failed *send* (as opposed to a failed
    *process*) can be found; without recording it here, `whatsapp_diagnostics`
    would have no failed sends to count."""
    sink = _REPLY_SINK.get()
    if sink is not None:
        sink.append(text)
        return {"success": True, "captured": True}
    result = send_text(msisdn, text)
    _log_out(msisdn, text, result, agent=agent)
    _note_error_reply(msisdn, text)
    return result


def _note_error_reply(msisdn: str, text: str) -> None:
    """Tell the operator (in the next customer-issue digest) when the bot has
    just told a customer that something went wrong. Never raises."""
    try:
        from common.http import mask_pii
        from utility.customer_issues import CustomerIssueKinds, ERROR_WORDING, record_error_text

        if ERROR_WORDING.search(text or ""):
            record_error_text(CustomerIssueKinds.CHAT_ERROR, text,
                              where=f"chat {mask_pii(msisdn)}")
    except Exception:  # noqa: BLE001
        log.exception("customer_issue_chat_note_failed")


def reply_template(msisdn: str, template_name: str, params: list | None = None,
                   *, lang: str = "en_US", log_text: str = "") -> dict:
    """Send a pre-approved template message and record the OUT audit row.

    The template twin of `reply()`. Free-form text (what `reply()` sends) is the
    right thing inside WhatsApp's 24-hour customer-service window, but Meta
    refuses it once that window closes - which is exactly when a proactive
    notice, like a transaction alert for something the customer did in the app,
    needs to go out. A pre-approved UTILITY template is the only message the
    platform lets us send then, so this is the fallback the alert path reaches
    for on a re-engagement rejection.

    Like `reply()`, it never raises and always records an OUT row, so a refused
    template send (unapproved/paused template, expired token) is still visible in
    `WaMessageLog` and the health counters rather than vanishing silently.
    """
    result = send_template(msisdn, template_name, params, lang=lang)
    _log_out(msisdn, log_text or f"[template] {template_name}", result)
    return result


def _log_out(msisdn: str, text: str, result: dict | None, *, agent: bool = False) -> None:
    """The OUT audit row, recording whether Meta ACCEPTED the send.

    Shared by every sender, because the ones that fall back had the same gap
    reply() did: they attempted a send, dropped the result, and wrote a row that
    said "replied" either way. That mattered most on the paths a new user hits
    first - the menu goes out through reply_list/reply_buttons, so a dead token
    produced a clean outbound log for exactly the first reply anyone would miss.

    `result` is whichever attempt decided the outcome: for the falling-back
    senders that is the fallback, since it is the one that either reached the
    user or did not. None means the caller never got that far.
    """
    ok = bool((result or {}).get("success"))
    error = "" if ok else str((result or {}).get("error_code") or "send_failed")[:64]
    WaMessageLog.objects.create(msisdn=msisdn, direction=WaMessageLog.OUT,
                                text=redact_outbound_log(text), processing_error=error,
                                sent_by_agent=agent, flagged=not agent and is_error_reply(text))
    if ok:
        note(sent=True)


# Paths whose last segment is a capability: approve a payment (/a, /wa/approve),
# finish sign-up (/s), verify or face-check (/wa/verify, /wa/face), or scan (/scan).
_OUT_LINK_RE = re.compile(r"(https?://[^\s]*?/(?:a|s|scan|wa/approve|wa/verify|wa/face)/)[^\s?#)>\]*_]+")
# Electricity token: 20 digits, usually grouped in fours.
_OUT_TOKEN_RE = re.compile(r"(Token:\*?\s*)(\d[\d -]{8,}\d)")
# Exam PINs come back from the biller as "PIN <value>" (utility/vtpass._exam_pins),
# and reach the receipt as a "PIN: <value>" row - a bare WAEC registration token,
# or the biller's own "Token : <value>" text. A value always has a digit and at
# least six characters, so ordinary copy ("your PIN whenever ...", "PIN: 1234")
# is kept.
_OUT_EXAM_PIN_RE = re.compile(
    r"(\b(?:PIN|Token)(?:\s*:\s*|\s+))(?=[0-9A-Za-z-]*\d)([0-9A-Za-z][0-9A-Za-z-]{5,})")
# The receipt's "PIN: " row carries every PIN of the purchase, comma-joined, so
# the second WAEC token has no label in front of it. Every PIN-shaped value on
# that row goes.
_OUT_PIN_ROW_RE = re.compile(r"^(PIN:[ \t]*)(.+)$", re.M)
_OUT_PIN_VALUE_RE = re.compile(r"(?<![0-9A-Za-z-])(?=[0-9A-Za-z-]*\d)[0-9A-Za-z][0-9A-Za-z-]{5,}")


def redact_outbound_log(text: str) -> str:
    """The support-log copy of a message we sent: the customer still gets the
    real one, but a link that can approve a payment, an electricity token or an
    exam PIN is something anyone with monitor access could use. The last four
    characters of a token stay so support can match it to a receipt."""
    safe = str(text or "")
    safe = _OUT_LINK_RE.sub(r"\g<1>[link]", safe)

    def _token(m):
        digits = re.sub(r"\D", "", m.group(2))
        return f"{m.group(1)}[token …{digits[-4:]}]"

    safe = _OUT_TOKEN_RE.sub(_token, safe)
    safe = _OUT_EXAM_PIN_RE.sub(r"\g<1>[redacted]", safe)
    return _OUT_PIN_ROW_RE.sub(
        lambda m: m.group(1) + _OUT_PIN_VALUE_RE.sub("[redacted]", m.group(2)), safe)


def reply_image(msisdn: str, image_url: str | None, caption: str) -> None:
    """Send a logo image with a text caption (recording the caption as the OUT
    row). With no image_url - or if the media send fails - it sends plain text, so
    a reply is never lost when a logo is missing or briefly unreachable."""
    sent = bool(image_url) and send_image(msisdn, image_url, caption).get("success", False)
    result = {"success": True} if sent else send_text(msisdn, caption)
    _log_out(msisdn, caption, result)


def _sender_rows(user) -> list:
    """Who the money came FROM, on every receipt. A receipt is forwarded as proof
    of payment, so the payer has to be on the artifact itself - a screenshot with
    only a recipient proves nothing about who sent it."""
    if user is None:
        return []
    name = (user.get_full_name() or user.first_name or "").strip().upper()
    phone = (user.phone or "").strip()
    rows = []
    if name:
        rows.append(("From", name))
    account = _sender_account(user)
    if account:
        rows.append(("Sender", account))
    elif phone:
        # Last four only: the receipt is designed to be forwarded, and a full
        # number on a shared artifact is an invitation to impersonation.
        rows.append(("Sender", f"•••••••{phone[-4:]}"))
    return rows


def _sender_account(user) -> str:
    """The account the money left, as a receipt shows it: "Wema Bank · 012****789".

    The app's receipt names the sender's bank and account, and so does every
    Nigerian bank receipt a recipient has seen; the payer's phone digits told
    them nothing they could check. Masked in the middle the way the bank's own
    alerts are (wallet.alerts._mask_account): enough to recognise, not enough to
    reuse. Empty until the customer has an account, when the phone digits stand
    in as before.
    """
    from wallet.alerts import _mask_account
    from wallet.models import Wallet

    wallet = Wallet.objects.filter(user=user).only("account_number", "bank_name").first()
    number = "".join(ch for ch in (getattr(wallet, "account_number", "") or "") if ch.isdigit())
    if len(number) < 8:
        return ""
    return " · ".join(x for x in ((wallet.bank_name or "").strip(), _mask_account(number)) if x)


#: Receipts made before their payment settled, by reference (see prepare_receipt).
#: One that is never sent is dropped when newer ones push it out.
_AHEAD_MAX = 8
_ahead: OrderedDict = OrderedDict()
_ahead_lock = threading.Lock()


class _Ahead:
    def __init__(self, key):
        self.key = key
        self.media_id = ""
        self.done = threading.Event()


def _make_receipt(title: str, rows: list, ref: str) -> str:
    """Draw the receipt and upload it. Returns the media id, "" when refused."""
    from .providers import upload_media
    from .receipt import render_receipt

    started = time.monotonic()
    data = render_receipt(title, rows, ref)
    drawn = time.monotonic()
    media_id = upload_media(data, "image/jpeg", f"Zitch-Receipt-{ref}.jpg")
    log.info("wa_receipt_made draw_ms=%d upload_ms=%d bytes=%d",
             (drawn - started) * 1000, (time.monotonic() - drawn) * 1000, len(data))
    return media_id


def prepare_receipt(title: str, rows: list, *, ref: str, user=None) -> None:
    """Make a receipt on another thread while the bank is still answering.

    Nothing is sent: only reply_receipt does that, called once the ledger says the
    payment succeeded, and only if every word of the receipt is still the same.
    """
    from .providers import wa_live

    if not ref or not wa_live():
        return
    rows = _sender_rows(user) + list(rows)
    item = _Ahead((title, rows))

    def make():
        try:
            item.media_id = _make_receipt(title, rows, ref) or ""
        except Exception as exc:  # noqa: BLE001 - reply_receipt makes it again
            log.warning("wa_receipt_ahead_failed ref=%s error=%s", ref, type(exc).__name__)
        finally:
            item.done.set()
            connections.close_all()

    with _ahead_lock:
        _ahead[ref] = item
        while len(_ahead) > _AHEAD_MAX:
            _ahead.popitem(last=False)
    threading.Thread(target=make, name="wa-receipt", daemon=True).start()


def _prepared_receipt(title: str, rows: list, ref: str) -> str:
    """The media id of this exact receipt if it was prepared, else ""."""
    with _ahead_lock:
        item = _ahead.pop(ref, None)
    if item is None or item.key != (title, rows) or not item.done.wait(10):
        return ""
    return item.media_id


def reply_receipt(msisdn: str, title: str, rows: list, *, ref: str,
                  user=None, balance_after=None, after: str = "") -> str:
    """Send the transaction receipt as a branded JPEG rendered server-side.

    The picture goes with NO caption: forwarding it would forward the caption too,
    so the picture has to be all the person it is sent to can see. `after` (what
    was bought, with any token or PIN to copy) follows as its own message.

    Sender details are prepended for every receipt. The BALANCE is deliberately
    never a receipt row: receipts get screenshotted and forwarded to the person
    who was paid, and a balance is not theirs to see. When `balance_after` is
    given it is sent as a separate message afterwards, which the customer can
    keep or delete independently of the receipt they share.

    It goes out as an IMAGE, not a document: an image renders in the thread where the
    user can read it without tapping, forward it in one gesture, and save it to their
    gallery - which is the whole point of a receipt. A document arrives as a grey file
    card nobody opens. If the image send is refused we still try the document (a
    receipt on file beats no receipt), and text is the last resort so one is never
    lost. Returns the text form, also used as the Flow success screen message and the
    OUT log row.

    Every fall-back is logged. A silent downgrade to text is exactly the kind of
    failure that looks like a cosmetic choice and hides a broken media pipeline.
    """
    rows = _sender_rows(user) + list(rows)
    text = _receipt(title, rows)
    # A receipt is the strongest possible statement of which payment this
    # conversation is about, so it sets the referent too: "I didn't get the
    # token" right after an electricity receipt names that purchase, and the
    # customer should not have to describe it back to us.
    try:
        ConversationState.for_msisdn(msisdn).remember_txn(ref)
    except Exception:  # noqa: BLE001 - a receipt must never fail over bookkeeping
        log.warning("could not record the receipt referent ref=%s", ref)
    from .providers import send_document, send_image_media, wa_live

    delivered = ""
    if wa_live():
        try:
            filename = f"Zitch-Receipt-{ref}.jpg"
            media_id = (_prepared_receipt(title, rows, ref)
                        or _make_receipt(title, rows, ref))
            if not media_id:
                log.warning("wa_receipt_upload_failed ref=%s", ref)
            else:
                if send_image_media(msisdn, media_id).get("success"):
                    delivered = "image"
                elif send_document(msisdn, media_id, filename).get("success"):
                    delivered = "document"
                    log.warning("wa_receipt_image_refused ref=%s fell_back=document", ref)
        except Exception:  # never let receipt rendering break a completed txn
            log.exception("wa_receipt_render_failed ref=%s", ref)
    result = {"success": True} if delivered else None
    if not delivered:
        if wa_live():
            log.warning("wa_receipt_text_fallback ref=%s", ref)
        result = send_text(msisdn, text)
    _log_out(msisdn, text, result)
    if after:
        reply(msisdn, after)
    if balance_after is not None:
        # Separate message, sent after the receipt - never part of the artifact
        # the customer forwards.
        reply(msisdn, f"💰 Your Zitch balance is now {_money(balance_after)}.")
    return text


#: Characters read of one message, the most WhatsApp lets a business send. A phone lets
#: its owner type 65,536, and "1.1.1.1." that long held the log's redaction, and with it
#: every thread of the service, for 25 seconds.
MAX_TYPED = 4096
#: Between a row's own id and the list it was tapped on.
LIST_TAG = "~"


def _list_key(msisdn: str) -> str:
    return "wa:list:" + opaque_cache_identifier("wa-list", msisdn)


def _list_tag(msisdn: str, body: str, rows) -> str:
    """What a tap on this list carries back beside the row. Every list numbers its rows
    from 1 and stays tappable in the chat, so without it a row of an older list answers
    whatever is being asked now."""
    asked = _current_action(msisdn)
    pk = getattr(asked, "pk", None)
    tag = hashlib.sha256(repr((pk, body, rows)).encode()).hexdigest()[:10]
    cache.set(_list_key(msisdn), (tag, pk), 3600)
    return LIST_TAG + tag


def _tapped_an_older_list(msisdn: str, tag: str, pa: PendingAction) -> bool:
    newest = cache.get(_list_key(msisdn)) if tag else None
    return newest is not None and tuple(newest) != (tag, pa.pk)


def reply_list(msisdn: str, body: str, rows, button_label: str = "Choose", tag: str = "") -> None:
    """Interactive list with a numbered-text fallback: live sends a tappable list
    (row ids = the text the router expects), mock/dev sends the equivalent
    numbered text. The OUT log row records the fallback text either way.

    Three options or fewer go out as reply BUTTONS instead: a WhatsApp list makes
    the customer tap a row and then tap Send, while a button sends on the first
    tap. Button ids are the same row ids, so the router sees identical input."""
    rows = list(rows)
    tag = tag or _list_tag(msisdn, body, rows)
    # Meta accepts ten rows per list, across all its sections. Keep every
    # provider/plan reachable instead of letting send_list truncate the tail.
    if len(rows) > 10:
        pages = (len(rows) + 9) // 10
        for offset in range(0, len(rows), 10):
            reply_list(msisdn, f"{body} ({offset // 10 + 1}/{pages})",
                       rows[offset:offset + 10], button_label=button_label, tag=tag)
        return
    fallback = body + "\n" + "\n".join(
        f"{rid}  {title}" + (f" - {desc}" if desc else "") for rid, title, desc in rows)
    if 0 < len(rows) <= 3:
        details = "\n".join(f"{title} - {desc}" for _, title, desc in rows if desc)
        return reply_buttons(msisdn, body + (f"\n\n{details}" if details else ""),
                             [(rid, title) for rid, title, _ in rows], fallback=fallback, tag=tag)
    from .providers import wa_live
    sent = send_list(msisdn, body, rows, button_label=button_label, tag=tag) if wa_live() else {}
    result = sent if sent.get("success") else send_text(msisdn, fallback)
    _log_out(msisdn, fallback, result)


def reply_buttons(msisdn: str, body: str, buttons, fallback: str = "", tag: str = "") -> None:
    """Interactive reply buttons (max 3) with a text fallback, logged like reply()."""
    fallback = fallback or body + "\n" + " / ".join(f"\"{bid}\"" for bid, _ in buttons)
    from .providers import wa_live
    sent = send_buttons(msisdn, body, buttons, tag=tag) if wa_live() else {}
    result = sent if sent.get("success") else send_text(msisdn, fallback)
    _log_out(msisdn, fallback, result)


def send_menu(msisdn: str) -> None:
    """Deliver the numbers and optional Flow button in a single message."""
    asks = guidance.say(msisdn, "menu", "")
    body = f"💚 *Zitch* - {asks}\n\n{menu_text(header=False)}" if asks else menu_text()
    if menu_form_live() and _REPLY_SINK.get() is None:
        from .release2 import send_menu_form

        if send_menu_form(msisdn, body):
            return
    reply(msisdn, body)


def _ask_network(msisdn: str) -> None:
    reply_list(msisdn, "Which network?",
               [("1", "MTN", ""), ("2", "GLO", ""), ("3", "Airtel", ""), ("4", "9mobile", "")],
               button_label="Network")


def _receipt(title: str, lines: list) -> str:
    """A structured receipt block - the confirmation artifact users screenshot."""
    body = "\n".join(f"{k}: {v}" for k, v in lines)
    return f"🧾 *{title}*\n━━━━━━━━━━━━\n{body}\n━━━━━━━━━━━━\nStatus: ✅ Successful"


def _biller_name(p: dict) -> str:
    """"Ikeja Electric · Prepaid" - the disco and meter type as the design names them."""
    disco = DISCO_NAMES.get(p.get("disco", ""), "")
    kind = str(p.get("meter_type") or "").title()
    return " · ".join(x for x in (f"{disco} Electric" if disco else "Electricity", kind) if x)


def _phone_label(pa: PendingAction, phone: str) -> str:
    """The number, marked "(you)" when it is the customer's own."""
    own = _own_phone(pa.user) if getattr(pa, "user_id", None) else None
    return f"{phone} (you)" if phone and own and phone == own else phone


def _total_rows(p: dict, amount: Decimal) -> list:
    """("Bank fee", ...), ("Total", ...) for a bill with a charge, else the
    design's ("Total (no fee)", ...)."""
    charge = Decimal(str(p.get("charge") or 0))
    if charge <= 0:
        return [("Total (no fee)", _money(amount))]
    return [("Bank fee", _money(charge)), ("Total", _money(amount + charge))]


def _fee_lines(p: dict, amount: Decimal) -> list:
    """The bank's charge and the total, when the bill carries one."""
    charge = Decimal(str(p.get("charge") or 0))
    if charge <= 0:
        return []
    return [f"Bank fee {_money(charge)}", f"Total {_money(amount + charge)}"]


def _data_label(p):
    return " · ".join(filter(None, (p.get("plan_name") or "Data", p.get("validity"))))


def _flow_summary(pa: PendingAction) -> str:
    """One-line human summary of a pending money action - shown on the secure
    Flow's PIN screen and reused as the Flow message body."""
    p = pa.payload
    at = pa.action_type
    try:
        if at == "transfer":
            # The approved card: "Send ₦3,000.00 to / NAME / OPay 8166938327 /
            # Bank fee ₦10.75", one fact per line.
            fee = Decimal(str(p.get("fee") or "0"))
            lines = [f"Send {_money(Decimal(p['amount']))} to",
                     p.get("name", "recipient").upper(),
                     f"{p.get('bank_name', '')} {p.get('account', '')}".strip()]
            if fee > 0:
                lines.append(f"Bank fee {_money(fee)}")
            return "\n".join(x for x in lines if x)
        if at == "airtime":
            return (f"{_money(Decimal(p['amount']))} {NETWORK_NAMES.get(p.get('net', ''), '')} airtime"
                    f"\n{_phone_label(pa, p.get('phone', ''))}")
        if at == "data":
            return (f"{_data_label(p)} ({NETWORK_NAMES.get(p.get('net', ''), '')})"
                    f"\n{_phone_label(pa, p.get('phone', ''))}\n{_money(Decimal(p['price']))}")
        if at == "electricity":
            amount = Decimal(p["amount"])
            lines = [f"{_money(amount)} to {_biller_name(p)}",
                     f"Meter {p.get('meter', '')}",
                     p.get("customer") or "",
                     p.get("customer_address") or p.get("address") or ""]
            return "\n".join(x for x in lines + _fee_lines(p, amount) if x)
        if at == "cable":
            price = Decimal(p["price"])
            lines = [f"{_money(price)} for {cable_package(p.get('prov', ''), p.get('plan_name', ''))}",
                     f"Smartcard {p.get('iuc', '')}", p.get("customer") or ""]
            return "\n".join(x for x in lines + _fee_lines(p, price) if x)
        if at == "exam":
            # Without this the exam flow fell through to the bare "Confirm your
            # payment" fallback below, so the one card that says what is being
            # bought said nothing about it - on a purchase whose whole point is
            # WHICH exam PIN and how many. _flow_fields already itemised it; this
            # is the other half, and it is what the Flow message body and the chat
            # card are built from.
            quantity = int(p.get("quantity", 1))
            return (f"{p.get('exam_name', 'Exam')} {p.get('description', 'PIN')}"
                    f" ×{quantity} -> {p.get('phone', '')}"
                    f" · {_money(Decimal(p['amount']))}")
        if at == "convert":
            return "Confirm your currency conversion"
        if at in ("savings_create", "loan_repay"):
            fields = savings_loans.confirmation_fields(pa)
            return f"{fields['recipient']} · {fields['amount']}\n{fields['details']}"
        if at == "unlock":
            # Not a payment, and the one confirm that arrives unprompted - so the
            # card has to say WHY it appeared. It used to rely on a chat line
            # beside it, which is exactly the second message this stopped sending.
            return "It's been a while - confirm it's you to continue"
    except (KeyError, InvalidOperation):
        pass
    return "Confirm your payment"


def _narration(pa: PendingAction) -> str:
    """The customer's note for this action, or "" - always optional, never a
    reason to refuse a payment."""
    from .flows import clean_narration

    return clean_narration(pa.payload.get("narration"))


def _with_narration(pa: PendingAction, rows: list) -> list:
    """Put the note on the receipt, under the amount.

    A receipt is the thing customers forward as proof of payment, and "what was
    this for" is the question they are answering when they forward it. Placed
    after the amount rather than appended at the end so it reads with the
    payment, not after the reference and the date - which are for us, not them.

    Absent rather than blank when there is no note: a receipt with an empty
    "Narration -" row looks like something failed to render.
    """
    note = _narration(pa)
    if not note:
        return rows
    at = next((i for i, (k, _v) in enumerate(rows)
               if str(k).strip().lower() == "amount"), len(rows) - 1)
    return [*rows[:at + 1], ("Narration", note), *rows[at + 1:]]


def pin_screen_send_data(amount: str, recipient: str = "", details: str = "",
                         balance: str = "", narration: str = "", cta: str = "Confirm",
                         title: str = "Create your PIN") -> dict:
    """The `flow_action_payload.data` for a message that OPENS on a PIN screen.

    One builder for every such send, because the send payload is a contract with
    the published screen and hand-written dicts have already broken it once: when
    the three-line confirm landed, the signup PIN send kept passing the retired
    "summary" key, Meta rejected the undeclared property, and every signup PIN
    send failed silently down its fallback rungs the moment the new Flow went
    live. A property added to the screen must reach every sender, and the only
    way to be sure of that is for there to be one.

    The non-payment senders (signup PIN, PIN reset) pass neither balance nor
    narration and get empty strings: they describe no transaction, but the screen
    still declares the properties, and declared-but-absent is the rejection.
    """
    return pin_contract({"balance": balance, "amount": amount, "recipient": recipient,
                         "details": details, "narration": narration, "cta": cta,
                         "title": title, "error": ""})


def _flow_balance_line(pa: PendingAction) -> str:
    """What the customer has, on the screen where they decide to spend it.

    Deciding whether to send ₦50,000 needs the balance in front of you, and this
    is the last screen before the money goes. Without it the only way to check
    was to abandon the payment, ask for the balance, and start over - so the
    screen that most needed the number was the one screen that never showed it.

    Rendered at the TOP of the screen rather than the top-right corner: a Flow
    JSON SingleColumnLayout stacks its children vertically and the version in use
    has no row, column or alignment primitive, so a corner is not expressible
    here. Empty on any failure - a balance we cannot read must not take down the
    confirm screen it is decoration on.
    """
    # Identity re-authentication deliberately withholds account data until the
    # customer has proved who they are.  It shares the payment-confirmation
    # machinery, but it is not itself a transaction and must not leak the very
    # balance that the gate is protecting.
    if pa.action_type == "unlock":
        return ""
    try:
        # "Available balance", not "Balance": this screen is where someone decides
        # whether they can afford what they are about to send, and the number that
        # matters for that is what is spendable right now - not a headline figure
        # that might include money already committed elsewhere.
        return f"Available balance {_money(_fresh_wallet_balance(pa.user))}"
    except Exception:  # noqa: BLE001 - never block a payment to print a number
        log.exception("could not read balance for the confirm screen pa=%s", pa.id)
        return ""


def _detail_lines(rows) -> str:
    """'Label: value' lines for the confirm screen, skipping empty values."""
    return "\n".join(f"{label}: {value}" for label, value in rows if str(value or "").strip())


def _flow_fields(pa: PendingAction) -> dict:
    """The confirm screen's lines: the balance, the amount, who/what, the routing
    detail, and the customer's own narration.

    Split rather than one sentence because this is the screen someone checks
    before money leaves. An account number buried mid-sentence is not read; on
    its own line it is. The bank matters most of all - routing is purely by
    {account_number, bank_code}, so the bank is half of where the money goes and
    a customer confirming "JOHN DOE" alone has confirmed the wrong half.

    Every branch is completed by `_with_context` below, so no branch can ship a
    dict missing a property the published screen declares - the mismatch that
    shows "Couldn't load content. Try again later." instead of an ending.
    """
    p = pa.payload
    at = pa.action_type
    if at == "unlock":
        # Reauthentication must not reveal a balance before the PIN is proved.
        return {"amount": "Confirm your identity", "recipient": "",
                "details": "Enter your existing PIN to continue. No payment will be made.",
                "balance": "", "narration": "", "cta": "Confirm", "title": "Confirm identity"}

    def _with_context(fields: dict) -> dict:
        # Through the same cleaner as every other consumer. It is already clean
        # at rest - each entry point cleans on the way in - but this is the one
        # that renders it to a screen, and two spellings of "the narration" is
        # how the two drift.
        note = _narration(pa)
        return {"cta": "Pay", "title": "Confirm payment", **fields,
                "balance": _flow_balance_line(pa),
                # Prefixed so the line reads as the customer's own note rather
                # than as another routing detail on a screen full of them.
                "narration": f"Note: {note}" if note else ""}

    try:
        if at in ("savings_create", "loan_repay"):
            return _with_context(savings_loans.confirmation_fields(pa))
        if at == "transfer":
            fee = Decimal(str(p.get("fee") or "0"))
            # One labelled fact per line, as the approved confirm page lists
            # them: To, Account, Bank fee, Total.
            rows = [("Account", f"{p.get('bank_name', '')} · {p.get('account', '')}".strip(" ·"))]
            if fee > 0:
                rows += [("Bank fee", _money(fee)),
                         ("Total", _money(Decimal(p["amount"]) + fee))]
            return _with_context({
                "amount": _money(Decimal(p["amount"])),
                "recipient": f"To: {p.get('name', 'recipient').upper()}",
                "details": _detail_lines(rows), "cta": "Send"})
        if at == "airtime":
            amount = Decimal(p["amount"])
            return _with_context({
                "amount": _money(amount),
                "recipient": _detail_lines([
                    ("Airtime", NETWORK_NAMES.get(p.get("net", ""), "") or "Airtime")]),
                "details": _detail_lines([("Phone", _phone_label(pa, p.get("phone", ""))),
                                          ("Total (no fee)", _money(amount))])})
        if at == "data":
            price = Decimal(p["price"])
            return _with_context({
                "amount": _money(price),
                "recipient": _detail_lines([("Plan", _data_label(p))]),
                "details": _detail_lines([("Network", NETWORK_NAMES.get(p.get("net", ""), "")),
                                          ("Phone", _phone_label(pa, p.get("phone", ""))),
                                          ("Total (no fee)", _money(price))])})
        if at == "electricity":
            amount = Decimal(p["amount"])
            meter = " · ".join(x for x in (p.get("meter", ""), p.get("customer", "")) if x)
            return _with_context({
                "amount": _money(amount),
                "recipient": _detail_lines([("Biller", _biller_name(p))]),
                "details": _detail_lines([
                    ("Meter", meter),
                    ("Address", p.get("customer_address") or p.get("address")
                                or "Not provided by the disco"),
                    *_total_rows(p, amount)])})
        if at == "cable":
            price = Decimal(p["price"])
            card = " · ".join(x for x in (p.get("iuc", ""), p.get("customer", "")) if x)
            return _with_context({
                "amount": _money(price),
                "recipient": _detail_lines([
                    ("Package", cable_package(p.get("prov", ""), p.get("plan_name", "")))]),
                "details": _detail_lines([("Smartcard", card), *_total_rows(p, price)])})
        if at == "exam":
            quantity = int(p.get("quantity", 1))
            return _with_context({
                "amount": _money(Decimal(p["amount"])),
                "recipient": _detail_lines([
                    ("Exam", f"{p.get('exam_name', 'Exam')} {p.get('description', 'PIN')} "
                             f"×{quantity}")]),
                "details": _detail_lines([("Delivery phone", p.get("phone", ""))])})
    except (KeyError, InvalidOperation):
        pass
    # Conversion (and any shape we don't itemise) falls back to the one-line
    # summary in the heading, with the other lines blank rather than absent -
    # the screen declares all of them, so every one must be supplied.
    return _with_context({"amount": _flow_summary(pa), "recipient": "", "details": ""})


def _send_pin_flow(pa: PendingAction, user, lead: str = "") -> bool:
    """Send the secure PIN Flow for this action and move it to the flow_pin state.
    Returns True if the Flow was dispatched; False to fall back to SMS/PIN. The
    signed flow_token maps Meta's later data-exchange call back to THIS action.
    `lead` is a line to put above the card's own words."""
    # Recheck immediately before rendering the card. The balance can change after
    # the action was first armed (for example, another app or WhatsApp payment).
    # Never dispatch a card whose numeric balance is already stale.
    if not _has_live_funds(pa, user):
        return False
    summary = _flow_summary(pa)
    pa.payload["flow_summary"] = summary
    # Persisted so the Flow endpoint can re-render the same screen on a wrong
    # PIN or a BACK without recomputing it from a payload that may have moved on.
    # Opened from the chat, the approved PIN page's button reads "Confirm" (the
    # forms read "Pay" / "Send").
    fields = {**_flow_fields(pa), "cta": "Confirm"}
    pa.payload["flow_fields"] = fields
    # Opens on the root, not the twin - the same reset every sibling sender does.
    # Without it this was the ONE sender that let a stale flow_screen survive: an
    # action re-armed after the transfer form (which sets flow_screen=PIN_CHAIN)
    # would have INIT/BACK answer PIN_CHAIN against a message opened on
    # PIN_SCREEN, and PIN_SCREEN -> PIN_CHAIN is not a declared route. Meta
    # refuses that navigation on the device, mid-payment.
    pa.payload["flow_screen"] = PIN_SCREEN
    pa.payload["flow_pin_tries"] = 0        # a fresh send is a fresh budget
    if not _touch(pa, state=FLOW_PIN_STATE, payload=pa.payload):  # persist so the token resolves
        return False
    # The card asks for the PIN only. The app link is not offered here: it is the
    # fallback for when this card cannot be sent (_arm_confirm).
    # The available balance rides in the card's small grey footer, under the
    # payment it is weighed against, rather than as another body line.
    body, cta, footer = summary, "Use PIN", fields.get("balance", "")
    if pa.action_type == "unlock":
        body = "Enter your existing PIN privately to continue using your account here."
        cta = "Verify identity"
        footer = ""
    if lead:
        body = f"{lead}\n\n{body}"
    # "unlock" re-verifies the owner after a lull - no money moves, so the
    # card should never claim to be a payment.
    header = "Confirm identity" if pa.action_type == "unlock" else "Confirm payment"
    res = send_flow(
        pa.msisdn, sign_flow_token(pa),
        header=header, body=body,
        # fields comes from _flow_fields, which completes every branch with the
        # balance and the narration - so this spread stays complete by
        # construction rather than by remembering to update it.
        screen=PIN_SCREEN, screen_data=pin_contract({**fields, "error": ""}),
        cta=cta, footer=footer,
        # The one send that asks US which screen to open on. A Flow card cannot
        # be recalled or expired by the business that sent it, so with `navigate`
        # this card kept opening a live-looking PIN pad forever - including after
        # the payment had gone through. The money was never at risk (the token
        # stops resolving the moment the action leaves the PIN state, so a second
        # submit checks no PIN and moves nothing), but the customer was invited to
        # type their PIN into a completed payment and only told afterwards. Asking
        # the endpoint on open means a finished payment answers with its outcome
        # and the pad never appears.
        on_open="data_exchange",
    )
    if not res.get("success"):
        return False
    # The provider may spend time opening the Flow. Re-read before accepting
    # the dispatch as usable, so a card that became unaffordable while opening
    # cannot proceed to PIN submission.
    return _has_live_funds(pa, user, notify=True)


def _send_identity_flow(pa: PendingAction, kind: str, fallback_state: str = "") -> bool:
    """Collect a BVN/NIN in the encrypted Flow rather than the chat. True if the
    Flow was dispatched; False to fall back to asking in the thread.

    Same reasoning as the PIN: WhatsApp has no view-once for text and lets only
    the SENDER delete a message, so anything typed into the thread stays in the
    customer's own history indefinitely. An identity number is exactly what
    should not sit there.

    Unlike the PIN this does NOT fail closed. A PIN in a chat is catastrophic and
    worth refusing service over; a BVN in the customer's own thread is bad but is
    what happens today, and failing closed would block every signup on any deploy
    where Flows are not configured. The fallback says how to remove it instead.
    """
    if not flows_live():
        return False
    pa.payload["id_kind"] = kind
    pa.payload["flow_screen"] = IDENTITY_SCREEN          # opens on the root, not the twin
    # Where this step goes if its answer arrives in the CHAT instead. Recorded at
    # arm time rather than re-derived: the same value already picks the chat
    # state on a send failure below, and _accept_identity_in_chat needs it for a
    # customer who simply typed the number rather than tapping the screen.
    pa.payload["id_fallback_state"] = fallback_state or kind
    _touch(pa, state=FLOW_ID_STATE, payload=pa.payload)   # persist so the token resolves
    which = kind.upper()
    res = send_flow(
        pa.msisdn, sign_identity_token(pa),
        header="Verify your identity", body=f"Enter your {which} privately - it never appears in this chat.",
        screen=IDENTITY_SCREEN,
        screen_data={"summary": f"Enter your 11-digit {which}", "label": which, "error": ""},
        cta="Enter securely",
    )
    if res.get("success"):
        return True
    # Dispatch failed: put the action back where the chat fallback expects it,
    # otherwise it would sit in a Flow state with no Flow open. Account setup
    # parks both ID types in one "bvn" entry state, so it names its own.
    _touch(pa, state=fallback_state or kind, payload=pa.payload)
    log.warning("wa_identity_flow_send_failed kind=%s pa=%s detail=%r", id_type(kind), pa.id,
                res.get("error_detail", ""))
    return False


def _send_identity_code_flow(pa: PendingAction) -> bool:
    """The page for the code we texted for a BVN or NIN, opened on its own. It is
    normally the second page of that form, which cannot be reopened half-way."""
    if not flows_live():
        return False
    data = _identity_otp_screen(pa)["data"]
    before = pa.payload.get("flow_screen")
    pa.payload["flow_screen"] = CODE_SCREEN
    _touch(pa, state=FLOW_ID_STATE, payload=pa.payload)
    res = send_flow(
        pa.msisdn, sign_identity_token(pa),
        header="Verify your identity", body="Enter the code privately - it never appears in this chat.",
        screen=CODE_SCREEN, screen_data=data, cta="Enter securely",
    )
    if res.get("success"):
        return True
    pa.payload["flow_screen"] = before
    _touch(pa, state=FLOW_ID_STATE, payload=pa.payload)
    log.warning("wa_identity_code_flow_send_failed pa=%s detail=%r", pa.id, res.get("error_detail", ""))
    return False


def _send_email_flow(pa: PendingAction, step: str) -> bool:
    """Run the email step in the encrypted Flow, the same way BVN and NIN run.

    Two halves on one open Flow: the address (unmasked - it is not a secret and
    has to be typed correctly), then the 6-digit code (masked). The code is the
    reason this exists: it is a bearer credential for ten minutes, and typing it
    into the thread leaves it in the customer's history long after that.

    Like the identity Flow and unlike the PIN, this does NOT fail closed - a
    deploy without Flows configured still verifies email in the chat.
    """
    if not flows_live():
        return False
    pa.payload["id_kind"] = "email"
    pa.payload["id_step"] = step
    pa.payload["flow_screen"] = EMAIL_SCREEN if step == "address" else CODE_SCREEN
    _touch(pa, state=FLOW_ID_STATE, payload=pa.payload)   # persist so the token resolves
    if step == "address":
        screen, data = EMAIL_SCREEN, {"summary": "What's your email address?",
                                      "label": "Email address", "error": ""}
        body = "Enter your email privately - it never appears in this chat."
    else:
        destination = pa.payload.get("code_target_label") or "your email address"
        screen, data = CODE_SCREEN, {
            "summary": f"Enter the 6-digit code we sent to {destination}",
            "label": "Email code", "error": ""}
        body = "Enter the code privately - it never appears in this chat."
    res = send_flow(
        pa.msisdn, sign_identity_token(pa),
        header="Verify your email", body=body,
        screen=screen, screen_data=data, cta="Enter securely",
    )
    if res.get("success"):
        return True
    # Dispatch failed: put the action back where the chat fallback expects it.
    _touch(pa, state=("email_address" if step == "address" else "email"), payload=pa.payload)
    log.warning("wa_email_flow_send_failed step=%s pa=%s detail=%r", step, pa.id,
                res.get("error_detail", ""))
    return False


def _approve_url(pa: PendingAction) -> str:
    """The https hand-off for approving this action in the app, or "" when no
    public origin is configured. https because WhatsApp renders only http(s) as
    tappable; the page at the other end bounces into `zitch://waapprove`, where
    the app authenticates the customer's biometric on-device and submits the
    SAME transaction PIN the other channels verify.

    The token binds the action to its owner, so a forwarded link redeems for
    nobody else - but it still names an approval, which is why the bounce page
    shows nothing about the action itself.
    """
    base = (_links().get("API_BASE") or "").rstrip("/")
    if not base:
        return ""
    short = (_links().get("SHORT_BASE") or "").rstrip("/")
    code = _approve_code(pa) if short and pa.pk else ""
    if code:
        # The approved design's short link; zitch.ng forwards /a/* to the API.
        return f"{short}/a/{code}"
    return f"{base}/wa/approve/{sign_approve_token(pa)}"


#: No 0/O or 1/l/I, so a code read off a screen is typed back right.
_CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"


def _approve_code(pa: PendingAction) -> str:
    """This action's short approve code, minted once. A code is only a pointer:
    /a/<code> resolves it back to the signed hand-off and re-runs every check."""
    from django.db import IntegrityError

    if pa.approve_code:
        return pa.approve_code
    for _ in range(5):
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        try:
            with db_transaction.atomic():
                updated = PendingAction.objects.filter(pk=pa.pk, approve_code__isnull=True).update(
                    approve_code=code)
        except IntegrityError:
            continue
        if updated:
            pa.approve_code = code
            return code
        pa.approve_code = PendingAction.objects.filter(pk=pa.pk).values_list(
            "approve_code", flat=True).first()
        return pa.approve_code or ""
    return ""


def _pending_spend_amount(pa: PendingAction) -> Decimal | None:
    """The live amount this pending action will debit from the NGN wallet.

    Used at the confirmation boundary, not only at execution time. The customer
    must never see a PIN card saying "available balance X" when the actual
    spendable wallet balance can no longer cover the action.
    """
    if pa.action_type == "unlock":
        return None
    p = pa.payload or {}
    raw = p.get("amount")
    if pa.action_type in ("data", "cable") and p.get("price") is not None:
        raw = p.get("price")
    try:
        amount = Decimal(str(raw))
    except (InvalidOperation, TypeError):
        return None
    if amount <= 0:
        return None
    if pa.action_type == "transfer":
        # The bank's transfer fee is debited with the transfer (wallet.transfer_fees).
        try:
            amount += Decimal(str(p.get("fee") or "0"))
        except (InvalidOperation, TypeError):
            pass
    return amount


def _fresh_wallet_balance(user) -> Decimal:
    """Read the spendable NGN wallet balance from the database."""
    wallet = get_or_create_wallet(user)
    try:
        wallet.refresh_from_db(fields=["balance"])
    except Exception:  # noqa: BLE001 - a newly created unsaved test double may not refresh
        pass
    return customer_spendable_balance(user, wallet=wallet)


def _has_live_funds(pa: PendingAction, user, *, notify: bool = True) -> bool:
    """Re-check funds immediately before a payment confirmation opens."""
    amount = _pending_spend_amount(pa)
    if amount is None:
        return True
    try:
        balance = _fresh_wallet_balance(user)
    except Exception:  # noqa: BLE001
        log.exception("could not refresh wallet before confirm pa=%s", pa.id)
        return True
    if balance >= amount:
        return True
    if pa.pk is not None and not _still_open(pa):
        return False        # its PIN passed: what is missing is this payment's own money
    _clear_actions(pa.msisdn)
    p = pa.payload or {}
    if notify and pa.action_type == "transfer" and p.get("account") and p.get("bank_name"):
        _low_balance(user, pa.msisdn, balance, amount, p["account"], p["bank_name"],
                     bank=_bank_on_file(SimpleNamespace(bank_name=p["bank_name"],
                                                        bank_code=p.get("bank_code", ""))),
                     name=p.get("name", ""), note=p.get("narration", ""))
    elif notify:
        reply(pa.msisdn, f"Insufficient balance. You have {_money(balance)}, but this payment needs {_money(amount)}. You were not charged.")
    return False


_ACTION_PRODUCTS = {
    "convert": "fx",
    "savings_create": "savings",
    "loan_repay": "loans",
}


def _unavailable_product_for_action(pa: PendingAction) -> str:
    """Customer message when an old action belongs to a disabled local product."""
    product = _ACTION_PRODUCTS.get(pa.action_type, "")
    return PRODUCT_MESSAGES[product] if product and not product_available(product) else ""


def _arm_confirm(pa: PendingAction, user) -> bool:
    """Require the secure PIN Flow or PIN-backed Zitch app approval."""
    unavailable = _unavailable_product_for_action(pa)
    if unavailable:
        _clear_actions(pa.msisdn)
        reply(pa.msisdn, unavailable)
        return False
    if not _has_live_funds(pa, user):
        return False

    # No PIN on the account: arming a confirm produces a screen the customer can
    # never satisfy - which is what "No transaction PIN set on this account"
    # was. Send them to set one instead of into a dead end.
    if not user.transaction_pin:
        _clear_actions(pa.msisdn)
        reply(pa.msisdn, "🔐 You haven't set a transaction PIN yet - it's what authorises "
                         "your payments.\n\nReply *reset pin* to set your "
                         "6-digit PIN now, then try again.")
        return False
    if flows_live() and _send_pin_flow(pa, user):
        return True
    if pa.pk is not None and not _still_open(pa):
        # The card went out but the balance no longer covers the payment:
        # _send_pin_flow already said so ("You were not charged") and removed
        # the action. Saving it again here would revive a payment the customer
        # was just told was dropped, and the fallbacks below would answer
        # "armed" for a payment that no longer exists - or is already on its way.
        return False
    if _pin_in_chat_allowed():
        _touch(pa, state="pin", payload=pa.payload)
        return True
    if _approve_url(pa):
        pa.payload["app_approval_only"] = True
        _touch(pa, state="pin", payload=pa.payload)
        return True
    # Never ask a production user to disclose their permanent transaction PIN
    # in a chat. Clear the armed action so a later message cannot execute it.
    pa.state = "blocked"
    _clear_actions(pa.msisdn)
    reply(pa.msisdn, _confirm_prompt(pa))
    return False


def _confirm_prompt(pa: PendingAction) -> str:
    if pa.state == "blocked":
        return "Secure confirmation is temporarily unavailable. Please try this payment again shortly or contact Zitch support."
    if pa.payload.get("app_approval_only"):
        return (f"🔐 Confirm this payment securely:\n{_approve_url(pa)}\n\n"
                'Or reply "cancel".')
    if pa.state == FLOW_PIN_STATE:
        # The secure Flow is already open and carries its own confirm button, so
        # this line must NOT restate the ask. It used to fall through to the
        # dev/test text below, which put "Reply with your PIN to confirm" in a
        # production thread - a second, contradictory prompt inviting exactly
        # what the Flow exists to keep out, right beneath the Flow itself.
        cta = "Use PIN"
        return (f"🔐 Tap *{cta}* on the secure card above - your PIN stays private "
                "and never appears in this chat. Or reply \"cancel\".")
    # Only reachable in dev/test - production arms a Flow or an SMS code and
    # fails closed rather than ask for a PIN here. The delete advice rides along
    # anyway, so the one prompt that can put a PIN in a thread also says how to
    # get it out: WhatsApp lets the sender delete, and nobody else.
    return ("Reply with your PIN to confirm, or \"cancel\".\n"
            "_Delete your PIN message afterwards (press and hold -> Delete -> Delete for everyone)._")


def _send_confirm(pa: PendingAction, msisdn: str, body: str, logo: str = "") -> None:
    """The confirm card, in the CHAT - and nothing at all when the secure Flow
    is already one.

    The Flow message body IS this summary (`_send_pin_flow` sends
    `_flow_summary(pa)`) and it carries the confirm button. Sending this
    afterwards stacked two cards in the thread saying the same thing, one of them
    unactionable, with the real one scrolled above it - and the second card
    invited a tap it could not service. One PIN request, one card.

    App approval and the dev/test PIN prompt use this chat card.
    """
    if pa.state == FLOW_PIN_STATE:
        return None
    # The note goes with the details, above the "enter your PIN" prompt, so the
    # customer confirms what they wrote alongside what it will cost. Every chat
    # confirm card is built by a different function; this is the one funnel they
    # all pass through, so it is the only place that cannot be forgotten.
    if body and pa.action_type in ("electricity", "cable"):
        # The chat fallback needs the same fee and total as the secure PIN screen.
        key = "price" if pa.action_type == "cable" else "amount"
        if pa.payload.get("charge") and pa.payload.get(key):
            body = "\n".join([body, *_fee_lines(pa.payload, Decimal(pa.payload[key]))])
    note = _narration(pa)
    if body and note:
        body = f"{body}\n📝 {note}"
    balance = _flow_balance_line(pa)
    if body and balance:
        body = f"{body}\n💰 {balance}"
    text = f"{body}\n\n{_confirm_prompt(pa)}" if body else _confirm_prompt(pa)
    return reply_image(msisdn, logo, text) if logo else reply(msisdn, text)


def active_link_for(msisdn: str) -> WhatsAppLink | None:
    return WhatsAppLink.objects.select_related("user").filter(
        wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE).first()


def is_awaiting_pin(msisdn: str) -> bool:
    """True if a PIN or one-time code may come next - so the webhook masks any short
    number. Covers an in-progress money flow AND an open sign-up or sign-in, so
    neither is ever written to the message log in clear. The sign-up address and
    BVN pages wait for something else (see is_awaiting_bvn)."""
    from .flows import FLOW_ADDRESS_STATE, FLOW_BVN_STATE

    pa = _current_action(msisdn)
    if pa and pa.state in ("pin", FLOW_PIN_STATE):
        return True
    ob = _current_onboarding(msisdn)
    return bool(ob and (ob.step in ("pin", "pin_confirm") or ob.step.startswith("flow_"))
                and ob.step not in (FLOW_ADDRESS_STATE, FLOW_BVN_STATE))


def is_awaiting_amount(msisdn: str) -> bool:
    """True if six digits typed now may be the amount an open step or form is for, so
    the log keeps them. The assistant's own question counts when it asked for one."""
    pa = _current_action(msisdn)
    if pa is None or pa.action_type != "clarify":
        return pa is not None
    return asks_amount((pa.payload or {}).get("question"))


def is_awaiting_bvn(msisdn: str, said: str = "0") -> bool:
    """True if the current flow expects a BVN next (the in-chat virtual-account
    onboarding) - so the webhook masks it and the BVN never reaches the message
    log in clear, the same protection PINs get. At the sign-up form's BVN page a
    message with no number in it (`said`), in digits or in words, is a question, and
    support can read it."""
    pa = _current_action(msisdn)
    if pa is None:
        from .flows import FLOW_BVN_STATE

        return (bool(re.search(r"\d", said or ""))
                or numbers_left(said) >= SECRET_LENGTH) and WaOnboarding.objects.filter(
            msisdn=msisdn, step=FLOW_BVN_STATE, expires_at__gte=timezone.now()).exists()
    if is_retired_setup(pa):
        return True
    if pa.action_type == "add_account" and pa.state == "bvn":
        return True
    # An identity Flow is OPEN. The secure screen is where the number is meant to
    # go, but the chat is where some customers put it anyway - and it is now read
    # rather than refused, so it has to be masked here too. It always should have
    # been: the log wrote the number in clear either way, and refusing to act on
    # it never stopped it arriving.
    #
    # Only the 11-digit identity NUMBER needs adding here: a bare 6-digit code
    # is already masked by the webhook's shape rule, and the email address is
    # not a secret.
    if pa.state == FLOW_ID_STATE:
        return (str(pa.payload.get("id_kind", "")).lower() in ("bvn", "nin")
                and not pa.payload.get("id_otp_hash"))
    # The chat KYC flow collects a BVN/NIN too; the same masking must cover it or
    # an identity number typed there would land in the log in clear.
    return pa.action_type == "kyc" and pa.state in ("bvn", "nin")


def parse_amount(text: str) -> Decimal | None:
    """Nigerian shorthand -> amount. '5k'->5000, '2m'->2_000_000, '1,500'->1500.

    Trailing punctuation is stripped, because people write amounts inside
    sentences: "12300. Moniepoint 01827364728 cravings" was refused outright over
    the full stop, and the customer got a blank form instead of the transfer they
    had fully described. A leading currency symbol is stripped for the same reason.
    """
    t = text.strip().lower().replace(",", "").replace("₦", "").replace("ngn", "").strip()
    t = t.strip(".:;!?*_-\u2019'\"")
    # "N4,000" and "#4000" are how naira is typed on a phone keyboard with no ₦,
    # and "4000naira" with no space; all three read as nothing before.
    t = re.sub(r"^[n#](?=\d)", "", t)
    t = t.removesuffix("naira").rstrip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km])?", t)
    if not m:
        return None
    try:
        val = Decimal(m.group(1))
    except InvalidOperation:
        return None
    val *= {"k": 1000, "m": 1_000_000}.get(m.group(2), 1)
    # Whole kobo only, rounded down, as common.http.parse_amount does for the app
    # and the Flow form. "airtime 100.555" used to reach the ledger unrounded:
    # the row was stored as 100.56 while the wallet moved by 100.555, the purchase
    # was then refused as a mismatch and refunded, and each attempt left the
    # customer a kobo ahead with the ledger out of step with the balance.
    # Only an amount finer than a kobo is touched; "5000" stays "5000" so the
    # stored form of an ordinary amount does not change.
    if val.as_tuple().exponent < -2:
        val = val.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return val if val > 0 else None


def _money(amount: Decimal) -> str:
    return f"₦{amount:,.2f}"


# --------------------------------------------------------------------------- #
# pending-action helpers (one in-progress flow per number)
# --------------------------------------------------------------------------- #
#: Pages opened in a browser (identity verification, the sign-up link). They
#: are not chat flows: the chat neither answers them nor times them out, and
#: each checks its own link binding.
_BROWSER_ACTIONS = ("verification_web", "signup_web")


def _current_action(msisdn: str) -> PendingAction | None:
    """The LIVE flow for this number.

    An expired row is not returned - and deliberately not deleted here either.
    Deleting it on read is what made a timeout invisible: the flow vanished
    mid-payment and the next message was answered as if it had never existed.
    `_announce_timeout` clears it, after saying so.
    """
    return PendingAction.objects.filter(
        msisdn=msisdn, expires_at__gte=timezone.now()).exclude(
            action_type__in=_BROWSER_ACTIONS).order_by("-created").first()


#: Flows that end in a charge: a payment, a purchase, or the step choosing one.
_MONEY_FLOWS = frozenset((
    "transfer", "airtime", "data", "electricity", "cable", "exam", "convert",
    "savings_create", "loan_repay", "qr", "pick_service",
))


#: How long after an action expires its timeout is still worth announcing.
TIMEOUT_NOTICE_WINDOW = timedelta(hours=1)


def _expired_actions(msisdn: str):
    """Chat flows on this number that ran out of time and were not cleared yet.

    An AUTHORISED payment is never one of them. "Nothing was charged" is the one
    thing we cannot promise about a row whose money may already be moving in the
    worker, and deleting it would erase the only record of a payment that has to
    be reconciled rather than forgotten.
    """
    return PendingAction.objects.filter(
        msisdn=msisdn, expires_at__lt=timezone.now()).exclude(
            state=EXECUTING_STATE).exclude(action_type__in=_BROWSER_ACTIONS)


#: What answers each choice in account setup. The same words
#: _advance_add_account reads.
_SETUP_ANSWERS = {
    "id_type": ("1", "bvn", "2", "nin"),
    "verification_method": ("1", "sms", "otp", "sms otp", "2", "face", "face verification"),
}


def _late_setup_answer(user, msisdn: str, text: str) -> bool:
    """Take an answer to "BVN or NIN?" / "SMS or face?" that came after its five
    minutes. Returns whether the message was used.

    22 Dec 2026: a customer answered "1" (BVN) 28 minutes after the question, and
    again 12 minutes after the next one. Both times "1" was read as the first menu
    option, so they were asked for their PIN and shown a balance, and never got
    past the question. Nothing is authorised by these choices: they only pick
    which secure form opens, and account setup checks everything again.

    Only the newest thing on this number counts, and only while its timeout would
    still be announced: "1" after anything else is the menu.
    """
    late = _expired_actions(msisdn).exclude(action_type="clarify").order_by("-created").first()
    if (late is None or late.user_id != user.pk or late.action_type != "add_account"
            or late.expires_at < timezone.now() - TIMEOUT_NOTICE_WINDOW
            or text.strip().lower() not in _SETUP_ANSWERS.get(late.state, ())):
        return False
    # Asked and answered: whatever happens next, a second "1" is the menu.
    _expired_actions(msisdn).delete()
    if get_or_create_wallet(user).account_number:
        # The account arrived in the meantime, and the message that said so ends
        # with "reply 1 to see your balance". The question is no longer open.
        return False
    _start_add_account(user, msisdn, late=(late, text))
    return True


def _announce_timeout(msisdn: str, lead: str = "") -> bool:
    """Tell the customer their flow ran out of time, then clear it. Returns
    whether anything had in fact expired. `lead` is a line to put above it.

    Worth a message of its own because the two windows are short by design: a
    customer who steps away mid-payment comes back to a thread that says what
    happened, rather than to silence and a payment of unknown status.
    """
    expired = _expired_actions(msisdn)
    # An unanswered question from the assistant is not a flow that timed out:
    # nothing was started, so there is nothing to report. It just goes.
    expired.filter(action_type="clarify").delete()
    stale = expired.order_by("-created").first()
    if stale is None:
        return False
    armed = stale.state in _AWAITING_PIN_STATES
    lead = f"{lead}\n\n" if lead else ""
    expired.delete()
    # Only news while the customer could still be expecting it. A form opened
    # from the menu and never touched, or one left by a re-link, can expire days
    # before the next message - and "that request timed out" then answers a
    # question nobody asked, ahead of the one they did.
    if stale.expires_at < timezone.now() - TIMEOUT_NOTICE_WINDOW:
        return False
    if is_retired_setup(stale) or stale.action_type in ("kyc", "add_account", "unlock", "setpin"):
        purpose = "identity confirmation" if stale.action_type == "unlock" else "secure setup"
        restart = {
            "kyc": "Reply *8* to continue verification.",
            "unlock": "Repeat your request to confirm your identity securely.",
            "setpin": "Reply *reset pin* to continue securely.",
        }.get(stale.action_type, "Reply *6* to continue account setup, or choose another menu option.")
        reply(msisdn, f"{lead}⌛ That {purpose} session expired. Your saved account details and completed "
                      f"verification are unchanged.\n\n{restart}")
        return True
    mins = int((PIN_TTL if armed else FLOW_TTL).total_seconds() // 60)
    what = "That payment wasn't confirmed in time" if armed else "That request timed out"
    # Only a flow that could have charged something says nothing was: saying it
    # after editing a saved recipient reads as if money had been at stake.
    charged = " and nothing was charged" if stale.action_type in _MONEY_FLOWS else ""
    reply(msisdn, f"{lead}⌛ {what} - it expired after {mins} minute{'' if mins == 1 else 's'}"
                  f"{charged}.\n\nStart again whenever you're ready.")
    return True


def _clear_actions(msisdn: str, *, include_web: bool = False) -> None:
    # Authorised money actions remain until the worker has recorded their result.
    # Ordinary chat navigation must not erase an independent browser verification.
    # Submitted verification may already be at the bank, including an uncertain
    # result awaiting review. Cancelling chat cannot revoke that provider request.
    from django.db.models import Q
    rows = PendingAction.objects.filter(msisdn=msisdn).exclude(
        Q(state=EXECUTING_STATE) & ~Q(action_type="unlock")).exclude(
            action_type="verification_web", state__in=("web_processing", "web_review"))
    if not include_web:
        rows = rows.exclude(action_type="verification_web")
    # The sign-up link is never cleared from the chat: it holds no payment, and
    # "cancel" or "menu" must not strand a customer half way through sign-up.
    rows.exclude(action_type="signup_web").delete()


def retire_unsubmitted_actions(user, msisdns) -> int:
    """Expire what a number armed once it stops being this customer's channel.

    The chat refuses an unlinked number, but a confirm it armed while linked
    stays reachable through the secure Flow and the app hand-off until its own
    deadline. An authorised (executing) payment keeps running, as does browser
    verification, which checks its own link binding.
    """
    numbers = [m for m in set(msisdns) if m]
    if not numbers:
        return 0
    return (PendingAction.objects.filter(user=user, msisdn__in=numbers)
            .exclude(state=EXECUTING_STATE).exclude(action_type__in=_BROWSER_ACTIONS)
            .update(expires_at=timezone.now()))


def _channel_linked(user, msisdn: str) -> bool:
    return WhatsAppLink.objects.filter(user=user, wa_msisdn=msisdn,
                                       status=WhatsAppLink.ACTIVE).exists()


#: States in which a payment is armed and waiting for the customer to authorise
#: it through app approval, the secure PIN Flow, or a local test PIN.
_AWAITING_PIN_STATES = {"pin", FLOW_PIN_STATE}


def _flow_deadline(state: str, payload: dict | None = None):
    """When a flow in `state` goes stale.

    An armed payment and a half-typed one are not the same risk. Before the PIN
    step the flow holds answers - an amount, a meter number - and the customer
    may reasonably take a minute to find the next one. Once it is ARMED, it is a
    payment that will execute on six digits, and an armed payment left sitting in
    an unattended chat is the thing worth cutting short: whoever picks the phone
    up next should find an expired flow, not a live one.

    The armed window is deliberately not as short as it could be. The production
    path is the secure Flow's PIN pad - tap the card, wait for the native form,
    type six digits - and a window that expires mid-typing does not protect
    anyone, it just makes customers start over and type their PIN twice.
    A flow waiting on an SMS/email CODE is the exception, and it is not an armed
    payment: nothing executes on six digits there, the code itself is the gate, and
    it was sent to the account's own phone with a stated ten-minute life. Cutting the
    action off at two minutes made the SMS's promise false and the only chat route
    out of a 24h PIN lockout unusable on any network where a text takes a minute to
    land - the customer then met a "that payment expired" sweep for a payment that
    never existed. So while a code is armed the deadline tracks the CODE, plus a
    grace to actually type it; once it is consumed and popped from the payload, the
    ordinary clocks resume for the PIN pair that follows.
    """
    for key in ("pin_reset_otp_exp", "id_otp_exp", "code_exp"):
        raw = (payload or {}).get(key)
        if not raw:
            continue
        try:
            code_exp = timezone.datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            continue
        return max(code_exp + PIN_TTL, timezone.now() + FLOW_TTL)
    return timezone.now() + (PIN_TTL if state in _AWAITING_PIN_STATES else FLOW_TTL)


def _still_open(pa: PendingAction) -> bool:
    """Whether this action is still there and its PIN has not passed yet."""
    return PendingAction.objects.filter(pk=pa.pk).exclude(state=EXECUTING_STATE).exists()


def _touch(pa: PendingAction, **fields) -> bool:
    """Save the action. False when there was nothing left to save: it is gone, or
    its PIN passed and it is no longer the chat's to change."""
    for k, v in fields.items():
        setattr(pa, k, v)
    # Computed from the state the flow is moving TO, so arming the confirm starts
    # the shorter clock in the same save that arms it. The payload goes too, so a
    # live code challenge keeps its own (longer) deadline rather than being reset
    # to the armed-payment clock by an unrelated save.
    pa.expires_at = _flow_deadline(pa.state, pa.payload)
    if pa.pk is None:
        pa.save()
        return True
    # An UPDATE only. A plain save() INSERTs when the UPDATE finds no row, so a
    # flow that another request had just cancelled, or an execution had just
    # finished and deleted, came back to life with its confirm still armed.
    # A queryset update, not save(force_update=True): that marks the enclosing
    # transaction for rollback when the row is gone.
    # Nor does it write over an authorised payment. This copy may be older than
    # the PIN: saving it put the payment back to waiting, where "cancel" deleted
    # it and said nothing was sent.
    values = {f.attname: getattr(pa, f.attname) for f in PendingAction._meta.concrete_fields
              if not f.primary_key and f.name != "created"}
    if not PendingAction.objects.filter(pk=pa.pk).exclude(
            state=EXECUTING_STATE).update(**values):
        log.info("wa_pending_action_gone pk=%s", pa.pk)
        return False
    return True


# --------------------------------------------------------------------------- #
# Test-only, no-CLI simulation commands
# --------------------------------------------------------------------------- #
_SIMULATION_SETUP_COMMANDS = {
    "simulate setup", "simulation setup", "test setup", "setup simulation",
}
_SIMULATION_KYC_COMMANDS = {
    "simulate kyc", "simulate identity", "simulate verification",
}
_SIMULATION_DEPOSIT_COMMAND = re.compile(
    r"^(?:simulate|simulation|test)\s+(?:deposit|fund|funding)(?:\s+(.+))?$"
)


def _is_simulation_command(low: str) -> bool:
    return (low in _SIMULATION_SETUP_COMMANDS
            or low in _SIMULATION_KYC_COMMANDS
            or bool(_SIMULATION_DEPOSIT_COMMAND.fullmatch(low)))


def _chat_simulation_allowed() -> bool:
    """Both switches must say this is a deliberate fake-money deployment.

    An active WhatsAppLink authenticates which account is changed, so the
    command needs no shared secret in the chat. Turning WEMA_SIMULATION off
    removes the command's power even if the second switch is accidentally left.
    """
    wema_cfg = getattr(settings, "WEMA", {}) or {}
    deliberate = (getattr(settings, "ALLOW_PRODUCTION_SIMULATION", False)
                  or getattr(settings, "DEBUG", False)
                  or getattr(settings, "TESTING", False))
    return bool(wema_cfg.get("SIMULATION") and deliberate)


def _handle_simulation_command(user, msisdn: str, low: str) -> None:
    """Prepare the linked account for an end-to-end fake-money walkthrough.

    This runs before pending-action dispatch, so it can safely replace the BVN
    Flow currently open in the chat. It is deliberately absent from the menu.
    """
    if not _chat_simulation_allowed():
        return reply(msisdn, "🧪 Simulation commands are disabled on this deployment.")

    _clear_actions(msisdn)
    try:
        if low in _SIMULATION_SETUP_COMMANDS:
            from accounts.views import apply_simulated_kyc

            with db_transaction.atomic():
                account_number, state = apply_simulated_kyc(user, 3)
                wallet = get_or_create_wallet(user)
                target = Decimal("50000")
                gap = target - wallet.balance
                # Idempotent setup: bring a fresh account up to ₦50k, but do not
                # add another ₦50k when the command is repeated.
                if gap >= Decimal("100"):
                    wallet, _ = wallet_views.apply_simulated_deposit(user, gap)
            account_line = account_number or "mock account provisioning pending"
            return reply(
                msisdn,
                "🧪 *Simulation ready*\n\n"
                f"✅ Identity: Tier {state['tier']} (BVN/NIN simulated)\n"
                f"✅ Funding account: {account_line}\n"
                f"✅ Mock balance: {_money(wallet.balance)}\n\n"
                "No real BVN, partner-bank deposit or bank transfer was used. "
                "Reply *reset pin* next, then test balance and a small payment.",
            )

        if low in _SIMULATION_KYC_COMMANDS:
            # This is the realistic walkthrough: contact ownership is proved by
            # genuinely delivered Termii/Resend codes, while the two government-ID
            # lookups remain local mocks. Refuse to start if either real contact
            # rail is absent (or a fixed test OTP would short-circuit delivery).
            if _kyc_test_code(user):
                return reply(
                    msisdn,
                    "⚠️ A fixed test OTP is still enabled for this account. Disable it "
                    "before testing real SMS and email delivery.",
                )
            missing = []
            if not sms_live():
                missing.append("Termii SMS")
            if not email_live():
                missing.append("Resend email")
            if missing:
                return reply(
                    msisdn,
                    "⚠️ Interactive verification needs real " + " and ".join(missing)
                    + " delivery configured first.",
                )

            with db_transaction.atomic():
                user.phone_verified = False
                user.email_verified = False
                user.bvn_verified = False
                user.nin_verified = False
                # Erase earlier simulated identity markers. The digits entered in
                # the coming Flow are never stored; successful mock steps receive
                # fresh per-user simulation hashes in _kyc_submit_identity.
                user.bvn_hash = ""
                user.bvn_last4 = ""
                user.nin_hash = ""
                user.nin_last4 = ""
                user.recompute_tier()
                user.save(update_fields=[
                    "phone_verified", "email_verified", "bvn_verified", "nin_verified",
                    "bvn_hash", "bvn_last4", "nin_hash", "nin_last4", "tier",
                ])

            reply(
                msisdn,
                "🧪 *Interactive verification ready*\n\n"
                "📲 Phone code: real delivery through Termii\n"
                "📧 Email code: real delivery through Resend\n"
                "🪪 BVN and NIN: enter test 11-digit values in the private Flow; "
                "verification is simulated and no identity provider is contacted.",
            )
            return _start_kyc(user, msisdn)

        match = _SIMULATION_DEPOSIT_COMMAND.fullmatch(low)
        raw_amount = (match.group(1) if match else "") or "50000"
        amount = parse_amount(raw_amount)
        wallet, reference = wallet_views.apply_simulated_deposit(user, amount)
        return reply(msisdn, f"🧪 Simulated deposit credited: {_money(amount)}\n"
                      f"Balance: {_money(wallet.balance)}\nReference: {reference}")
    except ValueError as exc:
        return reply(msisdn, f"⚠️ {exc}")
    except Exception:
        log.exception("wa_simulation_command_failed user=%s", user.pk)
        return reply(msisdn, "⚠️ The simulation setup couldn't finish. Please try again shortly.")


# --------------------------------------------------------------------------- #
# entry point (called by the webhook, after dedupe)
# --------------------------------------------------------------------------- #
#: Asking for the customer's own account number, once read (understanding.py).
_OWN_NUMBER = ("account number", "my account number")

#: The message being read is a voice note's transcript.
_SPOKEN: contextvars.ContextVar[bool] = contextvars.ContextVar("wa_spoken", default=False)


@contextmanager
def spoken(is_voice: bool = True):
    """Messages handled inside were heard, not typed (jobs.py)."""
    token = _SPOKEN.set(is_voice)
    try:
        yield
    finally:
        _SPOKEN.reset(token)


#: A question from the assistant that a name can answer.
_ASKS_FOR_A_NAME = re.compile(r"\b(?:who|whom|whose|name|bank|person|recipient|call)\b", re.I)


def _meant(user, msisdn: str, text: str) -> str:
    """The command a short message means ("Meni" is "menu", "Mi AZA?" is "my account
    number"), or "" to read it as it stands.

    With something open, the message may be the answer to it: "Meni" is also a
    person. So the guess is left alone where a name is being given, where it matches
    somebody or something on offer, and where the step's own reading comes first
    (_names_another_intent and _typed_beside_form know an account request too)."""
    own = understanding.asks_own_account(text)
    meant = understanding.command(text)
    if own and meant != "account details":
        meant = "my account number"
    if not meant or meant == text.strip().lower():
        return ""
    pa = _current_action(msisdn)
    if pa is None:
        return meant
    if pa.state == BENEFICIARY_NAME_STATE:
        return ""
    if _SPOKEN.get() and re.sub(r"[^\w ]", "", text).strip().lower() != meant:
        return ""               # a transcript is one guess already
    if pa.action_type == "clarify":
        return "" if _ASKS_FOR_A_NAME.search(str(pa.payload.get("question") or "")) else meant
    if pa.state == FLOW_PIN_STATE and _pending_reply_kind(text):
        return ""               # "cancel it" under a card says more than "cancel"
    if (pa.state in (FLOW_PIN_STATE, EXECUTING_STATE, "pin")
            or (pa.action_type == "transfer" and pa.state in ("amount", "account"))):
        return meant
    any_command = pa.state in (FLOW_FORM_STATE, FLOW_VTU_STATE)
    if own or not (any_command or meant in ("menu", "help", "cancel")):
        return ""
    return "" if _may_be_an_answer(pa, user, text) else meant


def _may_be_an_answer(pa: PendingAction, user, text: str) -> bool:
    """Whether these words are somebody this customer has paid, a bank, or one of the
    choices the open step offered."""
    from .people import find_recipients

    offered = " ".join(str(v) for v in (pa.payload or {}).values()).lower()
    return bool(find_recipients(user, text).rows or _match_banks(text)
                or text.strip().lower() in re.findall(r"[^\W\d_]+", offered))


def _close(pa) -> bool:
    """Delete this step unless its PIN has passed, in one statement. True only when
    this call removed it: nothing else may be told "Nothing was sent"."""
    return bool(PendingAction.objects.filter(pk=pa.pk).exclude(state=EXECUTING_STATE).delete()[0])


def _why_not_closed(pa) -> str:
    """What became of a payment that _close did not remove."""
    executing = PendingAction.objects.filter(pk=pa.pk, state=EXECUTING_STATE).exists()
    return PAYMENT_GOING_THROUGH if executing else PAYMENT_CLOSED


def _leave_for_guess(msisdn: str, pa) -> None:
    """Close `pa` for a menu or help that was guessed, and say so. Spelt right, both
    are as quiet as they have always been."""
    if pa is None or pa.action_type in ("clarify", "unlock"):
        return
    if not _close(pa):
        if pa.action_type in _MONEY_FLOWS:
            reply(msisdn, _why_not_closed(pa))
        return
    reply(msisdn, "Okay - leaving that transfer. Nothing was sent."
          if pa.action_type == "transfer" else "Okay - leaving that.")


@in_chat()
def handle_inbound(msisdn: str, text: str, *, list_reply: bool = False, list_tag: str = "") -> None:
    # A voice note's transcript and a picture's words come straight here.
    text = plain_letters((text or "").strip()[:MAX_TYPED])
    link = active_link_for(msisdn)
    if link is None:
        return _handle_unlinked(msisdn, text)

    user = link.user
    said = text
    if asks_pin_reset(text):
        text = "reset pin"      # however it was worded, one request from here on
    low = text.lower()

    # A frozen/suspended account is blocked on WhatsApp too. The app/admin gate
    # frozen users at the token layer, but WhatsApp auth is link-bound (not token),
    # so without this a frozen fraud account could keep transacting over chat -
    # freeze is the primary incident-response lever and must cover every surface.
    if not user.is_active:
        _clear_actions(msisdn)
        return reply(msisdn, "Your Zitch account is currently suspended. Please contact support.")

    # Honor marketing opt-out regardless of state (hard-rule #8).
    if low in ("stop", "unsubscribe", "stop promotions"):
        if link.marketing_opt_in:
            link.marketing_opt_in = False
            link.save(update_fields=["marketing_opt_in"])
        return reply(msisdn, "Done - you're unsubscribed from Zitch promotions. Reply \"menu\" to keep banking.")

    # Human handover: the bot stays silent; the agent replies from the console.
    convo = ConversationState.for_msisdn(msisdn)
    if convo.status == ConversationState.HUMAN:
        note(route="staff")
        return

    # A PIN typed here: one short warning, then the step that needed it. Whatever
    # else the message asked for is handled without the PIN in it.
    only_a_code = False
    if not list_reply:
        left = _code_typed(user, msisdn, said)
        if left is None:
            return None
        if left and left != said:
            return handle_inbound(msisdn, left)
        only_a_code = bool(said) and not left

    # "Meni", "balence", "Mi AZA?": from here on, the request itself.
    guess = None if list_reply else _meant(user, msisdn, text)
    if guess:
        text = low = guess
    dropped = _current_action(msisdn) if guess in ("menu", "help") else None

    # A sign-up that moved to its link and is not finished: "continue" (or a
    # greeting) sends a fresh link rather than the menu of an account that
    # cannot pay yet.
    if not user.transaction_pin:
        from . import signup_web

        if signup_web.chat_wants_link(user, msisdn, low) and _current_action(msisdn) is None:
            return signup_web.resend(user, msisdn)
        # A row id from an old list ("2") is not a menu number.
        reason = ("" if list_reply or understanding.language_request(text) == "en"
                  else signup_web.nudge_reason(user, low))
        if (reason and _current_action(msisdn) is None
                and signup_web.nudge(user, msisdn, reason)):
            return None

    if low in ("cancel", "quit"):
        pa = _current_action(msisdn)
        gone = pa is not None and pa.action_type in _MONEY_FLOWS and not _close(pa)
        _clear_actions(msisdn, include_web=True)
        if PendingAction.objects.filter(msisdn=msisdn, state=EXECUTING_STATE).exclude(action_type="unlock").exists():
            return reply(msisdn, "Your confirmed payment is already processing and cannot be cancelled here. "
                         "We will send its final result in this chat.")
        submitted = PendingAction.objects.filter(
            msisdn=msisdn, action_type="verification_web",
            state__in=("web_processing", "web_review")).order_by("-created").first()
        if submitted is not None:
            status = ("is already processing" if submitted.state == "web_processing"
                      else "has already been submitted and its final result is still unconfirmed")
            return reply(msisdn, f"Your address verification {status} and cannot be cancelled here. "
                         "Check your verification status before starting another request.")
        return reply(msisdn, PAYMENT_CLOSED if gone else 'Okay, cancelled. Reply "menu" for options.')

    # An in-progress flow consumes the message before any fresh command -
    # except an explicit menu/help reset.
    if low == "help":
        # The approved "help" answer is the help & information text, not the menu.
        _leave_for_guess(msisdn, dropped)
        _clear_actions(msisdn)
        return _do_support(msisdn)
    # "Hello" heard in a voice note closes nothing: it may be a word misheard.
    if low == "menu" or (low in ("hi", "hello", "start")
                         and not (_SPOKEN.get() and _current_action(msisdn))):
        _leave_for_guess(msisdn, dropped)
        _clear_actions(msisdn)
        return send_menu(msisdn)

    # A test setup command must be able to escape the BVN/PIN Flow that is
    # currently open; every other message still belongs to the pending action.
    if _is_simulation_command(low):
        return _handle_simulation_command(user, msisdn, low)

    # Historical setup commands cannot reopen the retired account product.
    if low in _RETIRED_SETUP_COMMANDS:
        return reply(msisdn, RETIRED_SETUP_MESSAGE)

    pa = _current_action(msisdn)
    if pa is not None and _tapped_an_older_list(msisdn, list_tag, pa):
        return reply(msisdn, "⌛ That list is from an earlier question, so nothing was selected. "
                             "Pick from the latest one, or reply \"menu\" to start again.")
    if (pa is not None and low == "reset pin" and pa.action_type != "setpin"
            and pa.state != EXECUTING_STATE):
        # Someone who can't remember their PIN can't finish the card that asks
        # for it, and no other step is waiting for these words.
        _clear_actions(msisdn)
        reply(msisdn, "Okay - leaving that.")
        return _start_pin_reset(user, msisdn)
    if pa is not None:
        # "e no gree open", "when?", "can I use the bank now?": answered beside the
        # step, before its own reading takes "no" for a cancel.
        if not list_reply and answers.beside(pa, user, msisdn, text, convo):
            return None
        return _advance(pa, user, msisdn, text)
    if not list_reply and (_late_setup_answer(user, msisdn, text)
                           or answers.expired_reset(user, msisdn, text)):
        return None
    # Nothing live - but if something just ran out, say so before treating this
    # message as the start of something new. The message itself is still handled
    # below, so "balance" after a timeout still answers with the balance.
    timed_out = _announce_timeout(msisdn, lead=PIN_IN_CHAT if only_a_code else "")
    if only_a_code:
        # A PIN or code with nothing waiting for one. It is masked in our log, but
        # it stays in the customer's own thread and only they can remove it. After
        # a timeout it was plainly the answer to the flow that just died, and that
        # message carries the warning.
        from . import signup_web

        if timed_out or signup_web.nudge(user, msisdn, "code"):
            return None
        return reply(msisdn, f"{PIN_IN_CHAT}\n\nReply *menu* to see what you can do.")
    if list_reply:
        # A row tapped on a list whose picker is gone. Every list is sent by a
        # live picker, so its row ids ("5", "2") are that picker's - read here
        # they would be main-menu numbers and start a different product.
        return reply(msisdn, "⌛ That list has expired, so nothing was selected. "
                             "Reply \"menu\" to start again.")

    # 5 Dec 2026 audit: a reply button tapped after its card was gone (the card
    # timed out, or "cancel" cleared it) was read as free text and answered
    # "Sorry, I didn't get that". The Tier 2 / Tier 3 buttons carry what they
    # mean, so the tap does the same as it would on a live card.
    if low in ("tier2", "tier3", TIER2_AGAIN):
        return _upgrade_tap(user, msisdn, low)
    if low in ("name_yes", "name_no"):
        # The name it answered is gone, so it is shown again rather than assumed.
        return _start_kyc(user, msisdn)
    if low == "later":
        return reply(msisdn, "No problem. Reply \"menu\" whenever you're ready.")
    # "ok", "thanks", a thumbs-up, "hello there": a courtesy, not a request.
    # Answered as one, not with "Sorry, I didn't get that" and the whole menu.
    if not re.search(r"\d", low) and _is_acknowledgement(low):
        return reply(msisdn, ANYTIME)
    if understanding.link_trouble(text) and timed_out:
        return None             # the notice about what ran out is the answer
    if answers.with_nothing_open(user, msisdn, text, convo):
        return None
    if _GREETING_RE.fullmatch(low) or understanding.is_greeting(text):
        return send_menu(msisdn)

    # Idle re-auth. WhatsApp's Chat Lock guards the window and we can neither
    # require nor verify it, so this guards the thing we can: what the bot will
    # reveal. Only reads are gated - every action already authenticates at the
    # point money moves, and prompting twice would be friction, not security.
    # An expired setup or payment never proves who now holds the phone. A new
    # sensitive read still needs confirmation, even after its timeout notice.
    if _needs_reauth(convo) and _is_sensitive_read(low) and not (
            user.transaction_pin and _is_account_read(low)):
        if not user.transaction_pin:
            return _no_pin_read(user, msisdn, low)
        return _send_unlock(user, msisdn, text)

    # A tap on the "save this recipient" offer. Below the re-auth gate rather
    # than above it: these buttons stay tappable in the history forever, so one
    # arriving now says nothing about who is holding the phone, and it both
    # names a recipient and writes to the address book.
    if _handle_save_button(user, msisdn, low):
        return None

    # Fresh command (keyword or menu number). Numbers come from the one menu
    # list (menu_keyword), so the menu text and the routing cannot disagree.
    low = menu_keyword(low)
    if low in ("balance", "bal"):
        return _do_balance(user, msisdn)
    if low in ("add money", "fund", "fund wallet", "fund account", "deposit",
               "account", "add cash", "top up", "topup"):
        return _do_add_money(user, msisdn)
    if low in _OWN_NUMBER:
        return _do_add_money(user, msisdn, intro="🏦 *Your account number*")
    if low in ("transfer", "send", "send money"):
        return _start_transfer(user, msisdn)
    if low in ("airtime", "data") and vtu_one_screen_live():
        # Release 3: the one-page form, opened on what was asked for. A failed
        # send carries on into the chat ladder below, exactly as before.
        from .release3 import start_vtu_form

        if start_vtu_form(user, msisdn, low):
            return None
    if low == "airtime":
        return _start_airtime(user, msisdn)
    if low == "data":
        return _start_data(user, msisdn)
    if low == "3":
        return _start_vtu(user, msisdn)
    if low in ("electricity", "light", "nepa", "power"):
        return _start_electricity(user, msisdn)
    if low in ("cable", "tv", "dstv", "gotv", "startimes"):
        return _start_cable(user, msisdn)
    if low in ("bill", "bills", "pay bill"):
        from .flows import bill_cable_form_live
        if bill_form_live() or bill_cable_form_live():
            # The secure form, with the chat sub-menu beside it (release2).
            from .release2 import start_bill_form

            if start_bill_form(user, msisdn):
                return None
        return _start_service_menu(user, msisdn, "bill")
    if low in ("convert", "conversion"):
        return _start_convert(user, msisdn)
    if low in ("my account", "account details", "my details", "details"):
        return _do_account_details(user, msisdn)
    if low in ("support", "customer care", "care", "contact", "contact us", "info", "more info"):
        return _do_support(msisdn)
    if low in ("lock", "lock chat", "chat lock", "fingerprint", "face id", "biometric",
               "biometrics", "secure chat"):
        return reply(msisdn, _chat_lock_tip())
    if low in ("scan", "scan qr", "qr", "qr code", "scan code", "scan a qr code"):
        return _start_qr_scan(user, msisdn)
    if low in ("beneficiaries", "beneficiary", "saved", "saved people",
               "my people", "payees", "my saved people"):
        return _do_beneficiaries(user, msisdn)
    if low in ("history", "transactions", "my transactions", "recent"):
        return _do_history(user, msisdn)
    if low in ("exam", "exam pin", "exam pins", "waec pin", "neco pin",
               "jamb pin", "nabteb pin"):
        return _start_exam(user, msisdn)
    # A statement is the one history request that explicitly wants the FILE.
    if low in ("statement", "download statement", "bank statement", "account statement", "pdf"):
        return _do_history(user, msisdn, as_document=True)
    if low in ("loan", "my loan", "loan balance", "my loan balance", "loans"):
        return _do_loan_balance(user, msisdn)
    if low in ("repay loan", "loan repayment", "repay my loan", "pay loan", "pay my loan"):
        return savings_loans.start_repayment(user, msisdn)
    if low in ("savings", "my savings", "savings balance", "my savings balance",
               "fixed save", "my fixed save", "manage savings"):
        return _do_savings_balance(user, msisdn)
    if low in ("new savings", "create savings", "start savings", "new fixed save", "create fixed save"):
        return savings_loans.start_savings(user, msisdn)
    if low in ("savings rates", "savings terms"):
        return savings_loans.show_rates(msisdn)
    if low == "savings history":
        return savings_loans.show_savings(user, msisdn, history=True)
    saving_page = re.fullmatch(r"savings (page|history|plan) ([1-9]\d{0,8})", low)
    if saving_page:
        kind, number = saving_page[1], int(saving_page[2])
        if kind == "plan":
            return savings_loans.show_plan(user, msisdn, number)
        return savings_loans.show_savings(user, msisdn, page=number, history=kind == "history")
    if low in ("withdraw savings", "cancel savings", "top up savings", "change savings"):
        if not product_available("savings"):
            support = _support_block()
            return reply(msisdn, PRODUCT_MESSAGES["savings"]
                         + (f"\n\n{support}" if support else ""))
        return reply(msisdn, "Fixed Save plans cannot be withdrawn early, topped up or changed. "
                     "Matured plans pay into your wallet automatically. Reply savings to check your plans "
                     "or new savings to create a separate plan.")
    if low in ("reset pin", "change pin", "forgot pin", "new pin", "set pin", "pin"):
        return _start_pin_reset(user, msisdn)
    if low in ("verify", "verify me", "verify identity", "kyc", "upgrade", "limits"):
        return _start_kyc(user, msisdn)
    if low in ("ai on", "enable ai", "ai off", "disable ai", "ai"):
        return _do_ai_consent(link, msisdn, low)

    return _route_free_text(user, msisdn, text, link=link, convo=convo)


#: How many follow-up questions in a row the assistant may ask about one request
#: before it stops carrying the conversation and shows the menu.
_MAX_FOLLOW_UPS = 3


#: How far back, and how many, of the customer's messages the model is shown.
_BACKGROUND_FOR = timedelta(minutes=15)
_BACKGROUND_MESSAGES = 2


def _model_background(user, msisdn: str, earlier=None) -> str:
    """ai.background_text for this chat. Only messages already read as a request are
    repeated to it, from the masked log; none when it is given the earlier message.
    Someone signing up is never shown a tier, so the model is not told of one either."""
    from . import signup_web

    said = [] if earlier else list(
        WaMessageLog.objects.filter(
            msisdn=msisdn, direction=WaMessageLog.IN,
            created__gte=timezone.now() - _BACKGROUND_FOR)
        .exclude(intent_json={}).order_by("-created")
        .values_list("text", flat=True)[:_BACKGROUND_MESSAGES])[::-1]
    signing_up = signup_web._must_finish(user)
    language = ConversationState.for_msisdn(msisdn).language
    return ai.background_text(
        signing_up, said, waiting=[] if signing_up else answers.pending(user),
        topic="" if signing_up else answers.last_topic(msisdn),
        language=understanding.LANGUAGES.get(language, ""))


def _route_free_text(user, msisdn: str, text: str, *, link, convo, earlier=None) -> None:
    """A message that is no keyword: a paste, a sentence for the model, or the
    customer's reply to a question the model asked (`earlier`, see _ask_back).

    A reply is read together with the message it answers, so "1800" after "How
    much would you like to send?" is the amount of that transfer - for the
    deterministic parsers as one sentence, for the model as the earlier message,
    its own question and the reply.
    """
    whole = f"{earlier['text']} {text}" if earlier else text
    low = text.lower()
    from . import media, signup_web

    # A picture of no payment from someone still signing up: almost always the page
    # they are stuck on (27 Dec 2026). The button is the answer, whatever it shows.
    if media.is_plain_picture(text) and signup_web.nudge(user, msisdn, "trouble"):
        return None
    # "How much have I spent this month?", "what is my limit?": read first, because
    # "highest transfer to Ada" would otherwise look like a transfer to Ada.
    money = money_question_intent(user, msisdn, text)
    if money and dispatch_intent(user, msisdn, money):
        note(route="rules")
        _record_intent(msisdn, money)
        return
    # A picture that showed several accounts: the one the customer named, or
    # ask which. Never the first one by default.
    picked, listed = listed_accounts(whole, text if earlier else "")
    if listed and not picked:
        return _ask_which_listed(user, msisdn, whole, listed,
                                 rounds=int((earlier or {}).get("rounds") or 0))
    whole = picked
    # "send 5k to mum" - a saved recipient by the name the customer gave them.
    # A miss falls through on purpose; the guided form below still answers it.
    if _start_transfer_to_same(user, msisdn, whole) \
            or _start_transfer_to_saved(user, msisdn, whole):
        return
    # Try a one-line paste: "0123456789 GTBank John Doe 5000".
    if _start_transfer_from_paste(user, msisdn, whole):
        return
    # "get queen danjuma account", "search for queen dajuma": someone the
    # customer has paid or been paid by. Read here, not left to the model, which
    # answered "I can't search for people" (20 Dec 2026).
    person = person_lookup_intent(user, text)
    if person and dispatch_intent(user, msisdn, person, text):
        return
    # "Recharge 08030000123 100naira": a product word, an amount and a number this
    # parser reads exactly. It goes BEFORE the model, which on 16 Nov 2026 glued
    # the number to the amount and asked "how much airtime for 08030000123100?".
    # Only a reading that names the phone number jumps the queue: without one,
    # "load Farida 200 airtime" means someone else's line, which the model reads
    # and this parser cannot. Anything less is the model's (and the fallback
    # below still reads it when the model is off).
    # A named disco and a meter number are a bill, read here and never guessed by
    # the model: it offered airtime "for 45058723664" on "Recharge 45058723664
    # Ikeja electric 1050" (16 Nov 2026).
    bill_intent = bill_text_intent(whole)
    if bill_intent and dispatch_intent(user, msisdn, bill_intent, whole):
        note(route="rules")
        _record_intent(msisdn, bill_intent)
        return
    vas_intent = vas_text_intent(whole)
    if vas_intent and vas_intent["input"].get("phone") \
            and dispatch_intent(user, msisdn, vas_intent, whole):
        note(route="rules")
        _record_intent(msisdn, vas_intent)
        return
    # Free-form text: let the AI route it (when active) - but the deterministic
    # paths above always win, so core flows never depend on the AI being up.
    if ai_active(link, convo) and model_allowed(msisdn):
        typing_while_waiting()
        intent = ai.extract_intent(text, context=earlier,
                                   background=_model_background(user, msisdn, earlier))
        note(route="model" if intent else "model_failed")
        if intent:
            _record_intent(msisdn, intent)
            if intent.get("name") != "clarify" and dispatch_intent(user, msisdn, intent, whole):
                return
            # The model knowing WHY it could not act is the useful part, and we
            # were discarding it for a generic menu. "Sorry, I didn't get that"
            # under a request the assistant understood perfectly well - and could
            # explain - reads as broken rather than as a limit.
            # Sanitised in ai.extract_intent before it ever reached here - this
            # is the only free-form model text a customer reads, so it is
            # re-checked rather than trusted twice. An empty result means the
            # text was refused, and the menu below is the answer.
            reason = ai.safe_reason((intent.get("input") or {}).get("reason") or "")
            if reason and "?" not in reason:
                note(route="declined")
            if reason and "?" not in reason and signup_web.nudge(user, msisdn, "said", reason):
                return None
            if reason:
                return _ask_back(user, msisdn, whole, reason,
                                 rounds=int((earlier or {}).get("rounds") or 0))

    # Escalation, as the LAST thing tried rather than the first.
    #
    # It sits here, below the AI, on purpose: the model reads "escalate the 5k
    # transfer from Tuesday" and returns the amount and the day, and a keyword
    # match ABOVE it threw all of that away and asked which transaction they
    # meant. The keyword is the safety net for the cases the model cannot serve
    # - smart replies switched off, an LLM outage, or a `clarify` for a sentence
    # the model did not recognise as a complaint - and a safety net belongs
    # underneath.
    if _REPORT_KEYWORD.fullmatch(low.strip()):
        return _do_report_problem(user, msisdn, detail=text[:500])

    # "2k airtime" - the menu's own worked example - read without the model, and
    # deliberately the LAST thing tried. Placed here it can only ever replace the
    # dead end below, never a route that already works nor a model that is up: the
    # AI, when active, has already had the sentence and done better with it. See
    # vas_text_intent for why the menu was promising this and then refusing it.
    vas_intent = vas_text_intent(whole)
    if vas_intent and dispatch_intent(user, msisdn, vas_intent, whole):
        note(route="rules")
        _record_intent(msisdn, vas_intent)
        return
    # Nothing else could read it. An account number with a bank or "send" is
    # still a transfer, so ask for what it lacks: the amount, or which bank.
    if _start_transfer_from_paste(user, msisdn, whole, last_resort=True):
        return
    note(unclear=True)
    if signup_web.nudge(user, msisdn, "unclear"):
        return None
    english = "Sorry, I didn't get that."
    sorry = guidance.say(msisdn, "not_understood", english)
    # A translated line is not followed by the menu's English heading.
    return reply(msisdn, f"{sorry}\n\n{menu_text(header=sorry == english)}")


def _ask_back(user, msisdn: str, asked_about: str, reason: str, *, rounds: int = 0) -> None:
    """Relay the model's question, and take the next message as its answer.

    Two things went wrong with "How much would you like to transfer to Brightway
    Enterprise?". It went out with the whole menu under it, so it read as a menu;
    and nothing remembered it was asked, so the "1800" that answered it arrived
    with nothing to answer and was read as a stray PIN. A question now goes out on
    its own, and for the next few minutes a reply is read together with the
    message it answers (see _answer_question). A statement ("I can only help with
    Zitch account actions") still gets the menu: there is nothing to answer.
    """
    if "?" in reason and rounds < _MAX_FOLLOW_UPS:
        _new_flow(user, msisdn, "clarify", "answer",
                  {"text": asked_about[-500:], "question": reason[:400], "rounds": rounds + 1})
        return reply(msisdn, f"🤔 {reason}\n\nReply \"menu\" for options, or \"cancel\".")
    if "?" in reason:           # asked enough: the menu under this has the contact
        note(unclear=True)
        reason = ("Sorry, I still don't understand. Choose from the menu below"
                  + (", or message our support team." if _support_block() else "."))
        said = guidance.say(msisdn, "handover", reason)
        return reply(msisdn, f"{said}\n\n{menu_text(header=said == reason)}")
    note(route="declined")
    return reply(msisdn, f"🤔 {reason}\n\n" + menu_text())


#: Messages that are a request of their own, whatever was asked just before.
_STANDALONE = frozenset((
    "balance", "bal", "transfer", "send", "send money", "airtime", "data", "electricity",
    "cable", "bill", "bills", "pay bill", "history", "transactions", "statement",
    "savings", "loan", "loans", "verify", "kyc", "support", "account", "account number",
    "my account number", "account details", "beneficiaries", "reset pin", "change pin", "pin", "add money",
    "fund", "deposit", "convert", "scan", "qr", "exam", "limits", "upgrade",
))


def _answers_the_question(text: str, earlier_text: str, question: str) -> bool:
    """Whether a message reads as the answer to the question just asked, rather
    than as something new. A short reply is an answer; a keyword, a long message
    or a second account number is a request of its own."""
    low = " ".join((text or "").lower().split())
    if not low or low in _STANDALONE:
        return False
    words = low.split()
    if len(words) > 12:
        return False
    digits = re.findall(r"\d{10,11}", re.sub(r"[ -]", "", low))
    if digits and re.search(r"\d{10,11}", re.sub(r"[ -]", "", earlier_text or "")):
        # Picking one of the accounts a picture showed, by its number, answers
        # "which one?"; any other second number is a request of its own.
        from .media import LISTED_ACCOUNTS

        shown = LISTED_ACCOUNTS.search(earlier_text or "")
        if not (shown and all(d in shown.group(1) for d in digits)):
            return False
    # A bare 4-6 digit number only answers a question about an amount or a date.
    # Anything else it most often is, is a PIN, and that warning matters more.
    if ai.BARE_CODE.fullmatch(low) and not re.search(
            r"how much|amount|naira|₦|price|cost|\bdate\b|which day|\bwhen\b", (question or "").lower()):
        return False
    # A bare menu number answers a question that offered numbered options.
    if re.fullmatch(r"\d{1,2}", low) and not re.search(
            rf"(?:^|\s|\(){re.escape(low)}\s*[).:-]", question or ""):
        return False
    return True


def _answer_question(pa, user, msisdn: str, text: str) -> None:
    """A message arriving while the model's question is open (see _ask_back)."""
    payload = dict(pa.payload or {})
    PendingAction.objects.filter(pk=pa.pk).delete()
    earlier = {"text": str(payload.get("text") or ""),
               "question": str(payload.get("question") or ""),
               "rounds": int(payload.get("rounds") or 1)}
    if not _answers_the_question(text, earlier["text"], earlier["question"]):
        return handle_inbound(msisdn, text)
    link = active_link_for(msisdn)
    if link is None:
        return _handle_unlinked(msisdn, text)
    return _route_free_text(user, msisdn, text, link=link,
                            convo=ConversationState.for_msisdn(msisdn), earlier=earlier)


# --------------------------------------------------------------------------- #
# linking
# --------------------------------------------------------------------------- #
#: Commands that reveal money or identity to whoever is holding the phone.
#: Deliberately reads only: a transfer already needs biometrics or the PIN to
#: complete, so gating its FIRST message would prompt twice for one movement.
#: EVERY synonym the dispatcher accepts for a gated read must appear here.
#: "details"/"my details" route to _do_account_details exactly as "7" (My account details) and
#: "account details" do, so omitting them let the same PII (full name, phone,
#: email, tier, account number) out without the idle challenge the other
#: synonyms trigger - the gate is only as strong as its least-covered alias.
_SENSITIVE_READS = {
    "balance", "bal", "my balance", "check balance",
    "account", "account details", "my account", "account number", "my account number",
    "details", "my details",
    "statement", "history", "transactions", "my transactions", "recent",
    # The statement-file aliases send the same PDF "statement" does.
    "download statement", "bank statement", "account statement", "pdf",
    # The address book names people and their account numbers, which is
    # strictly more than the account details already behind this gate.
    "beneficiaries", "beneficiary", "saved", "saved people",
    "my people", "payees", "my saved people",
    "savings", "my savings", "savings balance", "my savings balance",
    "fixed save", "my fixed save", "manage savings", "savings history",
    "loan", "my loan", "loan balance", "my loan balance", "loans",
    "repay loan", "loan repayment", "repay my loan", "pay loan", "pay my loan",
}
_RETIRED_SETUP_COMMANDS = {"register", "reregister", "re-register", "re register", "vas"}
_REAUTH_SETTING = "wa_reauth_idle_minutes"


def _reauth_window() -> timedelta:
    """How long a proven identity stays good for. 0 disables the gate."""
    fallback = getattr(settings, "WA_REAUTH_IDLE_MINUTES", 1440)
    try:
        minutes = int(SystemSetting.get(_REAUTH_SETTING, "") or fallback)
    except (TypeError, ValueError):
        minutes = fallback
    return timedelta(minutes=max(0, minutes))


_NO_PIN_ACCOUNT_READS = {"account", "account details", "my account", "account number",
                         "my account number", "details", "my details"}


def _is_account_read(low: str) -> bool:
    """The customer's own account number: Add money shows it without a PIN."""
    return menu_keyword(low.strip()) in _NO_PIN_ACCOUNT_READS


def _no_pin_read(user, msisdn: str, low: str) -> None:
    """A protected read from a customer who has no PIN to prove themselves with.

    2 Dec 2026: "7" (My account details) answered "You haven't set a transaction
    PIN yet", so a customer with a new account could not see its number. The
    account number is what Add money (6) already shows without a PIN, so it is
    shown here too, with how to set the PIN. Balance, history and the rest still
    wait for a PIN.
    """
    if _is_account_read(low):
        wallet = get_or_create_wallet(user)
        if wallet.account_number:
            _send_account_details(msisdn, wallet, intro="🏦 *Your account number*")
        else:
            reply(msisdn, "Your account number is not ready yet. Reply *6* to check.")
    from . import signup_web

    # A sign-up left before verifying has usually chosen its PIN already.
    if signup_web.nudge(user, msisdn, "read"):
        return None
    return reply(msisdn, "🔐 Set your 6-digit transaction PIN to see your balance and "
                         "history and to make payments. Reply *set pin* to set it now.")


def _is_sensitive_read(low: str) -> bool:
    # The save-offer buttons carry a recipient id and are answered with that
    # recipient's name, so they are gated like any other read of the address
    # book. _send_unlock replays the original text afterwards, and these ids
    # are well inside the length it can carry.
    # Menu numbers are translated first, so the gate follows the menu's own
    # numbering instead of a second hard-coded copy of it.
    # "report a problem" lists the recent transactions - names, amounts and
    # times - exactly what "history" shows, so it is gated the same way.
    return menu_keyword(low.strip()) in _SENSITIVE_READS or low.startswith((
        "bene:save:", "bene:no:", "savings page ", "savings history ", "savings plan ")) \
        or bool(_REPORT_KEYWORD.fullmatch(low.strip()))


def _needs_reauth(convo: ConversationState) -> bool:
    window = _reauth_window()
    if not window:
        return False
    return convo.last_verified is None or timezone.now() - convo.last_verified > window


def _mark_verified(msisdn: str) -> None:
    """Called the moment an identity is proven, whichever way it was proven."""
    convo = ConversationState.for_msisdn(msisdn)
    convo.last_verified = timezone.now()
    convo.save(update_fields=["last_verified"])


def _unlock_proof(user, msisdn: str) -> dict:
    """Snapshot the authenticated credentials; never replace them after proof."""
    from .auth_proof import credentials

    link_id = WhatsAppLink.objects.filter(
        user=user, wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE).values_list("pk", flat=True).first()
    return {"unlock_credentials": credentials(user), "unlock_link_id": link_id}


def _send_unlock(user, msisdn: str, resume: str, intent: dict | None = None) -> None:
    """Ask the customer to prove it is them before revealing anything, then run
    what they originally asked for.

    Reuses the confirm machinery unchanged, so unlocking asks for the PIN in the
    encrypted Flow, which we can actually prove happened.

    `intent` is a read the model already parsed. It is resumed as parsed rather
    than by replaying the text: the text is cut to 64 characters, and asking the
    model a second time could answer a different question than the one gated.
    """
    payload = {"pin_attempts": 0, "resume": resume[:64], **_unlock_proof(user, msisdn)}
    if intent:
        payload["resume_intent"] = json.loads(json.dumps(intent, default=str))
    pa = _new_flow(user, msisdn, "unlock", "pin", payload)
    if not _arm_confirm(pa, user):
        return
    _send_confirm(pa, msisdn, "🔒 *Welcome back.* It's been a while, so confirm it's you "
                              "before I show your account.")


def _exec_unlock(pa: PendingAction, user, msisdn: str) -> str:
    """Identity proven: start the window and run the command that triggered it."""
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return Outcome(RETIRED_SETUP_MESSAGE, OUTCOME_FAILED)
    from .auth_proof import credentials

    proof = getattr(pa, "_unlock_proof", None) or pa.payload
    with db_transaction.atomic():
        live = PendingAction.objects.select_for_update().filter(
            pk=pa.pk, user_id=user.pk, msisdn=msisdn, action_type="unlock").first()
        current = get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        link = WhatsAppLink.objects.select_for_update().filter(
            pk=proof.get("unlock_link_id"), user_id=user.pk,
            wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE).first()
        valid = (live is not None and not is_retired_setup(live) and current is not None and current.is_active and link is not None
                 and secrets.compare_digest(str(proof.get("unlock_credentials") or ""), credentials(current)))
        if not valid:
            if live is not None:
                live.delete()
            return Outcome("This sign-in changed. Request your details again in the chat.", OUTCOME_FAILED)
        resume = str(live.payload.get("resume") or "").strip()
        intent = live.payload.get("resume_intent")
        _mark_verified(msisdn)
        live.delete()
        user = current
    if isinstance(intent, dict) and intent.get("name") in _GATED_INTENTS:
        dispatch_intent(user, msisdn, intent)
    elif resume:
        handle_inbound(msisdn, resume)
    return "Unlocked ✅ - see the chat."


def _current_onboarding(msisdn: str) -> WaOnboarding | None:
    WaOnboarding.objects.filter(msisdn=msisdn, expires_at__lt=timezone.now()).delete()
    return WaOnboarding.objects.filter(msisdn=msisdn).first()


def _clear_onboarding(msisdn: str) -> None:
    WaOnboarding.objects.filter(msisdn=msisdn).delete()


def _handle_unlinked(msisdn: str, text: str) -> None:
    note(route="signup")
    if text.strip().lower() in (_RETIRED_SETUP_COMMANDS - {"register"}):
        return reply(msisdn, RETIRED_SETUP_MESSAGE)
    # 1. Continue an in-progress WhatsApp signup.
    ob = _current_onboarding(msisdn)
    if ob is not None:
        return _advance_onboarding(ob, msisdn, text)

    if carries_code(text):
        # Nothing here was waiting for one. What else they said still counts.
        reply(msisdn, PIN_IN_CHAT)
        text = without_code(text)
    raw = text.strip()
    low = raw.lower()

    # 2. Existing account: atomically consume the credential-bound capability.
    # Compare the complete canonical Nigerian phone, including country code.
    from .linking import redeem_link

    code = re.sub(r"[^A-Z0-9]", "", raw.upper().replace("LINK ", "", 1))
    result, linked_user = redeem_link(code, msisdn)
    if result == "wrong_number":
        support = _support_block()
        message = ("For your security, send this code from the phone number on your Zitch account. "
                   "That code has now expired. From the registered number, reply *2* to sign in "
                   "securely here. If you no longer use that number, contact support.")
        return reply(msisdn, message + (f"\n\n{support}" if support else ""))
    if result == "revoked":
        return reply(msisdn, "That link has expired or your Zitch account details changed. "
                     "Reply *2* from your registered number to sign in securely here.")
    if result == "linked":
        name = (linked_user.first_name or "there").strip()
        reply(msisdn, f"✅ *Linked!* Hi {name}, your WhatsApp is now connected to Zitch.\n\n"
                      + _chat_lock_tip())
        return send_menu(msisdn)

    # 3. Brand-new number: offer to create an account or link an existing one.
    # Link is tested first - "i already have an account" names an account but is
    # asking for the opposite of a signup.
    if low in ("2", "link", "link account", "i have an account", "sign in", "login", "log in") \
            or LINK_INTENT.search(low):
        from .login_flow import start_login
        return start_login(msisdn)
    if low in ("1", "create", "create account", "sign up", "signup", "register", "open account", "new", "get started") \
            or CREATE_INTENT.search(low) or understanding.asks_to_open_account(text):
        return _start_onboarding(msisdn)

    # 4. Default welcome (with the create/link choices). A chat handed to
    # support stays silent, and "stop" is answered without it.
    if ConversationState.for_msisdn(msisdn).status == ConversationState.HUMAN:
        note(route="staff")
        return None
    from .how_to_video import asks_to_stop

    if asks_to_stop(raw):
        return reply(msisdn, "Okay. We won't message you unless you write to us.")
    if not _chat_signup_allowed():
        block = _more_info_block()
        return reply(msisdn, UNLINKED_SIGNUP_UNAVAILABLE + (f"\n\n{block}" if block else ""))
    from .signup_reminder import form_dropped, left_a_form

    if low in ("cancel", "quit"):
        form_dropped(msisdn)
    trouble = understanding.link_trouble(text)
    if (trouble or understanding.wants_to_go_on(text)) and left_a_form(msisdn):
        # Their form closed after 15 minutes, so its button is dead: a new one.
        return _start_onboarding(msisdn)
    if trouble == "sure":
        # The welcome line: the "link" line speaks of a button that is not here.
        return _signup_choice(msisdn, guidance.say(msisdn, "welcome", LINK_CLOSED))
    if answers.not_connected(msisdn, text):
        return None
    if not (_GREETING_RE.fullmatch(low) or low in ("menu", "start")):
        note_welcome_again(msisdn)
    return _send_welcome(msisdn)


#: "Link has expired" from a number that is not connected, with no form open.
LINK_CLOSED = "That link is closed. Choose an option below to continue."
_SIGNUP_CHOICE = [("create account", "Create account"), ("i have an account", "I have an account")]


def _signup_choice(msisdn: str, said: str) -> None:
    """One line over the welcome's two buttons, without the welcome. A number's first
    reply still carries the video, so it does not follow as a second message."""
    if not _send_with_video(msisdn, said):
        reply_buttons(msisdn, said, _SIGNUP_CHOICE,
                      fallback=f"{said}\n\nReply *1* to create a new account, or *2* if you "
                               "already have one.")


def _send_with_video(msisdn: str, body: str) -> bool:
    """Send `body` and the two buttons under the how-to video. False when this number
    has had it or it is not ready: nothing was sent then."""
    from wallet.notices import how_to_media_id

    from . import how_to_video
    from .providers import wa_live

    if not (wa_live() and SystemSetting.get_bool(how_to_video.SWITCH, True)):
        return False
    media_id = how_to_media_id(upload=False)
    row = how_to_video.claim_for_first_reply(msisdn) if media_id else None
    if row is None:
        return False
    started = time.monotonic()
    result = send_buttons(msisdn, body, _SIGNUP_CHOICE, video_id=media_id)
    log.info("wa_first_reply video=1 sent=%d ms=%d", bool(result.get("success")),
             (time.monotonic() - started) * 1000)
    how_to_video.first_reply_result(row, result)
    if result.get("success"):
        _log_out(msisdn, "\n".join(
            [f"[video] {body}"] + [f"[button: {title}]" for _, title in _SIGNUP_CHOICE]), result)
    return bool(result.get("success"))


def _send_welcome(msisdn: str, *, video: bool = True) -> None:
    """The welcome and its two buttons: no "reply 1 or 2" (both ids are words
    ``_handle_unlinked`` accepts, and typing 1 or 2 still works). The how-to
    video rides on the same message when its upload is ready."""
    block = _more_info_block()
    tail = f"\n\n{block}" if block else ""
    intro = guidance.say(msisdn, "welcome", WELCOME_INTRO)
    watch = WELCOME_WATCH if intro == WELCOME_INTRO else ""
    if video and _send_with_video(msisdn, intro + watch + tail):
        return
    reply_buttons(msisdn, intro + tail, _SIGNUP_CHOICE,
                  fallback=(f"{intro}\n\nReply *1* to create a new account, or *2* if "
                            f"you already have one.{tail}"))


# --------------------------------------------------------------------------- #
# onboarding (create a Zitch account from WhatsApp) - phone-only Tier 1; BVN in
# the app unlocks sending. The PIN is set in chat (masked in the log) and stored
# hashed, never in clear.
# --------------------------------------------------------------------------- #
def _start_onboarding(msisdn: str) -> None:
    if not _chat_signup_allowed():
        _clear_onboarding(msisdn)
        return reply(msisdn, UNLINKED_SIGNUP_UNAVAILABLE)
    if User.objects.filter(phone__in=_phone_forms(msisdn)).exists():
        from .login_flow import start_login
        return start_login(msisdn)
    # One private form for names + email, chained into the PIN pair on the same
    # open Flow - the whole signup with zero chat round-trips. Names and an
    # email address are not secrets, so unlike the PIN this falls back to the
    # chat question-by-question path when Flows are unavailable.
    if flows_live():
        # The privacy notice, when it is live on Meta's side, is the screen the
        # signup OPENS on - consent is asked before anything is collected, not
        # after. Until it is published the entry point is unchanged, because
        # opening on a screen Meta has never seen would take out signup
        # entirely rather than degrade it (131009, "not allowed as first
        # screen"); see privacy_screen_live().
        gated = privacy_screen_live()
        # Release 2: names, phone and email on ONE page. The privacy path reaches
        # it through DETAILS_CHAIN (see _submit_privacy_consent).
        one_page = details_screen_live() and not gated
        ob, _ = WaOnboarding.objects.update_or_create(
            msisdn=msisdn,
            defaults={"step": FLOW_PRIVACY_STATE if gated else FLOW_SIGNUP_STATE,
                      "payload": ({"details_form": True, "flow_screen": SIGNUP_DETAILS}
                                  if one_page else {}),
                      "expires_at": timezone.now() + ONBOARD_TTL},
        )
        links = getattr(settings, "ZITCH_LINKS", {}) or {}
        res = send_flow(
            msisdn, sign_onboarding_token(ob),
            header="Privacy Notice" if gated else "Create your Zitch account",
            body=("How Zitch uses your details - review this before you continue."
                  if gated else
                  "Your details go into a private form - they never appear in this chat."),
            screen=PRIVACY_NOTICE if gated else (SIGNUP_DETAILS if one_page else SIGNUP_SCREEN),
            screen_data=({"privacy_url": links.get("PRIVACY", ""),
                          "terms_url": links.get("TERMS", "")}
                         if gated else {"error": ""}),
            cta="Review and continue" if gated else "Create account",
        )
        if res.get("success"):
            from .signup_reminder import form_opened

            form_opened(msisdn)
            # Name the button the customer actually sees on the card above.
            button = "Review and continue" if gated else "Create account"
            return reply(msisdn, f"🎉 Tap *{button}* {FORM_SENT_LINE}.")
        log.warning("wa_signup_flow_send_failed msisdn=%s detail=%r",
                    mask_pii(msisdn), res.get("error_detail", ""))
    # The chat fallback cannot collect an app password safely. In production it
    # therefore created accounts that immediately failed app sign-in (and, when
    # the PIN Flow also failed, could not spend here either). Keep the legacy
    # text ladder only for local/test coverage; a live customer gets an honest,
    # retryable refusal and no half-usable account is created.
    if not (getattr(settings, "DEBUG", False) or getattr(settings, "TESTING", False)):
        _clear_onboarding(msisdn)
        return reply(msisdn, "Secure signup is temporarily unavailable. Please try again "
                             "shortly, or contact Zitch support if it continues.")
    WaOnboarding.objects.update_or_create(
        msisdn=msisdn,
        defaults={"step": "first_name", "payload": {}, "expires_at": timezone.now() + ONBOARD_TTL},
    )
    reply(msisdn, "Let's set up your Zitch account \U0001f389\n\nWhat's your *first name*?")


def _pin_in_chat_allowed() -> bool:
    """A PIN may only be typed into the chat in dev/test. Production never asks:
    WhatsApp has no delete-or-expire for a message a business received, so a PIN
    sent as chat text stays in the customer's history for good."""
    return bool(getattr(settings, "DEBUG", False) or getattr(settings, "TESTING", False))


def _arm_onboarding_pin(ob: WaOnboarding, msisdn: str) -> None:
    """Collect the signup PIN over the most private channel available, in the same
    order the money flows use:

    1. The secure Flow - a native masked field, submitted encrypted. The PIN is
       never a chat message, so there is nothing left in the thread afterwards.
       WhatsApp has no way to delete or expire a message once sent, so not sending
       one is the only thing that actually keeps a PIN out of the history.
    2. Dev/test only: the chat, masked in our log.
    3. Production without Flows: no PIN in chat, ever. The account is created
       without one and the PIN is set in the app, where it belongs.
    """
    if flows_live():
        # Opens on the root, not the twin, and with a fresh screen budget - the
        # signup ladder parks flow_screen on PIN_CHAIN (and PIN_RETRY after a
        # refusal), and a stale value here would answer a screen this message did
        # not open on.
        ob.payload["flow_screen"] = PIN_SCREEN
        ob.payload["pin_policy_tries"] = 0
        ob.payload["pin_confirm_tries"] = 0
        ob.save(update_fields=["payload"])
        _onboard_to(ob, FLOW_PIN_STATE)
        res = send_flow(
            msisdn, sign_onboarding_token(ob),
            header="Set your PIN", body="Choose the 6-digit PIN you'll use to authorise payments.",
            screen=PIN_SCREEN,
            # Built by the shared builder, never inline. This send is where the
            # drift bug bit before: PIN_SCREEN's schema changed under it and the
            # hand-written dict kept sending the retired "summary" key, which
            # Meta rejects as an undeclared property - so every signup PIN send
            # failed the moment the new Flow was published, and signup silently
            # fell down its fallback rungs.
            screen_data=pin_screen_send_data(
                "Create a 6-digit PIN", details="You'll enter it again to confirm"),
        )
        if res.get("success"):
            return reply(msisdn, "🔐 Tap the secure screen above to set your *6-digit PIN*. "
                                 "It's typed privately and never appears in this chat.")
        log.warning("wa_onboarding_pin_flow_failed msisdn=%s detail=%r", msisdn,
                    res.get("error_detail", ""))
    if _pin_in_chat_allowed():
        _onboard_to(ob, "pin")
        return reply(msisdn, "Create a *6-digit PIN* to authorise payments (any 6 digits - keep it secret).")
    # A live signup must never finish without the credentials needed to use it.
    # If the encrypted screen cannot open, retain no partial signup and let the
    # customer retry or use the app.
    _clear_onboarding(msisdn)
    return reply(msisdn, "Secure signup is temporarily unavailable. Please try again "
                         "shortly, or contact Zitch support if it continues.")


def _onboard_to(ob: WaOnboarding, step: str) -> None:
    ob.step = step
    ob.expires_at = timezone.now() + ONBOARD_TTL
    ob.save(update_fields=["step", "payload", "expires_at"])


def _advance_onboarding(ob: WaOnboarding, msisdn: str, text: str) -> None:
    from .login_flow import STATES as LOGIN_STATES
    if ob.step in LOGIN_STATES:
        if text.strip().lower() in ("cancel", "quit", "stop"):
            _clear_onboarding(msisdn)
            return reply(msisdn, "Sign-in cancelled. Reply *2* whenever you want to sign in.")
        if (ob.payload or {}).get("one_screen") and asks_pin_reset(text):
            # The one-page sign-in form points a forgotten PIN to customer
            # support. A customer may still type "reset pin": a reset needs the
            # account's own verified channel,
            # which this number is not yet connected to - so the honest answer is
            # the recovery route, and the sign-in stays open.
            from .login_flow import _support_suffix
            return reply(msisdn, "🔐 Your PIN can't be reset from a WhatsApp number that isn't "
                                 "connected yet. Contact Zitch support and we'll verify it's you "
                                 "and help you choose a new PIN. Never send your PIN in this chat."
                         + _support_suffix())
        return _signin_reply(ob, msisdn, text)
    if not _chat_signup_allowed():
        _clear_onboarding(msisdn)
        return reply(msisdn, UNLINKED_SIGNUP_UNAVAILABLE)
    val = text.strip()
    if val.lower() in ("cancel", "quit", "stop"):
        from .signup_reminder import form_dropped

        _clear_onboarding(msisdn)
        form_dropped(msisdn)
        return reply(msisdn, "No problem - signup cancelled. Reply *1* to start again anytime.")
    if ob.step.startswith("flow_") and (_code_beside_signup(ob, msisdn, val)
                                        or answers.not_connected(msisdn, val, ob)):
        return None
    if ob.step == FLOW_PRIVACY_STATE:
        return _signup_resume_nudge(ob, msisdn, "open your sign-up form")
    if ob.step == FLOW_SIGNUP_STATE:
        return _signup_resume_nudge(ob, msisdn, "enter your details")
    if ob.step == FLOW_PHONE_STATE:
        return _signup_resume_nudge(ob, msisdn, "enter your phone number")
    if ob.step in (FLOW_PHONE_CODE_STATE, FLOW_VERIFY_PW_STATE):
        return _signup_resume_nudge(ob, msisdn, "enter the SMS code")
    if ob.step == FLOW_PIN_STATE:
        return _signup_resume_nudge(ob, msisdn, "set your PIN")
    from .flows import (FLOW_ADDRESS_STATE, FLOW_BVN_STATE, FLOW_PASSWORD_STATE,
                        FLOW_SIGNUP_PIN_STATE)
    later = {FLOW_PASSWORD_STATE: "choose your app password",
             FLOW_BVN_STATE: "verify your BVN",
             FLOW_ADDRESS_STATE: "add your address",
             FLOW_SIGNUP_PIN_STATE: "set your PIN"}
    if ob.step in later:
        # These steps had no chat branch at all: any message fell through to
        # the welcome menu below and DELETED a signup that was nearly done.
        return _signup_resume_nudge(ob, msisdn, later[ob.step])
    if ob.step == "first_name":
        if len(val) < 2:
            return reply(msisdn, "Please enter your first name.")
        ob.payload["first_name"] = val[:40]
        _onboard_to(ob, "last_name")
        return reply(msisdn, f"Nice to meet you, {val.split()[0].title()}! What's your *last name*?")
    if ob.step == "last_name":
        if len(val) < 2:
            return reply(msisdn, "Please enter your last name.")
        ob.payload["last_name"] = val[:40]
        _onboard_to(ob, "email")
        return reply(msisdn, "What's your *email address*? You'll confirm it securely here when you verify your identity.")
    if ob.step == "email":
        email = val.lower()
        if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            return reply(msisdn, "That doesn't look like an email address. Please enter it like *name@example.com*.")
        if User.objects.filter(email__iexact=email).exists():
            # Recovery looks accounts up by email, so two accounts sharing one
            # address would make reset codes ambiguous. Refuse here, at entry.
            return reply(msisdn, "That email is already on a Zitch account. Enter a different email address.")
        ob.payload["email"] = email
        return _arm_onboarding_pin(ob, msisdn)
    if ob.step == "pin":
        if not re.fullmatch(r"\d{6}", val):
            return reply(msisdn, "Your PIN must be exactly 6 digits. Try again.")
        ob.payload["pin_hash"] = make_password(val)  # never store the raw PIN
        _onboard_to(ob, "pin_confirm")
        return reply(msisdn, "Great - re-enter your *6-digit PIN* to confirm.")
    if ob.step == "pin_confirm":
        if not re.fullmatch(r"\d{6}", val) or not check_password(val, ob.payload.get("pin_hash", "")):
            ob.payload["pin_hash"] = ""
            _onboard_to(ob, "pin")
            return reply(msisdn, "Those didn't match. Let's set it again - create your *6-digit PIN*.")
        return _finish_onboarding(ob, msisdn, val)
    _clear_onboarding(msisdn)
    return reply(msisdn, UNLINKED)


def _signin_reply(ob: WaOnboarding, msisdn: str, text: str) -> None:
    """A message typed while the sign-in form is open: the form again, never a
    pointer at a card further up the chat."""
    from .login_flow import CODE_STATE, form_not_opened, send_form, start_login

    low = text.strip().lower()
    waiting_code = ob.step == CODE_STATE
    warning = guidance.answer(msisdn, text, naming_someone=True)
    if _code_at_a_form(text):
        warning = PIN_OR_CODE_IN_CHAT if waiting_code else PIN_IN_CHAT
    if warning:
        if _again_with_warning(msisdn, warning, "Sign in", lambda lead: send_form(ob, lead)):
            return None
        return form_not_opened(msisdn, warning)
    if waiting_code and _NEW_CODE_RE.search(low):
        return start_login(msisdn)
    asked = (low in ("2", "proceed", "continue", "sign in", "login", "log in")
             or LINK_INTENT.search(low) or understanding.link_trouble(text))
    # "Code", not "email code": it may have gone by SMS.
    needs = "your code and PIN" if waiting_code else "your PIN"
    if not asked and not _card_due(msisdn):
        return reply(msisdn, f"Tap *Sign in* on the card above to enter {needs}. "
                             "Reply *cancel* to stop.")
    body = "" if asked else f"Tap *Sign in* below to enter {needs}. Reply *cancel* to stop."
    if send_form(ob, body=body):
        return None
    _card_not_sent(msisdn)
    return form_not_opened(msisdn)


def _finish_onboarding(ob: WaOnboarding, msisdn: str, pin: str) -> bool:
    fn = (ob.payload.get("first_name") or "").strip()
    # Release 4 opens the account part-way through the form, before the BVN step
    # (the bank account can only be opened for an account that exists). Then the
    # PIN is all that is left to set here.
    from .release4 import signup_user
    user = signup_user(ob)
    if user is not None:
        if pin:
            user.set_transaction_pin(pin)
            user.save()
        elif user.use_signup_pin():
            user.save(update_fields=list(User.PIN_UPDATE_FIELDS))
        _clear_onboarding(msisdn)
        if user.transaction_pin:
            _mark_verified(msisdn)      # they have just given it
        from .release4 import send_signup_welcome
        send_signup_welcome(user, msisdn)
        return True
    user = _create_onboarded_user(ob, msisdn, pin)
    if user is None:  # raced with the app / another signup
        _clear_onboarding(msisdn)
        reply(msisdn, "This number already has a Zitch account. Reply *2* to sign in securely here.")
        return False
    if user.use_signup_pin():
        user.save(update_fields=list(User.PIN_UPDATE_FIELDS))
    _clear_onboarding(msisdn)
    if user.transaction_pin:
        _mark_verified(msisdn)
    _send_signup_welcome_text(user, msisdn, fn, user.transaction_pin)
    return True


def _create_onboarded_user(ob: WaOnboarding, msisdn: str, pin: str):
    """The account, its wallet and its chat link, or none of them: a failure
    half-way left a phone number that could neither sign up again nor sign in."""
    with db_transaction.atomic():
        user = _open_onboarded_account(ob, msisdn, pin)
    if user is not None:
        signup_alert.announce(user)
    return user


def _open_onboarded_account(ob: WaOnboarding, msisdn: str, pin: str):
    """Create the account a signup describes, its wallet and its chat link.

    None when the phone already has an account. Sends nothing: the caller says
    what happens next, at the end of the form (_finish_onboarding) or part-way
    through it (release4, before the BVN step)."""
    wa_local = _local_phone(msisdn)
    # The account phone is the one TYPED on the signup form when there is one -
    # a customer may bank on a different line than they chat on. Falls back to
    # the WhatsApp number for the chat-question path, which never asks.
    local = (ob.payload.get("phone") or "").strip() or wa_local
    fn = (ob.payload.get("first_name") or "").strip()
    ln = (ob.payload.get("last_name") or "").strip()
    if User.objects.filter(phone=local).exists():
        return None
    # An email another account already uses is dropped silently; the customer
    # can add their own later.
    from accounts.models import email_in_use

    email = (ob.payload.get("email") or "").strip().lower()
    if email_in_use(email):
        email = ""
    # WhatsApp onboarding creates the account at Tier 1 (there is no Tier 0), identically to
    # the app. Tier 1 requires verified contacts and BVN or NIN; the customer completes
    # those checks securely from WhatsApp.
    user = User.objects.create(
        username=local, phone=local, first_name=fn, last_name=ln, tier=1,
        email=email,
        onboarded_via_whatsapp=True,
        email_verified=bool(email and ob.payload.get("email_verified_flow")),
        # Proved only by the SMS code in the sign-up form (17 Nov 2026), even
        # for the number they are chatting from.
        phone_verified=bool(ob.payload.get("phone_verified_flow")),
    )
    # The app password, when the signup collected one. It arrives ALREADY HASHED
    # from the Flow (see _submit_signup_password) - assigned, not re-hashed,
    # because the raw string was deliberately never kept: an abandoned signup, or
    # a database read by anyone at all, must yield a hash and not a credential.
    #
    # This is what makes one account work in both places: the same email and
    # password now sign in to the mobile app, and the WhatsApp side keeps
    # authenticating by the chat number plus the PIN. Without it the account
    # existed with no password at all and the customer had to run "Forgot
    # password" before they could ever open the app.
    pw_hash = (ob.payload.get("flow_pw_hash") or "").strip()
    if pw_hash:
        user.password = pw_hash
    else:
        user.set_unusable_password()   # "Forgot password" sets one in the app
    # The PIN chosen with the SMS code, also already hashed. Held until sign-up
    # is finished (User.use_signup_pin).
    user.signup_pin = (ob.payload.get("signup_pin_hash") or "").strip()
    if pin:
        user.set_transaction_pin(pin)
    # Consent was captured before anything was collected; copy it onto the
    # account now that there is one to hang it on. Absent when the notice is not
    # live on this deploy, which is why these are nullable rather than defaulted
    # to "now" - a consent timestamp nobody actually gave is worse than none.
    consented = (ob.payload.get("privacy_consent_at") or "").strip()
    if consented:
        user.privacy_consent_at = parse_datetime(consented)
        user.privacy_consent_version = str(ob.payload.get("privacy_consent_version") or "")[:32]
    user.save()
    get_or_create_wallet(user)
    WhatsAppLink.objects.create(
        user=user, wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE, linked_at=timezone.now(),
    )
    return user


def _send_signup_welcome_text(user, msisdn: str, fn: str, has_pin) -> None:
    """The welcome a signup without the in-form BVN step ends on, then straight
    into account setup in the chat."""
    reply(
        msisdn,
        f"✅ *Welcome to Zitch, {fn.title() or 'there'}!* Your sign-in is ready.\n\n"
        "Next, verify your BVN or NIN and confirm your contact details to activate "
        "transfers, bills, airtime and data. You can complete every step here.\n\n"
        # Said out loud, because an empty wallet is the state EVERY new account
        # starts in and nothing else in this message mentions it. A customer who
        # finishes signup and goes straight to "send 5k" meets an insufficient-
        # balance refusal as their first real interaction - which reads as the
        # account not working, rather than as the one step nobody told them
        # about. The account number this points at is minted just below.
        "💰 *Next: add money.* Your wallet starts at ₦0 - reply *6* any time for "
        "your Zitch account number and transfer to it from any bank.\n\n"
        + ("" if has_pin else
           "🔐 Reply *reset pin* to set your *transaction PIN* securely before "
           "you send money.\n\n")
        # Verification runs now, not "later": account setup below collects the ID
        # and the SMS code, then rolls into whatever is left. Only when the bank
        # integration is off is there nothing to roll into, so only then is the
        # customer told to start it themselves.
        + ("" if wallet_views._wema_funding_enabled() else
           "To verify your identity, reply *8* - we'll do your phone, email and "
           "BVN or NIN right here.\n\n")
        + "🔒 *Tip:* lock this chat with your fingerprint - tap our name above -> "
          "*Chat lock*. Reply *lock* for the steps.\n\n"
        + menu_text()
        + "\n\n📋 *Note:* verify your *BVN or NIN* - reply *8* - before your "
          "personal Zitch account number can be created.",
    )
    # Roll straight into minting their funding NUBAN - a wallet you can't pay
    # into isn't much of an account. Skipped quietly when the bank integration
    # is off; option 6 offers the same setup any time.
    if wallet_views._wema_funding_enabled():
        _start_add_account(user, msisdn, after_signup=True)


PHONE_CODE_LOCK = timedelta(minutes=10)
PHONE_CODE_LOCKED_TEXT = ("That's 3 incorrect codes. Please wait 10 minutes, then tap "
                          "Resend code for a new one.")


def phone_code_locked(ob: WaOnboarding) -> bool:
    """Three wrong codes lock this sign-up's phone step for 10 minutes."""
    until = ob.payload.get("phone_code_locked_until") or ""
    try:
        return bool(until) and timezone.now() < timezone.datetime.fromisoformat(until)
    except (TypeError, ValueError):
        return False


def _once_more_today(key: str, limit: int) -> bool:
    """Count one more `key`, and say whether today still allows it. 0 is no limit."""
    if limit <= 0 or not getattr(settings, "RATELIMIT_ENABLE", True):
        return True
    return count_in_window(key, 86400) <= limit


def _give_back_today(user, key: str) -> None:
    """The bank did not answer, so that was not the customer's try. As many a day as
    the sign-up page gives back, so an outage is not a way to keep asking the bank."""
    from .signup_web import LIMITS

    if (getattr(settings, "RATELIMIT_ENABLE", True)
            and _once_more_today(f"wa:bank-down-day:{user.pk}", LIMITS["bank_failures"])):
        try:
            cache.decr(key)
        except ValueError:
            pass        # the day ended in between


def model_allowed(msisdn: str) -> bool:
    """Count one message for the model to read. Each is a paid call to its provider,
    and the 30 messages a minute a number may send could each be one, all day."""
    allowed = _once_more_today("wa:model-day:" + opaque_cache_identifier("wa-model", msisdn),
                               settings.WHATSAPP_AI_DAILY_LIMIT)
    if not allowed:
        note(route="model_limit")
    return allowed


def bank_resend(user, tracking_id: str, *, bvn: bool) -> dict:
    """wema_provider.resend_wallet_otp, as often in a day as the sign-up page allows.
    Each is an SMS from the bank to the phone on that BVN or NIN, which need not be
    the sender's own, and "resend" asked for one on every message."""
    from .signup_web import LIMITS, OVER_LIMIT_TEXT

    key = f"wa:bank-resend-day:{user.pk}"
    if not _once_more_today(key, LIMITS["resends"]):
        return {"success": False, "message": OVER_LIMIT_TEXT}
    res = wema_provider.resend_wallet_otp(user.phone or "", tracking_id, bvn=bvn)
    if not res.get("success"):
        _give_back_today(user, key)
    return res


def _phone_code_allowed(phone: str) -> bool:
    """Whether one more confirmation code may be sent to this number: the app's own
    two limits, OTP_DAILY_CODE_LIMIT a day for one number and SIGNUP_SMS_HOURLY_LIMIT
    an hour across everyone.

    Nothing kept on the sign-up can bound this. "Cancel" and "Create account" start
    it afresh, with its lock and its resends forgotten, and each code is an SMS Zitch
    pays for and three more guesses at a number the sender may not own."""
    from accounts.views import _signup_sms_budget_ok

    return (_once_more_today("wa:phone-code-day:" + opaque_cache_identifier("wa-phone-code", phone),
                             int(getattr(settings, "OTP_DAILY_CODE_LIMIT", 10) or 0))
            and _signup_sms_budget_ok())


def send_onboarding_phone_code(ob: WaOnboarding) -> bool:
    """Mint, arm and SMS the phone confirmation code to the typed number -
    every sign-up, including the number they are chatting from. False when
    this deploy cannot deliver an SMS, while the 10-minute lock is on, or when
    this number or the platform has had its share (_phone_code_allowed)."""
    if phone_code_locked(ob):
        return False
    typed = ob.payload.get("phone", "")
    test_code = (settings.TEST_OTP_CODE
                 if getattr(settings, "TEST_OTP_PHONE", "") == typed else "")
    if not sms_live() and not test_code:
        return False
    if not test_code and not _phone_code_allowed(typed):
        log.warning("wa_phone_code_capped phone=%s", mask_pii(typed))
        return False
    code = test_code or f"{secrets.randbelow(10**6):06d}"
    if not test_code:
        sent = send_sms(typed, f"Zitch: {code} is your phone confirmation code. "
                               "It expires in 15 minutes. Never share it.",
                        timeout=FLOW_SEND_TIMEOUT)
        if not sent.get("success"):
            return False
    ob.payload.update({"phone_code_hash": hash_chat_code(code),
                       "phone_code_exp": (timezone.now() + timedelta(minutes=15)).isoformat(),
                       "phone_code_attempts": 0})
    ob.payload.pop("phone_code_locked_until", None)
    return True


#: Tries at one SMS code before it is done with.
PHONE_CODE_ATTEMPTS = 3


def count_code_attempt(row, key: str) -> int:
    """Count one try at a code on the stored row, before the code is checked, and
    return how many that makes.

    Submissions overlap: a double tap, a retry from Meta, one card open on two
    devices. Each read the count, spent a third of a second checking its code, then
    wrote back one more than it had read, so a burst of guesses cost one attempt."""
    with db_transaction.atomic():
        live = type(row).objects.select_for_update().filter(pk=row.pk).first()
        if live is None:
            return PHONE_CODE_ATTEMPTS + 1      # ended by the one before it
        live.payload[key] = int(live.payload.get(key) or 0) + 1
        live.save(update_fields=["payload"])
    row.payload[key] = live.payload[key]
    return row.payload[key]


def check_onboarding_phone_code(ob: WaOnboarding, code: str):
    """("ok", "") verified, ("retry", why) try again, or ("locked", why) for
    10 minutes after 3 wrong codes. The sign-up is never ended here: the phone
    must be verified to go on, so the customer waits and asks for a new code."""
    if phone_code_locked(ob):
        return "locked", PHONE_CODE_LOCKED_TEXT
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    if len(digits) != 6:
        return "retry", "The code is exactly 6 digits - check the SMS and try again."
    exp = ob.payload.get("phone_code_exp", "")
    if not ob.payload.get("phone_code_hash") or (
            exp and timezone.now() > timezone.datetime.fromisoformat(exp)):
        return "retry", "That code expired. Tap Resend code for a new one."
    attempts = count_code_attempt(ob, "phone_code_attempts")
    if attempts > PHONE_CODE_ATTEMPTS or not check_password(digits, ob.payload["phone_code_hash"]):
        if attempts >= PHONE_CODE_ATTEMPTS:
            ob.payload["phone_code_locked_until"] = (timezone.now() + PHONE_CODE_LOCK).isoformat()
            ob.payload.pop("phone_code_hash", None)
            type(ob).objects.filter(pk=ob.pk).update(payload=ob.payload)
            return "locked", PHONE_CODE_LOCKED_TEXT
        return "retry", f"That code isn't right. {PHONE_CODE_ATTEMPTS - attempts} attempt(s) left."
    ob.payload["phone_verified_flow"] = True
    for key in ("phone_code_hash", "phone_code_exp", "phone_code_attempts"):
        ob.payload.pop(key, None)
    ob.save(update_fields=["payload"])
    return "ok", ""


def finish_onboarding_from_flow(ob: WaOnboarding, pin: str) -> str:
    """Complete a signup whose PIN was set in the secure Flow.

    Reaching this step is already the durable proof: the only routes into the
    password/PIN ladder are the signup details page and either the same
    WhatsApp phone or a successful SMS code. Re-checking transient payload flags
    here caused a fully verified production signup to be rejected after the PIN
    confirmation, even though every enforced screen had passed.
    """
    msisdn = ob.msisdn
    in_form = bool((ob.payload or {}).get("signup_user_id"))
    if not _finish_onboarding(ob, msisdn, pin):
        return "That account already exists. Reply 2 from its registered WhatsApp number to sign in securely."
    if in_form:
        return "✅ Your Zitch account is ready."
    return "✅ PIN set - your Zitch account is ready. Head back to the chat."


# --------------------------------------------------------------------------- #
# balance
# --------------------------------------------------------------------------- #
def _funding_spending_notice(funding: dict) -> str:
    """Describe the funding account's current payment capabilities."""
    if (funding.get("has_account") is False and not funding.get("account_setup_state")
            and not funding.get("migration_message")):
        # Bills need the account the money comes from. "Bill payments are currently
        # unavailable" read as a fault, when the step left is the customer's.
        return "\n\nYour account number isn't ready yet. Reply *6* to finish setting it up."
    legacy = funding.get("spending_available") is not False
    transfers = funding.get("transfers_available", legacy)
    bills = funding.get("bill_payments_available", legacy)
    if transfers and bills:
        return ""
    if bills:
        message = "Bill payments are available. Transfers are currently unavailable."
    elif transfers:
        message = "Bill payments are currently unavailable."
    else:
        message = "Transfers and bill payments are currently unavailable."
    detail = str(funding.get("migration_message") or "")
    return "\n\n" + message + (" " + detail if detail else "")


def _do_balance(user, msisdn: str) -> None:
    from wallet.deposit_sync import refresh_deposits_briefly

    # Only spend a small part of the chat response budget waiting for Wema.
    # A slow statement continues in the existing deduplicated background job.
    pending = False
    if _REPLY_SINK.get() is None:
        pending = refresh_deposits_briefly(user, max_wait_seconds=0.2) is None
    bals = all_balances(user)
    funding = customer_funding_account(user)
    notice = _funding_spending_notice(funding)
    if pending and getattr(settings, "WEMA_DEPOSIT_SYNC_WAIT_SECONDS", 5) > 0:
        notice += "\n\nChecking recent deposits. They may take a moment to appear."
    balances = wallet_balance_payload(user)
    total, available = balances["balance"], balances["available_balance"]
    historical = balances["historical_balance"]
    if available != total or historical:
        lines = [f"Total NGN wallet balance: {_money(total)}",
                 f"Available for bills: {_money(available)}"]
        if historical:
            lines.append(f"Historical funds unavailable for bills: {_money(historical)}")
        lines.extend(f"{ccy} {bal:,.2f}" for ccy, bal in bals.items() if ccy != "NGN")
        return reply(msisdn, "💰 Your balances:\n" + "\n".join(lines) + notice)
    if len(bals) == 1:
        return reply(msisdn, f"💰 Your Zitch balance is {_money(bals['NGN'])}." + notice)
    lines = [(_money(bal) if ccy == "NGN" else f"{ccy} {bal:,.2f}") for ccy, bal in bals.items()]
    reply(msisdn, "💰 Your balances:\n" + "\n".join(lines) + notice)


# --------------------------------------------------------------------------- #
# add money - the user's dedicated (reserved) account for bank-transfer funding
# --------------------------------------------------------------------------- #


def send_number_to_copy(msisdn: str, number) -> None:
    """The account number as a message of its own: holding a WhatsApp message
    copies all of it, so in the details message the number comes with the rest.
    Never raises: the details have already gone."""
    if not number or _REPLY_SINK.get() is not None:     # a page shows the details itself
        return
    try:
        reply(msisdn, str(number))
    except Exception:  # noqa: BLE001
        log.warning("wa_account_number_not_sent", exc_info=True)


def _send_account_details(msisdn: str, wallet, intro: str = "🏦 *Add money to your wallet*") -> None:
    funding = customer_funding_account(wallet.user)
    if funding.get("account_setup_state") in {"partnership_review", "legacy_funding_review"}:
        return reply(msisdn, funding.get("migration_message") or
                     "Your previous funding account needs review. Please contact Zitch Support.")
    # A retained former-provider NUBAN can still exist on Wallet while the
    # Partnership cutover is held. Never show empty or stale transfer details,
    # and never suggest that a deposit will be credited to an unavailable rail.
    if funding.get("account_setup_state") == "partnership_unavailable":
        return reply(msisdn,
                     "Bank transfer funding is temporarily unavailable. Do not send "
                     "money to a previously issued Zitch account until your "
                     "new account number is confirmed here.")
    if not funding.get("can_fund") or not funding.get("account_number"):
        return reply(msisdn,
                     "Your partner-bank funding account is not ready yet. "
                     "Complete account setup before sending money to Zitch.")
    accts = funding.get("bank_accounts") or []
    if len(accts) > 1:
        body = "\n".join(f"🔢 *{a.get('account_number')}* - {a.get('bank_name')}" for a in accts)
    else:
        body = f"🔢 *{funding.get('account_number', '')}*\n🏛️ {funding.get('bank_name', '')}"
    timing = "Your wallet is credited automatically once the transfer arrives."
    spending = _funding_spending_notice(funding)
    reply(
        msisdn,
        f"{intro}\n\n"
        f"Transfer to your dedicated Zitch account from any bank. {timing}\n\n"
        f"{body}\n"
        f"👤 {funding.get('account_name', '')}{spending}\n\n"
        # The number on its own is not an instruction. This is the screen a new
        # customer reaches at the end of signup, so it should close on what to do
        # next and how they will know it worked, rather than leaving them to
        # infer both from an account number.
        "Send money to it whenever you're ready, then reply *1* to see your balance.",
    )
    send_number_to_copy(msisdn, funding.get("account_number"))
    from wallet.deposit_sync import expect_deposit

    expect_deposit(wallet=wallet)


def _do_add_money(user, msisdn: str, *, intro: str = "") -> None:
    """Show the user's dedicated Zitch account for bank-transfer funding (credited
    automatically by the reconcile_wema poller) - or, if it hasn't been minted
    yet, run the identity + OTP round-trip right here in the chat."""
    wallet = get_or_create_wallet(user)
    funding = customer_funding_account(user)
    if funding.get("account_setup_state") in {"partnership_review", "legacy_funding_review"}:
        return _send_account_details(msisdn, wallet)
    if wallet.account_number:
        return _send_account_details(msisdn, wallet, **({"intro": intro} if intro else {}))
    return _start_add_account(user, msisdn)


def _start_pin_reset(user, msisdn: str) -> None:
    """Set or replace the transaction PIN, in the encrypted Flow.

    Anyone holding this chat can reach this, and a PIN reset hands over the one
    credential that moves money - so the bar is the verified identity itself,
    not possession of the thread. An unverified account is sent to verification
    rather than being told to contact support, because that is the actual next
    step.
    """
    # A verified phone, a verified BVN or NIN, and a live SMS code to that phone.
    # A verified email was also required until 26 Dec 2026, but sign-up asks for
    # one and never confirms it, so most WhatsApp customers could only be sent to
    # support. The owner chose the SMS code alone. It is the only live proof: a
    # SIM swap that also takes over this chat is enough to replace the PIN. A
    # confirmed email is told when it happens (accounts.pin_reset).
    missing = [] if user.phone_verified else ["phone number"]
    identity_missing = not (user.bvn_verified or user.nin_verified)
    if identity_missing:
        missing.append("BVN or NIN")
    if missing:
        listed = " and ".join(missing)
        _clear_actions(msisdn)
        # Reply 8 leads to the BVN/NIN step and nowhere else, so it is offered
        # only when that is what is missing.
        next_step = ("Reply *8* to verify now." if identity_missing
                     else "Contact Zitch Support to confirm it.")
        return reply(msisdn, f"🔐 To set a new PIN we first need to verify your {listed} - "
                             "your PIN authorises payments, so we confirm it's really you.\n\n"
                             + next_step)
    # Checked before the open reset is cleared, so the last code sent still works.
    sends_sms = not (getattr(settings, "TESTING", False) or settings.DEBUG) \
        and not _kyc_test_code(user)
    if sends_sms and not _pin_reset_sms_allowed(user):
        log.warning("wa_pin_reset_sms_capped user=%s", user.pk)
        return reply(msisdn, "🔐 We've already sent several PIN reset codes recently. "
                             "Use the latest code on the secure screen, or try again later.")
    _clear_actions(msisdn)
    # The verified flags prove who the account belongs to; they do not prove who
    # is HOLDING this chat today. A messenger session outlives a SIM swap, and a
    # PIN reset hands over the credential that moves money - so the reset opens
    # on a live SMS code to the account phone, and only the code advances to the
    # PIN pair (same flow session, next page). Dev/test deploys skip the code:
    # they have no SMS rail and the suite exercises the pair directly.
    payload = {"pin_attempts": 0}
    skip_otp = getattr(settings, "TESTING", False) or settings.DEBUG
    if not skip_otp:
        code = _kyc_test_code(user) or f"{secrets.randbelow(10**6):06d}"
        if not sms_live() and not _kyc_test_code(user):
            # No deliverable SMS means no PIN reset. Keep the secure retry route.
            return reply(msisdn, "🔐 We couldn't send the confirmation SMS just now, so the "
                                 "PIN can't be reset yet. Reply *reset pin* to try again "
                                 "shortly, or contact Zitch support.")
        if not _kyc_test_code(user):
            sent = send_sms(user.phone or "",
                            f"Zitch: {code} is your PIN reset code. It expires in 10 minutes. "
                            "Never share it.")
            if not sent.get("success"):
                return reply(msisdn, "🔐 We couldn't send the confirmation SMS just now, so the "
                                     "PIN can't be reset yet. Reply *reset pin* to try again "
                                     "shortly, or contact Zitch support.")
        payload.update({
            "pin_reset_otp_hash": hash_chat_code(code),
            "pin_reset_otp_exp": (timezone.now() + timedelta(minutes=10)).isoformat(),
            "pin_reset_otp_attempts": 0,
            "flow_screen": CODE_SCREEN,
        })
    pa = _new_flow(user, msisdn, "setpin", FLOW_PIN_STATE, payload)
    if _send_pin_reset_card(pa, user, msisdn):
        if payload.get("pin_reset_otp_hash"):
            return reply(msisdn, "🔐 We sent a code by SMS. Enter it on the secure screen above, "
                                 "then choose your new *6-digit PIN*.")
        return reply(msisdn, "🔐 Tap the secure screen above to set your new *6-digit PIN*. "
                             "It never appears in this chat.")
    # No fail-open here: unlike a BVN, a PIN typed into a thread is the
    # credential itself sitting in the customer's history forever.
    _clear_actions(msisdn)
    return reply(msisdn, "🔐 Secure PIN entry isn't available right now. "
                         "Reply *reset pin* to try again shortly, or contact Zitch support.")


def _send_pin_reset_card(pa: PendingAction, user, msisdn: str, lead: str = "") -> bool:
    """Send this PIN reset's secure card at the step it is on - the SMS code page
    while the code is unproven, otherwise the new-PIN page. True if it went.
    `lead` is a line to put above the card's own words.

    Shared by the first send and by "continue" under an open reset. "continue"
    used to re-send the PAYMENT card ("Confirm payment", opening on the PIN pad),
    which skipped the code page the reset depends on.
    """
    if not flows_live():
        return False
    if pa.payload.get("pin_reset_otp_hash"):
        masked = f"•••••{(user.phone or '')[-4:]}"
        header, body, cta = ("Reset your PIN", "Confirm it's you, then choose your new PIN - "
                                               "all on the secure screen.", "Reset PIN")
        screen, data = CODE_SCREEN, {"summary": f"Enter the code we sent by SMS to {masked}",
                                     "label": "PIN reset code", "error": ""}
    else:
        header, body, cta = ("Set your PIN", "Choose the 6-digit PIN you'll use to "
                                             "authorise payments.", "Set PIN")
        screen, data = PIN_SCREEN, pin_screen_send_data(
            "Create a 6-digit PIN", details="You'll enter it again to confirm")
        # A new card opens on the create page, so a first entry held from an
        # earlier card must not be waiting to be "confirmed" by it.
        pa.payload.pop("new_pin_hash", None)
    # The session answers re-renders from the screen this card opens on.
    pa.payload["flow_screen"] = screen
    pa.payload["card_cta"] = cta        # what the chat names when it points at the card
    _touch(pa, payload=pa.payload)
    if lead:
        body = f"{lead}\n\n{body}"
    return bool(send_flow(msisdn, sign_flow_token(pa), header=header, body=body,
                          screen=screen, screen_data=data, cta=cta).get("success"))


def _do_ai_consent(link: WhatsAppLink, msisdn: str, low: str) -> None:
    """Turn the AI intent layer on or off for THIS customer.

    The consent is the customer's - their free-form messages are what would be
    sent to a third-party model - so they grant it themselves. It defaults off
    and previously had no way to be turned on at all, which left the whole AI
    layer unreachable however the operator configured it.
    """
    if low in ("ai on", "enable ai"):
        if not link.ai_enabled:
            link.ai_enabled = True
            link.save(update_fields=["ai_enabled"])
        return reply(msisdn, "🤖 *Smart replies are on.* You can now type naturally - "
                             "\"send 5k to my brother\", \"buy 1000 airtime\".\n\n"
                             "Your messages are read by an AI assistant to work out what you want. "
                             "Account numbers and PINs are never sent to it, and every payment still "
                             "needs your confirmation and PIN.\n\nReply *ai off* to turn this off.")
    if low in ("ai off", "disable ai"):
        if link.ai_enabled:
            link.ai_enabled = False
            link.save(update_fields=["ai_enabled"])
        return reply(msisdn, "🤖 *Smart replies are off.* The menu and keywords work as always.")
    state = "on" if link.ai_enabled else "off"
    return reply(msisdn, f"🤖 Smart replies are currently *{state}*.\n\n"
                         "With them on you can type naturally instead of using the menu. "
                         "Reply *ai on* or *ai off*.")


_STATUS_LABEL = {"success": "successful ✅", "pending": "still pending ⏳", "failed": "not successful ❌"}

#: How a customer's word for a transaction type maps onto the ledger's `service`
#: text. Matched against the service label because that is what the row actually
#: carries - there is no type column to filter on.
_KIND_PATTERNS = {
    "transfer": r"transfer|sent|withdraw",
    "airtime": r"airtime",
    "data": r"data",
    "bill": r"electric|cable|tv|bill|disco|water",
    "funding": r"fund|deposit|top.?up|credit",
}

#: A day either side of the day the customer named. People say "2 days ago" for
#: something that happened 58 hours back, and a window that took them literally
#: would answer "I can't find it" about a payment sitting right there.
_DAY_FUZZ = 1

#: Naira either side of a stated amount, so "5k" still matches ₦5,000 sent with a
#: ₦10.75 fee folded in, or a ₦4,950 transfer the customer rounded when retelling.
_AMOUNT_FUZZ = Decimal("100")


def _status_of(t) -> str:
    from wallet.models import Transaction

    if t.transaction_status == Transaction.SUCCESS:
        return "success"
    if t.transaction_status == Transaction.FAILED:
        return "failed"
    return "pending"


#: The furthest back a "days ago" in a history or report question reaches.
_MAX_DAYS_AGO = 3650


def _find_txns(user, *, amount=None, days_ago=None, kind=None, recipient=None,
               status=None, reference=None, limit=6) -> list:
    """The customer's own description of a transaction -> the matching ledger rows.

    Every filter is optional and narrows independently, because a message gives
    whatever it gives ("the 5k from Tuesday", "that transfer to Ada", "ZT-1234").
    Deliberately fuzzy on amount and date - see the constants above. Newest first,
    so a tie between two matching rows is broken toward the one most likely to be
    on the customer's mind.
    """
    # Imported locally and aliased: this module already binds `time` to the
    # stdlib module (time.monotonic in the settle poll), so datetime.time cannot
    # take that name at module scope.
    from datetime import datetime as _datetime, time as _time

    from wallet.models import Transaction

    qs = customer_visible_transactions(Transaction.objects.filter(user=user))
    if reference:
        # An exact reference is the customer quoting our own receipt back at us:
        # it identifies one row, so nothing else may narrow it further.
        return list(qs.filter(reference__iexact=str(reference).strip())[:1])
    if amount is not None:
        try:
            target = Decimal(str(amount))
            qs = qs.filter(amount__gte=target - _AMOUNT_FUZZ, amount__lte=target + _AMOUNT_FUZZ)
        except (InvalidOperation, TypeError):
            pass
    if days_ago is not None:
        try:
            # Bounded: a "days ago" beyond any account's history is noise, and an
            # unbounded one (999999) overflows the date and dead-letters the message.
            day = timezone.localdate() - timedelta(days=min(max(0, int(days_ago)), _MAX_DAYS_AGO))
            start = timezone.make_aware(_datetime.combine(day - timedelta(days=_DAY_FUZZ), _time.min))
            end = timezone.make_aware(_datetime.combine(day + timedelta(days=_DAY_FUZZ), _time.max))
            qs = qs.filter(created__gte=start, created__lte=end)
        except (TypeError, ValueError, OverflowError):
            pass
    if kind and _KIND_PATTERNS.get(kind):
        qs = qs.filter(service__iregex=_KIND_PATTERNS[kind])
    if status:
        wanted = {"failed": Transaction.FAILED, "pending": Transaction.PENDING,
                  "successful": Transaction.SUCCESS, "success": Transaction.SUCCESS}.get(status)
        if wanted:
            qs = qs.filter(transaction_status=wanted)
    if recipient:
        # The label carries the name a transfer went to ("Transfer to ADA OKON").
        # A miss there is then read by name, word by word: a misspelling ("queen
        # dajuma"), the payer of money received, or the name in another order.
        from .people import matching_transactions

        name = str(recipient).strip()[:40]
        exact = list(qs.filter(service__icontains=name).order_by("-created")[:limit])
        return exact or matching_transactions(qs, name, limit=limit)
    return list(qs.order_by("-created")[:limit])


def _txn_line(t) -> str:
    """One transaction as the customer should read it: outcome first."""
    from wallet.models import Transaction

    sign = "＋" if t.direction == Transaction.IN else "－"
    label = (t.service or "").strip() or ("Credit" if t.direction == Transaction.IN else "Debit")
    icon = {"success": "✅", "pending": "⏳", "failed": "❌"}[_status_of(t)]
    return f"{icon} {sign}{_money(t.amount)}  ·  {label}\n     _{timezone.localtime(t.created):%d %b, %I:%M %p}_"


def _do_history(user, msisdn: str, count=None, *, amount=None, days_ago=None,
                kind=None, recipient=None, status=None, as_document=None) -> None:
    """Answer a question about past activity.

    Two different questions wear the same clothes here, and answering the wrong
    one is what made the assistant feel deaf: "send me a statement" wants a
    LIST (and a file), while "I sent 5k to someone 2 days ago, help me check"
    wants ONE answer about ONE payment. When the message carries any identifying
    detail this is a lookup and replies in the chat about what it found; only a
    bare history request - or an explicit ask for a statement - attaches the PDF.

    A statement is a heavy thing to send: it is 250KB, it lands as a file card,
    and sending one in answer to "did my transfer arrive?" makes the customer do
    the work of finding their own answer inside it.
    """
    lookup = any(x is not None for x in (amount, days_ago, kind, recipient, status))

    if lookup:
        rows = _find_txns(user, amount=amount, days_ago=days_ago, kind=kind,
                          recipient=recipient, status=status)
        if not rows:
            said = _describe_query(amount=amount, days_ago=days_ago, kind=kind,
                                   recipient=recipient, status=status)
            return reply(
                msisdn,
                f"🔍 I couldn't find {said} on your account.\n\n"
                "It may have been sent from another app or account. Reply *9* to see your "
                "recent transactions, or tell me more about it and I'll take another look.")
        if len(rows) == 1:
            t = rows[0]
            # Remember what this answer was about, so the customer's next message
            # can say "it".
            ConversationState.for_msisdn(msisdn).remember_txn(t.reference)
            head = f"Your {_money(t.amount)} {(t.service or 'transaction').strip()} was {_STATUS_LABEL[_status_of(t)]}"
            body = (f"{head}\n\n"
                    f"🗓️ {timezone.localtime(t.created):%d %b %Y, %I:%M %p}\n"
                    f"🔖 Ref {t.reference}")
            if _status_of(t) == "pending":
                body += ("\n\nIt's still with the provider. These usually settle within a few "
                         "minutes - you'll get a message here the moment it does.")
            elif _status_of(t) == "failed":
                body += "\n\nYou were not charged for it."
            else:
                body += ("\n\nIf the person says they haven't received it, reply "
                         "*report a problem* and I'll open a case with support.")
            return reply(msisdn, body)
        found = _describe_query(amount=amount, days_ago=days_ago, kind=kind,
                                recipient=recipient, status=status)
        return reply(msisdn, f"🔍 I found {len(rows)} transactions matching {found}:\n\n"
                             + "\n".join(_txn_line(t) for t in rows)
                             + "\n\nReply *report a problem* if one of these needs looking into.")

    from wallet.models import Transaction

    try:
        count = max(1, min(int(count), 20))
    except (TypeError, ValueError):
        count = 8
    rows = list(customer_visible_transactions(
        Transaction.objects.filter(user=user)).order_by("-created")[:count])
    if not rows:
        return reply(msisdn, "🧾 No transactions yet. Reply *6* to add money and get started.")

    lines, pdf_rows = [], []
    for t in rows:
        sign = "＋" if t.direction == Transaction.IN else "－"
        label = (t.service or "").strip() or ("Credit" if t.direction == Transaction.IN else "Debit")
        lines.append(_txn_line(t))
        pdf_rows.append({"date": timezone.localtime(t.created).strftime("%d %b %Y, %I:%M %p"), "label": label,
                         "amount": _money(t.amount), "sign": sign, "status": _status_of(t),
                         "reference": t.reference})

    balance = _money(wallet_balance_payload(user)["balance"])
    generated = timezone.localtime().strftime("%d %b %Y, %I:%M %p")
    if count == 1:
        # "Was my last transaction successful?" names one payment as surely as a
        # lookup does - so "report it" straight afterwards has to resolve.
        ConversationState.for_msisdn(msisdn).remember_txn(rows[0].reference)
    header = (f"🧾 Your last transaction was {_STATUS_LABEL[_status_of(rows[0])]}."
              if count == 1 else f"🧾 *Your last {len(rows)} transactions*")
    caption = header + "\n\n" + "\n".join(lines) + f"\n\nBalance: {balance}"

    # The file is for a STATEMENT request. A one-line "was my last one ok?" gets
    # the answer in the thread where it was asked.
    if not as_document and count <= 3:
        return reply(msisdn, caption)

    from .providers import send_document, upload_media, wa_live

    sent = False
    if wa_live():
        try:
            from .receipt import render_statement_pdf

            # The same identity block as the app's statement (wallet/views.py
            # statement_request): whose account, its number, and the window,
            # over the last 30 days. The window reaches back further only if a
            # listed row is older, so the sheet never lists a payment outside
            # the period it states.
            today = timezone.localdate()
            oldest = min(timezone.localtime(t.created).date() for t in rows)
            date_from = min(today - timedelta(days=30), oldest).strftime("%Y-%m-%d")
            date_to = today.strftime("%Y-%m-%d")
            pdf = render_statement_pdf(
                pdf_rows, balance=balance, generated=generated,
                holder=(user.get_full_name() or "").strip() or user.email or "",
                account=get_or_create_wallet(user).account_number or "",
                period=f"{date_from} to {date_to}")
            filename = f"Zitch-Statement-{date_from}_{date_to}.pdf"
            media_id = upload_media(pdf, "application/pdf", filename)
            if media_id:
                sent = send_document(msisdn, media_id, filename, caption=caption).get("success", False)
                if sent:
                    _log_out(msisdn, "[statement sent]", {"success": True})
            if not sent:
                log.warning("wa_history_pdf_send_failed msisdn=%s", mask_pii(msisdn))
        except Exception:  # noqa: BLE001 - the text summary below must still land
            log.exception("wa_history_pdf_render_failed msisdn=%s", mask_pii(msisdn))
    if not sent:
        reply(msisdn, caption)


def _describe_query(*, amount=None, days_ago=None, kind=None, recipient=None, status=None) -> str:
    """The customer's own search terms, read back to them. A bare "I couldn't
    find it" leaves them unable to tell whether we misheard the amount, the day
    or the type - so we say which one we looked for."""
    bits = []
    if status:
        bits.append({"failed": "a failed", "pending": "a pending",
                     "successful": "a successful"}.get(status, "a"))
    if amount is not None:
        try:
            bits.append(f"{_money(Decimal(str(amount)))}")
        except (InvalidOperation, TypeError):
            pass
    bits.append({"transfer": "transfer", "airtime": "airtime purchase", "data": "data purchase",
                 "bill": "bill payment", "funding": "wallet funding"}.get(kind, "transaction"))
    if recipient:
        bits.append(f"to {str(recipient)[:40]}")
    if days_ago is not None:
        try:
            n = max(0, int(days_ago))
            bits.append("today" if n == 0 else "yesterday" if n == 1 else f"{n} days ago")
        except (TypeError, ValueError):
            pass
    return " ".join(b for b in bits if b)


#: The ways a customer says "something went wrong with that". Deliberately
#: tolerant of the referent ("report it", "escalate this") because those are the
#: shortest and therefore commonest forms, and they are exactly the ones a
#: keyword list without a memory has to refuse.
_REPORT_KEYWORD = re.compile(
    r"(?:report|escalate|complain|complaint|dispute|raise)"
    r"(?:\s+(?:a|an|this|that|it|the))?"
    r"(?:\s+(?:problem|issue|case|complaint|transaction|payment|last\s+one|one))?"
    r"|i\s+did\s?n[o']?t\s+(?:get|receive)\s+(?:the\s+|my\s+)?\w+"
    r"|(?:it|this|that)\s+did\s?n[o']?t\s+(?:work|go\s+through|come|enter|arrive)",
    re.I,
)


def _start_problem_report(user, msisdn: str) -> None:
    """The keyword path into a support case: show what could be wrong and let the
    customer point at it. The AI path names the transaction from the message;
    this one has no message to read, so it asks."""
    from wallet.models import Transaction

    rows = list(customer_visible_transactions(
        Transaction.objects.filter(user=user)).order_by("-created")[:5])
    if not rows:
        return reply(msisdn, "You don't have any transactions yet, so there's nothing to raise "
                             "a case about.\n\nIf you need help with something else:\n"
                             + (_more_info_block() or ""))
    return reply(msisdn, "🛟 *Report a problem*\n\nWhich transaction is it? Reply with the "
                         "amount and roughly when it happened - for example \"the ₦5,000 "
                         "transfer 2 days ago\".\n\n"
                 + "\n".join(_txn_line(t) for t in rows))


def _do_report_problem(user, msisdn: str, *, amount=None, days_ago=None, kind=None,
                       recipient=None, reference=None, reason=None, detail=None) -> None:
    """Open a real support case against a transaction the customer says went wrong.

    "Escalate this to customer support" used to reach nothing - the assistant had
    no tool for it, so the message fell through to a menu and the customer was
    left believing a human had been told. Nobody had been. This writes a Dispute,
    which is the same case record the app's own dispute flow and the ops console
    already work from, and it answers with the case number and the response
    window so the customer has something to hold us to.

    It never promises a refund. A dispute is an investigation, and the remedy is
    an audited path that a human decides on - see compliance.models.Dispute.
    """
    from django.db import IntegrityError

    from compliance.models import Dispute

    # "Report it." The word only means anything against what was just said, and
    # the customer has already told us which payment - by asking about it one
    # message ago. Asking them to describe it again is the channel forgetting a
    # conversation it was part of.
    if not any((amount, days_ago is not None, kind, recipient, reference)):      # 0 is today
        reference = ConversationState.for_msisdn(msisdn).referenced_txn()

    described = any((amount, days_ago is not None, kind, recipient, reference))
    rows = _find_txns(user, amount=amount, days_ago=days_ago, kind=kind,
                      recipient=recipient, reference=reference, limit=4) if described else []
    if not rows:
        if not described:
            # Nothing said, nothing remembered - the only honest move is to ask,
            # with the recent transactions in front of them so answering is a
            # glance rather than an effort of memory.
            return _start_problem_report(user, msisdn)
        said = _describe_query(amount=amount, days_ago=days_ago, kind=kind, recipient=recipient)
        return reply(
            msisdn,
            f"🔍 I couldn't find {said} on your account, so I don't have a transaction to "
            "raise a case against.\n\nReply *9* to see your recent transactions and tell me "
            "which one it is - or contact our team directly:\n" + (_more_info_block() or ""))
    if len(rows) > 1:
        return reply(msisdn, "I found more than one transaction that could be the one you mean:\n\n"
                             + "\n".join(_txn_line(t) for t in rows)
                             + "\n\nWhich one should I raise with support? Reply with the amount "
                               "and the date, or the reference.")

    txn = rows[0]
    reason = reason if reason in dict(Dispute.REASONS) else Dispute.NOT_RECEIVED
    # The customer's own words, capped to the column and stripped of newlines so
    # one message cannot fill the case list with whitespace.
    note = " ".join(str(detail or "").split())[:500]
    # Looked up before creating rather than via get_or_create: the "one open case
    # per reference" rule is a CONDITIONAL unique constraint (open/investigating
    # only), and a status__in lookup cannot be expressed as get_or_create kwargs
    # without trying to write it as a field.
    case = Dispute.objects.filter(
        user=user, reference=txn.reference,
        status__in=(Dispute.OPEN, Dispute.INVESTIGATING)).first()
    if case is not None:
        return reply(
            msisdn,
            f"📌 There's already an open case for that {_money(txn.amount)} "
            f"{(txn.service or 'transaction').strip()}.\n\n"
            f"🔖 Case #{case.id} · raised {timezone.localtime(case.created):%d %b}\n"
            f"⏳ We'll come back to you by {timezone.localtime(case.due):%d %b %Y}.\n\n"
            "You don't need to do anything else - we'll message you here as soon as there's "
            "an update.")
    try:
        case = Dispute.objects.create(
            user=user, reference=txn.reference, reason=reason,
            detail=note or "Raised from WhatsApp")
    except IntegrityError:
        # Lost a race with the same customer double-sending. The constraint did
        # its job; read back the winner rather than reporting a failure for a
        # case that now exists.
        case = Dispute.objects.filter(
            user=user, reference=txn.reference,
            status__in=(Dispute.OPEN, Dispute.INVESTIGATING)).first()
        if case is None:
            raise
    log.info("wa_dispute_opened case=%s ref=%s reason=%s", case.id, txn.reference, reason)
    return reply(
        msisdn,
        f"✅ I've opened a support case for your {_money(txn.amount)} "
        f"{(txn.service or 'transaction').strip()}.\n\n"
        f"🔖 Case #{case.id}\n"
        f"🧾 Transaction {txn.reference} · {timezone.localtime(txn.created):%d %b %Y, %I:%M %p}\n"
        f"⏳ Our team will come back to you by {timezone.localtime(case.due):%d %b %Y}.\n\n"
        "You'll get an update here - no need to send it again. If it's urgent you can also "
        "reach our team directly:\n" + (_more_info_block() or ""))


def _do_loan_balance(user, msisdn: str) -> None:
    """Read the owned loan and offer the existing ledger's secure repayment."""
    return savings_loans.show_loan(user, msisdn)


def _do_savings_balance(user, msisdn: str) -> None:
    """Paginated plans, maturity payouts and creation without an app handoff."""
    return savings_loans.show_savings(user, msisdn)


def _do_support(msisdn: str, lead: str = "", buttons: list | None = None) -> None:
    """Website / app / customer-care links, on demand as well as under the menu."""
    note(support=True)
    block = _more_info_block()
    if not block:
        said = "💬 *Need help?* Reply \"menu\" for options - or type your question and we'll help right here."
    else:
        said = ("💬 *Zitch help & information*\n\n" + block +
                "\n\nOr just type your question here - reply \"menu\" for options.")
    said = f"{lead}\n\n{said}" if lead else said
    if buttons:
        return reply_buttons(msisdn, said, buttons)
    return reply(msisdn, said)


# --------------------------------------------------------------------------- #
# kyc - prove both contact channels and both identity numbers without leaving
# the chat. Each step drives the same server-side checks the app uses, and the
# tier is DERIVED at the end (recompute_tier), never granted by this flow.
# --------------------------------------------------------------------------- #
# The identity slot defaults to BVN, but either proven BVN or NIN completes it.
# Both identifiers are required only for the bank's Tier 2 upgrade.
_KYC_STEPS = ("phone", "bvn")


#: PendingAction.state while the face step is waiting for an identity number that
#: arrived in the CHAT rather than the Flow. It needs its own state because the
#: answer is forwarded to the bank, not verified here - routing it through the
#: ordinary "bvn"/"nin" states would re-run verification on an identity the
#: customer has already proven, and never send the face link.
FACE_ID_STATE = "face_id"


def _face_step_available() -> bool:
    """Whether the chat can offer the bank's face check.

    Gated on the rail rather than always shown: with no Account Creation key the
    step would list an item the customer can never complete, and a ladder with a
    permanently unchecked rung reads as a broken account, not an optional extra.
    """
    return wema_provider.face_verify_live()


def _offer_bvn_verification_method(pa: PendingAction, msisdn: str, kind="bvn") -> None:
    """Offer Tier-1 BVN or NIN verification by bank SMS or hosted face."""
    kind = "nin" if kind == "nin" else "bvn"
    other = "bvn" if kind == "nin" else "nin"
    # A callback can attach the NUBAN before the bank's OTP identity round-trip
    # completes. The account-creation OTP cannot be started again against that
    # NUBAN, but the hosted face check can still prove its owner's BVN. Offer
    # only that working route so a funded Tier-0 customer is not stranded.
    wallet = get_or_create_wallet(pa.user)
    if wallet.account_number and not (pa.user.bvn_verified or pa.user.nin_verified):
        pa.payload["id_kind"] = kind
        pa.payload.pop("id_purpose", None)
        _touch(pa, state=BVN_METHOD_STATE, payload=pa.payload)
        return reply_buttons(
            msisdn,
            f"🪪 *Verify your {kind.upper()}*\n\nYour funding account is open, but identity "
            "verification is not confirmed yet. Use our partner bank's secure "
            "face check to finish Tier 1. Your funds remain available once the "
            "bank confirms the check.",
            [(f"{kind}_face", f"Verify {kind.upper()} with face"),
             (f"use_{other}", f"Use {other.upper()} instead")],
        )
    pa.payload["id_kind"] = kind
    pa.payload.pop("id_purpose", None)
    _touch(pa, state=BVN_METHOD_STATE, payload=pa.payload)
    methods = [(f"{kind}_sms", "SMS OTP")]
    message = "Choose SMS OTP to verify this identity."
    if _face_step_available():
        methods.append((f"{kind}_face", "Face verification"))
        message = "Choose SMS OTP or a face check on our partner bank's secure page."
    methods.append((f"use_{other}", f"Use {other.upper()} instead"))
    reply_buttons(
        msisdn,
        f"🪪 *How would you like to verify your {kind.upper()}?*\n\n" + message,
        methods,
    )


def _kyc_test_code(user) -> str:
    """The fixed TEST_OTP code, but ONLY for the one nominated test number.

    Scoped to `user.phone == TEST_OTP["PHONE"]`, exactly as the app's OTP model
    scopes it. An earlier version keyed only off "is TEST_OTP configured", which
    handed the same fixed code to EVERY customer's phone and email verification
    on any deploy where the pair was set - a far wider bypass than the switch is
    meant to be, and one that silently followed the pair into production.

    Reuses the app's switch rather than inventing a second one, so there is a
    single answer to "is a fixed code accepted anywhere", and wema_preflight
    already hard-fails while it is set."""
    test = getattr(settings, "TEST_OTP", {}) or {}
    phone, code = (test.get("PHONE") or "").strip(), (test.get("CODE") or "").strip()
    if not (phone and code) or (user.phone or "").strip() != phone:
        return ""
    # No hash of the number: with so few numbers in Nigeria, a hash of one gives it away.
    log.warning("wa_test_otp_used user=%s - TEST_OTP is set; "
                "REMOVE TEST_OTP_PHONE/TEST_OTP_CODE before go-live", user.pk)
    return code


def _kyc_outstanding(user) -> list:
    """Which steps this customer still owes, in order."""
    from accounts.models import rehydrate_verified_identity_flags

    # The worker may hold a User instance loaded before the OTP/face callback
    # committed. Refresh durable flags before rendering the checklist; a stale
    # object was the last way a completed BVN could reappear as pending.
    user.refresh_from_db(fields=["phone_verified", "email_verified",
                              "bvn_verified", "nin_verified", "bvn_hash",
                              "bvn_last4", "nin_hash", "nin_last4", "tier"])
    rehydrate_verified_identity_flags(user)
    # Partnership Tier 1 accepts either verified identity.
    done = {
        "phone": user.phone_verified,
        "email": user.email_verified,
        "bvn": user.bvn_verified or user.nin_verified,
        "nin": user.nin_verified,
    }
    # Wema hosted face is an ALTERNATIVE way to complete the BVN/NIN item, not a
    # fifth KYC rung. Tier 2 is a face photo sent to the bank with the account
    # upgrade, so neither belongs in the initial identity checklist.
    return [step for step in _KYC_STEPS if not done[step]]


def _tier_ladder_lines(user) -> str:
    """Each tier with where it stands and its daily transfer limit. The limits
    are read from the same table the payment guards enforce, so this card can
    never promise a different number.

    6 Dec 2026: the sign-up link sends Tier 1, 2 and 3 together, but the card
    showed only ✅ or ⬜, so a Tier 2 or Tier 3 that was with the bank, or that
    the bank turned down, looked as if it had never been sent. Each tier now
    says Verified, Processing, Not approved or Not started."""
    from accounts.models import User
    from accounts.views import tier2_claim_state, tier3_claim_state

    from wallet.models import Wallet

    banked = Wallet.objects.filter(user_id=user.pk).exclude(account_number="").exists()
    limits = {t: User.shown_daily_transfer_limit(t, banked=banked) for t in (1, 2, 3)}
    # The address saved at sign-up is what Tier 3 will check, so the card names
    # its area. Only the area: the street and house number stay out of the chat.
    # A verified address is not repeated at all (it showed in full before).
    saved = "" if user.address_verified else (getattr(user, "address", "") or "").strip()
    parts = [p.strip() for p in saved.split(",") if p.strip()]
    saved = ", ".join(parts[-2:]) if len(parts) > 2 else ""
    rows = (
        (1, "Tier 1 · Phone number and BVN or NIN",
         ("done" if user.tier >= 1 else "not_sent")),
        (2, "Tier 2 · BVN, NIN and face check", _tier_state(user, 2, tier2_claim_state(user))),
        (3, f"Tier 3 · Address (saved: {saved})" if saved and user.tier < 3 else "Tier 3 · Address",
         _tier_state(user, 3, tier3_claim_state(user))),
    )
    lines = []
    for tier, label, state in rows:
        mark, said = _TIER_STATES[state]
        if state == "not_sent" and tier == 3 and saved:
            said = "Address saved, not sent yet"
        lines.append(f"{mark} {label}\n      _{said} · up to {_money(limits[tier])} a day_")
    return "\n".join(lines)


#: How each tier reads on the card: its mark and its status.
_TIER_STATES = {
    "done": ("✅", "Verified"),
    "ready": ("✅", "Verified · tap Upgrade to turn it on"),
    "processing": ("⏳", "Processing"),
    "ongoing": ("⏳", "Verification ongoing"),
    "rejected": ("❌", "Not approved"),
    "not_sent": ("⬜", "Not started"),
}


def _tier_state(user, tier: int, claim: str) -> str:
    """One of _TIER_STATES for a tier's claim state (accounts.views)."""
    if claim == "done":
        return "done"
    if claim == "ready":
        # Confirmed at the bank. Zitch's own limit still applies it only on the
        # customer's tap (17 Nov 2026), so the card says so.
        return "ready"
    if tier == 2 and (claim == "processing" or user.tier2_review == "pending"):
        # Also when the bank has not answered in time: that is not a refusal.
        return "ongoing"
    if claim == "processing":
        return "processing"
    review = user.tier2_review if tier == 2 else user.tier3_review
    if claim == "not_confirmed" and review in ("rejected", "pending"):
        # A refusal, or a check the bank never answered in time.
        return "rejected"
    return "not_sent"


def _kyc_status_lines(user) -> str:
    from accounts.models import rehydrate_verified_identity_flags

    rehydrate_verified_identity_flags(user)
    mark = lambda ok: "✅" if ok else "⬜"  # noqa: E731
    identity_complete = user.bvn_verified or user.nin_verified
    identity = "BVN" if user.bvn_verified else "NIN" if user.nin_verified else "BVN or NIN"
    return "\n".join([
        f"{mark(user.phone_verified)} Phone number",
        f"{mark(identity_complete)} {identity}",
    ])


def _signup_status_lines(ob) -> str:
    """The signup twin of _kyc_status_lines.

    KYC has shown a ✅/⬜ card since it was built. Signup never did: a customer
    who tapped away from the secure form and typed in the chat was told only to
    "fill the form above", with no sense of how much was left or that anything
    they had already confirmed was still held. Same marks and same order as the
    identity card, so the two ladders read as one process.

    Read from the payload rather than the step, because the step says where the
    form is pointing and the payload says what has actually been proved - those
    diverge whenever a page is re-rendered after an error.

    The PIN is always outstanding here: it is the last step, and the row this
    renders from is deleted the moment it is set, so a ✅ would be unreachable.
    """
    p = ob.payload or {}
    mark = lambda ok: "✅" if ok else "⬜"  # noqa: E731
    return "\n".join([
        f"{mark(bool(p.get('first_name') and p.get('last_name')))} Your name",
        # Collected here, not verified - the KYC ladder's OTP proves it later,
        # same as the chat signup path. Marked on presence, like the name above.
        f"{mark(bool(p.get('email')))} Email address",
        f"{mark(bool(p.get('phone_verified_flow')))} Phone number",
        f"{mark(bool(p.get('signup_pin_hash')))} 6-digit PIN",
    ])


def send_signup_resume(ob, lead: str = "") -> bool:
    """A fresh card that opens the signup on the page it has reached. `lead` is a
    line to put above the card's own words.

    Every earlier signup card was sent with flow_action=navigate, so WhatsApp
    renders its FIRST page from the message itself - an old card always reopens
    on the Privacy Notice, whatever step the signup has since reached, and
    answering that page with the current step is a jump the published Flow
    refuses ("Something went wrong", 6 Dec 2026). This card asks the endpoint
    on open (INIT), which answers with the step's own page.
    """
    res = send_flow(
        ob.msisdn, sign_onboarding_token(ob),
        header="Continue sign-up",
        body=(f"{lead}\n\n" if lead else "")
        + ("Pick up where you left off - what you have entered so far is saved."
           if (ob.payload or {}).get("first_name") else "Open the form to create your Zitch account."),
        screen=(ob.payload or {}).get("flow_screen") or PRIVACY_NOTICE, screen_data={},
        cta="Continue sign-up", on_open="data_exchange",
    )
    if not res.get("success"):
        log.warning("wa_signup_resume_send_failed msisdn=%s detail=%r",
                    mask_pii(ob.msisdn), res.get("error_detail", ""))
    return bool(res.get("success"))


_SIGNUP_NOT_REOPENED = ("We couldn't open your sign-up form just now. Send any message in a "
                        "moment to try again, or reply \"cancel\" to start over.")


def _signup_resume_nudge(ob, msisdn: str, what: str) -> None:
    """The reply for a signup past its first page: a fresh card that opens on
    the step reached (see send_signup_resume), never "tap the form above",
    which pointed customers at a card that can only reopen the first page."""
    if send_signup_resume(ob):
        text = (f"📝 Tap *Continue sign-up* above to {what} - you'll pick up where you "
                "left off. Reply \"cancel\" to start over.")
    else:
        text = _SIGNUP_NOT_REOPENED
    return reply(msisdn, _signup_nudge(ob, text))


def _code_at_a_form(val: str, *, form_open: bool = True) -> bool:
    """A PIN or code typed in the chat while a sign-up or sign-in form is open."""
    return bool(carries_code(val, form_open=form_open)
                or re.fullmatch(r"\d{4,8}", re.sub(r"[ -]", "", val.strip())))


def _code_beside_signup(ob, msisdn: str, val: str) -> bool:
    """A PIN, code or BVN typed in the chat while the sign-up form is open: the
    form again on the page they were on, with one short warning on top. True when
    that answered the message.

    The phone number is one of the things the form asks for, so it is not one."""
    from .flows import FLOW_ADDRESS_STATE, FLOW_BVN_STATE

    long_number = re.search(r"(?<!\d)\d(?:[ -]?\d){10}(?!\d)", val)
    eleven = re.sub(r"\D", "", long_number.group(0)) if long_number else ""
    # Every BVN starts with 22; a phone number starts with 0.
    if eleven.startswith("22") or (eleven and ob.step == FLOW_BVN_STATE and eleven[0] != "0"):
        warning = BVN_IN_CHAT
    elif _code_at_a_form(val, form_open=ob.step != FLOW_ADDRESS_STATE):
        warning = (PIN_OR_CODE_IN_CHAT if ob.step in (FLOW_PHONE_CODE_STATE, FLOW_VERIFY_PW_STATE)
                   else PIN_IN_CHAT)
    else:
        return False
    if not _again_with_warning(msisdn, warning, "Continue sign-up",
                               lambda lead: send_signup_resume(ob, lead)):
        reply(msisdn, f"{warning}\n\n{_SIGNUP_NOT_REOPENED}")
    return True


def _signup_nudge(ob, message: str) -> str:
    """A nudge back to the secure screen, with the progress card under it.

    Only on the plain "tap the screen" nudges, not when a code or a PIN was typed
    into the chat (_code_beside_signup): "delete that message" is time-sensitive in
    a way a checklist is not, and must not be buried under five lines of progress.
    Nor while nothing is done yet: four empty boxes tell nobody anything.
    """
    if "✅" not in _signup_status_lines(ob):
        return message
    return f"{message}\n\n*Where you are:*\n{_signup_status_lines(ob)}"


def _ask_bank_name(user, msisdn: str) -> bool:
    """Ask "is this you?" when a name difference is all that stopped the BVN or NIN.

    24 Dec 2026: a customer whose account was open and funded was refused airtime
    with "we need to verify your BVN", with no word that the names differed and no
    reply that would fix it. Returns whether the customer was answered here;
    False leaves the caller to go on, with ``user`` verified if that settled it.
    """
    from wallet.identity import check_bank_name

    check = check_bank_name(user)
    if check.outcome == "verified":
        user.refresh_from_db()
        return False
    if check.outcome == "none":
        return False
    _clear_actions(msisdn)
    label = check.kind.upper()
    if check.outcome == "unavailable":
        reply(msisdn, f"⏳ We couldn't check the name on your {label} with your bank just now. "
                      "Your money is safe. Reply *8* in a few minutes to finish.")
        return True
    PendingAction.objects.create(
        user=user, msisdn=msisdn, action_type="kyc", state=NAME_CHECK_STATE,
        payload={"bank_name": check.name}, expires_at=timezone.now() + NAME_CHECK_TTL)
    names = (f"🪪 *Check your name*\n\nThe name on your {label} is *{check.name}*.\n"
             f"You signed up as *{user.get_full_name()}*.\n\n")
    reply_buttons(
        msisdn,
        names + f"Is this you? If yes, we'll use the name on your {label} and finish your "
                "verification.",
        [("name_yes", "Yes, that's me"), ("name_no", "No, not me")],
        fallback=names + "Is this you? Reply *yes* or *no*.")
    return True


#: Plain answers only: "yes but the spelling is wrong" is not a yes.
_NAME_YES = re.compile(r"name_yes|(?:y|yes|yeah|yep)(?:,? (?:please|i am|correct|(?:that|it|this)(?:'s| is) me))?"
                       r"|(?:that|it|this)(?:'s| is) me|correct")
_NAME_NO = re.compile(r"name_no|(?:(?:n|no|nope),? ?)?(?:(?:that|it|this)(?:'s| is) )?not me|n|no|nope")


def _answer_name_check(pa: PendingAction, user, msisdn: str, text: str) -> None:
    """The answer to "is this you?". Only a yes to the name shown verifies it."""
    from common.http import unverified_error
    from wallet.identity import check_bank_name

    low = text.strip().lower().replace("’", "'").rstrip(".! ")
    if _NAME_NO.fullmatch(low):
        _clear_actions(msisdn)
        return reply(msisdn, "Okay, nothing was changed. This account is in the name on your BVN "
                             "or NIN, so payments stay off until we sort it out. Your money is "
                             "safe. Contact Zitch support at support@zitch.ng.")
    if not _NAME_YES.fullmatch(low):
        # As with the upgrade card: a menu number or a request is not an answer.
        _clear_actions(msisdn)
        return handle_inbound(msisdn, text)
    check = check_bank_name(user, confirmed=str(pa.payload.get("bank_name") or ""))
    _clear_actions(msisdn)
    user.refresh_from_db()
    if check.outcome != "verified":
        # The bank gives another name now, did not answer, or this can no longer
        # be confirmed here. The verification menu says which.
        return _start_kyc(user, msisdn)
    log.info("wa_bank_name_confirmed user=%s kind=%s", user.pk, check.kind)
    left = unverified_error(user)
    return reply(msisdn, f"✅ Thank you, {user.first_name}. Your {check.kind.upper()} is verified "
                         "and your name is updated. "
                         + (left or "You can now send money, buy airtime and pay bills."))


def _start_kyc(user, msisdn: str, *, attempted: set[str] | None = None) -> None:
    outstanding = _kyc_outstanding(user)
    from wallet.identity import accepted_identity_pending
    funding = customer_funding_account(user)
    if funding.get("account_setup_state") in {"partnership_review", "legacy_funding_review"}:
        return reply(msisdn, funding["migration_message"])

    if accepted_identity_pending(user):
        _clear_actions(msisdn)
        return reply(msisdn, "Your bank accepted the verification code. Your identity "
                     "check is still processing. You do not need to submit your BVN "
                     "or the code again. Reply *8* to check your status shortly.")
    if "bvn" in outstanding:
        if _ask_bank_name(user, msisdn):
            return None
        outstanding = _kyc_outstanding(user)
    if not funding.get("account_number"):
        setup = _existing_customer_setup_status(user)
        if setup:
            _clear_actions(msisdn)
            return reply(msisdn, setup[1])
    if not outstanding:
        return _offer_tier_upgrade(user, msisdn)
    # "Let's do the rest now" is a promise, so it must not be made when every
    # outstanding step is one the bank will no longer accept over chat. Send the
    # checklist with the real next step instead of an invitation to a form that
    # cannot be submitted.
    if all(_bank_upgrade_blocks(user, step) for step in outstanding):
        _clear_actions(msisdn)
        reply(msisdn, "🪪 *Verify your identity*\n\n" + _kyc_status_lines(user))
        return _kyc_bank_upgrade_notice(user, msisdn)
    _clear_actions(msisdn)
    pa = PendingAction.objects.create(
        user=user, msisdn=msisdn, action_type="kyc", state="idle",
        payload={"attempted": sorted(attempted or set())},
        expires_at=_flow_deadline("idle"),
    )
    next_steps = "These raise your limits. Let's do the rest now -"
    reply(msisdn, "🪪 *Verify your identity*\n\n" + _kyc_status_lines(user)
          + "\n\n" + next_steps + ' Reply "cancel" to stop anytime.')
    return _kyc_next(pa, user, msisdn)


_UPGRADE_STEPS = {"bvn", "nin"}


def _bank_upgrade_blocks(user, step: str) -> bool:
    """True when this identity cannot be submitted on its own any more.

    Once the bank has created the NUBAN it will not take a second identity by
    itself - only the combined upgrade (BVN + NIN + live selfie in one request)
    gets it in. Asking anyway is what produced the "enter your NIN securely"
    message followed, in the same burst, by "we can't take your NIN": the number
    was collected before anything checked whether it could be used.
    """
    if step not in _UPGRADE_STEPS:
        return False
    wallet = get_or_create_wallet(user)
    if not (user.bvn_verified or user.nin_verified) and _face_step_available():
        # An existing NUBAN bars a second account-creation OTP, not the bank's
        # independent hosted BVN face check. The latter records durable proof
        # only after its authenticated callback succeeds.
        return False
    # The existing-account product does not accept a second identity OTP. Treat
    # the account itself as authoritative, not only a flag written after one
    # failed submission, so a restored/adopted account can never prompt for NIN
    # and then refuse it.
    return bool(wallet.account_number and not (user.bvn_verified and user.nin_verified))


def _offer_tier_upgrade(user, msisdn: str) -> None:
    """After Tier 1, option 8 becomes an upgrade entry point, not a dead end."""
    _clear_actions(msisdn)
    user.refresh_from_db(fields=[
        "tier", "phone_verified", "email_verified", "bvn_verified", "nin_verified",
        "face_verified", "address_verified", "address_verification_pending", "id_document_verified",
    ])
    if user.tier >= 2:
        from wallet.address_verification import refresh_address_verification

        if user.address_verification_pending:
            refresh_address_verification(user)
        user.refresh_from_db(fields=["tier", "address_verified"])
    from wallet.views import refresh_tier2_face

    refresh_tier2_face(user)
    # The approved card: the three tiers with their limits. The phone / email /
    # BVN checklist stays for a customer who still has a Tier 1 check to finish.
    status = "🪪 *Your verification*\n\n" + (
        _tier_ladder_lines(user) if not _kyc_outstanding(user)
        else _kyc_status_lines(user) + "\n\n" + _tier_ladder_lines(user))
    if user.tier >= 3:
        return reply(msisdn, status + "\n\nYou are already on the highest verification tier.")
    if user.tier >= 2:
        from accounts.views import saved_address_parts

        # Tier 3 is the address saved at sign-up. With none saved it is
        # entered in the app; otherwise one tap, answered by where it stands.
        if not saved_address_parts(user.address):
            # 2 Dec 2026: this sent WhatsApp customers to an app they may not
            # have. The Tier 3 address page (the one a refused address uses)
            # takes it here.
            from .verification_web import send_address_page

            send_address_page(user, msisdn, status + "\n\n*Upgrade to Tier 3*\n"
                              "Enter your home address. Your bank verifies it.")
            return None
    pa = PendingAction.objects.create(
        user=user, msisdn=msisdn, action_type="kyc", state=KYC_UPGRADE_STATE,
        payload={}, expires_at=_flow_deadline("idle"),
    )
    _touch(pa, state=KYC_UPGRADE_STATE, payload=pa.payload)
    if user.tier < 2:
        from .verification_web import tier2_ongoing

        return reply_buttons(
            msisdn,
            status + "\n\n" + (TIER2_ONGOING_LINE if tier2_ongoing(user) else
                               "*Upgrade to Tier 2*\nEnter your BVN and NIN and take a quick "
                               "selfie. Your bank checks them together."),
            [("tier2", "Upgrade to Tier 2"), ("later", "Later")],
        )
    from accounts.views import saved_address_parts, tier3_claim_state

    _house, _street, lga, state = saved_address_parts(user.address)
    state3 = tier3_claim_state(user)
    # Only the area is shown here: the full address stays out of the chat.
    lead = ("Your bank has verified your address. Tap below to turn on Tier 3."
            if state3 == "ready" else
            f"We'll verify the home address you gave at sign-up (in {lga}, {state}). "
            "There's nothing to fill in.")
    return reply_buttons(
        msisdn,
        status + "\n\n*Upgrade to Tier 3*\n" + lead,
        [("tier3", "Upgrade to Tier 3"), ("later", "Later")],
    )


# The three answers to "Upgrade to Tier 3" (17 Nov 2026). No bank is named.
TIER3_PROCESSING_TEXT = "⏳ *Tier 3 is pending.*"
TIER3_REJECTED_TEXT = ("❌ *Tier 3 was not approved.*\n\n"
                       "Your address could not be verified. Tap *Enter address* to enter it again.")
#: Upgrade to Tier 2, more than a day after the check was sent. The button is
#: shown only here, to a customer who asked. WhatsApp keeps old buttons live, so
#: each tap goes through ``_tier2_from_chat`` again.
TIER2_LONGER_TEXT = ("⏳ *Tier 2 verification is ongoing.*\n\n"
                     "There's nothing you need to do. If you prefer, you can send your details again.")
TIER2_AGAIN = "tier2 again"


def _address_again(user, msisdn: str) -> None:
    """A refused address: the Tier 3 page, where it is entered again."""
    from .verification_web import send_address_page

    send_address_page(user, msisdn, TIER3_REJECTED_TEXT)


def _tier3_done_text() -> str:
    from accounts.models import User

    return ("✅ *Tier 3 verification complete.*\n\n"
            "Your address is verified. Your daily limit has been increased to "
            f"*{_money(User.DAILY_TRANSFER_LIMITS[3])}*.")


#: A Tier 3 refusal this recent is not retried with the same address.
TIER3_RETRY_AFTER = timedelta(minutes=10)


def _tier3_refused_just_now(user) -> bool:
    at = user.tier3_review_at
    return bool(user.tier3_review == "rejected" and at
                and timezone.now() - at < TIER3_RETRY_AFTER)


def _send_tier3_from_chat(user, msisdn: str) -> None:
    """Send the sign-up address as the Tier 3 request, the same way the app does,
    or apply Tier 3 when the bank already verified it (the tap is the trigger)."""
    from accounts.views import (apply_confirmed_tier, saved_address_parts, send_tier3_address,
                                tier3_claim_state)
    from wallet.address_verification import refresh_address_verification
    from wallet.wema_callbacks import TIER3_BANK_OK

    _clear_actions(msisdn)
    # The bank's tier can change between opening the menu and tapping the button.
    # Refresh a bank-confirmed address before deciding the upgrade is still pending.
    if user.address_verification_pending and user.tier3_review == TIER3_BANK_OK:
        refresh_address_verification(user)
    state3 = tier3_claim_state(user)
    if state3 == "ready" and user.tier >= 2:
        # Already verified: this tap is what moves the account up.
        if apply_confirmed_tier(user, 3) >= 3:
            return reply(msisdn, _tier3_done_text())
    if state3 == "done":
        return reply(msisdn, "✅ You are already on Tier 3.")
    if state3 == "processing":
        return reply(msisdn, TIER3_PROCESSING_TEXT)
    parts = saved_address_parts(user.address)
    if state3 == "not_confirmed" and (not parts or _tier3_refused_just_now(user)):
        # The bank turned this address down moments ago: sending the same one
        # again would only be refused again, so it is corrected on the page.
        return _address_again(user, msisdn)
    # Not sent yet (normally it goes with Tier 2), or an earlier check that was
    # refused or never answered (20 Dec 2026: this asked for the address again,
    # though the customer gave it at sign-up): send the saved address now.
    if not parts:
        from .verification_web import send_address_page

        send_address_page(user, msisdn, "*Upgrade to Tier 3*\n"
                          "Enter your home address. Your bank verifies it.")
        return None
    house, street, lga, state = parts
    sent, state3, _address = send_tier3_address(user, house, street, state, lga)
    if state3 == "processing":
        return reply(msisdn, TIER3_PROCESSING_TEXT)
    if state3 == "done":
        return reply(msisdn, "✅ You are already on Tier 3.")
    if state3 == "ready" and apply_confirmed_tier(user, 3) >= 3:
        return reply(msisdn, _tier3_done_text())
    if state3 == "not_confirmed":
        return _address_again(user, msisdn)
    return reply(msisdn, "We couldn't send your address right now. Please try again later. "
                 "Your verification so far is saved.")


def _tier2_from_chat(user, msisdn: str, *, again: bool = False) -> None:
    """Upgrade to Tier 2 in the chat: apply a check the bank already confirmed
    (sign-up sent it), say one it has not answered is ongoing, and only
    otherwise open the face check link. ``again`` is a tap on Send again, which
    opens it for a check sent more than a day ago."""
    from accounts.views import apply_confirmed_tier, tier2_claim_state
    from wallet.views import ask_tier2_again, refresh_tier2_face

    from .verification_web import tier2_ongoing

    # The sign-up link already sent Tier 2. Ask the bank for its answer before
    # deciding, so a check it confirmed since the card was shown applies here
    # with "You're now Tier 2" and never opens the face check link again.
    before = user.tier
    refresh_tier2_face(user)
    user.refresh_from_db()
    ask_tier2_again(user)
    state = tier2_claim_state(user)
    if state == "ready" or (state == "done" and before < 2):
        _clear_actions(msisdn)
        if apply_confirmed_tier(user, 2) >= 2:
            from accounts.models import User

            return reply(msisdn, "✅ *You're now Tier 2.*\n\nYour bank confirmed your NIN and face check. "
                         f"Up to {_money(User.shown_daily_transfer_limit(2))} a day.")
        return _start_kyc(user, msisdn)
    if state == "processing":
        _clear_actions(msisdn)
        return reply(msisdn, TIER2_ONGOING_TEXT)
    _clear_actions(msisdn)
    if tier2_ongoing(user) and not again:
        return reply_buttons(msisdn, TIER2_LONGER_TEXT, [(TIER2_AGAIN, "Send again")])
    return _send_web_verification(user, msisdn, 2)


def _kyc_bank_upgrade_notice(user, msisdn: str) -> None:
    """Keep verified checks and show the account upgrade requirements."""
    if get_or_create_wallet(user).account_number and not (user.bvn_verified or user.nin_verified):
        _clear_actions(msisdn)
        return reply(msisdn, "Your funding account is open, but identity verification "
                     "is not confirmed. The secure bank face check is temporarily "
                     "unavailable. Your funds are safe; contact Zitch support to "
                     "complete Tier 1. Please do not submit another account request.")
    return _offer_tier_upgrade(user, msisdn)


def _send_web_verification(user, msisdn: str, tier: int) -> None:
    from .verification_web import face_link, start_verification
    from django.core.exceptions import ImproperlyConfigured

    if tier == 2:
        from wallet.views import TIER2_FACE_UNAVAILABLE, tier2_face_available

        if not tier2_face_available():
            return reply(msisdn, TIER2_FACE_UNAVAILABLE)
    if tier == 2 and not Wallet.objects.filter(user_id=user.pk).exclude(account_number="").exists():
        # Start that here. "Reply 6" sent the customer round in a circle: 6, a
        # question that ran out, 8, Upgrade to Tier 2, "reply 6" (22 Dec 2026).
        reply(msisdn, "Tier 2 upgrades your Zitch account, and your account number "
              "isn't ready yet. Let's finish that first.")
        return _start_add_account(user, msisdn)
    # The WhatsApp worker issues the PIN-gated link. The API that serves it
    # re-checks the link and the bank's availability before using the camera.
    if tier == 3:
        from wallet.address_verification import tier3_address_capability

        user.refresh_from_db(fields=["address_verified", "address_verification_pending", "tier"])
        if user.address_verified or user.address_verification_pending:
            return _offer_tier_upgrade(user, msisdn)
        capability = tier3_address_capability()
        if capability["tier3_address_available"] is False:
            _clear_actions(msisdn)
            return reply(msisdn, capability["tier3_address_unavailable_reason"])
    try:
        # Tier 2 opens the camera page directly: no PIN, no BVN re-entry.
        url = face_link(user, msisdn) if tier == 2 else start_verification(user, msisdn, tier)
    except (ValueError, ImproperlyConfigured) as exc:
        # Two unrelated causes land here and the customer sees one message for
        # both: an account the Partnership will not serve (start_verification's
        # partnership_new_business_allowed check) and a misconfigured public
        # origin (_public_origin). One is per-customer and expected; the other is
        # a deployment fault affecting everyone, and "try again shortly" is wrong
        # for both. Without the cause, telling them apart needs log forensics
        # against provider state. Every reason raised below this call is a fixed
        # developer string: no identity, account number, phone or credential
        # reaches the log through it.
        log.warning("WhatsApp verification link unavailable tier=%s cause=%s reason=%s",
                    tier, type(exc).__name__, str(exc)[:120])
        return reply(msisdn, "The secure verification page could not open. Please try again shortly.")
    # The result is sent here automatically once the check finishes
    # (verification_web.notify_face_results), so the customer is not told to
    # come back and ask for it.
    body = (("📸 *Tier 2 · Live face check*\n\n"
             "Tap *Verify face*, enter your BVN and NIN and allow camera access. Then look "
             "straight and slowly turn your head to one side when asked. Good light helps. "
             "We'll message you here with the result. The link expires in 15 minutes.")
            if tier == 2 else
            ("Verify your address securely. Confirm your Zitch PIN on the page, then "
             "enter your residential address and provide proof if requested. "
             "No app installation is needed. The link expires in 15 minutes."))
    sent = send_cta_url(msisdn, body, url, cta="Verify face" if tier == 2 else "Verify address",
                        footer="Return to WhatsApp when finished")
    if not sent.get("success"):
        reply(msisdn, body + "\n\n" + url)


def _kyc_next(pa: PendingAction, user, msisdn: str) -> None:
    """Move to the next outstanding step, or finish.

    Steps already attempted in this session are skipped. An identity queued for
    review is still "outstanding" (it is not verified), so without this the flow
    would ask for the same number forever."""
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return reply(msisdn, RETIRED_SETUP_MESSAGE)
    attempted = set(pa.payload.get("attempted") or []) & set(_KYC_STEPS)
    # Drop obsolete step names from older sessions. NIN is a Tier-2 step.
    if set(pa.payload.get("attempted") or []) != attempted:
        pa.payload["attempted"] = sorted(attempted)
        _touch(pa, payload=pa.payload)
    outstanding = [s for s in _kyc_outstanding(user) if s not in attempted]
    if not outstanding:
        return _kyc_finish(pa, user, msisdn)
    step = outstanding[0]
    pa.payload["attempted"] = sorted(attempted | {step})
    # Check BEFORE the prompt goes out, not after the number comes back.
    if _bank_upgrade_blocks(user, step):
        return _kyc_bank_upgrade_notice(user, msisdn)
    if step == "phone":
        return _kyc_send_phone_code(pa, user, msisdn)
    if step == "email":
        return _kyc_send_email_code(pa, user, msisdn)
    if step == "face":
        return _kyc_start_face_step(pa, user, msisdn)
    if step == "bvn" and (_face_step_available()
                          or (flows_live() and wallet_views._wema_funding_enabled())):
        return _offer_bvn_verification_method(pa, msisdn)
    if _send_identity_flow(pa, step):
        return None
    if flows_live():
        # The secure screen EXISTS on this deploy and the dispatch failed -
        # tonight's production run proved what the chat fallback costs here: a
        # BVN and a NIN sitting in the thread in clear, exactly what the Flow
        # was built to prevent. When the deploy has Flows, identity is
        # Flow-or-nothing; the send failure is in the logs
        # (wa_identity_flow_send_failed and the provider rejection beside it).
        _clear_actions(msisdn)
        return reply(msisdn, "⚠️ The secure entry screen didn't go through, so I won't ask for "
                             "your ID number here in the chat. Reply *8* to try again in a "
                             "moment. You can complete verification here on WhatsApp.")
    which = step.upper()
    _touch(pa, state=step, payload=pa.payload)
    # Fallback only for deploys with NO Flows configured (dev/preview). We store
    # a hash, but the customer's own copy of what they typed stays in their
    # history, so the one thing that can still remove it is named explicitly.
    return reply(msisdn, f"Enter your 11-digit *{which}*. We store it only as a secure hash.\n\n"
                         "_Delete your message afterwards (press and hold -> Delete -> "
                         "Delete for everyone) - WhatsApp only lets the sender do this._")


def _kyc_finish(pa: PendingAction, user, msisdn: str) -> None:
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return reply(msisdn, RETIRED_SETUP_MESSAGE)
    _clear_actions(msisdn)
    user.recompute_tier()
    user.save(update_fields=["tier"])
    pending = pa.payload.get("pending_review")
    tail = ""
    if pending:
        tail = (f"\n\n⏳ Your {pending.upper()} is with our team for review - we'll message you "
                "when it's approved.")
    # A completed identity ladder mints the personal account number, because
    # that is what the customer verified FOR. Instant in simulation (mock
    # NUBAN); in live mode the bank requires its own SMS round, so the ladder
    # points at it rather than silently launching another flow.
    if user.bvn_verified or user.nin_verified:
        wallet = get_or_create_wallet(user)
        if not wallet.account_number:
            if _chat_simulation_allowed():
                from accounts.views import _simulate_provision_account

                acct = _simulate_provision_account(user)
                if acct:
                    tail += (f"\n\n🏦 Your personal Zitch account number is ready: "
                             f"*{acct}*\nFund your wallet by bank transfer to it any time.")
            elif wallet_views._wema_funding_enabled():
                tail += ("\n\n🏦 One last step: reply *6* to open your personal Zitch "
                         "account number - the bank sends its own SMS code to finish.")
    reply(msisdn, "🎉 *Thanks!* Here's where you stand:\n\n" + _kyc_status_lines(user) + tail)


def _kyc_send_phone_code(pa: PendingAction, user, msisdn: str) -> None:
    """SMS round-trip. Possession of this WhatsApp chat is NOT possession of the
    SIM - a messenger session outlives a SIM swap - so the code goes to the
    number itself and must come back here.

    The rail is checked BEFORE sending, not after: send_sms returns a
    silent-success dict when it has no key, so trusting its `success` would
    announce a code that never left the building and leave the customer staring
    at a phone that will never buzz."""
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return reply(msisdn, RETIRED_SETUP_MESSAGE)
    if not sms_live() and not _kyc_test_code(user):
        _clear_actions(msisdn)
        log.warning("wa_kyc_sms_not_configured - TERMII_API_KEY is unset")
        return reply(msisdn, "⚠️ We can't send SMS codes at the moment, so phone verification "
                             "is unavailable. Please contact support - this is on our side, not yours.")
    code = _kyc_test_code(user) or f"{secrets.randbelow(10**6):06d}"
    sent = (send_sms(user.phone or "", f"Zitch: {code} is your verification code. It expires in 10 minutes.")
            if _phone_code_allowed(user.phone or "") else {})
    if not sent.get("success"):
        _clear_actions(msisdn)
        return reply(msisdn, "⚠️ We couldn't send the SMS just now. Please try again shortly.")
    pa.payload["code_hash"] = hash_chat_code(code)
    pa.payload["code_exp"] = (timezone.now() + timedelta(minutes=10)).isoformat()
    pa.payload["code_attempts"] = 0
    _touch(pa, state="phone", payload=pa.payload)
    masked = f"•••••{(user.phone or '')[-4:]}"
    reply(msisdn, f"📲 We sent a 6-digit code by SMS to {masked}. Enter it here. (Reply *resend* for a new one.)")


def _kyc_email_rail_error(user) -> str:
    """Why email verification can't run right now, or "" if it can."""
    if email_live() or _kyc_test_code(user):
        return ""
    log.warning("wa_kyc_email_not_configured - RESEND_API_KEY is unset")
    return ("⚠️ We can't send emails at the moment, so email verification is unavailable. "
            "Please contact support - this is on our side, not yours.")


def _email_challenge_target(user) -> str:
    """Keyed binding between an email challenge and the inbox it reached.

    An email code proves control of one address, not of whichever address happens
    to be on the account when the code is later entered.  Keep only a keyed digest
    in the action payload so the binding does not add another plaintext copy of the
    customer's email to the flow state.
    """
    email = str(user.email or "").strip().lower()
    return salted_hmac(
        "whatsapp.kyc.email-target.v1",
        f"{user.pk}:{email}",
        algorithm="sha256",
    ).hexdigest()


def _masked_email(email: str) -> str:
    """A useful destination hint without copying the full address into state."""
    local, sep, domain = str(email or "").strip().partition("@")
    if not sep:
        return "your email address"
    shown = local[:1] + ("•••" if len(local) > 1 else "")
    return f"{shown}@{domain}"


#: Codes one customer can have mailed in an hour. The code goes to an address
#: that is not proven theirs yet, so an unlimited "resend" is a way to post a
#: stranger's inbox full of Zitch mail. Three covers a typo and a slow inbox.
EMAIL_CODES_PER_HOUR = 3
EMAIL_CODES_EXHAUSTED = ("📧 We've already sent you several email codes. Please check your inbox, "
                         "including spam, and try again in an hour.")
EMAIL_CONFIRMED_LOCKED = ("Your email address is confirmed, so it can't be changed here. "
                          "Contact Zitch support to change it.")


def _email_code_allowed(user) -> bool:
    """Count this request against the hour's budget, and say whether to send."""
    return count_in_window(f"wa:email-code:{user.pk}", 3600) <= EMAIL_CODES_PER_HOUR


def _kyc_mail_code(pa: PendingAction, user) -> bool:
    """Mint, send and arm a fresh email code. False if the provider refused it.

    Checking the key is not enough: a key can be present and still be refused
    for this sender (typically FROM_EMAIL on an unverified domain), which used
    to print "We sent a 6-digit code" over mail that never left the building.
    """
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return False
    target = _email_challenge_target(user)
    code = _kyc_test_code(user) or f"{secrets.randbelow(10**6):06d}"
    # Same branded template the app's OTP emails use - one design, so a customer
    # never has to judge whether a bare-text code email is really from us.
    from accounts.views import _branded_email

    sent = send_email(user.email, "Confirm your email for Zitch",
                      f"Your Zitch email confirmation code is {code}",
                      html=_branded_email(
                          "Confirm your email",
                          "Enter this code on the secure WhatsApp screen to confirm "
                          "your email address.",
                          code=code,
                          note="This code expires in 10 minutes. If you didn't request "
                               "it, you can ignore this email - nothing changes without "
                               "the code."))
    if not sent.get('success'):
        return False
    challenge = {"code_hash": hash_chat_code(code),
                 "code_exp": (timezone.now() + timedelta(minutes=10)).isoformat(),
                 "code_attempts": 0, "code_target": target,
                 "code_target_label": _masked_email(user.email)}
    pa.payload.update(challenge)
    return True


def _kyc_send_email_code(pa: PendingAction, user, msisdn: str) -> None:
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return reply(msisdn, RETIRED_SETUP_MESSAGE)
    if not user.email:
        if _send_email_flow(pa, "address"):
            return reply(msisdn, "📧 Tap the secure form above to enter your *email address* - "
                                 "it stays private and never appears in this chat.")
        _touch(pa, state="email_address", payload=pa.payload)
        return reply(msisdn, "What's your *email address*?")
    rail_error = _kyc_email_rail_error(user)
    if rail_error:
        _clear_actions(msisdn)
        return reply(msisdn, rail_error)
    if not _email_code_allowed(user):
        _clear_actions(msisdn)
        return reply(msisdn, EMAIL_CODES_EXHAUSTED)
    if not _kyc_mail_code(pa, user):
        _clear_actions(msisdn)
        return reply(msisdn, "⚠️ We couldn't send the email just now. Please try again shortly.")
    # The code is a bearer credential for ten minutes: it belongs in the Flow,
    # not in a thread the customer keeps forever.
    if _send_email_flow(pa, "code"):
        return reply(msisdn, f"📧 We sent a 6-digit code to *{user.email}*. Enter it on the secure "
                             "form above. (Reply *resend* for a new one.)")
    if flows_live():
        # Same policy as the identity numbers: on a deploy with Flows, a failed
        # dispatch must not demote the code to a chat message.
        _clear_actions(msisdn)
        return reply(msisdn, "⚠️ The secure entry screen didn't go through, so I won't ask for "
                             "the code here in the chat. Reply *8* to try again in a moment.")
    _touch(pa, state="email", payload=pa.payload)
    reply(msisdn, f"📧 We sent a 6-digit code to *{user.email}*. Enter it here. "
                  "(Reply *resend* for a new one.)")


def start_email_check(user, msisdn: str) -> None:
    """Confirm the address on the account, on its own.

    Asked for by the customer ("confirm my email", or the button under their
    account details), never pushed: sign-up does not wait for it and no payment
    is held up by it. `email_only` marks the session so that proving one inbox
    does not hand the customer on to the identity ladder they did not ask for.
    """
    if user.email_verified:
        _clear_actions(msisdn)
        return reply(msisdn, f"✅ Your email address *{user.email}* is already confirmed.")
    rail_error = _kyc_email_rail_error(user)
    if rail_error:
        return reply(msisdn, rail_error)
    _clear_actions(msisdn)
    pa = PendingAction.objects.create(
        user=user, msisdn=msisdn, action_type="kyc", state="idle",
        payload={"email_only": True}, expires_at=_flow_deadline("idle"),
    )
    return _kyc_send_email_code(pa, user, msisdn)


# --------------------------------------------------------------------------- #
# email, submitted through the encrypted Flow. Each returns (status, message)
# where status is "ok" (accepted), "retry" (show the message, ask again) or
# "stop" (the attempt is over; the message is the terminal screen).
# --------------------------------------------------------------------------- #
def kyc_flow_email_address(pa: PendingAction, email: str) -> tuple[str, str]:
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return "stop", RETIRED_SETUP_MESSAGE
    user = pa.user
    email = (email or "").strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return "retry", "That doesn't look like an email address - enter it like name@example.com."
    if User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
        return "retry", "That email is already on another Zitch account - enter a different one."
    rail_error = _kyc_email_rail_error(user)
    if rail_error:
        _clear_actions(pa.msisdn)
        reply(pa.msisdn, rail_error)
        return "stop", "Email verification is unavailable right now - see the chat."
    with db_transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        current = (user.email or "").strip().lower()
        if current != email:
            if user.email_verified:
                # Fixed once proven, exactly as in the app: receipts, alerts and
                # account recovery all read it, and the inbox that proved it is
                # the only one that can hand it over.
                return "retry", EMAIL_CONFIRMED_LOCKED
            # Unproven, so it is still only what somebody typed: a customer who
            # mistyped it at sign-up can correct it here rather than be sent to
            # support for a value that grants nothing until a code arrives in it.
            user.email = email
            user.email_verified = False
            user.save(update_fields=["email", "email_verified"])
    if not _email_code_allowed(user):
        _clear_actions(pa.msisdn)
        reply(pa.msisdn, EMAIL_CODES_EXHAUSTED)
        return "stop", "Too many email codes - see the chat."
    if not _kyc_mail_code(pa, user):
        _clear_actions(pa.msisdn)
        reply(pa.msisdn, "⚠️ We couldn't send the email just now. Please try again shortly.")
        return "stop", "We couldn't send that email - see the chat."
    # Same open Flow, second half: arm the code step so the next submit lands
    # here, and record that the code page arrives IN-SESSION (IDENTITY_CHAIN) -
    # the render must not fall back to the CODE_SCREEN root, which the routing
    # model does not permit as a navigation from EMAIL_SCREEN.
    pa.payload["id_step"] = "code"
    pa.payload["flow_screen"] = IDENTITY_CHAIN
    _touch(pa, state=FLOW_ID_STATE, payload=pa.payload)
    reply(pa.msisdn, f"📧 We sent a 6-digit code to *{email}*. Enter it on the secure form.")
    return "ok", ""


def kyc_flow_email_code(pa: PendingAction, code: str) -> tuple[str, str]:
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return "stop", RETIRED_SETUP_MESSAGE
    msisdn = pa.msisdn
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if not re.fullmatch(r"\d{6}", code):
        return "retry", "That should be exactly 6 digits."

    # Flow exchanges can overlap (a double tap, a retry from Meta, or the same
    # card open on two devices).  Consume the attempt and apply the verified flag
    # under one user -> action lock, so stale in-memory payloads cannot lose an
    # attempt and one code cannot prove a different address.
    with db_transaction.atomic():
        user = User.objects.select_for_update().get(pk=pa.user_id)
        locked = PendingAction.objects.select_for_update().filter(
            pk=pa.pk, user_id=user.pk, action_type="kyc"
        ).first()
        if locked is None or locked.expired or is_retired_setup(locked):
            return "stop", "This verification has ended. Reply 8 in the chat to start again."
        target = str(locked.payload.get("code_target") or "")
        if (not target
                or not secrets.compare_digest(target, _email_challenge_target(user))):
            for key in ("code_hash", "code_exp", "code_attempts", "code_target",
                        "code_target_label"):
                locked.payload.pop(key, None)
            locked.save(update_fields=["payload"])
            changed = True
            verdict = "changed"
        elif not locked.payload.get("code_hash"):
            # A concurrent exchange already consumed this bearer credential.
            changed = False
            verdict = "used"
        else:
            changed = False
            verdict = _kyc_code_check(locked, code)
            locked.save(update_fields=["payload"])
            if verdict == "ok":
                user.email_verified = True
                user.save(update_fields=["email_verified"])

    # Keep callers that render a retry from the object they already hold in sync
    # with the row-locked attempt count.
    pa.payload = locked.payload
    if changed:
        _clear_actions(msisdn)
        reply(msisdn, "Your email address changed after this code was sent, so the code was cancelled. "
                     "Reply *8* to verify the current address.")
        return "stop", "Your email address changed. Reply 8 in the chat to verify the current address."
    if verdict == "used":
        return "stop", "That code has already been used. Return to the chat for your current status."
    if verdict == "expired":
        return "stop", "That code has expired. Reply 8 in the chat to start again."
    if verdict == "locked":
        _clear_actions(msisdn)
        reply(msisdn, "Too many incorrect codes. Reply *8* to start verification again.")
        return "stop", "Too many incorrect codes - see the chat."
    if verdict != "ok":
        left = 3 - int(pa.payload.get("code_attempts", 0))
        return "retry", f"That code isn't right. {left} attempt(s) left."
    reply(msisdn, "✅ Email address verified.")
    if locked.payload.get("email_only"):
        # Asked for on its own, so it ends on its own: no identity checklist the
        # customer never opened, and nothing left armed behind them.
        _clear_actions(msisdn)
        return "ok", ""
    _kyc_next(locked, user, msisdn)
    return "ok", ""


def _kyc_code_check(pa: PendingAction, val: str) -> str:
    """The verdict on a submitted code: "ok", "expired", "wrong" or "locked".

    Says nothing and clears nothing - the chat and the Flow each phrase it in
    their own voice, off ONE implementation of single-use, expiry and the
    attempt cap, so the two entry points cannot drift on what counts as valid.
    """
    exp = pa.payload.get("code_exp") or ""
    try:
        expired = bool(exp) and timezone.now() >= timezone.datetime.fromisoformat(exp)
    except (TypeError, ValueError):
        expired = True   # unreadable expiry is treated as expired, never as valid
    if expired:
        return "expired"
    attempts = int(pa.payload.get("code_attempts", 0)) + 1
    if check_password(val, pa.payload.get("code_hash", "")):
        # Burn it so the same code cannot be replayed.
        pa.payload["code_hash"] = ""
        return "ok"
    pa.payload["code_attempts"] = attempts
    return "locked" if attempts >= 3 else "wrong"


def _kyc_code_ok(pa: PendingAction, msisdn: str, val: str) -> bool | None:
    """True on a correct code, False to keep waiting, None if the flow was ended.
    Single-use and attempt-capped, like every other code in the channel."""
    verdict = _kyc_code_check(pa, val)
    if verdict == "ok":
        return True
    if verdict == "expired":
        reply(msisdn, "That code has expired. Reply *resend* for a new one.")
        return False
    if verdict == "locked":
        _clear_actions(msisdn)
        reply(msisdn, "Too many incorrect codes. Reply *8* to start verification again.")
        return None
    left = 3 - int(pa.payload.get("code_attempts", 0))
    _touch(pa, payload=pa.payload)
    reply(msisdn, f"That code isn't right. {left} attempt(s) left, or reply *resend*.")
    return False


#: A greeting with a word or two around it: "hello there", "good morning Zitch".
_GREETING_RE = re.compile(
    r"(?:hi+|hello+|hey+|hiya|good\s+(?:morning|afternoon|evening|day))"
    r"(?:\s+(?:there|zitch|team|guys|sir|ma))?\s*[!.,]*")


def _upgrade_tap(user, msisdn: str, low: str) -> None:
    """"Upgrade to Tier 2/3" - the same answer as on the live verification card."""
    if low in ("tier2", TIER2_AGAIN):
        if not user.tier1_identity_verified or user.tier >= 2:
            return _start_kyc(user, msisdn)
        return _tier2_from_chat(user, msisdn, again=low == TIER2_AGAIN)
    if user.tier < 2:
        return reply(msisdn, "Tier 3 starts after Tier 2. Reply *tier2* to review your identity and live face checks.")
    if user.tier >= 3:
        return _start_kyc(user, msisdn)
    return _send_tier3_from_chat(user, msisdn)


def _advance_kyc(pa: PendingAction, user, msisdn: str, text: str) -> None:
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return reply(msisdn, RETIRED_SETUP_MESSAGE)
    val = text.strip()
    low = val.lower()
    state = pa.state

    if state == NAME_CHECK_STATE:
        return _answer_name_check(pa, user, msisdn, text)

    if state == KYC_UPGRADE_STATE:
        if low in ("later", "cancel", "no"):
            _clear_actions(msisdn)
            return reply(msisdn, "No problem. Reply *8* whenever you want to continue upgrading.")
        if low == TIER2_AGAIN:
            return _upgrade_tap(user, msisdn, low)
        if low in ("tier2", "2", "upgrade", "upgrade to tier 2", "tier2_app", "nin_face"):
            if not user.tier1_identity_verified:
                return _start_kyc(user, msisdn)
            return _tier2_from_chat(user, msisdn)
        if low in ("tier3", "3", "upgrade to tier 3", "send for tier 3"):
            if user.tier < 2:
                return reply(msisdn, "Tier 3 starts after Tier 2. Reply *tier2* to review your identity and live face checks.")
            return _send_tier3_from_chat(user, msisdn)
        # 2 Dec 2026: a customer replied 8 (Verify my identity), then 7 (My account
        # details) to see their new account number, and was asked "Choose the
        # upgrade you want" again: this card held every reply. It is an optional
        # offer with nothing entered yet, so anything else leaves it and is read as
        # a new message - a menu number, a request, anything.
        _clear_actions(msisdn)
        return handle_inbound(msisdn, text)

    if state == BVN_METHOD_STATE:
        if user.bvn_verified or user.nin_verified:
            return _start_kyc(user, msisdn)
        if low in ("use_nin", "use_bvn"):
            return _offer_bvn_verification_method(pa, msisdn, low.removeprefix("use_"))
        kind = "nin" if pa.payload.get("id_kind") == "nin" else "bvn"
        if low in (f"{kind}_sms", "sms", "sms otp", "1"):
            if get_or_create_wallet(user).account_number and not (user.bvn_verified or user.nin_verified):
                return _offer_bvn_verification_method(pa, msisdn, kind)
            pa.payload["id_method"] = "sms_otp"
            pa.payload.pop("id_purpose", None)
            if _send_identity_flow(pa, kind, fallback_state=kind):
                return None
            _touch(pa, state=BVN_METHOD_STATE, payload=pa.payload)
            return reply(msisdn, "The secure identity form could not open. Please try again shortly.")
        if low in (f"{kind}_face", "face", "face verification", "2"):
            if wema_provider.face_verify_paused():
                if get_or_create_wallet(user).account_number:
                    # No SMS code either once the account is open.
                    _clear_actions(msisdn)
                    return reply(msisdn, f"⚠️ {wema_provider.FACE_PAUSED_TEXT} Please try again later. "
                                         "Your account still works as normal.")
                reply(msisdn, f"⚠️ {wema_provider.FACE_PAUSED_TEXT} Please use the SMS code instead.")
                return _offer_bvn_verification_method(pa, msisdn, kind)
            if not _face_step_available():
                return _offer_bvn_verification_method(pa, msisdn, kind)
            pa.payload["id_method"] = "wema_face"
            pa.payload["id_purpose"] = "face"
            if _send_identity_flow(pa, kind, fallback_state=FACE_ID_STATE):
                return None
            pa.payload.pop("id_purpose", None)
            _touch(pa, state=BVN_METHOD_STATE, payload=pa.payload)
            return reply(msisdn, "The secure identity form could not open. Please try again shortly.")
        return _offer_bvn_verification_method(pa, msisdn, kind)

    if state == "phone":
        if low == "resend":
            return _kyc_send_phone_code(pa, user, msisdn)
        if not re.fullmatch(r"\d{6}", val):
            return reply(msisdn, "Enter the 6-digit code from the SMS, or reply *resend*.")
        ok = _kyc_code_ok(pa, msisdn, val)
        if ok is not True:
            return
        user.phone_verified = True
        user.save(update_fields=["phone_verified"])
        reply(msisdn, "✅ Phone number verified.")
        return _kyc_next(pa, user, msisdn)

    if state == "email_address":
        email = low
        if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            return reply(msisdn, "That doesn't look like an email address. Enter it like *name@example.com*.")
        if User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
            return reply(msisdn, "That email is already on another Zitch account. Enter a different one.")
        with db_transaction.atomic():
            user = User.objects.select_for_update().get(pk=user.pk)
            current = (user.email or "").strip().lower()
            if current != email:
                if user.email_verified:
                    return reply(msisdn, EMAIL_CONFIRMED_LOCKED)
                user.email = email
                user.email_verified = False
                user.save(update_fields=["email", "email_verified"])
        return _kyc_send_email_code(pa, user, msisdn)

    if state == "email":
        if low == "resend":
            return _kyc_send_email_code(pa, user, msisdn)
        if low == "change":
            if user.email_verified:
                return reply(msisdn, EMAIL_CONFIRMED_LOCKED)
            if _send_email_flow(pa, "address"):
                return reply(msisdn, "📧 Tap the secure form above to enter the *email address* you "
                                     "want to use.")
            _touch(pa, state="email_address", payload=pa.payload)
            return reply(msisdn, "What's the *email address* you want to use?")
        if not re.fullmatch(r"\d{6}", val):
            return reply(msisdn, "Enter the 6-digit code from the email, or reply *resend*.")
        status, message = kyc_flow_email_code(pa, val)
        if status == "retry":
            return reply(msisdn, message + " Reply *resend* for a new code.")
        return None

    if state in ("bvn", "nin"):
        if user.bvn_verified or user.nin_verified:
            return _kyc_bank_upgrade_notice(user, msisdn)
        if _bank_upgrade_blocks(user, state):
            return _kyc_bank_upgrade_notice(user, msisdn)
        digits = "".join(ch for ch in val if ch.isdigit())
        if len(digits) != 11:
            return reply(msisdn, f"That should be exactly 11 digits. Enter your {state.upper()} again, "
                                 'or reply "cancel".')
        return _kyc_submit_identity(pa, user, msisdn, state, digits)

    if state == FACE_ID_STATE:
        # The face step asks for the identity in the Flow, but a customer can always
        # type it into the thread instead - and this state had no branch, so they
        # were told "Got it" and then dumped at the main menu with their BVN sitting
        # in the chat and no face check ever started.
        #
        # The number is already in their history by the time we get here, so refusing
        # it now would cost them the step and save nothing. Take it, name the one
        # thing that still removes it, and carry on.
        digits = "".join(ch for ch in val if ch.isdigit())
        if len(digits) != 11:
            kind = str(pa.payload.get("id_kind", "bvn")).upper()
            return reply(msisdn, f"That should be exactly 11 digits. Enter your {kind} again, "
                                 'or reply "cancel".')
        reply(msisdn, "🔐 Got it." + _DELETE_TIP)
        return _kyc_send_face_link(pa, user, msisdn,
                                   str(pa.payload.get("id_kind", "bvn")).lower(), digits)

    _clear_actions(msisdn)
    return send_menu(msisdn)


def _kyc_submit_identity(pa: PendingAction, user, msisdn: str, kind: str, digits: str) -> None:
    """Verify a BVN/NIN, leaving the step retryable when its rail is unavailable.

    Our bank has no standalone identity lookup: the real, name-matched check
    happens during account creation, and it verifies exactly ONE identity. The
    second one therefore cannot be auto-verified. A provider outage supplies no
    evidence for manual approval, so it never creates a review submission.
    """
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return reply(msisdn, RETIRED_SETUP_MESSAGE)
    from accounts.models import hash_identifier
    from accounts.views import _identity_owned_by_another_user


    verified_field = f"{kind}_verified"
    fields = ["bvn_hash", "bvn_last4"] if kind == "bvn" else ["nin_hash", "nin_last4"]
    # A completed proof is immutable here. Refresh first because an OTP or face
    # callback may have verified it after this request loaded its User instance.
    user.refresh_from_db(fields=[verified_field, *fields])
    if getattr(user, verified_field):
        reply(msisdn, f"✅ Your {kind.upper()} is already verified.")
        return _kyc_next(pa, user, msisdn)

    simulation = _chat_simulation_allowed()
    # Real identities remain globally unique. Test digits deliberately do not:
    # every tester may use the same documented fake values, and the stored marker
    # is namespaced by user rather than derived from what they entered.
    if not simulation and _identity_owned_by_another_user(user, kind, digits):
        _clear_actions(msisdn)
        return reply(msisdn, "⚠️ That number is already linked to another Zitch account. "
                             "Please contact support if this is unexpected.")
    checker = verify_bvn if kind == "bvn" else verify_nin
    result = checker(digits, name=user.get_full_name() or "")
    setter = user.set_bvn if kind == "bvn" else user.set_nin

    if simulation and result.get("success") and result.get("mock"):
        hash_field, last4_field = fields
        setattr(user, hash_field, hash_identifier(f"simulation:{kind}:{user.pk}"))
        # Never retain even the last four digits entered in a simulation Flow.
        # A per-user marker preserves the support/audit shape without turning a
        # tester's accidental real BVN/NIN into stored identity data.
        setattr(user, last4_field, f"{user.pk:04d}"[-4:])
        user.save(update_fields=[hash_field, last4_field])
        log.warning("wa_simulated_identity_verified user=%s kind=%s", user.pk, id_type(kind))
        # The BVN keeps its OTP round even in simulation - the walkthrough must
        # rehearse the same pages production uses. The code goes to the
        # customer's own phone (the stand-in for the line on the BVN record,
        # which a simulation does not have). NIN has no OTP step by design.
        if kind == "bvn":
            otp_error = _kyc_send_identity_otp(pa, user, kind, user.phone or "")
            if otp_error is None:
                return "otp"
        # No SMS channel (or NIN): verify directly rather than blocking a demo
        # on an undeliverable code.
        setattr(user, f"{kind}_verified", True)
        user.recompute_tier()
        user.save(update_fields=[f"{kind}_verified", "tier"])
        reply(msisdn, f"✅ Your {kind.upper()} has been verified.")
        return _kyc_next(pa, user, msisdn)

    if result.get("invalid"):
        # The authoritative source answered, and the answer is no: wrong number,
        # or a number belonging to someone else. That is the CUSTOMER'S to
        # correct, not an operator's to approve - queueing it would put a human
        # in front of a decision already made, and "this BVN is not yours" is
        # exactly the request that must never be waved through. Nothing is
        # stored: an unowned identity has no business on the account.
        attempts = int(pa.payload.get("id_bad_attempts") or 0) + 1
        pa.payload["id_bad_attempts"] = attempts
        _touch(pa, payload=pa.payload)
        if attempts >= _MAX_ID_ATTEMPTS:
            # Bounded so the screen cannot be used to probe numbers.
            _clear_actions(msisdn)
            reply(msisdn, f"⚠️ That's {_MAX_ID_ATTEMPTS} incorrect {kind.upper()} attempts. "
                          "Please check the number and reply *8* to start again, or contact "
                          "support if you believe this is wrong.")
            return "stop"
        return "invalid"

    if not result.get("success") and result.get("otp_required"):
        # No standalone lookup (Prembly down or unconfigured) but the bank's
        # account-creation flow CAN verify this identity via name-matching.
        # Route through account setup instead of dead-ending to review.
        pa.payload["id_type"] = kind
        _touch(pa, payload=pa.payload)
        return _account_submit_identity(pa, user, msisdn, digits)

    if not result.get("success"):
        # An outage supplies no evidence an operator can use to verify ownership.
        # Keep the step available for a later retry and do not attach even a hash
        # that the generic KYC queue could mistake for a reviewable submission.
        pa.payload.pop("pending_review", None)
        _touch(pa, payload=pa.payload)
        reply(msisdn, f"⚠️ We couldn't reach the verification service just now. "
                      f"Your {kind.upper()} was not verified or submitted for review. "
                      "Reply *8* to try again shortly.")
        return "fail"

    previous_identity = {field: getattr(user, field) for field in fields}
    setter(digits)
    attempted_identity = {field: getattr(user, field) for field in fields}
    # Compare-and-set prevents this request from replacing a proof completed by
    # a concurrent OTP/face callback after the initial verified check.
    identity_filter = {
        "pk": user.pk,
        verified_field: False,
        **previous_identity,
    }
    if not User.objects.filter(**identity_filter).update(**attempted_identity):
        user.refresh_from_db(fields=[verified_field, *fields])
        if getattr(user, verified_field):
            reply(msisdn, f"✅ Your {kind.upper()} is already verified.")
            return _kyc_next(pa, user, msisdn)
        reply(msisdn, f"⚠️ Your {kind.upper()} verification changed while this request "
                      "was processing. Nothing was replaced. Reply *8* to check your "
                      "status and continue.")
        return "fail"
    # A name match proves someone knows a name. A code delivered to the line
    # registered against the identity proves the person asking controls it - so
    # the lookup passing is the START of verification here, not the end.
    otp_error = _kyc_send_identity_otp(pa, user, kind, result.get("phone", ""))
    if otp_error is None:
        # The same alternative account creation already offers beside its OTP. This
        # rail is where it matters most: the code goes to the line registered against
        # the IDENTITY, which is routinely not the phone the customer is holding, and
        # without this the step simply ended for those customers. The OTP stays armed
        # - whichever proof the bank returns first completes the same step.
        _send_identity_face_option(pa, user, msisdn, kind, digits)
        return "otp"
    if otp_error:
        # A successful lookup is not proof of ownership; the OTP is the proof.
        # If that challenge cannot run, undo the newly stored identifier so it
        # cannot enter the hash-based manual-review queue. Restore any value that
        # predated this attempt rather than clearing an existing identity record.
        User.objects.filter(
            pk=user.pk,
            **{verified_field: False},
            **attempted_identity,
        ).update(**previous_identity)
        user.refresh_from_db(fields=[verified_field, *fields])
        if getattr(user, verified_field):
            reply(msisdn, f"✅ Your {kind.upper()} is already verified.")
            return _kyc_next(pa, user, msisdn)
        pa.payload.pop("pending_review", None)
        _touch(pa, payload=pa.payload)
        reply(msisdn, f"⚠️ We couldn't complete the {kind.upper()} verification "
                      "challenge just now. Your identity was not verified or submitted "
                      "for review. Reply *8* to try again shortly.")
        return "fail"
    # Dev/test deploys have no SMS and no Flow to collect a code in; the suite
    # and the simulation walkthrough still need the ladder to complete.
    setattr(user, f"{kind}_verified", True)
    user.save(update_fields=[f"{kind}_verified"])
    reply(msisdn, f"✅ {kind.upper()} verified.")
    return _kyc_next(pa, user, msisdn)


#: Wrong-number attempts before the identity step gives up. Bounded because an
#: unlimited retry screen is a lookup oracle: it answers "is this BVN real, and
#: whose is it" for anyone willing to sit and type.
#:
#: TWO, not three, and that is a Flow constraint rather than a policy view: each
#: attempt needs its own screen to arrive with an empty box (WhatsApp keeps form
#: state across a same-screen re-render), routing is a DAG so screens cannot
#: alternate, and a third would mean a third screen carrying a third copy of the
#: layout. Two covers the typo; anything beyond it is a wrong number, and
#: replying 8 mints a fresh attempt anyway.
_MAX_ID_ATTEMPTS = 2

#: Where the last identity-review reason is parked for /healthz. Same reasoning
#: as wa_last_flow_error: the reason exists, but only in a log stream nobody
#: debugging from a phone can reach.
IDENTITY_REVIEW_KEY = "wa_last_identity_review"


def _record_identity_review(kind: str, reason: str) -> None:
    """Why the last identity went to review. Carries no identity number and no
    resolved name - the reason concerns OUR lookup, not the person."""
    from .models import SystemSetting

    try:
        SystemSetting.set(IDENTITY_REVIEW_KEY,
                          "|".join((timezone.now().isoformat(timespec="seconds"),
                                    kind, str(reason)[:150]))[:255])
    except Exception:  # noqa: BLE001 - diagnostics never break the ladder
        log.debug("could not record identity review reason", exc_info=True)


def _kyc_start_face_step(pa: PendingAction, user, msisdn: str) -> None:
    """Collect the identity for the bank's face check - in the Flow, never the chat.

    The bank verifies a live face against a BVN or NIN, so the number has to reach
    the URL we build. We hold only a keyed hash of the one the customer already
    verified, so it must be entered again - and it goes through the same encrypted
    screen every other identity uses. Typing an eleven-digit BVN into the thread
    would leave it in the customer's own history forever, which is exactly what the
    Flow exists to prevent.
    """
    if wema_provider.face_verify_paused():
        _clear_actions(msisdn)
        return reply(msisdn, f"⚠️ {wema_provider.FACE_PAUSED_TEXT} Please try again later.")
    kind = "bvn" if user.bvn_verified else "nin"
    pa.payload["id_purpose"] = "face"
    if _send_identity_flow(pa, kind, fallback_state=FACE_ID_STATE):
        return None
    # No Flow on this deploy (dev/preview). Unlike the identity ladder there is no
    # chat fallback worth having: the number is not being verified here, only
    # forwarded to the bank, so a clear-text BVN in the thread would buy nothing.
    pa.payload.pop("id_purpose", None)
    pa.payload["attempted"] = sorted(set(pa.payload.get("attempted") or []) | {"face"})
    _touch(pa, state="idle", payload=pa.payload)
    reply(msisdn, "The secure face verification form could not open. Reply *8* to "
                  "try again shortly; your completed checks are saved.")
    return _kyc_next(pa, user, msisdn)


def _face_account_setup_held(user) -> bool:
    """A completed ownership check with unresolved issuance is not a new setup."""
    from wallet.identity import accepted_identity_pending
    from wallet.models import WemaFaceSession
    from wallet.account_recovery import active_account_recovery

    if accepted_identity_pending(user):
        return True
    return (not get_or_create_wallet(user).account_number
            and active_account_recovery(user) is None
            and WemaFaceSession.objects.filter(user=user, status=WemaFaceSession.VERIFIED).exists())


def _face_session_for_link(user, kind, digits):
    """Reuse an authorized challenge across all WhatsApp face-link entry points."""
    from django.db import transaction
    from wallet.models import Wallet, WemaFaceSession
    from accounts.models import hash_identifier
    from accounts.views import FACE_SESSION_TTL_MINUTES, face_identity_error, _identity_owned_by_another_user
    from utility.providers import partnership_new_business_allowed
    from wallet.account_recovery import active_account_recovery, start_recovery_session
    with transaction.atomic():
        wallet = Wallet.objects.select_for_update().get(user=user)
        user = type(user).objects.select_for_update().get(pk=user.pk)
        recovery = active_account_recovery(user, identity_type=kind, identity_hash=hash_identifier(digits))
        if ((wallet.account_number and getattr(user, f"{kind}_verified", False))
                or _face_account_setup_held(user)
                or active_account_recovery(user) is not None and recovery is None
                or face_identity_error(user, kind, digits)
                or _identity_owned_by_another_user(user, kind, digits)
                or not partnership_new_business_allowed(user)):
            return None
        session = recovery if recovery else WemaFaceSession.objects.create(
            user=user, state=secrets.token_urlsafe(32)[:64], identity_type=kind,
            identity_hash=hash_identifier(digits),
            expires_at=timezone.now() + timedelta(minutes=FACE_SESSION_TTL_MINUTES),
        )
    if recovery:
        start_recovery_session(session, minutes=FACE_SESSION_TTL_MINUTES)
    return session


def _kyc_send_face_link(pa: PendingAction, user, msisdn: str, kind: str, digits: str) -> None:
    """Mint a one-time face session and send the customer the bank's link.

    The result never comes back through this chat: the bank posts it to our own
    callback, which is the only version a customer cannot fake by opening the page
    and claiming success. So nothing here marks anything verified - it hands over a
    link and moves on, and the tier lifts if and when the bank says so.
    """
    from utility.providers import partnership_new_business_allowed
    if not partnership_new_business_allowed(user):
        return _start_kyc(user, msisdn)
    if wema_provider.face_verify_paused():
        _clear_actions(msisdn)
        return reply(msisdn, f"⚠️ {wema_provider.FACE_PAUSED_TEXT} Please try again later.")
    if _face_account_setup_held(user):
        _clear_actions(msisdn)
        return reply(msisdn, "Your identity check is already complete or processing. "
                     "Reply *6* to check your funding account; do not repeat face verification.")
    from accounts.models import hash_identifier
    from accounts.views import (FACE_SESSION_TTL_MINUTES, _face_callback_url,
                                _identity_owned_by_another_user, face_identity_error)
    from wallet.models import WemaFaceSession

    # The SAME binding the app enforces. This rail had neither check, so a number
    # the API answered with a 409 was accepted here - and a session could be opened
    # against an identity this account has never proven, which is the substitution
    # the face step exists to catch.
    if _identity_owned_by_another_user(user, kind, digits):
        _clear_actions(msisdn)
        return reply(msisdn, "⚠️ That number is already linked to another Zitch account. "
                             "Please contact support if this is unexpected.")
    refusal = face_identity_error(user, kind, digits)
    if refusal:
        _clear_actions(msisdn)
        return reply(msisdn, f"⚠️ {refusal}")

    pa.payload.pop("id_purpose", None)
    pa.payload["attempted"] = sorted(set(pa.payload.get("attempted") or []) | {"face"})
    session = _face_session_for_link(user, kind, digits)
    if session is None:
        _clear_actions(msisdn)
        return reply(msisdn, "Your account setup changed. Reply *6* to check its current status.")
    expires_minutes = max(1, int((session.expires_at - timezone.now()).total_seconds() / 60))
    url = wema_provider.face_verification_url(kind, digits, _face_callback_url(session.state))
    # Same reason as kyc_face_start: without the verifier host a failure inside the
    # bank's page leaves no trace on our side at all. Host only - the URL's query
    # string carries the customer's BVN.
    log.info("wa_face_link_sent user=%s kind=%s session=%s verifier=%s",
             user.pk, id_type(kind), session.state[:8], urlparse(url).hostname or "unset")
    # A BUTTON, not a pasted link. The URL carries the customer's own BVN in its
    # query string, and WhatsApp would render that as visible tappable text sitting
    # in their history forever - while also looking exactly like the phishing
    # messages we tell people to ignore. The CTA opens in WhatsApp's own browser
    # with only the label showing.
    sent = send_cta_url(
        msisdn,
        "🤳 *One last step - the face check*\n\n"
        "Your bank runs this check on their own secure page. Your photo never "
        "passes through Zitch or this chat.\n\n"
        f"_Expires in {expires_minutes} minutes. I'll message you as soon "
        "as the bank confirms._",
        url, cta="Start face check", footer="Secured by your bank",
        # NEVER paste this one as text. The URL carries the customer's raw BVN in a
        # query string; send_cta_url's ordinary fallback would put it in the thread
        # in clear, permanently, which is the exact thing the button exists to stop.
        allow_text_fallback=False)
    if not sent.get("success"):
        # Nothing arrived, so nothing moves on: the step stays where it was and
        # the unused session goes, as in _send_identity_face_option. Moving on
        # here left the customer waiting for a link that never came.
        log.warning("wa_face_link_send_failed user=%s kind=%s", user.pk, id_type(kind))
        if not session.is_account_recovery:
            session.delete()
        return reply(msisdn, "⚠️ We couldn't send the face check link just now. Send your "
                             f"{kind.upper()} again in a few minutes to retry, or reply "
                             "\"cancel\".")
    _touch(pa, state="idle", payload=pa.payload)
    return _kyc_next(pa, user, msisdn)


def _kyc_send_identity_otp(pa: PendingAction, user, kind: str, phone: str):
    """Send one ownership code only to provider-returned identity contacts.

    The code goes to the phone returned by the identity lookup. Email
    confirmation is a separate contact challenge and is never inferred here.

    Returns None when the code is away (the caller chains to the code screen),
    a string when the challenge cannot be run (the caller leaves verification
    retryable), or "" when this deploy has no channel for it at all.
    """
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return RETIRED_SETUP_MESSAGE

    def failed(category, message):
        return message

    if getattr(settings, "TESTING", False) or settings.DEBUG:
        return ""
    if not flows_live():
        # The code is a bearer credential. Collecting it in the thread would undo
        # the reason the number was collected in a Flow in the first place.
        return failed("screen_unavailable", "no secure screen to collect the code on")
    if not phone:
        return failed("phone_missing", "the identity record carried no phone number")
    if not sms_live():
        return failed("sms_unconfigured", "SMS delivery is not configured")
    expected_state = pa.state
    # A number typed while its secure form is open follows the legacy BVN
    # handler, which parks the same action at 'bvn' before starting its SMS.
    allowed_states = (FLOW_ID_STATE, "bvn") if kind == "bvn" else (FLOW_ID_STATE,)
    if expected_state not in allowed_states:
        return failed("session_changed", "the identity verification step changed")
    identity_hash = getattr(user, f"{kind}_hash", "")
    if not identity_hash:
        return failed("session_changed", "the identity submission changed")
    code = f"{secrets.randbelow(10**6):06d}"
    message = (f"Zitch: {code} is your {kind.upper()} verification code. "
               "It expires in 10 minutes. Never share it.")
    sent = send_sms(phone, message)
    if not sent.get("success"):
        return failed("sms_not_accepted", "the verification code could not be delivered")
    masked_phone = f"•••••{phone[-4:]}"
    # The SMS call runs outside locks. Its code proves only the exact identity
    # looked up before delivery, even if another submission changes the user.
    with db_transaction.atomic():
        current = User.objects.select_for_update().get(pk=user.pk)
        locked = PendingAction.objects.select_for_update().filter(
            pk=pa.pk, user_id=current.pk, msisdn=pa.msisdn,
            action_type="kyc", state=expected_state,
        ).first()
        if (locked is None or locked.expired or is_retired_setup(locked)
                or not current.is_active or locked.payload.get("id_kind", kind) != kind
                or getattr(current, f"{kind}_verified")
                or not secrets.compare_digest(getattr(current, f"{kind}_hash", ""), identity_hash)):
            return failed("session_changed", "the identity submission changed during SMS delivery")
        locked.payload.update({
            "id_otp_hash": hash_chat_code(code),
            "id_otp_exp": (timezone.now() + timedelta(minutes=10)).isoformat(),
            "id_otp_attempts": 0,
            "id_otp_to": masked_phone,
            "id_otp_kind": kind,
            "id_otp_subject": current.pk,
            "id_otp_identity_hash": identity_hash,
        })
        _touch(locked, state=FLOW_ID_STATE, payload=locked.payload)
        pa.payload, pa.state, pa.expires_at = locked.payload, locked.state, locked.expires_at
    return None

def kyc_flow_identity_otp(pa: PendingAction, code: str):
    """Check the identity challenge code. ("retry", msg) | ("stop", msg) | ("ok", msg)."""
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return "stop", RETIRED_SETUP_MESSAGE
    from accounts.models import IdentityProof, record_identity_proof

    digits = "".join(ch for ch in str(code) if ch.isdigit())
    if len(digits) != 6:
        # A five-digit entry is a typo, not a guess - it must not spend one of
        # the three attempts the real challenge gets.
        return "retry", "The code is exactly 6 digits - check your verification message and try again."
    challenge_keys = ("id_otp_hash", "id_otp_exp", "id_otp_attempts", "id_otp_to",
                      "id_otp_kind", "id_otp_subject", "id_otp_identity_hash", "id_otp_verified_name",
                      "id_otp_delivery")
    with db_transaction.atomic():
        user = User.objects.select_for_update().get(pk=pa.user_id)
        locked = PendingAction.objects.select_for_update().filter(
            pk=pa.pk, user_id=user.pk, msisdn=pa.msisdn,
            action_type="kyc", state=FLOW_ID_STATE,
        ).first()
        if locked is None or locked.expired or not user.is_active or is_retired_setup(locked):
            return "stop", "This verification has ended. Reply 8 in the chat to start again."
        kind = locked.payload.get("id_otp_kind")
        challenge_hash = locked.payload.get("id_otp_hash")
        # A stale in-flight confirmation cannot consume a newly issued code.
        if not challenge_hash or challenge_hash != pa.payload.get("id_otp_hash"):
            return "stop", "That code has already been used or replaced. Return to the chat for your current status."
        identity_hash = locked.payload.get("id_otp_identity_hash")
        expires = parse_datetime(str(locked.payload.get("id_otp_exp") or ""))
        matching = (kind in ("bvn", "nin")
                    and locked.payload.get("id_otp_subject") == user.pk
                    and isinstance(identity_hash, str) and bool(identity_hash)
                    and secrets.compare_digest(identity_hash, getattr(user, f"{kind}_hash", "")))
        if (not matching or not expires or timezone.is_naive(expires)
                or timezone.now() >= expires):
            for key in challenge_keys:
                locked.payload.pop(key, None)
            locked.save(update_fields=["payload"])
            pa.payload = locked.payload
            return "stop", "That code expired or the identity changed. Reply 8 in the chat to try again."
        if getattr(user, f"{kind}_verified"):
            for key in challenge_keys:
                locked.payload.pop(key, None)
            locked.save(update_fields=["payload"])
            pa.payload, pa.user = locked.payload, user
            return "stop", f"Your {kind.upper()} is already verified. Return to the chat for your current status."
        attempts = int(locked.payload.get("id_otp_attempts") or 0)
        if attempts >= 3 or not check_password(digits, challenge_hash):
            attempts = min(3, attempts + 1)
            locked.payload["id_otp_attempts"] = attempts
            if attempts >= 3:
                for key in challenge_keys:
                    locked.payload.pop(key, None)
                locked.save(update_fields=["payload"])
                pa.payload = locked.payload
                _record_identity_review(kind, "three wrong verification codes")
                return "stop", "That's 3 incorrect codes. Reply 8 to start verification again or contact Support."
            locked.save(update_fields=["payload"])
            pa.payload = locked.payload
            return "retry", f"That code isn't right. {3 - attempts} attempt(s) left."
        fields = [f"{kind}_verified", "tier"]
        setattr(user, f"{kind}_verified", True)
        user.recompute_tier()
        from django.db import IntegrityError
        try:
            with db_transaction.atomic():
                user.save(update_fields=fields)
                record_identity_proof(
                    user, kind, identity_hash,
                    source=IdentityProof.IDENTITY_PROVIDER_OTP,
                    provider_reference=f"wa:{locked.id}:{kind}", prehashed=True,
                )
        except IntegrityError:
            return "stop", "Those identity details need review. Contact Zitch Support."
        # Consume this challenge in the same transaction as its proof and flag.
        for key in challenge_keys:
            locked.payload.pop(key, None)
        locked.save(update_fields=["payload"])
        pa.payload, pa.user = locked.payload, user
    return "ok", f"✅ Your {kind.upper()} has been verified."


#: WhatsApp has no way for a business to pin a message; the customer can.
PIN_TIP = "📌 _To keep this handy, press and hold this message and tap *Pin*._"


def _do_account_details(user, msisdn: str) -> None:
    """Menu 7: profile and account status, without starting a setup session."""
    wallet = get_or_create_wallet(user)
    funding = customer_funding_account(user)
    if funding.get("account_setup_state") in {"partnership_review", "legacy_funding_review"}:
        return reply(msisdn, funding["migration_message"])
    lines = [
        "🧾 *My account details*\n",
        f"👤 {user.get_full_name() or user.first_name or '-'}",
    ]
    # The bank account sits in the same message as the profile: it is one answer
    # to one question, and the Add money screen (6) is where the instructions go.
    account_ready = bool(wallet.account_number and funding.get("can_fund")
                         and funding.get("account_number")
                         and funding.get("account_setup_state") != "partnership_unavailable")
    if account_ready:
        from wallet.deposit_sync import expect_deposit

        expect_deposit(wallet=wallet)
        accounts = funding.get("bank_accounts") or []
        if len(accounts) > 1:
            lines += [f"🔢 *{a.get('account_number')}* - {a.get('bank_name')}" for a in accounts]
        else:
            lines += [f"🔢 *{funding.get('account_number', '')}*",
                      f"🏛️ {funding.get('bank_name', '')}"]
    lines.append(f"📱 {user.phone}")
    unconfirmed_email = bool(user.email) and not user.email_verified
    if user.email:
        lines.append(f"📧 {user.email}" + ("" if user.email_verified else " (unconfirmed)"))
    if account_ready:
        # WhatsApp lets only the customer pin a message, so say how.
        lines.append(f"\n{PIN_TIP}")
    if unconfirmed_email:
        # "(unconfirmed)" is only worth saying where the fix is one tap away.
        reply_buttons(msisdn, "\n".join(lines), [("confirm email", "Confirm email")])
    else:
        reply(msisdn, "\n".join(lines))
    if account_ready:
        return None
    if wallet.account_number:
        return _send_account_details(msisdn, wallet, intro="🏦 *Your funding account*")
    from wallet.identity import accepted_identity_pending
    if accepted_identity_pending(user):
        return reply(msisdn, "Your bank accepted the verification code. Your account setup "
                     "is still processing. Reply *6* to check shortly.")
    setup = _existing_customer_setup_status(user)
    if setup:
        return reply(msisdn, setup[1])
    return reply(msisdn, "Your funding account number is not available yet. Reply *6* "
                 "(Add money) to check its setup status. If your BVN or NIN is "
                 "already verified, you do not need to submit it again.")


# --------------------------------------------------------------------------- #
# add_account - mint the dedicated Wema NUBAN without leaving the chat.
# Same two-step contract as the app (identity -> bank OTP), driving the same
# shared code: _start_wema_attempt / complete_wema_provisioning in wallet.views.
# The BVN/NIN input state is masked out of the message log by is_awaiting_bvn.
# --------------------------------------------------------------------------- #
def _resume_account_otp(user, msisdn: str, attempt) -> None:
    using_bvn = attempt.identity_type == WemaProvisioningAttempt.BVN
    resend = bank_resend(user, attempt.tracking_id, bvn=using_bvn)
    pa = PendingAction.objects.create(
        user=user, msisdn=msisdn, action_type="add_account", state="otp",
        payload={"tracking_id": attempt.tracking_id, "using_bvn": using_bvn,
                 "id_type": attempt.identity_type},
        expires_at=_flow_deadline("otp"),
    )
    secure = _send_account_otp_flow(pa)
    return reply(
        msisdn, f"📲 Your {attempt.identity_type.upper()} account setup is still active. "
        + ("Our partner bank sent the existing setup code again. " if resend.get("success")
           else "Use the existing partner-bank setup code. ")
        + ("Enter it on the secure form to finish issuing your account number." if secure
           else "Enter it to finish issuing your account number."))


def _page_missing_nuban(user, detail) -> None:
    """Page once per user/hour: identity is verified but no NUBAN exists.

    Both exits from that state end in a calm chat message, so the page is the
    only thing that turns "account setup needs review" into a review somebody
    actually performs. Without it the customer is told to wait for a confirmation
    that nothing is scheduled to send.
    """
    alert_key = f"wema-missing-nuban:{user.pk}"
    if cache.add(alert_key, True, timeout=60 * 60):
        try:
            from utility.alerts import alert
            alert(
                "Partner-bank identity verified but no funding account can be recovered",
                level="error",
                user_id=user.pk,
                channel="whatsapp",
                recovery_detail=str(detail or "")[:160],
            )
        except Exception:
            log.exception("wema_missing_nuban_alert_failed user=%s", user.pk)
    log.error(
        "wema_missing_nuban user=%s channel=whatsapp detail=%s",
        user.pk, str(detail or "")[:160],
    )


def _page_existing_customer(user, kind: str) -> None:
    """Page once per user/hour: the bank holds an account we cannot link.

    The customer is told support will contact them, so this page is what makes
    that true. Carries the identity TYPE only, never the number.
    """
    if cache.add(f"wema-existing-customer:{user.pk}", True, timeout=60 * 60):
        try:
            from utility.alerts import alert
            alert("Partner bank says the customer already exists; face recovery unavailable",
                  level="error", user_id=user.pk, identity_type=kind, channel="whatsapp")
        except Exception:
            log.exception("wema_existing_customer_alert_failed user=%s", user.pk)
    log.error("wema_existing_customer_unlinked user=%s kind=%s channel=whatsapp", user.pk, id_type(kind))


_EXISTING_CUSTOMER_REVIEW = "wema.existing_customer_review"

#: Sent in place of another identity/face round once the bank has said it
#: already holds an account for this identity.
EXISTING_ACCOUNT_RECONNECT_MESSAGE = (
    "Our partner bank already holds an account for your {kind}, so a new one can't be "
    "opened. We're reconnecting that account to your Zitch wallet and will send the "
    "account number here as soon as it's attached. Please don't repeat {kind} or face "
    "verification.")


def record_existing_customer(user, kind: str) -> None:
    """Keep the refusal, once, so every later reply knows where the setup stands."""
    if not AuditLog.objects.filter(action=_EXISTING_CUSTOMER_REVIEW, target=f"user:{user.pk}",
                                   after__identity_type=kind).exists():
        AuditLog.objects.create(actor_type="system", action=_EXISTING_CUSTOMER_REVIEW,
                                target=f"user:{user.pk}", after={"identity_type": kind})


def _existing_customer_setup_status(user) -> tuple[str, str] | None:
    """Keep a refused SMS setup visible after its temporary chat action ends."""
    if user.bvn_verified or user.nin_verified:
        return None
    review = AuditLog.objects.filter(
        action=_EXISTING_CUSTOMER_REVIEW, target=f"user:{user.pk}").first()
    if review is None:
        return None

    from wallet.models import WemaFaceSession

    kind = review.after["identity_type"]
    if not wema_provider.face_verify_paused() and WemaFaceSession.completable().filter(
            user=user, identity_type=kind, created__gte=review.created,
            expires_at__gt=timezone.now()).exists():
        return "face", ("Our partner bank already has an account for these details. "
                        "Continue with the secure face verification link in this chat. "
                        "No SMS code is needed.")
    _page_existing_customer(user, kind)
    return "fail", ("Our partner bank already has an account for these details. "
                    "Zitch Support needs to review the link to your funding account. "
                    "Your case is saved for review.")


def _start_add_account(user, msisdn: str, after_signup: bool = False, *, late=None) -> None:
    """Open the customer's bank account, or say where its setup stands.

    ``late`` is (expired question, answer) from _late_setup_answer: where the
    question would be asked, that answer is taken instead.
    """
    from wallet.partnership import bank_setup_tried, first_partnership_setup
    funding = customer_funding_account(user)
    if funding.get("account_setup_state") in {"partnership_review", "legacy_funding_review"}:
        return _send_account_details(msisdn, get_or_create_wallet(user))
    if not wallet_views._wema_funding_enabled():
        return reply(msisdn, "🏦 Account setup isn't available right now - please try again later.")
    _clear_actions(msisdn)
    wallet = get_or_create_wallet(user)
    if wallet.account_number:
        return _send_account_details(
            msisdn, wallet, intro="✅ *Your Zitch account number is already set up*")
    from wallet.identity import accepted_identity_pending
    if accepted_identity_pending(user):
        return reply(msisdn, "Your bank accepted the verification code. Your account setup is still processing. "
                     "You do not need to submit your BVN or the code again. Reply *6* to check shortly.")
    setup = _existing_customer_setup_status(user)
    if setup:
        return reply(msisdn, setup[1])
    kind = "bvn" if user.bvn_verified else "nin" if user.nin_verified else ""
    attempt = (wallet_views._active_wema_attempt(user, identity_type="bvn")
               or wallet_views._active_wema_attempt(user, identity_type="nin"))
    if not kind and attempt is not None:
        return _resume_account_otp(user, msisdn, attempt)
    may_start = not kind or first_partnership_setup(user)
    if kind and (not may_start or bank_setup_tried(user)):
        # Ask the bank before starting anything again: it may have opened the
        # account on an earlier try whose answer never reached us.
        recovered, _detail = attach_existing_bank_account(user, using_bvn=kind == "bvn")
        if recovered is not None and recovered.account_number:
            return _send_account_details(
                msisdn, recovered, intro="✅ *Your verified bank account has been reconnected*")
    if not may_start:
        # A completed face attempt must not send a verified customer through
        # the same creation/re-verification loop. Read-back above remains safe;
        # a missing NUBAN after that needs account recovery, not fresh identity.
        from wallet.models import WemaFaceSession
        from wallet.account_recovery import active_account_recovery
        latest_face = (WemaFaceSession.objects.filter(user=user, identity_type=kind)
                       .order_by("-created", "-pk").first())
        if latest_face is not None and latest_face.account_failure_category == "existing_customer":
            # The bank holds an account for this identity and refuses to open a
            # second, so another identity/face round is refused the same way. The
            # read-back above and the repair sweep attach it once the bank returns
            # it; the page asks a person to look in the meantime.
            _page_existing_customer(user, kind)
            return reply(msisdn, EXISTING_ACCOUNT_RECONNECT_MESSAGE.format(kind=kind.upper()))
        if active_account_recovery(user) is None and WemaFaceSession.objects.filter(
                user=user, status=WemaFaceSession.VERIFIED).exists():
            # Returning here skipped the page below, so this promise of a review
            # had nothing behind it: no alert, no human, and a customer waiting
            # on a confirmation nobody was asked to send. Verified identity with
            # no NUBAN is the exact state that page exists to surface.
            _page_missing_nuban(user, _detail)
            return reply(
                msisdn,
                f"Your {kind.upper()} is already verified. Your funding account number is not "
                "available yet and account setup needs review. Please do not repeat "
                "identity or face verification. We will confirm when your account is ready.")
        # Resume whichever bank setup challenge is actually live.  A customer
        # may have verified BVN and then started account issuance with NIN; only
        # looking for a BVN attempt discarded that valid NIN tracking id and sent
        # them into a new face/re-entry loop.
        if attempt is not None:
            return _resume_account_otp(user, msisdn, attempt)
        # This is not an in-progress state: there is no NUBAN and no resumable
        # OTP request. Page it once per user/hour so the provider-side incomplete
        # customer record cannot sit silently behind a reassuring chat message.
        _page_missing_nuban(user, _detail)
        # The bank has no account to attach. A second OTP attempt is rejected as
        # a duplicate customer, while its authenticated face route can finish the
        # original account creation. It needs the raw BVN only inside Meta's
        # encrypted form because Zitch retains a hash after Tier 1 verification.
        # This is account recovery, not another Tier 1 verification.
        if wema_provider.face_verify_paused():
            return reply(msisdn, f"✅ Your {kind.upper()} remains verified. Your account number isn't "
                                 "ready yet, and the face check that finishes it is temporarily not "
                                 "available. Our support team has been alerted, so there's no need to "
                                 f"enter your {kind.upper()} again.")
        pa = PendingAction.objects.create(
            user=user, msisdn=msisdn, action_type="add_account",
            state=FACE_ID_STATE,
            payload={"id_type": kind, "id_kind": kind, "id_purpose": "account_face"},
            expires_at=_flow_deadline(FACE_ID_STATE),
        )
        if _send_identity_flow(pa, kind, fallback_state=FACE_ID_STATE):
            return reply(
                msisdn,
                f"Your {kind.upper()} remains verified. Our partner bank has no account number to "
                "reconnect, so use the secure form above to finish creating the funding "
                "account with a live face check. Your identity number never appears in this chat.")
        _clear_actions(msisdn)
        return reply(msisdn, f"Your {kind.upper()} remains verified, but the secure recovery form could "
                             "not open. Reply *6* again shortly to finish account setup.")
    question, answer = late or (None, "")
    state = question.state if question else "id_type"
    pa = PendingAction.objects.create(
        user=user, msisdn=msisdn, action_type="add_account", state=state,
        payload=question.payload if question else {}, expires_at=_flow_deadline(state),
    )
    if question:
        return _advance_add_account(pa, user, msisdn, answer)
    intro = ("🏦 Let's get you a *personal Zitch account number* so you can add money "
             "by bank transfer.\n\n" if not after_signup else
             "One more thing - let's mint your *personal Zitch account number* so you "
             "can add money by bank transfer.\n\n")
    reply(msisdn, intro +
          "We need one ID to open it:\n"
          "1️⃣  BVN\n2️⃣  NIN\n\nReply *1* or *2* (or \"cancel\" to do this later).")


def _account_submit_identity(pa: PendingAction, user, msisdn: str, digits: str,
                             in_flow: bool = False) -> str | None:
    """Open the NUBAN with the ID just supplied - from the Flow or, if Flows are
    not configured, from the chat. One implementation so the two entry points
    cannot drift on recovery or on what a failure does to the pending action.

    This is also where the BVN genuinely gets verified: the bank name-matches it
    while creating the account, which is the only real identity check we have.

    Returns one of three SENTINELS, because the Flow caller has to tell the
    outcomes apart to pick a closing screen and they are otherwise
    indistinguishable (every branch used to return whatever reply() gave back):
      "otp"     - accepted, code page next.
      "fail"    - hard failure; the chat already carries the "⚠️ ..." reason and
                  the pending action is cleared. The Flow must NOT close green.
      "upgrade" - the account itself is fine; only this identity is blocked and
                  must go through the combined upgrade in the app. Distinct from
                  "fail" because the account setup did NOT fail - closing on the
                  failure screen tells the customer their account is broken while
                  the chat tells them it is open, which is the same
                  self-contradiction this whole branch exists to remove.
      other     - the account was adopted/created successfully.
    """
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        reply(msisdn, RETIRED_SETUP_MESSAGE)
        return "fail"
    funding = customer_funding_account(user)
    if funding.get("account_setup_state") in {"partnership_review", "legacy_funding_review"}:
        _clear_actions(msisdn)
        reply(msisdn, funding["migration_message"])
        return "fail"
    from wallet.identity import accepted_identity_pending
    if accepted_identity_pending(user):
        _clear_actions(msisdn)
        reply(msisdn, "Your bank accepted the verification code. Account setup is still processing. "
                     "You do not need to enter your identity or code again. Reply *6* to check shortly.")
        return "processing"
    kind = "bvn" if pa.payload.get("id_type") == "bvn" else "nin"
    using_bvn = kind == "bvn"
    wallet = get_or_create_wallet(user)
    identity_already_verified = bool(getattr(user, f"{kind}_verified", False))
    from wallet.partnership import first_partnership_setup
    if identity_already_verified and not wallet.account_number and not first_partnership_setup(user):
        # A stale WhatsApp action can survive the callback which verifies the
        # identity.  The old guard returned "already verified" here and discarded
        # the only remaining route to a NUBAN, so every subsequent reply 6 landed
        # in the same loop.  Recovery must be account-aware: first read back any
        # account Wema already minted, then offer the authenticated face creation
        # route when the callback completed identity verification without a NUBAN.
        recovered, _detail = attach_existing_bank_account(user, using_bvn=using_bvn)
        if recovered is not None and recovered.account_number:
            _clear_actions(msisdn)
            _send_account_details(
                msisdn, recovered,
                intro="✅ *Your verified bank account has been reconnected*")
            return "adopted"
        if _send_identity_face_option(
                pa, user, msisdn, kind, digits, account_setup=True):
            _clear_actions(msisdn)
            reply(
                msisdn,
                f"✅ Your {kind.upper()} remains verified. Use the secure face link "
                "above to finish issuing your account number; you do not need to "
                f"verify the {kind.upper()} again.")
            return "adopted"
        _clear_actions(msisdn)
        reply(
            msisdn,
            f"✅ Your {kind.upper()} remains verified, but account issuance is "
            "temporarily unavailable. Support has been notified; please do not "
            f"submit your {kind.upper()} repeatedly.")
        return "fail"
    if identity_already_verified and wallet.account_number:
        _clear_actions(msisdn)
        _send_account_details(
            msisdn, wallet,
            intro="✅ *Your Zitch account number is already set up*")
        return "adopted"
    if wallet.account_number:
        identity_type = (WemaProvisioningAttempt.BVN if using_bvn
                         else WemaProvisioningAttempt.NIN)
        payload, status = wallet_views._verify_existing_wema_identity(
            user, wallet, identity_type, digits)
        if payload.get("success") and payload.get("otp_required"):
            pa.payload.update({
                "tracking_id": payload.get("tracking_id", ""),
                "using_bvn": using_bvn,
                "id_type": kind,
            })
            _touch(pa, state="otp", payload=pa.payload)
            if in_flow:
                pa.payload["id_kind"] = ACCOUNT_OTP
                pa.payload["flow_screen"] = IDENTITY_CHAIN
                _touch(pa, state=FLOW_ID_STATE, payload=pa.payload)
                reply(msisdn, payload.get("message") or
                      f"Our partner bank is sending a code for your {kind.upper()}. Enter it on the next secure page.")
                return "otp"
            if _send_account_otp_flow(pa):
                reply(msisdn, payload.get("message") or
                      f"Our partner bank is sending a code for your {kind.upper()}. Enter it on the secure form.")
                return "otp"
            reply(msisdn, payload.get("message") or
                  f"Our partner bank is sending a code for your {kind.upper()}. Enter it here to finish.")
            return "otp"
        _clear_actions(msisdn)
        _send_account_details(msisdn, wallet,
                              intro="✅ *Your Zitch account number is already set up*")
        message = payload.get("message") if isinstance(payload, dict) else ""
        if payload.get("success"):
            reply(msisdn, message or f"✅ Your {kind.upper()} is already verified.")
            return "adopted"
        if payload.get("upgrade_required"):
            # Not scoped to NIN-with-a-verified-BVN any more: the bank refuses
            # whichever identity is outstanding once the account exists, and the
            # narrower condition dropped the other cases into the generic
            # "try again later" below - advice that could never work.
            _kyc_bank_upgrade_notice(user, msisdn)
            return "upgrade"
        reply(msisdn, message or
              (f"{kind.upper()} verification could not start right now. Please try again later."))
        return "fail" if status >= 400 else "adopted"

    setup = _existing_customer_setup_status(user)
    if setup:
        _clear_actions(msisdn)
        outcome, message = setup
        reply(msisdn, message)
        return outcome

    # Respect the chosen ownership proof. Only the authenticated bank callback
    # can turn hosted face completion into a verified identity/account.
    if pa.payload.get("verification_method") == "face":
        if _send_identity_face_option(pa, user, msisdn, kind, digits, account_setup=True):
            _clear_actions(msisdn)
            return "face"
        _clear_actions(msisdn)
        reply(msisdn, f"⚠️ {wema_provider.FACE_PAUSED_TEXT} Reply *6* and choose SMS OTP."
              if wema_provider.face_verify_paused() else
              "Face verification could not start. Reply *6* to try again or choose SMS OTP.")
        return "fail"

    from .signup_web import LIMITS, OVER_LIMIT_TEXT
    day_key = f"wa:bank-start-day:{user.pk}"
    if not _once_more_today(day_key, LIMITS["bvn_starts"]):
        _clear_actions(msisdn)
        reply(msisdn, f"⚠️ {OVER_LIMIT_TEXT}")
        return "fail"
    res, identity_error = wallet_views._start_wema_attempt(
        user, digits if using_bvn else "", "" if using_bvn else digits)
    if identity_error:
        _clear_actions(msisdn)
        reply(msisdn, f"⚠️ {identity_error}")
        return "fail"
    if not res.get("success"):
        # The bank may already hold an account for this customer - adopt it
        # instead of dead-ending (same recovery the app performs).
        recovered = wallet_views._adopt_existing_wema_account(
            user, using_bvn=using_bvn, reason=res.get("message", ""))
        if recovered is not None:
            wallet = get_or_create_wallet(user)
            _clear_actions(msisdn)
            _send_account_details(msisdn, wallet,
                                  intro="✅ *Found it!* Your Zitch account was already set up")
            if using_bvn and user.bvn_verified and not user.nin_verified:
                reply(msisdn,
                      "✅ Your BVN remains verified. Your account is already open, "
                      "so our partner bank requires the remaining Tier 2 details together in "
                      "one upgrade rather than a second OTP. Reply *8* to continue.")
                _kyc_bank_upgrade_notice(user, msisdn)
                return "upgrade"
            if not (user.bvn_verified or user.nin_verified):
                # Attaching an existing NUBAN does not prove ownership of an
                # identity, and the existing-account rail cannot issue a fresh
                # account-creation OTP. Continue through the real KYC chooser.
                _start_kyc(user, msisdn)
                return "adopted"
            reply(msisdn,
                  "We reconnected the account. Your verified identity details are up to date; "
                  "reply *8* anytime to review what is left.")
            return "adopted"
        if wallet_views.bank_has_customer(res):
            _record_identity_review(pa.payload.get("id_type", "id"), "Wema Wallet Service returned customer already exists")
            record_existing_customer(user, kind)
            # The bank already holds an account for this identity and refuses a
            # second one BEFORE sending any code, so SMS OTP can never finish here,
            # and the adoption above needs an identity this customer has not yet
            # verified. The bank's face check needs no code: a pass verifies the
            # identity, and the face callback then reads the existing account back
            # and attaches it when the holder name matches. Offer that, with the
            # identity already entered, instead of a dead end whose promised
            # "support review" nobody was ever asked to do - and which reply 6
            # contradicted by asking for the same BVN again.
            if _send_identity_face_option(pa, user, msisdn, kind, digits, account_setup=True):
                _clear_actions(msisdn)
                reply(msisdn, f"Our partner bank already has an account for this {kind.upper()}. "
                              "Confirm it's you with the face check above and we'll link that "
                              "account to Zitch. No SMS code is needed.")
                return "face"
            _clear_actions(msisdn)
            _page_existing_customer(user, kind)
            reply(msisdn, "⚠️ Our partner bank already has an account for these details and we "
                          "couldn't link it automatically. Our support team has been alerted and "
                          "will contact you, so there's no need to retry.")
            return "fail"
        _clear_actions(msisdn)
        retry_hint = ""
        if res.get("transient"):
            _give_back_today(user, day_key)
            # Read by the sign-up form, which words its own page from it.
            pa.payload["bank_unavailable"] = True
            # Only the sign-up form stays open on a failure; the identity form closes.
            retry_hint = (" Nothing you entered was saved - tap *Next* on the form in a few "
                          "minutes to try again." if pa.payload.get("signup_bvn_form") else
                          " Nothing you entered was saved - reply *6* in a few minutes to try again.")
        reply(msisdn, f"⚠️ {res.get('message', 'Account setup failed - please try again later.')}"
                      + retry_hint)
        return "fail"
    if res.get("reused"):
        # The earlier request is still open: the bank sends nothing unless asked.
        bank_resend(user, str(res.get("tracking_id") or ""), bvn=using_bvn)
    pa.payload["tracking_id"] = str(res.get("tracking_id") or "")
    pa.payload["using_bvn"] = using_bvn
    _touch(pa, state="otp", payload=pa.payload)
    # The code completes account creation and is what name-matches the ID, so it
    # belongs on the secure screen too. Collecting the BVN privately and then
    # asking for the code that unlocks it in clear would be half a fix.
    if in_flow:
        # The BVN arrived through an open flow session: the code page is the
        # NEXT PAGE of that session, not a second flow message. Arm the state;
        # the caller renders the screen as the data_exchange response.
        pa.payload["id_kind"] = ACCOUNT_OTP
        pa.payload["flow_screen"] = IDENTITY_CHAIN
        _touch(pa, state=FLOW_ID_STATE, payload=pa.payload)
        reply(msisdn, f"📲 Our partner bank checked your {kind.upper()} and sent a code by SMS to the phone "
                      f"registered on it - enter that code on the next page of the secure form. "
                      "Finish this SMS step to create the account.")
        return "otp"
    if _send_account_otp_flow(pa):
        return reply(msisdn, f"📲 Our partner bank checked your {kind.upper()} and sent a code by SMS to the "
                             "phone registered on it. Enter that code on the secure form above "
                             "to finish. Reply *resend* only if you need the same code sent again.")
    reply(msisdn, f"📲 Our partner bank checked your {kind.upper()} and sent a code by SMS to the phone "
                  "registered on it. Enter that code here to finish, or reply *resend* to send it again.")


def _send_account_otp_flow(pa: PendingAction) -> bool:
    """Put the bank's SMS code on the masked screen. Like every other identity
    Flow here this does NOT fail closed - without Flows configured the code is
    entered in the chat, exactly as before."""
    if not flows_live():
        return False
    pa.payload["id_kind"] = ACCOUNT_OTP
    pa.payload["flow_screen"] = CODE_SCREEN   # 6-digit root; IDENTITY_SCREEN is 11/11 now
    _touch(pa, state=FLOW_ID_STATE, payload=pa.payload)
    res = send_flow(
        pa.msisdn, sign_identity_token(pa),
        header="Finish your account", body="Enter the code privately - it never appears in this chat.",
        screen=CODE_SCREEN,
        screen_data={"summary": ("Enter the code our partner bank sent to the phone registered on your "
                                 + ("BVN" if pa.payload.get("using_bvn") else "NIN")),
                     "label": "SMS code", "error": ""},
        cta="Enter securely",
    )
    if res.get("success"):
        return True
    _touch(pa, state="otp", payload=pa.payload)
    log.warning("wa_account_otp_flow_send_failed pa=%s detail=%r", pa.id,
                res.get("error_detail", ""))
    return False


def _send_identity_face_option(pa: PendingAction, user, msisdn: str,
                               kind: str, digits: str, *, account_setup: bool = False) -> bool:
    """Offer Wema hosted face as the alternative to a just-sent identity OTP.

    Shared by both rails that send one - account creation and the KYC ladder - so
    the escape from an undeliverable code exists wherever the code is sent, and the
    two cannot drift on how the session is bound or what the customer is told.

    The raw identity appears only inside the CTA URL sent through Meta's button
    payload, never as message text. The callback owns the verdict and uses Wema's
    correlationId to start the matching without-OTP Tier-1 account creation.
    """
    from utility.providers import partnership_new_business_allowed
    if (not partnership_new_business_allowed(user) or not _face_step_available()
            or wema_provider.face_verify_paused() or _face_account_setup_held(user)):
        return False
    from accounts.models import hash_identifier
    from accounts.views import (FACE_SESSION_TTL_MINUTES, _face_callback_url,
                                _identity_owned_by_another_user,
                                face_identity_error)
    from wallet.models import WemaFaceSession

    if _identity_owned_by_another_user(user, kind, digits):
        return False
    if face_identity_error(user, kind, digits):
        return False
    session = _face_session_for_link(user, kind, digits)
    if session is None:
        return False
    url = wema_provider.face_verification_url(
        kind, digits, _face_callback_url(session.state))
    result = send_cta_url(
        msisdn,
        ("🤳 *Face verification*\n\nOpen our partner bank's secure page to verify your "
         f"{kind.upper()} and create your account without SMS OTP." if account_setup else
         "🤳 *Face verification*\n\nOpen our partner bank's secure page to verify your "
         f"{kind.upper()} with a face check. No SMS code is needed. Return to WhatsApp when finished."
         if pa.payload.get("id_method") == "wema_face" else
         "🤳 *Can't receive the SMS?*\n\nThe code goes to the phone number registered "
         f"on your {kind.upper()}, which may not be the line you're using now - so a "
         "resend won't help. You can complete the same check on our partner bank's secure face "
         "page instead, with no SMS code at all. Use either option - not both."),
        url,
        cta="Open face verification",
        footer="Secured by your bank",
        allow_text_fallback=False,
    )
    if not result.get("success"):
        if not session.is_account_recovery:
            session.delete()
        return False
    log.info("wa_account_face_option_sent user=%s kind=%s session=%s verifier=%s",
             user.pk, id_type(kind), session.state[:8], urlparse(url).hostname or "unset")
    return True


def account_flow_otp(pa: PendingAction, code: str) -> tuple[str, str]:
    """The SMS code submitted through the Flow. ("retry", msg) to stay on the
    screen, ("done", msg) to close it - the chat carries the detail either way.

    Delegates to the same completion the chat path uses, so the two cannot drift
    on what a 400 means or on when the pending action is cleared.
    """
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return "done", RETIRED_SETUP_MESSAGE
    user, msisdn = pa.user, pa.msisdn
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if not code:
        return "retry", "Enter the code from the SMS."
    payload, status = wallet_views.complete_wema_provisioning(
        user, code, pa.payload.get("tracking_id", ""))
    if payload.get("success"):
        attempted_identity = "bvn" if pa.payload.get("using_bvn") else "nin"
        _send_account_details(msisdn, get_or_create_wallet(user),
                              intro="🎉 *Your Zitch account number is ready!*")
        # Wema Wallet Service OTP is phone-only. Account creation is complete
        # once Wema validates that code; do not add a parallel Resend/email OTP
        # that the bank will not validate.
        _clear_actions(msisdn)
        _kyc_continue_after_account(user, msisdn, attempted={attempted_identity})
        return "done", "Account created ✅ - see the chat for your account details."
    if payload.get("pending") or status == 202:
        # Wema has consumed and accepted the OTP, but can take a short time to
        # expose the NUBAN through GetPartnershipAccountDetails. Do not leave the
        # customer on a retry screen: this OTP is single-use. The provisioning
        # attempt remains available to the bank callback/reconciliation path.
        _clear_actions(msisdn)
        reply(msisdn, "⏳ Your identity was accepted. We’re creating your Zitch account and will message you as soon as it is ready.")
        return "done", "Identity accepted ✅ - account creation is in progress."
    if status == 400:   # expired / mismatched attempt: retrying the same code cannot help
        _clear_actions(msisdn)
        reply(msisdn, "⚠️ " + (payload.get("message") or "That didn't work.") + " Reply *6* to start again.")
        return "done", "That attempt expired - see the chat."
    return "retry", (payload.get("message") or "That code didn't work.")


def _kyc_continue_after_account(user, msisdn: str, *, attempted: set[str] | None = None) -> None:
    """Roll straight from account setup into whatever identity checks remain.

    Verification is meant to happen once, at signup, rather than being deferred
    to a "reply 8" the customer never sends - and by this point the expensive
    parts are already done: opening the NUBAN name-matched their BVN, and its
    SMS code proved the SIM. What is normally left is the email and the second
    ID. Nothing is re-asked: _kyc_outstanding skips anything already verified,
    so a customer who is fully verified sees this do nothing at all.
    """
    user.refresh_from_db()
    outstanding = _kyc_outstanding(user)
    if not outstanding:
        return None
    # Only roll in when every remaining step can actually run. A dead rail ends
    # the ladder with "we can't send SMS codes" - fine as an answer to someone
    # who asked to verify, but not as the last thing a customer reads after
    # their account number was minted successfully. They can still reply 8.
    if not all(_kyc_rail_ready(user, step) for step in outstanding):
        log.info("wa_kyc_rollin_skipped steps=%s - a rail is unavailable", ",".join(outstanding))
        return None
    return _start_kyc(user, msisdn, attempted=attempted)


def _kyc_rail_ready(user, step: str) -> bool:
    """Whether the channel this step needs is actually configured. The two ID
    steps always are: they fall back to the operator review queue."""
    if step == "phone":
        return bool(sms_live() or _kyc_test_code(user))
    if step == "email":
        return bool(email_live() or _kyc_test_code(user))
    return True


def _advance_add_account(pa: PendingAction, user, msisdn: str, text: str) -> None:
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return reply(msisdn, RETIRED_SETUP_MESSAGE)
    val = text.strip()
    if pa.state == FACE_ID_STATE and pa.payload.get("id_purpose") == "account_face":
        kind = "nin" if pa.payload.get("id_type") == "nin" else "bvn"
        digits = "".join(ch for ch in val if ch.isdigit())
        if len(digits) != 11:
            return reply(msisdn, f'Enter your 11-digit {kind.upper()} again, or reply "cancel".')
        reply(msisdn, "🔐 Got it." + _DELETE_TIP)
        if _send_identity_face_option(pa, user, msisdn, kind, digits, account_setup=True):
            _clear_actions(msisdn)
            return None
        return reply(msisdn, "Face verification is temporarily unavailable. Reply *6* to try again shortly.")
    if pa.state == "id_type":
        low = val.lower()
        if low in ("1", "bvn"):
            pa.payload["id_type"] = "bvn"
        elif low in ("2", "nin"):
            pa.payload["id_type"] = "nin"
        else:
            return reply(msisdn, "Reply *1* to use your BVN or *2* to use your NIN.")
        kind = pa.payload["id_type"]
        # Keep both legacy and current Flow keys in sync. The secure Flow may
        # be opened from this PendingAction after a prior BVN session; without
        # this explicit write, that stale id_kind can relabel a NIN challenge.
        pa.payload["id_kind"] = kind
        pa.state = "verification_method"
        pa.expires_at = _flow_deadline(pa.state)
        pa.save(update_fields=["payload", "state", "expires_at"])
        options = "*1* SMS OTP"
        if _face_step_available():
            options += "\n*2* Face verification"
        return reply(msisdn,
                     f"How should our partner bank verify your {kind.upper()} for the account?\n"
                     + options + "\n\nChoose a method to continue securely.")
    if pa.state == "verification_method":
        low = val.lower()
        if low in ("1", "sms", "otp", "sms otp"):
            pa.payload["verification_method"] = "sms"
        elif low in ("2", "face", "face verification"):
            if not _face_step_available() or wema_provider.face_verify_paused():
                return reply(msisdn, f"⚠️ {wema_provider.FACE_PAUSED_TEXT} Reply *1* to use SMS OTP.")
            pa.payload["verification_method"] = "face"
        else:
            return reply(msisdn, "Reply *1* for SMS OTP or *2* for Face verification.")
        kind = pa.payload.get("id_type", "bvn")
        pa.state = "bvn"
        pa.expires_at = _flow_deadline(pa.state)
        pa.save(update_fields=["payload", "state", "expires_at"])
        if _send_identity_flow(pa, kind, fallback_state="bvn"):
            return None
        if flows_live():
            _clear_actions(msisdn)
            return reply(msisdn, "⚠️ The secure entry screen didn't go through, so I won't ask for "
                                 "your ID number here in the chat. Reply *6* to try again in a "
                                 "moment, or contact Zitch support if it continues.")
        return reply(msisdn, f"Enter your 11-digit *{kind.upper()}*. It is used only to open your "
                             "account.\n\n_Delete your message afterwards (press and hold -> Delete -> "
                             "Delete for everyone) - WhatsApp only lets the sender do this._")
    if pa.state == "bvn":
        digits = "".join(ch for ch in val if ch.isdigit())
        if len(digits) != 11:
            return reply(msisdn, f"That should be exactly 11 digits. Enter your {pa.payload.get('id_type', 'BVN').upper()} again, or reply \"cancel\".")
        return _account_submit_identity(pa, user, msisdn, digits)
    if pa.state == "otp":
        if val.lower() in ("face", "face verification", "use face"):
            if not _face_step_available() or wema_provider.face_verify_paused():
                return reply(msisdn, f"⚠️ {wema_provider.FACE_PAUSED_TEXT} Use the SMS code or reply *resend*.")
            # The customer has explicitly said the SMS route is unusable. Do not
            # keep resending to the same BVN/NIN-registered line. Re-open secure
            # identity entry, then issue Wema's hosted face URL; the raw number is
            # never retained in PendingAction or repeated in chat.
            kind = "bvn" if pa.payload.get("using_bvn") else "nin"
            pa.payload.update({
                "id_type": kind,
                "id_kind": kind,
                "id_purpose": "account_face",
                "verification_method": "face",
            })
            pa.state = FACE_ID_STATE
            pa.expires_at = _flow_deadline(FACE_ID_STATE)
            pa.save(update_fields=["payload", "state", "expires_at"])
            if _send_identity_flow(pa, kind, fallback_state=FACE_ID_STATE):
                return reply(msisdn, "Use the secure form above to enter your ID again, then open the bank's face-verification page. Your ID will not appear in this chat.")
            if flows_live():
                _clear_actions(msisdn)
                return reply(msisdn, "⚠️ The secure face-verification form could not open. Reply *6* to try again in a moment.")
            return reply(msisdn, f"Enter your 11-digit {kind.upper()} again to use face verification instead of SMS.")
        if val.lower() == "resend":
            res = bank_resend(user, pa.payload.get("tracking_id", ""),
                              bvn=bool(pa.payload.get("using_bvn")))
            if res.get("success"):
                return reply(msisdn, "📲 Code re-sent - enter it here.")
            return reply(msisdn, "⚠️ " + (res.get("message") or "Couldn't resend the code - try again shortly."))
        # Same completion as the Flow path, so a 400 means the same thing and the
        # pending action is cleared at the same moment on both. Only the wording
        # of a retry differs: here there is a chat to say "or resend" in.
        status, message = account_flow_otp(pa, val)
        if status == "retry":
            return reply(msisdn, "⚠️ " + message
                         + ' Try again, reply *resend* for a new code, *face* to use face verification instead, or "cancel".')
        return None
    _clear_actions(msisdn)
    return send_menu(msisdn)


# --------------------------------------------------------------------------- #
# transfer (slot-filling state machine)
# --------------------------------------------------------------------------- #
def _blocked_from_spending(user, msisdn: str, *, biller: bool = False) -> bool:
    """Refuse to START a money flow for an account that cannot finish one.

    The authoritative gate has always been at debit time, under the wallet lock
    - money never actually left an unverified account. But gating only there
    walked a Tier-0 customer through amount, account, bank and the PIN screen
    before telling them no: the refusal came at the last step instead of the
    first, which reads as "I am able to transfer" right up until it isn't.
    Same rule, asked at the door.
    """
    from common.http import unverified_error

    def refusal():
        return bank_spend_error(user, Decimal("0"), biller=biller) or unverified_error(user)

    message = refusal()
    if message and not user.tier1_identity_verified:
        # "Verify your BVN" is no answer to a customer who did, under another
        # spelling of their name. Ask about the name instead.
        if _ask_bank_name(user, msisdn):
            return True
        message = refusal()
    if not message:
        return False
    _clear_actions(msisdn)
    reply(msisdn, message if message == DAILY_LIMIT_MESSAGE else f"🔒 {message}")
    return True


# --------------------------------------------------------------------------- #
# QR scan - read any bank's payment QR from a photo.
#
# WhatsApp gives no way to open the camera from a message: there is no API for it,
# and a Flow has no camera component at this Flow-JSON version. What WhatsApp DOES
# have is a camera one tap from the compose box, so the honest design is to ask for
# the photo rather than pretend to launch anything. Saying "tap 📎 -> Camera" is a
# real instruction; a button that silently does nothing would not be.
# --------------------------------------------------------------------------- #
#: How long a scanner link stays usable. Mirrors scan_views.SCAN_TTL_MINUTES; named
#: here so the chat copy and the server agree without importing at module load.
_SCAN_TTL = 15
QR_WAIT_STATE = "qr_photo"      # scanner link sent, waiting for a result
QR_AMOUNT_STATE = "qr_amount"   # code read, needs an amount before it can be paid


def _start_qr_scan(user, msisdn: str) -> None:
    if _blocked_from_spending(user, msisdn):
        return None
    _clear_actions(msisdn)
    PendingAction.objects.create(
        user=user, msisdn=msisdn, action_type="qr", state=QR_WAIT_STATE,
        payload={}, expires_at=_flow_deadline("idle"),
    )
    # A BUTTON that opens the camera, not an instruction to photograph something and
    # send it. WhatsApp cannot launch a camera from a message, but it opens URLs -
    # and a web page can open a camera. So the scanner is a page we host, and the
    # customer's next tap is the camera rather than four taps through the attachment
    # menu and a message they have to remember to send.
    from .scan_views import new_scan_session, scan_url

    session = new_scan_session(user, msisdn)
    sent = send_cta_url(
        msisdn,
        "📷 *Scan a payment code*\n\n"
        "Tap below to open your camera and point it at any bank's QR code. "
        "I'll read the account and amount off it.\n\n"
        "*Or just take a photo of the code here in the chat* and send it - "
        "I'll read that too.\n\n"
        f"_The link works for {_SCAN_TTL} minutes._",
        scan_url(session), cta="Open camera", footer="Zitch secure scanner")
    if sent.get("success"):
        return None
    # The interactive type was refused. The scanner link carries no secret and no
    # identity - only a single-use session id - so unlike the face link it is safe
    # to send as text, and a tappable link beats no scanner at all.
    return reply(msisdn, "📷 *Scan a payment code*\n\nOpen this to use your camera:\n"
                         f"{scan_url(session)}\n\n"
                         "Or photograph the code with the camera button in this chat "
                         "and send it - I'll read that too.")


def _qr_summary(intent: dict) -> str:
    """What we read off the code, as lines the customer can check against the poster
    in front of them. Every field is shown as found - a scanner that silently
    normalises what it read gives the customer nothing to compare."""
    rows = []
    if intent.get("merchant_name"):
        rows.append(("Merchant", intent["merchant_name"]))
    if intent.get("merchant_city"):
        rows.append(("Location", intent["merchant_city"]))
    if intent.get("account"):
        rows.append(("Account", intent["account"]))
    if intent.get("amount") is not None:
        rows.append(("Amount", f"₦{intent['amount']:,.2f}"))
    if intent.get("reference"):
        rows.append(("Reference", intent["reference"]))
    return "\n".join(f"{k}: {v}" for k, v in rows)


@in_chat()
def handle_scanned_qr(msisdn: str, intent: dict) -> None:
    """A decoded payment QR -> the next step in the chat.

    Reached only from the media path, which is why it takes the parsed intent
    rather than an image: decoding is the media layer's job and paying is this
    one's, and keeping the seam there means a malformed code can never reach the
    money paths at all.
    """
    link = active_link_for(msisdn)
    user = getattr(link, "user", None)
    if user is None:
        return reply(msisdn, "Link your Zitch account first to scan payment codes.")
    pa = PendingAction.objects.filter(msisdn=msisdn, action_type="qr").first()

    kind = intent.get("kind")
    if intent.get("corrupt"):
        # The checksum failed, so every field including the account number is
        # suspect. Never show a number we cannot vouch for - the customer would
        # read it back off the screen and believe it.
        return reply(msisdn, "⚠️ That code didn't scan cleanly - the photo may be blurred "
                             "or cut off. Take another photo of the whole code and send it again.")
    if kind == "other":
        return reply(msisdn, "🤔 That QR isn't a payment code - it doesn't contain an "
                             "account or a merchant. If you're paying someone, ask them for "
                             "their account number instead.")

    summary = _qr_summary(intent)
    if not intent.get("payable"):
        # A merchant QR that settles through the scheme rather than to a NUBAN.
        # It parsed perfectly; we simply cannot pay it, and saying which is which
        # is the difference between a limitation and a bug.
        _clear_actions(msisdn)
        return reply(msisdn, "📷 *Code read*\n" + (f"\n{summary}\n" if summary else "")
                             + "\nThis is a merchant code that settles through the QR scheme, "
                               "which Zitch doesn't support yet - so I can't pay it from here. "
                               "Ask for their account number and I'll send it as a transfer.")

    account = intent["account"]
    amount = intent.get("amount")
    if amount is None:
        if pa is None:
            pa = PendingAction.objects.create(
                user=user, msisdn=msisdn, action_type="qr", state=QR_AMOUNT_STATE,
                payload={}, expires_at=_flow_deadline("idle"))
        pa.payload["account"] = account
        _touch(pa, state=QR_AMOUNT_STATE, payload=pa.payload)
        return reply(msisdn, "📷 *Code read*\n" + (f"\n{summary}\n" if summary else "")
                             + "\nHow much would you like to send?")

    _clear_actions(msisdn)
    reply(msisdn, "📷 *Code read*\n" + (f"\n{summary}\n" if summary else ""))
    # Straight into the ordinary transfer: same name enquiry, same confirm card,
    # same PIN. A scanned code is a faster way to type an account number, never a
    # way to skip a step.
    if not _begin_bank_transfer(user, msisdn, amount, account, ""):
        reply(msisdn, "I couldn't work out which bank that account belongs to. "
                      "Reply *2* to send money and pick the bank yourself.")
    return None


def _advance_qr(pa: PendingAction, user, msisdn: str, text: str) -> None:
    """The amount for a scanned code that carried none (a static merchant poster)."""
    if pa.state == QR_WAIT_STATE:
        if _is_new_command(text):
            _clear_actions(msisdn)
            return handle_inbound(msisdn, text)
        # A photo sent into the chat still works - the media path decodes it the same
        # way - so this only answers someone who TYPED while the scanner is open.
        return reply(msisdn, "📷 Tap *Open camera* above to scan the code - "
                             'or send a photo of it. Reply "cancel" to stop.')
    amount = parse_amount(text)
    if amount is None or amount <= 0:
        return reply(msisdn, "Enter the amount to send, like *2500*.")
    account = str(pa.payload.get("account") or "")
    _clear_actions(msisdn)
    if not account:
        return reply(msisdn, "That code expired. Send the photo of the code again.")
    if not _begin_bank_transfer(user, msisdn, amount, account, ""):
        reply(msisdn, "I couldn't work out which bank that account belongs to. "
                      "Reply *2* to send money and pick the bank yourself.")
    return None


def _start_transfer(user, msisdn: str) -> None:
    if _blocked_from_spending(user, msisdn):
        return None
    _clear_actions(msisdn)
    # One private form (amount, account, searchable bank list) that chains into
    # the PIN screen with the recipient's resolved name - replacing the
    # question-by-question chat interrogation. The typed/AI path is untouched:
    # "send 2300 to Ada, opay, 91887..." still parses straight to a confirm.
    # The form's bank picker is a Dropdown bound to this array, and a Flow
    # Dropdown with an EMPTY data-source does not render - the customer gets a
    # blank panel with a spinner and no way forward but the X. An unseeded or
    # fully-deactivated Bank table is not hypothetical (a fresh environment, a
    # bad sync), and when it happens the chat interrogation below still works
    # perfectly well. So the emptiness decides which rung we open on, rather
    # than being discovered on the customer's screen.
    # A bank the customer ALREADY named in chat narrows the list to it, so the
    # form opens on their answer instead of asking the same question again. Only
    # ever a narrowing: `_bank_items` falls back to the full list when the name
    # matches nothing, so a misheard bank cannot strand someone on a list that
    # excludes theirs.
    named = _ai_bank.get("")
    banks = _bank_items(query=named)
    hint = ""
    if named:
        if len(banks) < len(_bank_items()):
            hint = (f'We matched "{named}" from your message. '
                    "Leave Bank blank to use the account number, or type the bank name.")
        else:
            hint = (f'I could not match "{named}" to a bank. '
                    "Type the bank name in the Bank field if the account number cannot identify it.")
    if not banks:
        log.warning("wa_transfer_form_skipped reason=no_active_banks")
    if flows_live() and banks and transfer_form_v2_live():
        # Release 3: the redesigned form. If it cannot be sent, the form below
        # (still published) is tried exactly as before this release.
        from .release3 import start_send_money

        if start_send_money(user, msisdn):
            return None
    if flows_live() and banks:
        pa = _new_flow(user, msisdn, "transfer", FLOW_FORM_STATE, {"pin_attempts": 0})
        res = send_flow(
            msisdn, sign_flow_token(pa),
            header="Send money", body="Fill in the details privately - we'll confirm the "
                                      "account name before anything moves.",
            # Every property the screen declares, including `hint`, which this
            # send has nothing to say into. Declared-but-absent is the mismatch
            # WhatsApp renders as "Couldn't load content" - the contract test in
            # test_flows caught this one before it left the branch, which is the
            # second time that test has paid for itself on this screen.
            screen=TRANSFER_FORM,
            screen_data={"banks": banks, "error": "", "hint": hint},
            cta="Send money",
        )
        if res.get("success"):
            return reply(msisdn, "💸 Tap *Send money* on the secure form above.")
        log.warning("wa_transfer_form_send_failed pa=%s detail=%r",
                    pa.id, res.get("error_detail", ""))
        _clear_actions(msisdn)
    # Through _new_flow like every other money flow, not a hand-rolled create:
    # this fallback was the one narratable action born outside it, so an AI
    # message whose transfer details were incomplete ("send 5k for rent") lost
    # the narration on its way into the guided path.
    _new_flow(user, msisdn, "transfer", "amount", {"pin_attempts": 0})
    reply(msisdn, "How much would you like to send? (e.g. 5000 or 5k)")


#: Words that name a DIFFERENT thing to do. Deliberately narrower than
#: _is_new_command: these are checked in states where free text is a legitimate
#: answer (a bank name, a meter number), so "Zenit" mistyped must re-prompt while
#: "500 airtime for me" must not.
_INTENT_WORDS = (
    "balance", "send", "transfer", "airtime", "data", "bill", "electricity",
    "light", "cable", "dstv", "gotv", "startimes", "tv", "convert", "exam",
    "waec", "neco", "jamb", "nabteb", "statement", "history", "transactions",
    "loan", "savings", "card", "scan", "qr", "verify", "kyc", "menu", "help",
    "account details", "add money", "fund", "top up", "topup", "betting", "bet",
)


#: Intent words matched as WHOLE words only. Short or common tokens ("glo",
#: "pay", "buy") would hit bank and person names as substrings ("Globus",
#: "Payne"), so they live here rather than in _INTENT_WORDS.
_INTENT_WORDS_WHOLE = re.compile(
    r"\b(recharge|electric|nepa|phcn|disco|"
    r"mtn|glo|airtel|9mobile|etisalat|vtu|subscribe|subscription|renew|"
    r"buy|pay|withdraw)\b"
)


def _names_another_intent(text: str) -> bool:
    """Whether this message asks for something OTHER than what we are waiting for.

    Used at the dead ends - the branches that could only say "that isn't a plan
    number, try again". A customer who has moved on says so in words, and repeating
    the prompt at them is the channel refusing to listen: in one production thread
    "500 airtime for me" was answered twice with "Reply with a plan number from the
    list", because the plan picker had no way to notice it was no longer wanted.

    Requires an intent WORD rather than reusing _is_new_command, which treats any
    alphabetic text as a new instruction. That rule is right while a Flow is open
    (there is nothing to type) and wrong here, where free text is often the answer:
    a half-typed bank name would cancel the transfer it was meant for.
    """
    from .money_questions import read_question

    low = (text or "").strip().lower()
    return (any(word in low for word in _INTENT_WORDS) or bool(_INTENT_WORDS_WHOLE.search(low))
            or _wants_own_number(text) or read_question(text) is not None)


def _wants_own_number(text: str) -> bool:
    """The whole message asks for the customer's own account number. Never part of
    one: "send it to my account number" is a payment."""
    return (text or "").strip().lower() in _OWN_NUMBER or understanding.asks_own_account(text)


def _reroute_or_reprompt(pa, msisdn: str, text: str, prompt) -> None:
    """Either start what they actually asked for, or repeat the prompt.

    The cancellation is explicit - "Okay, leaving that" - because silently
    replacing one half-finished money action with another is its own way to lose
    somebody. Nothing here has moved money: these states are all pre-PIN.

    `prompt` is the line to repeat, or a callable that re-asks (a step whose
    question is a tap-to-pick list rather than a line).
    """
    if _names_another_intent(text):
        _clear_actions(msisdn)
        reply(msisdn, "Okay - leaving that. Starting the new one.")
        return handle_inbound(msisdn, text)
    if callable(prompt):
        return prompt()
    return reply(msisdn, prompt)


def _is_new_command(text: str) -> bool:
    """Whether this message plainly starts something else.

    A keyword list was too narrow: "i want to create a new pin" is unmistakably a
    new request and matched nothing, so the customer was answered with "tap the
    secure screen" - the very stonewalling the escape hatch exists to prevent.

    While a Flow is open the customer has nothing to type in chat: the PIN goes
    in the Flow. So anything that is not digits is a new instruction. Digits stay
    excluded because a mistyped confirmation code must not cancel the payment it
    was meant for.
    """
    low = (text or "").strip().lower()
    if not low:
        return False
    if any(ch.isdigit() for ch in low) and not any(ch.isalpha() for ch in low):
        return False        # digits only - far more likely a code than a request
    if _is_acknowledgement(low):
        return False        # "ok", "done" - agreeing with the open card, not leaving it
    return True


#: Asking for the payment on the open card to go ahead.
_PROCEED_RE = re.compile(
    r"\b(send|sned|snd|pay|proceed|continue|go\s*ahead|process|complete|finish|"
    r"approve|confirm|transfer|execute|do\s+it|do\s+am|run\s+it|make\s+(?:the\s+)?payment)\b")
#: Calling it off, or saying the details on the card are wrong.
_CANCEL_RE = re.compile(
    r"\b(cancel|stop|abort|halt|don'?t|do\s+not|dont|never\s*mind|nevermind|"
    r"wrong|mistake|mistaken|error|incorrect|not\s+(?:this|that|it|correct|right)|"
    r"no+|nope)\b")
#: "to <someone>" that still means the payment on the card.
_SAME_TARGET_RE = re.compile(
    r"\bto\s+(?:it|them|him|her|that|this|the\s+(?:account|same|person|merchant|"
    r"seller|vendor|shop|store)|paystack|same)\b")


def _pending_reply_kind(text: str) -> str:
    """What a message typed under an open payment card asks for.

    "proceed" - send THIS payment ("send the money", "go ahead", "process it").
    "cancel"  - stop, or the details are wrong.
    "new"     - a payment to someone else by name ("send money to Ada").
    ""        - anything else; a new account number or amount is a different
                payment, decided by the caller.

    Anything with a digit in it carries new details (an account, an amount), so
    it is never read as proceed or cancel.
    """
    low = re.sub(r"\s+", " ", (text or "").strip().lower())
    if not low or any(ch.isdigit() for ch in low):
        return ""
    if _CANCEL_RE.search(low):
        return "cancel"
    if not _PROCEED_RE.search(low):
        return ""
    # "send money to Ada" names someone else: a new payment, not this one.
    if re.search(r"\bto\s+\w", low) and not _SAME_TARGET_RE.search(low):
        return "new"
    return "proceed"


#: Words that only acknowledge. Typed with a card open they mean "got it", and
#: reading them as a new instruction silently dropped the payment being agreed to.
_ACK_WORDS = frozenset((
    "ok", "okay", "okey", "oki", "okk", "k", "kk", "yes", "yeah", "yea", "yep", "yup",
    "ya", "sure", "done", "alright", "all", "right", "fine", "thanks", "thank", "you",
    "thx", "cool", "great", "noted", "got", "it", "good", "nice", "seen", "sharp",
))


def _is_acknowledgement(text: str) -> bool:
    """A bare "ok" / "yes" / "done, thanks" (or an emoji alone): every word an
    acknowledgement, nothing that names something to do."""
    # Any script's letters are words: dropping them made a whole message look empty.
    words = re.findall(r"[^\W\d_]+", (text or "").lower())
    return len(words) <= 4 and all(word in _ACK_WORDS for word in words)


#: What to tell someone who has just put a secret in their own chat history.
#: WhatsApp has no view-once for text and lets only the SENDER delete, so this
#: is the only remedy that exists - and it is worth more than a refusal to read.
_DELETE_TIP = ("\n\n_Please delete your message (press and hold -> Delete -> Delete for "
               "everyone) - WhatsApp only lets the sender do this._")


def _identity_fallback_state(pa: PendingAction) -> str:
    """The chat state an armed identity step answers in when its value arrives
    in the thread rather than the Flow - the same state `_send_identity_flow`
    falls back to when the dispatch itself fails."""
    kind = str(pa.payload.get("id_kind", "bvn")).lower()
    if kind == ACCOUNT_OTP:
        return "otp"
    if kind == "email":
        return "email" if pa.payload.get("id_step") == "code" else "email_address"
    return str(pa.payload.get("id_fallback_state") or kind)


def _identity_answer_typed(pa: PendingAction, text: str) -> bool:
    """Whether this message IS the value the open identity step is waiting for.

    Shape-checked per step rather than "anything that isn't a command": an
    11-digit BVN and a 6-digit code are unmistakable, and an email address is
    the one step whose answer contains letters - so it has to be recognised
    before the new-instruction escape hatch, which would otherwise read it as a
    change of subject.
    """
    kind = str(pa.payload.get("id_kind", "bvn")).lower()
    val = (text or "").strip()
    if kind == "email" and pa.payload.get("id_step") != "code":
        return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", val))
    if any(ch.isalpha() for ch in val):
        return False
    digits = re.sub(r"\D", "", val)
    if not digits:
        return False
    # 11 for the identity number itself; 6 for every code that follows one.
    wanted = 11 if (kind in ("bvn", "nin") and not pa.payload.get("id_otp_hash")) else 6
    return len(digits) == wanted


def _accept_identity_in_chat(pa: PendingAction, user, msisdn: str, text: str) -> None:
    """Process an identity answer that was typed into the chat with its Flow open.

    Every branch here routes into the SAME function the chat fallback uses, so
    the two entry points cannot drift on validation, on attempt budgets, or on
    what a failure does to the pending action.
    """
    kind = str(pa.payload.get("id_kind", "bvn")).lower()
    val = text.strip()
    secret = not (kind == "email" and pa.payload.get("id_step") != "code")

    # The identity challenge code (the SMS that name-matches a BVN/NIN). It has
    # no chat state at all - it is only ever armed on a deploy with Flows live -
    # so it is checked here, mirroring flows._submit_identity_otp exactly.
    if kind not in (ACCOUNT_OTP, "email") and pa.payload.get("id_otp_hash"):
        status, message = kyc_flow_identity_otp(pa, val)
        if status == "retry":
            return reply(msisdn, "⚠️ " + message)
        reply(msisdn, message + (_DELETE_TIP if secret else ""))
        return None if status == "stop" else _kyc_next(pa, pa.user, msisdn)

    _touch(pa, state=_identity_fallback_state(pa), payload=pa.payload)
    if secret:
        reply(msisdn, "🔐 Got it - I'll use what you typed." + _DELETE_TIP)
    handler = _advance_add_account if pa.action_type == "add_account" else _advance_kyc
    return handler(pa, user, msisdn, val)


#: Words that only restate what the open form is for, so they never read as
#: "the customer has moved on" while that form is open.
_FORM_OWN_WORDS = {
    "vtu": re.compile(r"\b(airtime|data|recharge|vtu|buy|top\s*up|topup|mtn|glo|airtel|"
                      r"9mobile|etisalat|for|me|my|number|line|self|myself)\b"),
    "transfer": re.compile(r"\b(send|transfer|pay|to|money|account|acct|bank)\b"),
}
#: Typed pieces kept while a form is open. Enough for "amount, number, bank".
_FORM_TYPED_MAX = 4
#: What people write around an amount and a name: "abeg send me 5k naira to ada".
_FORM_NAME_FILLER = frozenset(
    "please pls plz kindly abeg can could you i want help me send pay transfer trf move "
    "money naira to give".split())


def _named_beside_form(joined: str) -> tuple[str, str]:
    """(who, what for) in what was typed beside the send-money form, once its amount
    has been read: "send 5k to ada for rent" is ("ada", "rent"). ("", "") when it
    names nobody: only an amount, an account number, or a bank waiting for one."""
    from .flows import clean_narration
    from .people import names_a_bank

    if re.search(r"\d{10,}", joined):
        return "", ""
    words = [w for w in joined.split() if parse_amount(w) is None]
    low = [w.lower() for w in words]
    cut = low.index("for") if "for" in low else len(words)
    who = " ".join(w for w in words[:cut] if w.lower() not in _FORM_NAME_FILLER).strip(" .,!")
    if not who or names_a_bank(who):
        return "", ""
    return who, clean_narration(" ".join(words[cut + 1:]))


def _typed_beside_form(pa: PendingAction, user, msisdn: str, text: str) -> None:
    """A message typed while the send-money or airtime/data form is open.

    The card says "tap the form, or type it here". 5 Dec 2026 audit: the
    customer who took the second option and answered piece by piece ("500",
    then "me"; "5000", then "0123456789", then "gtb") was refused the digits
    and then dropped to "Sorry, I didn't get that" with the menu on the first
    word. The pieces are now kept and read together, as one chat instruction:
    once they make a purchase or a transfer it starts in the chat (the form
    has moved no money, so it is simply replaced); until then the reply says
    what is still needed. Only a message that names something else leaves.
    """
    vtu = pa.state == FLOW_VTU_STATE
    low = (text or "").strip().lower()
    if not low:
        return None
    rest = _FORM_OWN_WORDS["vtu" if vtu else "transfer"].sub(" ", low)
    leaving = (
        low in ("menu", "help", "back", "account details", "my account")
        or (low in ("hi", "hello", "start") and not _SPOKEN.get())
        or _wants_own_number(text)
        or _names_another_intent(rest)
        or len(rest.split()) >= 5
    )
    if leaving:
        _clear_actions(msisdn)
        reply(msisdn, "Okay - leaving that " + ("purchase." if vtu else "transfer."))
        return handle_inbound(msisdn, text)

    typed = [str(t) for t in (pa.payload.get("typed") or [])][-(_FORM_TYPED_MAX - 1):] + [text.strip()[:80]]
    joined = " ".join(typed)
    if vtu:
        kind = "data" if str(pa.payload.get("vtu_kind") or pa.action_type) == "data" else "airtime"
        own = _own_phone(user) or ""
        reading = re.sub(r"\b(me|myself|my\s+(?:number|line|phone)|self)\b", own or r"\g<0>",
                         joined, flags=re.I)
        if kind not in reading.lower():
            reading = f"{kind} {reading}"
        intent = vas_text_intent(reading)
        if intent and intent["input"].get("phone") is None and own:
            intent["input"]["phone"] = own
        if intent:
            _clear_actions(msisdn)
            if dispatch_intent(user, msisdn, intent, reading):
                _record_intent(msisdn, intent)
                return None
            return reply(msisdn, "Sorry, I couldn't start that. Reply \"airtime\" to try again.")
        pa.payload["typed"] = typed
        _touch(pa, payload=pa.payload)
        if rest == low and not re.search(r"\d", low):
            note(unclear=True)
        what = "plan" if kind == "data" else "amount"
        return reply(msisdn, f"📱 Got it. Tell me the {what} and the phone number "
                             f"(or \"me\") - e.g. \"{'data for 08166938327' if kind == 'data' else '500 for me'}\" - "
                             "or use the secure *Airtime & data* form above. Reply \"cancel\" to stop.")

    # "send 2k to bola", then "send 5k to ada": the second is an instruction of its
    # own, not one more piece of the first.
    whole = low if parse_amount(low.split()[0]) is None else f"send {low}"
    named = _named_send(whole) is not None and not re.search(r"\d{10,}", joined)
    if named:
        typed = typed[-1:]
        joined = typed[0]
    reading = f"send {joined}"
    acct, amount = _paste_parts(reading)
    if acct:
        form_id = pa.pk
        if _start_transfer_from_paste(user, msisdn, reading, last_resort=True):
            PendingAction.objects.filter(pk=form_id).delete()
            return None
    from .people import names_a_bank

    who, purpose = _named_beside_form(joined) if amount is not None else ("", "")
    if who:
        # "send 5k to Ada" is the card's own example, and paid Ada when the card
        # was not open; beside it, it was answered with "Now send the 10-digit
        # account number" (Dec 2026). Someone they have paid is paid the same way
        # here: the bank's name check and the PIN on the confirm card still follow.
        form_id = pa.pk
        token = _ai_narration.set(purpose)
        try:
            if _pay_named(user, msisdn, amount, who):
                PendingAction.objects.filter(pk=form_id).delete()
                return None
        finally:
            _ai_narration.reset(token)
    # A name alone can be an answer: only a second empty message running is flagged.
    idle = not (named or re.search(r"\d", low) or low.startswith("to ") or names_a_bank(low))
    if idle and pa.payload.get("idle"):
        note(unclear=True)
    pa.payload.update(typed=typed, idle=idle)
    _touch(pa, payload=pa.payload)
    if who and named:
        name = "your" + who.lower()[2:] if who.lower().startswith("my ") else who.title()
        return reply(msisdn, f"💸 I don't have an account for *{name}* yet. Send the 10-digit "
                             "account number and the bank - e.g. \"0123456789 GTBank\" - or fill the "
                             "secure *Send money* form above. Reply \"cancel\" to stop.")
    need = []
    if not acct:
        need.append("the 10-digit account number")
    if amount is None:
        need.append("the amount")
    if acct and amount is not None:
        need.append("the bank")
    return reply(msisdn, "💸 Got it. Now send " + " and ".join(need)
                 + " - e.g. \"5000 to 0123456789 GTBank\" - or fill the secure *Send money* "
                   "form above. Reply \"cancel\" to stop.")


#: Asking for the PIN reset code again: "resend", "send me the code again", "I
#: did not get SMS", "I haven't received the code", "no code". Not "send 5k to
#: Ada again", which is a payment.
_NEW_CODE_RE = re.compile(
    r"\bre-?send\b|\bsend(?:\s+(?:it|me|the|a|new|that|code|sms|otp|text))*\s+again\b"
    r"|\b(?:new|another)\s+code\b"
    r"|(?:n[o']?t|never)\s+(?:yet\s+)?(?:get|got|gotten|receive|received)\b"
    r"|\bno\s+(?:sms|code|text)\b|\bnot\s+(?:received|delivered)\b")


#: Under the identity re-check card ("unlock"): there is no payment, and the
#: card's button is "Verify identity" (see _send_pin_flow).
_UNLOCK_WAITING = ("🔐 Please confirm it's you first. Tap *Verify identity* on the secure "
                   "screen I sent to enter your PIN - it stays private and never appears in "
                   "this chat.\n\nReply \"cancel\" to stop.")


#: Under an open payment card.
_CARD_WAITING = ("🔐 Your payment is still waiting. Tap *Use PIN* on the secure screen I sent to "
                 "enter your PIN - it stays private and never appears in this chat.\n\n"
                 "Reply \"cancel\" to drop it, or send different account details to pay "
                 "someone else.")


_CHANGE_THE_AMOUNT = ("🔐 Your payment is still waiting. To change the amount, type it like *3k* or "
                      "*₦3,000*.")


_RESET_CARD_NOT_SENT = ("🔐 I couldn't send the secure screen again just now. Use the one "
                        "I sent earlier, or reply *reset pin* to start again.")


def _typed_beside_pin_reset(pa: PendingAction, user, msisdn: str, text: str) -> None:
    """A message typed while the PIN reset card is open.

    This used to get the payment card's replies. A customer who typed the SMS
    code into the chat was told "Your payment is still waiting. Tap *Use PIN*" -
    there is no payment, and the card's button is "Reset PIN". "continue" re-sent
    a payment card that skipped the code page, and "I did not get SMS" was read
    as a new request: "leaving that payment unconfirmed", then Report a problem.
    """
    low = (text or "").strip().lower()
    if _NEW_CODE_RE.search(low) or low in ("reset pin", "forgot pin", "change pin", "new pin"):
        # A new code goes out the way the first one did: through the reset
        # itself, with its identity and SMS checks - not a second sender.
        return _start_pin_reset(user, msisdn)
    intent = _pending_reply_kind(text)
    if intent == "proceed":
        if _send_pin_reset_card(pa, user, msisdn):
            return reply(msisdn, "🔐 I've sent the secure screen again - tap it to carry on.")
        return reply(msisdn, _RESET_CARD_NOT_SENT)
    if intent == "cancel":
        _clear_actions(msisdn)
        return reply(msisdn, "Okay - I've cancelled the PIN reset. Nothing was changed.")
    if intent == "new" or _is_new_command(text):
        _clear_actions(msisdn)
        reply(msisdn, "Okay - leaving the PIN reset. Nothing was changed.")
        return handle_inbound(msisdn, text)
    cta = pa.payload.get("card_cta") or "Reset PIN"
    if pa.payload.get("pin_reset_otp_hash"):
        return reply(msisdn, f"🔐 Enter the SMS code on the secure screen, not in this chat - "
                             f"tap *{cta}* on the card I sent.\n\nReply *resend* if the code "
                             "didn't arrive, or \"cancel\" to stop.")
    return reply(msisdn, f"🔐 Your PIN reset is still open. Tap *{cta}* on the secure screen I "
                         "sent to choose your new PIN - it never appears in this chat.\n\n"
                         "Reply \"cancel\" to stop.")


def _card_due(msisdn: str) -> bool:
    """Whether a card may go out again for a PIN typed in the chat. One each 30
    seconds: someone typing it over and over is shown the card already there."""
    try:
        return bool(cache.add(_card_due_key(msisdn), True, 30))
    except Exception:  # noqa: BLE001 - a card too many beats no card
        return True


def _card_due_key(msisdn: str) -> str:
    return "wa:code-card:" + opaque_cache_identifier("wa-code-card", msisdn)


def _again_with_warning(msisdn: str, warning: str, button: str, send) -> bool:
    """Put the warning on top of the card that is waiting, and send that card
    again with `send(lead)`. False when it could not be sent."""
    if not _card_due(msisdn):
        reply(msisdn, f"{warning}\n\nTap *{button}* on the card above.")
        return True
    if send(warning):
        return True
    _card_not_sent(msisdn)
    return False


def _card_not_sent(msisdn: str) -> None:
    """The card _card_due allowed did not go, so the next one need not wait."""
    try:
        cache.delete(_card_due_key(msisdn))
    except Exception:  # noqa: BLE001
        pass


def _resend_pin_card(pa: PendingAction, user, msisdn: str, warning: str = "") -> None:
    """Send the open payment's card (or the "confirm it's you" one) again, with
    `warning` on top when a PIN was typed in the chat.

    The row is read again under a lock first. The PIN can pass on another card, or
    in another worker, while this message is being read, and only a payment still
    waiting for it is asked for it."""
    with db_transaction.atomic():
        live = PendingAction.objects.select_for_update().filter(pk=pa.pk).first()
    unlock = pa.action_type == "unlock"
    if live is not None and live.state == FLOW_PIN_STATE:
        if warning:
            if _again_with_warning(msisdn, warning, "Verify identity" if unlock else "Use PIN",
                                   lambda lead: _send_pin_flow(live, user, lead)):
                return None
        elif _send_pin_flow(live, user):
            return None
    now = PendingAction.objects.filter(pk=pa.pk).first()
    if now is None:
        # Over, or funds no longer cover it: already explained.
        return reply(msisdn, warning) if warning else None
    if now.state == EXECUTING_STATE:
        answer = PAYMENT_GOING_THROUGH
    else:
        answer = _UNLOCK_WAITING if unlock else _confirm_prompt(now)
    return reply(msisdn, f"{warning}\n\n{answer}" if warning else answer)


#: Steps that ask for a code in the chat itself. "otp is 482915" there is the answer.
_CODE_IN_CHAT = {"kyc": ("phone", "email", "email_address", "bvn", "nin"),
                 "add_account": ("otp", "bvn")}


def _code_typed(user, msisdn: str, said: str) -> str | None:
    """A PIN or code typed in the chat. Warns once, briefly, and brings back the
    step that needed it.

    None when that answered the message. Otherwise what is left to handle: the
    message without its PIN, the message as it was when it holds none, or "" for a
    PIN alone with nothing open."""
    in_words = said_in_numbers(said)
    if not in_words and not carries_code(said, form_open=True):
        return said
    pa = _current_action(msisdn)
    in_words = in_words and pa is not None and pa.state == FLOW_PIN_STATE
    app_only = pa is not None and bool(pa.payload.get("app_approval_only"))
    if pa is not None and (is_retired_setup(pa) or pa.state in (EXECUTING_STATE, FLOW_ID_STATE)
                           or pa.state in _CODE_IN_CHAT.get(pa.action_type, ())
                           or (pa.state == "pin" and not app_only)):
        return code_alone(said) or said
    waiting = pa is not None and (pa.state == FLOW_PIN_STATE or app_only)
    kind = "bare" if in_words else carries_code(said, form_open=waiting)
    if not kind or (kind == "bare" and pa is not None and not waiting):
        return said             # beside a question or a form, a number is an answer
    # Said in words, it is looked for a cancel and nothing else: the payment stays.
    left = (without_code(said, form_open=waiting) if not in_words
            else "cancel it" if answers.calls_it_off(pa, said) else "")
    if (waiting or pa is None) and carries_code(left):
        left = without_code(left)
    again = (not left or _pending_reply_kind(left) == "proceed"
             or (_is_acknowledgement(left) and not re.search(r"\d", left)))
    if kind == "line" and not again:
        return said             # pasted bank details, their amount on the last line
    if asks_pin_reset(said):
        left, again = "reset pin", waiting and pa.action_type == "setpin"
    if waiting and again:
        if app_only:
            reply(msisdn, f"{PIN_IN_CHAT}\n\n{_confirm_prompt(pa)}")
        elif pa.action_type != "setpin":
            _resend_pin_card(pa, user, msisdn, PIN_IN_CHAT)
        else:
            # The same card and the same SMS code: starting the reset over would
            # send another SMS and kill the code they are holding.
            coded = bool(pa.payload.get("pin_reset_otp_hash"))
            warning = PIN_OR_CODE_IN_CHAT if coded else PIN_IN_CHAT
            button = pa.payload.get("card_cta") or "Reset PIN"      # the card they have
            if not _again_with_warning(msisdn, warning, button,
                                       lambda lead: _send_pin_reset_card(pa, user, msisdn, lead)):
                reply(msisdn, f"{warning}\n\n{_RESET_CARD_NOT_SENT}")
        return None
    if left:
        reply(msisdn, PIN_IN_CHAT)
        return left
    if pa is None:
        return ""               # handle_inbound answers: something may just have expired
    reply(msisdn, f"{PIN_IN_CHAT}\n\nPlease carry on from the last step, or reply *cancel* to stop.")
    return None


def _drop_pin_card(pa: PendingAction, msisdn: str, said: str) -> bool:
    """Leave the open payment and say so - unless its PIN has just passed. Then it
    is not dropped, and never called dropped: the customer would pay again. False
    while it is still on its way."""
    closed = _close(pa)
    _clear_actions(msisdn)
    if not closed and pa.action_type != "unlock":
        said = _why_not_closed(pa)
    reply(msisdn, said)
    return said != PAYMENT_GOING_THROUGH


def _advance(pa: PendingAction, user, msisdn: str, text: str) -> None:
    if is_retired_setup(pa):
        PendingAction.objects.filter(pk=pa.pk).delete()
        return reply(msisdn, RETIRED_SETUP_MESSAGE)
    if pa.action_type == "clarify":
        return _answer_question(pa, user, msisdn, text)
    if pa.state == EXECUTING_STATE:
        # Authorised and in the worker's hands. Every other branch below can end
        # in _clear_actions, and clearing THIS row would delete a payment the
        # customer has already confirmed and been told is on its way - so it is
        # answered here and nowhere else.
        return reply(msisdn, "⏳ Your payment is going through - I'll send the receipt "
                             "here as soon as it lands.")
    if ((pa.state == FLOW_PIN_STATE or pa.payload.get("app_approval_only"))
            and understanding.not_following(text)):
        # Lost, not saying no: "don't" in it would cancel the payment.
        if pa.payload.get("app_approval_only"):
            return reply(msisdn, _confirm_prompt(pa))
        return answers._card_waiting(pa, msisdn)
    if pa.state == FLOW_FORM_STATE:
        # The transfer form is open. Same escape hatch as the PIN screen below:
        # an unsubmitted form has moved no money, so a clear new instruction
        # replaces it rather than trapping the customer in "fill the form".
        #
        # This branch previously sat in _confirm_prompt(pa) - a string builder
        # with no `text` or `msisdn` in scope - where it was dead code one
        # routing change away from a NameError.
        return _typed_beside_form(pa, user, msisdn, text)
    if pa.state == FLOW_VTU_STATE:
        # The airtime/data form. Same escape hatch as the transfer form: nothing
        # has been bought, so a clear new instruction replaces it rather than
        # trapping the customer in "fill the form".
        return _typed_beside_form(pa, user, msisdn, text)
    if pa.state == FLOW_BILL_STATE:
        # The secure bill form is open; the chat sub-menu stays usable beside it.
        from .release2 import advance_bill_chat

        return advance_bill_chat(pa, user, msisdn, text)
    if pa.state == FLOW_PIN_STATE:
        # A secure PIN Flow is open: the PIN is entered there, never in chat.
        #
        # But a customer who has moved on has moved on. Repeating "tap the secure
        # screen" at every message traps them: asking for a balance, then an
        # account number, then a different transfer all answered with the same
        # line and no way forward but a word they were never told first. An
        # unconfirmed payment has moved no money, so a clear new instruction
        # simply replaces it.
        #
        # But "send the money" under the card is not moving on - it is asking for
        # THIS payment. On 17 Nov 2026 it was read as a new instruction, the
        # payment was dropped ("leaving that payment unconfirmed") and the
        # customer was asked for the details they had just given. Only a cancel
        # or a correction, or a different payment, replaces the card.
        if pa.action_type == "setpin":
            return _typed_beside_pin_reset(pa, user, msisdn, text)
        unlock = pa.action_type == "unlock"
        if pa.action_type == "transfer" and (amount := _changed_amount(text)) is not None:
            return _reopen_transfer(pa, user, msisdn, amount)
        intent = _pending_reply_kind(text)
        if _amount_answer(text) is not None and not _NAIRA_MARK.search(text):
            # "make it 3000", "it is 1234": a plain number here may be a PIN, so it
            # neither changes the payment nor drops it.
            changing = pa.action_type == "transfer" and _CHANGES_IT.search(text)
            return reply(msisdn, _CHANGE_THE_AMOUNT if changing
                         else _UNLOCK_WAITING if unlock else _CARD_WAITING)
        other = _names_another_intent(text)
        if (pa.action_type == "transfer" and not intent and not other
                and _CHANGES_IT.search(text) and _SPELT_AMOUNT.search(text)):
            return reply(msisdn, _CHANGE_THE_AMOUNT)    # "make it three thousand"
        if (_GREETING_RE.fullmatch(text.strip().lower()) or understanding.is_greeting(text)
                or (_SPOKEN.get() and not intent and not other and len(text.split()) <= 2)):
            # "Good morning", or "Manu" heard in a voice note, more likely a word
            # misheard than a new request: this payment is not dropped for either.
            return reply(msisdn, _UNLOCK_WAITING if unlock else _CARD_WAITING)
        if intent == "proceed":
            return _resend_pin_card(pa, user, msisdn)
        if intent == "cancel":
            _drop_pin_card(pa, msisdn, "Okay - cancelled. Nothing was changed." if unlock
                           else "Okay - I've cancelled that payment. Nothing was sent.")
            return None
        if intent == "new" or _is_new_command(text):
            # A different payment (another account number, amount or person),
            # or a different request altogether.
            if not _drop_pin_card(pa, msisdn, "Okay - leaving that." if unlock
                                  else "Okay - leaving that payment unconfirmed."):
                return None
            return handle_inbound(msisdn, text)
        return reply(msisdn, _UNLOCK_WAITING if unlock else _CARD_WAITING)
    if pa.state == FLOW_ID_STATE:
        # Identity Flow open. Three different things arrive here and only one of
        # them used to get an answer.
        kind = str(pa.payload.get("id_kind", "bvn")).lower()
        low = text.strip().lower()
        if kind == ACCOUNT_OTP and low in ("face", "face verification", "use face"):
            _touch(pa, state="otp", payload=pa.payload)
            return _advance_add_account(pa, user, msisdn, text)
        if low == "resend":
            if kind == ACCOUNT_OTP:
                res = bank_resend(user, pa.payload.get("tracking_id", ""),
                                  bvn=bool(pa.payload.get("using_bvn")))
                if res.get("success"):
                    return reply(msisdn, "📲 Code re-sent - enter it on the secure screen.")
                return reply(msisdn, "⚠️ " + (res.get("message")
                                              or "Couldn't resend the code - try again shortly."))
            if kind == "email" and pa.payload.get("id_step") == "code":
                # An expired code with no way to ask for another would strand the
                # customer inside a dead Flow.
                return _kyc_send_email_code(pa, user, msisdn)
            # No code to re-send at this step. Answered rather than falling
            # through: "resend" is plainly about the step in progress, and the
            # new-instruction hatch below would read it as abandoning it.
            return reply(msisdn, "There's no code to re-send at this step - "
                                 "enter what I asked for above, or reply \"cancel\".")
        if _identity_answer_typed(pa, text):
            # They typed it into the chat anyway. Refusing to READ it does not
            # un-send it: the number is already in the customer's own history,
            # and answering "use the secure screen" adds a dead end on top of an
            # exposure that has already happened - the loop in the screenshot,
            # where the same line came back to three different messages. So the
            # value is processed exactly as the no-Flows fallback processes it,
            # and the reply says how to delete the message.
            return _accept_identity_in_chat(pa, user, msisdn, text)
        if _is_new_command(text):
            # The same escape hatch the PIN screen and the transfer form have,
            # and missing here for no reason: an unfinished verification has
            # changed nothing, so "send 500 to Mutumin" is a new instruction
            # rather than one more thing to answer with "tap the secure screen".
            _clear_actions(msisdn)
            reply(msisdn, "Okay - leaving that verification.")
            return handle_inbound(msisdn, text)
        if kind == ACCOUNT_OTP:
            return reply(msisdn, "📲 That isn't the 6-digit code. Enter it on the secure screen "
                                 "I sent, or type it here - either works. Or reply \"cancel\".")
        if kind == "email":
            what = "email code" if pa.payload.get("id_step") == "code" else "email address"
            return reply(msisdn, f"📧 That doesn't look like your {what}. Enter it on the secure "
                                 "screen I sent, or type it here - either works. "
                                 "Or reply \"cancel\".")
        # An armed challenge means the screen is waiting for the SMS code that
        # name-matches the number, not for the number again.
        wanted = "the 6-digit code we sent you" if pa.payload.get("id_otp_hash") \
            else f"your 11-digit {kind.upper()}"
        return reply(msisdn, f"🪪 That isn't {wanted}. Enter it on the secure screen I sent, "
                             "or type it here - either works. Or reply \"cancel\".")
    handler = {
        "transfer": _advance_transfer,
        "airtime": _advance_airtime,
        "data": _advance_data,
        "electricity": _advance_electricity,
        "cable": _advance_cable,
        "exam": _advance_exam,
        "convert": _advance_convert,
        "pick_service": _advance_pick_service,
        "add_account": _advance_add_account,
        "kyc": _advance_kyc,
        "qr": _advance_qr,
        "beneficiary": _advance_beneficiary,
        "unlock": _advance_unlock,
        "savings_create": savings_loans.advance_product,
        "loan_repay": savings_loans.advance_product,
    }.get(pa.action_type)
    if handler is None:
        _clear_actions(msisdn)
        return send_menu(msisdn)
    return handler(pa, user, msisdn, text)


def _advance_unlock(pa: PendingAction, user, msisdn: str, text: str) -> None:
    """The CHAT rung of re-auth: a PIN typed into the thread, rather than entered on
    the secure Flow screen.

    This was missing from the handler map, and the fall-through there clears the
    action and prints the menu - so a CORRECT PIN silently did nothing. `_mark_verified`
    was never reached, `last_verified` stayed null, and the very next "balance"
    re-challenged: the customer could never read their own balance, statement or
    account details on WhatsApp again, burning an SMS on every attempt. The Flow rung
    has always had an `unlock` executor (see run_flow_execution); only this one was
    forgotten, and it is reached precisely when the Flow send FAILED - i.e. when the
    customer already has the worse experience.

    _flow_pin_ok owns the wrong-PIN, lockout and attempt-cap replies; _exec_unlock
    owns marking the session verified and resuming whatever triggered the challenge.
    """
    if pa.state != "pin":
        _clear_actions(msisdn)
        return send_menu(msisdn)
    if not _flow_pin_ok(pa, user, msisdn, text):
        return
    return reply(msisdn, _exec_unlock(pa, user, msisdn))


# Router continuation is split to keep repository API updates below the file-size limit.
from pathlib import Path as _RouterPath
exec(compile(_RouterPath(__file__).with_name("router_tail.py").read_text(encoding="utf-8"), str(_RouterPath(__file__).with_name("router_tail.py")), "exec"), globals(), globals())
