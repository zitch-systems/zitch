"""Betting wallet funding — fund a betting account from the Zitch wallet.

Same money pattern as the utility flows: verify PIN -> debit wallet (pending) ->
call the aggregator -> settle the ledger (refund on failure).
"""
from common.http import (
    api, check_confirmed_price, check_daily_limit, check_send_limits, fail, idempotent_replay, ok, parse_amount,
    provider_purchase_response, require_user, spend_key, verify_transaction_pin,
)
from common.ratelimit import ratelimit
from utility import vtpass
from utility.providers import bill_charge, vas_routable, vtu_purchase, vtu_verify_customer
from wallet.services import DuplicateTransaction, InsufficientFunds, LimitExceeded, existing_for_key, run_provider_purchase

from .models import BettingPlatform

#: VTpass does not sell betting top-ups, so on that rail funding is refused
#: before the wallet is debited rather than debited and refunded every time.
BETTING_UNAVAILABLE = "Betting funding is not available right now. Your wallet has not been debited."


def _betting_unavailable():
    return fail(BETTING_UNAVAILABLE, status=503, code="product_unavailable",
                product_available=False, unavailable_message=BETTING_UNAVAILABLE)


def _service(platform):
    """The bank's id for this platform: always "<name>-betting".

    seed_plans stores the bare code ("bet9ja") in service_id, and the bank
    router recognises only the "-betting" form, so a bare id never routed and
    every funding attempt was charged and then refunded."""
    sid = (platform.service_id or platform.code).strip()
    return sid if sid.endswith("-betting") else f"{sid}-betting"


@api
def list_platforms(request):
    """List platforms and their current bank fees.

    Empty on the VTpass rail, which cannot fund betting accounts."""
    if vtpass.selected():
        return ok(platforms=[])
    # Only platforms the bank can fund: one without a biller mapping used to be
    # listed, charged, and then refunded on every attempt.
    platforms = [p for p in BettingPlatform.objects.filter(active=True)
                 if vas_routable(_service(p), {"amount": "100"})]
    return ok(platforms=[
        {"code": p.code, "name": p.name, "color": p.color,
         "bank_fee": str(bill_charge(_service(p), {"amount": "100"}))}
        for p in platforms
    ])


@api
@ratelimit("verify_betting", limit=20, window=300)
@require_user
def verify_betting(request):
    """POST /api/betting/verify/ {access_token, platform, user_id} -> {success, account_name}

    Shows the name on the betting account once the ID is typed, so the customer
    can see the money is going to the right account before paying. When the
    platform cannot be checked through our partner bank, the answer says so and
    the app simply shows no name; funding is unaffected.
    """
    platform = BettingPlatform.objects.filter(code=str(request.data.get("platform", "")), active=True).first()
    if platform is None:
        return fail("Betting platform not found", status=404)
    user_id = (request.data.get("user_id") or "").strip() if isinstance(request.data.get("user_id"), str) else ""
    if len(user_id) < 4 or len(user_id) > 40:
        return fail("Enter a valid betting user ID")
    res = vtu_verify_customer(_service(platform), user_id)
    if res.get("success"):
        name = str(res.get("customer_name") or "").strip()
        return ok(success=True, account_name=name, name=name)
    return fail(res.get("message", "Could not check this betting ID"), status=400)


@api
@require_user
def fund_betting(request):
    """POST /api/betting/fund/ {access_token, platform, user_id, amount, transaction_pin}
    -> {success, message, reference}
    """
    user, data = request.user_obj, request.data
    platform = BettingPlatform.objects.filter(code=str(data.get("platform", ""))).first()
    if platform is None:
        return fail("Betting platform not found", status=404)

    raw_user_id = data.get("user_id")
    user_id = raw_user_id.strip() if isinstance(raw_user_id, str) else ""
    if not 4 <= len(user_id) <= 40:
        return fail("Enter a valid betting user ID")

    amount = parse_amount(data.get("amount"))
    if amount is None:
        return fail("Enter a valid amount")
    if amount < 100:
        return fail("Minimum funding is ₦100")

    raw_key = data.get("idempotency_key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        return fail("A stable idempotency key is required for betting funding",
                    status=400, code="idempotency_key_required")
    key = spend_key(raw_key, user, "betting", platform.code, user_id, amount)
    replay = idempotent_replay(existing_for_key(user, key))
    if replay:
        return replay
    if vtpass.selected():
        return _betting_unavailable()
    if not platform.active:
        return fail("Betting platform not found", status=404)

    service_id = _service(platform)
    bill = {"billersCode": user_id, "amount": str(amount)}
    if not vas_routable(service_id, bill):
        # Same answer as the VTpass rail: the app already knows this code.
        return _betting_unavailable()
    charge = bill_charge(service_id, bill)
    total = amount + charge
    if charge > 0 and "expected_total" not in data:
        return fail("Update Zitch to review the bank fee before funding.", status=409,
                    code="price_changed", current_price=str(total))
    price_error = check_confirmed_price(data, total, field="expected_total")
    if price_error is not None:
        return price_error

    pin_err = verify_transaction_pin(user, data.get("transaction_pin"))
    if pin_err:
        return pin_err

    # Funding an external betting account moves spendable cash out of the wallet,
    # so it must respect the same KYC tier ceiling + large-transfer face check the
    # transfer/bill flows enforce — otherwise it's a tier/AML bypass by category.
    limit_err = check_send_limits(user, total)
    if limit_err:
        return limit_err

    # Daily aggregate cap (shared "non-transfer spend" bucket) — after the replay
    # check so a deduped retry isn't re-counted. The "Betting" label prefix is what
    # _daily_spent matches on.
    daily_err = check_daily_limit(user, total, "bill")
    if daily_err:
        return daily_err

    try:
        status, txn, result = run_provider_purchase(
            user, total, f"Betting funding · {platform.name}",
            {"platform": platform.code, "user_id": user_id, "bill_amount": str(amount),
             "bank_fee": str(charge)},
            lambda ref: vtu_purchase(service_id, bill, reference=ref),
            idempotency_key=key,
        )
    except DuplicateTransaction:
        return idempotent_replay(existing_for_key(user, key)) or fail("Duplicate request", status=409)
    except InsufficientFunds:
        return fail("Insufficient wallet balance", status=402)
    except LimitExceeded as exc:
        return fail(str(exc), status=403, code="limit_exceeded")
    return provider_purchase_response(status, txn, result, success_message="Betting wallet funded")
