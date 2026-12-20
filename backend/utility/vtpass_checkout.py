"""Collect through Wema before spending Zitch's VTpass merchant float."""
import re
import secrets
import string
from datetime import timedelta
from hashlib import sha256

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from wallet.models import SettlementFunding, Transaction, Wallet

from . import providers, vtpass, wema

STATE = "vtpass_checkout"


def live_funding_ready(*, reconciliation=False):
    """Whether live VTpass orders can be collected through Wema.

    ``reconciliation`` asks only whether orders already in flight can be read
    back and refunded. Pausing or archiving the Wema partnership stops new
    business, not that: an in-flight order must still reach its outcome, or the
    customer's debit is held with nothing able to return it.
    """
    from .providers import _callbacks_authenticated, partnership_new_business_allowed

    config = settings.VTPASS
    account = config["SETTLEMENT_ACCOUNT"]
    return bool(
        wema.wema_live()
        and (reconciliation or partnership_new_business_allowed())
        and (reconciliation or _callbacks_authenticated())
        and re.fullmatch(r"[0-9]{10}", account)
        and account == settings.WEMA.get("SOURCE_ACCOUNT")
        and config["SETTLEMENT_ACCOUNT_NAME"]
        and config["SETTLEMENT_BANK_CODE"] in ("000017", "035")
        and config["WEMA_APPROVAL_REFERENCE"]
    )


def _locked(reference):
    return Transaction.objects.select_for_update().filter(
        reference=reference, direction=Transaction.OUT, currency="NGN",
        transaction_status=Transaction.PENDING,
        meta__vas_rail="vtpass", meta__vtpass_mode="live",
    ).first()


def _save(txn, state):
    txn.meta = {**txn.meta, STATE: state}
    txn.save(update_fields=["meta"])


#: How long an order may sit before its collection starts before the reconcile
#: cron treats it as interrupted.
UNSTARTED_GRACE = timedelta(seconds=60)


@transaction.atomic
def _transition(reference, expected, stage, **fields):
    txn = _locked(reference)
    if txn is None:
        return None
    state = txn.meta.get(STATE) or {}
    if state.get("stage") != expected:
        return None
    state = {**state, **fields, "stage": stage, "stage_at": timezone.now().isoformat()}
    _save(txn, state)
    return state


def start(txn, body):
    from wallet.services import LimitExceeded, biller_source_for_transaction

    if not live_funding_ready():
        return vtpass.rejected("Live bill collection is unavailable.")
    try:
        source = biller_source_for_transaction(txn.reference, amount=txn.amount)
    except LimitExceeded as exc:
        return vtpass.rejected(str(exc))
    config = settings.VTPASS
    destination = config["SETTLEMENT_ACCOUNT"]
    if source == destination or Wallet.objects.filter(account_number=destination).exists():
        return vtpass.rejected("The Zitch settlement account is unavailable.")
    state = _transition(
        txn.reference, None, "collecting", body=body, source=source,
        destination=destination, approval=config["WEMA_APPROVAL_REFERENCE"],
    )
    if state is None:
        return vtpass.pending()
    result = wema.transfer(
        txn.amount, txn.reference, f"Zitch bill {txn.reference}", source_account=source,
        destination_account=destination, destination_bank_code=config["SETTLEMENT_BANK_CODE"],
        destination_bank_name="Wema Bank", destination_name=config["SETTLEMENT_ACCOUNT_NAME"],
    )
    return _after_collection(txn, result)


def _after_collection(txn, result):
    if result.get("mock"):
        return vtpass.pending("Wema collection requires live confirmation.")
    if result.get("success"):
        if _transition(txn.reference, "collecting", "collected") is None:
            return vtpass.pending()
        return _fulfil(txn)
    # A result Wema named terminal (pending=False) without success is a refusal,
    # even with no status string: the debit did not happen. Only a result that
    # is pending, or that says nothing either way, waits for a status lookup.
    if result.get("pending") or (result.get("pending") is not False and not result.get("status")):
        platform = result.get("platform_reference")
        if platform:
            _transition(txn.reference, "collecting", "collecting", platform_reference=platform)
        return vtpass.pending("Awaiting confirmation of the Wema debit.")
    failure = vtpass.rejected("Wema declined the customer debit.")
    if _transition(txn.reference, "collecting", "finished", result=failure) is None:
        return vtpass.pending()
    return failure


def _fulfil(txn):
    identifier = vtpass.request_id(txn.reference, timezone.now())
    state = _transition(txn.reference, "collected", "fulfilling", request_id=identifier)
    if state is None:
        return vtpass.pending()
    return _after_fulfilment(txn, vtpass.submit(state["body"], identifier))


def _after_fulfilment(txn, result):
    if result.get("pending"):
        return result
    stage = "finished" if result.get("success") else "refund_due"
    if _transition(txn.reference, "fulfilling", stage, result=result) is None:
        return vtpass.pending()
    return result if stage == "finished" else _refund(txn)


@transaction.atomic
def _reserve_refund(txn):
    # The statement reader uses this narration token to recognize the credit
    # as backing the once-only local refund, including during the bank POST.
    wallet = Wallet.objects.select_for_update().get(user_id=txn.user_id)
    current = _locked(txn.reference)
    if current is None:
        return None
    state = current.meta.get(STATE) or {}
    if state.get("stage") != "refund_due" or wallet.account_number != state.get("source"):
        return None
    if (state.get("destination") != settings.VTPASS["SETTLEMENT_ACCOUNT"]
            or state.get("approval") != settings.VTPASS["WEMA_APPROVAL_REFERENCE"]):
        return None
    attempt = int(state.get("refund_attempts") or 0)
    if attempt >= MAX_REFUND_ATTEMPTS:
        return None
    token = "ZSET" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
    refund_reference = refund_reference_for(txn.reference, attempt)
    SettlementFunding.objects.create(
        wallet=wallet, account_number=wallet.account_number, amount=txn.amount, token=token,
        operator_reference=f"VTpass refund {txn.reference}",
    )
    state = {**state, "stage": "refunding", "stage_at": timezone.now().isoformat(),
             "refund_token": token, "refund_reference": refund_reference}
    _save(current, state)
    return state


#: Refund requests Wema may definitively refuse before the order stops retrying
#: and waits for an operator. Each attempt is a new FundWallet reference: a
#: reference the bank has refused cannot be sent again, and the old one is only
#: retired once the bank has named it failed, so no two can both land.
MAX_REFUND_ATTEMPTS = 5


def refund_reference_for(reference, attempt):
    """The FundWallet reference for refund ``attempt`` of a VTpass order.

    Attempt 0 keeps the original form, so orders already in flight resolve
    against the reference they were reserved with."""
    seed = reference if attempt == 0 else f"{reference}:refund:{attempt}"
    return "ZVRF" + sha256(seed.encode()).hexdigest().upper()[:16]


@transaction.atomic
def _refund_refused(txn, refused, result):
    """Retire a refund the bank definitively refused, so the next pass retries.

    Before this, a refused refund stayed in "refunding" for good: the status
    lookup kept reporting the failure, nothing moved the order on, and the
    customer's money sat neither delivered nor returned."""
    from .alerts import alert

    wallet = Wallet.objects.select_for_update().get(user_id=txn.user_id)
    current = _locked(txn.reference)
    if current is None:
        return None
    state = current.meta.get(STATE) or {}
    if state.get("stage") != "refunding" or state.get("refund_reference") != refused:
        return None
    # Only a reservation still PENDING can be retired. MATCHED means the
    # statement already shows the money arrived, whatever the lookup said.
    cancelled = SettlementFunding.objects.filter(
        wallet=wallet, token=state.get("refund_token"), amount=current.amount,
        status=SettlementFunding.PENDING,
    ).update(status=SettlementFunding.CANCELLED)
    if not cancelled:
        return None
    attempts = int(state.get("refund_attempts") or 0) + 1
    history = [*(state.get("refused_refunds") or []),
               {"reference": refused, "status": str(result.get("status") or ""),
                "message": str(result.get("message") or "")[:200]}]
    state = {**state, "stage": "refund_due", "stage_at": timezone.now().isoformat(),
             "refund_attempts": attempts, "refused_refunds": history,
             "refund_token": None, "refund_reference": None}
    _save(current, state)
    if attempts >= MAX_REFUND_ATTEMPTS:
        alert("VTpass refund refused by Wema on every attempt; the customer has not been "
              "repaid", level="error", reference=txn.reference, user=txn.user_id,
              amount=str(txn.amount), attempts=attempts,
              next="read the refusals in the order's vtpass_checkout.refused_refunds, fix the "
                   "cause with Wema, then reset refund_attempts to retry")
    return state


def _refund(txn):
    state = _reserve_refund(txn)
    if state is None:
        return vtpass.pending("The Wema refund is awaiting reconciliation.")
    result = wema.refund_collected_order(
        txn.amount, state["refund_reference"], state["refund_token"],
        destination_account=state["source"],
    )
    return _after_refund(txn, result, state["refund_reference"])


def _after_refund(txn, result, reference=None):
    # "partnership_archived" is our own guard answering, not the bank: the
    # request was never sent, so it is not one of the bank's refusals. Counting
    # it used up all five attempts during a pause without one call to the bank.
    if (reference and not result.get("mock") and not result.get("success")
            and result.get("pending") is False
            and result.get("code") != "partnership_archived"):
        # The bank named this refund failed (refused on submit, or a status
        # lookup reporting a failed status): nothing reached the customer.
        # Retire the reference; the next reconcile reserves a new one.
        _refund_refused(txn, reference, result)
        return vtpass.pending("The Wema refund was refused and will be retried.")
    if result.get("mock") or not result.get("success"):
        return vtpass.pending("Awaiting confirmation of the Wema refund.")
    failure = vtpass.rejected("The bill did not go through. Your money has been returned.")
    if _transition(txn.reference, "refunding", "finished", result=failure) is None:
        return vtpass.pending()
    return failure


def reconcile(reference):
    txn = Transaction.objects.filter(
        reference=reference, direction=Transaction.OUT,
        transaction_status=Transaction.PENDING,
        meta__vas_rail="vtpass", meta__vtpass_mode="live",
    ).first()
    if txn is None:
        return vtpass.pending()
    state = txn.meta.get(STATE) or {}
    stage = state.get("stage")
    if stage is None:
        # The request that reserved this order moves it to "collecting" a moment
        # after the debit commits. The cron reaches rows ten seconds old, so a
        # slow request could otherwise have its order failed under it. Only an
        # order still unstarted after a minute was interrupted.
        if txn.created > timezone.now() - UNSTARTED_GRACE:
            return vtpass.pending()
        failure = vtpass.rejected("This payment was interrupted before the Wema debit.")
        if _transition(reference, None, "finished", result=failure) is not None:
            return failure
    if stage == "collecting":
        outcome = wema.confirm_transfer_status(reference, platform_reference=state.get("platform_reference") or "")
        if (not outcome.get("success") and outcome.get("pending") is not False
                and providers.vas_never_authorised(reference, txn.meta, txn.created)):
            # The bank never asked to authorise the debit and can no longer
            # ask (its authorisation window has passed), so no money left the
            # customer's account: finish the order failed so it is released.
            failure = vtpass.rejected("This payment did not reach the bank. Your money has been returned.")
            if _transition(reference, "collecting", "finished", result=failure) is None:
                return vtpass.pending()
            return failure
        return _after_collection(txn, outcome)
    if stage == "collected":
        return _fulfil(txn)
    if stage == "fulfilling":
        result = vtpass.status(state["request_id"], **vtpass.kind(state["body"]))
        return _after_fulfilment(txn, result)
    if stage == "refund_due":
        return _refund(txn)
    if stage == "refunding":
        if SettlementFunding.objects.filter(token=state["refund_token"], wallet__user_id=txn.user_id,
                                            amount=txn.amount, status=SettlementFunding.MATCHED).exists():
            return _after_refund(txn, {"success": True})
        return _after_refund(txn, wema.confirm_credit_status(state["refund_reference"]),
                             state["refund_reference"])
    if stage == "finished":
        return state["result"]
    return vtpass.pending()


def collection_authorizable(txn):
    state = (txn.meta or {}).get(STATE) or {}
    config = settings.VTPASS
    return bool(
        (txn.meta or {}).get("vtpass_mode") == "live"
        and state.get("stage") == "collecting"
        and state.get("destination") == config["SETTLEMENT_ACCOUNT"]
        and state.get("approval") == config["WEMA_APPROVAL_REFERENCE"]
        and live_funding_ready()
    )


def authorize_refund(reference, max_age):
    """Authorize only a previously reserved Credit Wallet request."""
    from wallet.models import BillFundingBinding

    candidate = Transaction.objects.filter(
        meta__vtpass_checkout__refund_reference=reference,
        meta__vas_rail="vtpass", meta__vtpass_mode="live",
        transaction_status=Transaction.PENDING,
    ).only("reference", "user_id").first()
    # reconciliation=True: a refund already reserved must be confirmable while
    # new business is paused, or the bank's check on it is refused.
    if candidate is None or not live_funding_ready(reconciliation=True):
        return False, "unknown_vtpass_refund"
    wallet = Wallet.objects.select_for_update().get(user_id=candidate.user_id)
    txn = _locked(candidate.reference)
    if txn is None:
        return False, "inactive_vtpass_refund"
    state = txn.meta.get(STATE) or {}
    at = parse_datetime(state.get("stage_at") or "")
    if (state.get("stage") != "refunding" or state.get("refund_reference") != reference
            or at is None or not timezone.is_aware(at)
            or not 0 <= (timezone.now() - at).total_seconds() <= max_age
            or state.get("destination") != settings.VTPASS["SETTLEMENT_ACCOUNT"]
            or state.get("approval") != settings.VTPASS["WEMA_APPROVAL_REFERENCE"]
            or state.get("source") != wallet.account_number
            or not txn.user.is_active
            or not BillFundingBinding.objects.filter(transaction=txn, source_account=wallet.account_number).exists()
            or not SettlementFunding.objects.filter(
                wallet=wallet, token=state.get("refund_token"), account_number=wallet.account_number,
                amount=txn.amount, status=SettlementFunding.PENDING).exists()):
        return False, "inactive_vtpass_refund"
    return True, "approved_vtpass_refund"
