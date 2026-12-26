"""What each customer submitted for KYC, as the operator console shows it."""
from django.utils import timezone


def kyc_steps(users) -> dict:
    """``{user_id: {"steps": [...], "note": ""}}``: what each customer submitted
    for KYC and where it stands with the bank. Words and dates only: a BVN, NIN
    or address never leaves here. Two queries however many customers are listed."""
    from accounts.views import TIER2_REVIEW_PATIENCE, _tier3_review_expired
    from wallet.models import WemaFaceSession, WemaProvisioningAttempt
    from wallet.wema_callbacks import TIER3_BANK_OK

    now = timezone.now()
    tried: dict = {}
    for model in (WemaProvisioningAttempt, WemaFaceSession):
        for user_id, kind, status, created in model.objects.filter(
                user_id__in=[u.id for u in users]).values_list(
                "user_id", "identity_type", "status", "created"):
            key = (user_id, kind)
            if key not in tried or created > tried[key][1]:
                tried[key] = (status, created)

    def step(name, state, label, at=None):
        return {"step": name, "state": state, "label": label, "at": int(at.timestamp() * 1000) if at else None}

    def tier2(u, name, verified, kind=""):
        if verified:
            return step(name, "verified", "Verified")
        at = u.tier2_review_at
        if u.tier2_review == "rejected":
            return step(name, "rejected", "Rejected by Wema", at)
        if u.tier2_review == "pending":
            if at and now - at > TIER2_REVIEW_PATIENCE:
                return step(name, "no_answer", "Submitted, no answer from Wema", at)
            return step(name, "waiting", "Submitted, waiting for Wema", at)
        if kind == "nin" and u.face_verified:
            return step(name, "filled", "Not recorded, face check passed")
        return started(u, name, kind)

    def started(u, name, kind):
        status, at = tried.get((u.id, kind), ("", None))
        if status == WemaProvisioningAttempt.FAILED:
            return step(name, "rejected", "Not accepted", at)
        if status:
            return step(name, "waiting", "Submitted, not finished", at)
        return step(name, "none", "Not submitted")

    def address(u):
        at = u.tier3_review_at
        if u.address_verified:
            return step("Address", "verified", "Verified")
        if u.tier3_review == "rejected":
            return step("Address", "rejected", "Rejected by Wema", at)
        if u.tier3_review == TIER3_BANK_OK:
            return step("Address", "waiting", "Accepted by Wema, waiting for Tier 3", at)
        if u.address_verification_pending or u.tier3_review == "pending":
            if _tier3_review_expired(u):
                return step("Address", "no_answer", "Submitted, no answer from Wema", at)
            return step("Address", "waiting", "Submitted, waiting for Wema",
                        at or u.address_verification_requested_at)
        if u.address:
            return step("Address", "filled", "Filled, not sent to Wema yet")
        return step("Address", "none", "Not submitted")

    out = {}
    for u in users:
        face = tier2(u, "Face check", u.face_verified)
        steps = [step("BVN", "verified", "Verified") if u.bvn_verified else started(u, "BVN", "bvn"),
                 tier2(u, "NIN", u.nin_verified, "nin"), face, address(u)]
        note = ""
        if u.tier < 2:
            note = {"verified": "Tier 2 ready, customer has not tapped Upgrade",
                    "waiting": "Tier 2 waiting for Wema",
                    "no_answer": "Tier 2 sent, no answer from Wema",
                    "rejected": "Tier 2 rejected by Wema"}.get(face["state"], "")
        out[u.id] = {"steps": steps, "note": note}
    return out
