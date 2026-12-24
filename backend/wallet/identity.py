"""Finish a bank-accepted OTP after its account arrives, without replaying it."""
import hmac
import logging
from typing import NamedTuple

from django.db import IntegrityError, transaction

from accounts.models import IdentityProof, User, record_identity_proof
from utility import wema

from .models import Wallet, WemaProvisioningAttempt

log = logging.getLogger("wallet")


def accepted_identity_pending(user):
    """Whether a consumed OTP awaits the final account/name check."""
    kinds = [kind for kind in ("bvn", "nin") if not getattr(user, f"{kind}_verified")]
    if not Wallet.objects.filter(user=user).exclude(account_number="").exists():
        # Independent historical verification does not complete Partnership issuance.
        # A consumed bank OTP must never be offered for entry/resend again.
        kinds = ["bvn", "nin"]
    return WemaProvisioningAttempt.objects.filter(
        user=user, status=WemaProvisioningAttempt.PENDING,
        identity_type__in=kinds, otp_verified_at__isnull=False).exists()


def _identity_conflict(user, attempt) -> bool:
    """Whether this BVN or NIN is not the customer's to add: another one is saved
    on their account, or this one is on somebody else's."""
    kind = attempt.identity_type
    stored_hash = getattr(user, f"{kind}_hash") or ""
    return ((bool(stored_hash) and not hmac.compare_digest(stored_hash, attempt.identity_hash))
            or (getattr(user, f"{kind}_verified") and not stored_hash)
            or User.objects.exclude(pk=user.pk).filter(
                **{f"{kind}_hash": attempt.identity_hash}).exists())


def finish_accepted_identity(attempt, *, holder_name=None):
    """Return verified/pending/review/conflict/ignored from durable bank evidence.

    Require saved OTP acceptance and the bank's holder-name match. Account
    existence alone cannot verify identity. Network reads precede row locks;
    recheck the account and attempt under the lock before saving proof.
    """
    attempt.refresh_from_db()
    if attempt.status == WemaProvisioningAttempt.VERIFIED:
        return "verified"
    if (attempt.status != WemaProvisioningAttempt.PENDING
            or attempt.otp_verified_at is None
            or not (attempt.created <= attempt.otp_verified_at < attempt.expires_at)):
        return "ignored"
    wallet = Wallet.objects.filter(user_id=attempt.user_id).first()
    if not wallet or not wallet.account_number:
        return "pending"
    if not wema.wema_live() and wema._mock_blocked():
        return "pending"
    account_number = wallet.account_number
    if wema.wema_live():
        if holder_name is None:
            status = wema.get_kyc_status(account_number)
            if not status.get("success") or status.get("mock"):
                return "pending"
            holder_name = str(status.get("name") or "")
        # Callback nubanName and our substituted wallet name are not evidence.
        if not holder_name:
            return "pending"

    with transaction.atomic():
        # Match the wallet/user lock order used by money debits.
        current_wallet = Wallet.objects.select_for_update().get(user_id=attempt.user_id)
        user = User.objects.select_for_update().get(pk=attempt.user_id)
        locked = WemaProvisioningAttempt.objects.select_for_update().get(pk=attempt.pk)
        if locked.status == WemaProvisioningAttempt.VERIFIED:
            return "verified"
        if (locked.status != WemaProvisioningAttempt.PENDING
                or locked.otp_verified_at is None
                or not (locked.created <= locked.otp_verified_at < locked.expires_at)):
            return "ignored"
        if current_wallet.account_number != account_number:
            return "pending"
        if wema.wema_live() and wema.holder_name_mismatch(user.get_full_name(), holder_name):
            locked.status = WemaProvisioningAttempt.FAILED
            locked.save(update_fields=["status", "updated"])
            log.warning("wema_accepted_identity_name_mismatch user=%s attempt=%s", user.pk, locked.pk)
            return "review"
        kind = locked.identity_type
        flag, hash_field, last4_field = f"{kind}_verified", f"{kind}_hash", f"{kind}_last4"
        if _identity_conflict(user, locked):
            locked.status = WemaProvisioningAttempt.FAILED
            locked.save(update_fields=["status", "updated"])
            return "conflict"
        try:
            with transaction.atomic():
                setattr(user, hash_field, locked.identity_hash)
                setattr(user, last4_field, locked.identity_last4)
                setattr(user, flag, True)
                user.recompute_tier()
                user.save(update_fields=[hash_field, last4_field, flag, "tier"])
                proof = record_identity_proof(user, kind, locked.identity_hash,
                                              source=IdentityProof.WEMA_WALLET_OTP,
                                              provider_reference=locked.tracking_id, prehashed=True)
                proof.identity_last4 = locked.identity_last4
                proof.save(update_fields=["identity_last4"])
                locked.status = WemaProvisioningAttempt.VERIFIED
                locked.save(update_fields=["status", "updated"])
        except IntegrityError:
            locked.status = WemaProvisioningAttempt.FAILED
            locked.save(update_fields=["status", "updated"])
            return "conflict"
    log.info("wema_accepted_identity_completed user=%s attempt=%s kind=%s", user.pk, locked.pk, kind)
    return "verified"


def finish_pending_identities(user):
    """Complete only attempts whose bank OTP acceptance was recorded."""
    outcomes = []
    for attempt in WemaProvisioningAttempt.objects.filter(
            user=user, status=WemaProvisioningAttempt.PENDING,
            otp_verified_at__isnull=False).order_by("-created")[:2]:
        outcomes.append(finish_accepted_identity(attempt))
    return outcomes


# --- "Is this you?": the name on the BVN is not the name typed at sign-up ------ #
class NameCheck(NamedTuple):
    """``outcome`` is one of:

    "none"        - no name question stands between this customer and Tier 1
    "ask"         - ``name`` is the bank's name, and the customer has to say it is theirs
    "verified"    - the names agree now, or the customer confirmed; the identity is verified
    "unavailable" - the bank did not answer; nothing was decided
    """

    outcome: str
    name: str = ""
    kind: str = ""


def name_check_attempt(user):
    """The accepted SMS-code attempt that only a name difference stopped, or None.

    Reads the database alone, so a message can mention it without a bank call.
    """
    if user.bvn_verified or user.nin_verified or not wema.wema_live():
        return None
    if not Wallet.objects.filter(user=user).exclude(account_number="").exists():
        return None
    attempt = (WemaProvisioningAttempt.objects.filter(
        user=user, status=WemaProvisioningAttempt.FAILED, otp_verified_at__isnull=False)
        .order_by("-created").first())
    if (attempt is None or not (attempt.created <= attempt.otp_verified_at < attempt.expires_at)
            or _identity_conflict(user, attempt)):
        return None
    return attempt


def check_bank_name(user, *, confirmed: str = "") -> NameCheck:
    """Ask the bank whose account this is, and finish the identity if that settles it.

    ``confirmed`` is the name the customer was shown and said is theirs. It
    counts only while the bank still gives that same name. What proves the BVN
    is theirs is the code the bank sent to the phone on it and accepted; the
    account is in the BVN's name already, and Zitch takes that name too.
    """
    attempt = name_check_attempt(user)
    if attempt is None:
        return NameCheck("none")
    kind = attempt.identity_type
    account_number = Wallet.objects.get(user=user).account_number
    status = wema.get_kyc_status(account_number)
    name = (" ".join(str(status.get("name") or "").replace(",", " ").split())
            if status.get("success") and not status.get("mock") else "")
    if not name:
        return NameCheck("unavailable", kind=kind)
    if wema.holder_name_mismatch(name, name):
        # One word is not a name anyone can be matched on, now or later.
        return NameCheck("none")
    differs = wema.holder_name_mismatch(user.get_full_name(), name)
    if differs and confirmed.casefold() != name.casefold():
        return NameCheck("ask", name, kind)
    if _finish_name_check(attempt, account_number, name) == "verified":
        return NameCheck("verified", name, kind)
    return NameCheck("none")


def _finish_name_check(attempt, account_number: str, name: str) -> str:
    """Use the bank's name when the saved one differs, then verify as usual.

    All or nothing: if the identity cannot be verified, the name stays as typed.
    """
    from whatsapp.ops import record_audit

    with transaction.atomic():
        # The same wallet, user, attempt order finish_accepted_identity locks in.
        wallet = Wallet.objects.select_for_update().get(user_id=attempt.user_id)
        user = User.objects.select_for_update().get(pk=attempt.user_id)
        if user.bvn_verified or user.nin_verified:
            return "verified"      # a second tap, or another check, finished first
        if wallet.account_number != account_number:
            return "pending"
        typed = user.get_full_name()
        if wema.holder_name_mismatch(typed, name):
            user.first_name, user.last_name = _split_name(name, typed_first=user.first_name,
                                                          typed_last=user.last_name)
            user.save(update_fields=["first_name", "last_name"])
            record_audit("kyc.bank_name_confirmed", actor=user, actor_type="user",
                         target=f"user:{user.pk}", before={"name": typed},
                         after={"name": user.get_full_name(), "identity": attempt.identity_type,
                                "attempt": attempt.pk})
        if wema.holder_name_mismatch(wallet.account_name, name):
            # A callback that carried no name left the typed one on the account.
            wallet.account_name = name
            wallet.save(update_fields=["account_name", "updated"])
        WemaProvisioningAttempt.objects.filter(
            pk=attempt.pk, status=WemaProvisioningAttempt.FAILED).update(
                status=WemaProvisioningAttempt.PENDING)
        outcome = finish_accepted_identity(attempt, holder_name=name)
        if outcome != "verified":
            transaction.set_rollback(True)
    return outcome


def _split_name(name: str, *, typed_first: str, typed_last: str) -> tuple[str, str]:
    """The bank's one line as (first name, the rest).

    The bank writes some names surname first. What the customer typed shows
    which; with nothing to go on, the order it wrote is kept.
    """
    words = name.title().split()
    if (words[0].casefold() in typed_last.casefold().split()
            or words[-1].casefold() in typed_first.casefold().split()):
        words = [*words[1:], words[0]]
    return words[0][:150], " ".join(words[1:])[:150]
