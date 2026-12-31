import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction as db_transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from accounts.models import IdentityProof, hash_identifier, record_identity_proof
from common.http import (
    MIN_TRANSFER, api, check_daily_limit, check_send_limits, fail, idempotent_replay,
    mask_pii, ok, parse_amount, require_user, spend_key, text_field, verify_transaction_pin,
)
from common.ratelimit import count_in_window, ratelimit
from utility.providers import (funding_initialize, funding_verify,
                               payment_provider, partnership_new_business_allowed)
from utility import wema as wema_provider

from .models import FundingIntent, Transaction, Wallet, WemaProvisioningAttempt
from .services import (
    DuplicateTransaction,
    InsufficientFunds,
    LimitExceeded,
    attach_existing_bank_account,
    ensure_reserved_account,
    existing_for_key,
    hold_funding_review,
    customer_safe_failure,
    customer_visible_transactions,
    customer_funding_account,
    wallet_balance_payload,
    get_or_create_wallet,
    make_reference,
    provision_wema_account,
    settle_funding,
    sync_bank_tier,
    settle_reserved_funding,
    transfer,
)

log = logging.getLogger("wallet")
User = get_user_model()
WEMA_ATTEMPT_TTL = timedelta(minutes=15)


@api
@require_user
def wallet_balance(request):
    """POST /api/wallet_balance/ {access_token}
    -> {success, wallet, user_first_name, user_last_name, user_phone_number, user_email,
        user_email_verified}
    """
    from accounts.views import avatar_url, spend_account_namespace
    from wallet.deposit_sync import refresh_deposits_briefly

    user = request.user_obj
    # Read the partner-bank statement first (bounded wait, throttled per
    # account) so a deposit made seconds ago is in the balance the app shows.
    refresh_deposits_briefly(user)
    wallet = get_or_create_wallet(user)
    balances = wallet_balance_payload(user, wallet=wallet)
    return ok(
        success=True,
        # Legacy clients read "wallet" as the total, including genuine holds.
        wallet=str(balances["balance"]),
        **{key: str(value) for key, value in balances.items()},
        **customer_funding_account(user),
        account_namespace=spend_account_namespace(user),
        user_first_name=user.first_name or "",
        user_last_name=user.last_name or "",
        user_phone_number=user.phone or "",
        user_email=user.email or "",
        # Account details locks a verified email (17 Nov 2026).
        user_email_verified=bool(user.email_verified),
        user_avatar=avatar_url(request, user),
    )


@api
@require_user
def wallet_account(request):
    """POST /api/wallet/account/ {access_token}
    -> {success, account_number, account_name, bank_name, bank_accounts}

    A fast, side-effect-free read of the user's dedicated funding account: it never
    calls the provider on load. (A reserve needs the raw BVN, which we never store,
    so a read-time attempt can't succeed — it would only hang the Add-money page on
    a slow provider call.) Provisioning is explicit: at BVN verification time, or via
    /api/wallet/account/create/, both of which have the BVN in hand.
    """
    user = request.user_obj
    wallet = get_or_create_wallet(user)
    # The customer is looking at the account they are about to pay into: watch it
    # closely for a while so the deposit lands seconds after Wema posts it.
    from wallet.deposit_sync import expect_deposit
    expect_deposit(wallet=wallet)
    return ok(
        success=True,
        **{**customer_funding_account(user), **_account_setup_state(user, wallet)},
        bvn_verified=user.bvn_verified,
        nin_verified=user.nin_verified,
        # The customer's registered legal name, so the Add-money screen can always
        # show whose account this is — even before it's provisioned, or on the rare
        # provider response that omits the holder name (account_name is blank).
        holder_name=(user.get_full_name() or "").strip(),
    )


def _account_payload(wallet, **extra) -> dict:
    """The dedicated-account fields every account endpoint returns, plus extras."""
    return {"success": True, **customer_funding_account(wallet.user), **extra}


def _active_wema_attempt(user, *, identity_type: str | None = None,
                         identity_hash: str | None = None):
    qs = WemaProvisioningAttempt.objects.filter(
        user=user,
        status=WemaProvisioningAttempt.PENDING,
        expires_at__gt=timezone.now(),
    )
    if identity_type:
        qs = qs.filter(identity_type=identity_type)
    if identity_hash:
        qs = qs.filter(identity_hash=identity_hash)
    return qs.order_by("-created").first()


def _account_from_an_earlier_try(user, wallet, *, bvn: str, nin: str):
    """The wallet with the account the bank already holds for this customer, or None.

    Asked before a verified customer's BVN or NIN goes to the bank again: when they
    switch from a verified BVN to a NIN, and when an earlier try was not finished.
    A first setup has nothing to read back.
    """
    from wallet.partnership import bank_setup_tried

    kind = "bvn" if user.bvn_verified else "nin" if user.nin_verified else ""
    if wallet.account_number or not kind or not (bvn or nin):
        return None
    if not (kind == "bvn" and nin) and not bank_setup_tried(user):
        return None
    recovered, _detail = attach_existing_bank_account(user, using_bvn=kind == "bvn")
    return recovered if recovered is not None and recovered.account_number else None


def _account_setup_state(user, wallet) -> dict:
    from .identity import accepted_identity_pending

    funding = customer_funding_account(user)
    if (funding.get("provider") != "partnership"
            or funding.get("account_setup_state") in {"legacy_funding_review", "bank_history_review", "partnership_unavailable"}):
        return {"account_setup_state": funding.get("account_setup_state", "partnership_unavailable"),
                "otp_required": False,
                "identity_verified": bool(user.bvn_verified or user.nin_verified)}
    if accepted_identity_pending(user):
        return {"account_setup_state": "processing", "pending": True,
                "otp_required": False, "identity_verified": False}
    if wallet.account_number:
        return {
            "account_setup_state": "ready",
            "otp_required": False,
            "identity_verified": bool(user.bvn_verified or user.nin_verified),
        }
    attempt = _active_wema_attempt(user)
    if attempt is not None:
        return {
            "account_setup_state": "otp_pending",
            "otp_required": True,
            "tracking_id": attempt.tracking_id,
            "using_bvn": attempt.identity_type == WemaProvisioningAttempt.BVN,
            # Only Wema knows the identity-linked destination.
            **_otp_delivery(None, using_bvn=attempt.identity_type == WemaProvisioningAttempt.BVN),
            "identity_verified": bool(user.bvn_verified or user.nin_verified),
        }
    if user.bvn_verified or user.nin_verified:
        from .account_recovery import active_account_recovery
        recovery = active_account_recovery(user)
        if recovery:
            return {"account_setup_state": "recovery_ready", "otp_required": False,
                    "identity_verified": True, "account_recovery_available": True,
                    "recovery_identity_type": recovery.identity_type}
        return {
            "account_setup_state": "identity_verified",
            "otp_required": False,
            "identity_verified": True,
        }
    return {
        "account_setup_state": "identity_required",
        "otp_required": False,
        "identity_verified": False,
    }


@api
@ratelimit("account_create", limit=5, window=60)
@require_user
def wallet_account_create(request):
    """POST /api/wallet/account/create/ {access_token, bvn?, nin?}
    -> {success, account_number, account_name, bank_name, bank_accounts, tier,
        bvn_verified, nin_verified}

    The one-step "get my account" / KYC flow: the BVN (or NIN) is handed to Wema's
    reserved-account onboarding, which validates it (CBN rules — Wema won't issue a
    dedicated account for a number that fails its own KYC) and issues the NUBAN. On
    success the user is marked KYC-verified for that identifier and their tier
    recomputed, so a single BVN both provisions the virtual wallet account AND lifts
    their limit. Tier 1 accepts either BVN or NIN. Idempotent:
    returns the existing account on a repeat call.

    Note: we deliberately do NOT gate on a separate BVN details-match product here —
    gating on it would block account creation even though reserved-account onboarding
    does its own BVN check.
    """
    user = request.user_obj
    if not partnership_new_business_allowed(user):
        from wallet.partnership import REVIEW_MESSAGE
        return fail(REVIEW_MESSAGE, status=409, code="legacy_funding_review")
    wallet = get_or_create_wallet(user)
    if _account_setup_state(user, wallet)["account_setup_state"] == "processing":
        return ok(success=False, pending=True, otp_required=False,
                  account_setup_state="processing",
                  message="Your bank accepted the code. Your identity check is still processing.")
    bvn = "".join(ch for ch in text_field(request.data, "bvn") if ch.isdigit())
    nin = "".join(ch for ch in text_field(request.data, "nin") if ch.isdigit())

    # Retain verified identity and existing bank recovery holds. An independently verified
    # customer may explicitly start their first Wema ownership/issuance challenge.
    from wallet.partnership import first_partnership_setup
    if user.bvn_verified and bvn and not first_partnership_setup(user):
        return fail("Your BVN is already verified. You do not need to enter it again.", status=409)
    if user.nin_verified and nin and not first_partnership_setup(user):
        return fail("Your NIN is already verified. You do not need to enter it again.", status=409)
    # A missing BVN NUBAN must not dead-end the customer. Try the provider
    # read-back first, but if Wema has not returned the account, continue
    # through the normal onboarding path below. Wema supports NIN-based
    # account creation for existing customers; its OTP is bound to the NIN
    # record and does not require asking for the verified BVN again.
    recovered = _account_from_an_earlier_try(user, wallet, bvn=bvn, nin=nin)
    if recovered is not None:
        return ok(**_account_payload(
            recovered, already=True, tier=user.tier,
            bvn_verified=user.bvn_verified, nin_verified=user.nin_verified,
            message="Your verified bank account has been reconnected."))

    if wallet.account_number:
        if len(bvn) == 11 or len(nin) == 11:
            identity_type, raw_identity = _identity_for_attempt(bvn, nin)
            payload, status = _verify_existing_wema_identity(
                user, wallet, identity_type, raw_identity)
            if payload.get("success"):
                return ok(**payload)
            return JsonResponse(payload, status=status)
        # already provisioned — return it (idempotent)
        return ok(**_account_payload(
            wallet, tier=user.tier, bvn_verified=user.bvn_verified, nin_verified=user.nin_verified))

    if len(bvn) != 11 and len(nin) != 11:
        if user.tier1_identity_verified:
            identity_label = "BVN" if user.bvn_verified else "NIN"
            recovered, _detail = attach_existing_bank_account(user, using_bvn=user.bvn_verified)
            if recovered is not None and recovered.account_number:
                return ok(**_account_payload(
                    recovered, already=True, tier=user.tier,
                    bvn_verified=user.bvn_verified, nin_verified=user.nin_verified,
                    message="Your verified bank account has been reconnected."))
            state = _account_setup_state(user, wallet)
            if state.get("account_setup_state") == "otp_pending":
                resend = wema_provider.resend_wallet_otp(
                    user.phone or "",
                    str(state.get("tracking_id") or ""),
                    bvn=bool(state.get("using_bvn")),
                )
                state["otp_resent"] = bool(resend.get("success"))
                message = (
                    f"Your {identity_label} is already verified. Our partner bank accepted the request to resend "
                    "the account setup code; enter it to finish issuing your account number."
                    if resend.get("success") else
                    f"Your {identity_label} is already verified. Enter the existing partner-bank account "
                    "setup code to finish issuing your account number."
                )
            elif state.get("account_setup_state") == "recovery_ready":
                message = (
                    f"Your {identity_label} remains verified. Complete the bank's face step "
                    "to finish issuing your account number."
                )
            elif state.get("account_setup_state") == "processing":
                message = (
                    f"Your {identity_label} is already verified. The bank accepted your account setup "
                    "and is still processing it. Check again shortly for your account number."
                )
            else:
                message = (
                    f"Your {identity_label} is already verified, but the bank has not confirmed an account number. "
                    "Please contact support to recover account setup. Do not restart identity verification."
                )
            return ok(
                **state,
                success=True,
                bvn_verified=user.bvn_verified,
                nin_verified=user.nin_verified,
                holder_name=(user.get_full_name() or "").strip(),
                message=message,
            )
        return fail("Enter your 11-digit BVN or NIN")
    using_bvn = len(bvn) == 11

    # Wema mints the NUBAN via a BVN/NIN + OTP round-trip (the sole funding rail),
    # not a one-step reserve — start it here so the existing "Get my account" call
    # drives the flow: the client shows the OTP step and finishes on
    # /api/wallet/wema/verify-otp/ (which persists the account + lifts KYC).
    res, identity_error = _start_wema_attempt(user, bvn if using_bvn else "", nin if not using_bvn else "")
    if identity_error:
        return fail(identity_error, status=409)
    if not res.get("success"):
        # The bank already holds a customer record for this person, so there is
        # nothing left to create and every retry is refused for the same reason —
        # the account has to be READ BACK instead. Without this the funding screen
        # loops forever for anyone whose identity is verified but whose NUBAN never
        # reached us. Same recovery /api/wallet/wema/create/ already does.
        recovered = _adopt_existing_wema_account(user, using_bvn=using_bvn,
                                                 reason=res.get("message", ""))
        if recovered is not None:
            wallet = get_or_create_wallet(user)
            return ok(**_account_payload(
                wallet, already=True, tier=user.tier,
                bvn_verified=user.bvn_verified, nin_verified=user.nin_verified,
                message="Your bank account was already set up — we've reconnected it."))
        return fail(res.get("message", "Couldn't start account creation"), status=502)
    return ok(success=True, otp_required=True, tracking_id=res.get("tracking_id", ""),
              **_otp_delivery(res, using_bvn=using_bvn),
              using_bvn=using_bvn, mock=res.get("mock", False),
              message=_otp_prompt(using_bvn))


# ------------------- WEMA / ALAT wallet provisioning (OTP) -------------------
# Wema mints a dedicated NUBAN via a BVN/NIN + OTP round-trip and exposes NO
# inbound-credit webhook — deposits to the NUBAN are detected by the reconcile_wema
# poller. These three endpoints drive the OTP flow; they are gated on Wema being the
# funding rail (or configured).
def _wema_funding_enabled() -> bool:
    return (payment_provider() == "wema"
            or wema_provider.wema_live() or wema_provider.wema_simulation())


# --- Where the bank's code actually goes -----------------------------------
#
# ALAT validates the identity against its issuing register and then SMSes the
# consent code to the phone number ON THAT RECORD: the NIMC line for a NIN, the
# BVN line for a BVN. Not the number the customer registered with Zitch, and not
# the same line for both identities.
#
# Telling them otherwise is not a cosmetic slip. The customer stares at a handset
# that will never buzz, taps Resend (which re-sends to the same unreachable line),
# and concludes the NIN step is asking for a BVN code. The face route below is the
# real answer for an unreachable line — but only if the screen says so.
#
# So: describe the destination by IDENTITY, and quote a number only when ALAT
# itself returned one.
def _otp_prompt(using_bvn: bool) -> str:
    kind = "BVN" if using_bvn else "NIN"
    # "is sending", not "sent". What we actually observe is that Wema ACCEPTED the
    # request and handed back a tracking id; delivery happens on their side and we
    # get no confirmation of it either way. Stating it as done is a promise we
    # cannot keep — and it is currently being broken in production, where NIN
    # requests return 200 with a tracking id and no SMS reaches the customer (open
    # with Wema). Someone who then waits for a message that never comes reasonably
    # concludes the app is broken, so the sentence also names the route that does
    # work rather than leaving them to find it under "No code arriving?".
    return (f"Our partner bank accepted the code request for your {kind}. "
            "Check for an SMS on the phone number registered on it. Enter that code to finish.")


def _otp_delivery(res: dict | None, *, using_bvn: bool) -> dict:
    """The destination fields every OTP-issuing response returns.

    ``otp_destination`` stays empty unless the bank named a number, so a client
    rendering `otp_destination || "your phone"` can no longer be handed the wrong
    phone. ``otp_destination_kind`` is what clients should render from.
    """
    return {
        "otp_destination": str((res or {}).get("otp_destination") or ""),
        "otp_destination_kind": "bvn" if using_bvn else "nin",
    }


def _identity_for_attempt(bvn: str, nin: str) -> tuple[str, str]:
    """Return the single identity type/value accepted for wallet onboarding."""
    if len(bvn) == 11:
        return WemaProvisioningAttempt.BVN, bvn
    return WemaProvisioningAttempt.NIN, nin


def _identity_owned_by_another_user(user, identity_type: str, raw: str) -> bool:
    field = "bvn_hash" if identity_type == WemaProvisioningAttempt.BVN else "nin_hash"
    return User.objects.exclude(pk=user.pk).filter(**{field: hash_identifier(raw)}).exists()


def _record_wema_attempt(user, tracking_id: str, identity_type: str,
                         raw_identity: str) -> WemaProvisioningAttempt:
    """Persist the identity binding after Wema accepts initiation; no raw ID."""
    now = timezone.now()
    WemaProvisioningAttempt.objects.filter(
        user=user, status=WemaProvisioningAttempt.PENDING,
    ).exclude(tracking_id=tracking_id).update(status=WemaProvisioningAttempt.FAILED)
    attempt, _ = WemaProvisioningAttempt.objects.update_or_create(
        user=user, tracking_id=tracking_id,
        defaults={
            "identity_type": identity_type,
            "identity_hash": hash_identifier(raw_identity),
            "identity_last4": raw_identity[-4:],
            "status": WemaProvisioningAttempt.PENDING,
            "otp_verified_at": None,
            "expires_at": now + WEMA_ATTEMPT_TTL,
        },
    )
    return attempt


# The gateway's way of saying "this customer is already onboarded". Matched on the
# durable part of the wording rather than the whole string, which varies by product
# and is brand-stripped by _msg before it reaches us.
_ALREADY_ONBOARDED = re.compile(
    r"(already\s+exist|already\s+set\s*up|account\s+already|customer\s+already)",
    re.I,
)


def bank_has_customer(res) -> bool:
    """The bank refused to open an account because it already holds one."""
    return bool(res.get("code") == "existing_customer"
                or _ALREADY_ONBOARDED.search(res.get("message", "") or ""))


def _adopt_existing_wema_account(user, *, using_bvn: bool, reason: str) -> dict | None:
    """Attach the NUBAN the bank ALREADY holds for this customer. None if there isn't one.

    Creation is refused once the bank has a customer record, so a user in that state
    can never finish setup by retrying — the account must be read back instead. It is
    looked up by the user's OWN phone number (the same key creation would have used),
    so this adopts that customer's account and no one else's.

    Deliberately does NOT touch the KYC tier or mark the BVN/NIN verified: the OTP
    round-trip is what attests the identity, and this path has no OTP. The user gets
    a working funding account; lifting the tier still requires the normal flow.
    """
    if not _ALREADY_ONBOARDED.search(reason or ""):
        return None
    wallet, _detail = attach_existing_bank_account(user, using_bvn=using_bvn)
    if wallet is None or not wallet.account_number:
        return None
    return _account_payload(
        wallet, already=True,
        message="Your bank account was already set up — we've reconnected it.")


def _mark_identity_upgrade_required(wallet, required: bool = True) -> None:
    """Persist (or clear) "this NUBAN needs the combined upgrade".

    Written on the refusal rather than re-derived, because the only way to learn
    it is to ask the provider - and asking means having already collected the
    identity we are about to refuse.
    """
    if wallet is None or wallet.identity_upgrade_required == required:
        return
    wallet.identity_upgrade_required = required
    wallet.save(update_fields=["identity_upgrade_required"])


def _verify_existing_wema_identity(user, wallet, identity_type: str, raw_identity: str) -> tuple[dict, int]:
    kind = "bvn" if identity_type == WemaProvisioningAttempt.BVN else "nin"
    raw_identity = "".join(ch for ch in (raw_identity or "") if ch.isdigit())
    if len(raw_identity) != 11:
        return {"success": False, "message": f"Enter your 11-digit {kind.upper()}"}, 400
    if not wallet.account_number:
        return {"success": False, "message": "Set up your partner-bank account first"}, 400

    identity_hash = hash_identifier(raw_identity)
    if (getattr(user, f"{kind}_verified", False)
            and not hmac.compare_digest(getattr(user, f"{kind}_hash", ""), identity_hash)):
        return {"success": False,
                "message": f"That {kind.upper()} does not match the identity already verified on this account."}, 409
    if getattr(user, f"{kind}_verified", False) and getattr(user, f"{kind}_hash", "") == identity_hash:
        return _account_payload(
            wallet,
            already=True,
            upgraded=True,
            tier=user.tier,
            bvn_verified=user.bvn_verified,
            nin_verified=user.nin_verified,
            message=f"{kind.upper()} already verified with your existing partner-bank account",
        ), 200

    if _identity_owned_by_another_user(user, kind, raw_identity):
        return {
            "success": False,
            "message": f"This {kind.upper()} is already linked to another Zitch account",
        }, 409

    pending = WemaProvisioningAttempt.objects.filter(
        user=user,
        identity_type=identity_type,
        identity_hash=identity_hash,
        status=WemaProvisioningAttempt.PENDING,
        expires_at__gt=timezone.now(),
    ).order_by("-created").first()
    if pending is not None:
        return _account_payload(
            wallet,
            otp_required=True,
            tracking_id=pending.tracking_id,
            **_otp_delivery(None, using_bvn=identity_type == WemaProvisioningAttempt.BVN),
            using_bvn=identity_type == WemaProvisioningAttempt.BVN,
            tier=user.tier,
            bvn_verified=user.bvn_verified,
            nin_verified=user.nin_verified,
            message=_otp_prompt(identity_type == WemaProvisioningAttempt.BVN),
        ), 200

    # No OTP attempt here. Wema exposes no OTP continuation for a SECOND identity
    # on a NUBAN it has already created (see wema_wallet_upgrade_tier2) - the
    # combined existing-account upgrade is the only route. Asking anyway is what
    # produced the production defect this branch was rewritten for: the request
    # is made, the bank refuses with "customer already exists", and the customer
    # is told the number cannot be used only AFTER they have handed it over. On
    # WhatsApp that read as "enter your NIN securely" followed immediately by
    # "we can't take your NIN", in the same burst.
    #
    # Refusing up front is also what makes the state knowable without a provider
    # round-trip, so every surface can decline to ask in the first place.
    _mark_identity_upgrade_required(wallet)
    return {
        "success": False,
        "upgrade_required": True,
        "next_step": "tier2_upgrade",
        "upgrade_endpoint": "/api/wallet/wema/upgrade-tier2/",
        "identity_face_available": wema_provider.face_verify_live(),
        "face_start_endpoint": ("/api/kyc/face/start/" if wema_provider.face_verify_live() else ""),
        "message": (
            "Your bank account is already open, so your bank needs the rest of your "
            "details together in one step - it can't take your "
            f"{kind.upper()} on its own.\n\n"
            "Open *Verify identity* in the Zitch app to finish. Nothing you've "
            "already verified is lost."
        ),
    }, 409



@db_transaction.atomic
def _start_wema_attempt(user, bvn: str, nin: str) -> tuple[dict | None, str | None]:
    """Start and bind an OTP request, returning (provider_result, error)."""
    # Serialize app/chat starts against historical funding holds.
    Wallet.objects.select_for_update().get(user=user)
    if not partnership_new_business_allowed(user):
        from wallet.partnership import REVIEW_MESSAGE
        return None, REVIEW_MESSAGE
    identity_type, raw_identity = _identity_for_attempt(bvn, nin)
    if not re.fullmatch(r"[0-9]{11}", raw_identity):
        return None, "Enter your 11-digit BVN or NIN"
    stored_hash = getattr(user, f"{identity_type}_hash", "")
    if (getattr(user, f"{identity_type}_verified", False)
            and not hmac.compare_digest(stored_hash, hash_identifier(raw_identity))):
        return None, "This identity does not match the identity already verified on your account."
    if _identity_owned_by_another_user(user, identity_type, raw_identity):
        return None, "This identity is already linked to another account. Contact support if this is unexpected."
    # Wema explicitly forbids reusing customer identity fields across creation
    # requests. If this user restarts the screen while a valid attempt exists,
    # return that opaque tracking reference and use the dedicated resend endpoint;
    # do not submit the BVN/NIN to account creation a second time.
    existing = WemaProvisioningAttempt.objects.filter(
        user=user,
        identity_type=identity_type,
        identity_hash=hash_identifier(raw_identity),
        status=WemaProvisioningAttempt.PENDING,
        expires_at__gt=timezone.now(),
    ).order_by("-created").first()
    if existing is not None:
        return {
            "success": True,
            "tracking_id": existing.tracking_id,
            # Wema sends this code to the phone held on the selected identity
            # record, not necessarily the Zitch account phone. Never invent a
            # destination when reusing an attempt.
            "otp_destination": "",
            "otp_destination_kind": identity_type,
            "reused": True,
        }, None
    email = user.email or f"{user.phone}@zitch.app"
    res = wema_provider.create_wallet_request(user.phone or "", email, bvn=bvn, nin=nin)
    if not res.get("success"):
        return res, None
    tracking_id = str(res.get("tracking_id") or "").strip()
    if not tracking_id:
        return {"success": False, "message": "Couldn't start account creation"}, None
    _record_wema_attempt(user, tracking_id, identity_type, raw_identity)
    return res, None


@api
@ratelimit("wema_wallet_create", limit=5, window=60)
@require_user
def wema_wallet_create(request):
    """POST /api/wallet/wema/create/ {access_token, bvn?, nin?}
    -> {success, tracking_id, otp_destination, using_bvn, message}

    Step 1: submit the BVN (or NIN); Wema sends an OTP to the customer's phone.
    The client then calls /api/wallet/wema/verify-otp/ with the code + tracking_id.
    Idempotent: returns the existing account if one is already provisioned.
    """
    return start_wema_identity(
        request.user_obj, bvn=request.data.get("bvn"), nin=request.data.get("nin"))


def start_wema_identity(user, *, bvn="", nin=""):
    """Shared authenticated-user entry point for bank identity onboarding."""
    if not partnership_new_business_allowed(user):
        from wallet.partnership import REVIEW_MESSAGE
        return fail(REVIEW_MESSAGE, status=409, code="legacy_funding_review")
    if not _wema_funding_enabled():
        return fail("Bank account creation is not available right now")
    wallet = get_or_create_wallet(user)
    if _account_setup_state(user, wallet)["account_setup_state"] == "processing":
        return ok(success=False, pending=True, otp_required=False,
                  account_setup_state="processing",
                  message="Your bank accepted the code. Your identity check is still processing.")
    if not isinstance(bvn or "", str) or not isinstance(nin or "", str):
        return fail("Enter your 11-digit BVN or NIN")
    bvn, nin = (bvn or "").strip(), (nin or "").strip()
    if (bvn and not re.fullmatch(r"[0-9]{11}", bvn)
            or nin and not re.fullmatch(r"[0-9]{11}", nin)):
        return fail("Enter your 11-digit BVN or NIN")
    if bvn and nin:
        return fail("Choose one identity for account setup; submit both through the Tier 2 upgrade.")
    from wallet.partnership import first_partnership_setup
    if user.bvn_verified and bvn and not first_partnership_setup(user):
        return fail("Your BVN is already verified. You do not need to enter it again.", status=409)
    if user.nin_verified and nin and not first_partnership_setup(user):
        return fail("Your NIN is already verified. You do not need to enter it again.", status=409)
    # A missing BVN NUBAN must not block the independent NIN rail. Read back
    # an existing account first; if Wema has not returned one, continue to
    # _start_wema_attempt below so the SMS OTP can issue the account.
    recovered = _account_from_an_earlier_try(user, wallet, bvn=bvn, nin=nin)
    if recovered is not None:
        return ok(**_account_payload(
            recovered, already=True, tier=user.tier,
            bvn_verified=user.bvn_verified, nin_verified=user.nin_verified,
            message="Your verified bank account has been reconnected."))
    if len(bvn) == 11:
        using_bvn = True
        identity_type = WemaProvisioningAttempt.BVN
        raw_identity = bvn
    elif len(nin) == 11:
        using_bvn = False
        identity_type = WemaProvisioningAttempt.NIN
        raw_identity = nin
    else:
        if wallet.account_number:
            return ok(**_account_payload(wallet, already=True,
                                         message="Your account is already set up"))
        return fail("Enter your 11-digit BVN or NIN")

    if wallet.account_number:
        payload, status = _verify_existing_wema_identity(user, wallet, identity_type, raw_identity)
        if payload.get("success"):
            return ok(**payload)
        # Forward upgrade_required. Without it every refusal looks alike to the
        # client, so it cannot tell "that number is wrong, try again" from "this
        # account can only be finished by the combined upgrade" - and it kept
        # offering the retry that can never succeed.
        return JsonResponse(payload, status=status)
    res, identity_error = _start_wema_attempt(user, bvn, nin)
    if identity_error:
        return fail(identity_error, status=409)
    if not res.get("success"):
        # "Customer records already exist": the bank already holds an account for
        # this customer, so there is nothing to create — it has to be FETCHED. Without
        # this the flow dead-ends for good, since every retry asks to create the same
        # customer again and is refused for the same reason. Reachable whenever the
        # NUBAN is missing on our side but present on theirs: a wallet whose
        # test-mode account number was cleared, a half-finished earlier setup, or a
        # provisioning callback we never received.
        recovered = _adopt_existing_wema_account(user, using_bvn=using_bvn,
                                                 reason=res.get("message", ""))
        if recovered is not None:
            wallet = get_or_create_wallet(user)
            return ok(**_account_payload(
                wallet,
                already=True,
                upgrade_required=True,
                message=(
                    "Your partner-bank account was reconnected. To verify another identity "
                    "on an existing partner-bank account, complete BVN, NIN and a live "
                    "selfie together."
                ),
            ))
        if bank_has_customer(res):
            # Wema confirmed existing Wema customers can onboard, so this is not
            # a customer instruction to retry forever. It means Wallet Service
            # rejected one of the submitted creation fields as a duplicate and
            # support needs the provider-side reason/profile outcome.
            if wema_provider.face_verify_paused():
                # No other way in while the bank's face page is down: tell the team.
                from whatsapp.router import _page_existing_customer, record_existing_customer
                kind = "bvn" if using_bvn else "nin"
                record_existing_customer(user, kind)
                _page_existing_customer(user, kind)
            return fail("Your bank says these details are already registered. Contact Zitch support and we'll sort your account setup out.", status=409,
                        code="existing_customer")
        # Labelled when the bank did not answer, so the sign-up page does not count
        # it as one of the customer's tries.
        return fail(res.get("message", "Couldn't start account creation"), status=502,
                    **({"code": "bank_unavailable"} if res.get("transient") else {}))
    # otp_required, like the account/create/ twin above. Both endpoints end the
    # same way - an attempt is open and the next call is verify-otp - so a client
    # that reads this flag to decide whether to show the code screen was getting
    # `undefined` from one of the two and skipping it.
    return ok(success=True, otp_required=True, tracking_id=res.get("tracking_id", ""),
              **_otp_delivery(res, using_bvn=using_bvn),
              using_bvn=using_bvn, mock=res.get("mock", False),
              # The earlier request is still open, so the bank sent nothing new.
              reused=bool(res.get("reused")),
              # The bank's own success wording is dropped here on purpose. It is
              # free text from a Wallet Service that fronts both identity rails, so
              # it is not guaranteed to name the identity the customer actually
              # entered — and on this screen the identity IS the instruction, since
              # it is the only thing that tells them which handset to pick up. Our
              # wording is derived from the attempt, so it cannot disagree with it.
              # Failure paths still surface the gateway's message unchanged.
              message=_otp_prompt(using_bvn))


# Wrong bank codes allowed on one account-opening attempt before it is closed.
# The bank's own limit is not documented, and the app and WhatsApp routes both
# reach this function, so the cap lives here rather than in either caller.
BANK_OTP_MAX_REJECTIONS = 5


def _bank_otp_rejections(attempt) -> int:
    """Count one rejected code against this initiation and return the total.

    The key carries the attempt's expiry so a restart that the bank answers with
    the same tracking id (update_or_create keeps the row) starts a fresh count.
    """
    key = f"wema-otp-reject:{attempt.pk}:{int(attempt.expires_at.timestamp())}"
    return count_in_window(key, int(WEMA_ATTEMPT_TTL.total_seconds()) + 3600)


def complete_wema_provisioning(user, otp: str, tracking_id: str,
                               echoed_identity: str = "") -> tuple[dict, int]:
    """Validate a Wema account-creation OTP and finish provisioning: fetch and
    persist the NUBAN, lift the PND hold, and (name-match permitting) bind the
    verified identity. Returns (payload, http_status); payload["success"] says
    which. Shared by the app endpoint below and the WhatsApp add-account flow,
    so the AML-sensitive logic lives exactly once.

    The identity and its type come from the server-side initiation record, never
    from caller claims; echoed_identity, when supplied by older app clients, must
    match that record or the request is rejected loudly.
    """
    if not all(isinstance(value, str) for value in (otp, tracking_id, echoed_identity)):
        return {"success": False, "message": "Enter a valid verification code and reference."}, 400
    otp, tracking_id = otp.strip(), tracking_id.strip()
    wallet = get_or_create_wallet(user)
    # NOTE: no early return when a NUBAN already exists. The bank's Account Creation
    # callback can provision it before the customer finishes the OTP step, and an
    # early return here would skip the KYC/tier block below — leaving them with a
    # working account permanently stuck at the tier-0 limit. Provisioning is skipped
    # when it is already done; identity verification still runs.
    already = bool(wallet.account_number)
    if not otp or not tracking_id:
        return {"success": False, "message": "Enter the OTP sent to your phone"}, 400
    submitted_at = timezone.now()
    # Hold only this attempt while consuming the bank's one-time credential.
    # A conditional timestamp update AFTER two concurrent provider calls cannot
    # protect the OTP: the second bank call would already have replayed it.
    with db_transaction.atomic():
        attempt = WemaProvisioningAttempt.objects.select_for_update().filter(
            user=user, tracking_id=tracking_id, status=WemaProvisioningAttempt.PENDING,
        ).first()
        if attempt is None or (attempt.expires_at <= submitted_at and attempt.otp_verified_at is None):
            return {"success": False, "message": "This verification request has expired. Start account setup again."}, 400
        using_bvn = attempt.identity_type == WemaProvisioningAttempt.BVN
        # Older clients may echo the identity; the initiation record is binding.
        echoed = "".join(ch for ch in (echoed_identity or "") if ch.isdigit())
        if echoed and not hmac.compare_digest(hash_identifier(echoed), attempt.identity_hash):
            return {"success": False, "message": "Identity details do not match this verification request."}, 400
        if attempt.otp_verified_at is None:
            val = wema_provider.validate_wallet_otp(user.phone or "", otp, tracking_id, bvn=using_bvn)
            if not val.get("success"):
                # Only a code the bank answered and turned down counts; a gateway
                # outage ("raw" absent) is not the customer guessing.
                if "raw" in val and _bank_otp_rejections(attempt) >= BANK_OTP_MAX_REJECTIONS:
                    attempt.expires_at = submitted_at
                    attempt.save(update_fields=["expires_at"])
                    log.warning("wema_otp_attempts_exhausted user=%s attempt=%s", user.id, attempt.pk)
                    return {"success": False,
                            "message": "Too many incorrect codes. Start account setup again."}, 400
                return {"success": False, "message": val.get("message", "OTP verification failed"),
                        **({} if "raw" in val else {"code": "bank_unavailable"})}, 502
            # A slow accepted response retains the valid submission timestamp.
            attempt.otp_verified_at = submitted_at
            attempt.save(update_fields=["otp_verified_at"])
    if already:
        # Provisioned already (by an earlier verify, or by the bank's Account Creation
        # callback). Skip the provisioning write. The holder name is NOT read back from
        # the wallet here — it is resolved from the bank in the name-match block below,
        # for the reason spelled out there.
        holder_name = None
    else:
        acct = wema_provider.get_account_details(user.phone or "", bvn=using_bvn)
        if not acct.get("success") or not acct.get("account_number"):
            # ALAT can accept the OTP before its account-details endpoint is
            # populated. The OTP is one-time, so presenting its transient
            # "Account Details not found" response as a retry would make the
            # customer submit a spent credential. Keep the pending attempt for
            # the profiled Account Creation callback/reconciliation path.
            return {
                "success": False,
                "pending": True,
                "otp_required": False,
                "account_setup_state": "processing",
                "message": "Your bank accepted the code. Your account is still being created.",
            }, 202
        wallet, outcome = provision_wema_account(
            user, account_number=acct["account_number"],
            account_name=acct.get("account_name", ""), bank_name=acct.get("bank_name", ""),
            source="otp")
        if outcome.startswith("conflict"):
            log.warning("wema_account_conflict user=%s account=%s outcome=%s",
                        user.id, acct["account_number"], outcome)
            return {"success": False,
                    "message": "We couldn't finish setting up your account. Please contact support."}, 409
        # Lift the Post-No-Debit hold ALAT places on a new Tier-1 NUBAN — until it's
        # lifted the account can be funded but not debited, so a payout/VAS from the
        # user's own NUBAN would fail. Best-effort: the account is already usable for
        # receiving; a failure here is logged and retried on the next verify/reconcile
        # rather than blocking a successful provisioning.
        pnd = wema_provider.lift_debit_restriction(acct["account_number"], bvn=using_bvn)
        if not pnd.get("success"):
            log.warning("wema_pnd_lift_failed user=%s account=%s msg=%s",
                        user.id, acct["account_number"], pnd.get("message", ""))
        holder_name = acct.get("account_name", "")
    from .identity import finish_accepted_identity

    identity_outcome = finish_accepted_identity(attempt, holder_name=holder_name)
    user.refresh_from_db()
    if identity_outcome == "conflict":
        return {"success": False,
                "message": "This identity is already linked to another account. Contact support."}, 409
    if identity_outcome in ("pending", "ignored"):
        return {"success": False, "pending": True, "otp_required": False,
                "account_setup_state": "processing",
                "message": "Your bank accepted the code. Your identity check is still processing."}, 202
    name_ok = identity_outcome == "verified"
    # Read back the tier the BANK holds the NUBAN at. It runs its own ladder with its
    # own caps and enforces them regardless of ours, so knowing the real value lets us
    # refuse an over-limit transfer with a clear message instead of a failed payout.
    # Best-effort: a failure here must never block a successful provisioning.
    try:
        sync_bank_tier(wallet)
    except Exception:                                        # noqa: BLE001
        log.warning("wema_bank_tier_sync_failed user=%s", user.id, exc_info=True)
    return {"success": True, **_account_payload(
        wallet, message=("Your Zitch account is ready" if name_ok else
                         "Your account is open, but your identity needs review. Contact support."),
        identity_review_required=not name_ok, tier=user.tier,
        bvn_verified=user.bvn_verified, nin_verified=user.nin_verified)}, 200


@api
@ratelimit("wema_wallet_upgrade_tier2", limit=5, window=60)
@require_user
def wema_wallet_upgrade_tier2(request):
    """POST /api/wallet/wema/upgrade-tier2/
       {access_token, bvn, nin, live_image, liveness_token?}

    Tier 2 sends the bank this account's number with a live face photo
    (partner-account-upgrade-tier2): account number, BVN, NIN and a live face
    photo. The customer types BVN and NIN; they are never stored raw.
    ``liveness_token`` is the proof from /tier2-face-check/ for this photo.
    """
    return upgrade_wema_identity(request.user_obj, request.data)


@api
@ratelimit("wema_tier2_face_check", limit=12, window=600)
@require_user
def wema_tier2_face_check(request):
    """POST /api/wallet/wema/tier2-face-check/ {access_token, frames: [b64], turns: [b64]}
    -> {success, frame, liveness_token, expires_in} | {success: false, code, message}

    The live face check before Tier 2. ``frames`` (1-3) are straight selfies
    from one burst, ``turns`` (1-8) are taken while the customer turns their
    head. Picks the clearest straight photo the bank can use, measures the
    head turn and returns a 15-minute proof bound to that photo, which the
    app sends with it to /upgrade-tier2/. Nothing goes to the bank and
    nothing is stored.
    """
    from . import face_check

    user = request.user_obj
    if not tier2_face_available():
        return fail(TIER2_FACE_UNAVAILABLE, status=503, code="tier2_unavailable")
    if user.face_verified and user.tier >= 2:
        return fail("Tier 2 is already complete.", status=409, code="tier2_complete")
    # No account number is needed to measure a face: sign-up takes the face check
    # while the BVN (which opens the account) is still being verified. Nothing
    # goes to the bank here; the upgrade itself still needs the account.
    frames = face_check.frame_list(request.data.get("frames"), face_check.MAX_FRONTAL_FRAMES)
    turns = face_check.frame_list(request.data.get("turns"), face_check.MAX_TURN_FRAMES)
    if frames is None or turns is None:
        return fail("Take the face check again using the camera in the app.",
                    status=400, code="face_frames_required")
    result = face_check.check_live_face(frames, turns)
    face_check.log_outcome("app", user, result)
    if result.code == "face_check_unavailable":
        return fail(result.message, status=503, code=result.code, success=False)
    if not result.ok:
        return fail(result.message, status=422, code=result.code, success=False)
    return ok(success=True, frame=result.index,
              liveness_token=face_check.issue_proof(user, result.frontal),
              expires_in=face_check.PROOF_TTL_SECONDS)


TIER2_FACE_UNAVAILABLE = ("Tier 2 face verification is temporarily unavailable. Your verified "
                          "identity is saved. Please try again later.")
#: A Tier 2 upgrade the bank accepted but has not finished (hashes only). Lets the status
#: check (app) and the WhatsApp worker finish it with a read-back, without the
#: customer sending a second photo. Losing it only means taking a new selfie.
_TIER2_PENDING_KEY = "wema_tier2_face_pending:{}"
#: The bank's documentation names no callback and no rejected state for the
#: Tier 2 upgrade: a rejection only shows as the tier never changing. So a
#: check is read back for 24 hours before it is reported as not confirmed.
_TIER2_PENDING_SECONDS = 24 * 60 * 60


def tier2_face_available() -> bool:
    """Tier 2 is one bank call (account + live face photo). No separate
    liveness vendor is involved; the bank compares the photo with the photo on
    the customer's BVN/NIN record."""
    return wema_provider.tier2_upgrade_live() or wema_provider.wema_simulation()


def _live_image(data):
    """The submitted photo as sent: ``live_image`` (current clients) or the
    older ``liveImageOfFace``/``selfie`` keys."""
    return data.get("live_image") or data.get("liveImageOfFace") or data.get("selfie") or ""


def _checked_selfie(user, data):
    """``(selfie, None)`` for an app/API photo that may go to the bank, else
    ``(None, refusal)``. The photo must suit a face match; a live face check
    proof must belong to this customer and this exact photo."""
    from . import face_check, selfie

    photo = selfie.assess(_live_image(data))
    if not photo.ok:
        return None, fail(photo.message, status=422, code=photo.code)
    token = data.get("liveness_token")
    if token:
        if not face_check.proof_matches(user, token, photo):
            return None, fail(face_check.EXPIRED, status=422, code="liveness_expired")
    elif face_check.liveness_required():
        return None, fail(face_check.UPDATE_REQUIRED, status=422, code="liveness_required")
    else:
        # App builds from before the live face check. Logged so the switch to
        # TIER2_LIVENESS_REQUIRED can be timed on real traffic.
        log.warning("tier2_upgrade_without_live_face_check user=%s", user.pk)
    return photo, None


def upgrade_wema_identity(user, data, *, checked=None):
    """Shared Tier 2 service for authenticated, rate-limited app/WhatsApp handlers.

    Tier 2 follows Wema's partner-account-upgrade-tier2 contract: the account
    number, the customer's BVN and NIN, and a live face photo, in one call.
    Zitch keeps only keyed hashes of BVN/NIN, so the customer types both here;
    each is checked against the hash already verified on the account, sent to
    the bank and then discarded. Account selection and identity ownership remain
    server-side, and the bank's read-back - not the submission - is what raises
    the tier.

    The photo is checked before the bank sees it (wallet/selfie.py) and goes
    on upright, without metadata and at a bounded size. ``checked`` is a
    selfie the caller already put through the live face check in this
    request (the WhatsApp page); app callers send its proof instead."""
    if not partnership_new_business_allowed(user):
        return fail("Bank account upgrades are temporarily unavailable.",
                    status=409, code="partnership_archived")
    if not _wema_funding_enabled():
        return fail("Bank account upgrade is not available right now")
    wallet = get_or_create_wallet(user)
    if not wallet.account_number:
        # Sign-up waits for this code and sends again once the account number is in
        # (the bank's face route can verify the BVN a moment before it is).
        return fail("Set up your partner-bank account first", status=400, code="account_not_ready")
    bvn, nin = data.get("bvn") or "", data.get("nin") or ""
    if not isinstance(bvn, str) or not isinstance(nin, str):
        return fail("Enter your 11-digit BVN and NIN", code="identity_required")
    bvn, nin = bvn.strip(), nin.strip()
    if not re.fullmatch(r"[0-9]{11}", bvn) or not re.fullmatch(r"[0-9]{11}", nin):
        return fail("Enter your 11-digit BVN and NIN", code="identity_required")
    if bvn and user.bvn_verified and not hmac.compare_digest(hash_identifier(bvn), user.bvn_hash):
        return fail("That BVN does not match the BVN already verified on this account.", status=409)
    if nin and user.nin_verified and not hmac.compare_digest(hash_identifier(nin), user.nin_hash):
        return fail("That NIN does not match the NIN already verified on this account.", status=409)
    if (user.bvn_verified and user.nin_verified and user.face_verified
            and user.tier >= 2 and (wallet.bank_tier or 0) >= 2):
        # Confirmed here and at the bank (an earlier answer was lost): never sent again.
        if data.get("at_signup") is True:
            return _signup_tier2_sent(user, "confirmed")
        return ok(**_account_payload(wallet, upgraded=True, tier=user.tier,
                                     bvn_verified=user.bvn_verified, nin_verified=user.nin_verified,
                                     face_verified=True, message="Bank identity upgrade complete"))
    photo = checked
    if photo is None:
        photo, refusal = _checked_selfie(user, data)
        if refusal:
            return refusal
    if _identity_owned_by_another_user(user, WemaProvisioningAttempt.BVN, bvn):
        return fail("This BVN is already linked to another Zitch account", status=409)
    if _identity_owned_by_another_user(user, WemaProvisioningAttempt.NIN, nin):
        return fail("This NIN is already linked to another Zitch account", status=409)

    # Tier 2 applies as soon as the bank confirms it, from sign-up too (26 Dec
    # 2026; it waited for the customer's tap before). It never releases Tier 3,
    # which waits for its own tap.
    at_signup = data.get("at_signup") is True
    cap = 2 if (at_signup and user.tier < 2) else max(user.tier_cap, 2)
    if user.tier_cap != cap:
        User.objects.filter(pk=user.pk).update(tier_cap=cap)
        user.tier_cap = cap
    late = _Tier2LateAnswer(user, wallet.account_number)
    res = wema_provider.upgrade_tier2(wallet.account_number, bvn=bvn, nin=nin,
                                     live_image=photo.bank_base64(), late=late)
    if res.get("pending"):
        try:
            _set_tier2_review(user, "pending")
            response = _tier2_pending(user, bvn, nin)
            if at_signup:
                _keep_signup_marker(user)
                return _signup_tier2_sent(user, "pending")
            return response
        finally:
            late.recorded.set()
    if not res.get("success") and _never_reached_bank(res):
        # 6 Dec 2026: an SSL error on the way to the bank was recorded as the
        # bank refusing Tier 2, so the sign-up never sent it and Tier 3 after it
        # failed with "Customer record not found". Nothing reached the bank:
        # nothing is marked, and the customer sends the same photo again.
        log.warning("wema_tier2_unreachable user=%s error_type=%s", user.pk,
                    (res.get("diagnostic") or {}).get("error_type", ""))
        if at_signup and checked is None:
            # The app cannot leave this step for later by itself. Sign-up goes on;
            # the customer finishes Tier 2 from the app afterwards.
            return JsonResponse({"success": True, "sent": False, "tier2_state": "not_sent",
                                 "tier": user.tier}, status=200)
        return fail("We couldn't reach your bank just now. Please try again in a moment.",
                    status=503, code="bank_unavailable")
    if not res.get("success"):
        # The bank's own reason was never recorded, so a refusal could not be told
        # apart from an outage. Status and message only: no identity or photo.
        log.warning("wema_tier2_refused user=%s http_status=%s category=%s message=%r",
                    user.pk, res.get("http_status") or (res.get("diagnostic") or {}).get("http_status"),
                    res.get("failure_category", ""), str(res.get("message") or "")[:200])
        _set_tier2_review(user, "rejected")
        # Only the tier step failed: Tier 1 and the account number stay as they are.
        from .notices import queue_tier2_refused
        queue_tier2_refused(user, res.get("message"))
        if at_signup:
            return _signup_tier2_sent(user, "rejected")
        return fail(res.get("message", "Your bank could not confirm your face. Retake the selfie in good light."),
                    status=502)
    ref = str((res.get("raw") or {}).get("message") or "wema_tier2")[:128]
    response = confirm_wema_tier2(user, bvn=bvn, nin=nin, ref=ref,
                                  account_number=wallet.account_number)
    if at_signup and response.status_code in (200, 202):
        user.refresh_from_db()
        if user.face_verified:
            return _signup_tier2_sent(user, "confirmed")
        # The bank took it but has not finished: the usual case. Verify Tier 2
        # shows Processing and reads the bank back, for up to 24 hours.
        _set_tier2_review(user, "pending")
        _keep_signup_marker(user)
        return _signup_tier2_sent(user, "pending")
    if at_signup and _body_code(response) == "identity_review_required":
        # The bank moved the account up but holds it in another name: a person has
        # to look. Sending the same photo again cannot help.
        from utility.alerts import alert

        alert("Bank confirmed Tier 2 but the account name does not match the customer",
              level="error", user_id=user.pk)
        _set_tier2_review(user, "pending")
        return _signup_tier2_sent(user, "pending")
    if response.status_code == 202:
        # The same from the chat's face page or the app: this request is with the
        # bank now, also when it follows one that was refused (28 Dec 2026).
        _set_tier2_review(user, "pending")
    return response


class _Tier2LateAnswer:
    """The bank's answer to a Tier 2 request that came after the customer was
    told it is being checked. Runs on the request's own thread. A restart loses
    it; the read-back (whatsapp.verification_web.check_sent_tier2) still finds
    a yes."""

    def __init__(self, user, account_number):
        from django.core.cache import cache

        self.user_pk, self.account_number = user.pk, account_number
        self.started = time.monotonic()
        self.recorded = threading.Event()       # set once "pending" is saved
        # Only the newest request may record a refusal.
        self.token = secrets.token_hex(8)
        cache.set(self._key, self.token, 3600)

    @property
    def _key(self):
        return f"wema_tier2_request:{self.user_pk}"

    def __call__(self, res):
        from django.db import close_old_connections, connections

        try:
            close_old_connections()
            self.recorded.wait(30)
            self.record(res)
        except Exception:  # noqa: BLE001 - the read-back still finds a yes
            log.warning("wema_tier2_late_answer_failed user=%s", self.user_pk, exc_info=True)
        finally:
            connections.close_all()

    def record(self, res):
        from django.core.cache import cache

        diagnostic = res.get("diagnostic") or {}
        refused = not (res.get("success") or res.get("pending") or diagnostic.get("error_type"))
        # Status and the bank's own words only: no identity or photo.
        log.info("wema_tier2_late_answer user=%s seconds=%d outcome=%s http_status=%s message=%r",
                 self.user_pk, time.monotonic() - self.started,
                 "accepted" if res.get("success") else "refused" if refused else "no_answer",
                 res.get("http_status") or diagnostic.get("http_status"),
                 str(res.get("message") or "")[:200])
        user = User.objects.get(pk=self.user_pk)
        if user.face_verified or cache.get(self._key) != self.token:
            return
        if not (res.get("success") or refused):
            return                              # still unknown: the read-back goes on
        # The bank's record decides, also after a "no": it may already be Tier 2.
        marker = cache.get(_TIER2_PENDING_KEY.format(user.pk))
        hashed = {k: v for k, v in marker.items() if k in ("bvn", "nin")} if isinstance(marker, dict) else {}
        confirm_wema_tier2(user, hashed=hashed, account_number=self.account_number)
        user.refresh_from_db()
        if user.face_verified:
            cache.delete(_TIER2_PENDING_KEY.format(user.pk))
            from whatsapp.verification_web import tier2_confirmed_late

            tier2_confirmed_late(user)
        elif refused:
            _set_tier2_review(user, "rejected")
            cache.delete(_TIER2_PENDING_KEY.format(user.pk))
            from whatsapp.verification_web import face_result_awaited

            if not face_result_awaited(user):   # that page's own message says it
                from .notices import queue_tier2_refused
                queue_tier2_refused(user, res.get("message"))


def _body_code(response) -> str:
    try:
        return str(json.loads(response.content).get("code") or "")
    except (ValueError, AttributeError):
        return ""


def _never_reached_bank(res) -> bool:
    """A provider result for a request that never got an answer from the bank:
    a connection, TLS or DNS failure, or the gateway's own 502/503 in front of
    the bank (``utility.wema._unreachable`` without ``pending``). A read timeout
    is ``pending`` and is not this; neither is any other HTTP answer, which is
    the bank's own."""
    diagnostic = res.get("diagnostic") or {}
    status = diagnostic.get("http_status") or res.get("http_status")
    return bool(not res.get("pending") and diagnostic.get("error_type")
                and status in (None, 502, 503))


def _set_tier2_review(user, state):
    """Remember where the bank's Tier 2 check stands ("pending"/"rejected"/"")
    so Verify Tier 2 can answer without sending anything again."""
    at = timezone.now() if state else None
    User.objects.filter(pk=user.pk).update(tier2_review=state, tier2_review_at=at)
    user.tier2_review, user.tier2_review_at = state, at


#: How long a sign-up Tier 2 check the bank is still processing is read back
#: (accounts.views.TIER2_REVIEW_PATIENCE): the marker keeps the NIN hash that
#: is recorded when the bank confirms, so it must live as long.
_TIER2_SIGNUP_PENDING_SECONDS = _TIER2_PENDING_SECONDS
#: A sign-up check is read back in the background (the status call), at most
#: this often per customer, so the app's status polls don't each call the bank.
_TIER2_READBACK_SECONDS = 120


def _keep_signup_marker(user):
    from django.core.cache import cache

    key = _TIER2_PENDING_KEY.format(user.pk)
    marker = cache.get(key)
    if isinstance(marker, dict):
        until = time.time() + _TIER2_SIGNUP_PENDING_SECONDS
        cache.set(key, {**marker, "signup": True, "until": until}, _TIER2_SIGNUP_PENDING_SECONDS)


def _signup_tier2_sent(user, state):
    """Sign-up's answer: the details went to the bank. The customer is
    on Tier 1 limits until the bank confirms Tier 2. The app shows nothing about
    it during sign-up."""
    return JsonResponse({"success": True, "sent": True, "tier2_state": state, "tier": user.tier},
                        status=200)


def _tier2_pending(user, bvn="", nin="", hashed=None):
    """Remember an upgrade the bank is still processing so a later read-back can
    finish it. Only keyed hashes + last 4 digits are kept, never raw IDs.

    The marker lasts 24 hours from the request. Reading the bank back never
    makes it last longer: each read used to start a new day, so a check the bank
    never answered was never reported (28 Dec 2026)."""
    from django.core.cache import cache

    key = _TIER2_PENDING_KEY.format(user.pk)
    marker = dict(hashed or {})
    for kind, raw in (("bvn", bvn), ("nin", nin)):
        if raw:
            marker[kind] = [hash_identifier(raw), raw[-4:]]
    until = time.time() + _TIER2_PENDING_SECONDS
    if not (bvn or nin):
        # Read back, not sent: what was kept stays, until the same moment.
        previous = cache.get(key)
        if isinstance(previous, dict):
            marker = {**previous, **marker}
        if marker.get("until"):
            until = marker["until"]
        elif user.tier2_review == "pending" and user.tier2_review_at:
            until = user.tier2_review_at.timestamp() + _TIER2_PENDING_SECONDS
    left = int(until - time.time())
    if left > 0:
        cache.set(key, {**(marker or {"face": True}), "until": until}, left)
    return JsonResponse({"success": False, "pending": True,
                         "message": "Your bank is still checking your face. We'll update your tier shortly."},
                        status=202)


def tier2_face_pending(user) -> bool:
    from django.core.cache import cache

    return bool(cache.get(_TIER2_PENDING_KEY.format(user.pk)))


def refresh_tier2_face(user) -> bool:
    """Finish a face-only upgrade the bank accepted earlier. Returns True once
    Tier 2 is confirmed. Never sends anything to the bank except a read."""
    from django.core.cache import cache

    if user.face_verified or not tier2_face_pending(user):
        return bool(user.face_verified)
    marker = cache.get(_TIER2_PENDING_KEY.format(user.pk))
    # Read back at most every couple of minutes per customer: over a 24-hour
    # window the app's status polls and the WhatsApp sweep would otherwise each
    # call the bank.
    if not cache.add(f"wema_tier2_readback:{user.pk}", 1, _TIER2_READBACK_SECONDS):
        return False
    hashed = {k: v for k, v in marker.items() if k in ("bvn", "nin")} if isinstance(marker, dict) else {}
    response = confirm_wema_tier2(user, hashed=hashed)
    user.refresh_from_db()
    if response.status_code != 202:
        cache.delete(_TIER2_PENDING_KEY.format(user.pk))
    return bool(user.face_verified)


def ask_tier2_again(user) -> bool:
    """The customer asks about a check that is no longer read back for them: its
    24 hours are over, or the marker was lost. One more look at the bank's record.
    Returns True once Tier 2 is confirmed."""
    from django.core.cache import cache

    if (not user.face_verified and user.tier2_review == "pending" and not tier2_face_pending(user)
            and cache.add(f"wema_tier2_readback:{user.pk}", 1, _TIER2_READBACK_SECONDS)):
        confirm_wema_tier2(user)
        user.refresh_from_db()
    return bool(user.face_verified)


def confirm_wema_tier2(user, *, bvn="", nin="", ref="wema_tier2", account_number="", hashed=None):
    """Read the bank's tier back and only then raise Tier 2 locally.

    ``account_number`` is the account the photo was submitted for; if the
    wallet moved to another account meanwhile, nothing is raised."""
    wallet = get_or_create_wallet(user)
    confirmed_account_number = account_number or wallet.account_number
    if not confirmed_account_number:
        return fail("Set up your partner-bank account first", status=400)
    # A successful submission is not proof that the bank completed its upgrade.
    # Read back the same account before raising either local or bank-side limits.
    bank_state = wema_provider.get_kyc_status(confirmed_account_number)
    from wallet.address_verification import bank_tier_number

    confirmed_tier = bank_tier_number(bank_state.get("tier"))
    if (not bank_state.get("success") or bank_state.get("mock")
            or confirmed_tier not in (2, 3)):
        return _tier2_pending(user, bvn, nin, hashed)
    if (not bank_state.get("name")
            or wema_provider.holder_name_mismatch(user.get_full_name(), bank_state["name"])):
        return fail("We could not confirm your bank account details. Please contact Zitch Support.",
                    status=409, code="identity_review_required")

    try:
        with db_transaction.atomic():
            # Another ownership flow may have completed while the bank was
            # checking the image. Recheck under lock before writing any ID.
            wallet = Wallet.objects.select_for_update().get(pk=wallet.pk)
            if wallet.account_number != confirmed_account_number:
                return fail("Your bank account changed during verification. Please contact Zitch Support.",
                            status=409, code="identity_review_required")
            user = User.objects.select_for_update().get(pk=user.pk)
            fields = ["face_verified", "tier"]
            identities = {kind: (hash_identifier(raw), raw[-4:])
                          for kind, raw in (("bvn", bvn), ("nin", nin)) if raw}
            for kind, value in (hashed or {}).items():
                if kind in ("bvn", "nin") and kind not in identities and value:
                    identities[kind] = (value[0], value[1])
            for kind, (identity_hash, last4) in identities.items():
                if (getattr(user, f"{kind}_verified") and not hmac.compare_digest(
                        getattr(user, f"{kind}_hash"), identity_hash)):
                    return fail(f"That {kind.upper()} does not match the identity already verified on this account.",
                                status=409)
                setattr(user, f"{kind}_hash", identity_hash)
                setattr(user, f"{kind}_last4", last4)
                setattr(user, f"{kind}_verified", True)
                fields += [f"{kind}_hash", f"{kind}_last4", f"{kind}_verified"]
            if not user.tier1_identity_verified:
                return fail("Verify your BVN or NIN (Tier 1) before the Tier 2 face check.",
                            status=409, code="tier1_required")
            user.face_verified = True
            # The bank confirmed it: nothing is left to review, and a hold left
            # from an earlier sign-up goes. Tier 3 keeps its own.
            user.tier2_review, user.tier2_review_at = "", None
            user.tier_cap = max(user.tier_cap, 2)
            fields += ["tier2_review", "tier2_review_at", "tier_cap"]
            user.recompute_tier()
            user.save(update_fields=fields)
            for kind, (identity_hash, last4) in identities.items():
                record_identity_proof(user, getattr(IdentityProof, kind.upper()), identity_hash,
                                      source=IdentityProof.WEMA_TIER2,
                                      provider_reference=ref, prehashed=True, last4=last4)
            wallet.bank_tier = max(wallet.bank_tier, 2)
            wallet.identity_upgrade_required = False
            wallet.save(update_fields=["bank_tier", "identity_upgrade_required", "updated"])
            db_transaction.on_commit(lambda: log.info(
                "wema_tier2_confirmed user=%s bank_tier=%s local_tier=%s",
                user.pk, confirmed_tier, user.tier))
    except IntegrityError:
        return fail("This identity is already linked to another account. Contact support.",
                    status=409)
    return ok(**_account_payload(wallet, upgraded=True, tier=user.tier,
                                 bvn_verified=user.bvn_verified,
                                 nin_verified=user.nin_verified,
                                 face_verified=user.face_verified,
                                 message="Bank identity upgrade complete"))



@api
@ratelimit("wema_wallet_verify", limit=10, window=60)
@require_user
def wema_wallet_verify_otp(request):
    """POST /api/wallet/wema/verify-otp/
       {access_token, otp, tracking_id, using_bvn?, bvn?, nin?}
    -> {success, account_number, account_name, bank_name, tier, bvn_verified, nin_verified}

    Step 2 of account setup — a thin HTTP shell over complete_wema_provisioning.
    """
    if not _wema_funding_enabled():
        return fail("Bank account creation is not available right now")
    payload, status = complete_wema_provisioning(
        request.user_obj,
        request.data.get("otp", ""),
        request.data.get("tracking_id", ""),
        echoed_identity=(request.data.get("bvn") or request.data.get("nin") or ""),
    )
    if payload.get("success"):
        return ok(**payload)
    return JsonResponse(payload, status=status)


@api
@ratelimit("wema_wallet_resend", limit=5, window=60)
@require_user
def wema_wallet_resend_otp(request):
    """POST /api/wallet/wema/resend-otp/ {access_token, tracking_id, using_bvn?}
    -> {success, message}
    """
    if not _wema_funding_enabled():
        return fail("Bank account creation is not available right now")
    user = request.user_obj
    tracking_id = request.data.get("tracking_id")
    if not isinstance(tracking_id, str) or not tracking_id.strip():
        return fail("Missing tracking reference")
    tracking_id = tracking_id.strip()
    with db_transaction.atomic():
        attempt = WemaProvisioningAttempt.objects.select_for_update().filter(
            user=user, tracking_id=tracking_id, status=WemaProvisioningAttempt.PENDING,
        ).first()
        if attempt is not None and attempt.otp_verified_at is not None:
            return fail("Your bank accepted the code. Your account is still being created.",
                        status=202, success=False, pending=True, otp_required=False,
                        account_setup_state="processing")
        if attempt is None or attempt.expired:
            return fail("This verification request has expired. Start account setup again.")
        using_bvn = attempt.identity_type == WemaProvisioningAttempt.BVN
        res = wema_provider.resend_wallet_otp(user.phone or "", tracking_id, bvn=using_bvn)
    if not res.get("success"):
        return fail(res.get("message", "Couldn't resend the OTP"), status=502)
    # A resend cannot move the code to a different handset — it goes back to the
    # same registered line. Say so, so the customer stops retrying a rail that
    # cannot reach them and takes the face route instead.
    return ok(success=True, **_otp_delivery(res, using_bvn=using_bvn),
              message=_otp_prompt(using_bvn))


@api
@require_user
def transaction_history(request):
    """POST /api/user-transaction-history/ {access_token}
    -> {status, all_site_transactions: [{service, amount, transaction_status, date}]}
    """
    from wallet.deposit_sync import refresh_deposits_briefly

    user = request.user_obj
    # The app requests this alongside /api/wallet_balance/; both wait on one
    # statement read, so a new deposit appears in the list and the balance together.
    refresh_deposits_briefly(user)
    txns = list(customer_visible_transactions(user.transactions.all())[:100])
    reviews = _transaction_reviews(txns)
    return ok(
        status=True,
        all_site_transactions=[_txn_row(t, reviews.get(t.pk)) for t in txns],
    )


def _transaction_reviews(txns) -> dict[int, str]:
    """Bulk-resolve every durable review rail for customer transaction rows."""
    from .review_state import transaction_review_map

    return {pk: kind for pk, (kind, _reason) in
            transaction_review_map(txns).items()}


_REVIEW_UNSET = object()


def _txn_row(t, review_kind=_REVIEW_UNSET) -> dict:
    """One transaction, in the shape the app's history list already expects.

    Extracted so the single-transaction lookup below cannot drift from the list:
    two hand-written copies of the same row is how a detail screen ends up
    disagreeing with the list it was opened from.
    """
    meta = t.meta if isinstance(t.meta, dict) else {}
    if review_kind is _REVIEW_UNSET:
        review_kind = _transaction_reviews([t]).get(t.pk, "")
    else:
        review_kind = review_kind or ""
    under_review = bool(review_kind)
    return {
        "service": t.service,
        "amount": str(t.amount),
        # A terminal-looking row with unresolved bank evidence is not a terminal
        # customer outcome. Expose it as Pending until finance resolves the hold;
        # otherwise FAILED invites a retry and SUCCESS creates a false receipt.
        "transaction_status": (Transaction.PENDING if under_review
                               else t.transaction_status),
        "under_review": under_review,
        "review_kind": review_kind,
        "status_message": ("We are confirming the provider's final outcome. Do not retry."
                           if under_review else ""),
        # Lagos time, as every customer reads it. The stored time is UTC, so a raw
        # strftime put every row an hour early (a 9:37 pm transfer read 8:37 pm).
        "date": timezone.localtime(t.created).strftime("%Y-%m-%d %H:%M"),
        "reference": t.reference,
        "direction": t.direction,
        # The customer's own note. `note` is what a bank transfer stores
        # (execute_payout) and `narration` what a bill or top-up stores
        # (run_provider_purchase) — two keys for one idea, named differently long
        # before there was a field to fill either, and wallet.alerts._narration_line
        # already reads both the same way.
        "narration": str(meta.get("note") or meta.get("narration") or "")[:120],
        # Who a bank transfer went to, for the receipt (Live UI review): the
        # name, account and bank the customer confirmed, and the fee shown.
        # Blank for anything that is not a transfer to a bank account.
        "recipient_name": str(meta.get("recipient_name") or "")[:120],
        "recipient_account": str(meta.get("account") or "")[:20],
        "recipient_bank": str(meta.get("bank") or "")[:80],
        "fee": str(meta.get("transfer_fee") or ""),
    }


@api
@ratelimit("transaction_status", limit=120, window=60)
@require_user
def transaction_status(request):
    """POST /api/transaction/status/ {access_token, reference}
    -> {success, transaction: {...}}

    One transaction, read live. The detail screen was built entirely from the
    route params handed to it when the row was tapped, so a PENDING transfer
    displayed there stayed "Pending" forever — the reconciler settles the row
    minutes later, but nothing on that screen ever asked again. Customers
    reasonably read a permanently-pending transfer as lost money, which is the
    single worst thing a payments screen can imply.

    Scoped to the caller's OWN transactions: `user.transactions` is the filter,
    so a reference belonging to somebody else is a 404 here rather than a lookup
    oracle for other people's payment references.
    """
    user = request.user_obj
    reference = str(request.data.get("reference") or "").strip()
    if not reference:
        return fail("Missing transaction reference")
    txn = customer_visible_transactions(
        user.transactions.filter(reference=reference)).first()
    if txn is None:
        return fail("Transaction not found", status=404)
    row = _txn_row(txn)
    # Recover purchased value after an app restart or a late provider settlement.
    # Keep it out of bulk history, and never expose a token while the payment is
    # pending, refunded or under review. The lookup above is owner-scoped.
    if (row["transaction_status"] == Transaction.SUCCESS
            and not row["under_review"] and txn.direction == Transaction.OUT
            and txn.service.casefold().startswith("electricity")):
        meta = txn.meta if isinstance(txn.meta, dict) else {}

        def receipt_text(key, maximum=160):
            value = meta.get(key)
            if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
                return ""
            return str(value).strip()[:maximum]

        row.update(
            meter=receipt_text("meter", 40),
            meter_type=receipt_text("meter_type", 20),
            customer_name=receipt_text("customer_name") or receipt_text("customer"),
            customer_address=receipt_text("customer_address", 320) or receipt_text("address", 320),
            electricity_units=receipt_text("electricity_units", 40) or receipt_text("units", 40),
        )
        from .electricity import is_postpaid, prepaid_token

        if not is_postpaid(row["meter_type"]):
            # A provider reference is not proof of a recharge token. Only the
            # explicitly parsed and persisted token can be typed into a meter.
            row["token"] = prepaid_token(meta)
    # Only an explicit reveal on the owner's settled exam purchase may
    # retrieve the codes. Normal polling and history lists never carry them.
    if (request.data.get("include_exam_pins") is True
            and row["transaction_status"] == Transaction.SUCCESS
            and not row["under_review"] and txn.direction == Transaction.OUT
            and txn.service.casefold().startswith("exam pin ")):
        from exams.receipts import purchased_pins

        row["pins"] = purchased_pins(txn.meta)
    response = ok(success=True, transaction=row)
    response["Cache-Control"] = "no-store"
    return response


# ----------------------- WALLET FUNDING (Wema) -----------------------
def _fund_initialize_reference(user_id: int, key: str) -> str:
    """Return one opaque merchant reference per user + funding request key."""
    digest = hashlib.sha256(f"wallet-fund|{user_id}|{key}".encode()).hexdigest().upper()
    return f"ZPAY{digest[:40]}"


@db_transaction.atomic
def _fund_initialize_replay(intent: FundingIntent):
    """Replay a persisted checkout initialization without calling the rail."""
    # Re-read under a row lock so a concurrent settlement either completes before
    # this decision (and leaves its immutable ledger proof), or observes the review
    # hold written below.  A stale in-memory PAID flag must never become a receipt.
    intent = FundingIntent.objects.select_for_update().get(pk=intent.pk)
    meta = intent.meta if isinstance(intent.meta, dict) else {}
    state = str(meta.get("initialize_state") or "").lower()
    reference = intent.reference
    review = meta.get("funding_review")
    if isinstance(review, dict) and review.get("active") is True:
        # A later provider/callback conflict is newer evidence than the
        # terminal-looking flags. Preserve any existing credit, but do not tell
        # the customer the disputed outcome is settled.
        return ok(
            pending=True, code="funding_review", reference=reference,
            duplicate=True,
            message="This funding request is under review. Your wallet outcome has not been confirmed yet.",
        )
    if intent.credited or intent.status == FundingIntent.PAID:
        credit_exists = Transaction.objects.filter(
            reference=reference,
            user_id=intent.user_id,
            direction=Transaction.IN,
            transaction_status=Transaction.SUCCESS,
            currency="NGN",
            amount=intent.amount,
        ).exists()
        if credit_exists:
            return ok(
                success=True,
                funded=True,
                reference=reference,
                message="Wallet funding already confirmed",
                duplicate=True,
            )
        hold_funding_review(
            reference,
            reason="credited_without_ledger",
            observed_amount=intent.amount,
            observed_currency="NGN",
            evidence={"source": "fund_initialize_replay"},
        )
        return ok(
            pending=True,
            code="funding_review",
            reference=reference,
            duplicate=True,
            message=(
                "This funding request requires review. Your wallet outcome has "
                "not been confirmed. Do not retry this payment."
            ),
        )
    if intent.status == FundingIntent.FAILED or state == "failed":
        return fail(
            str(meta.get("initialize_message") or
                "This funding request already failed. Start a new request."),
            status=409,
            code="duplicate",
            duplicate=True,
            reference=reference,
        )
    if state == "started":
        return ok(
            success=True,
            reference=reference,
            authorization_url=str(meta.get("authorization_url") or ""),
            mock=bool(meta.get("mock", False)),
            duplicate=True,
        )
    # ``starting`` covers the window while the first provider request is in
    # flight; ``pending`` is an explicitly unknown provider outcome. In either
    # state another POST could create a second charge, so wait for confirmation.
    return ok(
        pending=True,
        reference=reference,
        duplicate=True,
        message=str(
            meta.get("initialize_message")
            or "This funding request is still processing. Its final status will be updated after confirmation."
        ),
    )


@db_transaction.atomic
def _claim_fund_initialize(user, amount, provider: str, key):
    """Create or lock the single checkout attempt represented by ``key``."""
    reference = _fund_initialize_reference(user.id, str(key))
    fingerprint = str(getattr(key, "fingerprint", "") or "")
    intent, created = FundingIntent.objects.select_for_update().get_or_create(
        reference=reference,
        defaults={
            "user": user,
            "amount": amount,
            "meta": {
                "provider": provider,
                "idempotency_key": str(key),
                "idempotency_fingerprint": fingerprint,
                # Commit the claim before the provider call. A retry arriving
                # during that call must not create a second checkout/charge.
                "initialize_state": "starting",
            },
        },
    )
    if intent.user_id != user.id:
        return intent, False, "conflict"
    meta = intent.meta if isinstance(intent.meta, dict) else {}
    stored = str(meta.get("idempotency_fingerprint") or "")
    if stored and fingerprint and not hmac.compare_digest(stored, fingerprint):
        return intent, False, "conflict"
    # Explicit fields protect legacy/incomplete rows whose fingerprint is absent.
    if intent.amount != amount or str(meta.get("provider") or "") != provider:
        return intent, False, "conflict"
    return intent, created, ""


@db_transaction.atomic
def _record_fund_initialize_result(intent_id: int, result: dict, state: str) -> FundingIntent:
    """Merge a provider result without clobbering a fast settlement callback."""
    intent = FundingIntent.objects.select_for_update().get(pk=intent_id)
    meta = dict(intent.meta or {})
    meta["initialize_state"] = state
    meta["provider_reference"] = str(result.get("reference") or intent.reference)
    if result.get("authorization_url") is not None:
        meta["authorization_url"] = str(result.get("authorization_url") or "")
    if result.get("message"):
        meta["initialize_message"] = str(result["message"])[:500]
    if result.get("mock"):
        meta["mock"] = True
    intent.meta = meta
    update_fields = ["meta", "updated"]
    if state == "failed" and not intent.credited and intent.status != FundingIntent.PAID:
        intent.status = FundingIntent.FAILED
        update_fields.append("status")
    intent.save(update_fields=update_fields)
    return intent


@api
@ratelimit("fund_initialize", limit=20, window=60)
@require_user
def fund_initialize(request):
    """POST /api/fund/initialize/ {access_token, amount, idempotency_key}
    -> {success, reference, authorization_url}

    The app opens authorization_url in a browser. The wallet is credited only
    after the payment rail confirms payment (verify endpoint and/or webhook).
    Retrying one idempotency key replays its persisted initialization; it never
    sends a second provider POST.
    """
    user = request.user_obj
    amount = parse_amount(request.data.get("amount"))
    if amount is None:
        return fail("Enter a valid amount")
    if amount < 100:
        return fail("Minimum funding amount is ₦100")

    # Stamp the rail that started this charge so verify uses the same one even if
    # PAYMENT_PROVIDER is flipped before the user returns from checkout.
    provider = payment_provider()
    raw_key = request.data.get("idempotency_key")
    if raw_key is None:
        raw_key = request.headers.get("Idempotency-Key", "")
    if not isinstance(raw_key, str):
        return fail("Invalid idempotency key")
    if not raw_key.strip():
        # A time-bucket fallback is unsafe for provider initialization: a retry
        # delayed beyond the bucket could create a second checkout or charge.
        return fail(
            "An idempotency key is required for wallet funding",
            code="idempotency_key_required",
        )
    key = spend_key(raw_key, user, "wallet-fund", provider, amount)
    intent, created, claim_error = _claim_fund_initialize(
        user, amount, provider, key,
    )
    if claim_error:
        return fail(
            "That retry key belongs to a different funding request. Start a new request.",
            status=409,
            code="idempotency_conflict",
            duplicate=True,
        )
    if not created:
        return _fund_initialize_replay(intent)

    reference = intent.reference
    email = user.email or f"{user.phone}@zitch.app"
    name = (user.get_full_name() or user.phone or "").strip()
    try:
        result = funding_initialize(email, amount, reference, name=name)
    except Exception as exc:  # noqa: BLE001 - POST outcome is financially ambiguous
        log.exception("fund_initialize_outcome_unknown ref=%s", reference)
        result = {
            "success": False,
            "pending": True,
            "reference": reference,
            "message": "Funding request is processing; its outcome is not yet confirmed.",
            "error_type": type(exc).__name__,
        }
    if not isinstance(result, dict):
        log.error("fund_initialize_invalid_result ref=%s type=%s",
                  reference, type(result).__name__)
        result = {
            "success": False,
            "pending": True,
            "reference": reference,
            "message": "Funding request is processing; its outcome is not yet confirmed.",
        }
    if result.get("pending"):
        _record_fund_initialize_result(intent.id, result, "pending")
        return ok(
            pending=True,
            reference=reference,
            message=(result.get("message") or
                     "Funding request is processing; its outcome is not yet confirmed."),
        )
    if not result.get("success"):
        _record_fund_initialize_result(intent.id, result, "failed")
        return fail(result.get("message", "Could not start payment"), status=422,
                    code="funding_initialize_failed", reference=reference)
    _record_fund_initialize_result(intent.id, result, "started")
    return ok(
        success=True,
        # Always expose our merchant reference: it owns the FundingIntent and is
        # therefore the stable reference that /fund/verify can safely settle.
        reference=reference,
        authorization_url=result.get("authorization_url", ""),
        mock=result.get("mock", False),
    )


@api
@ratelimit("fund_verify", limit=30, window=60)
@require_user
def fund_verify(request):
    """POST /api/fund/verify/ {access_token, reference}
    -> {success, wallet} — confirms with the rail and credits once.
    """
    raw_reference = request.data.get("reference")
    if not isinstance(raw_reference, str):
        return fail("Reference is required")
    reference = raw_reference.strip()
    if not reference:
        return fail("Reference is required")

    # Require an intent owned by this caller before touching the provider.  Calling
    # verify for an unbound reference can expose provider state and, historically,
    # was followed by a false "Wallet funded" response even though settlement was
    # a no-op.
    intent = FundingIntent.objects.filter(
        reference=reference, user=request.user_obj,
    ).first()
    if intent is None:
        return fail("Reference not found", status=404)

    def credited_transaction():
        return Transaction.objects.filter(
            reference=intent.reference,
            user=intent.user,
            direction=Transaction.IN,
            transaction_status=Transaction.SUCCESS,
            amount=intent.amount,
        ).first()

    meta = intent.meta if isinstance(intent.meta, dict) else {}
    review = meta.get("funding_review")
    if isinstance(review, dict) and review.get("active") is True:
        return ok(
            pending=True, code="funding_review", reference=reference,
            message="This funding request is under review. Your wallet outcome has not been confirmed yet.",
        )

    # An idempotent replay succeeds only when both state and the immutable ledger
    # prove the credit exists.  A corrupt PAID/credited flag without its ledger row
    # is held for review rather than shown to the customer as money they do not have.
    if intent.credited:
        prior = credited_transaction()
        if prior is not None:
            wallet = get_or_create_wallet(request.user_obj)
            return ok(
                success=True, funded=True, duplicate=True, reference=reference,
                wallet=str(wallet.balance), message="Wallet funding already confirmed",
            )
        hold_funding_review(
            reference, reason="credited_without_ledger",
            observed_currency="NGN", evidence={"source": "wallet_verify"},
        )
        return ok(
            pending=True, code="funding_review", reference=reference,
            message="Funding confirmation requires review before it can be shown in your wallet.",
        )

    provider = meta.get("provider", "")
    # Some hosted rails return their own verification reference. Keep exposing
    # our merchant reference to the client (it owns the FundingIntent), but use
    # the stored provider reference when asking that rail to verify.
    provider_reference = str(meta.get("provider_reference") or reference)
    try:
        result = funding_verify(provider_reference, provider=provider)
    except Exception as exc:  # noqa: BLE001 - verification outcome is ambiguous
        log.exception("fund_verify_outcome_unknown ref=%s", reference)
        hold_funding_review(
            reference, reason="verify_outcome_unknown", observed_currency="NGN",
            evidence={"source": "wallet_verify",
                      "provider_reference": provider_reference},
        )
        return ok(
            pending=True, code="funding_review", reference=reference,
            message="Payment verification is still pending. Your wallet has not been credited yet.",
        )
    if not isinstance(result, dict):
        hold_funding_review(
            reference, reason="invalid_verify_response", observed_currency="NGN",
            evidence={"source": "wallet_verify",
                      "provider_reference": provider_reference},
        )
        return ok(
            pending=True, code="funding_review", reference=reference,
            message="Payment verification requires review. Your wallet has not been credited yet.",
        )
    if not result.get("success"):
        if result.get("pending"):
            return ok(
                pending=True, reference=reference,
                message=result.get("message", "Payment verification is still pending."),
            )
        return fail(result.get("message", "Payment not successful"), status=402)

    try:
        verified_amount = Decimal(str(result.get("amount_naira")))
        if not verified_amount.is_finite() or verified_amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, TypeError, ValueError):
        hold_funding_review(
            reference, reason="invalid_verified_amount",
            observed_amount=result.get("amount_naira"),
            observed_currency=result.get("currency"),
            evidence={"source": "wallet_verify",
                      "provider_reference": provider_reference},
        )
        return ok(
            pending=True, code="funding_review", reference=reference,
            message="Payment amount requires review. Your wallet has not been credited yet.",
        )
    currency = str(result.get("currency") or "").strip().upper()
    if verified_amount != intent.amount or currency != "NGN":
        reason = "amount_mismatch" if verified_amount != intent.amount else "currency_mismatch"
        hold_funding_review(
            reference, reason=reason, observed_amount=verified_amount,
            observed_currency=currency,
            evidence={"source": "wallet_verify",
                      "provider_reference": provider_reference},
        )
        return ok(
            pending=True, code="funding_review", reference=reference,
            message="Payment details require review. Your wallet has not been credited yet.",
        )

    settled = settle_funding(
        reference, verified_amount=verified_amount, verified_currency=currency,
        evidence={"source": "wallet_verify",
                  "provider_reference": provider_reference},
    )
    if settled is None:
        # A concurrent callback may have won the row lock.  Re-read both intent and
        # ledger before calling that a successful replay; every other no-op remains
        # visibly pending for review.
        intent.refresh_from_db()
        prior = credited_transaction() if intent.credited else None
        if prior is None:
            hold_funding_review(
                reference, reason="settlement_noop",
                observed_amount=verified_amount, observed_currency=currency,
                evidence={"source": "wallet_verify",
                          "provider_reference": provider_reference},
            )
            return ok(
                pending=True, code="funding_review", reference=reference,
                message="Funding requires review. Your wallet has not been credited yet.",
            )
    wallet = get_or_create_wallet(request.user_obj)
    return ok(
        success=True, funded=True, duplicate=settled is None, reference=reference,
        wallet=str(wallet.balance), message="Wallet funded",
    )


def apply_simulated_deposit(user, amount):
    """Credit bounded fake money to one already-authenticated test user.

    Shared by the token-protected HTTP endpoint and the WhatsApp simulation
    command. Authentication stays with the caller; this helper guarantees that
    the real-money rail is off and that the amount remains inside the test cap.
    """
    if not wema_provider.wema_simulation():
        raise ValueError("Simulation is disabled")
    amount = parse_amount(amount)
    if amount is None or amount < 100:
        raise ValueError("Enter a valid amount (min ₦100)")
    if amount > 1_000_000:
        raise ValueError("Simulated deposit is capped at ₦1,000,000 per call")

    # WEMA-CR- prefix + unique suffix => routed and idempotent exactly like a real
    # reconciled deposit (see apply_wema_credit / settle_reserved_funding).
    reference = f"WEMA-CR-SIM-{secrets.token_hex(6).upper()}"
    settle_reserved_funding(reference, amount, user)
    wallet = get_or_create_wallet(user)
    log.warning("simulate_deposit_used phone=%s amount=%s ref=%s — simulation is enabled; "
                "disable WEMA_SIMULATION before go-live",
                mask_pii(user.phone or ""), amount, reference)
    return wallet, reference


@api
@ratelimit("simulate_deposit", limit=30, window=60)
def simulate_deposit(request):
    """POST /api/dev/simulate-deposit/ {token, phone, amount} -> {success, wallet}

    TEST-ONLY. Credits a mock inbound deposit — via the SAME path a real Wema NUBAN
    deposit takes — so the app can be walked fund -> transfer -> airtime end to end
    without real money or an approved SMS sender. Locked down three ways, ALL of
    which must hold:

      1. WEMA_SIMULATION must be on. A live-money deploy runs with simulation OFF,
         so this endpoint 404s there — it can NEVER fabricate real money.
      2. SIMULATE_DEPOSIT_TOKEN must be set and match (constant-time compare).
      3. The amount is bounded and the phone must belong to an existing user.

    Every use is logged loudly; `wema_preflight` HARD-FAILS while the token is set.
    Remove SIMULATE_DEPOSIT_TOKEN before go-live.
    """
    # Gate 1 — simulation only. 404 (not 403) so a live deploy gives no hint the
    # mechanism exists.
    if not wema_provider.wema_simulation():
        return fail("Not found", status=404)
    # Gate 2 — shared-secret token; fail closed when unset.
    configured = settings.SIMULATE_DEPOSIT_TOKEN
    supplied = (request.data.get("token") or "").strip()
    if not configured or not hmac.compare_digest(supplied, configured):
        return fail("Forbidden", status=403)
    # Gate 3 — target + bounded amount.
    phone = (request.data.get("phone") or "").strip()
    amount = parse_amount(request.data.get("amount"))
    if not phone:
        return fail("phone is required")
    if amount is None or amount < 100:
        return fail("Enter a valid amount (min ₦100)")
    if amount > 1_000_000:
        return fail("Simulated deposit is capped at ₦1,000,000 per call")
    user = User.objects.filter(phone=phone).first()
    if user is None:
        return fail("No user with that phone", status=404)

    wallet, reference = apply_simulated_deposit(user, amount)
    return ok(success=True, wallet=str(wallet.balance), reference=reference,
              message="Simulated deposit credited")


@api
@ratelimit("wema_statement", limit=20, window=60)
@require_user
def wema_statement(request):
    """POST /api/wallet/statement/ {access_token, from?, to?}
    -> {success, account_number, from_date, to_date, transactions}

    The user's Wema NUBAN bank statement (ALAT transhistoryV2) for a date range
    (defaults to the last 30 days). Distinct from the Zitch ledger history — this is
    the raw bank-account movement."""
    import re
    from datetime import date, datetime, timedelta

    from django.utils import timezone

    user = request.user_obj
    funding = customer_funding_account(user)
    if not funding.get("can_fund") and funding.get("account_setup_state") in {
            "legacy_funding_review", "partnership_unavailable"}:
        return fail("Use your Zitch transaction history or request a wallet statement.",
                    status=409, code="wallet_statement_required",
                    statement_endpoint="/api/wallet/statement/request/")
    wallet = get_or_create_wallet(user)
    if not wallet.account_number:
        return fail("Set up your Zitch account to view your statement", status=404)

    def _date(v, default):
        # A number or list here made .strip() raise, and 2026-99-99 passed the
        # pattern and went to the bank as a date.
        v = v.strip() if isinstance(v, str) else ""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            return default
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            return default
        return v

    # The customer's calendar day, not UTC's: between midnight and 1 am in Lagos
    # the UTC date is still yesterday, and the rows after midnight would be cut
    # off as later than `to` below.
    today = timezone.localdate()
    date_to = _date(request.data.get("to"), today.strftime("%Y-%m-%d"))
    date_from = _date(request.data.get("from"), (today - timedelta(days=30)).strftime("%Y-%m-%d"))
    res = wema_provider.get_transactions(wallet.account_number, date_from, date_to)
    if not res.get("success"):
        return fail(res.get("message", "Couldn't fetch your statement right now"), status=502)
    # The bank is asked a week past `to` so that a deposit it dates on its next
    # business day is not missed. Rows that happened after `to` are not part of
    # the statement the customer asked for.
    try:
        last_day = date.fromisoformat(date_to)
    except ValueError:
        last_day = None
    rows = []
    for tx in res.get("transactions", []) or []:
        day = wema_provider.transaction_day(tx)
        if last_day is not None and day is not None and day > last_day:
            continue
        n = wema_provider.normalize_transaction(tx)
        rows.append({
            "reference": n["reference"],
            "amount": str(n["amount_naira"]) if n["amount_naira"] is not None else "",
            "is_credit": n["is_credit"], "status": n["status"],
            "narration": n["narration"], "sender": n["sender"],
            "date": tx.get("transactionDate") or tx.get("date") or "",
        })
    return ok(success=True, account_number=wallet.account_number,
              from_date=date_from, to_date=date_to, transactions=rows)


# The most transactions one statement holds, and the most a PDF does: each PDF
# page is an image, so 300 rows is already an 8 MB attachment.
STATEMENT_MAX_ROWS = 1000
STATEMENT_PDF_MAX_ROWS = 300


@api
@ratelimit("statement_request", limit=6, window=3600)
@require_user
def statement_request(request):
    """POST /api/wallet/statement/request/
    {access_token, from, to, file_type: pdf|excel, include_address?, email?}
    -> {success, message}

    Renders the customer's own Zitch ledger for a date range and EMAILS it as a
    file. Emailed rather than returned inline on purpose: a statement is the one
    export people forward to a landlord, an embassy or an accountant, and a
    mailbox is where it needs to end up anyway. It also keeps a potentially large
    render off the response path.

    The address is included only when the customer asked for it — it is on the
    document for visa and loan applications that require it, and printing a home
    address on every statement someone forwards is a privacy leak, not a feature.
    """
    import re
    from datetime import datetime, timedelta

    from django.utils import timezone

    from utility.providers import send_email

    from .statement import build_statement_xlsx

    user = request.user_obj
    wallet = get_or_create_wallet(user)

    file_type = str(request.data.get("file_type") or "pdf").lower()
    if file_type not in ("pdf", "excel"):
        return fail("Choose either a PDF or an Excel file", status=400)

    def _day(value, default):
        # Missing dates retain the documented default. An explicit invalid date
        # must never silently select another period or escape as a server error.
        value = str(value if value is not None else "").strip() or default
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("Invalid statement date format")
        return value, datetime.strptime(value, "%Y-%m-%d")

    today = timezone.localdate()
    try:
        date_to, end_day = _day(request.data.get("to"), today.strftime("%Y-%m-%d"))
        date_from, start_day = _day(request.data.get("from"), (today - timedelta(days=30)).strftime("%Y-%m-%d"))
        start = timezone.make_aware(start_day)
        # Add the inclusive end day inside the guard too: 9999-12-31 cannot
        # represent the following midnight and otherwise raises OverflowError.
        end = timezone.make_aware(end_day + timedelta(days=1))
    except (ValueError, OverflowError):
        return fail("Enter valid start and end dates in YYYY-MM-DD format", status=400)
    if date_from > date_to:
        return fail("The end date can't come before the start date", status=400)

    # The customer may send the statement somewhere other than their sign-in
    # address (an accountant, a landlord's agent), so an explicit `email` wins —
    # but it is only ever a destination, never a change to the account.
    email = str(request.data.get("email") or user.email or "").strip()
    if len(email) > 254 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$", email):
        return fail("Add a valid email address to send the statement to", status=400)

    # Inclusive of the end DAY, not the end instant: "to 14 Aug" that silently
    # dropped everything after midnight on the 14th would look like missing money.
    txns = list(customer_visible_transactions(
        user.transactions.filter(created__gte=start, created__lt=end)
    ).order_by("-created")[:STATEMENT_MAX_ROWS + 1])
    # One row past the limit is fetched so a longer period is refused. It was
    # cut at 1,000 without a word, and a statement that leaves transactions out
    # while saying nothing is worse than no statement.
    if len(txns) > STATEMENT_MAX_ROWS:
        return fail(
            f"That period has more than {STATEMENT_MAX_ROWS:,} transactions. "
            "Choose a shorter date range and request it in parts.", status=400)
    if file_type == "pdf" and len(txns) > STATEMENT_PDF_MAX_ROWS:
        return fail(
            f"That period has more than {STATEMENT_PDF_MAX_ROWS} transactions, which is "
            "too many for a PDF. Choose Excel, or a shorter date range.", status=400)
    reviews = _transaction_reviews(txns)

    from .models import Transaction

    def state(t) -> str:
        if t.pk in reviews:
            return "under_review"
        if t.transaction_status == Transaction.SUCCESS:
            return "success"
        if t.transaction_status == Transaction.FAILED:
            return "failed"
        return "pending"

    rows = []
    for t in txns:
        credit = t.direction == Transaction.IN
        rows.append({
            "date": timezone.localtime(t.created).strftime("%d %b %Y, %I:%M %p"),
            "label": (t.service or "").strip() or ("Credit" if credit else "Debit"),
            "amount": f"₦{t.amount:,.2f}",
            "signed_amount": f"{'' if credit else '-'}{t.amount}",
            "direction": "in" if credit else "out",
            "sign": "＋" if credit else "－",
            "status": state(t),
            "reference": t.reference or "",
        })

    period = f"{date_from} to {date_to}"
    if file_type == "excel":
        data = build_statement_xlsx(rows)
        filename = f"Zitch-Statement-{date_from}_{date_to}.xlsx"
    else:
        from whatsapp.receipt import render_statement_pdf

        address = ""
        if str(request.data.get("include_address") or "").lower() in ("1", "true", "yes"):
            address = " ".join(x for x in (
                getattr(user, "address", "") or "", getattr(user, "city", "") or "",
                getattr(user, "state", "") or "") if x).strip()
        data = render_statement_pdf(
            rows,
            balance=f"₦{wallet.balance:,.2f}",
            generated=timezone.localtime().strftime("%d %b %Y, %I:%M %p"),
            heading=f"{len(rows)} transaction{'s' if len(rows) != 1 else ''}",
            holder=(user.get_full_name() or "").strip() or user.email,
            account=wallet.account_number or "",
            period=period,
            address=address,
        )
        filename = f"Zitch-Statement-{date_from}_{date_to}.pdf"

    sent = send_email(
        email,
        f"Your Zitch account statement ({period})",
        f"Your Zitch account statement for {period} is attached.\n\n"
        f"{len(rows)} transaction{'s' if len(rows) != 1 else ''}. "
        "If you didn't request this, please contact support@zitch.ng immediately.",
        attachments=[{"filename": filename, "content": data}],
    )
    if not sent.get("success"):
        return fail("We couldn't email your statement just now. Please try again.", status=502)
    return ok(success=True, message=f"Statement sent to {email}",
              from_date=date_from, to_date=date_to, count=len(rows))


# --------------------------- ZITCH-TO-ZITCH TRANSFER ---------------------------
def _find_recipient(identifier: str):
    """Resolve a Zitch recipient by phone (or @tag/email)."""
    from accounts.models import User
    from django.db.models import Q

    # A JSON number or list is not a phone or a tag; .strip() on it raised.
    if not isinstance(identifier, str):
        return None
    identifier = identifier.strip().lstrip("@")
    if not identifier:
        return None
    # An unverified email is whatever its holder typed at sign-up: resolving it let
    # anyone register someone else's address and receive transfers meant for them.
    from common.phones import normalize_nigerian_mobile

    phones = {identifier, normalize_nigerian_mobile(identifier) or identifier}
    return User.objects.filter(
        Q(phone__in=phones) | Q(username=identifier)
        | Q(email__iexact=identifier, email_verified=True)
    ).first()


@api
@ratelimit("resolve_recipient", limit=20, window=60)
@require_user
def resolve_recipient(request):
    """POST /api/transfer/resolve/ {access_token, identifier}
    -> {success, name, phone, recipient_key} — name confirmation before sending.

    Rate-limited: without a throttle this is an unauthenticated-cost enumeration
    oracle that confirms whether any phone/@tag/email maps to a Zitch user and
    discloses the holder's name.
    """
    recipient = _find_recipient(request.data.get("identifier", ""))
    if recipient is None:
        return fail("No Zitch user found with that detail", status=404)
    if recipient.id == request.user_obj.id:
        return fail("You can't send money to yourself", status=400)
    # The recipient's phone goes back only to a caller who already typed it. A
    # lookup by email or @tag used to return the full number, so any signed-in
    # customer could turn a list of email addresses into names and phone numbers.
    from common.phones import normalize_nigerian_mobile

    typed = str(request.data.get("identifier") or "").strip().lstrip("@")
    own_phone = recipient.phone or ""
    typed_the_phone = bool(own_phone) and own_phone in (
        typed, normalize_nigerian_mobile(typed) or typed)
    shown_phone = own_phone if typed_the_phone else (
        f"•••••••{own_phone[-4:]}" if len(own_phone) >= 4 else "")
    name = (recipient.get_full_name() or shown_phone or "Zitch user").strip()
    # The client uses this opaque, immutable identity only to bind a durable
    # idempotency attempt to the resolved recipient. Phone/email/username are
    # mutable aliases and two aliases for the same customer must not mint two
    # transfer keys after an ambiguous response. The UUID is persisted on the
    # user, so it also survives SECRET_KEY rotation and regional migration.
    from accounts.views import spend_account_namespace
    recipient_key = f"user_{spend_account_namespace(recipient).replace('-', '')}"
    return ok(
        success=True,
        name=name,
        phone=shown_phone,
        recipient_key=recipient_key,
    )


@api
@require_user
@ratelimit("transfer_send", limit=12, window=60)
def transfer_send(request):
    """POST /api/transfer/send/ {access_token, identifier, amount, transaction_pin, note?}
    -> {success, wallet, reference}
    """
    sender = request.user_obj
    data = request.data
    amount = parse_amount(data.get("amount"))
    if amount is None:
        return fail("Enter a valid amount")
    if amount < MIN_TRANSFER:
        return fail(f"Minimum transfer is ₦{MIN_TRANSFER:,.0f}")

    raw_key = data.get("idempotency_key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        return fail(
            "A stable idempotency key is required for Zitch transfers",
            status=400,
            code="idempotency_key_required",
        )

    recipient = None
    opaque_recipient = str(data.get("recipient_key") or "").strip()
    if opaque_recipient:
        match = re.fullmatch(r"user_([0-9a-fA-F]{32})", opaque_recipient)
        if match is None:
            return fail(
                "Invalid recipient key. Resolve the recipient again before sending.",
                status=400,
                code="invalid_recipient_key",
            )
        from accounts.models import User

        recipient = User.objects.filter(
            spend_namespace=match.group(1),
        ).first()
    if recipient is None and not opaque_recipient:
        recipient = _find_recipient(data.get("identifier", ""))
    if recipient is None:
        return fail("No Zitch user found with that detail", status=404)
    if recipient.id == sender.id:
        return fail("You can't send money to yourself", status=400)

    key = spend_key(raw_key, sender, "p2p", recipient.id, amount)
    replay = idempotent_replay(existing_for_key(sender, key))
    if replay:
        return replay

    # For a NEW transfer, the alias shown to the customer must still resolve to
    # the opaque account they confirmed. A retry already returned above, so a
    # later username/email change cannot hide its durable result.
    if opaque_recipient:
        alias_recipient = _find_recipient(data.get("identifier", ""))
        if alias_recipient is None or alias_recipient.id != recipient.id:
            return fail(
                "The recipient detail changed. Resolve the recipient again before sending.",
                status=409,
                code="recipient_changed",
            )

    pin_err = verify_transaction_pin(sender, data.get("transaction_pin"))
    if pin_err:
        return pin_err
    limit_err = check_send_limits(sender, amount)
    if limit_err:
        return limit_err

    # Daily transfer cap (after replay so a retried transfer replays cleanly).
    daily_err = check_daily_limit(sender, amount, "transfer")
    if daily_err:
        return daily_err

    from transfers.services import PayoutError

    try:
        debit_txn, _ = transfer(sender, recipient, amount, note=data.get("note", ""),
                                idempotency_key=key, channel="app")
    except DuplicateTransaction:
        return idempotent_replay(existing_for_key(sender, key)) or fail("Duplicate request", status=409)
    except InsufficientFunds:
        return fail("Insufficient wallet balance", status=402)
    except LimitExceeded as exc:
        return fail(str(exc), status=403, code="limit_exceeded")
    except PayoutError as exc:
        if exc.kind == "duplicate":
            return idempotent_replay(existing_for_key(sender, key)) or fail(
                "This transfer was already submitted. Check your transaction history.",
                status=409, code="duplicate", duplicate=True,
            )
        if exc.kind == "insufficient":
            return fail("Insufficient wallet balance", status=402)
        if exc.kind == "limit_exceeded":
            return fail(exc.message, status=403, code="limit_exceeded")
        prior = existing_for_key(sender, key)
        if exc.kind == "state_conflict":
            return ok(pending=True, under_review=True,
                      reference=prior.reference if prior else "",
                      message="Your transfer is under review. Do not send it again; we will update its final status.")
        return fail(
            (customer_safe_failure({"message": exc.message}, service="Transfer")
             if exc.kind == "provider" else exc.message),
            status=422, code=f"transfer_{exc.kind}",
            reference=prior.reference if prior else "",
            **({"refunded": True} if exc.kind == "provider" else {"not_charged": True}),
        )

    debit_txn.refresh_from_db(fields=["transaction_status", "meta"])
    wallet = get_or_create_wallet(sender)
    quarantine = (debit_txn.meta or {}).get("wema_reversal_quarantine") or {}
    under_review = isinstance(quarantine, dict) and quarantine.get("active") is True
    if debit_txn.transaction_status == Transaction.PENDING or under_review:
        return ok(pending=True, under_review=under_review, wallet=str(wallet.balance),
                  reference=debit_txn.reference,
                  narration=(debit_txn.meta or {}).get("narration", ""),
                  message=("Your transfer is under review. Do not send it again."
                           if under_review else
                           "Your transfer is processing. We will update its final status after the bank confirms it."))
    if debit_txn.transaction_status == Transaction.FAILED:
        # Refused by the bank before we answered (and refunded): not "Money sent".
        meta = debit_txn.meta or {}
        return fail(
            customer_safe_failure(
                {"message": meta.get("message") or meta.get("failure") or ""},
                service="Transfer", fallback="the bank did not complete it"),
            status=422, code="transfer_provider", reference=debit_txn.reference,
            wallet=str(wallet.balance), refunded=True)
    return ok(success=True, wallet=str(wallet.balance), reference=debit_txn.reference,
              narration=(debit_txn.meta or {}).get("narration", ""), message="Money sent")
