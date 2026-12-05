"""Browser checkout for the separately deployed VTpass sandbox."""
import os
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from secrets import compare_digest, token_hex
from zoneinfo import ZoneInfo

from django.db import DatabaseError, transaction
from django.http import Http404, HttpResponse
from django.urls import path
from django.utils import timezone

from accounts.models import AccessToken, User
from common.http import (
    api, check_confirmed_price, check_daily_limit, check_send_limits, fail, idempotent_replay, ok,
    provider_purchase_response, require_user, spend_key, verify_transaction_pin,
)
from common.phones import normalize_nigerian_mobile
from common.ratelimit import ratelimit
from utility import vtpass, wema
from utility.providers import vas_requery
from wallet.models import Transaction, Wallet
from wallet.services import (
    DuplicateTransaction, InsufficientFunds, LimitExceeded, credit, existing_for_key,
    run_provider_purchase, settle_or_refund,
)
from zitch_api.urls import urlpatterns as app_urls


SANDBOX_WALLET_TARGET = Decimal("100000.00")
STALE_SANDBOX_EXAM_AGE = timedelta(minutes=5)


def sandbox_guard():
    if not (os.environ.get("ZITCH_SANDBOX_ACCESS_CODE")
            and vtpass.mode() == "sandbox" and vtpass.ready() and wema.wema_simulation()):
        raise Http404()


def page(request):
    sandbox_guard()
    content = Path(__file__).with_name("hosted_sandbox.html").read_text()
    return HttpResponse(content, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


def refresh_sandbox_wallet(user):
    """Release abandoned hosted exam holds and restore reusable test funds.

    This is reachable only behind ``sandbox_guard`` on the separately hosted
    simulation deployment.  A provider status request can itself hang in the
    sandbox, so an old exam request that never returned a provider transaction
    must not prevent the shared synthetic wallet from being used again.
    """
    cutoff = timezone.now() - STALE_SANDBOX_EXAM_AGE
    # A concurrent status/reconciliation request may already own one of these
    # rows while it waits on the provider.  Opening the test wallet must not
    # queue behind that external call; leave the busy row for the next refresh.
    stale = list(Transaction.objects.select_for_update(skip_locked=True).filter(
        user=user,
        transaction_status=Transaction.PENDING,
        created__lt=cutoff,
        meta__vas_rail="vtpass",
        meta__sandbox_exam__isnull=False,
    ))
    # Do not let a provider reconciliation holding the shared test wallet make
    # the login endpoint hang.  The caller treats a busy wallet as a best-effort
    # refill miss and can try again on the next session.
    wallet = Wallet.objects.select_for_update(nowait=True).get(user=user)
    for txn in stale:
        meta = dict(txn.meta or {})
        meta.pop("reconcile", None)
        meta.update({
            "failure": "The sandbox provider did not record this exam purchase. Test funds were returned.",
            "failure_status": "SANDBOX_REQUEST_EXPIRED",
        })
        txn.meta = meta
        txn.transaction_status = Transaction.FAILED
        txn.save(update_fields=["transaction_status", "meta"])
        wallet.balance += txn.amount

    if stale:
        wallet.save(update_fields=["balance", "updated"])
    if wallet.balance < SANDBOX_WALLET_TARGET:
        credit(user, SANDBOX_WALLET_TARGET - wallet.balance,
               "Sandbox test wallet refill", meta={"sandbox_refill": True})


@ratelimit("hosted_electricity_probe", limit=20, window=600)
@api
def test_electricity_provider(request):
    """Run an isolated VTpass sandbox electricity probe without Zitch ledger locks."""
    sandbox_guard()
    data = request.data
    supplied = str(data.get("code") or "")
    if not compare_digest(supplied.encode(), os.environ["ZITCH_SANDBOX_ACCESS_CODE"].encode()):
        return fail("Incorrect sandbox access code", status=401)
    from utility.views import DISCO_NAMES

    disco = str(data.get("disco") or "")
    if disco not in DISCO_NAMES:
        return fail("Select a valid electricity provider")
    service = f"{DISCO_NAMES[disco].lower()}-electric"
    meter = str(data.get("meter") or "1111111111111").strip()
    try:
        amount = Decimal(str(data.get("amount") or "2000"))
    except InvalidOperation:
        return fail("Enter a valid amount")
    if not amount.is_finite() or amount < Decimal("1000"):
        return fail("Minimum amount is ₦1,000")
    verified = vtpass.verify(service, meter, "prepaid")
    if not verified.get("success"):
        return ok(provider=DISCO_NAMES[disco], verified=False,
                  provider_success=False, message=verified.get("message", "Verification failed"))
    request_id = timezone.now().astimezone(ZoneInfo("Africa/Lagos")).strftime("%Y%m%d%H%M") + token_hex(12)
    response = vtpass._request("POST", "pay", json={
        "request_id": request_id, "serviceID": vtpass.provider_id(service),
        "billersCode": meter, "variation_code": "prepaid", "amount": str(amount),
        "phone": "08011111111",
    })
    outcome = vtpass._outcome(response, request_id, prepaid=True)
    content = response.get("content")
    content = content if isinstance(content, dict) else {}
    provider_txn = content.get("transactions")
    provider_txn = provider_txn if isinstance(provider_txn, dict) else {}
    return ok(provider=DISCO_NAMES[disco], verified=True, request_id=request_id,
              provider_code=str(response.get("code") or ""),
              provider_status=str(provider_txn.get("status") or ""),
              provider_success=bool(outcome.get("success")), pending=bool(outcome.get("pending")),
              message=outcome.get("message", ""), token=outcome.get("token", ""))


@ratelimit("hosted_sandbox_session", limit=8, window=300)
@api
@transaction.atomic
def start_session(request):
    sandbox_guard()
    supplied = str(request.data.get("code") or "")
    if not compare_digest(supplied.encode(), os.environ["ZITCH_SANDBOX_ACCESS_CODE"].encode()):
        return fail("Incorrect sandbox access code", status=401)
    user, created = User.objects.get_or_create(
        username="vtpass-sandbox", defaults={
            "email": "vtpass-sandbox@zitch.invalid", "phone": "08011111111",
            "first_name": "Zitch", "last_name": "Sandbox", "tier": 2,
            "phone_verified": True, "email_verified": True,
            "bvn_verified": True, "nin_verified": True,
        },
    )
    if user.email != "vtpass-sandbox@zitch.invalid":
        raise Http404()
    if created:
        user.set_unusable_password()
        user.set_transaction_pin("1234")
        user.save()
        wallet, _ = Wallet.objects.get_or_create(user=user)
        wallet.account_number = "9990000001"
        wallet.account_reference = "sandbox-vtpass"
        wallet.bank_name = "Wema Bank (demo)"
        wallet.bank_tier = 2
        wallet.save()
        credit(user, Decimal("50000"), "Sandbox opening balance")
    # Keep the synthetic account at its intended Tier 2 when KYC is recalculated.
    if not user.face_verified or user.tier == 1:
        user.face_verified = True
        user.recompute_tier()
        user.save(update_fields=["face_verified", "tier"])
    try:
        # Isolate a NOWAIT lock miss in its own savepoint so the access token can
        # still be issued from the surrounding session transaction.
        with transaction.atomic():
            refresh_sandbox_wallet(user)
    except DatabaseError:
        pass
    return ok(access_token=AccessToken.issue(user).key)


def exam_plans(service):
    plans = {}
    ambiguous = set()
    for item in vtpass.variations(service):
        if not isinstance(item, dict):
            continue
        code = str(item.get("variation_code") or "").strip()
        name = str(item.get("name") or "").strip()
        try:
            price = Decimal(str(item.get("variation_amount")))
        except InvalidOperation:
            continue
        if (not code or ":" in code or not name or not price.is_finite()
                or not Decimal("0") < price <= Decimal("99999999.99")
                or price != price.quantize(Decimal("0.01"))):
            continue
        if code in plans and price != plans[code]["price"]:
            ambiguous.add(code)
        plans[code] = {"code": f"{service}:{code}", "name": f"{vtpass.EXAM_PRODUCTS[service]} · {name}",
                       "price": price}
    return {code: plan for code, plan in plans.items() if code not in ambiguous}


@ratelimit("hosted_exam_list", limit=20, window=60)
@api
@require_user
def list_exams(request):
    sandbox_guard()
    return ok(exams=[plan for service in vtpass.EXAM_PRODUCTS for plan in exam_plans(service).values()])


@ratelimit("hosted_exam_buy", limit=10, window=60)
@api
@require_user
def buy_exam(request):
    sandbox_guard()
    user, data = request.user_obj, request.data
    product = str(data.get("exam") or "")
    service, _, variation = product.partition(":")
    phone = normalize_nigerian_mobile(data.get("phone"))
    key = data.get("idempotency_key")
    if service not in vtpass.EXAM_PRODUCTS or not variation or len(variation) > 100:
        return fail("Select a valid exam product.")
    if not phone or not isinstance(key, str) or not key.strip():
        return fail("A valid test phone and payment reference are required.")
    profile_id = ""
    if service == "jamb":
        profile_id = str(data.get("profile_id") or "").strip()
        if len(profile_id) != 10 or not profile_id.isascii() or not profile_id.isdecimal():
            return fail("Enter a valid 10-digit JAMB Profile ID.")
    bindings = (product, phone, profile_id) if profile_id else (product, phone)
    key = spend_key(key, user, "sandbox_exam", *bindings)
    replay = idempotent_replay(existing_for_key(user, key))
    if replay:
        return replay
    pin_error = verify_transaction_pin(user, data.get("transaction_pin"))
    if pin_error:
        return pin_error
    plan = exam_plans(service).get(variation)
    if plan is None:
        return fail("That exam plan is unavailable. Select a current plan.", status=404)
    if "expected_amount" not in data:
        return fail("Confirm the displayed price before paying.")
    amount = plan["price"]
    error = (check_confirmed_price(data, amount) or check_send_limits(user, amount)
             or check_daily_limit(user, amount, "bill"))
    if error is not None:
        return error

    body = {"serviceID": service, "variation_code": variation, "quantity": 1,
            "phone": phone, "amount": str(amount)}
    if profile_id:
        verified = vtpass.verify(service, profile_id, variation)
        if not verified.get("success"):
            return fail("VTpass could not verify this JAMB Profile ID.", status=422)
        body["billersCode"] = profile_id

    def purchase(reference):
        txn = Transaction.objects.only("created").get(user=user, reference=reference)
        return vtpass.purchase_sandbox_exam(body, reference, txn.created)

    try:
        status, txn, result = run_provider_purchase(
            user, amount, f"Exam PIN · {vtpass.EXAM_PRODUCTS[service]}",
            {"sandbox_exam": service, "exam": product, "phone": phone, "quantity": 1},
            purchase, idempotency_key=key,
        )
    except DuplicateTransaction:
        return idempotent_replay(existing_for_key(user, key)) or fail("Duplicate request", status=409)
    except InsufficientFunds:
        return fail("Insufficient simulated wallet balance", status=402)
    except LimitExceeded as exc:
        return fail(str(exc), status=403, code="limit_exceeded")
    return provider_purchase_response(status, txn, result,
                                      success_message="Exam PIN purchased", pins=result.get("pins", []))


@ratelimit("hosted_sandbox_status", limit=15, window=60)
@api
@require_user
def payment_status(request):
    sandbox_guard()
    txn = Transaction.objects.filter(user=request.user_obj,
        reference=str(request.data.get("reference") or "")[:48], meta__vas_rail="vtpass").first()
    if txn is None:
        return fail("Payment reference not found", status=404)
    if txn.transaction_status == Transaction.PENDING:
        outcome = vas_requery(txn.reference, txn.meta, service=txn.service, created=txn.created)
        settle_or_refund(txn, outcome)
        txn.refresh_from_db(fields=["transaction_status", "meta"])
    return ok(reference=txn.reference, status=txn.transaction_status, token=txn.meta.get("token", ""),
              pins=txn.meta.get("pins", []))


urlpatterns = [
    path("sandbox/", page),
    path("sandbox/session/", start_session),
    path("sandbox/electricity/test/", test_electricity_provider),
    path("sandbox/status/", payment_status),
    path("sandbox/exams/list/", list_exams),
    path("sandbox/exams/buy/", buy_exam),
    *app_urls,
]
