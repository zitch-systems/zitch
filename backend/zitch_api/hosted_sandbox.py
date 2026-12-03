"""Browser checkout for the separately deployed VTpass sandbox."""
import os
from decimal import Decimal
from pathlib import Path
from secrets import compare_digest

from django.db import transaction
from django.http import Http404, HttpResponse
from django.urls import path

from accounts.models import AccessToken, User
from common.http import api, fail, ok, require_user
from common.ratelimit import ratelimit
from utility import vtpass, wema
from utility.providers import vas_requery
from wallet.models import Transaction, Wallet
from wallet.services import credit, settle_or_refund
from zitch_api.urls import urlpatterns as app_urls


def sandbox_guard():
    if not (os.environ.get("ZITCH_SANDBOX_ACCESS_CODE")
            and vtpass.mode() == "sandbox" and vtpass.ready() and wema.wema_simulation()):
        raise Http404()


def page(request):
    sandbox_guard()
    content = Path(__file__).with_name("hosted_sandbox.html").read_text()
    return HttpResponse(content, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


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
    return ok(access_token=AccessToken.issue(user).key)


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
    return ok(reference=txn.reference, status=txn.transaction_status, token=txn.meta.get("token", ""))


urlpatterns = [
    path("sandbox/", page),
    path("sandbox/session/", start_session),
    path("sandbox/status/", payment_status),
    *app_urls,
]
