"""WhatsApp Flows business logic - the secure PIN pad handler.

`flows_crypto` handles the envelope; this module handles the (already decrypted)
data-exchange request: it maps a signed `flow_token` back to the pending money
action, verifies the PIN server-side (same brute-force lockout the chat/app use),
and - only on a correct PIN - executes the transaction and returns a terminal
success screen. The PIN is validated here, never echoed anywhere.

Screen ids mirror the published Flow JSON (`flow_assets/pin_flow.json`):
  PIN_SCREEN - masked PIN input; its submit does the data_exchange.
  SUCCESS    - terminal screen showing the outcome.
"""
import base64
import hashlib
import hmac
import contextvars
import logging
import re
import threading
import time
from contextlib import contextmanager

from django.conf import settings
from django.utils import timezone

from common.http import in_chat

from .providers import measuring

log = logging.getLogger("whatsapp")

PIN_SCREEN = "PIN_SCREEN"
#: The set-then-confirm second entry. Its OWN screen rather than a re-render of
#: PIN_SCREEN: WhatsApp keeps a form's client-side state when the endpoint
#: responds with the same screen, so "re-enter to confirm" re-rendered onto the
#: first screen arrived with the first PIN still sitting in the box - one tap
#: "confirmed" it without a single digit retyped, which is no confirmation at
#: all. A separate screen starts empty because it is a separate form.
PIN_CONFIRM = "PIN_CONFIRM"
PRIVACY_NOTICE = "PRIVACY_NOTICE"
SIGNUP_SCREEN = "SIGNUP_SCREEN"
#: SIGNUP_SCREEN's twin, for a signup that arrived from the privacy notice.
#: Meta opens a Flow only on a routing ROOT — a screen with no incoming route —
#: so routing PRIVACY_NOTICE straight into SIGNUP_SCREEN would silently
#: disqualify it as an opening screen and break the ungated path the privacy
#: gate exists to preserve. Same trick, same reason, as PIN_CHAIN.
SIGNUP_CHAIN = "SIGNUP_CHAIN"
#: The signup ladder's next page after the details form: the account phone
#: number. Email is collected but not verified inline - the KYC ladder's OTP
#: proves it later, same as the chat signup path.
SIGNUP_PHONE = "SIGNUP_PHONE"
SIGNUP_PHONE_CODE = "SIGNUP_PHONE_CODE"
#: Chained twins of PIN_SCREEN and IDENTITY_SCREEN. Meta forbids ONE screen being
#: both a flow's opening screen and the target of another screen's route: a Flow
#: may only open on a ROOT of the routing graph ("Specified screen X is not
#: allowed as first screen of this flow"). PIN_SCREEN and IDENTITY_SCREEN are
#: both - sent directly to confirm a payment / collect a BVN, AND chained into
#: from a form. So the chained arrival is a separate id with an identical layout;
#: `flow_screen` on the payload records which of the pair a session is sitting on
#: so error re-renders stay put instead of navigating.
PIN_CHAIN = "PIN_CHAIN"
IDENTITY_CHAIN = "IDENTITY_CHAIN"
#: The second identity attempt. A DIFFERENT screen for the same reason
#: PIN_CONFIRM is one: WhatsApp keeps a form's client-side state when the
#: endpoint answers with the same screen id, so "that number isn't valid, try
#: again" re-rendered onto IDENTITY_SCREEN arrived with the rejected digits
#: still in the box - one tap resubmitted the number that had just been
#: refused, and burned the next attempt on it. A separate screen starts empty.
IDENTITY_RETRY = "IDENTITY_RETRY"
#: The 6-digit code pages. IDENTITY_CHAIN carries a code reached IN-SESSION
#: (BVN/NIN accepted -> the bank's phone OTP; email address -> its own
#: Zitch email code); CODE_SCREEN is the ROOT for a code asked in a fresh
#: flow message; CODE_RETRY carries every
#: wrong-code error render so the masked box never comes back holding the code
#: that just failed. Identity number fields are 11/11 client-side and code
#: fields 6/6 - which is why codes can no longer ride IDENTITY_SCREEN.
CODE_SCREEN = "CODE_SCREEN"
CODE_RETRY = "CODE_RETRY"
#: The same problem on the money path, and worse: a wrong PIN re-rendered onto
#: PIN_SCREEN came back with the wrong PIN still in the box, so tapping Confirm
#: resubmitted it - spending another of the five attempts on digits already
#: known to be wrong, and walking the customer into a lockout they did not type.
PIN_RETRY = "PIN_RETRY"
#: How many times a masked PIN box may be shown in one Flow session, per step.
#: These are SCREEN budgets before they are policy budgets. Only two distinct
#: create-PIN ids exist (the PIN_SCREEN/PIN_CHAIN root, then PIN_RETRY) and only
#: two confirm ids (PIN_CONFIRM, PIN_CONFIRM_RETRY), so a third render would have
#: to repeat an id it has already used - and a repeated id is exactly what leaves
#: the refused digits in the box. Raising either number without adding a screen
#: puts the bug straight back; test_flow_pin_attempts pins the two together.
_PIN_CREATE_ATTEMPTS = 2    # weak-PIN refusals per create session
_PIN_CONFIRM_ATTEMPTS = 2   # confirm mismatches per create session
#: And on the creation pair: a MISMATCHED confirm entry re-rendered onto
#: PIN_CONFIRM kept the mismatched digits in its masked box, so one tap
#: resubmitted the same mismatch forever - in a field the customer cannot even
#: read to correct. The error render goes here instead; the clean first render
#: stays on PIN_CONFIRM. Always legal: PIN_CONFIRM routes here, and an error on
#: this screen re-renders it (same id).
PIN_CONFIRM_RETRY = "PIN_CONFIRM_RETRY"
TRANSFER_FORM = "TRANSFER_FORM"
#: The airtime/data ladder, one Flow instead of four chat round-trips: what to
#: buy, then the network, then the details, then the PIN - each a page of the
#: SAME open session. VTU_SCREEN is the root; the other three are only ever
#: routed into, which is what keeps the root openable (see PIN_CHAIN).
#: Airtime and data split at the third page because their inputs genuinely
#: differ - an amount you type versus a plan you pick from that network's list.
VTU_SCREEN = "VTU_SCREEN"
VTU_NETWORK = "VTU_NETWORK"
VTU_AIRTIME = "VTU_AIRTIME"
VTU_DATA = "VTU_DATA"
IDENTITY_SCREEN = "IDENTITY_SCREEN"
EMAIL_SCREEN = "EMAIL_SCREEN"
SUCCESS_SCREEN = "SUCCESS"
#: The outcome, on a screen that does NOT end the Flow.
#:
#: Identical in content to SUCCESS and different in exactly one way that matters:
#: it is not terminal, so answering it leaves the panel open with the outcome on
#: it and a Done button. A Flow that closes itself is a statement that the job is
#: finished, and on a pending or failed payment that is the wrong thing to say -
#: the customer was left in their own chat thread working out whether their money
#: had moved.
#:
#: It also solves what re-rendering a PIN screen could not: WhatsApp keeps a
#: form's client-side value on a same-id reply, so showing an outcome on the PIN
#: page brought back the six rejected digits in a box fixed at 6/6, which then
#: refuses new keystrokes and reads as broken.
RESULT_SCREEN = "RESULT"
FLOW_PIN_STATE = "flow_pin"   # PendingAction.state (and WaOnboarding.step) while a secure Flow is armed
FLOW_PRIVACY_STATE = "flow_privacy"  # ...while the privacy notice is awaiting consent
FLOW_SIGNUP_STATE = "flow_signup"   # WaOnboarding.step while the signup form is open
FLOW_PHONE_STATE = "flow_phone"             # ...while the signup phone page is open
FLOW_PHONE_CODE_STATE = "flow_phone_code"   # ...while the signup phone SMS code is pending
FLOW_PASSWORD_STATE = "flow_password"       # ...while the app-password page is open

#: The signup page that sets the password used to sign in to the MOBILE APP.
#:
#: It lives in the Flow, never in the chat, and that is the whole design. A
#: password typed as a WhatsApp message is stored forever in the customer's own
#: chat history, in ours, and on Meta's servers - readable by anyone who picks
#: up the unlocked phone. Inside a Flow it is encrypted to this endpoint,
#: appears in no transcript, and is hashed before it is written anywhere. Same
#: reason the PIN and the BVN are collected here.
SIGNUP_PASSWORD = "SIGNUP_PASSWORD"
#: Release 2 screens (see whatsapp/release2.py). Every one is unreachable until
#: its WHATSAPP_FLOW flag is on, because the Flow JSON is published by hand after
#: the code deploys and answering an unpublished screen is "Couldn't load content".
#:
#: SIGNUP_DETAILS is the one-page signup form (names, phone, email);
#: DETAILS_CHAIN is its twin for the privacy-notice path, for the same routing-
#: root reason as SIGNUP_CHAIN.
SIGNUP_DETAILS = "SIGNUP_DETAILS"
DETAILS_CHAIN = "DETAILS_CHAIN"
#: The SMS code and the app password on one page.
VERIFY_PASSWORD = "VERIFY_PASSWORD"
#: VERIFY_PASSWORD's twin that a form can OPEN on: a page another page leads to
#: is refused as an opening page, which broke "Continue sign-up" (26 Dec 2026).
VERIFY_RESUME = "VERIFY_RESUME"
#: Existing-account sign-in: the email code and the PIN on one page, and the
#: empty twin a wrong code lands on.
LOGIN_SCREEN = "LOGIN_SCREEN"
LOGIN_RETRY = "LOGIN_RETRY"
#: The menu as a form, and the chained twins of the forms it opens - the roots
#: themselves must stay roots because the chat opens on them directly.
MENU_SCREEN = "MENU"
TRANSFER_CHAIN = "TRANSFER_CHAIN"
VTU_CHAIN = "VTU_CHAIN"
#: Pay a bill (electricity) in the secure form.
BILL_SCREEN = "BILL_SCREEN"
BILL_CHAIN = "BILL_CHAIN"
BILL_AMOUNT = "BILL_AMOUNT"
#: Release 3 screens (see whatsapp/release3.py), each unreachable until its
#: WHATSAPP_FLOW flag is on, for the same reason as Release 2's.
#:
#: VTU_FORM is airtime-or-data, the phone, the network and the airtime amount on
#: one page; VTU_PLAN is the data plan, which depends on the network chosen
#: there. SEND_MONEY is the redesigned transfer form. Each *_CHAIN is the twin
#: the menu form routes into - the roots stay roots so the chat can open them.
VTU_FORM = "VTU_FORM"
VTU_FORM_CHAIN = "VTU_FORM_CHAIN"
VTU_PLAN = "VTU_PLAN"
SEND_MONEY = "SEND_MONEY"
SEND_MONEY_CHAIN = "SEND_MONEY_CHAIN"
#: Release 4 screens (see whatsapp/release4.py), each unreachable until its
#: WHATSAPP_FLOW flag is on, for the same reason as Release 2's.
#:
#: BILL_TYPE asks "Which bill?" (electricity or cable TV) and goes on to the
#: electricity page (BILL_CHAIN) or the cable pages: CABLE_SCREEN (provider and
#: smartcard) then CABLE_PLAN (the package). BILL_TYPE_CHAIN is the menu's twin.
BILL_TYPE = "BILL_TYPE"
BILL_TYPE_CHAIN = "BILL_TYPE_CHAIN"
CABLE_SCREEN = "CABLE_SCREEN"
CABLE_PLAN = "CABLE_PLAN"
#: Sign-up's BVN step (the BVN and the bank's SMS code on one page, the code box
#: appearing once the bank has sent it), the empty twin a wrong code lands on,
#: and the address step. Reached after the password, before the PIN.
SIGNUP_BVN = "SIGNUP_BVN"
SIGNUP_BVN_RETRY = "SIGNUP_BVN_RETRY"
SIGNUP_ADDRESS = "SIGNUP_ADDRESS"
FLOW_BVN_STATE = "flow_bvn"             # WaOnboarding.step while SIGNUP_BVN is open
FLOW_ADDRESS_STATE = "flow_address"     # WaOnboarding.step while SIGNUP_ADDRESS is open
#: Sign-up's last page: the PIN and its confirmation on one page (design step
#: 8), and the empty twin a refused entry lands on.
SIGNUP_PIN = "SIGNUP_PIN"
SIGNUP_PIN_RETRY = "SIGNUP_PIN_RETRY"
FLOW_SIGNUP_PIN_STATE = "flow_signup_pin"   # WaOnboarding.step while SIGNUP_PIN is open
FLOW_VERIFY_PW_STATE = "flow_verify_pw"   # WaOnboarding.step while VERIFY_PASSWORD is open
FLOW_BILL_STATE = "flow_bill"             # PendingAction.state while the bill form is open
FLOW_FORM_STATE = "flow_transfer_form"   # PendingAction.state while the transfer form is open
FLOW_VTU_STATE = "flow_vtu"   # ...while the airtime/data form is open (payload["vtu_step"] says which page)
FLOW_ID_STATE = "flow_identity"   # PendingAction.state while the identity Flow is armed
_OB_PREFIX = "ob"             # marks a flow_token that addresses an onboarding, not a money action
_ID_PREFIX = "id"             # marks a flow_token that addresses a KYC identity step
#: id_kind for the bank's SMS code that completes account creation. It rides the
#: identity token because it is the second half of one step: the BVN goes in on
#: the masked screen and the code that name-matches it comes back on the same.
ACCOUNT_OTP = "account_otp"
_AP_PREFIX = "ap"             # marks an app hand-off token (deep-link biometric approval)

#: Confirm states an app hand-off may resolve in. Both mean "armed, awaiting the
#: customer's authorisation" - which secure channel was offered first (Flow or
#: SMS code) doesn't change what approving in the app means.
_APPROVABLE_STATES = (FLOW_PIN_STATE, "pin")


# --------------------------------------------------------------------------- #
# flow_token: a signed handle to the pending action
# --------------------------------------------------------------------------- #
def _sig(payload: str) -> str:
    mac = hmac.new(settings.SECRET_KEY.encode(), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")[:22]


def sign_flow_token(pa) -> str:
    """Opaque, tamper-evident handle for a pending action: ``<id>.<sig>`` where
    the signature binds the id to the number, so a token can't be edited to point
    at another user's action even if the encrypted channel were somehow bypassed."""
    return f"{pa.id}.{_sig(f'{pa.id}:{pa.msisdn}')}"


def sign_onboarding_token(ob) -> str:
    """Signed handle for a signup in its PIN step. Prefixed so it can never be
    confused with a money-action token: the two resolve through different
    lookups, and a token for one is rejected by the other."""
    return f"{_OB_PREFIX}{ob.id}.{_sig(f'{_OB_PREFIX}{ob.id}:{ob.msisdn}')}"


def _parse_signed_handle(token, prefix=""):
    """Bound untrusted handles before integer conversion or database access."""
    if not isinstance(token, str) or len(token) > 64:
        return None
    match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]{0,18})\.([A-Za-z0-9_-]{22})",
                         token.strip())
    if match is None:
        return None
    action_id = int(match[1])
    return (action_id, match[2]) if action_id < 2**63 else None


def resolve_onboarding_token(token: str):
    """Return the live WaOnboarding for a signed onboarding flow_token, or None
    if it is malformed, forged, expired, or no longer in the Flow-PIN step."""
    from .models import WaOnboarding

    parsed = _parse_signed_handle(token, _OB_PREFIX)
    if parsed is None:
        return None
    pid, sig = parsed
    ob = WaOnboarding.objects.filter(id=int(pid)).first()
    if ob is None or ob.expired or ob.step not in (
            FLOW_PRIVACY_STATE,
            FLOW_SIGNUP_STATE, FLOW_PHONE_STATE,
            FLOW_PHONE_CODE_STATE, FLOW_PASSWORD_STATE, FLOW_PIN_STATE,
            FLOW_VERIFY_PW_STATE, FLOW_BVN_STATE, FLOW_ADDRESS_STATE, FLOW_SIGNUP_PIN_STATE):
        return None
    if not hmac.compare_digest(sig, _sig(f"{_OB_PREFIX}{ob.id}:{ob.msisdn}")):
        return None
    return ob


def sign_identity_token(pa) -> str:
    """Signed handle for a KYC action sitting in its identity step. Prefixed like
    the onboarding token so the three token kinds can never be confused: each
    resolves through its own lookup and rejects the others' prefixes."""
    return f"{_ID_PREFIX}{pa.id}.{_sig(f'{_ID_PREFIX}{pa.id}:{pa.msisdn}')}"


def _approve_sig(pa) -> str:
    """Signs what the payment IS as well as whose it is. The form that armed it can
    be filled in again while the card and the app still show the first version, so
    a hand-off is good only for the details it was opened with."""
    from .router import _flow_summary

    shown = hashlib.sha256(_flow_summary(pa).encode()).hexdigest()
    return _sig(f"{_AP_PREFIX}{pa.id}:{pa.msisdn}:{pa.user_id}:{shown}")


def sign_approve_token(pa) -> str:
    """Signed hand-off for approving a pending WhatsApp money action in the app.

    The signature binds action id, number AND the owning user id: the token
    travels through a chat message and an OS deep link - surfaces we do not
    control - so even a token lifted whole must still fail unless it is redeemed
    from a session belonging to that exact user (the endpoint enforces the
    match; the binding here makes the check tamper-evident rather than
    row-lookup-dependent).
    """
    return f"{_AP_PREFIX}{pa.id}.{_approve_sig(pa)}"


def resolve_approve_token(token: str):
    """Return the live PendingAction for an app hand-off token, or None if it is
    malformed, forged, expired, or not sitting at a confirm step. Single-use is
    a property of execution, not of this lookup: completing (or cancelling) the
    action leaves no state this resolves in."""
    from .models import PendingAction

    parsed = _parse_signed_handle(token, _AP_PREFIX)
    if parsed is None:
        return None
    pid, sig = parsed
    pa = PendingAction.objects.filter(id=int(pid)).first()
    if pa is None or pa.state not in _APPROVABLE_STATES or pa.expired:
        return None
    if not hmac.compare_digest(sig, _approve_sig(pa)):
        return None
    from .retired_setup import is_retired_setup
    if is_retired_setup(pa):
        return None
    return pa


def resolve_identity_token(token: str):
    """Return the live PendingAction for a signed identity flow_token, or None if
    it is malformed, forged, expired, or no longer in the identity Flow state."""
    from .models import PendingAction

    parsed = _parse_signed_handle(token, _ID_PREFIX)
    if parsed is None:
        return None
    pid, sig = parsed
    pa = PendingAction.objects.filter(id=int(pid)).first()
    if pa is None or pa.state != FLOW_ID_STATE or pa.expired:
        return None
    if not hmac.compare_digest(sig, _sig(f"{_ID_PREFIX}{pa.id}:{pa.msisdn}")):
        return None
    from .retired_setup import is_retired_setup
    if is_retired_setup(pa):
        return None
    return pa


#: How long a finished action is remembered, so its own confirm card can answer
#: honestly if it is tapped afterwards. An hour covers "I scrolled up later".
_SETTLED_TTL = 3600


def _settled_key(token: str) -> str:
    """Keyed on the whole SIGNED token, never on the action id alone.

    Keying on the id was a disclosure: a forged token carries a real id with a
    wrong signature, so anyone who guessed an id - they are sequential - could read
    back "₦3,100.00 sent to ADEYEMI WILLIAM." for somebody else's payment. Hashing
    the signed token means only the holder of the card can read its outcome, which
    is exactly the customer whose card it is.
    """
    return "wa_flow_settled:" + hashlib.sha256((token or "").encode()).hexdigest()[:32]


def remember_settled(pa, outcome: str) -> None:
    """Record that this action finished, and how.

    WhatsApp cannot retract or disable a button on a message it has already
    delivered. So after a payment is approved by fingerprint, the Flow's own "Use
    PIN instead" button is still sitting in the thread, still tappable - and
    tapping it used to answer "This request expired or was already completed",
    which reads as a failure on a payment that in fact succeeded.

    Remembering the outcome for an hour lets that tap say the true thing instead.
    """
    if pa is None:
        return
    try:
        from django.core.cache import cache
        _remember_transaction(pa, pa.user_id, shown_status="success")
        cache.set(_settled_key(sign_flow_token(pa)), str(outcome)[:300], _SETTLED_TTL)
    except Exception:  # noqa: BLE001 - a cache miss must never break an execution
        log.warning("wa_flow_settled_not_recorded pa=%s", getattr(pa, "pk", "?"), exc_info=True)


def _unsent_key(action_id) -> str:
    return f"wa_flow_unsent:{action_id}"


def remember_unsent(pa, outcome: str) -> None:
    """Record that an authorised action ended without a payment being made.

    A recipient the bank could not confirm, a balance that fell short, a bank
    switched off: each ends the action before any ledger row exists. The form
    only ever read the ledger, so it waited out its budget and said "processing"
    for a payment that had already been refused. Keyed on the action id, which
    only server code holds here; a customer reaches it through their signed token.
    """
    if pa is None or not getattr(pa, "pk", None):
        return
    try:
        from django.core.cache import cache
        text = str(outcome or "").lstrip("❌⚠️ ").strip()[:300]
        cache.set(_unsent_key(pa.pk), text or "That payment was not made.", _SETTLED_TTL)
    except Exception:  # noqa: BLE001 - wording on a closing screen, never the payment
        log.warning("wa_flow_unsent_not_recorded pa=%s", getattr(pa, "pk", "?"), exc_info=True)


def unsent_outcome(action_id) -> str:
    """Why this action ended with no payment, or "" if that was never recorded."""
    if not action_id:
        return ""
    try:
        from django.core.cache import cache
        value = cache.get(_unsent_key(action_id))
        return value if isinstance(value, str) else ""
    except Exception:  # noqa: BLE001
        return ""


def _pending_key(token: str) -> str:
    """Cache key for an authorised payment whose Flow was answered too early.

    The Flow token is signed and opaque; hashing the complete token prevents a
    sequential action id from becoming a cross-user status oracle.
    """
    return "wa_flow_pending:" + hashlib.sha256((token or "").encode()).hexdigest()[:32]


def _transaction_key(token: str) -> str:
    return "wa_flow_transaction:" + hashlib.sha256(token.encode()).hexdigest()[:32]


def _remember_transaction(pa, user_id, *, shown_status="") -> dict:
    """Keep the ledger pointer after the one-shot Pending marker is consumed."""
    from django.core.cache import cache

    action_id = int(pa.pk)
    action_type = str(pa.action_type or "")
    token = sign_flow_token(pa)
    meta = {
        "action_id": action_id, "user_id": int(user_id), "action_type": action_type,
        "idempotency_key": f"wa-fx-{action_id}" if action_type == "convert" else f"wa-{action_id}",
        "shown_status": shown_status,
    }
    cache.set(_transaction_key(token), meta, _SETTLED_TTL)
    return meta


def _transaction_meta(token: str) -> dict:
    from django.core.cache import cache

    try:
        value = cache.get(_transaction_key(token))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _remember_shown_status(token: str, status: str) -> None:
    from django.core.cache import cache

    try:
        meta = _transaction_meta(token)
        if meta:
            cache.set(_transaction_key(token), {**meta, "shown_status": status}, _SETTLED_TTL)
    except Exception:
        pass


#: Queue acknowledgement. The ledger stays pending until the worker settles it.
PAYMENT_PROCESSING = ("Do not pay again. Tap Done to check the status, or close this form. "
                      "We’ll send the result in this chat.")

#: The outcome page while the bank has not answered yet. The Done re-check below
#: keys on this exact text: it is the one Pending that is worth waiting on.
STILL_PROCESSING = ("Still processing. Do not pay again. You can close this form. "
                    "We'll send the result in chat.")

#: How often Done re-reads the ledger while it waits.
_DONE_POLL = 0.25

#: Request threads that may sit in a settlement wait at once. The web dyno has
#: one gunicorn worker with eight threads, which also serve /healthz and every
#: other request; eight customers on a Pending screen each holding one for up
#: to eight seconds took the whole pool. A request that finds no free slot
#: reads the ledger once and answers at once - the payment is unaffected, only
#: the closing screen's heading may say Pending where a wait would have said Done.
SETTLE_WAIT_SLOTS = 3
_settle_slots = threading.BoundedSemaphore(SETTLE_WAIT_SLOTS)
_settle_held = threading.local()


@contextmanager
def settle_wait_slot():
    """Yield whether this thread may wait for a settlement; never blocks.

    Re-entrant: a wait inside another wait on the same thread uses its slot.
    """
    if getattr(_settle_held, "depth", 0):
        _settle_held.depth += 1
        try:
            yield True
        finally:
            _settle_held.depth -= 1
        return
    acquired = _settle_slots.acquire(blocking=False)
    if acquired:
        _settle_held.depth = 1
    try:
        yield acquired
    finally:
        if acquired:
            _settle_held.depth = 0
            _settle_slots.release()


def _still_processing(screen) -> bool:
    return (isinstance(screen, dict)
            and (screen.get("data") or {}).get("message") == STILL_PROCESSING)


def settlement_wait_budget() -> float:
    """Keep Confirm and Done within the same wait and exchange deadlines."""
    configured = float(getattr(settings, "WHATSAPP_FLOW_SETTLE_WAIT", 0) or 0)
    left = flow_time_left()
    if left is not None:
        configured = min(configured, left - 0.5)
    return max(0.0, min(configured, 8.0))


def _done_recheck(token: str):
    """Check the ledger again. Under review and unreadable results return immediately."""
    budget = settlement_wait_budget()
    with settle_wait_slot() as may_wait:
        deadline = time.monotonic() + (budget if may_wait else 0)
        while True:
            screen = _refresh_pending_result(token)
            if screen is None:
                screen = _refresh_recorded_result(token, closing=True)
            if not _still_processing(screen):
                return screen
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return screen
            time.sleep(min(_DONE_POLL, remaining))


def _refresh_recorded_result(token: str, *, closing=False):
    """A cached receipt is wording, never authority for a later payment status."""
    meta = _transaction_meta(token)
    if not meta:
        return None
    from wallet.models import Transaction
    from wallet.review_state import transaction_review_map

    txn = Transaction.objects.filter(
        user_id=meta.get("user_id"), idempotency_key=meta.get("idempotency_key"),
    ).only("transaction_status", "reference", "meta").first()
    if txn is None:
        from .models import PendingAction
        from django.core.cache import cache
        executing = PendingAction.objects.filter(
            pk=meta.get("action_id"), user_id=meta.get("user_id"), state="executing").exists()
        if not executing:
            # A pre-debit refusal can finish without ever creating a ledger row.
            # A remembered queue pointer alone must not trap Done on Pending.
            cache.delete(_transaction_key(token))
            cache.delete(_settled_key(token))
            return None
        return _result_screen("We couldn't confirm this payment's current outcome. "
                              "Check your transaction history before trying again.", status="pending")
    if txn.pk in transaction_review_map([txn]):
        _remember_shown_status(token, "review")
        return _result_screen("This payment is under review. Do not send it again; "
                              "we will confirm its final outcome in the chat.", status="pending")
    if txn.transaction_status not in (Transaction.SUCCESS, Transaction.FAILED):
        _remember_shown_status(token, "pending")
        return _result_screen(STILL_PROCESSING, status="pending")
    status = "success" if txn.transaction_status == Transaction.SUCCESS else "failed"
    if closing and meta.get("shown_status") == status:
        return None
    _remember_shown_status(token, status)
    if status == "failed":
        return _result_screen("That payment was not completed. Check your balance and the chat "
                              "for reversal details.", status="failed")
    from django.core.cache import cache
    try:
        wording = cache.get(_settled_key(token))
    except Exception:
        wording = ""
    message = wording if isinstance(wording, str) else ""
    return _result_screen(with_receipt_line(message or "Payment successful"), status="success")


#: How every settled payment's outcome page ends. One sentence, always last, so
#: the customer reads where the proof is in the same place on every receipt.
RECEIPT_LINE = "Receipt sent to your chat."
_OLD_RECEIPT_TAILS = (" - the receipt is in your chat.", " — the receipt is in your chat.",
                      "\n\nThe receipt is in your chat.", "The receipt is in your chat.")


def with_receipt_line(message) -> str:
    """`message` rewritten to end with RECEIPT_LINE.

    The executors word their success as "<what happened> - the receipt is in
    your chat."; the approved confirm design ends every payment outcome with
    "Receipt sent to your chat." instead. Rewritten here, at the one place
    outcomes reach the Flow, rather than in each executor - their sentence is
    also what the chat and the settled-outcome cache hold.
    """
    text = str(message or "").rstrip()
    if text.endswith(RECEIPT_LINE):
        return text
    for tail in _OLD_RECEIPT_TAILS:
        if text.endswith(tail):
            text = text[:-len(tail)].rstrip(" -—\n")
            break
    if text and not text.endswith((".", "!", "?")):
        text += "."
    return f"{text} {RECEIPT_LINE}".strip()


def remember_pending(pa, user) -> None:
    """Remember enough to re-read a queued payment after its action is cleared.

    The worker can finish after Meta has already rendered the RESULT screen. The
    screen's Done exchange is therefore also a safe final-status check, but it
    needs a durable mapping from the signed token to the idempotency key.
    """
    if pa is None or user is None:
        return
    try:
        from django.core.cache import cache
        action_id = getattr(pa, "pk", None)
        if not action_id:
            return
        meta = _remember_transaction(pa, user.pk)
        cache.set(_pending_key(sign_flow_token(pa)), meta, _SETTLED_TTL)
    except Exception:  # noqa: BLE001 - status recovery must never block payment
        log.warning("wa_flow_pending_not_recorded pa=%s", getattr(pa, "pk", "?"),
                    exc_info=True)


def forget_pending(token: str, *, status="") -> None:
    """Drop the re-check marker once the first Flow response is terminal."""
    raw = (token or "").strip()
    if "." not in raw:
        return
    try:
        from django.core.cache import cache
        cache.delete(_pending_key(raw))
        if status:
            _remember_shown_status(raw, status)
    except Exception:  # noqa: BLE001
        log.warning("wa_flow_pending_not_cleared", exc_info=True)


def _pending_meta(token: str) -> dict:
    raw = (token or "").strip()
    if "." not in raw:
        return {}
    try:
        from django.core.cache import cache
        value = cache.get(_pending_key(raw))
        return value if isinstance(value, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _refresh_pending_result(token: str):
    """Return the latest safe result for a payment that previously timed out.

    A pending Flow cannot receive a server push after Meta renders it. Reusing
    the published Done exchange as a re-check avoids inventing success and lets
    the customer see the final ledger state once the chat receipt arrives.
    """
    meta = _pending_meta(token)
    if not meta:
        return None

    from wallet.models import Transaction

    txn = (Transaction.objects.filter(
        user_id=meta.get("user_id"),
        idempotency_key=meta.get("idempotency_key"),
    ).only("transaction_status", "reference", "meta").first())
    if txn is not None:
        from wallet.review_state import transaction_review_map
        if txn.pk in transaction_review_map([txn]):
            return _result_screen(
                "This payment is under review. Do not send it again; we will confirm its final outcome in the chat.",
                status="pending",
            )
    if txn is None:
        # A marker can outlive a test database reset (or a local reset of the
        # action sequence). Do not let it pin a newly-created action with the
        # same id to an old Pending screen. In production, a
        # genuinely queued payment keeps its action in EXECUTING_STATE until
        # the worker has created its ledger row.
        from .models import PendingAction

        live = (PendingAction.objects.filter(pk=meta.get("action_id"))
                .only("state").first())
        if live is None or live.state != "executing":
            unsent = unsent_outcome(meta.get("action_id"))
            if unsent:
                forget_pending(token, status="failed")
                return _result_screen(unsent, status="failed")
            forget_pending(token)
            return None
        return _result_screen(STILL_PROCESSING, status="pending")
    if txn.transaction_status not in (Transaction.SUCCESS, Transaction.FAILED):
        return _result_screen(STILL_PROCESSING, status="pending")

    forget_pending(token, status="success" if txn.transaction_status == Transaction.SUCCESS else "failed")
    if txn.transaction_status == Transaction.SUCCESS:
        return _result_screen(with_receipt_line("Payment successful"), status="success")
    return _result_screen(
        "That payment was not completed. Check your balance and the chat for reversal details.",
        status="failed",
    )


def settled_outcome(token: str) -> str:
    """The recorded outcome for a token whose action is gone, or "".

    The token's own signature is what authorises the read - see _settled_key. A
    forged token hashes to a key nothing was ever written under.
    """
    raw = (token or "").strip()
    if "." not in raw:
        return ""
    try:
        from django.core.cache import cache
        meta = _transaction_meta(raw)
        if not meta:
            return ""
        from wallet.models import Transaction
        from wallet.review_state import transaction_review_map
        txn = Transaction.objects.filter(user_id=meta.get("user_id"),
                                         idempotency_key=meta.get("idempotency_key")).first()
        if txn is None or txn.transaction_status != Transaction.SUCCESS or txn.pk in transaction_review_map([txn]):
            return ""
        value = cache.get(_settled_key(raw))
        return value if isinstance(value, str) else ""
    except Exception:  # noqa: BLE001
        return ""


def resolve_flow_token(token: str):
    """Return the live PendingAction for a signed flow_token, or None if the token
    is malformed, forged, expired, or no longer in the Flow-PIN state."""
    from .models import PendingAction

    parsed = _parse_signed_handle(token)
    if parsed is None:
        return None
    pid, sig = parsed
    pa = PendingAction.objects.filter(id=pid).first()
    if pa is None or pa.state not in (FLOW_PIN_STATE, FLOW_FORM_STATE, FLOW_VTU_STATE,
                                      FLOW_BILL_STATE) or pa.expired:
        return None
    if not hmac.compare_digest(sig, _sig(f"{pa.id}:{pa.msisdn}")):
        return None
    from .retired_setup import is_retired_setup
    if is_retired_setup(pa):
        return None
    return pa


# --------------------------------------------------------------------------- #
# screen builders
# --------------------------------------------------------------------------- #
def _pin_screen(summary, error: str = "", screen: str = PIN_SCREEN, title: str = "") -> dict:
    """`summary` is either the structured {amount, recipient, details, balance,
    narration} the money flows persist, or a bare string (the signup PIN, which
    has no payment to describe). Every declared field is always supplied - the
    screen renders all of them, so a missing one is a blank line rather than an
    omission, and an omission is a contract mismatch: the endpoint must answer
    with exactly the properties the published screen declares, or WhatsApp shows
    "Couldn't load content. Try again later." on every ending of the Flow.

    That is also why `balance` and `narration` default to empty strings rather
    than being left out on the paths that have neither - the signup PIN and the
    set-PIN pages share this screen and describe no payment at all.
    """
    fields = summary if isinstance(summary, dict) else {}
    heading = fields.get("amount") or (summary if isinstance(summary, str) else "")
    return {"screen": screen,
            "data": pin_contract({"balance": fields.get("balance", ""),
                     "amount": heading or "Confirm your payment",
                     "recipient": fields.get("recipient", ""),
                     "details": fields.get("details", ""),
                     "narration": fields.get("narration", ""),
                     "cta": fields.get("cta") or "Confirm",
                     # The approved page is "Confirm payment" for a payment and
                     # "Create your PIN" when there is no payment (sign-up, PIN reset).
                     "title": (title or fields.get("title")
                               or ("Confirm payment" if isinstance(summary, dict)
                                   and str(fields.get("amount", "")).startswith("₦")
                                   else "Create your PIN")),
                     "error": error or ""})}


def _flow_screen(container, default: str) -> str:
    """The screen this Flow session is actually displaying.

    A session that opened on PIN_SCREEN and one that arrived at PIN_CHAIN from a
    form render the same thing, but returning the wrong id turns a re-render into
    a navigation - which Meta rejects when no route exists between them.
    """
    return (getattr(container, "payload", None) or {}).get("flow_screen") or default


def _pa_screen_fields(pa) -> dict:
    """The persisted screen fields for a pending action, falling back to the
    one-line summary for an action armed before the structured form existed."""
    return pa.payload.get("flow_fields") or pa.payload.get("flow_summary", "")


def _identity_screen(kind: str, error: str = "", summary: str = "", label: str = "",
                     screen: str = IDENTITY_SCREEN) -> dict:
    """The masked-entry screen. Defaults to the 11-digit BVN/NIN wording, but the
    email confirmation code rides the same screen - one published masked input,
    so every secret the ladder collects is entered the same way."""
    which = (kind or "BVN").upper()
    return {"screen": screen,
            "data": {"summary": summary or f"Enter your 11-digit {which}",
                     "label": label or which,
                     "error": error or ""}}


def _email_screen(error: str = "", summary: str = "", label: str = "") -> dict:
    """Address entry. Unmasked, unlike everything else here: an email address is
    not a secret, and masking one you have to type correctly only breeds typos."""
    return {"screen": EMAIL_SCREEN,
            "data": {"summary": summary or "What's your email address?",
                     "label": label or "Email address",
                     "error": error or ""}}


#: The heading the terminal screen closes on, per executor outcome. The Flow's
#: last screen used to render only the outcome SENTENCE, so a settled transfer, a
#: queued one and a refused one all looked alike at a glance - the customer had
#: to read a paragraph to find out whether their money had moved. The status is
#: the heading now and the sentence is the body.
_STATUS_HEADINGS = {
    "success": "✅ Successful",
    "pending": "⏳ Pending",
    "processing": "⏳ Processing your payment…",
    "failed": "❌ Not completed",
    "done": "Done",
}


def result_screen_live() -> bool:
    """Is RESULT actually PUBLISHED on Meta's side yet?

    The Flow JSON and this code are a contract, and the publish is a manual step
    (`manage.py publish_flow --publish`) that does not run from a deploy. So the
    code can reach production before the screen does - and answering a screen
    Meta has never heard of is the "Couldn't load content. Try again later."
    failure, on exactly the endings this feature exists to improve.

    Defaults OFF for that reason: until someone confirms the publish, the
    endings behave exactly as they did before. Flip WHATSAPP_FLOW['RESULT_SCREEN']
    to true once `publish_flow` reports RESULT among the live screens.
    """
    return bool((getattr(settings, "WHATSAPP_FLOW", {}) or {}).get("RESULT_SCREEN", False))


def _result_screen(message: str, status: str = "") -> dict:
    """The outcome, with the panel left open. Same content as the terminal
    screen; the customer closes it by tapping Done.

    Falls back to the terminal screen while RESULT is not live - the panel
    closes as it used to, which is worse than holding open and far better than
    an unrenderable screen.
    """
    # Only the queue acknowledgement and its live rechecks are in progress.
    # Keep review, uncertain delivery and other pending outcomes distinct.
    if status == "pending" and message in (PAYMENT_PROCESSING, STILL_PROCESSING):
        status = "processing"
    data = {"status": _STATUS_HEADINGS.get(status or "done", _STATUS_HEADINGS["done"]),
            "message": message or "Done"}
    if not result_screen_live():
        return {"screen": SUCCESS_SCREEN, "data": data}
    return {"screen": RESULT_SCREEN, "data": data}


#: Meta's reserved key for ending a Flow from the endpoint.
_TERMINATION_KEY = "extension_message_response"


def _close_flow(token: str) -> dict:
    """END the Flow from the endpoint - the panel closes, no further screen.

    This is the documented completion response, and it is NOT the same thing as
    answering with the terminal screen:

        {"screen": "SUCCESS",
         "data": {"extension_message_response": {"params": {"flow_token": ...}}}}

    "SUCCESS" here is a RESERVED value meaning "the Flow is finished", not a
    request to render the screen we happen to have named SUCCESS. That collision
    is what produced "Couldn't load content. Try again later." on every completed
    payment: the endpoint answered {"screen": "SUCCESS", "data": {status, message}},
    WhatsApp read the reserved name, looked for the completion envelope, found a
    screen payload instead, and had nothing it could render. It is why the error
    only ever appeared on the exchange that ENDS the Flow while every ordinary
    screen in the same session rendered - see commit "Stop ending the Flow on the
    terminal screen" for the production trace.

    The customer sees the panel close. What happened is in the chat: the receipt
    (or the failure line) is already sent by the executor before this returns.
    """
    return {"screen": SUCCESS_SCREEN,
            "data": {_TERMINATION_KEY: {"params": {"flow_token": token}}}}


#: Opening a form whose record is gone: they finished it, or it expired.
FORM_OVER = "You've finished with this form, or it has expired. Go back to the chat to continue."


def _opening_on_result(payload, response: dict) -> bool:
    """Whether a form being OPENED was answered with the outcome page. WhatsApp
    opens a form only on a page no other page leads to, so it refuses that one and
    shows its own "Something went wrong" (28 Dec 2026)."""
    return (isinstance(payload, dict) and payload.get("action") == "INIT"
            and response.get("screen") == RESULT_SCREEN)


def _menu_again(payload, response: dict) -> dict:
    """A menu card works for as long as the chat link does, so one opened after its
    payment ended is a menu again, with the reason if the payment did not go."""
    token = str(payload.get("flow_token", "")) if isinstance(payload, dict) else ""
    from .release2 import MENU_PREFIX, menu_screen, resolve_menu_token
    if not (_opening_on_result(payload, response) and token.startswith(MENU_PREFIX)
            and resolve_menu_token(token)):
        return response
    data = response["data"]
    failed = data.get("status") == _STATUS_HEADINGS["failed"]
    return menu_screen(error=data.get("message", "") if failed else "")


def _never_again(token: str) -> bool:
    """True when no later card can carry this token. A card's token is its record's,
    and a sign-up or payment that is still on record can be sent out again."""
    from .login_flow import PREFIX as LOGIN_PREFIX, _resolve
    from .models import PendingAction, WaOnboarding
    from .router import EXECUTING_STATE

    if token.startswith(LOGIN_PREFIX):
        return _resolve(token) is None          # every sign-in signs its own nonce
    prefix = next((p for p in (_OB_PREFIX, _ID_PREFIX) if token.startswith(p)), "")
    parsed = _parse_signed_handle(token, prefix)
    if parsed is None:
        return False
    model = WaOnboarding if prefix == _OB_PREFIX else PendingAction
    row = model.objects.filter(id=int(parsed[0])).first()
    return row is None or row.expired or getattr(row, "state", "") == EXECUTING_STATE


def form_over(payload, response: dict) -> str:
    """What to tell a customer who opened a form that is over, or "".

    Meta's answer for this is HTTP 427 with `error_msg` instead of a page: the
    sentence is shown and that button is switched off."""
    if not (_opening_on_result(payload, response)
            and _never_again(str(payload.get("flow_token") or ""))):
        return ""
    return str(response["data"].get("message") or FORM_OVER).replace("*", "").strip()


def _success_screen(message: str, status: str = "") -> dict:
    """The terminal screen. `status` is one of router.Outcome's tags; anything
    else (including the default) closes on the neutral "Done" heading, which is
    right for the non-money terminals - an expired session, a signup that ended
    in the chat - that have no transaction outcome to report.

    RESULT renders a terminal message on current published flows. When RESULT
    is disabled for an older flow, handle_flow_request turns the fallback into
    Meta's reserved completion envelope instead of an invalid SUCCESS payload.
    """
    # SUCCESS is Meta's reserved completion value, not a renderable screen.
    # Use RESULT when it is published so signup/payment outcomes render normally.
    _note_error_screen(message)
    return _result_screen(message or "Done ✅", status=status)


def _note_error_screen(message: str) -> None:
    """A Flow closing on "Something went wrong" goes into the next
    customer-issue digest. Never raises."""
    try:
        from utility.customer_issues import CustomerIssueKinds, record_error_text

        record_error_text(CustomerIssueKinds.FLOW_ERROR, message or "", where="flow")
    except Exception:  # noqa: BLE001
        log.exception("customer_issue_flow_note_failed")


# --------------------------------------------------------------------------- #
# request handler (decrypted payload -> response dict)
# --------------------------------------------------------------------------- #
def _screen_label(name) -> str:
    """The screen name for a log line, taken from the shipped Flow's own list of
    screen ids rather than echoed from the response, so a log line can only ever
    carry a name we declared."""
    for known in _screen_contract():
        if known == name:
            return known
    return "-"


def _screen_contract() -> dict:
    """screen id -> {data property: declared type} for the PUBLISHED Flow.

    Read from the shipped flow_assets/pin_flow.json, which is the same document
    uploaded to Meta, so the contract cannot drift from the one the device is
    holding us to. Empty on any read failure - a guard that cannot load its rules
    must not start refusing valid payments.

    The TYPE matters as much as the key: most properties are strings, but the
    Dropdown sources (`banks`, `plans`, `networks`) are arrays of objects. A guard
    that knew only the key names would happily stringify a bank list into
    "[{'id': 'gtb', ...}]" and break every screen it was meant to protect.
    """
    global _CONTRACT
    if _CONTRACT is None:
        try:
            import json
            import os

            path = os.path.join(os.path.dirname(__file__), "flow_assets", "pin_flow.json")
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            _CONTRACT = {
                s["id"]: {k: str((v or {}).get("type") or "string")
                          for k, v in (s.get("data") or {}).items()}
                for s in doc.get("screens", []) if s.get("id")}
        except Exception:  # noqa: BLE001 - never block a payment to validate one
            log.exception("could not read the Flow screen contract")
            _CONTRACT = {}
    return _CONTRACT


_ROUTES: dict | None = None


def _screen_routes() -> dict:
    """screen id -> the screens the published Flow lets it be answered with (its
    routing_model). Empty on any read failure."""
    global _ROUTES
    if _ROUTES is None:
        try:
            import json
            import os

            path = os.path.join(os.path.dirname(__file__), "flow_assets", "pin_flow.json")
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            _ROUTES = {str(k): frozenset(v or ()) for k, v in (doc.get("routing_model") or {}).items()}
        except Exception:  # noqa: BLE001 - a guard that cannot load must stay silent
            log.exception("could not read the Flow routing model")
            _ROUTES = {}
    return _ROUTES


def _check_route(payload, response: dict) -> None:
    """Log when a data_exchange is answered with a screen the page it came from
    cannot route to.

    Meta refuses such an answer and the customer sees "Couldn't load content",
    with a 200 in our logs. That is how SIGNUP_BVN_RETRY -> SIGNUP_BVN stranded
    sign-ups (Nov 2026) on a path no test walked. Nothing here can repair the
    answer - the right screen is the handler's to choose - so this only makes
    the first customer to hit one findable: search the logs for
    `wa_flow_off_route`. Names are logged from the Flow's own list, never echoed.
    """
    try:
        if not isinstance(payload, dict) or payload.get("action") != "data_exchange":
            return
        routes = _screen_routes()
        source = _screen_label(payload.get("screen"))
        target = _screen_label(response.get("screen"))
        if "-" in (source, target) or source == target or source not in routes:
            return
        if _TERMINATION_KEY in (response.get("data") or {}):
            return
        if target not in routes[source]:
            log.error("wa_flow_off_route from=%s to=%s", source, target)
    except Exception:  # noqa: BLE001 - never let a check cost a customer their answer
        log.exception("wa_flow_off_route check failed")


#: What an absent property becomes, per declared type. A declared-but-missing key
#: is as unrenderable as a wrong one, and a blank of the right shape is the only
#: substitute that renders.
_EMPTY_FOR = {"string": "", "array": [], "boolean": False, "number": 0}


def _conform(value, declared_type: str):
    """Coerce one value to its declared type, or to that type's blank."""
    if value is None:
        return _EMPTY_FOR.get(declared_type, "")
    if declared_type == "string":
        # str() rather than the value as-is: `Outcome` is a str subclass and
        # encodes fine, but a Decimal reaching a declared string property is the
        # same unrenderable screen by a different route.
        return str(value)
    if declared_type == "array":
        # Never stringify a Dropdown's source, and never hand it a non-list: an
        # empty list renders as an empty dropdown, which is recoverable; a string
        # where an array belongs takes the whole screen down.
        return value if isinstance(value, (list, tuple)) else []
    return value


_CONTRACT: dict | None = None

#: The data these pages declared in the Flow published before Release 5. Release
#: 5 is the first release to change an EXISTING page's contract, and the guard
#: below conforms every answer to the bundled pin_flow.json - so until the new
#: Flow is published and WHATSAPP_FLOW['DESIGN_V5'] is flipped, the live pages
#: must be answered in the shape they were published with.
_PRE_V5_CONTRACT = {
    **{sid: {k: "string" for k in ("amount", "balance", "details", "error", "narration", "recipient")}
       for sid in ("PIN_SCREEN", "PIN_CHAIN", "PIN_RETRY")},
    "BILL_AMOUNT": {k: "string" for k in ("address", "balance", "details", "error", "verified")},
}


def live_data_keys() -> dict:
    """screen id -> the data keys the endpoint answers it with right now: the
    bundled pin_flow.json, except the pages Release 5 changed, which keep their
    published shape until WHATSAPP_FLOW['DESIGN_V5'] is on. Tests compare every
    builder against this, so they hold the code to what the device will accept."""
    keys = {sid: set(declared) for sid, declared in _screen_contract().items()}
    if not design_v5_live():
        keys.update({sid: set(declared) for sid, declared in _PRE_V5_CONTRACT.items()})
    return keys


def _check_contract(response: dict) -> dict:
    """Force a response's data to match its screen's declaration, and log when it
    didn't.

    WhatsApp renders ANY mismatch - a missing declared property, an extra
    undeclared one, or a value that is not the declared type - as "Couldn't load
    content. Try again later." on the device. The customer has already entered
    their PIN by then, so the sentence they read is about a payment that in fact
    went through, and the device says nothing about which screen or which key.

    This used to only log, on the reasoning that filling in a value the caller
    forgot papers over the bug that produced it. That trade was wrong for a
    banking channel: papering over a missing subtitle costs a blank line, and
    NOT papering over it costs the customer the outcome of their payment. So the
    response is now conformed to the contract - declared-but-absent keys are
    filled with "", undeclared keys are dropped, and every value is coerced to a
    string - and the mismatch is still logged at ERROR with the exact key, so the
    underlying bug is as findable as it was before.

    Only the endpoint's half of the contract is enforceable here; `contract` is
    read from the repo's pin_flow.json, so this cannot detect a Flow that Meta
    has published one revision behind the code. `published_flow_report()` checks
    that other half, and its verdict is on /healthz as
    whatsapp_flow_published.drifted_screens.
    """
    contract = _screen_contract()
    screen = str(response.get("screen") or "")
    if not contract or screen not in contract:
        return response
    data = response.get("data") or {}
    # The Flow-TERMINATION response is not a screen render and has no screen
    # contract to meet: it names SUCCESS but carries `extension_message_response`,
    # which is Meta's reserved envelope for closing the Flow. Conforming it would
    # drop that key as "undeclared" and fill status/message with "" - turning a
    # valid completion into a malformed screen. See _close_flow.
    if _TERMINATION_KEY in data:
        return response
    declared = contract[screen]
    if screen in _PRE_V5_CONTRACT and not design_v5_live():
        declared = _PRE_V5_CONTRACT[screen]
    sent, expected = set(data.keys()), set(declared)
    if sent != expected:
        # Names come from our own declared contract only; an unexpected key is
        # counted, never echoed, so nothing a screen carried reaches the log.
        log.error("wa_flow_contract_mismatch screen=%s missing=%s unexpected_count=%d",
                  _screen_label(screen), sorted(k for k in declared if k not in sent),
                  len(sent - expected))
    response["data"] = {k: _conform(data.get(k), t) for k, t in declared.items()}
    return response


#: Absolute monotonic time by which this Flow exchange must have answered.
#: Meta drops a data_exchange after ~10s and shows "Couldn't load content", so
#: every wait inside one exchange (see router._await_settlement) is capped by
#: what is LEFT of this budget, not by a fixed number of seconds of its own.
FLOW_DEADLINE = contextvars.ContextVar("wa_flow_deadline", default=None)


def flow_time_left() -> float | None:
    """Seconds left before this exchange must answer, or None outside one."""
    deadline = FLOW_DEADLINE.get()
    return None if deadline is None else deadline - time.monotonic()


@in_chat()
def handle_flow_request(payload: dict) -> dict:
    """Route a decrypted Flows request to its response. Never raises - any
    unexpected shape resolves to a safe terminal screen so the endpoint always
    returns a well-formed (encryptable) reply."""
    started = time.monotonic()
    # The overall deadline also covers authentication and queueing. Reserve
    # half a second for the encrypted reply even when those steps run slowly.
    budget = float(getattr(settings, "WHATSAPP_FLOW_RESPONSE_BUDGET", 8.5) or 8.5)
    token = FLOW_DEADLINE.set(started + budget)
    try:
        with measuring() as waits:
            response = _handle_flow_request(payload)
    finally:
        FLOW_DEADLINE.reset(token)
    # SUCCESS is a reserved completion envelope. Older published flows without
    # RESULT must close cleanly instead of trying to render data on that name.
    if (response.get("screen") == SUCCESS_SCREEN
            and _TERMINATION_KEY not in (response.get("data") or {})):
        response = _close_flow(str(payload.get("flow_token", "")) if isinstance(payload, dict) else "")
    response = _check_contract(_menu_again(payload, response))
    _check_route(payload, response)
    response = _pop_up_refusal(payload, response)
    # One line per answered exchange. Without it the only trace of a Flow session
    # in Render was gunicorn's access log - a 200 and a byte count - which is why
    # "every request succeeded" and "the customer saw an error screen" were both
    # true and neither was diagnosable. No values are logged: the payload carries
    # balances, account names and the customer's own narration.
    #
    # `ms` is here to separate two failure modes that look identical on the device.
    # Meta drops a data_exchange that takes longer than about ten seconds, and the
    # customer sees the same "Couldn't load content" as a malformed response -
    # which matters because the one slow exchange is the one that executes the
    # payment. Without a duration, a timeout and a bad payload are the same log line.
    log.info("wa_flow_response screen=%s keys=%d ms=%d sends=%d send_ms=%d bank_ms=%d",
             _screen_label(response.get("screen")), len(response.get("data") or {}),
             int((time.monotonic() - started) * 1000), waits.get("sends", 0),
             waits.get("send_ms", 0), waits.get("bank_ms", 0))
    return response


_CLIENT_ERROR_RE = re.compile(r"[a-z_-]{1,64}")

#: Sign-up pages long enough that a refusal printed at the top is off the screen
#: when Continue is tapped at the bottom.
_POP_UP_SCREENS = (SIGNUP_DETAILS, DETAILS_CHAIN, VERIFY_PASSWORD, VERIFY_RESUME)


def _pop_up_refusal(payload, response: dict) -> dict:
    """Repeat a refusal as WhatsApp's own pop-up (`error_message`), which shows
    wherever the customer is on the page. One pressed Continue 19 times in a
    minute without seeing why (26 Dec 2026). It is Meta's reserved key, not page
    data, so no published page has to declare it."""
    data = response.get("data") or {}
    if (isinstance(payload, dict) and payload.get("action") == "data_exchange"
            and response.get("screen") in _POP_UP_SCREENS and data.get("error")):
        data["error_message"] = str(data["error"]).removeprefix("⚠️").strip()
    return response


def _handle_flow_request(payload: dict) -> dict:
    if not isinstance(payload, dict):
        return _success_screen("Invalid request. Please start again in the chat.")
    action = payload.get("action", "")

    # Health check Meta fires against the endpoint.
    if action == "ping":
        return {"data": {"status": "active"}}

    data = payload.get("data", {}) or {}
    if not isinstance(data, dict):
        data = {}
    # WhatsApp telling us it could not show our last answer. The customer saw
    # "Something went wrong", so it is logged; only Meta's own error key is.
    if data.get("error_message"):
        key = str(data.get("error") or "")
        log.error("wa_flow_client_error screen=%s opening=%s error=%s",
                  _screen_label(payload.get("screen")), action == "INIT",
                  key if _CLIENT_ERROR_RE.fullmatch(key) else "other")
        return {"data": {"acknowledged": True}}

    token = payload.get("flow_token", "")
    if not isinstance(token, str) or len(token) > 128:
        return _result_screen("Invalid request. Please start again in the chat.", status="failed")

    # Release 2 menu form. Its token addresses the customer's LINK, not a
    # pending action, so a menu card works for as long as the chat link does.
    # A form opened from it is an ordinary pending action; once one exists the
    # session's token is translated to that action's own token and everything
    # below - the forms, the PIN, Done - runs exactly as for a form opened from
    # the chat.
    from .release2 import MENU_PREFIX
    if token.startswith(MENU_PREFIX):
        from .release2 import handle_menu_exchange
        handled, token = handle_menu_exchange(token, action, data)
        if handled is not None:
            return handled

    # "Done" normally ends the outcome page. If the first response was pending,
    # however, the rail may have settled after Meta rendered that page. Re-read
    # the ledger first, using the same brief wait as Confirm.
    # A terminal result is shown once, a still-pending result stays honest, and
    # the next Done exchange closes the Flow normally.
    if data.get("close") and action == "data_exchange":
        refreshed = _done_recheck(token)
        if refreshed is not None:
            return refreshed
        return _close_flow(token)

    from .login_flow import PREFIX as LOGIN_PREFIX, handle_login
    if str(token).startswith(LOGIN_PREFIX):
        return handle_login(token, action, data)

    # A signup setting its PIN uses the same published screen, addressed by a
    # prefixed token. Handled first so an onboarding token never falls through
    # to the money-action lookup.
    if str(token).startswith(_OB_PREFIX):
        ob = resolve_onboarding_token(token)
        if ob is None:
            return _success_screen(FORM_OVER if action == "INIT" else
                                   "This signup expired. Send us a message to start again.")
        # A signup contains several human-paced pages plus two out-of-band code
        # deliveries. Refresh its sliding deadline on every valid exchange so an
        # active customer is never expired merely because email or SMS was slow.
        from .router import _onboard_to
        _onboard_to(ob, ob.step)
        if action == "data_exchange":
            reopened = _reopened_signup_card(ob, payload.get("screen"), data)
            if reopened is not None:
                return reopened
            # Which page submitted is the onboarding's STEP, not the shape of
            # the posted data - same rule as the money session's dispatch.
            if ob.step == FLOW_PRIVACY_STATE:
                return _submit_privacy_consent(ob, data)
            if ob.step == FLOW_SIGNUP_STATE and ob.payload.get("details_form"):
                from .release2 import submit_signup_details_page
                return submit_signup_details_page(ob, data)
            if ob.step == FLOW_SIGNUP_STATE:
                return _submit_signup_details(ob, data)
            if ob.step == FLOW_VERIFY_PW_STATE:
                from .release2 import submit_verify_password
                # The page and its opening twin can both be in the chat; a
                # refusal must land on the one that was submitted.
                if payload.get("screen") in (VERIFY_PASSWORD, VERIFY_RESUME):
                    ob.payload["flow_screen"] = payload["screen"]
                return submit_verify_password(ob, data)
            if ob.step == FLOW_PHONE_STATE:
                return _submit_signup_phone(ob, data)
            if ob.step == FLOW_PHONE_CODE_STATE:
                return _submit_signup_phone_code(ob, data)
            if ob.step == FLOW_PASSWORD_STATE:
                return _submit_signup_password(ob, data)
            if ob.step == FLOW_BVN_STATE:
                from .release4 import submit_signup_bvn
                return submit_signup_bvn(ob, data)
            if ob.step == FLOW_ADDRESS_STATE:
                from .release4 import submit_signup_address
                return submit_signup_address(ob, data)
            if ob.step == FLOW_SIGNUP_PIN_STATE:
                from .release4 import submit_signup_pin
                return submit_signup_pin(ob, data)
            return _submit_onboarding_pin(ob, data)
        if action == "INIT":
            opening = _open_signup(ob)
            if opening is not None:
                return opening
        if ob.step == FLOW_PRIVACY_STATE:
            return _privacy_screen()
        if ob.step == FLOW_SIGNUP_STATE:
            return _signup_screen(screen=_flow_screen(ob, SIGNUP_SCREEN))
        if ob.step == FLOW_PHONE_STATE:
            return _signup_phone_screen()
        if ob.step == FLOW_PHONE_CODE_STATE:
            return _signup_phone_code_screen(ob)
        if ob.step == FLOW_VERIFY_PW_STATE:
            from .release2 import verify_password_screen
            return verify_password_screen(ob)
        if ob.step == FLOW_PASSWORD_STATE:
            return _signup_password_screen()
        if ob.step == FLOW_BVN_STATE:
            from .release4 import signup_bvn_screen
            return signup_bvn_screen(ob)
        if ob.step == FLOW_ADDRESS_STATE:
            from .release4 import signup_address_screen
            return signup_address_screen(ob)
        if ob.step == FLOW_SIGNUP_PIN_STATE:
            from .release4 import signup_pin_screen
            return signup_pin_screen(ob)
        return (_confirm_pin_screen() if ob.payload.get("flow_pin_hash")
                else _pin_screen(_ob_summary(ob), screen=_flow_screen(ob, PIN_SCREEN)))

    # A KYC identity step. Same reasoning as the PIN: a BVN or NIN typed into the
    # chat stays in the customer's own history forever - WhatsApp has no
    # view-once for text and lets only the sender delete - so it is collected in
    # the encrypted Flow instead.
    if str(token).startswith(_ID_PREFIX):
        pa = resolve_identity_token(token)
        if pa is None:
            return _success_screen(FORM_OVER if action == "INIT" else
                                   "This verification expired. Reply 8 in the chat to start again.")
        kind = pa.payload.get("id_kind", "BVN")
        if action == "data_exchange":
            if kind == "email":
                return _submit_email(pa, data)
            if kind == ACCOUNT_OTP:
                return _submit_account_otp(pa, data)
            # An armed challenge means this submit is the CODE, not the number:
            # the identity was accepted on the previous exchange of this session.
            if pa.payload.get("id_otp_hash"):
                return _submit_identity_otp(pa, data)
            return _submit_identity(pa, data)
        if kind == "email":
            return _email_step_screen(pa)
        if kind == ACCOUNT_OTP:
            return _account_otp_screen(pa)
        if pa.payload.get("id_otp_hash"):
            return _identity_otp_screen(pa)
        return _identity_screen(kind)

    if action == "INIT":
        # The money confirm opens through here (flow_action=data_exchange), so
        # this is the check that a re-tapped card gets: no live action, no PIN
        # pad. `resolve_flow_token` returns None for an action that is expired,
        # cancelled, mid-execution, or gone because the payment completed and the
        # executor cleared it - every one of which should end the card rather
        # than re-offer it.
        pa = resolve_flow_token(token)
        if pa is None:
            refreshed = _refresh_pending_result(token)
            if refreshed is not None:
                return refreshed
            recorded = _refresh_recorded_result(token)
            if recorded is not None:
                return recorded
            return _success_screen(
                "This request has ended. Check the chat for its outcome, or start again there.")
        # A Release 3 form is marked on the payload it was opened with, so a
        # session finishes on the screens it started on whatever the flag says now.
        from . import release3
        if pa.state == FLOW_FORM_STATE and release3.is_send_money(pa):
            return release3.send_money_screen_for(pa)
        if pa.state == FLOW_FORM_STATE:
            return _transfer_form_screen()
        if pa.state == FLOW_VTU_STATE and release3.is_vtu_form(pa):
            return release3.vtu_form_screen_for(pa)
        if pa.state == FLOW_VTU_STATE:
            return _vtu_screen_for(pa)
        if pa.state == FLOW_BILL_STATE:
            from . import release4
            if release4.is_bill_type(pa):
                return release4.bill_type_screen_for(pa)
            from .release2 import bill_screen_for
            return bill_screen_for(pa)
        if pa.action_type == "setpin":
            return _set_pin_screen(pa)
        return _open_pin_screen(pa)

    if action == "data_exchange":
        # Which screen submitted is the pending action's STATE, not the shape of
        # the data it posted. The form and the PIN pad are two exchanges on one
        # session, and sniffing for a field name would misroute the moment a
        # screen gains or loses one.
        pa = resolve_flow_token(token)
        # The PIN pad is armed, but what arrived is not a PIN: the customer tapped
        # back from PIN_CHAIN to the form and pressed Continue again. That is the
        # form, and checking it as a PIN would burn a shared lockout attempt on a
        # blank one (and cancel the payment on the second) for nothing they typed.
        if (pa is not None and pa.state == FLOW_PIN_STATE and "pin" not in data
                and pa.action_type != "setpin"):
            if not _return_to_form(pa):
                # No form behind this pad (armed from the chat, or a ladder that
                # does not record one): show the pad again, uncounted.
                return _pin_screen(_pa_screen_fields(pa), screen=_flow_screen(pa, PIN_SCREEN),
                                   error="Enter your PIN to confirm this payment, or close "
                                         "this and start again in the chat to change it.")
        # A form opened from the menu sits on a chained twin (TRANSFER_CHAIN,
        # VTU_CHAIN); its error re-renders must answer that twin, not the root.
        # Read BEFORE the handler runs: _submit_vtu mutates this same payload.
        from .release2 import on_twin
        standing = _flow_screen(pa, "") if pa is not None else ""
        from . import release3
        if pa is not None and pa.state == FLOW_FORM_STATE and release3.is_send_money(pa):
            return release3.submit_send_money(pa, token, data)
        if pa is not None and pa.state == FLOW_VTU_STATE and release3.is_vtu_form(pa):
            return release3.submit_vtu_form(pa, data)
        if pa is not None and pa.state == FLOW_FORM_STATE:
            return on_twin(standing, _submit_transfer_form(token, data))
        if pa is not None and pa.state == FLOW_VTU_STATE:
            return on_twin(standing, _submit_vtu(pa, data))
        if pa is not None and pa.state == FLOW_BILL_STATE:
            from . import release4
            if release4.is_bill_type(pa):
                return release4.submit_bill_type(pa, data)
            from .release2 import submit_bill
            return submit_bill(pa, data)
        return _submit_pin(token, data)

    # BACK / unknown actions: re-render the PIN screen if we can, else a terminal.
    pa = resolve_flow_token(token)
    return (_pin_screen(_pa_screen_fields(pa), screen=_flow_screen(pa, PIN_SCREEN))
            if pa else _success_screen("Session ended."))


#: Payload key: the state and page of the form that armed this PIN pad.
_FORM_BEHIND_PIN = "form_behind_pin"


def _remember_form(pa) -> None:
    """Record the form arming the PIN pad, so a resubmit from it (the device's
    back arrow leaves PIN_CHAIN without telling the endpoint) can be handed back
    to that form. Called before flow_screen is moved on to PIN_CHAIN."""
    pa.payload[_FORM_BEHIND_PIN] = {"state": pa.state, "screen": _flow_screen(pa, "")}


#: How long a PIN page left open can still matter. Its payment is gone well before.
_PAD_TTL = 600


def _pad_key(pa) -> str:
    """One Flow session: every PIN page opened from a menu card, or from the
    action's own card, sends its PIN back on the same token."""
    return f"wa_pad:{pa.payload.get('menu_session') or f'{pa.pk}:{pa.created.timestamp()}'}"


def _pad_says(fields) -> str:
    fields = fields if isinstance(fields, dict) else {}
    said = "\n".join(str(fields.get(key) or "") for key in ("amount", "recipient", "details"))
    return hashlib.sha256(said.encode()).hexdigest()


def put_on_pad(pa, fields: dict) -> None:
    """`fields` are about to be shown on a PIN page of this session."""
    from django.core.cache import cache

    pa.payload["flow_fields"] = fields
    try:
        key, says = _pad_key(pa), _pad_says(fields)
        if not cache.add(key, says, _PAD_TTL) and cache.get(key) != says:
            cache.set(key, "changed", _PAD_TTL)
    except Exception:  # noqa: BLE001 - never lose a payment page to the cache
        log.warning("wa_pad_not_recorded pa=%s", pa.pk, exc_info=True)


def _typed_under_another(pa) -> bool:
    """Whether the right PIN just given may have been typed on a page showing some
    other payment. True once per change; the caller shows this one and asks again.

    A PIN page sends back the PIN and nothing about what it was showing, and one
    card opened on two phones linked to the same WhatsApp is one session. While the
    customer typed theirs under "ADA EZE", the other phone could fill in the form
    again, or pick another item off the same menu card, and the PIN paid that.
    Someone who corrects their own form is asked once more too: from here the two
    look the same. A PIN page that sent back what it showed would tell them apart,
    but that needs the Flow published again.
    """
    from django.core.cache import cache

    try:
        key, says = _pad_key(pa), _pad_says(_pa_screen_fields(pa))
        if cache.get(key) in (None, says):
            cache.delete(key)
            return False
        cache.set(key, says, _PAD_TTL)
        return True
    except Exception:  # noqa: BLE001
        log.warning("wa_pad_not_checked pa=%s", pa.pk, exc_info=True)
        return False


def _return_to_form(pa) -> bool:
    """Put `pa` back on the form recorded by _remember_form, so the ordinary
    dispatch below re-runs every check on what was resubmitted and re-arms the
    pad with it. The session's PIN tries are kept: going back does not refill
    them. False when no form armed this pad."""
    from .router import _touch

    form = pa.payload.get(_FORM_BEHIND_PIN)
    if not isinstance(form, dict) or form.get("state") not in (FLOW_FORM_STATE, FLOW_VTU_STATE):
        return False
    pa.payload["flow_screen"] = form.get("screen") or ""
    _touch(pa, state=form["state"], payload=pa.payload)
    return True


def _open_pin_screen(pa) -> dict:
    """The PIN pad for a FRESH open of a live payment.

    Two things this does that a re-render must not.

    It answers on PIN_SCREEN, always - never the `flow_screen` the session last
    sat on. PIN_CHAIN and PIN_RETRY are not routing roots, and Meta refuses a
    non-root as a Flow's first screen ("Specified screen X is not allowed as
    first screen of this flow", error 131009). A customer who mistyped their PIN,
    closed the card and tapped it again would otherwise be answered with
    PIN_RETRY and the card simply would not open.

    And it resets `flow_screen` to match, so the next error render navigates
    forward from where the device actually is rather than from where a previous
    session left off.

    The fields are rebuilt rather than replayed, so the balance shown is the one
    at OPEN time. Under `navigate` it was necessarily the balance at send time -
    which on a card tapped an hour later was simply a stale number on the screen
    the customer checks before spending.
    """
    from .router import (_clear_actions, _flow_fields, _has_live_funds,
                         _unavailable_product_for_action)

    unavailable = _unavailable_product_for_action(pa)
    if unavailable:
        _clear_actions(pa.msisdn)
        return _success_screen(unavailable, status="failed")

    if not _has_live_funds(pa, pa.user, notify=False):
        return _success_screen(
            "Insufficient balance for this payment now. You were not charged. Check your balance in the chat, then start again.",
            status="failed")

    fields = _flow_fields(pa)
    put_on_pad(pa, fields)
    pa.payload["flow_screen"] = PIN_SCREEN
    pa.save(update_fields=["payload"])
    return _pin_screen(fields, screen=PIN_SCREEN)


def _confirm_pin_screen(error: str = "") -> dict:
    """Routing is forward-only, so a mismatch cannot send the customer back to
    PIN_SCREEN - the held first entry stays authoritative and the error says how
    to start over instead (cancel in the chat).

    An ERROR render answers with the retry twin. From PIN_CONFIRM that is a
    routed navigation and the masked box arrives EMPTY. From the twin itself it
    is a same-screen re-render, and the box does NOT arrive empty - WhatsApp
    keeps a form's client-side value on a same-id answer, so the digits that just
    failed are still in it. That second render is therefore capped by the CALLERS
    (_PIN_CONFIRM_ATTEMPTS), which is where the counting has to live: this
    function takes no container and cannot count."""
    return {"screen": PIN_CONFIRM_RETRY if error else PIN_CONFIRM,
            "data": {"amount": "Re-enter your PIN",
                     "recipient": "Type the same 6 digits again to confirm",
                     "details": "",
                     "error": error or ""}}


def _signup_screen(error: str = "", screen: str = "") -> dict:
    # The refusal is flagged loudly: a same-screen re-render keeps the typed
    # values (right for visible fields), so without a marker "we didn't accept
    # that" reads as "nothing happened".
    return {"screen": screen or SIGNUP_SCREEN,
            "data": {"error": f"⚠️ {error}" if error else ""}}


#: Bump when the notice's WORDING changes, not when a policy page is edited.
#: What is recorded against a customer is which version of THIS text they were
#: shown; a silent edit that left the version alone would make the stored
#: consent claim something the customer never actually read.
#: The published form sends its version with Continue ("notice"), because the form
#: is published by hand after this code deploys and old cards stay in chats. A
#: form that sends none is the one from before that.
PRIVACY_NOTICE_VERSION = "2026-09-05"
PRIVACY_NOTICE_VERSIONS = (PRIVACY_NOTICE_VERSION, "2026-12-25")


def privacy_screen_live() -> bool:
    """Is PRIVACY_NOTICE actually PUBLISHED on Meta's side yet?

    The Flow JSON and this code are a contract and the publish is a manual step,
    so the code can reach production before the screen does. That is normally a
    degraded screen; here it would be fatal, because this is the FIRST screen a
    signup opens on — Meta rejects an unpublished first screen outright (131009)
    and there is no partial signup to fall back to. Hence: default OFF, and the
    caller opens on SIGNUP_SCREEN exactly as before until this is flipped.
    """
    return bool((getattr(settings, "WHATSAPP_FLOW", {}) or {}).get("PRIVACY_SCREEN"))


def _privacy_screen() -> dict:
    links = getattr(settings, "ZITCH_LINKS", {}) or {}
    return {"screen": PRIVACY_NOTICE,
            "data": {"privacy_url": links.get("PRIVACY", ""),
                     "terms_url": links.get("TERMS", "")}}


def verify_resume_live() -> bool:
    """Is VERIFY_RESUME published? Until it is, a sign-up reopened at the SMS
    code opens on the details page instead (see _open_signup)."""
    return _release2_flag("VERIFY_RESUME_SCREEN")


def _open_signup(ob) -> dict | None:
    """The page "Continue sign-up" opens on.

    WhatsApp opens a form only on a page no other page leads to. The step's own
    page is usually one that others lead to, so each step answers its opening
    twin here. None leaves the step to its ordinary page."""
    from .router import _onboard_to

    def stand_on(screen):
        ob.payload["flow_screen"] = screen
        _onboard_to(ob, ob.step)

    if ob.step == FLOW_SIGNUP_STATE:
        stand_on(SIGNUP_DETAILS if ob.payload.get("details_form") else SIGNUP_SCREEN)
        return _signup_screen(screen=ob.payload["flow_screen"])
    if ob.step == FLOW_VERIFY_PW_STATE and verify_resume_live():
        from .release2 import verify_password_screen

        stand_on(VERIFY_RESUME)
        return verify_password_screen(ob)
    if ob.step in (FLOW_VERIFY_PW_STATE, FLOW_PHONE_STATE, FLOW_PHONE_CODE_STATE,
                   FLOW_PASSWORD_STATE):
        # No opening page for this step: the details again, then a new code. The
        # number can be changed there, so the old number's proof must not carry over.
        for key in ("phone_verified_flow", "phone_code_hash", "phone_code_exp",
                    "phone_code_attempts"):
            ob.payload.pop(key, None)
        ob.step = FLOW_SIGNUP_STATE
        if details_screen_live():
            ob.payload["details_form"] = True
        stand_on(SIGNUP_DETAILS if ob.payload.get("details_form") else SIGNUP_SCREEN)
        return _signup_screen(error="Please enter your details again and we'll send you a new code.",
                              screen=ob.payload["flow_screen"])
    if ob.step == FLOW_PIN_STATE:
        # PIN_CONFIRM can't open a form either, so choosing the PIN starts again.
        ob.payload.pop("flow_pin_hash", None)
        stand_on(PIN_SCREEN)
        return _pin_screen(_ob_summary(ob), screen=PIN_SCREEN)
    return None


def _reopened_signup_card(ob, source, data: dict) -> dict | None:
    """Answer a signup card reopened after the signup moved past its first page.

    Signup cards open with flow_action=navigate: WhatsApp renders the first page
    from the message itself, so an old card always reopens on it, whatever step
    the signup has since reached. Dispatching that submit by the STEP answered
    PRIVACY_NOTICE with VERIFY_PASSWORD - a route the published Flow refuses -
    and the customer who came back to finish was shown "Something went wrong"
    on every tap (6 Dec 2026). Returns None for an ordinary submit.
    """
    entry_steps = {PRIVACY_NOTICE: FLOW_PRIVACY_STATE,
                   SIGNUP_SCREEN: FLOW_SIGNUP_STATE, SIGNUP_DETAILS: FLOW_SIGNUP_STATE}
    owner = entry_steps.get(source)
    if owner is None or owner == ob.step:
        return None
    if source == PRIVACY_NOTICE and ob.step == FLOW_SIGNUP_STATE:
        # Consent given, form not yet sent: the notice routes to the form, so
        # this card can simply carry on.
        return _submit_privacy_consent(ob, data)
    log.info("wa_signup_card_reopened from=%s", _screen_label(source))
    from .router import send_signup_resume
    if send_signup_resume(ob):
        return _success_screen("Your sign-up is already further along. Close this form and "
                               "tap *Continue sign-up* in the chat to pick up where you left off.")
    return _success_screen("Your sign-up is saved. Close this form and send any message in "
                           "the chat to continue where you left off.")


def _submit_privacy_consent(ob, data: dict) -> dict:
    """Record the consent, then open the form it gates.

    The timestamp is stamped on the ONBOARDING row and copied onto the User at
    the end of signup, because no User exists yet at this point — the whole
    reason WaOnboarding exists. Storing it here means an abandoned signup leaves
    no consent claim behind, which is correct: consent belongs to an account
    that was actually created.
    """
    from .router import _onboard_to

    ob.payload["privacy_consent_at"] = timezone.now().isoformat()
    shown = data.get("notice")
    ob.payload["privacy_consent_version"] = (
        shown if shown in PRIVACY_NOTICE_VERSIONS else PRIVACY_NOTICE_VERSION)
    if details_screen_live():
        # Release 2: the one-page details form, via its chained twin.
        ob.payload["details_form"] = True
        ob.payload["flow_screen"] = DETAILS_CHAIN
        _onboard_to(ob, FLOW_SIGNUP_STATE)
        return _signup_screen(screen=DETAILS_CHAIN)
    ob.payload["flow_screen"] = SIGNUP_CHAIN
    _onboard_to(ob, FLOW_SIGNUP_STATE)
    return _signup_screen(screen=SIGNUP_CHAIN)


def _submit_signup_details(ob, data: dict) -> dict:
    """The signup form: names + email in ONE private screen, then straight into
    the phone page on the same open Flow - the whole signup with zero chat
    round-trips. The same validation the chat path applies, because two entry
    points must not disagree on what a valid signup is. The email is only
    COLLECTED here, unverified, exactly like the chat path - the KYC ladder's
    OTP proves it later.
    """
    error, fields = signup_details_error(data)
    if error:
        return _signup_screen(error=error, screen=_flow_screen(ob, SIGNUP_SCREEN))
    ob.payload.update(fields)
    from .router import _onboard_to

    _onboard_to(ob, FLOW_PHONE_STATE)
    return _signup_phone_screen()


def signup_details_error(data: dict):
    """(error, fields) for the names + email half of signup.

    One validator for every page that collects them - SIGNUP_SCREEN and the
    one-page SIGNUP_DETAILS - because two entry points must not disagree on what
    a valid signup is. `fields` is only meaningful when `error` is "".
    """
    import re

    from accounts.models import User

    first = str(data.get("first_name", "")).strip()[:40]
    last = str(data.get("last_name", "")).strip()[:40]
    email = str(data.get("email", "")).strip().lower()
    if len(first) < 2 or len(last) < 2:
        return "Please enter your first and last name.", {}
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return "That doesn't look like an email address.", {}
    if User.objects.filter(email__iexact=email).exists():
        # Recovery looks accounts up by email; a duplicate would make reset
        # codes ambiguous - refused at entry, exactly like the chat path.
        return "That email is already on a Zitch account - use a different one.", {}
    return "", {"first_name": first, "last_name": last, "email": email}


def signup_phone_error(data: dict):
    """(error, digits) for the account phone number, normalised to local
    0XXXXXXXXXXX. Shared by SIGNUP_PHONE and SIGNUP_DETAILS."""
    from accounts.models import User

    digits = "".join(ch for ch in str(data.get("phone", "")) if ch.isdigit())
    if digits.startswith("234") and len(digits) == 13:
        digits = "0" + digits[3:]
    if len(digits) != 11 or not digits.startswith("0"):
        return "Enter the 11-digit number, e.g. 08012345678.", ""
    if User.objects.filter(phone=digits).exists() or User.objects.filter(username=digits).exists():
        return ("That number already has a Zitch account. Close this form and reply 2 "
                "from its registered WhatsApp number to sign in securely."), ""
    return "", digits


def _signup_phone_screen(error: str = "") -> dict:
    return {"screen": SIGNUP_PHONE,
            "data": {"error": f"⚠️ {error}" if error else ""}}


def _submit_signup_phone(ob, data: dict) -> dict:
    """The account phone number. Normalised to local 0XXXXXXXXXXX; refused with
    the reason when it is malformed or already on another account."""
    error, digits = signup_phone_error(data)
    if error:
        return _signup_phone_screen(error=error)
    ob.payload["phone"] = digits
    from .router import _onboard_to, send_onboarding_phone_code

    # Every sign-up proves the phone by SMS code (17 Nov 2026), including the
    # number they are chatting from.
    if send_onboarding_phone_code(ob):
        if verify_password_live():
            # Release 2: the code and the app password on one page.
            from .release2 import open_verify_password

            return open_verify_password(ob)
        _onboard_to(ob, FLOW_PHONE_CODE_STATE)
        return _signup_phone_code_screen(ob)
    return _signup_phone_screen(
        error="We couldn't send an SMS to that number. Check it and try again.")


def signup_password_live() -> bool:
    """Is SIGNUP_PASSWORD actually PUBLISHED on Meta's side yet?

    Same gate, and the same hard-won reason, as result_screen_live(): the Flow
    JSON ships in this repo but is published by hand, so this code can reach
    production before the screen does - and answering with a screen Meta has
    never heard of is the "Couldn't load content. Try again later." failure, here
    in the middle of somebody's signup.

    Defaults OFF. While it is off, signup behaves exactly as it does today: the
    account is created with no app password, and the customer sets one with
    "Forgot password" in the app. Flip WHATSAPP_FLOW['PASSWORD_SCREEN'] on once
    `publish_flow` lists SIGNUP_PASSWORD among the live screens.
    """
    return bool((getattr(settings, "WHATSAPP_FLOW", {}) or {}).get("PASSWORD_SCREEN", False))


def _release2_flag(name: str) -> bool:
    """The Release 2 gates. Same contract as signup_password_live(): each screen
    ships in pin_flow.json with this code, but Meta serves the copy published by
    hand AFTER the deploy, so each one defaults OFF and the code behaves exactly
    as before until an operator confirms the publish and flips the flag."""
    return bool((getattr(settings, "WHATSAPP_FLOW", {}) or {}).get(name, False))


def details_screen_live() -> bool:
    """SIGNUP_DETAILS / DETAILS_CHAIN: names, phone and email on one page."""
    return _release2_flag("DETAILS_SCREEN")


def verify_password_live() -> bool:
    """VERIFY_PASSWORD: the SMS code and the app password on one page."""
    return _release2_flag("VERIFY_PASSWORD_SCREEN")


def login_one_screen_live() -> bool:
    """LOGIN_SCREEN / LOGIN_RETRY: the email code and the PIN on one page."""
    return _release2_flag("LOGIN_ONE_SCREEN")


def bill_form_live() -> bool:
    """BILL_SCREEN / BILL_CHAIN / BILL_AMOUNT: electricity in the secure form."""
    return _release2_flag("BILL_FORM")


def menu_form_live() -> bool:
    """MENU (+ TRANSFER_CHAIN / VTU_CHAIN): the menu as a form."""
    return _release2_flag("MENU_FORM")


def vtu_one_screen_live() -> bool:
    """Release 3. VTU_FORM / VTU_FORM_CHAIN / VTU_PLAN: airtime or data on one page."""
    return _release2_flag("VTU_ONE_SCREEN")


def transfer_form_v2_live() -> bool:
    """Release 3. SEND_MONEY / SEND_MONEY_CHAIN: the redesigned send-money form."""
    return _release2_flag("TRANSFER_FORM_V2")


def bill_cable_form_live() -> bool:
    """Release 4. BILL_TYPE / BILL_TYPE_CHAIN / CABLE_SCREEN / CABLE_PLAN: "Which
    bill?" in the form, and cable TV paid in it."""
    return _release2_flag("BILL_CABLE_FORM")


def signup_bvn_live() -> bool:
    """Release 4. SIGNUP_BVN / SIGNUP_BVN_RETRY / SIGNUP_ADDRESS: the BVN with the
    bank's SMS code, and the home address, inside the sign-up form."""
    return _release2_flag("SIGNUP_BVN_FORM")


def signup_link_live() -> bool:
    """The sign-up link (whatsapp/signup_web.py): after the password, the chat
    sends one web page for BVN, NIN, face check, address and PIN, in place of
    the form's own BVN and address pages. Needs the Release 4 sign-up, which
    opens the account at the password."""
    return _release2_flag("SIGNUP_LINK") and signup_bvn_live()


def design_v5_live() -> bool:
    """Release 5. The approved design on the published pages: the PIN page's own
    title and button (`title`, `cta`), the "How much?" electricity page without
    the old details block, and SIGNUP_PIN / SIGNUP_PIN_RETRY ("Create your PIN"
    after the address). Each changes a screen's data contract, and the live Flow
    rejects an undeclared property, so the old contract is kept until the new
    Flow is published and this flag is flipped with WHATSAPP_FLOW_ID."""
    return _release2_flag("DESIGN_V5")


def pin_contract(data: dict) -> dict:
    """Drop the Release 5 PIN properties while the published Flow predates them."""
    if not design_v5_live():
        data.pop("cta", None)
        data.pop("title", None)
    return data


def _signup_password_screen(error: str = "") -> dict:
    return {"screen": SIGNUP_PASSWORD,
            "data": {"summary": "This is the password you'll use to sign in to "
                                "the Zitch app. Your PIN comes next.",
                     "error": f"⚠️ {error}" if error else ""}}


def _submit_signup_password(ob, data: dict) -> dict:
    """The app password, typed twice on one encrypted screen.

    Both boxes are on the same screen rather than across two round-trips (which
    is how the PIN does it) because a Flow screen can hold two masked inputs and
    the published PIN pad holds one. Typing it twice is the point: this is the
    credential the customer will next use days later, from a different device,
    with no way to see what they typed.

    What is NEVER done here: keep the password. It is validated, hashed, and only
    the hash is written to the onboarding row - so a signup abandoned halfway,
    or a database read by anyone, yields a hash and not a credential. The raw
    string exists for the length of this function and is never logged, never put
    on a screen, and never sent to the chat.
    """
    from django.contrib.auth.hashers import make_password

    password = str(data.get("password", ""))
    rejection = signup_password_error(ob, data)
    if rejection:
        return _signup_password_screen(error=rejection)
    ob.payload["flow_pw_hash"] = make_password(password)
    from .release4 import signup_after_password
    following = signup_after_password(ob)
    if following is not None:
        return following
    ob.step = FLOW_PIN_STATE
    ob.payload["flow_screen"] = PIN_CHAIN
    ob.save(update_fields=["payload", "step"])
    return _pin_screen(_ob_summary(ob), screen=PIN_CHAIN)


def keep_signup_secret(ob, data: dict) -> None:
    """Hold what the code page chose, only ever as a hash.

    The page asks for the 6-digit PIN (26 Dec 2026). A form opened from the copy
    published before that still posts an app password, and is taken as one."""
    from django.contrib.auth.hashers import make_password

    if "pin" in data:
        ob.payload["signup_pin_hash"] = make_password(str(data["pin"]))
    else:
        ob.payload["flow_pw_hash"] = make_password(str(data.get("password", "")))


def signup_secret_error(ob, data: dict) -> str:
    """Why the PIN (or the older page's password) is refused, or ""."""
    from accounts.models import transaction_pin_rejection

    if "pin" not in data:
        return signup_password_error(ob, data)
    pin = str(data["pin"] or "")
    if not re.fullmatch(r"[0-9]{6}", pin):
        return "Your PIN must be exactly 6 digits."
    if pin != str(data.get("confirm_pin") or ""):
        return "Those PINs don't match. Enter the same 6 digits in both boxes."
    rejected = transaction_pin_rejection(pin)
    return (rejected.rstrip(".") + ".") if rejected else ""


def signup_password_error(ob, data: dict) -> str:
    """Why the posted password pair is refused, or "" when it is acceptable.

    Shared by SIGNUP_PASSWORD and the Release 2 VERIFY_PASSWORD page so the two
    cannot disagree about what a valid app password is. Never echoes the input.
    """
    from accounts.models import password_rejection

    password = str(data.get("password", ""))
    confirm = str(data.get("confirm_password", ""))
    if not password:
        return "Please choose a password."
    # Mismatch first: telling someone their two entries differ is more useful
    # than critiquing the composition of one they may have mistyped.
    if password != confirm:
        return "Those two passwords don't match. Try again."
    # The same rule the app's own endpoints apply - one function, so the two
    # front doors cannot disagree about what a valid password is.
    return password_rejection(password, _ob_user_shape(ob)) or ""


def _ob_user_shape(ob):
    """An unsaved User carrying just the signup's own details, so Django's
    similarity validator can refuse a password that IS the customer's name or
    email. Unsaved deliberately - the real account does not exist yet, and this
    must never touch the database."""
    from accounts.models import User

    return User(username=(ob.payload.get("phone") or ""),
                email=(ob.payload.get("email") or ""),
                first_name=(ob.payload.get("first_name") or ""),
                last_name=(ob.payload.get("last_name") or ""))


def _signup_to_pin(ob) -> dict:
    """The step after the phone is settled: the app password when that screen is
    published, otherwise straight to the PIN as before.

    VERIFY_PASSWORD_SCREEN implies the password step: that release collects the
    password with the SMS code, so the no-SMS branch (the phone IS the WhatsApp
    number) must ask for it too, on the existing SIGNUP_PASSWORD page."""
    if ((signup_password_live() or verify_password_live())
            and not ob.payload.get("flow_pw_hash")):
        ob.step = FLOW_PASSWORD_STATE
        ob.save(update_fields=["step"])
        return _signup_password_screen()
    from .release4 import signup_after_password
    following = signup_after_password(ob)
    if following is not None:
        return following
    ob.payload["flow_screen"] = PIN_CHAIN   # SIGNUP pages route to PIN_CHAIN
    ob.step = FLOW_PIN_STATE
    ob.save(update_fields=["payload", "step"])
    return _pin_screen(_ob_summary(ob), screen=PIN_CHAIN)


def _signup_phone_code_screen(ob, error: str = "") -> dict:
    masked = f"•••••{(ob.payload.get('phone') or '')[-4:]}"
    return {"screen": SIGNUP_PHONE_CODE,
            "data": {"summary": f"We sent a 6-digit code by SMS to {masked}.",
                     "error": f"⚠️ {error}" if error else ""}}


def _submit_signup_phone_code(ob, data: dict) -> dict:
    """The SMS code proving the typed number is really theirs."""
    from .router import check_onboarding_phone_code

    status, message = check_onboarding_phone_code(ob, str(data.get("phone_code", "")))
    if status != "ok":
        # A wrong, expired or locked code keeps the sign-up; the message says
        # what to do (wait 10 minutes, or ask for a new code).
        return _signup_phone_code_screen(ob, error=message)
    return _signup_to_pin(ob)


def _ob_summary(ob) -> str:
    return ("Re-enter your new PIN to confirm" if ob.payload.get("flow_pin_hash")
            else "Create a 6-digit PIN to authorise payments")


def _submit_onboarding_pin(ob, data: dict) -> dict:
    """Set-then-confirm across two data_exchange round-trips on the SAME published
    screen, so the signup PIN is typed into the encrypted Flow and never becomes a
    chat message. The first submit holds only a hash; the second must match it."""
    from accounts.models import transaction_pin_rejection
    from django.contrib.auth.hashers import check_password, make_password

    from .router import finish_onboarding_from_flow

    pin = str(data.get("pin", "")).strip()
    held = ob.payload.get("flow_pin_hash") or ""
    if not held:
        rejected = transaction_pin_rejection(pin)
        if rejected:
            # Land on the empty twin, not a re-render of the screen we are on.
            # WhatsApp keeps a form's client-side value whenever the endpoint
            # answers with the SAME screen id, so re-rendering here would leave
            # the refused PIN sitting in a box the customer cannot see and one
            # Confirm tap would resubmit the identical weak PIN, looping on the
            # same error. This is the same reason wrong-PIN uses PIN_RETRY and
            # confirm-mismatch uses PIN_CONFIRM_RETRY; the create step was the
            # one masked-PIN error path still missing it. PIN_RETRY is a legal
            # forward route from both PIN_SCREEN and PIN_CHAIN and itself routes
            # on to PIN_CONFIRM, so the confirm step stays reachable.
            #
            # And only ONCE. transaction_pin_rejection is a policy check with no
            # counter of its own, so a third refusal would answer PIN_RETRY onto
            # PIN_RETRY and retain the digits - with nothing to stop it, on a
            # container that lives for ONBOARD_TTL (15 minutes), which makes this
            # the most reachable instance of the retained-box trap in the module,
            # not the least.
            tries = int(ob.payload.get("pin_policy_tries", 0)) + 1
            if tries >= _PIN_CREATE_ATTEMPTS:
                # Budget spent for THIS session. Reset it rather than persisting
                # the exhaustion: the cap exists to stop a render loop inside one
                # open form, and client-side field state dies with the session -
                # so re-tapping the card is a genuinely fresh, empty start and
                # should get a fresh budget. Persisting the count would leave the
                # signup row alive (below) pointing at a card that terminates on
                # the customer's very next keystroke, forever.
                ob.payload["pin_policy_tries"] = 0
                ob.save(update_fields=["payload"])
                # No _clear_actions: this holds a WaOnboarding, not a
                # PendingAction, and that is not its teardown. Left intact, the
                # signup resumes from the card or expires on its own TTL.
                return _success_screen("That PIN isn't one we can accept - it can't be six "
                                       "of the same digit or a run like 123456. Tap the "
                                       "secure screen above to try again.")
            ob.payload["pin_policy_tries"] = tries
            ob.payload["flow_screen"] = PIN_RETRY
            ob.save(update_fields=["payload"])
            return _pin_screen(_ob_summary(ob), error=rejected.rstrip(".") + ".",
                               screen=PIN_RETRY)
        ob.payload["flow_pin_hash"] = make_password(pin)   # never the raw PIN
        ob.save(update_fields=["payload"])
        return _confirm_pin_screen()

    if not check_password(pin, held):
        # Capped for the same reason as the create step: the first mismatch
        # navigates PIN_CONFIRM -> PIN_CONFIRM_RETRY and arrives empty, but a
        # second would answer PIN_CONFIRM_RETRY onto itself and hold the digits
        # that just failed - in a field the customer cannot read to correct.
        # The counting lives here because _confirm_pin_screen takes no container.
        tries = int(ob.payload.get("pin_confirm_tries", 0)) + 1
        if tries >= _PIN_CONFIRM_ATTEMPTS:
            # Reset the session budget, and drop the held first entry too: the
            # customer could not reproduce it, so keeping it authoritative would
            # make the next session unwinnable. Re-tapping the card starts the
            # create-then-confirm pair over from an empty box.
            ob.payload["pin_confirm_tries"] = 0
            ob.payload.pop("flow_pin_hash", None)
            ob.save(update_fields=["payload"])
            return _success_screen("Those didn't match. Tap the secure screen above to "
                                   "choose your PIN again.")
        ob.payload["pin_confirm_tries"] = tries
        ob.save(update_fields=["payload"])
        return _confirm_pin_screen(error="Those didn't match - enter the same PIN you "
                                         "chose on the first screen, or reply \"cancel\" "
                                         "in the chat to start over.")

    try:
        message = finish_onboarding_from_flow(ob, pin)
    except Exception:  # noqa: BLE001 - never leak a stack into the Flow
        log.exception("onboarding flow completion failed for ob=%s", ob.id)
        return _success_screen("Something went wrong finishing your signup. Send us a message to try again.")
    return _success_screen(message)


def _submit_identity(pa, data: dict) -> dict:
    """Take a BVN/NIN from the encrypted Flow and hand it to the same verification
    the chat path uses - one implementation, so the two entry points cannot drift
    on what counts as valid, what gets hashed, or what is queued for review.

    The number is never echoed back into a screen, and never reaches the chat.
    """
    import re

    from .router import _MAX_ID_ATTEMPTS, _account_submit_identity, _kyc_submit_identity

    # For account setup, the WhatsApp menu stores the selected rail as id_type;
    # do not let a default/old id_kind turn a NIN submission into BVN.
    kind = pa.payload.get("id_kind") or pa.payload.get("id_type") or "bvn"
    if pa.action_type == "add_account" and pa.payload.get("id_type") in ("bvn", "nin"):
        kind = pa.payload["id_type"]
    number = "".join(ch for ch in str(data.get("number", "")) if ch.isdigit())
    if not re.fullmatch(r"\d{11}", number):
        # The retry twin, so the masked box comes back empty - same reasoning as
        # a rejected number, minus the attempt: a typo is not a verdict.
        pa.payload["flow_screen"] = IDENTITY_RETRY
        pa.save(update_fields=["payload"])
        return _identity_screen(kind, error="That should be exactly 11 digits.",
                                screen=IDENTITY_RETRY)

    try:
        # A verified BVN whose account callback was missed cannot be recreated by
        # SMS: the provider sees a duplicate customer. Its documented face route
        # completes the original account creation. The raw BVN remains inside the
        # encrypted Flow and is passed only to the bank-hosted one-time session.
        if pa.payload.get("id_purpose") in ("account_face", "face"):
            from .router import _clear_actions, _face_account_setup_held, _send_identity_face_option

            if _face_account_setup_held(pa.user):
                _clear_actions(pa.msisdn)
                return _success_screen(
                    "Your identity check is already complete or processing. "
                    "Return to the chat and reply 6 to check your funding account; "
                    "you do not need to repeat face verification.")

            if _send_identity_face_option(pa, pa.user, pa.msisdn, kind, number,
                                          account_setup=pa.payload.get("id_purpose") == "account_face"):
                return _success_screen("Face verification is ready. Open the secure face link in the chat. Your result will be confirmed after the bank completes its check.")
            return _success_screen("Face verification is temporarily unavailable. Return to the chat and try verification again shortly.")
        # Both entry points collect the same number on the same screen; what
        # happens next is the action's business, not this module's.
        if pa.action_type == "add_account":
            # Persist the selected BVN/NIN rail before provisioning and OTP.
            if kind in ("bvn", "nin"):
                pa.payload["id_type"] = kind
                pa.save(update_fields=["payload"])
            outcome = _account_submit_identity(pa, pa.user, pa.msisdn, number,
                                               in_flow=True)
            if outcome == "otp":
                # The bank accepted the ID and sent its SMS code - collected on
                # the NEXT PAGE of this same session, not a second flow message.
                pa.refresh_from_db()
                return _account_otp_screen(pa)
            if outcome == "face":
                return _success_screen(
                    "Open the secure face-verification link in the chat. "
                    "Your verification changes only after the bank confirms it.")
            if outcome == "processing":
                return _success_screen(
                    "Your bank accepted the verification code. Account setup is processing. "
                    "You do not need to submit your identity or code again.")
            if outcome == "adopted":
                return _success_screen("Account found ✅ — see the chat for the bank-upgrade step.")
            if outcome == "upgrade":
                # The account is open; only the identity is blocked. Closing on
                # the failure screen below would say setup failed, which the
                # chat is at that moment denying.
                return _success_screen(
                    "Your account is ready. Further identity checks are needed for an upgrade. "
                    "See the next steps in the chat.")
            if outcome == "fail":
                # A hard failure: the ID was refused, name-matched to a different
                # person, or the provider was unreachable. _account_submit_identity
                # has already cleared the pending action and sent a "⚠️ ..." line
                # to the chat. Falling through to the shared "received ✅" screen
                # would close the secure Flow on a green success the chat is
                # simultaneously contradicting. Unlike the KYC branch, there is no
                # review queue here that would make "received" true.
                return _success_screen(
                    "We couldn't finish setting up your account - see the chat for what happened.")
        else:
            # In production the Wallet Creation product is Wema's identity
            # verification rail: it accepts BVN or NIN, sends its own OTP and
            # name-matches the holder before the identity can lift KYC.  Start
            # that flow directly instead of treating a standalone lookup error
            # as a bad identity number.  Keep the existing fallback for local
            # and test deployments where Wema account creation is unavailable.
            from wallet import views as wallet_views

            if (wallet_views._wema_funding_enabled()
                    and not bool((getattr(settings, "WEMA", {}) or {}).get("SIMULATION"))):
                pa.action_type = "add_account"
                pa.payload["id_type"] = kind
                pa.save(update_fields=["action_type", "payload"])
                outcome = _account_submit_identity(pa, pa.user, pa.msisdn, number,
                                                   in_flow=True)
            else:
                outcome = _kyc_submit_identity(pa, pa.user, pa.msisdn, kind, number)
            if outcome == "invalid":
                # A wrong number is corrected by the customer, not queued - but
                # on a FRESH screen, so the refused digits are gone and the retry
                # is a real retry rather than a resubmit of the same number.
                pa.refresh_from_db()
                left = _MAX_ID_ATTEMPTS - int(pa.payload.get("id_bad_attempts") or 0)
                pa.payload["flow_screen"] = IDENTITY_RETRY
                pa.save(update_fields=["payload"])
                return _identity_screen(
                    kind, screen=IDENTITY_RETRY,
                    error=f"That {kind.upper()} isn't valid for this account. "
                          f"Check the digits and try again ({left} attempt(s) left).")
            if outcome == "stop":
                return _success_screen(
                    f"Too many incorrect {kind.upper()} attempts. Reply 8 in the chat to "
                    "start again.")
            if outcome == "otp":
                # The lookup passed and a code is on its way to the line
                # REGISTERED AGAINST THE IDENTITY - not the account's own
                # number. Collected on the same open session, so the code never
                # becomes a chat message either.
                pa.refresh_from_db()
                # The KYC branch can switch to Wema account provisioning above.
                # Its tracking ID and OTP belong to the bank, not the local KYC
                # challenge cache. Render the matching confirmation screen.
                if pa.action_type == "add_account":
                    return _account_otp_screen(pa)
                return _identity_otp_screen(pa)
            if outcome == "adopted":
                return _success_screen(
                    f"Account found. This does not confirm {kind.upper()} verification. "
                    "See the chat for the current identity status and next step.")
            if outcome == "fail":
                return _success_screen(
                    f"{kind.upper()} verification did not complete. See the chat for details.")
            if outcome == "processing":
                return _success_screen("Your identity check is processing. Return to the chat shortly to continue.")
            if outcome == "face":
                return _success_screen(
                    "Open the secure face-verification link in the chat. "
                    "Your verification changes only after the bank confirms it.")
    except Exception:  # noqa: BLE001 - never leak a stack into the Flow
        log.exception("identity flow submission failed for pa=%s", pa.id)
        return _success_screen(
            "Our partner bank could not complete that verification request. "
            "No identity was marked verified. Reply 8 to retry the partner-bank SMS step.")
    # The chat carries the detailed outcome (verified, or queued for review), so
    # this screen only has to close cleanly.
    return _success_screen(f"{kind.upper()} received ✅ — see the chat for what's next.")


def _identity_otp_screen(pa, error: str = "") -> dict:
    """The identity challenge code. Always the chained twin: this is only ever
    reached from IDENTITY_SCREEN inside one session, never opened on.

    NEVER DEFAULT THE IDENTITY TO BVN, AND NEVER TAKE A NON-IDENTITY AS ONE.
    This screen labelled itself from `(id_otp_kind or "bvn")`, so any session
    arriving without that key said "BVN code" - on a NIN verification that names
    the wrong document and sends the customer looking on the wrong handset.

    Adding id_kind as a fallback narrows it but does not close it: id_kind is
    overloaded. It carries an identity in some places, but also "email" and
    ACCOUNT_OTP ("account_otp") elsewhere, and neither of those is "nin", so a
    `"nin" if kind == "nin" else "BVN"` test relabels exactly the sessions the
    fallback was added to rescue. Each candidate is therefore checked for BEING
    an identity, and when none is, the screen says something true and
    unqualified rather than guessing. A generic label costs nothing; the wrong
    one costs the customer the attempt.

    The code on THIS screen is Zitch's own (secrets.randbelow, sent through
    send_sms), not the bank's - so it says "we sent", and names the masked line
    it actually went to when we have it. Attributing it to Wema here would be
    inaccurate; that wording belongs on _account_otp_screen, which really does
    render the bank's code.
    """
    kind = ""
    for key in ("id_otp_kind", "id_kind", "id_type"):
        candidate = str(pa.payload.get(key) or "").lower()
        if candidate in ("bvn", "nin"):
            kind = candidate.upper()
            break
    label = f"{kind} code" if kind else "Verification code"
    delivery = pa.payload.get("id_otp_delivery") or {}
    sent_to = delivery.get("delivery") or pa.payload.get("id_otp_to")
    where = sent_to or (f"the phone registered on your {kind}" if kind else "your phone")
    summary = f"Enter the 6-digit code we sent to {where}"
    if delivery.get("delivery_notice"):
        summary += ". " + delivery["delivery_notice"]
    return _identity_screen(kind or "identity", error=error, label=label,
                            summary=summary,
                            screen=CODE_RETRY if error else IDENTITY_CHAIN)


def _submit_identity_otp(pa, data: dict) -> dict:
    """The code that proves control of the line the identity is registered to."""
    from .router import kyc_flow_identity_otp

    try:
        status, message = kyc_flow_identity_otp(pa, str(data.get("number", "")))
    except Exception:  # noqa: BLE001 - never leak a stack into the Flow
        log.exception("identity otp submission failed for pa=%s", pa.id)
        return _success_screen("Something went wrong. Reply 8 in the chat to try again.")
    if status == "retry":
        return _identity_otp_screen(pa, error=message)
    if status == "ok":
        from .router import _kyc_next

        try:
            _kyc_next(pa, pa.user, pa.msisdn)   # the chat says what remains
        except Exception:  # noqa: BLE001
            log.exception("kyc advance failed after identity otp for pa=%s", pa.id)
    return _success_screen(message)


def _account_otp_screen(pa, error: str = "") -> dict:
    """Clean render: whichever code page this session is on (IDENTITY_CHAIN when
    chained from the BVN entry, CODE_SCREEN when opened fresh). Error render:
    always CODE_RETRY - legal from both and from itself, and the masked box
    arrives empty instead of holding the code that just failed."""
    screen = CODE_RETRY if error else _flow_screen(pa, CODE_SCREEN)
    # This screen used to mask and show the customer's ZITCH number, on the belief
    # that ALAT texts the number supplied in the creation request. It does not.
    # ALAT validates the identity against its register and sends the consent code to
    # the phone held on THAT record - the NIMC line for a NIN, the BVN line for a
    # BVN. Naming the Zitch number pointed the customer at a handset that never
    # receives the code, and left the NIN step looking like it wanted a BVN code.
    #
    # There is no number to show instead: ALAT does not return one. Naming the
    # RECORD is both true and more useful than any masked digits would have been.
    # `using_bvn` is written when the attempt is opened and is the authoritative
    # record of which rail this tracking id belongs to; `id_type` is the earlier
    # menu choice and covers a payload written before that point.
    # Resolve the label from the server-bound tracking record. Cached Flow
    # payloads can outlive a previous screen; the tracking record is the authority
    # used by OTP validation and prevents a NIN challenge being labelled as BVN.
    from wallet.models import WemaProvisioningAttempt

    # The server-side attempt is the exact rail Wema opened and the same record
    # OTP validation uses. It must override every client/cached Flow field. Only
    # fall back to this session's menu choice before a tracking record exists.
    #
    # A BLANK tracking id is not a lookup key. Wema does not always return one,
    # and `filter(tracking_id="")` then matches whatever other attempt row for
    # this user carries an empty tracking id - for a customer with a verified
    # BVN that is very likely the BVN row, so the "authoritative" record would
    # be one with nothing to do with this challenge. No id, no lookup.
    tracking_id = str(pa.payload.get("tracking_id") or "").strip()
    attempt = (
        WemaProvisioningAttempt.objects.filter(user=pa.user, tracking_id=tracking_id)
        .only("identity_type").first()
        if tracking_id else None
    )
    if attempt is not None:
        using_bvn = attempt.identity_type == WemaProvisioningAttempt.BVN
    else:
        selected = str(pa.payload.get("id_type") or pa.payload.get("id_kind") or "").lower()
        using_bvn = (selected == "bvn" if selected in ("bvn", "nin")
                     else bool(pa.payload.get("using_bvn")))
    kind = "BVN" if using_bvn else "NIN"
    return _identity_screen(
        ACCOUNT_OTP,
        # Keep delivery guidance in the smaller body text. The summary is a
        # TextHeading in the published Flow, so paragraphs do not fit there.
        error=error or ("Not arriving? Our partner bank sends this code to the phone on your "
                        f"{kind} record. The code must be entered here; "
                        "face verification is not available for this partner-bank step."),
        label="SMS code",
        summary=f"Enter the 6-digit code our partner bank sent to the phone registered on your {kind}.",
        screen=screen,
    )


def _submit_account_otp(pa, data: dict) -> dict:
    """The bank's SMS code, entered here rather than in the chat.

    It completes account creation and is what name-matches the BVN, so it is a
    bearer credential for as long as it lives - the same reason the email code
    moved off the thread. Collecting the BVN privately and then asking for the
    code that unlocks it in clear would have been half a fix.
    """
    from .router import account_flow_otp

    code = str(data.get("number", "")).strip()
    try:
        status, message = account_flow_otp(pa, code)
    except Exception:  # noqa: BLE001 - never leak a stack into the Flow
        log.exception("account otp flow submission failed for pa=%s", pa.id)
        return _success_screen("Something went wrong. Reply 6 in the chat to try again.")
    if status == "retry":
        return _account_otp_screen(pa, error=message)
    return _success_screen(message)


def _email_code_screen(pa, error: str = "") -> dict:
    # Reached two ways: chained from EMAIL_SCREEN inside one session (so
    # IDENTITY_CHAIN, which EMAIL_SCREEN routes to), or as its own flow message
    # when the address was already known (so the CODE_SCREEN root). An error
    # render always answers CODE_RETRY so the box comes back empty.
    if error:
        screen = CODE_RETRY
    elif _flow_screen(pa, CODE_SCREEN) in (EMAIL_SCREEN, IDENTITY_CHAIN):
        screen = IDENTITY_CHAIN
    else:
        screen = CODE_SCREEN
    # Legacy in-flight actions predate the masked destination field; keep their
    # screen useful while all newly minted challenges use the bound hint.
    destination = pa.payload.get("code_target_label") or pa.user.email or "your email address"
    return _identity_screen("email", error=error, label="Email code",
                            summary=f"Enter the 6-digit code we sent to {destination}",
                            screen=screen)


def _email_step_screen(pa, error: str = "") -> dict:
    """Whichever half of the email step this action is sitting in."""
    if pa.payload.get("id_step") == "code":
        return _email_code_screen(pa, error=error)
    return _email_screen(error=error)


def _submit_email(pa, data: dict) -> dict:
    """The email half of the KYC ladder, run in the encrypted Flow exactly like
    BVN and NIN: the address is entered here, the 6-digit code comes back here,
    and neither ever becomes a chat message.

    Both halves delegate to the router, so the Flow and the chat fallback agree
    on what a valid address is, who already owns it, and how many wrong codes
    end the attempt.
    """
    from .router import kyc_flow_email_address, kyc_flow_email_code

    step = pa.payload.get("id_step", "address")
    value = str(data.get("number", "")).strip()
    verdict = kyc_flow_email_address if step == "address" else kyc_flow_email_code
    try:
        status, message = verdict(pa, value)
    except Exception:  # noqa: BLE001 - never leak a stack into the Flow
        log.exception("email flow submission failed for pa=%s step=%s", pa.id, step)
        return _success_screen("Something went wrong. Reply 8 in the chat to try again.")

    if status == "stop":
        return _success_screen(message)
    if status == "retry":
        return _email_step_screen(pa, error=message)
    # Accepted. The address half moves on to the code on the same open Flow; the
    # code half is the end of the email step, and the chat says what comes next.
    if step == "address":
        return _email_code_screen(pa)
    return _success_screen("Email verified ✅ — see the chat for what's next.")


#: What a narration may be before it is stored. The bank rail puts this on the
#: beneficiary's statement and the receipt renders it into an image, so it is
#: bounded here rather than at either consumer: 60 characters (the Flow field's
#: own max-chars, restated because the chat and AI paths do not pass through it),
#: single-line, and printable.
NARRATION_MAX = 60


def clean_narration(raw) -> str:
    """Normalise a customer-supplied narration, or "" if there is nothing usable.

    Optional everywhere, so "" is an ordinary answer and never an error. Newlines
    and control characters are collapsed rather than rejected: they arrive from
    voice notes and pasted text, they break both the statement narration and the
    rendered receipt, and refusing a payment over whitespace would be a strange
    place to be strict.
    """
    text = str(raw or "")
    # Control characters (including the newlines a dictated note arrives with)
    # become spaces, then runs of whitespace collapse to one.
    text = "".join(" " if ch < " " or ch == "\x7f" else ch for ch in text)
    return " ".join(text.split())[:NARRATION_MAX].strip()


def _close_in_chat(msisdn: str, text: str) -> None:
    """Say in the THREAD what the Flow's terminal screen just said.

    The terminal screen is not a reliable place to have told someone something.
    It renders inside Meta's panel, it is gone the moment the customer taps Done
    or swipes the sheet away, and when the data-exchange answer does not reach
    the device at all - a timeout, a dropped connection, a contract mismatch -
    WhatsApp replaces it with "Couldn't load content. Try again later.", which
    names no outcome and is indistinguishable from every other Flow failure.

    Every ending that MOVED money already writes to the chat from its executor
    (the receipt, or the failure line). The endings that did not were exactly the
    ones a customer is most likely to misread as "nothing happened": a wrong PIN
    that cancelled the payment, a lockout, a PIN that was never set. Those closed
    the panel and left the thread silent, so the last thing in the customer's
    history was the confirm card - still sitting there, still looking live.

    Best-effort by design: a send that fails must not turn a settled outcome into
    an exception on the endpoint thread, where the only thing left to answer with
    is the error screen this exists to make redundant.
    """
    from .router import reply

    try:
        reply(msisdn, text)
    except Exception:  # noqa: BLE001 - the screen is still the primary answer
        log.exception("could not mirror flow outcome to chat for %s", msisdn)


def _hold_open(pa, summary, message: str, status: str = "failed") -> dict:
    """Show `message` WITHOUT closing the Flow.

    Only a settled success may close the panel by itself. Everything else -
    pending, failed, a spent PIN budget, a lockout - lands on RESULT, which
    carries the outcome and a Done button, so the customer reads it where they
    were already looking and dismisses it when they have.

    RESULT rather than a re-render of the PIN page: WhatsApp keeps a form's
    client-side value on a same-id reply, so the outcome used to arrive with the
    six rejected digits still in a box fixed at 6/6 - which then refuses new
    keystrokes and reads as broken. RESULT has no form on it at all.

    `summary` is unused now and kept in the signature because the callers hold
    it for the screens that DO re-render a payment card.
    """
    del summary  # see docstring
    return _result_screen(message, status=status)


def _submit_pin(token: str, data: dict) -> dict:
    from common.http import evaluate_transaction_pin

    from .router import (PIN_FLOW_ATTEMPTS, _channel_linked, _clear_actions, _has_live_funds,
                         _unavailable_product_for_action, authorise_flow_execution)

    pa = resolve_flow_token(token)
    if pa is None:
        # The card that armed this payment is still in the thread with its button
        # live - WhatsApp has no way to take that back - so tapping it after the
        # payment already went through is normal, not an error. Answer with what
        # actually happened rather than implying the payment was lost.
        refreshed = _refresh_pending_result(token)
        if refreshed is not None:
            return refreshed
        recorded = _refresh_recorded_result(token)
        if recorded is not None:
            return recorded
        return _success_screen("This request expired or was already completed. Start again "
                               "in the chat.", status="failed")

    user = pa.user
    # Checked before any branch, because set-PIN writes the credential here
    # rather than through run_flow_execution, which holds the same two checks
    # for payments. A reset left open must not plant a PIN on a frozen account
    # or finish from a phone the customer has since unlinked.
    if not user.is_active or not _channel_linked(user, pa.msisdn):
        _clear_actions(pa.msisdn)
        return _result_screen(
            "Your Zitch account is currently suspended. Please contact support."
            if not user.is_active else
            "This WhatsApp number is no longer connected to your Zitch account. Nothing was changed.",
            status="failed")
    unavailable = _unavailable_product_for_action(pa)
    if unavailable:
        _clear_actions(pa.msisdn)
        _close_in_chat(pa.msisdn, unavailable)
        return _result_screen(unavailable, status="failed")
    if not _has_live_funds(pa, user, notify=False):
        return _success_screen(
            "Insufficient balance for this payment now. You were not charged. Check your balance in the chat, then start again.",
            status="failed")
    pin = str(data.get("pin", "")).strip()
    summary = _pa_screen_fields(pa)

    if pa.action_type == "setpin":
        if pa.payload.get("pin_reset_otp_hash"):
            # The reset's code page posts its digits as "number" (the code
            # screens' field); the PIN pages post "pin". While the code is
            # unproven, the submission IS the code.
            return _submit_pin_reset_code(pa, user, str(data.get("number", "") or pin))
        return _submit_new_pin(pa, user, pin)

    # Snapshot BEFORE checking the PIN. A credential/channel change between
    # proof and durable enqueue must invalidate the unlock, never be adopted.
    if pa.action_type == "unlock":
        from .router import _unlock_proof
        pa._unlock_proof = _unlock_proof(user, pa.msisdn)
    pin_started = time.monotonic()
    ok, code, message = evaluate_transaction_pin(user, pin)
    if not ok:
        # Lockout is enforced inside evaluate_transaction_pin (row-locked, shared
        # with the app/chat), so the PIN can't be brute-forced through the Flow.
        if code == "pin_locked":
            _clear_actions(pa.msisdn)
            # The shared message already offers a reset; here it also has to say
            # what to TYPE, on every lock rather than only the 24-hour one. The
            # Flow is closing, so the instruction points back at the thread that
            # outlives it - and quotes rather than asterisks, since this reaches
            # the chat as plain text, not chat markdown.
            message += " Reply \"reset pin\" in the chat to choose a new one."
            _close_in_chat(pa.msisdn, f"🔒 {message}")
            return _result_screen(message, status="failed")
        if code == "no_pin":
            # Unsatisfiable, and - unlike a wrong PIN - uncounted: the branch
            # returns before evaluate_transaction_pin's atomic block, so it never
            # touches pin_failed_attempts and can never reach the lockout that
            # ends every other failing path. Re-rendering the pad would loop on
            # one screen id until the token expired, for a PIN that does not
            # exist and that no number of retries can conjure.
            _clear_actions(pa.msisdn)
            no_pin = ("You don't have a transaction PIN yet - reply "
                      "\"set pin\" in the chat to create one.")
            _close_in_chat(pa.msisdn, f"❌ That payment was cancelled. {no_pin}")
            return _result_screen(no_pin, status="failed")
        # One retry, then cancel: the budget the chat rung already enforces
        # (PIN_FLOW_ATTEMPTS, spec §7), and a SCREEN budget as much as a policy
        # one. Attempt 1 answers PIN_RETRY - a different id, so the pad arrives
        # empty. A second wrong PIN would have to answer PIN_RETRY *onto*
        # PIN_RETRY, and WhatsApp keeps a form's client-side value whenever the
        # endpoint answers with the SAME screen id. That leaves the refused
        # digits in a box the customer cannot read, one Confirm tap from
        # resubmitting them - and because the field is min-chars/max-chars 6/6,
        # a retained six-character value REFUSES new keystrokes until six
        # invisible characters are deleted. The box reads as broken, and the
        # customer burns attempts 3-5 on it into a one-hour cross-channel
        # lockout they never typed. So we stop instead of re-rendering.
        #
        # This does not cost the customer attempts: every wrong PIN still
        # increments the shared counter exactly as before, so the budget before
        # lockout is unchanged. It caps the attempts spendable in ONE session,
        # and the customer restarts in the chat with a fresh window.
        tries = int(pa.payload.get("flow_pin_tries", 0)) + 1
        if tries >= PIN_FLOW_ATTEMPTS:
            _clear_actions(pa.msisdn)
            cancelled = (f"{message} Cancelled for your safety - start the "
                         "payment again in the chat.")
            # The one wrong-PIN ending that gets a chat line. The RETRY render
            # below deliberately does not: the pad itself is showing the error,
            # the customer is still looking at it, and a message per attempt
            # would bury the thread in duplicates of what is already on screen.
            # This branch is different - the panel is closing and the payment is
            # gone, which is not something to learn by noticing an absence.
            _close_in_chat(pa.msisdn, f"❌ {cancelled}")
            return _result_screen(cancelled, status="failed")
        # Keep writing flow_screen: INIT/BACK re-render _flow_screen(pa, PIN_SCREEN),
        # and answering PIN_SCREEN while the device sits on PIN_RETRY would be a
        # backward navigation, which Meta refuses outright.
        #
        # A NEW key, not `pin_attempts`: that one belongs to _flow_pin_ok on the
        # chat rung and shares this cap, so reusing it would halve the budget for
        # a session that ever crossed rungs.
        pa.payload["flow_pin_tries"] = tries
        pa.payload["flow_screen"] = PIN_RETRY
        pa.save(update_fields=["payload"])
        return _pin_screen(summary, error=message, screen=PIN_RETRY)

    if _typed_under_another(pa):
        pa.payload["flow_screen"] = PIN_RETRY
        pa.save(update_fields=["payload"])
        return _pin_screen(summary, screen=PIN_RETRY,
                           error="Another payment was opened on this card too. Check this is "
                                 "the right one, then enter your PIN again.")

    try:
        # Hands off to the queue in production and runs in-process in dev/test -
        # either way this returns fast enough for Meta's 10-second data-exchange
        # deadline, which executing a payout inline did not.
        exec_started = time.monotonic()
        outcome = authorise_flow_execution(pa, user)
        # Stage timing for the Confirm spinner: PIN check vs execution/settle.
        log.info("wa_flow_pin_timing pa=%s action=%s pin_ms=%d exec_ms=%d status=%s",
                 pa.id, pa.action_type, int((exec_started - pin_started) * 1000),
                 int((time.monotonic() - exec_started) * 1000),
                 getattr(outcome, "status", "") or "-")
    except Exception:  # never leak a stack to the Flow; the money paths are idempotent
        log.exception("flow execution failed for pa=%s", pa.id)
        _clear_actions(pa.msisdn)
        broke = ("We couldn't confirm the outcome yet. Check your transaction history "
                 "before trying again, or contact support.")
        _close_in_chat(pa.msisdn, f"❌ {broke}")
        return _hold_open(pa, summary, broke)
    # `status` is carried on the returned line itself (router.Outcome), so an
    # executor that has not been tagged yet still closes on the neutral heading
    # rather than claiming an outcome nobody established.
    status = getattr(outcome, "status", "")
    # RESULT shows the heading and explanation for each payment state.
    #
    # Closing the panel outright on success was correct about the mechanism and
    # wrong about the ending. It removed the duplicate page, but it also removed
    # the confirmation: the panel simply vanished the instant the money moved,
    # leaving the customer to go and find the receipt in the chat to learn whether
    # their payment had worked. A bank telling you nothing at the exact moment it
    # takes your money is worse than telling you twice.
    #
    # The duplicate is gone a different way - RESULT's Done now ENDS the Flow
    # through the completion envelope instead of navigating to a second screen
    # that said the same thing. See _submit_close.
    message = str(outcome)
    if status == "success" and "receipt" in message.lower():
        # Only where the executor says a receipt went to the chat - never
        # appended to an outcome that sent none.
        message = with_receipt_line(message)
    return _hold_open(pa, summary, message, status=status or "done")


# --------------------------------------------------------------------------- #
# airtime / data - one Flow, four pages
# --------------------------------------------------------------------------- #
#: The page a VTU session is on. Kept on the payload rather than inferred from
#: the posted field names, for the same reason the transfer form is: sniffing
#: for a key misroutes the moment a screen gains or loses one.
VTU_KIND_STEP = "kind"
VTU_NETWORK_STEP = "network"
VTU_DETAILS_STEP = "details"


def _vtu_kind_screen(error: str = "") -> dict:
    return {"screen": VTU_SCREEN, "data": {"error": error or ""}}


def _vtu_network_screen(kind: str, error: str = "") -> dict:
    from .router import NETWORK_NAMES

    return {"screen": VTU_NETWORK,
            "data": {"networks": [{"id": k, "title": v} for k, v in NETWORK_NAMES.items()],
                     "summary": "Airtime top-up" if kind == "airtime" else "Data bundle",
                     "error": error or ""}}


def _vtu_airtime_screen(net_name: str, error: str = "", phone: str = "") -> dict:
    return {"screen": VTU_AIRTIME,
            "data": {"summary": f"{net_name} airtime", "phone": phone or "",
                     "error": error or ""}}


def _vtu_data_screen(net: str, net_name: str, error: str = "", phone: str = "") -> dict:
    """The plan list is the NETWORK's, fetched at render time - a plan picked
    from another network's list is not a typo the provider can recover from.

    Returns the TERMINAL screen when the network has no plans. A Flow Dropdown
    bound to an empty array does not render: the customer gets a blank panel
    with a spinner and no way forward but the X, which is indistinguishable from
    the product being broken. Refusing here rather than at the one call site
    that remembered to check means the INIT/BACK re-render and the error
    re-render cannot reintroduce it.
    """
    from utility.data_bundles import short_list
    from utility.models import DataPlan

    from .router import _money

    plans = short_list(DataPlan.available(network=net), 20)
    if not plans:
        log.warning("wa_vtu_data_no_plans net=%s", net)
        return _success_screen(
            f"No {net_name} data plans are available right now. Please try again shortly.",
            status="failed")
    return {"screen": VTU_DATA,
            "data": {"plans": [{"id": p.plan_code,
                                "title": f"{p.size} • {p.validity} • {_money(p.price)}"}
                               for p in plans],
                     "summary": f"{net_name} data", "phone": phone or "",
                     "error": error or ""}}


def _vtu_screen_for(pa) -> dict:
    """Re-render whichever page this session is standing on (INIT / BACK)."""
    from .router import NETWORK_NAMES, _own_phone

    step = pa.payload.get("vtu_step", VTU_KIND_STEP)
    kind = pa.payload.get("vtu_kind", "airtime")
    if step == VTU_KIND_STEP:
        return _vtu_kind_screen()
    if step == VTU_NETWORK_STEP:
        return _vtu_network_screen(kind)
    net = pa.payload.get("net", "1")
    net_name = NETWORK_NAMES.get(net, "")
    phone = pa.payload.get("phone") or _own_phone(pa.user) or ""
    return (_vtu_airtime_screen(net_name, phone=phone) if kind == "airtime"
            else _vtu_data_screen(net, net_name, phone=phone))


def _submit_vtu(pa, data: dict) -> dict:
    """One page of the airtime/data ladder. Dispatches on the session's STEP."""
    step = pa.payload.get("vtu_step", VTU_KIND_STEP)
    if step == VTU_KIND_STEP:
        return _submit_vtu_kind(pa, data)
    if step == VTU_NETWORK_STEP:
        return _submit_vtu_network(pa, data)
    return _submit_vtu_details(pa, data)


def _submit_vtu_kind(pa, data: dict) -> dict:
    from .router import _touch

    kind = str(data.get("kind", "")).strip().lower()
    if kind not in ("airtime", "data"):
        return _vtu_kind_screen(error="⚠️ Pick airtime or data.")
    pa.payload["vtu_kind"] = kind
    pa.payload["vtu_step"] = VTU_NETWORK_STEP
    pa.action_type = kind
    _touch(pa, payload=pa.payload)
    pa.save(update_fields=["action_type"])
    return _vtu_network_screen(kind)


def _submit_vtu_network(pa, data: dict) -> dict:
    from .router import NETWORK_NAMES, _clear_actions, _own_phone, _touch

    net = str(data.get("network", "")).strip()
    if net not in NETWORK_NAMES:
        return _vtu_network_screen(pa.payload.get("vtu_kind", "airtime"),
                                   error="⚠️ Pick a network from the list.")
    kind = pa.payload.get("vtu_kind", "airtime")
    net_name = NETWORK_NAMES[net]
    phone = pa.payload.get("phone") or _own_phone(pa.user) or ""
    if phone:
        pa.payload["phone"] = phone
    if kind == "data":
        # _vtu_data_screen answers the terminal screen itself when the network
        # has no plans (an empty Dropdown does not render), so the only thing
        # left to do here is drop the action behind it.
        screen = _vtu_data_screen(net, net_name, phone=phone)
        if screen["screen"] == SUCCESS_SCREEN:
            _clear_actions(pa.msisdn)
            return screen
    pa.payload["net"] = net
    pa.payload["vtu_step"] = VTU_DETAILS_STEP
    _touch(pa, payload=pa.payload)
    return screen if kind == "data" else _vtu_airtime_screen(net_name, phone=phone)


def _submit_vtu_details(pa, data: dict) -> dict:
    """Amount + phone (airtime) or plan + phone (data), then straight into the
    PIN page of the SAME session. Every check the chat ladder makes is made
    here - minimum, limits, balance - because two entry points must not
    disagree about what a valid purchase is.
    """
    from .router import NETWORK_NAMES, _own_phone

    user = pa.user
    kind = pa.payload.get("vtu_kind", "airtime")
    net = pa.payload.get("net", "1")
    net_name = NETWORK_NAMES.get(net, "")

    def refuse(message):
        phone_value = pa.payload.get("phone") or _own_phone(user) or ""
        return (_vtu_airtime_screen(net_name, error=f"⚠️ {message}", phone=phone_value)
                if kind == "airtime" else
                _vtu_data_screen(net, net_name, error=f"⚠️ {message}", phone=phone_value))

    return arm_vtu(pa, data, refuse)


def arm_vtu(pa, data: dict, refuse) -> dict:
    """The checks and the arming behind every airtime/data form: the phone, the
    amount or plan, limits, balance and the PIN - then PIN_CHAIN on the SAME
    session. `pa.payload` already holds vtu_kind and net; `refuse(message)`
    renders the page the customer is standing on with that message.

    Shared by the four-page ladder and the Release 3 one-page form, so the two
    entry points cannot disagree about what a valid purchase is.
    """
    from common.http import daily_limit_error, parse_amount, send_limit_error
    from utility.models import DataPlan

    from .router import (MIN_AIRTIME, _clear_actions, _flow_fields,
                         _fresh_wallet_balance, _insufficient, _money, _phone_from, _touch)

    user = pa.user
    kind = pa.payload.get("vtu_kind", "airtime")
    net = pa.payload.get("net", "1")

    phone = _phone_from(str(data.get("phone") or pa.payload.get("phone") or ""), user)
    if not phone:
        return refuse("Enter a valid phone number.")

    if kind == "airtime":
        # The one money parser, as the transfer form uses: NaN/Infinity refused,
        # "1e2" read as 100.00, and whole kobo only (rounded down) - a sub-kobo
        # amount would be stored rounded while the wallet moved by the raw value.
        amount = parse_amount(str(data.get("amount", "")).strip())
        if amount is None:
            return refuse("Enter the amount as a number, e.g. 500.")
        if amount < MIN_AIRTIME:
            return refuse(f"Minimum airtime is NGN {MIN_AIRTIME:,.0f}.")
        meta = {"phone": phone, "network": net}
        extra = {}
    else:
        plan = DataPlan.available(plan_code=str(data.get("plan", "")).strip(),
                                       network=net).first()
        if plan is None:
            return refuse("Pick a plan from the list.")
        amount = plan.price
        meta = {"phone": phone, "network": net, "plan_code": plan.plan_code}
        extra = {"plan_code": plan.plan_code, "price": str(plan.price), "plan_name": plan.name,
                 "validity": plan.validity}

    # Airtime and data accrue against the BILL cap, not the transfer one.
    limit_msg = send_limit_error(user, amount, biller=True) or daily_limit_error(user, amount, "bill")
    if limit_msg:
        _clear_actions(pa.msisdn)
        return _success_screen(limit_msg, status="failed")
    if _insufficient(user, amount):
        return refuse(f"Insufficient balance - you have {_money(_fresh_wallet_balance(user))}.")
    if not user.transaction_pin:
        # Same refusal the transfer form makes: a PIN pad the customer can never
        # satisfy is worse than a clear "set one first".
        _clear_actions(pa.msisdn)
        return _success_screen(
            "You haven't set a transaction PIN yet - it's what authorises your "
            "payments. Close this and reply \"set pin\" in the chat, then try "
            "again.", status="failed")

    pa.payload.update({"phone": phone, "amount": str(amount), "meta": meta,
                       "pin_attempts": 0,
                       "narration": clean_narration(data.get("narration")), **extra})
    # Built from the payload rather than assembled here, so the confirm screen
    # gains the balance and the narration on this path too - an inline dict would
    # ship a response missing properties the published screen declares.
    fields = _flow_fields(pa)
    put_on_pad(pa, fields)
    _remember_form(pa)
    pa.payload["flow_screen"] = PIN_CHAIN   # routed into, so never the root
    _touch(pa, state=FLOW_PIN_STATE, payload=pa.payload)
    return _pin_screen(fields, screen=PIN_CHAIN)


def _transfer_form_screen(error: str = "", candidates=None, query: str = "",
                          hint: str = "") -> dict:
    """`hint` is the server talking back about a narrowing, which is not an error
    and must not read like one. Both are always supplied - the screen declares
    them, and a declared-but-absent property is the mismatch WhatsApp renders as
    "Couldn't load content. Try again later."."""
    from .router import _bank_items

    return {"screen": TRANSFER_FORM,
            "data": {"banks": _bank_items(candidates, query=query),
                     "error": error or "", "hint": hint or _DEFAULT_TRANSFER_HINT}}


#: The line above the form when the server has nothing more specific to say.
#:
#: Two fields mentioning a bank read as two different questions - "why are we
#: having 2 bank" was the first reaction to them. They are one question: the
#: finder shortens the list, the list is where you pick. Saying so once, above
#: both, is cheaper than trying to say it inside two labels; it also states what
#: the screen otherwise never admits, which is that leaving the bank alone is the
#: NORMAL path, because the account number usually identifies it on its own.
#:
#: It lives here rather than in the Flow JSON so the wording can change on a
#: deploy. Rewording anything inside the published document costs a manual
#: re-publish, and a screen nobody dares edit is a screen that stays wrong.
_DEFAULT_TRANSFER_HINT = (
    "Bank is optional - we'll try to identify it from the account number. "
    "If needed, type the bank name in the Bank field."
)


def _submit_transfer_form(token: str, data: dict, render=None) -> dict:
    """The transfer form: amount + account + (optional) bank in one private
    screen. The server verifies everything the chat interrogation verified -
    minimum, limits, balance, and the name enquiry - then chains into the PIN
    screen on the same session, showing WHO the money is going to.

    Bank auto-detect is deliberately a suggestion: the NUBAN checksum narrows
    the list, picks alone only when exactly ONE bank matches, and otherwise
    re-renders with the candidates leading the dropdown. The name enquiry is
    the real safety net either way.

    `render(error=, candidates=, query=, hint=)` builds the form page for a
    refusal; it defaults to TRANSFER_FORM. The Release 3 SEND_MONEY form passes
    its own, so both forms run this one set of checks and arm the same confirm.
    """
    render = render or _transfer_form_screen
    from common.http import MIN_TRANSFER, daily_limit_error, send_limit_error, parse_amount
    from transfers.models import Bank
    from .router import name_check_stamp
    from utility.providers import payout_resolve_account

    from .router import (_clear_actions, _flow_fields, _fresh_wallet_balance, _insufficient,
                         _touch, nuban_bank_candidates)

    pa = resolve_flow_token(token)
    if pa is None:
        return _success_screen("This request has expired. Please start again in the chat.")
    user = pa.user

    # A search, not a submit. Handled FIRST and before any validation: the
    # customer who is still hunting for their bank has not finished filling the
    # form, and answering "enter a valid amount" to someone who typed "kuda" is
    # refusing the thing they actually asked for.
    #
    # The rule is `bank_search` set AND `bank` empty. Once a bank is picked the
    # search text is ignored, so leftover text can never trap someone in a loop
    # of narrowing instead of paying - which is the failure mode of treating the
    # search as a mode rather than as a state.
    #
    # Re-rendering the SAME screen id is what makes this usable: WhatsApp keeps a
    # form's client-side values on a same-screen answer, so the amount and account
    # number the customer already typed survive the narrowing. That retention is
    # a nuisance on the PIN pages - it is why PIN_RETRY exists as a separate
    # screen - and here it is exactly the behaviour wanted.
    search = " ".join(str(data.get("bank_search", "") or "").split())[:40]
    if search and not str(data.get("bank", "")).strip():
        from .router import _bank_items

        shown = _bank_items(query=search)
        full = _bank_items()
        if len(shown) == len(full):
            hint = (f'No bank name contains "{search}" - showing all of them. '
                    "Check the spelling, or just pick from the list.")
        else:
            hint = (f'Showing {len(shown)} bank{"" if len(shown) == 1 else "s"} '
                    f'matching "{search}". Pick yours, then tap Continue.')
        return render(query=search, hint=hint)

    amount = parse_amount(data.get("amount"))
    if amount is None:
        return render(error="Enter the amount as a number, e.g. 5000.")
    raw_account = data.get("account_number")
    account = raw_account.strip() if isinstance(raw_account, str) else ""
    if not re.fullmatch(r"[0-9]{10}", account):
        return render(error="The account number should be exactly 10 digits.")
    if amount < MIN_TRANSFER:
        return render(error=f"Minimum transfer is NGN {MIN_TRANSFER:,.0f}.")
    limit_msg = send_limit_error(user, amount) or daily_limit_error(user, amount, "transfer")
    if limit_msg:
        return render(error=limit_msg)
    if _insufficient(user, amount):
        balance = _fresh_wallet_balance(user)
        return render(error=f"Insufficient balance - you have NGN {balance:,.2f} available.")

    # One bank field serves both search and selection. New Flow clients submit
    # a human bank name ("Wema", "Kuda", "GTBank"); an already-open legacy Flow
    # can still submit the stored bank code, so resolve a code first for a
    # zero-downtime migration. The Flow platform has no searchable Dropdown,
    # therefore asking for a separate finder and picker only duplicated the same
    # question on screen.
    bank_value = " ".join(str(data.get("bank", "") or "").split())[:80]
    bank = (Bank.objects.filter(code=bank_value, active=True).first()
            if bank_value else None)
    if bank is None and bank_value:
        from .router import _match_banks

        matches = _match_banks(bank_value)
        if len(matches) == 1:
            bank = matches[0]
        elif matches:
            shown = ", ".join(b.name for b in matches[:4])
            more = " and others" if len(matches) > 4 else ""
            return render(
                error=f'Several banks match "{bank_value}": {shown}{more}. '
                      "Type a more specific bank name.")
        else:
            return render(
                error=f'We could not find "{bank_value}". Type the bank name, '
                      "e.g. Kuda, GTBank or OPay.")

    if bank is None:
        # Popular banks first: with the rail's whole list carried, the check digit
        # alone fits about a hundred banks, and the four named below were the
        # alphabet's first four microfinance banks.
        from transfers.bank_resolver import rank

        candidates = rank(nuban_bank_candidates(account))
        legacy_picker = "bank_search" in data
        if len(candidates) == 1:
            bank = candidates[0]
        elif candidates:
            if legacy_picker:
                message = (f"This account number matches {len(candidates)} banks - "
                           "pick yours from the top of the list.")
            else:
                names = ", ".join(b.name for b in candidates[:4])
                more = " and others" if len(candidates) > 4 else ""
                message = (f"This account number matches {len(candidates)} banks "
                           f"({names}{more}) - type your bank name.")
            return render(error=message, candidates=candidates)
        else:
            message = ("Pick the bank from the list." if legacy_picker
                       else "Enter the bank name, e.g. Kuda, GTBank or OPay.")
            return render(error=message)

    # Leave time to deliver the Flow response after the bank's connect/read wait.
    res = payout_resolve_account(account, bank.bank_code, timeout=(2, 4))
    if not res.get("success"):
        if res.get("unreachable"):
            return render(error="The bank name check is temporarily unavailable. "
                                "Nothing was sent. Tap Continue to try again.")
        return render(
            error=f"Couldn't verify that account at {bank.name} - check the number.")
    name = (res.get("name") or "").strip() or "Bank recipient"

    # Quoted once, here, exactly as the chat path quotes it: the fee shown on the
    # PIN screen is the fee execute_payout debits, and the balance has to cover
    # the transfer and its fee before the PIN is asked for.
    from wallet.transfer_fees import transfer_fee

    fee = transfer_fee(amount, bank.bank_code, bank.name)
    if fee > 0 and _insufficient(user, amount + fee):
        balance = _fresh_wallet_balance(user)
        return render(
            error=f"Insufficient balance - NGN {amount:,.2f} plus the NGN {fee:,.2f} bank fee "
                  f"is NGN {amount + fee:,.2f}, and you have NGN {balance:,.2f} available.")

    # The chat path routes through _arm_confirm, which refuses to raise a PIN pad
    # for an account that has no PIN - a screen the customer can never satisfy.
    # The form chains straight to PIN_SCREEN, so it must make the same refusal.
    if not user.transaction_pin:
        _clear_actions(pa.msisdn)
        return _success_screen(
            "You haven't set a transaction PIN yet - it's what authorises your "
            "payments. Close this and reply \"set pin\" in the chat, then try "
            "the transfer again.")

    pa.payload.update({"amount": str(amount), "account": account,
                       "bank_code": bank.bank_code, "bank_name": bank.name,
                       "name": name, "fee": str(fee), "pin_attempts": 0,
                       "name_checked": name_check_stamp(account, bank.bank_code),
                       "narration": clean_narration(data.get("narration"))})
    fields = _flow_fields(pa)
    put_on_pad(pa, fields)
    _remember_form(pa)
    # The form routes to PIN_CHAIN, not PIN_SCREEN - see the PIN_CHAIN comment.
    pa.payload["flow_screen"] = PIN_CHAIN
    _touch(pa, state=FLOW_PIN_STATE, payload=pa.payload)
    return _pin_screen(fields, screen=PIN_CHAIN)


def _pin_reset_code_screen(pa, error: str = "") -> dict:
    """The live proof-of-possession before a PIN reset: the SMS code page. Error
    renders land on CODE_RETRY so the masked box comes back empty."""
    masked = f"•••••{(pa.user.phone or '')[-4:]}"
    return _identity_screen("pin_reset", error=error, label="PIN reset code",
                            summary=f"Enter the code we sent by SMS to {masked}",
                            screen=CODE_RETRY if error else _flow_screen(pa, CODE_SCREEN))


def _submit_pin_reset_code(pa, user, code: str) -> dict:
    """Check the reset code; only a match reaches the create/confirm pair."""
    from django.contrib.auth.hashers import check_password
    from django.utils import timezone

    from .router import PHONE_CODE_ATTEMPTS, _clear_actions, _touch, count_code_attempt

    digits = "".join(ch for ch in str(code) if ch.isdigit())
    if len(digits) != 6:
        return _pin_reset_code_screen(pa, error="The code is exactly 6 digits - check the SMS.")
    exp = pa.payload.get("pin_reset_otp_exp", "")
    if exp and timezone.now() > timezone.datetime.fromisoformat(exp):
        _clear_actions(pa.msisdn)
        return _success_screen("That code expired. Reply *reset pin* in the chat to start again.")
    attempts = count_code_attempt(pa, "pin_reset_otp_attempts")
    if (attempts > PHONE_CODE_ATTEMPTS
            or not check_password(digits, pa.payload.get("pin_reset_otp_hash", ""))):
        if attempts >= PHONE_CODE_ATTEMPTS:
            _clear_actions(pa.msisdn)
            return _success_screen("That's 3 incorrect codes - the PIN reset was cancelled. "
                                   "Reply *reset pin* in the chat to start again.")
        return _pin_reset_code_screen(
            pa, error=f"That code isn't right. {PHONE_CODE_ATTEMPTS - attempts} attempt(s) left.")
    # Possession proven: the create/confirm pair arrives on the SAME session's
    # next page.
    for key in ("pin_reset_otp_hash", "pin_reset_otp_exp", "pin_reset_otp_attempts"):
        pa.payload.pop(key, None)
    pa.payload["flow_screen"] = PIN_CHAIN
    _touch(pa, payload=pa.payload)
    return _set_pin_screen(pa)


def _set_pin_screen(pa, error: str = "") -> dict:
    """The reset's code page while the code is unproven; then create on the
    session's PIN page (PIN_CHAIN when chained from the code, the PIN_SCREEN
    root on a direct set); confirm on PIN_CONFIRM, whose form starts empty."""
    if pa.payload.get("pin_reset_otp_hash"):
        return _pin_reset_code_screen(pa, error=error)
    if pa.payload.get("new_pin_hash"):
        return _confirm_pin_screen(error=error)
    return _pin_screen({"amount": "Create a 6-digit PIN",
                        "recipient": "",
                        "details": "You'll enter it again to confirm"},
                       error=error, screen=_flow_screen(pa, PIN_SCREEN))


def _submit_new_pin(pa, user, pin: str) -> dict:
    """Set-then-confirm across two round-trips on the same published screen, so a
    new PIN is typed into the encrypted Flow and never becomes a chat message.
    The first submit holds only a hash; the second must match it.

    Mirrors the signup PIN deliberately - one shape for "choose a PIN", whether
    it is the first one or a replacement.
    """
    from accounts.models import transaction_pin_rejection
    from django.contrib.auth.hashers import make_password

    from .router import _clear_actions, _mark_verified, reply

    held = pa.payload.get("new_pin_hash") or ""
    if not held:
        rejected = transaction_pin_rejection(pin)
        if rejected:
            # Empty twin rather than a same-id re-render - see the matching
            # branch in _submit_onboarding_pin for why the refused digits would
            # otherwise stay in the masked box and be one tap from resubmission,
            # and why there is only one such twin to spend.
            tries = int(pa.payload.get("pin_policy_tries", 0)) + 1
            pa.payload["pin_policy_tries"] = tries
            if tries >= _PIN_CREATE_ATTEMPTS:
                # A PendingAction, so _clear_actions IS the teardown here -
                # matching the reset-code branch above.
                _clear_actions(pa.msisdn)
                return _success_screen("That PIN isn't one we can accept. Reply "
                                       "\"set pin\" in the chat to start again.")
            pa.payload["flow_screen"] = PIN_RETRY
            pa.save(update_fields=["payload"])
            return _pin_screen({"amount": "Create a 6-digit PIN",
                                "recipient": "",
                                "details": "You'll enter it again to confirm"},
                               error=rejected.rstrip(".") + ".", screen=PIN_RETRY)
        pa.payload["new_pin_hash"] = make_password(pin)   # never the raw PIN
        pa.save(update_fields=["payload"])
        return _set_pin_screen(pa)

    from django.contrib.auth.hashers import check_password
    if not check_password(pin, held):
        # Routing is forward-only, so the customer cannot be sent back to the
        # create screen - the held first entry stays authoritative and the error
        # names the way out (cancel in the chat). Capped at one error render, as
        # in _submit_onboarding_pin: the second would re-render
        # PIN_CONFIRM_RETRY onto itself and keep the mismatched digits.
        tries = int(pa.payload.get("pin_confirm_tries", 0)) + 1
        pa.payload["pin_confirm_tries"] = tries
        pa.save(update_fields=["payload"])
        if tries >= _PIN_CONFIRM_ATTEMPTS:
            _clear_actions(pa.msisdn)
            return _success_screen("Those didn't match. Reply \"set pin\" in the chat "
                                   "to start again.")
        return _confirm_pin_screen(error="Those didn't match - enter the same PIN you "
                                         "chose on the first screen, or reply \"cancel\" "
                                         "in the chat to start over.")

    # Also clears pin_reset_required AND the lockout - this reset is the
    # documented way out of the 24-hour lock, so it has to actually let the
    # customer pay afterwards. Omitting the lockout fields here left them locked
    # with a PIN they had just chosen.
    replaced = bool(user.transaction_pin)
    user.set_transaction_pin(pin)
    user.save(update_fields=list(user.PIN_UPDATE_FIELDS))
    _clear_actions(pa.msisdn)
    _mark_verified(pa.msisdn)
    reply(pa.msisdn, "✅ *Your new 6-digit PIN is set.* Use it to authorise your "
                     "payments.")
    if replaced:
        _email_pin_changed_notice(user)
    return _success_screen("PIN set ✅ — see the chat.")


def _email_pin_changed_notice(user) -> None:
    """Tell the owner, by email, that their PIN was replaced from WhatsApp.

    The chat reset proves possession of the linked phone number and nothing
    else, so a SIM swap (or an unlocked handset) is enough to replace the PIN.
    Shared with the app's forgot-PIN reset: see accounts.pin_reset.
    """
    from accounts.pin_reset import email_pin_changed_notice

    email_pin_changed_notice(user, channel="on WhatsApp")
