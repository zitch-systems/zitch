"""Mono (open banking) integration — link an external bank to the Zitch wallet.

Covers what the banklink app needs, mirroring the conventions in utility.kora:

- Account linking: exchange the Mono Connect auth code for a permanent account id.
- Account data: details, balance, transactions of a linked account.
- DirectPay funding: pull money from a linked bank into the Zitch wallet.
- Webhook verification (shared-secret header).

Auth is a single static secret key sent as the ``mono-sec-key`` header (no OAuth
handshake); the Connect widget itself runs client-side with the PUBLIC_KEY. Base
URL is ``https://api.withmono.com``. Every function returns ``{"success": bool, ...}``.

Amounts: Mono works in KOBO; helpers convert to/from naira at the boundary.

MOCK mode: when ``MONO_SECRET_KEY`` is blank — or either simulation switch
(``MONO_SIMULATION``, deploy-wide ``WEMA_SIMULATION``) is on — the calls simulate
success so the flow is testable offline. EXCEPT in production (DEBUG off) with no
simulation declared, where money / account-linking calls fail closed via
``providers.mock_disabled_in_prod`` so a misconfigured deploy never fakes a link or
a funding.

VERIFY-BEFORE-LIVE: endpoint paths and field names follow Mono's published API
(https://docs.mono.co) but can't be exercised from CI — confirm each against the
dashboard before go-live. The MOCK paths are the source of truth until a real key
is configured.
"""
import hashlib
import hmac
import logging
from decimal import Decimal, InvalidOperation

import requests
from django.conf import settings

from .providers import mock_disabled_in_prod

REQUEST_TIMEOUT = 30
log = logging.getLogger("zitch")


def mono_simulation() -> bool:
    """Whether bank-linking must serve its MOCK paths rather than call Mono.

    Two switches, either of which is enough: ``MONO_SIMULATION`` (this rail only) and
    the deploy-wide ``WEMA_SIMULATION`` (see providers.simulation_mode), which marks
    the WHOLE payment/identity stack as fake-money end-to-end.
    """
    from .providers import simulation_mode
    return bool(settings.MONO.get("SIMULATION")) or simulation_mode()


def mono_live() -> bool:
    """Whether a real Mono call will be attempted (keyed AND not simulating).

    Simulation has to beat a staged key, not the other way round. Reading only
    ``MONO_SECRET_KEY`` meant a deploy with the key present but simulation ON — the
    exact shape of a staging environment loaded with real credentials — still made
    live calls, including DirectPay, which PULLS REAL MONEY out of a customer's own
    bank account. Meanwhile production_checks was told ``mono_simulation=True`` and
    the operator was reading, from the variable's name and the runbook, that nothing
    on the deploy could move money. Same trap wema_live() closes for the partner bank.
    """
    if mono_simulation():
        return False
    return bool(settings.MONO.get("SECRET_KEY"))


DIRECTPAY_FUNDING_UNAVAILABLE_MESSAGE = (
    "Funding by linked bank is not available yet. "
    "Transfer to your Zitch account number instead.")


def directpay_funding_enabled(user=None) -> bool:
    """Whether a DirectPay payment may credit spendable wallet balance.

    DirectPay settles into Zitch's Mono account, not the customer's partner-bank
    account that every send is drawn from, so a credit here raises the ledger with
    nothing behind it at the bank. All three must hold: the explicit switch
    ``BANKLINK_DIRECTPAY_FUNDING_ENABLED`` (default off), a REAL Mono rail (never
    the simulated one, whose "payments" move no money), and the partner bank still
    accepting new business for this customer.
    """
    if not getattr(settings, "BANKLINK_DIRECTPAY_FUNDING_ENABLED", False):
        return False
    if not mono_live():
        return False
    from .providers import partnership_new_business_allowed
    return partnership_new_business_allowed(user)


def _headers() -> dict:
    return {"mono-sec-key": settings.MONO["SECRET_KEY"], "Content-Type": "application/json"}


def _url(path: str) -> str:
    return f"{settings.MONO['BASE_URL'].rstrip('/')}{path}"


def _ok(data: dict) -> bool:
    """Mono's envelope status — "successful" (v1/v2) or a truthy boolean."""
    if not isinstance(data, dict):
        return False
    if "status" in data:
        # An explicit provider verdict is authoritative. Some failure envelopes
        # include diagnostic `data`; treating that non-empty object as success
        # can link or display an account the provider explicitly rejected.
        status = data.get("status")
        return status is True or str(status).strip().lower() in (
            "successful", "success", "true",
        )
    # Older Mono responses can omit status entirely. Preserve that compatibility
    # only when there is no contradictory status field to override.
    return bool(data.get("data"))


def _get(path: str, params: dict | None = None) -> requests.Response:
    return requests.get(_url(path), params=params or {}, headers=_headers(), timeout=REQUEST_TIMEOUT)


def _post(path: str, body: dict) -> requests.Response:
    return requests.post(_url(path), json=body, headers=_headers(), timeout=REQUEST_TIMEOUT)


def _unreachable(exc: Exception) -> dict:
    return {"success": False, "message": f"Bank link provider unreachable: {exc}"}


def _naira(kobo) -> Decimal | None:
    try:
        value = Decimal(str(kobo))
        if not value.is_finite():
            return None
        return (value / 100).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Account linking
# ---------------------------------------------------------------------------
def initiate_connect(redirect_url: str, *, name: str = "", email: str = "", ref: str = "") -> dict:
    """Start a hosted Mono Connect session and return the URL to open.

    POST /v2/accounts/initiate {customer, scope:'auth', redirect_url, meta} ->
    {data: {mono_url}}. The app opens ``mono_url`` in a browser/auth session; on
    success Mono redirects to ``redirect_url`` with a ``code`` query param the app
    posts to /api/banklink/connect/. MOCK returns the redirect_url pre-filled with
    a fake code so the link flow is testable offline.
    """
    if not mono_live():
        if mock_disabled_in_prod():
            return {"success": False, "message": "Bank linking is not configured"}
        sep = "&" if "?" in redirect_url else "?"
        return {"success": True, "mock": True,
                "mono_url": f"{redirect_url}{sep}code=mock_code_{(ref or 'dev')[:12]}"}
    try:
        body = {
            "scope": "auth",
            "redirect_url": redirect_url,
            "customer": {"name": name or "Zitch user", "email": email or "user@zitch.app"},
            "meta": {"ref": ref},
        }
        data = _post("/v2/accounts/initiate", body).json()
        d = data.get("data", {}) or {}
        url = d.get("mono_url", "")
        if not (_ok(data) and url):
            log.warning("mono_initiate_failed msg=%s", data.get("message"))
        return {"success": _ok(data) and bool(url), "mono_url": url,
                "message": data.get("message", "Could not start bank linking"), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def exchange_token(code: str) -> dict:
    """Exchange a Mono Connect auth code for a permanent account id.

    POST /v2/accounts/auth {code} -> {id}. MOCK returns a deterministic id so the
    link flow is testable offline.
    """
    if not mono_live():
        if mock_disabled_in_prod():
            return {"success": False, "message": "Bank linking is not configured"}
        seed = hashlib.sha256((code or "x").encode()).hexdigest()[:16]
        return {"success": True, "mock": True, "account_id": f"mock_acct_{seed}"}
    try:
        resp = _post("/v2/accounts/auth", {"code": code})
        data = resp.json()
        d = data.get("data", {}) or {}
        acct_id = d.get("id") or data.get("id", "")
        if not (_ok(data) and acct_id):
            log.warning("mono_exchange_failed msg=%s", data.get("message"))
        return {"success": _ok(data) and bool(acct_id), "account_id": acct_id,
                "message": data.get("message", "Could not link account"), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def _parse_account(d: dict) -> dict:
    acct = d.get("account", d) or {}
    inst = acct.get("institution", {}) or {}
    number = acct.get("accountNumber", "") or acct.get("account_number", "")
    return {
        "account_id": acct.get("id", "") or d.get("id", ""),
        "bank_name": inst.get("name", "") or acct.get("bank_name", ""),
        "account_number": number,
        "account_name": acct.get("name", ""),
        "balance_naira": _naira(acct.get("balance")),
        "currency": acct.get("currency", "NGN"),
        "data_status": d.get("meta", {}).get("data_status", "") if isinstance(d.get("meta"), dict) else "",
    }


def get_account(account_id: str) -> dict:
    """Fetch a linked account's details. GET /v2/accounts/{id}."""
    if not mono_live():
        if mock_disabled_in_prod():
            return {"success": False, "message": "Bank linking is not configured"}
        return {"success": True, "mock": True, "account_id": account_id,
                "bank_name": "GTBank (mock)", "account_number": "0123456789",
                "account_name": "ADA EZE", "balance_naira": Decimal("84200.10"), "currency": "NGN"}
    try:
        data = _get(f"/v2/accounts/{account_id}").json()
        out = _parse_account(data.get("data", {}) or {})
        out["success"] = _ok(data) and bool(out["account_number"])
        out["raw"] = data
        return out
    except requests.RequestException as exc:
        return _unreachable(exc)


def get_balance(account_id: str) -> dict:
    """Fetch a linked account's balance. GET /v2/accounts/{id}/balance."""
    if not mono_live():
        if mock_disabled_in_prod():
            return {"success": False, "message": "Bank linking is not configured"}
        return {"success": True, "mock": True, "balance_naira": Decimal("84200.10")}
    try:
        data = _get(f"/v2/accounts/{account_id}/balance").json()
        d = data.get("data", {}) or {}
        balance = _naira(d.get("balance"))
        return {"success": _ok(data) and balance is not None,
                "balance_naira": balance, "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def get_transactions(account_id: str, page: int = 1) -> dict:
    """Fetch a linked account's transactions. GET /v2/accounts/{id}/transactions."""
    if not mono_live():
        return {"success": True, "mock": True, "transactions": []}
    try:
        data = _get(f"/v2/accounts/{account_id}/transactions", {"page": page}).json()
        return {"success": _ok(data), "transactions": data.get("data", []) or [], "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


# ---------------------------------------------------------------------------
# DirectPay — fund the Zitch wallet from a linked bank
# ---------------------------------------------------------------------------
def initiate_directpay(amount_naira, reference: str, *, email: str = "", name: str = "",
                       redirect_url: str = "") -> dict:
    """Start a DirectPay debit to fund the wallet.

    POST /v2/payments/initiate -> {authorization_url, reference}. Amount is sent in
    kobo. MOCK returns a sentinel URL so funding is testable offline.
    """
    if not mono_live():
        if mock_disabled_in_prod():
            return {"success": False, "message": "Bank funding is not configured"}
        return {"success": True, "mock": True, "reference": reference,
                "authorization_url": f"mock://mono/directpay/{reference}"}
    try:
        body = {
            "amount": int(Decimal(str(amount_naira)) * 100),  # kobo
            "type": "onetime-debit",
            "description": "Zitch wallet funding",
            "reference": reference,
            "redirect_url": redirect_url,
            "customer": {"email": email, "name": name or (email or "Zitch user").split("@")[0]},
        }
        response = _post("/v2/payments/initiate", body)
        try:
            status_code = int(getattr(response, "status_code", 0) or 0)
        except (TypeError, ValueError):
            # An HTTP client/proxy adapter returning an unfamiliar status shape
            # is not proof that a money-moving POST was rejected.
            status_code = 0
        data = response.json()
        if not isinstance(data, dict):
            log.warning("mono_directpay_ambiguous_payload ref=%s http=%s type=%s",
                        reference, status_code, type(data).__name__)
            return {
                "success": False,
                "pending": True,
                "reference": reference,
                "http_status": status_code,
                "message": ("Bank funding request is processing; its outcome is not yet "
                            "confirmed."),
            }
        d = data.get("data", {}) or {}
        if not isinstance(d, dict):
            d = {}
        url = d.get("mono_url", "") or d.get("payment_link", "")
        provider_reference = (d.get("id") or d.get("_id")
                              or d.get("reference") or reference)
        provider_status = str(data.get("status") or "").strip().lower()
        if (200 <= status_code < 300
                and provider_status in {"successful", "success"}
                and url):
            return {
                "success": True,
                "authorization_url": url,
                "reference": provider_reference,
                "http_status": status_code,
                "message": data.get("message", "Bank funding started"),
                "raw": data,
            }

        # A response from a money-moving POST is definitive only when the provider
        # rejected the request at the HTTP boundary.  A 2xx with an incomplete or
        # unfamiliar envelope, a retryable HTTP status, or a redirect does not prove
        # the provider failed to create the payment.  Holding the merchant reference
        # pending prevents a customer retry from creating a second bank debit.
        definitive_rejection = 400 <= status_code < 500 and status_code not in {
            408, 409, 425, 429,
        }
        if definitive_rejection:
            log.warning("mono_directpay_rejected ref=%s http=%s msg=%s",
                        reference, status_code, data.get("message"))
            return {
                "success": False,
                "reference": provider_reference,
                "http_status": status_code,
                "message": data.get("message", "Could not start bank funding"),
                "raw": data,
            }

        log.warning("mono_directpay_outcome_unknown ref=%s http=%s msg=%s",
                    reference, status_code, data.get("message"))
        return {
            "success": False,
            "pending": True,
            "reference": provider_reference,
            "http_status": status_code,
            "message": (data.get("message") or
                        "Bank funding request is processing; its outcome is not yet confirmed."),
            "raw": data,
        }
    except requests.RequestException as exc:
        # DirectPay is a money-moving POST.  A timeout/connection reset does not
        # prove that Mono rejected it: the provider may have accepted the debit
        # before the response was lost.  Callers must keep the SAME merchant
        # reference pending and wait for the webhook instead of presenting a
        # failure that invites a second charge.
        log.warning("mono_directpay_outcome_unknown ref=%s error=%s",
                    reference, type(exc).__name__)
        return {
            "success": False,
            "pending": True,
            "reference": reference,
            "message": "Bank funding request is processing; its outcome is not yet confirmed.",
        }


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------
def verify_webhook(payload: dict, signature: str) -> bool:
    """Validate a Mono webhook via the ``mono-webhook-secret`` header.

    Mono signs webhooks with a shared secret you set in the dashboard, sent as the
    header value; we constant-time compare it to MONO['WEBHOOK_SECRET']. Fails
    closed in production when no secret is set (an unsigned callback could credit a
    wallet on a funding event); dev/test accept so local webhook testing works.
    """
    secret = settings.MONO.get("WEBHOOK_SECRET", "")
    if not secret:
        return not mock_disabled_in_prod()
    # Bytes, not str: compare_digest raises TypeError on a non-ASCII str.
    return hmac.compare_digest(
        str(signature or "").encode("utf-8", "surrogatepass"),
        str(secret).encode("utf-8", "surrogatepass"))


# ---------------------------------------------------------------------------
# Diagnostics — mirrors providers.kora_diagnostics
# ---------------------------------------------------------------------------
def mono_diagnostics() -> dict:
    """Structured Mono connectivity self-test (no secrets)."""
    m = settings.MONO
    out = {"base_url": m["BASE_URL"], "secret_key_set": bool(m.get("SECRET_KEY")),
           "public_key_set": bool(m.get("PUBLIC_KEY")),
           "webhook_secret_set": bool(m.get("WEBHOOK_SECRET")), "mono_live": mono_live()}
    if not mono_live():
        out["status"] = "keys_incomplete"
        out["hint"] = "Set MONO_SECRET_KEY (test key first). Until then bank linking runs in mock mode."
        return out
    out["status"] = "configured"
    out["hint"] = ("Keys present. Verify exchange/balance/DirectPay/webhook field names against the "
                   "Mono dashboard before disabling mock.")
    return out
