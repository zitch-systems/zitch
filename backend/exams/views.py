"""Exam PIN purchase: WAEC / NECO / JAMB / NABTEB.

Same money pattern as the utility flows: verify PIN -> debit wallet (pending) ->
call the aggregator -> settle the ledger (refund on failure).
"""
from common.http import (
    api, check_confirmed_price, check_daily_limit, check_send_limits, fail, idempotent_replay, ok,
    provider_purchase_response, require_user, spend_key, verify_transaction_pin,
)
from common.phones import normalize_nigerian_mobile
from common.ratelimit import ratelimit
from utility import vtpass
from utility.providers import vas_routable, vtu_purchase, vtu_verify_customer
from wallet.services import DuplicateTransaction, InsufficientFunds, LimitExceeded, existing_for_key, run_provider_purchase

from .models import ExamProduct
from .receipts import purchased_pins

EXAM_UNAVAILABLE = "Exam PINs are not available right now. Your wallet has not been debited."


@api
def list_exams(request):
    """POST /api/exams/list/ -> {exams: [{code, name, description, price}]}"""
    # Only what the active rail can sell: on the bank rail an exam PIN has no
    # route, and listing it led to a charge and a refund for every attempt. The
    # app shows "No exam products are available right now" for an empty list.
    exams = [e for e in ExamProduct.objects.filter(active=True) if exam_routable(e)]
    return ok(exams=[
        {"code": e.code, "name": e.name, "description": e.description, "price": str(e.price),
         "needs_profile_id": _is_jamb(e), "max_quantity": _max_quantity(e)}
        for e in exams
    ])


def _service(product):
    return product.service_id or f"{product.code}-pin"


def exam_routable(product):
    """Whether the active rail can sell this exam product at all. Ask before any
    money moves. On the bank rail an exam PIN has no route; on VTpass only the
    products in vtpass.EXAMS can be bought (NECO and NABTEB cannot), and
    vas_routable counts every VTpass product as routable."""
    service = _service(product)
    if vtpass.selected():
        return vtpass.supported(service)
    return vas_routable(service, {})


def _is_jamb(product):
    return vtpass.exam_service(_service(product)) == "jamb" or product.code.lower().startswith("jamb")


def _max_quantity(product):
    # On VTpass, JAMB and WAEC registration PINs are bought one per candidate.
    if not vtpass.selected():
        return 10
    return 1 if _is_jamb(product) or vtpass.exam_service(_service(product)) == "waec-registration" else 10


def _profile_id(value):
    value = "".join(str(value or "").split())
    return value if len(value) == 10 and value.isdigit() else ""


@api
@ratelimit("verify_exam", limit=20, window=300)
@require_user
def verify_exam(request):
    """POST /api/exams/verify/ {access_token, exam, profile_id} -> {customer_name}

    JAMB PINs are issued against a candidate's Profile ID; confirm it first.
    """
    product = ExamProduct.objects.filter(code=str(request.data.get("exam", "")), active=True).first()
    if product is None:
        return fail("Exam product not found", status=404)
    if not _is_jamb(product):
        return fail("This exam does not need a Profile ID")
    profile = _profile_id(request.data.get("profile_id"))
    if not profile:
        return fail("Enter the candidate's 10-digit JAMB Profile ID")
    res = vtu_verify_customer(_service(product), profile)
    if not res.get("success"):
        return fail(res.get("message") or "Could not verify this JAMB Profile ID")
    return ok(success=True, customer_name=res.get("customer_name", ""), name=res.get("customer_name", ""))


@api
@require_user
def buy_exam(request):
    """POST /api/exams/buy/ {access_token, exam, quantity, phone, transaction_pin}
    -> {success, message, pins, reference}
    """
    user, data = request.user_obj, request.data
    product = ExamProduct.objects.filter(code=str(data.get("exam", ""))).first()
    if product is None:
        return fail("Exam product not found", status=404)

    # A quantity the server quietly rewrites is still charged: "50" bought ten
    # and "abc" bought one. Refuse anything that is not a whole number 1 to 10.
    quantity = data.get("quantity", 1)
    if isinstance(quantity, str) and quantity.strip().isdigit():
        quantity = int(quantity.strip())
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 10:
        return fail("Choose a quantity from 1 to 10", code="quantity_not_allowed")
    if quantity > _max_quantity(product):
        return fail(f"{product.name} PINs are bought one per candidate", code="quantity_not_allowed")
    phone = data.get("phone") or ""
    if phone:
        phone = normalize_nigerian_mobile(phone)
        if not phone:
            return fail("Enter a valid Nigerian phone number", code="invalid_phone")
    profile = ""
    if _is_jamb(product):
        profile = _profile_id(data.get("profile_id"))
        if not profile:
            return fail("Enter the candidate's 10-digit JAMB Profile ID", code="profile_id_required")
    amount = product.price * quantity

    raw_key = data.get("idempotency_key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        return fail("A stable idempotency key is required for exam purchases",
                    status=400, code="idempotency_key_required")
    key = spend_key(raw_key, user, "exam", product.code, phone, quantity, *([profile] if profile else []))
    replay = idempotent_replay(existing_for_key(user, key))
    if replay:
        return replay
    if not product.active:
        return fail("Exam product not found", status=404)
    if not exam_routable(product):
        return fail(EXAM_UNAVAILABLE, status=503, code="product_unavailable",
                    product_available=False, unavailable_message=EXAM_UNAVAILABLE)
    price_error = check_confirmed_price(data, amount)
    if price_error is not None:
        return price_error

    pin_err = verify_transaction_pin(user, data.get("transaction_pin"))
    if pin_err:
        return pin_err

    # Buying exam PINs spends wallet cash, so enforce the same KYC tier / large-
    # transfer face ceiling as the other money-out flows.
    limit_err = check_send_limits(user, amount)
    if limit_err:
        return limit_err

    # Daily aggregate cap (shared "non-transfer spend" bucket) — after the replay
    # check. The "Exam" label prefix is what _daily_spent matches on.
    daily_err = check_daily_limit(user, amount, "bill")
    if daily_err:
        return daily_err

    # Check the JAMB Profile ID before any money moves: VTpass refuses an
    # unknown one only after the purchase is under way.
    if profile and vtpass.selected():
        check = vtu_verify_customer(_service(product), profile)
        if not check.get("success"):
            return fail(check.get("message") or "Could not verify this JAMB Profile ID",
                        code="profile_id_invalid")

    try:
        status, txn, result = run_provider_purchase(
            user, amount, f"Exam PIN · {product.name} x{quantity}",
            {"exam": product.code, "exam_service": _service(product), "phone": phone, "quantity": quantity,
             **({"profile_id": profile} if profile else {})},
            lambda ref: vtu_purchase(_service(product),
                                     {"billersCode": profile or phone, "quantity": quantity, "phone": phone,
                                      "profile_id": profile}, reference=ref),
            idempotency_key=key,
        )
    except DuplicateTransaction:
        return idempotent_replay(existing_for_key(user, key)) or fail("Duplicate request", status=409)
    except InsufficientFunds:
        return fail("Insufficient wallet balance", status=402)
    except LimitExceeded as exc:
        return fail(str(exc), status=403, code="limit_exceeded")
    pins = purchased_pins(result) if status == "success" else []
    if status == "success" and not pins:
        # Settled by the callback while this call was waiting: the PINs are on
        # the row, not in this call's result.
        txn.refresh_from_db(fields=["meta"])
        meta = txn.meta or {}
        pins = purchased_pins(meta)
    return provider_purchase_response(status, txn, result, success_message="Exam PIN purchased", pins=pins)
