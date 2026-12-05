"""VTpass sandbox client for Zitch's shared bill-payment flows."""
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from zoneinfo import ZoneInfo

import requests
from django.conf import settings

from common.http_pool import pooled_session
from common.phones import normalize_nigerian_mobile

SANDBOX_URL = "https://sandbox.vtpass.com/api"
LIVE_URL = "https://vtpass.com/api"
PLAN_PREFIX = "vtpass:"
CABLE = {"gotv": "1", "dstv": "2", "startimes": "3"}
DATA = {"mtn-data": "1", "glo-data": "2", "airtel-data": "3", "9mobile-data": "4"}
AIRTIME = {"mtn-airtime": "mtn", "glo-airtime": "glo", "airtel-airtime": "airtel",
           "9mobile-airtime": "etisalat"}
ELECTRICITY = {
    f"{name}-electric": f"{name.replace(' ', '')}-electric"
    for name in (
        "ikeja", "eko", "abuja", "kano", "port harcourt", "jos", "kaduna", "enugu",
        "ibadan", "aba", "benin", "yola",
    )
}
EXAM_PRODUCTS = {
    "waec": "WAEC Result Checker PIN",
    "waec-registration": "WAEC Registration PIN",
    "jamb": "JAMB PIN",
}
TERMINAL_REJECTIONS = {"010", "011", "012", "013", "014", "016", "040", "085", "087"}


def selected():
    if getattr(settings, "VAS_PROVIDER", "") != "vtpass":
        return False
    return mode() == "live" or (mode() == "sandbox" and sandbox_enabled())


def mode():
    return settings.VTPASS["MODE"]


def catalogue_ready():
    return mode() in ("sandbox", "live") and all(
        settings.VTPASS.get(key) for key in ("API_KEY", "SECRET_KEY", "PUBLIC_KEY")
    )


def sandbox_enabled():
    from . import wema

    isolated = wema.wema_simulation() and settings.ALLOW_PRODUCTION_SIMULATION
    return (
        (settings.DEBUG or getattr(settings, "TESTING", False) or isolated)
        and not wema.wema_live()
    )


def ready(*, reconciliation=False):
    if not (selected() or reconciliation) or not catalogue_ready():
        return False
    if mode() == "sandbox":
        return sandbox_enabled()
    if mode() == "live":
        from .vtpass_checkout import live_funding_ready

        return live_funding_ready(reconciliation=reconciliation)
    return False


def supported(service):
    return service in AIRTIME or service in DATA or service in CABLE or service in ELECTRICITY


def provider_id(service):
    return AIRTIME.get(service) or ELECTRICITY.get(service) or {
        "9mobile-data": "etisalat-data",
    }.get(service, service)


def request_id(reference, created):
    local_time = created.astimezone(ZoneInfo("Africa/Lagos"))
    return local_time.strftime("%Y%m%d%H%M") + sha256(reference.encode()).hexdigest()[:24]


def _request(method, endpoint, **kwargs):
    credentials = settings.VTPASS
    key_field = "public-key" if method == "GET" else "secret-key"
    key_setting = "PUBLIC_KEY" if method == "GET" else "SECRET_KEY"
    base_url = LIVE_URL if mode() == "live" else SANDBOX_URL
    try:
        response = pooled_session("vtpass").request(
            method, f"{base_url}/{endpoint}",
            headers={"api-key": credentials["API_KEY"], key_field: credentials[key_setting]},
            timeout=(5, 20), allow_redirects=False, **kwargs,
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        return {}
    if response.status_code >= 500 or 300 <= response.status_code < 400:
        return {}
    return data if isinstance(data, dict) else {}


def pending(message="Awaiting confirmation from VTpass."):
    return {"success": False, "pending": True, "status": "PENDING", "vas_rail": "vtpass",
            "message": message}


def rejected(message="VTpass declined this payment."):
    return {"success": False, "pending": False, "status": "FAILED", "vas_rail": "vtpass",
            "message": message}


def _outcome(data, expected_id, *, prepaid=False, exam="", requery=False,
             missing_reference_final=False):
    code = str(data.get("code") or "")
    returned_id = data.get("requestId") or data.get("request_id")
    if returned_id and str(returned_id) != expected_id:
        return pending("VTpass returned a different transaction reference.")
    content = data.get("content")
    transaction = content.get("transactions") if isinstance(content, dict) else None
    transaction = transaction if isinstance(transaction, dict) else {}
    status = str(transaction.get("status") or "").lower()
    if code == "000" and status == "delivered":
        result = {"success": True, "status": "SUCCESS", "vas_rail": "vtpass",
                  "provider_reference": expected_id}
        if prepaid:
            token = data.get("token") or data.get("Token") or data.get("purchased_code")
            match = re.fullmatch(r"(?:token\s*:\s*)?([0-9 -]{20,30})", str(token).strip(), re.I)
            if not match or len(re.sub(r"\D", "", match[1])) != 20:
                return pending("VTpass delivered the purchase and the meter token is pending.")
            result["token"] = re.sub(r"\D", "", match[1])
        if exam == "waec":
            for card in data.get("cards") or []:
                if isinstance(card, dict) and card.get("Pin") and card.get("Serial"):
                    result["pins"] = [f"Serial {card['Serial']} · PIN {card['Pin']}"]
                    break
        elif exam == "waec-registration":
            for token in data.get("tokens") or []:
                if isinstance(token, str) and token.strip():
                    result["pins"] = [token.strip()]
                    break
        elif exam == "jamb":
            for value in (data.get("Pin"), data.get("purchased_code")):
                match = re.fullmatch(r"(?:pin\s*:\s*)?([0-9]{6,32})", str(value or "").strip(), re.I)
                if match:
                    result["pins"] = [f"PIN {match[1]}"]
                    break
            if not result.get("pins"):
                return pending("VTpass delivered the purchase and the JAMB PIN is pending.")
        if exam and not result.get("pins"):
            purchased_code = str(data.get("purchased_code") or "").strip()
            if not re.search(r"pin\s*:.*\d" if exam == "waec" else r"token\s*:.*\d", purchased_code, re.I):
                return pending("VTpass delivered the purchase and the exam PIN is pending.")
            result["pins"] = [purchased_code]
        return result
    if (code == "000" and status in {"failed", "reversed", "refunded"}) or code in {"016", "040"}:
        return rejected()
    # VTpass documents 019 as a rapid duplicate that it did not process.  It is
    # safe to release a new purchase reservation when no provider transaction
    # accompanies that response.  A 019 returned by a later status lookup is
    # not evidence about the original submission, so requery remains pending.
    if code == "019" and not requery and not transaction:
        return rejected("VTpass rejected this rapid duplicate. Wait 30 seconds and try again.")
    # A purchase can be refused before a transaction exists. The same
    # permission error on requery says nothing about the original purchase.
    if code == "028" and not requery and not transaction:
        return rejected("This service is temporarily unavailable through VTpass.")
    # In the sandbox VTpass returns 015 when the request ID was never recorded.
    # Keep a short grace period for a just-submitted timeout, then release the
    # hold instead of leaving a demonstrably nonexistent transaction pending
    # forever.  Live reconciliation does not opt into this sandbox rule.
    if code == "015" and requery and missing_reference_final and not transaction:
        return rejected("VTpass did not record this payment.")
    if not requery and code in TERMINAL_REJECTIONS:
        return rejected()
    # Unknown reference, duplicate, pending, malformed and timeout responses
    # require readback. A status lookup can fail independently of the purchase.
    return pending()


def verify(service, identifier, variation=""):
    jamb_sandbox = service == "jamb" and mode() == "sandbox"
    if not ready() or (service not in CABLE and service not in ELECTRICITY and not jamb_sandbox):
        return rejected("This biller is unavailable on VTpass.")
    payload = {"serviceID": provider_id(service), "billersCode": identifier}
    if service in ELECTRICITY:
        if variation not in {"prepaid", "postpaid"}:
            return rejected("Select a valid meter type.")
        payload["type"] = variation
    elif jamb_sandbox:
        payload["type"] = variation
    data = _request("POST", "merchant-verify", json=payload)
    content = data.get("content")
    content = content if isinstance(content, dict) else {}
    name = str(content.get("Customer_Name") or content.get("customerName") or "").strip()
    # Some electricity providers (notably Jos in VTpass sandbox) return code
    # 000 and a verified meter while leaving Customer_Name blank.  The meter
    # verification itself is authoritative; cable/JAMB still require a name.
    if str(data.get("code")) != "000" or (service not in ELECTRICITY and not name):
        return rejected("VTpass could not verify this customer.")
    return {"success": True, "customer_name": name,
            "customer_address": str(content.get("Address") or content.get("Customer_Address") or "")}


def prepare_purchase(service, payload, txn):
    if not supported(service):
        raise ValueError("This service is unavailable on VTpass.")
    variation = str(payload.get("variation_code") or "")
    phone = normalize_nigerian_mobile(payload.get("phone") or txn.user.phone)
    if not phone:
        raise ValueError("A valid Nigerian mobile number is required.")
    body = {"serviceID": provider_id(service), "phone": phone}
    if service in AIRTIME or service in ELECTRICITY:
        try:
            amount = Decimal(str(payload.get("amount") or ""))
        except InvalidOperation:
            raise ValueError("Invalid purchase amount.")
    else:
        plan = _plan(service, variation)
        if plan is None:
            raise ValueError("The VTpass plan is no longer available.")
        amount = plan.price
        body["variation_code"] = variation.split(":", 2)[2]
        if mode() == "live":
            _confirm_catalogue_price(service, body["variation_code"], amount)
    if not amount.is_finite() or amount <= 0 or amount != txn.amount:
        raise ValueError("The bill amount differs from the customer-approved total.")
    body["amount"] = str(amount)
    if service not in AIRTIME:
        body["billersCode"] = payload.get("billersCode") or ""
        if not body["billersCode"]:
            raise ValueError("A biller account number is required.")
    if service in ELECTRICITY:
        if variation not in {"prepaid", "postpaid"}:
            raise ValueError("Select a valid meter type.")
        body["variation_code"] = variation
    if service in {"dstv", "gotv"}:
        body["subscription_type"] = "change"
    return body


def submit(body, identifier):
    return _outcome(_request("POST", "pay", json={**body, "request_id": identifier}),
                    identifier, prepaid=body.get("variation_code") == "prepaid")


def purchase_sandbox_exam(body, reference, created):
    if mode() != "sandbox" or not ready() or body.get("serviceID") not in EXAM_PRODUCTS:
        return rejected("VTpass sandbox exam purchases are unavailable.")
    identifier = request_id(reference, created)
    if request_id(reference, datetime.now(ZoneInfo("Africa/Lagos")))[:8] != identifier[:8]:
        return rejected("This payment request expired before submission.")
    data = _request("POST", "pay", json={**body, "request_id": identifier})
    return _outcome(data, identifier, exam=body["serviceID"])


def purchase(service, payload, txn):
    try:
        body = prepare_purchase(service, payload, txn)
    except ValueError as exc:
        return rejected(str(exc))
    if mode() == "live":
        from .vtpass_checkout import start

        return start(txn, body)
    reference = request_id(txn.reference, txn.created)
    if request_id(txn.reference, datetime.now(ZoneInfo("Africa/Lagos")))[:8] != reference[:8]:
        return rejected("This payment request expired before submission.")
    return submit(body, reference)


def _plan(service, code):
    from .models import CablePlan, DataPlan

    if not code.startswith(PLAN_PREFIX):
        return None
    if service in DATA:
        return DataPlan.objects.filter(plan_code=code, network=DATA[service], active=True).first()
    return CablePlan.available_for_provider(CABLE[service]).filter(cable_plan_code=code).first()


def status(identifier, *, prepaid=False, exam="", created=None):
    data = _request("POST", "requery", json={"request_id": identifier})
    missing_reference_final = False
    if mode() == "sandbox" and created is not None:
        now = datetime.now(created.tzinfo or ZoneInfo("Africa/Lagos"))
        missing_reference_final = (now - created).total_seconds() >= 120
    return _outcome(data, identifier, prepaid=prepaid, exam=exam, requery=True,
                    missing_reference_final=missing_reference_final)


def requery(reference, created, meta):
    if not ready(reconciliation=True) or meta.get("vtpass_mode") != mode():
        return pending("VTpass status lookup is unavailable.")
    if mode() == "live":
        from .vtpass_checkout import reconcile

        return reconcile(reference)
    if created is None:
        return pending()
    return status(request_id(reference, created), prepaid=meta.get("meter_type") == "prepaid",
                  exam=meta.get("sandbox_exam", ""), created=created)


def variations(service):
    if not catalogue_ready():
        return []
    data = _request("GET", "service-variations", params={"serviceID": provider_id(service)})
    content = data.get("content")
    if not isinstance(content, dict) or content.get("serviceID") != provider_id(service):
        return []
    plans = content.get("variations") or content.get("varations")
    return plans if isinstance(plans, list) else []


def _confirm_catalogue_price(service, variation_code, amount):
    for item in variations(service):
        if not isinstance(item, dict) or item.get("variation_code") != variation_code:
            continue
        try:
            current = Decimal(str(item.get("variation_amount")))
        except InvalidOperation:
            break
        if current.is_finite() and current == amount:
            return
        break
    raise ValueError("VTpass could not confirm this plan at the approved price.")
