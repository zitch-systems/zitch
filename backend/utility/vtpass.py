"""VTpass client for Zitch's shared bill-payment flows."""
import re
from datetime import datetime, timedelta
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
    for name in ("ikeja", "eko", "abuja", "kano", "port harcourt", "jos", "kaduna", "enugu", "ibadan",
                 "benin", "aba", "yola")
}
# Exam PIN products Zitch sells: product service id -> (VTpass serviceID,
# variation). VTpass spells the WAEC registration variation "waec-registraion".
EXAMS = {
    "waec": ("waec", "waecdirect"),
    "waec-registration": ("waec-registration", "waec-registraion"),
    "jamb": ("jamb", "utme-no-mock"),
    "jamb-mock": ("jamb", "utme-mock"),
}
# Purchase codes VTpass returns before it processes anything: the request was
# refused and nothing was charged (response-codes page). 014 (request id
# already used) is deliberately absent: the earlier request may have gone
# through, so only a status lookup can settle it.
TERMINAL_REJECTIONS = {
    "010", "011", "012", "013", "017", "018", "021", "022", "023", "024", "025", "026",
    "027", "028", "030", "031", "032", "034", "035", "085", "087",
}
# Always final, on purchase and on status lookup alike.
FINAL_FAILURES = {"016", "040", "091"}
# A status lookup that VTpass answers with 015 has no record of the request id.
# Only trust that once the request is old enough to have been recorded.
UNKNOWN_REQUEST = "015"
UNKNOWN_REQUEST_GRACE = timedelta(minutes=15)


CATEGORIES = {"airtime": "Airtime", "data": "Mobile data", "electricity": "Electricity",
              "cable": "Cable TV", "exam": "Exam PINs"}


def category(service):
    """Accept both wallet service labels and the product IDs used at checkout."""
    name = str(service or "").strip().lower()
    for key, products in (("airtime", AIRTIME), ("data", DATA), ("electricity", ELECTRICITY),
                          ("cable", CABLE)):
        if name in products:
            return key
    if exam_service(name):
        return "exam"
    match = re.match(r"^(airtime|data|electricity|cable|exam)\b", name)
    return match.group(1) if match else ""


def selected(service=""):
    default = getattr(settings, "VAS_PROVIDER", "wema")
    if mode() == "live":
        group = category(service)
        if group:
            from whatsapp.models import SystemSetting

            return SystemSetting.get("vas_provider_" + group, default) == "vtpass"
        return default == "vtpass"
    return default == "vtpass" and mode() == "sandbox" and sandbox_enabled()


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
    if not catalogue_ready():
        return False
    if mode() == "sandbox":
        return sandbox_enabled() and (selected() or reconciliation)
    if mode() == "live":
        from .vtpass_checkout import live_funding_ready

        return live_funding_ready(reconciliation=reconciliation)
    return False


def _exam(service):
    service = str(service or "")
    if service.endswith("-pin"):
        service = service[:-4]
    return EXAMS.get(service)


def exam_service(service):
    """The VTpass exam serviceID for a Zitch exam product (or VTpass serviceID), or ""."""
    product = _exam(service)
    if product:
        return product[0]
    return service if service in {serviceid for serviceid, _ in EXAMS.values()} else ""


def supported(service):
    return (service in AIRTIME or service in DATA or service in CABLE or service in ELECTRICITY
            or bool(exam_service(service)))


def provider_id(service):
    return AIRTIME.get(service) or ELECTRICITY.get(service) or exam_service(service) or {
        "9mobile-data": "etisalat-data",
    }.get(service, service)


def kind(body):
    """What a delivered purchase must hand back: a meter token or exam PINs."""
    service = str((body or {}).get("serviceID") or "")
    return {"prepaid": (body or {}).get("variation_code") == "prepaid"
            and service.endswith("-electric"),
            "exam": service if service in {sid for sid, _ in EXAMS.values()} else ""}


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


def live_wallet_available():
    """Read-only merchant float check. Never persist or return the balance."""
    if mode() != "live" or not catalogue_ready():
        return False
    response = _request("GET", "balance")
    contents = response.get("contents")
    if str(response.get("code")) != "1" or not isinstance(contents, dict):
        return False
    try:
        amount = Decimal(str(contents.get("balance")))
    except InvalidOperation:
        return False
    return amount.is_finite() and amount > 0


def pending(message="Awaiting confirmation from VTpass."):
    return {"success": False, "pending": True, "status": "PENDING", "vas_rail": "vtpass",
            "message": message}


def rejected(message="VTpass declined this payment."):
    return {"success": False, "pending": False, "status": "FAILED", "vas_rail": "vtpass",
            "message": message}


def _digits_token(value):
    """A 20-digit STS meter token from any of VTpass's token spellings."""
    text = str(value or "")
    for match in re.finditer(r"\d[\d -]{18,40}\d", text):
        digits = re.sub(r"\D", "", match[0])
        if len(digits) == 20:
            return digits
    return ""


def _meter_token(data, transaction):
    # IKEDC/Kano: "token"; AEDC/IBEDC/JED: "Token" (AEDC: "token: ..."); EKEDC:
    # "mainToken"; every DisCo: "purchased_code"; requery: transactions.extras.
    for value in (data.get("token"), data.get("Token"), data.get("mainToken"),
                  data.get("purchased_code"), transaction.get("extras")):
        token = _digits_token(value)
        if token:
            return token
    return ""


def _exam_pins(data, exam):
    pins = []
    if exam == "waec":
        for card in data.get("cards") or []:
            if isinstance(card, dict) and str(card.get("Pin") or "").strip():
                serial = str(card.get("Serial") or "").strip()
                pin = str(card["Pin"]).strip()
                pins.append(f"Serial {serial} · PIN {pin}" if serial else f"PIN {pin}")
    elif exam == "waec-registration":
        pins = [str(t).strip() for t in data.get("tokens") or [] if str(t or "").strip()]
    elif exam == "jamb":
        for value in (data.get("Pin"), data.get("purchased_code")):
            match = re.search(r"(?:pin\s*:\s*)?(\d{6,32})", str(value or ""), re.I)
            if match:
                pins = [f"PIN {match[1]}"]
                break
    if not pins:
        # Fall back to the purchased_code text when it carries a PIN or token.
        code = str(data.get("purchased_code") or "").strip()
        if re.search(r"(pin|token)\s*:?\s*\d{6,}", code, re.I):
            pins = [code]
    return pins


def _request_age(identifier):
    try:
        sent = datetime.strptime(str(identifier)[:12], "%Y%m%d%H%M").replace(
            tzinfo=ZoneInfo("Africa/Lagos"))
    except ValueError:
        return None
    return datetime.now(ZoneInfo("Africa/Lagos")) - sent


def _outcome(data, expected_id, *, prepaid=False, exam="", requery=False):
    data = data if isinstance(data, dict) else {}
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
        if transaction.get("transactionId"):
            result["vtpass_transaction_id"] = str(transaction["transactionId"])
        if prepaid:
            token = _meter_token(data, transaction)
            if not token:
                return pending("VTpass delivered the purchase and the meter token is pending.")
            result["token"] = token
        if exam:
            pins = _exam_pins(data, exam)
            if not pins:
                return pending("VTpass delivered the purchase and the exam PIN is pending.")
            result["pins"] = pins
        return result
    if (code in {"000", "040"} and status in {"failed", "reversed", "refunded"}) \
            or code in FINAL_FAILURES:
        return rejected()
    if requery and code == UNKNOWN_REQUEST:
        # VTpass has no record of this request id: the purchase never reached it.
        age = _request_age(expected_id)
        if age is not None and age >= UNKNOWN_REQUEST_GRACE:
            return rejected("VTpass never received this payment.")
    if not requery and code in TERMINAL_REJECTIONS and not transaction:
        return rejected(_REJECTION_MESSAGES.get(code, "VTpass declined this payment."))
    # 000 with initiated/pending, 099, 089, 014, 019, 083, unknown codes,
    # malformed bodies and timeouts all need a status lookup.
    return pending()


_REJECTION_MESSAGES = {
    "013": "This amount is below the minimum for this service.",
    "017": "This amount is above the maximum for this service.",
    "018": "This service is temporarily unavailable. You have not been charged.",
    "028": "This service is temporarily unavailable through VTpass.",
    "030": "The biller is not reachable right now. Please try again later.",
    "034": "This service is temporarily suspended.",
    "035": "This service is currently unavailable.",
}


def verify(service, identifier, variation=""):
    jamb = exam_service(service) == "jamb"
    if not ready() or service not in CABLE and service not in ELECTRICITY and not jamb:
        return rejected("This biller is unavailable on VTpass.")
    payload = {"serviceID": provider_id(service), "billersCode": identifier}
    if service in ELECTRICITY:
        if variation not in {"prepaid", "postpaid"}:
            return rejected("Select a valid meter type.")
        payload["type"] = variation
    elif jamb:
        # JAMB verifies a candidate's Profile ID against the PIN type.
        payload["type"] = variation or _exam(service)[1]
    data = _request("POST", "merchant-verify", json=payload)
    if not data:
        # No answer at all (timeout, 5xx, unreadable body): the number was never
        # checked, so this must not read as VTpass refusing it.
        return {**rejected("VTpass is unavailable right now."), "unreachable": True}
    content = data.get("content")
    content = content if isinstance(content, dict) else {}
    name = str(content.get("Customer_Name") or content.get("customerName") or "").strip()
    if str(data.get("code")) != "000" or not name:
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
    if _exam(service):
        return _prepare_exam(service, payload, txn, body)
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


def _prepare_exam(service, payload, txn, body):
    serviceid, variation = _exam(service)
    try:
        quantity = int(payload.get("quantity") or 1)
    except (TypeError, ValueError):
        raise ValueError("Invalid quantity.")
    # WAEC result checker PINs can be bought in bulk; registration and JAMB are one per candidate.
    if not 1 <= quantity <= (10 if serviceid == "waec" else 1):
        raise ValueError("Invalid quantity for this exam.")
    body.update(variation_code=variation, quantity=quantity)
    if serviceid == "jamb":
        profile = re.sub(r"\s", "", str(payload.get("profile_id") or ""))
        if not re.fullmatch(r"\d{10}", profile):
            raise ValueError("Enter the candidate's 10-digit JAMB Profile ID.")
        body["billersCode"] = profile
    else:
        body["billersCode"] = body["phone"]
    if txn.amount is None or txn.amount <= 0:
        raise ValueError("Invalid purchase amount.")
    if mode() == "live":
        _confirm_exam_price(serviceid, variation, quantity, txn.amount)
    return body


def _confirm_exam_price(serviceid, variation, quantity, total):
    for item in variations(serviceid):
        if isinstance(item, dict) and item.get("variation_code") == variation:
            try:
                unit = Decimal(str(item.get("variation_amount")))
            except InvalidOperation:
                break
            if unit.is_finite() and unit > 0 and unit * quantity <= total:
                return
            break
    raise ValueError("VTpass could not confirm this exam PIN at the approved price.")


def submit(body, identifier):
    return _outcome(_request("POST", "pay", json={**body, "request_id": identifier}),
                    identifier, **kind(body))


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
    return CablePlan.objects.filter(provider=CABLE[service], active=True, cable_plan_code=code).first()


def status(identifier, *, prepaid=False, exam=""):
    data = _request("POST", "requery", json={"request_id": identifier})
    return _outcome(data, identifier, prepaid=prepaid, exam=exam, requery=True)


def requery(reference, created, meta):
    if not ready(reconciliation=True) or meta.get("vtpass_mode") != mode():
        return pending("VTpass status lookup is unavailable.")
    if mode() == "live":
        from .vtpass_checkout import reconcile

        return reconcile(reference)
    if created is None:
        return pending()
    return status(request_id(reference, created), prepaid=meta.get("meter_type") == "prepaid",
                  exam=exam_service(meta.get("exam_service") or ""))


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
