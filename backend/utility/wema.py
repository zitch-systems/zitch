"""Wema / ALAT (Banking-as-a-Service) integration — Phase 1: the money rails.

Covers, mock-first:
- Wallet creation: provision a dedicated NUBAN per user via a BVN/NIN + OTP flow
  (request -> validate OTP -> fetch account details). Funds arrive by bank
  transfer; Wema exposes NO inbound-credit webhook in the specs, so credits are
  reconciled by POLLING balance / transaction history.
- Balance + transaction history (account maintenance).
- Payout: bank list, recipient name enquiry, process transfer, poll status.
- Credit wallet: push a credit into a wallet from the channel funding account.

AUTH (Azure APIM) — TWO credentials per call:
  * per-PRODUCT subscription key -> header ``Ocp-Apim-Subscription-Key``
  * channel id -> header ``x-api-key`` on most products, ``access`` on the
    credit/debit-wallet products. (Same value; different header name.)
Per-product base path under one host: sandbox ``https://apiplayground.alat.ng``;
the LIVE host differs (set WEMA_BASE_URL).

securityInfo: every MONEY-MOVEMENT call (transfer / credit / VAS) carries a
per-transaction HMAC derived from a private value chosen by Zitch and the transaction
reference. Wema echoes it with that reference to our authentication callback. The
portal requires the value to be dynamic and unique per transaction; the secret seed
itself is never sent.
Account creation / balance / name-enquiry do not use it.

Envelopes (two shapes, both handled by ``_ok``):
  * creation/acct-mgt: {message, status(bool), code, statusCode, errors[], data}
  * credit/debit:      {result, errorMessage, errorMessages[], hasError(bool), ...}

MOCK mode when unconfigured; fails closed in production (providers.mock_disabled_in_prod)
so a misconfigured deploy never fabricates an account/credit. WEMA_SIMULATION=true
serves the mock flow even in production to test a real build without live keys.

RECONCILED against the full ALAT OpenAPI spec set (see docs/wema-migration.md §Spec
reconciliation). Funding rails — wallet-creation, balance/history, payout/transfer,
credit-wallet, airtime/data, bills — have CONFIRMED-correct paths, fields, auth and
envelopes. The card + KYC rails were re-pointed to the real endpoints:
  * Card rail — moved to the real /card-management partnerCard endpoints, NUBAN-keyed
    (issue/reveal/block); no reversible freeze or top-up (report unsupported).
  * KYC rail — Wema has no standalone BVN/NIN lookup, so identity is verified by the
    name-matched account-creation flow (see the KYC section).
Still open before go-live:
  * set and rotate Zitch's private securityInfo value in each environment.
  * tx-status legends — payout status strings, and the VAS/bills CheckTransactionStatus
    INTEGER enums, are undocumented in the specs; get the code→meaning map from Wema.
  * live host (WEMA_BASE_URL) + production keys.
"""
import hashlib
import hmac
import inspect
import json
import logging
import re
import secrets
import threading
import time
from decimal import Decimal, InvalidOperation
from functools import wraps
from urllib.parse import urlsplit

import requests
from django.conf import settings

from common.http_pool import pooled_session
from common.text import mask_emails

from .providers import mock_disabled_in_prod

REQUEST_TIMEOUT = 30
log = logging.getLogger("zitch")

# Per-product base path under settings.WEMA["BASE_URL"]. Each ALAT product is a
# distinct Azure APIM path; the mounts below are confirmed against the ALAT OpenAPI
# specs (Wema API bundle).
_PATH = {
    # Each identity has its OWN product, endpoints and OTP. The code ALAT sends goes
    # to the line held on THAT identity's register (NIMC for a NIN, the BVN record
    # for a BVN) — never to the number the customer typed into Zitch.
    "wallet_nin": "/wallet-creation",        # NIN: validate + OTP to the NIN's registered phone
    "wallet_bvn": "/account-creation",       # BVN: validate + OTP to the BVN's registered phone
    "face_account": "/create-account-face",  # the documented NO-OTP route: face correlation instead
    "acct_mgt": "/ws-acct-mgt",              # balance + transaction history
    "upgrade": "/account-upgrade",           # tier upgrade + KYC/PND status read
    "credit": "/credit-wallet",              # fund a wallet from the channel account
    "debit": "/debit-wallet",                # payout / name enquiry / banks
    "airtime": "/airtime-data",              # Airtime and Data API
    "bills": "/bills-payment",               # Bills Payment API (Wallet Services)
    "remita": "/remita-payment",             # Remita Payment API
    "bnpl": "/alat-bnpl",                    # Buy-Now-Pay-Later (merchant-auth)
    "kyc": "/kyc",                           # Nigeria identity lookups (see KYC section)
    "card": "/card-management",              # Virtual Naira Card (partnerCard endpoints)
}
# Products whose channel-id header is `access` (not `x-api-key`).
_ACCESS_PRODUCTS = {"credit", "debit", "airtime", "bills", "remita"}
# Products that get the channel id under BOTH names. On 17 Nov 2026 every PayBill
# came back 409 "Authentication Failed" with `access` alone while ValidateCustomer
# (same product, same headers) passed; Wema asked whether we send the x-api-key.
# Sending it under both names lets either check find it.
_BOTH_CHANNEL_HEADERS = {"bills"}


# Configured partnership tier limits. On 20 Dec 2026 the operator restored the
# Tier 2 daily spend cap to NGN 100,000 after a live bank limit refusal. The BANK
# enforces these on the NUBAN itself, on its own tier ladder — Tier 1 = BVN or NIN,
# Tier 2 = BVN and NIN, Tier 3 = both plus address verification — which is NOT our KYC
# ladder. A transfer our tier permits can therefore still be refused at the gateway, so
# these are checked as an additional ceiling wherever we know the account's bank tier.
# None means the bank imposes no cap at that tier.
BANK_TIER_LIMITS = {
    1: {"single_inflow": Decimal("50000"), "daily_spend": Decimal("30000"),
        "max_balance": Decimal("300000")},
    2: {"single_inflow": Decimal("100000"), "daily_spend": Decimal("100000"),
        "max_balance": Decimal("500000")},
    3: {"single_inflow": None, "daily_spend": None, "max_balance": None},
}


def bank_tier_limit(tier, kind: str):
    """The bank's cap for `kind` ("single_inflow" | "daily_spend" | "max_balance") at
    `tier`, or None when unknown or uncapped. Tier 0 means we have never read the
    account's tier back, so no bank cap is asserted."""
    return (BANK_TIER_LIMITS.get(int(tier or 0)) or {}).get(kind)


def wema_live() -> bool:
    """Whether real Wema calls are made: keys configured AND simulation off.

    Simulation is checked HERE, in the gate every rail asks, rather than only where
    an unkeyed deploy decides between a mock and failing closed. It used to be the
    latter, which made WEMA_SIMULATION a no-op on the deploys most likely to set it:
    with keys present this returned True and every call went to WEMA_BASE_URL for
    real. On the sandbox host that was merely surprising; pointed at the live host it
    would move REAL MONEY while the operator believed — from the variable's name, its
    own docstring, and the runbook — that nothing could. A safety switch that silently
    does nothing is worse than no switch, because it is trusted.
    """
    if wema_simulation():
        return False
    m = settings.WEMA
    return bool(m.get("CHANNEL_ID") and (m.get("KEYS") or {}).get("wallet"))


def not_live_reasons() -> list[str]:
    """Why wema_live() is False, as fixed codes that carry no value (empty when live).

    Simulation, a missing channel id and a missing wallet key all made the
    scheduled controls print the same "not live (simulation/mock)" line, so a
    cron whose environment had drifted from the API's looked identical to a
    deliberate simulation deploy. Name the cause; never print a value.
    """
    m = settings.WEMA
    reasons = []
    if wema_simulation():
        reasons.append("simulation_on")
    if not m.get("CHANNEL_ID"):
        reasons.append("channel_id_missing")
    if not (m.get("KEYS") or {}).get("wallet"):
        reasons.append("wallet_key_missing")
    return reasons


def wema_keys_configured() -> bool:
    """Whether the credentials exist, regardless of simulation.

    Separate from wema_live() because "has keys" and "will make a real call" are now
    different questions, and diagnostics need the first to tell a simulation deploy
    apart from an unconfigured one.
    """
    m = settings.WEMA
    return bool(m.get("CHANNEL_ID") and (m.get("KEYS") or {}).get("wallet"))


def wema_simulation() -> bool:
    """WEMA_SIMULATION — serve the mock flow even in production (no real money)."""
    return bool(settings.WEMA.get("SIMULATION"))


def _mock_blocked() -> bool:
    return mock_disabled_in_prod() and not wema_simulation()


def _partnership_archive_result() -> dict | None:
    """Refuse a fresh legacy instruction before it reaches the bank or a mock.

    Archive is deliberately independent of credentials and simulation. Status
    queries, callbacks, existing OTP attempts and protective card blocks still
    need their original credentials to finish historical work.
    """
    from .providers import partnership_new_business_allowed

    if partnership_new_business_allowed():
        return None
    return {"success": False, "pending": False, "not_charged": True,
            "code": "partnership_archived",
            "message": "This service is unavailable during account migration."}


def _new_partnership_instruction(function):
    """Protect direct, admin and background callers as well as HTTP routes."""
    @wraps(function)
    def guarded(*args, **kwargs):
        blocked = _partnership_archive_result()
        return blocked if blocked is not None else function(*args, **kwargs)

    return guarded


def _new_biller_instruction(function):
    """Retain bills while independently enforcing the ledger's funding source."""
    signature = inspect.signature(function)
    @wraps(function)
    def guarded(*args, **kwargs):
        from .providers import _biller_source
        bound = signature.bind(*args, **kwargs)
        # The bank debits the bill AND its charge from the same account, and the
        # ledger row reserved that total, so the funding check is on the total.
        amount = bound.arguments["amount_naira"]
        try:
            charge = Decimal(str(bound.arguments.get("charge") or 0))
        except (InvalidOperation, ValueError):
            charge = Decimal("0")
        if charge > 0:
            amount = Decimal(str(amount)) + charge
        source, blocked = _biller_source(bound.arguments.get("reference"),
            amount=amount,
            source_account=bound.arguments.get("source_account", ""))
        if blocked is not None:
            return blocked
        bound.arguments["source_account"] = source
        return function(*bound.args, **bound.kwargs)
    return guarded


# Products this module will let the Wallet Services key authenticate BY DEFAULT.
#
# Airtime and Data are covered by our Wallet Services subscription and are listed
# here on that basis — confirmed against the tenant's own subscription, which is why
# purchases authenticate without a separate WEMA_AIRTIME_KEY. `purchase_data` posts
# under the same "airtime" product, so the one entry covers both.
#
# Worth recording what this list is NOT responsible for, because two different
# failures were blamed on it during the September airtime outage and neither was an
# entitlement problem:
#
#   * "Authentication Failed" on a purchase came from OUR side. ALAT calls our
#     authentication callback to ask whether a transaction may proceed, and
#     `_authorize_payout` was admitting bank payouts only — so every airtime purchase
#     was answered no and the bank relayed the denial to the customer. See
#     wallet/wema_callbacks.py.
#   * "You've not been profiled to use this service" came from the PartnerPayment
#     STATUS endpoint, which is a different ALAT product from the purchase endpoint
#     and is entitled separately. Selling can work while settling does not; see
#     vas_status_entitlement.
#
# The list stays deliberately narrower than what a tenant's subscription may APPEAR
# to allow. An API appearing in a product's documented list is not the same as the
# tenant being subscribed to it, so a product goes in here once the gateway has been
# seen to accept the wallet key for it, and `manage.py wema_preflight` asks the
# gateway rather than trusting the list. Explicit beats inferred, and it stays
# visible when products are later split onto their own subscriptions.
#
# One product is excluded from any fallback on purpose: the key the face-biometric
# WEB app receives travels in a URL the customer's browser loads. See _face_key.
_WALLET_COVERED = ("wallet_nin", "wallet_bvn", "acct_mgt", "credit", "debit",
                   "airtime", "bills")


def _sub_key(product: str) -> str:
    """Return only a subscription key that the ALAT product is documented to accept.

    Wallet Services covers the rails listed in _WALLET_COVERED. Every other product is
    fail-closed unless its own key is configured; cross-product fallback can mask a
    bad deployment until a real request is rejected by APIM.
    """
    keys = settings.WEMA.get("KEYS") or {}
    own = keys.get(product, "")
    if own:
        return own
    return keys.get("wallet", "") if product in _WALLET_COVERED else ""


def _product_live(product: str) -> bool:
    """Whether a channel-authenticated ALAT product may make real calls."""
    if wema_simulation():
        return False
    return bool(settings.WEMA.get("CHANNEL_ID") and _sub_key(product))


def _product_config_diag(product: str) -> dict:
    """Secret-free config flags for diagnosing product gate failures."""
    return {
        "simulation": bool(wema_simulation()),
        "has_channel": bool(settings.WEMA.get("CHANNEL_ID")),
        "has_product_key": bool((settings.WEMA.get("KEYS") or {}).get(product)),
        "has_fallback_wallet_key": bool((settings.WEMA.get("KEYS") or {}).get("wallet")),
        "product_allows_wallet_fallback": product in _WALLET_COVERED,
        "has_effective_key": bool(_sub_key(product)),
    }


def _bnpl_headers() -> dict:
    """BNPL uses merchant credentials (x-merchant-id + x-merchant-authorization-key)
    alongside its APIM subscription key — NOT the channel id the other products use."""
    m = settings.WEMA
    return {
        "Ocp-Apim-Subscription-Key": (m.get("KEYS") or {}).get("bnpl", ""),
        "x-merchant-id": m.get("BNPL_MERCHANT_ID", ""),
        "x-merchant-authorization-key": m.get("BNPL_AUTH_KEY", ""),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _headers(product: str) -> dict:
    if product == "bnpl":
        return _bnpl_headers()
    channel = settings.WEMA.get("CHANNEL_ID", "")
    channel_header = "access" if product in _ACCESS_PRODUCTS else "x-api-key"
    headers = {
        "Ocp-Apim-Subscription-Key": _sub_key(product),
        channel_header: channel,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if product in _BOTH_CHANNEL_HEADERS:
        headers["access"] = headers["x-api-key"] = channel
    return headers


def _base_url(product: str) -> str:
    product_bases = settings.WEMA.get("BASE_URLS") or {}
    return (product_bases.get(product) or settings.WEMA["BASE_URL"]).rstrip("/")


def _url(product: str, path: str) -> str:
    return f"{_base_url(product)}{_PATH[product]}{path}"


def _url_for_base(product: str, base: str, path: str) -> str:
    return f"{base.rstrip('/')}{_PATH[product]}{path}"


def _host(url: str) -> str:
    try:
        return urlsplit(str(url or "")).hostname or ""
    except ValueError:
        return ""


def connection_report() -> dict:
    """Where each Wema product's requests go from this process, with no secret in it.

    Per product: the host it calls, where its subscription key comes from ("own"
    for a product-specific variable, "wallet" for the Wallet Services fallback,
    "none"), and a keyed fingerprint of the key it sends. Fingerprints are keyed
    by the deployment secret, which the API, worker and cron share, so the same
    key prints the same fingerprint on each of them and a different key prints a
    different one.

    It exists for a failure of exactly this shape: on 14 November 2026 only the
    statement endpoint was answered with a gateway's 403 page while transfers and
    airtime went through, and no log said which host or key the statement read
    had used.
    """
    keys = settings.WEMA.get("KEYS") or {}
    report = {
        "base_host": _host(settings.WEMA.get("BASE_URL")),
        "channel_id": _fingerprint(settings.WEMA.get("CHANNEL_ID", "")),
        "wallet_key": _fingerprint(keys.get("wallet", "")),
        "products": {},
    }
    for product in _PATH:
        if product == "bnpl":  # merchant credentials, reported by nothing here
            continue
        key = _sub_key(product)
        report["products"][product] = {
            "host": _host(_base_url(product)),
            "key": "own" if keys.get(product) else ("wallet" if key else "none"),
            "key_id": _fingerprint(key),
        }
    return report


def connection_summary() -> str:
    """connection_report() as one line: base host, channel and wallet-key
    fingerprints, then product=host/key-source:fingerprint for each product."""
    report = connection_report()
    parts = [f"base={report['base_host'] or '-'}",
             f"channel={report['channel_id'] or '-'}",
             f"wallet_key={report['wallet_key'] or '-'}"]
    for product, entry in report["products"].items():
        parts.append(f"{product}={entry['host'] or '-'}/{entry['key']}:{entry['key_id'] or '-'}")
    return " ".join(parts)


_NEGATIVE_STATUS_RE = re.compile(
    r"\b(?:false|fail(?:ed|ure)?|rejected|declined|denied|unsuccessful|error)\b",
    re.I,
)


def _envelope_outcome(data: dict) -> bool | None:
    """Return explicit ALAT envelope success/failure, else ``None``.

    The gateway has several envelope shapes, but their success flags are JSON
    booleans. Python's ordinary truth coercion turns the strings ``"false"`` and
    ``"failed"`` into True, which can settle money or accept invalid customer
    details. Only literal booleans are evidence. Contradictory flags, non-boolean
    values in boolean fields, pending/error evidence, and absent evidence are all
    unknown so money paths can hold rather than guess.

    ``status`` is also used by some products for a textual transaction status.
    Explicit negative words are therefore rejection evidence, while positive
    words are deliberately left to the product-specific status classifier.
    """
    if not isinstance(data, dict):
        return None

    signals = []
    invalid = False
    for key in ("success", "successful"):
        if key not in data:
            continue
        value = data.get(key)
        if type(value) is bool:
            signals.append(value)
        else:
            invalid = True

    if "hasError" in data:
        value = data.get("hasError")
        if type(value) is bool:
            signals.append(not value)
        else:
            invalid = True

    if "status" in data:
        value = data.get("status")
        if type(value) is bool:
            signals.append(value)
        elif isinstance(value, str) and _NEGATIVE_STATUS_RE.search(value):
            signals.append(False)

    if data.get("pending") is True:
        invalid = True
    elif "pending" in data and data.get("pending") not in (None, False):
        invalid = True

    if any(data.get(key) for key in ("errors", "error", "errorMessage", "errorMessages")):
        signals.append(False)

    if invalid or (True in signals and False in signals):
        return None
    if False in signals:
        return False
    if True in signals:
        return True
    return None


def _ok(data: dict) -> bool:
    """Strict success across ALAT envelope shapes."""
    return _envelope_outcome(data) is True


# Zitch is white-labelled: the customer must never see the upstream bank's brand.
# Gateway messages are written for the bank's own channels and can name it outright
# — e.g. "Hi, Kindly download ALAT and sign in to see Wema Bank account details" —
# which would both leak the provider and push our customer into another app. Any
# message naming the provider is therefore dropped in favour of a neutral string.
# The word-boundary anchor is only at the START so "ALATbyWEMA" is caught while
# ordinary words that merely contain the letters (e.g. "escalate") are not.
# The untouched envelope is still returned as `raw` for logs and diagnostics.
_PROVIDER_BRAND = re.compile(r"\b(alat|wema)", re.I)


def _first_text(v) -> str:
    """First human-readable string out of an ALAT error field, whatever shape it took.

    The gateway is not consistent about these fields. `errors` is an array of strings
    on the account-creation ResponseModel, but ALAT is a .NET service and its
    validation failures answer with the framework's ValidationProblemDetails shape,
    where `errors` is an OBJECT keyed by field name:

        {"errors": {"accountNumber": ["The field is required."]}, "status": 400}

    Indexing that with [0] raised `KeyError: 0` and turned a routine 400 into a 500 —
    observed in production 2026-07-29, which 500'd the account callback after the
    wallet had already been provisioned. A bare string would have been just as wrong
    the other way, silently yielding a single character. Normalising by shape instead
    of assuming one keeps every caller safe from whichever the gateway sends.
    """
    if isinstance(v, str):
        return v
    if isinstance(v, dict):                      # {"field": ["msg"]} -> "msg"
        return _first_text(next(iter(v.values()), ""))
    if isinstance(v, (list, tuple)):
        return _first_text(v[0]) if v else ""
    return ""


def _msg(data: dict) -> str:
    # `errors` is the error-detail collection on the account-creation ResponseModel;
    # `errorMessage`/`errorMessages` are the credit/debit envelope's. This helper is
    # shared across both, so it reads all three (message wins when present). Every
    # field goes through _first_text because the gateway types them inconsistently —
    # see that docstring. Guards a non-dict `data` for the same reason _ok does: a
    # gateway that answers with a bare list or string must not take the process down.
    if not isinstance(data, dict):
        return "Request failed"
    text = (_first_text(data.get("message")) or _first_text(data.get("errorMessage"))
            or _first_text(data.get("errorMessages"))
            or _first_text(data.get("errors")))
    if not text or _PROVIDER_BRAND.search(text):
        return "Request failed"
    return text


#: Control characters, the newline and carriage return among them.
_LOG_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")


def _log_safe(value, limit: int = 160) -> str:
    """One field of a log line, with anything that could forge a second line removed.

    Transaction references, gateway messages and gateway status codes reach our logs
    from outside this process, and a newline or carriage return inside one writes what
    reads as its own entry — a forged "settled" line under a real reference is exactly
    the sort of thing nobody would think to disbelieve while reading a settlement
    incident. The result is bounded too, so an oversized value cannot drown the
    surrounding lines.

    The two line breaks are stripped by name before the general control-character
    pass. That is redundant for a reader — the regex below covers both — but it is the
    form static analysis recognises as sanitising, and a security alert that keeps
    reopening on a line that is already safe costs more attention than the duplication
    does.
    """
    text = str(value).replace("\r", " ").replace("\n", " ")
    return _LOG_UNSAFE.sub(" ", text)[:limit]


def _as_int(v):
    """ALAT types bills/cable ``packageId`` as int32, but our catalogue stores the
    code as a string (``CablePlan.wema_code``). Coerce to int for the wire so the
    gateway's System.Text.Json binding accepts it; leave a non-numeric value as-is so
    a misconfigured code fails visibly rather than being silently mistyped."""
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return v


def _naira(v) -> Decimal | None:
    """Parse an ALAT money value to Decimal, tolerating thousands separators and a
    currency symbol/code (history amounts can arrive as "1,000.00" or "₦1,000").
    Returns None only when genuinely unparseable — callers must treat None as
    'skip', never as zero."""
    if v is None:
        return None
    s = str(v).strip().replace(",", "").replace("₦", "").replace("NGN", "").strip()
    if not s:
        return None
    try:
        amount = Decimal(s).quantize(Decimal("0.01"))
        return amount if amount.is_finite() else None
    except (TypeError, ValueError, InvalidOperation):
        return None


#: HTTP statuses where the gateway itself failed, shed load, or could not safely
#: tell us whether a non-idempotent POST was accepted, so the body says
#: NOTHING about what the transfer processor behind it did. 429 and 5xx bodies are
#: APIM's own (`{"statusCode":429,"message":"Rate limit is exceeded..."}`), not
#: ALAT's envelope, so `_ok()` reads them as a negative envelope and every caller
#: would otherwise treat "the gateway is having a bad minute" as "the bank refused"
#: — which on a transfer means refunding a sender whose recipient was already paid.
#:
#: Raised as HTTPError (a RequestException) so they land in the same handler as a
#: timeout, which every call site in this module already has and which the money
#: paths already resolve to PENDING. HTTP 409 can mean a duplicate reference whose
#: first request already ran, and 425 explicitly says the request may be replayed;
#: neither is safe evidence for an automatic refund. Other 4xx codes are deliberate
#: exclusions: 400/401/403/404/422 mean the gateway understood the request and
#: refused it, so nothing was executed and a definitive failure is correct.
def _raise_if_ambiguous(resp: requests.Response) -> requests.Response:
    if resp.status_code in (408, 409, 425, 429) or resp.status_code >= 500:
        raise requests.HTTPError(
            f"bank gateway returned HTTP {resp.status_code}", response=resp)
    return resp


def _gateway():
    """One pooled HTTPS connection pool for the bank gateway.

    Every call here used to open a fresh connection, so a transfer paid for a TCP
    and TLS handshake to the gateway before the request itself started — on the
    critical path of the thing a customer is watching a spinner for, in the app
    and on WhatsApp alike, and again for each of the several calls one movement
    makes (transfer, then status, then balance). See common.http_pool; it never
    retries, which matters more here than anywhere else, because replaying a POST
    to a money endpoint is a duplicated payment. _raise_if_ambiguous below stays
    the only thing that decides which gateway responses may be retried at all.
    """
    return pooled_session("wema-gateway")


_GATEWAY_ROUTE_SEGMENT = re.compile(r"[A-Za-z][A-Za-z-]*(?:V\d)?")


def _gateway_route(path: str) -> str:
    """The fixed part of a gateway path, for a log line.

    Some paths end in a reference, an account number or a card token. A segment
    that is not a plain word ends the route, and no route is longer than four
    segments, so none of those is logged.
    """
    kept = []
    for segment in str(path or "").strip("/").split("/")[:4]:
        if not _GATEWAY_ROUTE_SEGMENT.fullmatch(segment):
            break
        kept.append(segment)
    return "/" + "/".join(kept)


def _url_route(path: str) -> str:
    """_gateway_route for a whole URL path, keeping the product mount whole.

    The URL path starts with the product's mount (/ws-acct-mgt), which used one
    of the four segments: on 12 December 2026 every refused statement and
    balance read logged as route=/ws-acct-mgt/api/AccountMaintenance/
    CustomerAccount, so the line could not say which of the two had failed.
    """
    path = str(path or "")
    for mount in sorted(set(_PATH.values()), key=len, reverse=True):
        if path == mount or path.startswith(mount + "/"):
            return mount + _gateway_route(path[len(mount):])
    return _gateway_route(path)


def _note_non_json(product: str, path: str, resp: requests.Response) -> requests.Response:
    """Record what the gateway sent when it was not JSON.

    Every caller parses the body next, and reports one it cannot parse as the
    gateway being unreachable. That outcome is right, and it hid the evidence: on
    14 November 2026 every statement read failed this way for hours and the log
    said only "JSONDecodeError". The status, content type and size tell a block
    page from an empty reply from a maintenance page. Nothing from the body
    itself is logged.
    """
    body = getattr(resp, "content", None)
    if not isinstance(body, (bytes, bytearray)):
        return resp
    try:
        json.loads(body)
    except ValueError:
        headers = getattr(resp, "headers", None) or {}
        # The gateway's own request id is what the bank needs to find the call
        # in its logs. Its absence says the refusal never reached the API
        # gateway: something in front of it answered.
        log.warning("wema_gateway_non_json product=%s host=%s route=%s http_status=%s "
                    "content_type=%s bytes=%d server=%s request_id=%s", product,
                    _host(_base_url(product)) or "-", _gateway_route(path),
                    resp.status_code, _log_safe(headers.get("Content-Type", ""), 60),
                    len(body), _log_safe(headers.get("Server", "") or "-", 60),
                    _gateway_request_id(headers) or "-")
    return resp


_REQUEST_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def _gateway_request_id(headers) -> str:
    """The API gateway's request id, when the response carries a well-formed one."""
    for name in ("apim-request-id", "x-ms-request-id"):
        value = (headers or {}).get(name)
        if isinstance(value, str) and _REQUEST_ID.fullmatch(value):
            return value
    return ""


def _edge_reference(headers) -> str:
    """The bank's edge trace id, for the one failure its request id never carries.

    The gateway's 504 and 502 pages arrive with no ``apim-request-id``, so
    ``request_id`` reads ``-`` and the bank is handed a timestamp and nothing
    else. Those same responses carry ``x-azure-ref``, the Azure Front Door id,
    which the bank can search. It is not a GUID, so _gateway_request_id will
    never accept it: it belongs in a field of its own rather than standing in
    for an API gateway id that was genuinely absent.

    The value comes from outside this process, so it is bounded and stripped of
    whitespace as well as control characters — one token that cannot split the
    line or push the fields after it out of view.
    """
    value = (headers or {}).get("x-azure-ref") or ""
    if not isinstance(value, str):
        return "-"
    return "".join(_log_safe(value, 120).split()) or "-"


def _get(product: str, path: str, params: dict | None = None, *,
         timeout: tuple[float, float] | None = None) -> requests.Response:
    return _note_non_json(product, path, _raise_if_ambiguous(
        _gateway().get(_url(product, path), params=params or {},
                       headers=_headers(product), timeout=timeout if timeout is not None else REQUEST_TIMEOUT)))


def _post(product: str, path: str, body: dict, params: dict | None = None, *,
          timeout: tuple[float, float] | None = None) -> requests.Response:
    return _note_non_json(product, path, _raise_if_ambiguous(
        _gateway().post(_url(product, path), json=body, params=params or {},
                        headers=_headers(product),
                        timeout=timeout if timeout is not None else REQUEST_TIMEOUT)))


# A read refused by the bank's edge with its own page (HTML, no API-gateway
# request id) never reached the API. On 16 Nov 2026 at 21:21 UTC one statement
# read came back as a 179-byte HTML 403 while the reads ten minutes before and
# after were fine, and the whole reconcile run failed and paged. One such page
# is a blip, so a READ is asked again a couple of times before it counts as
# failed. Never used for anything that moves money.
_EDGE_RETRY_DELAYS = (1.0, 3.0)


def _edge_refused(resp: requests.Response) -> bool:
    if getattr(resp, "status_code", None) != 403:
        return False
    if _gateway_request_id(getattr(resp, "headers", None) or {}):
        return False
    body = getattr(resp, "content", None)
    if not isinstance(body, (bytes, bytearray)):
        return False
    try:
        json.loads(body)
    except ValueError:
        return True
    return False


def _post_edge_retry(product: str, path: str, body: dict) -> requests.Response:
    """POST asked again when the bank's edge blocks it with its own page.

    That page is sent before the API gateway sees the request (no request id), so
    nothing ran and a replay cannot duplicate anything. Used for reads and for
    account creation - never for anything that moves money."""
    resp = _post(product, path, body)
    for delay in _EDGE_RETRY_DELAYS:
        if not _edge_refused(resp):
            return resp
        log.info("wema_edge_refused_retry route=%s wait_s=%s", _gateway_route(path), delay)
        time.sleep(delay)
        resp = _post(product, path, body)
    return resp


def _response_meta(resp: requests.Response, data) -> dict:
    """Small, secret-free diagnostics for gateway envelopes."""
    details = {
        "http_status": resp.status_code,
        "gateway_successful": data.get("successful") if isinstance(data, dict) else None,
        "gateway_status_code": data.get("statusCode") if isinstance(data, dict) else None,
        "gateway_code": data.get("code") if isinstance(data, dict) else None,
        "message": _msg(data),
    }
    request_id = _gateway_request_id(getattr(resp, "headers", {}) or {})
    if request_id:
        details["gateway_request_id"] = request_id
    return details


def _is_empty_history_response(resp: requests.Response, data: dict) -> bool:
    """Recognize ALAT's ambiguous response to a statement request."""
    if resp.status_code != 400 or not isinstance(data, dict):
        return False
    return str(_msg(data) or "").strip().rstrip(".").casefold() == "no record found"


def _fingerprint(value: str) -> str:
    """A short, non-reversible stand-in for a value too sensitive to log raw.

    KEYED, not a bare digest, and the difference matters here. One caller
    fingerprints the GATEWAY'S OWN ERROR MESSAGE — free text that has been
    observed to quote back the identifier it just rejected. An 11-digit BVN or
    NIN behind an unkeyed SHA-256 is a few CPU-hours from being recovered, so an
    unkeyed digest would leave the logs exactly as sensitive as the raw value it
    was meant to protect. Keying with the deployment secret makes the digest
    useless to anyone holding only the logs.

    Stable within a deployment, so support can still tell "the same failure
    again" from "a new one" — which is the entire reason to log anything here.

    Empty in, empty out: an absent value should read as absent, not as the
    perfectly stable fingerprint of the empty string.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    secret = (getattr(settings, "SECRET_KEY", "") or "").encode()
    if not secret:
        # No key material to key with. Still never log the value itself; a short
        # digest is a weaker correlator and a smaller target than a full one.
        return hashlib.sha256(text.encode()).hexdigest()[:8]
    return hmac.new(secret, b"zitch:wema:fingerprint:" + text.encode(),
                    hashlib.sha256).hexdigest()[:12]


def _mask_account(value: str) -> str:
    """Keep enough account-number shape for support without logging the full NUBAN."""
    s = re.sub(r"\D", "", str(value or ""))
    if len(s) <= 4:
        return "****" if s else ""
    return "*" * max(0, len(s) - 4) + s[-4:]


_LONG_DIGITS = re.compile(r"\d{6,}")


def _refusal_evidence(exc: Exception, response) -> str:
    """What the bank needs to trace a refused call, for the unreachable log line.

    A 5xx (or 408/409/425/429) is raised by _raise_if_ambiguous before
    _note_non_json can look at it, so from 10 to 12 December 2026, when every
    call to the gateway came back 502 for more than a day, the log said only
    "http_status=502": not which route, not whether the API gateway or something
    in front of it answered, and no request id to give the bank.

    Logs the route (never a reference or account segment), host, Server header,
    content type, body size and the gateway request id. For a JSON 5xx it adds
    the gateway's own message, with any run of six or more digits masked, since
    those messages are written by the gateway, not about a customer. A connection
    that never got a response logs the route alone.
    """
    request = getattr(response, "request", None) or getattr(exc, "request", None)
    url = getattr(request, "url", None) or getattr(response, "url", None) or ""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        parts = None
    fields = [f"host={(parts.hostname if parts else '') or '-'}",
              f"route={_url_route(parts.path) if parts else '/'}"]
    if response is None:
        return " " + " ".join(fields)
    headers = getattr(response, "headers", None) or {}
    body = getattr(response, "content", None)
    size = len(body) if isinstance(body, (bytes, bytearray)) else -1
    fields += [f"server={_log_safe(headers.get('Server', '') or '-', 60)}",
               f"content_type={_log_safe(headers.get('Content-Type', '') or '-', 60)}",
               f"bytes={size}",
               f"request_id={_gateway_request_id(headers) or '-'}",
               f"edge_ref={_edge_reference(headers)}"]
    status = getattr(response, "status_code", 0) or 0
    if status >= 500 and size > 0:
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if isinstance(data, dict):
            message = _LONG_DIGITS.sub("#", _msg(data))
            fields.append(f"gateway_message={_log_safe(message, 120)!r}")
    return " " + " ".join(fields)


def _unreachable(exc: Exception, *, pending: bool = False) -> dict:
    """Return a safe provider-unavailable result.

    pending is required for non-idempotent money POSTs and their status
    requeries: a timeout does not prove that the bank rejected the instruction.
    Callers must hold the debit until a later authenticated requery establishes a
    terminal outcome. Do not echo the exception to clients; request exceptions can
    contain provider URLs and customer identifiers.
    """
    diagnostic = {"error_type": type(exc).__name__}
    response = getattr(exc, "response", None)
    if response is not None:
        diagnostic["http_status"] = response.status_code
    log.warning("wema_gateway_unreachable operation_pending=%s error_type=%s http_status=%s"
                "%s", pending, type(exc).__name__, diagnostic.get("http_status"),
                _refusal_evidence(exc, response))
    return {"success": False, "pending": pending,
            "message": "Bank gateway is temporarily unavailable",
            "diagnostic": diagnostic}

def security_info_value() -> str:
    """Return the private seed used to derive per-transaction securityInfo.

    Wema does not issue this secret: Zitch chooses it. When WEMA_SECURITY_INFO is not
    set, derive a stable deployment seed from SECRET_KEY so ALAT never receives the
    blank value it rejects. Production preflight still requires an explicit secret so
    rotating Django's key cannot invalidate callbacks for transactions in flight.

    The seed itself is never sent to ALAT.
    """
    configured = (settings.WEMA.get("SECURITY_INFO", "") or "").strip()
    if configured:
        return configured
    secret = (getattr(settings, "SECRET_KEY", "") or "").encode()
    if not secret:
        return ""
    return hmac.new(secret, b"zitch:wema:security-info", hashlib.sha256).hexdigest()


def security_info_for_reference(reference: str) -> str:
    """Derive the dynamic, unique value ALAT echoes for one transaction reference."""
    seed = security_info_value()
    ref = str(reference or "").strip()
    if not seed or not ref:
        return ""
    message = f"zitch:wema:transaction:{ref}".encode()
    return hmac.new(seed.encode(), message, hashlib.sha256).hexdigest()


def _security_info(**kwargs) -> str:
    """Bind securityInfo to the transaction reference."""
    return security_info_for_reference(kwargs.get("reference", ""))


# ---------------------------------------------------------------------------
# Wallet creation (dedicated funding account) — BVN/NIN + OTP flow
# ---------------------------------------------------------------------------
def _mock_account(reference: str, name: str) -> dict:
    seed = int(hashlib.sha256(reference.encode()).hexdigest(), 16)
    return {"success": True, "mock": True,
            "account_number": "01" + f"{seed % 10**8:08d}",
            "account_name": name or "ADEYEMI WILLIAM", "bank_name": "Wema Bank (demo)",
            "reference": reference}


def _kyc_ok(data, *, allow_pending: bool = False) -> bool:
    """Creation products also use PascalCase and success/successful envelopes.

    An explicit rejection wins over a contradictory success flag. Never interpret
    the string 'false', a status code, or a nonempty object as a success boolean.
    Only upgrade acknowledgement opts into pending; ownership checks stay strict.
    """
    if not isinstance(data, dict):
        return False
    containers = [data]
    while containers:
        item = containers.pop()
        code = _ci_get(item, "code", default=None)
        if isinstance(code, str) and code.casefold() in {
            "invalidbvn", "facialvlidationfailed", "facialvalidationfailed",
            "error", "foreignnumber", "livenesscheckfailed",
        }:
            return False
        status_code = _ci_get(item, "statusCode", default=None)
        if str(status_code).isdigit() and int(status_code) >= 400:
            return False
        if isinstance(status_code, str) and status_code.casefold() in {
            "badrequest", "unauthorized", "forbidden", "notfound", "conflict",
            "unprocessableentity", "internalservererror", "badgateway",
            "serviceunavailable", "gatewaytimeout", "toomanyrequests",
        }:
            return False
        values = []
        for key in ("status", "success", "successful"):
            value = _ci_get(item, key, default=None)
            values.append(value)
            if value is False:
                return False
            if value is not None and type(value) is not bool:
                is_pending_status = (
                    allow_pending
                    and key == "status"
                    and isinstance(value, str)
                    and re.search(
                        r"\b(?:pending|processing|queued|accepted|in[ _-]?progress)\b",
                        value,
                        re.I,
                    )
                )
                if not is_pending_status:
                    return False
        if any(_ci_get(item, key) for key in ("errors", "error", "errorMessage", "errorMessages")):
            return False
        for key in ("hasError", "pending"):
            value = _ci_get(item, key, default=None)
            if allow_pending and key == "pending" and value is True:
                continue
            if value is not None and value is not False:
                return False
        containers.extend(value for key in ("data", "result", "response")
                          if isinstance(value := _ci_get(item, key), dict))
    values = [_ci_get(data, key, default=None) for key in ("status", "success", "successful")]
    return (any(value is True for value in values)
            or _ci_get(data, "hasError", default=None) is False)


def _bank_enum(data, key: str) -> str:
    """The bank's `code` or `statusCode` for a log line.

    Both are documented enums (code: InvalidBvn, ForeignNumber, Error, ...;
    statusCode: an HTTP status name or number), so only a short word or number
    is ever logged - never free text, which could carry customer details."""
    value = _ci_get(data, key, default="")
    text = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    return text if re.fullmatch(r"[A-Za-z0-9]{1,40}", text) else "-"


@_new_partnership_instruction
def create_wallet_request(phone: str, email: str, *, bvn: str = "", nin: str = "") -> dict:
    """Step 1 — request wallet creation; the bank validates the ID and sends its OTP.

    What ALAT actually does (developer portal, wallet-creation + account-creation
    products): it checks the NIN (or BVN) against the issuing register on its own
    side, and then sends an SMS OTP **to the phone number carried on that identity
    record** — the NIMC line for a NIN, the BVN line for a BVN — to capture the
    customer's consent. It is NOT a code sent to the number the customer typed into
    Zitch, and the NIN rail's code is a NIN code: the two identities have separate
    endpoints, separate tracking ids and separate registered lines.

    That distinction is the whole reason `otp_destination` is not defaulted to
    `phone` here any more. ALAT does not document an `otpDestination` field, so the
    fallback was inventing one — and every caller then told the customer to watch a
    handset that, by design, receives nothing. An empty destination means "we do not
    know the number"; say where the code went by IDENTITY (`otp_destination_kind`),
    not by guessing a number.

    Returns {success, tracking_id, otp_destination, otp_destination_kind, message}.
    Use BVN or NIN.
    """
    kind = "bvn" if bvn else "nin"
    if not wema_live():
        if _mock_blocked():
            return {"success": False, "message": "Bank account creation is not configured"}
        # No SMS leaves the building in a demo, so naming a destination would be a
        # lie in the one mode where the tester cannot check it against a handset.
        return {"success": True, "mock": True, "tracking_id": "WEMA-SIM-" + secrets.token_hex(6),
                "otp_destination": "", "otp_destination_kind": kind,
                "message": "OTP sent (demo)"}
    try:
        if bvn:
            resp = _post_edge_retry("wallet_bvn", "/api/CustomerAccount/PostPartnershipAccountCreationWithBvn",
                                    {"phoneNumber": phone, "email": email, "bvn": bvn})
        else:
            resp = _post_edge_retry("wallet_nin", "/api/CustomerAccount/GenerateWalletAccountForPartnerships/Request",
                                    {"phoneNumber": phone, "email": email, "nin": nin})
        data = resp.json()
        log.info(
            "wema_wallet_otp_request kind=%s status=%s success=%s category=%s bank_code=%s "
            "bank_status=%s request_id=%s response_keys=%s",
            kind, resp.status_code, _kyc_ok(data),
            (_face_account_diagnostic(data, resp.status_code)["failure_category"]
             if resp.status_code >= 400 else "none"),
            _bank_enum(data, "code"), _bank_enum(data, "statusCode"),
            _gateway_request_id(getattr(resp, "headers", None) or {}) or "-",
            sorted(str(key) for key in data.keys()) if isinstance(data, dict) else [],
        )
        # The documented ResponseModel has no `data` envelope, but the live gateway
        # returns the OTP tracking id (schemas B2BOTPResponseModel/B2BOnboardingResponse)
        # — look for it at the top level and under data/result so we don't depend on
        # one undocumented shape. An empty tracking_id would break OTP validation.
        containers = [data] if isinstance(data, dict) else []
        # Only walk the documented envelope wrappers, with a fixed depth.
        level = containers
        for _ in range(3):
            level = [value for item in level for key in ("data", "result", "response")
                     for value in [_ci_get(item, key)] if isinstance(value, dict)]
            containers.extend(level)
        tracking = next((_ci_get(item, "trackingId", "otpTrackingID") for item in containers
                         if _ci_get(item, "trackingId", "otpTrackingID")), "")
        tracking = tracking.strip() if isinstance(tracking, str) else ""
        if len(tracking) > 160:
            tracking = ""
        # Only ever the bank's own answer. Undocumented today, so expect "" — see
        # the docstring for why that is better than substituting the Zitch number.
        dest = next((_ci_get(item, "otpDestination") for item in containers
                     if isinstance(_ci_get(item, "otpDestination"), str)
                     and _ci_get(item, "otpDestination")), "")
        accepted = 200 <= resp.status_code < 300 and _kyc_ok(data)
        # The gateway can answer status=True with NO data envelope and no tracking id —
        # observed against sandbox 2026-07-27 for an identity already registered with
        # the partner bank, which provisions nothing and replies with a message telling
        # the customer to use the bank's own app. Reporting that as success sends the
        # client to an OTP screen it can never satisfy: validation needs the tracking
        # id, so the flow dead-ends with no recovery path. Fail closed instead, with OUR
        # wording — the gateway's message names the provider and would both break
        # white-labelling and push the customer into another app. `raw` keeps the
        # original for support.
        if accepted and not tracking:
            return {"success": False, "tracking_id": "", "otp_destination": dest,
                    "otp_destination_kind": kind, "code": "existing_customer",
                    "message": "We couldn't complete your account setup. "
                               "Please contact support.", "raw": data}
        message = _msg(data)
        transient = (not accepted and (resp.status_code >= 500 or
                     re.search(r"\b(?:internal server error|gateway unavailable)\b", message, re.I)))
        if transient:
            message = "Our bank could not start verification right now. Please try again later."
        return {"success": accepted, "tracking_id": tracking,
                "otp_destination": dest, "otp_destination_kind": kind,
                "message": message, "raw": data, "transient": bool(transient)}
    except requests.RequestException as exc:
        return {**_unreachable(exc), "transient": True}
    except ValueError:
        return {"success": False, "message": "Invalid bank response", "transient": True}


def validate_wallet_otp(phone: str, otp: str, tracking_id: str, *, bvn: bool = False) -> dict:
    """Step 2 — validate the OTP and enqueue account creation.

    ``bvn`` picks the product, and the two are not interchangeable: a NIN attempt
    validated against the BVN path is a different tracking-id namespace on a
    different APIM subscription, so it fails no matter how good the code is. The
    caller must take it from the stored attempt, never from a client claim.
    """
    if not wema_live():
        if _mock_blocked():
            return {"success": False, "message": "Bank account creation is not configured"}
        return {"success": True, "mock": True, "message": "OTP validated (demo)"}
    try:
        path = ("/api/CustomerAccount/ValidateBVNandEnqueueAccountCreation" if bvn
                else "/api/CustomerAccount/GenerateWalletAccountForPartnershipsV2/Otp")
        product = "wallet_bvn" if bvn else "wallet_nin"
        resp = _post(product, path, {
            "phoneNumber": phone, "otp": otp, "trackingId": tracking_id,
        })
        data = resp.json()
        # HTTP acceptance is not completed OTP ownership verification. Account
        # initiation may accept 202 with tracking; validation must fail closed.
        completed = (200 <= resp.status_code < 300 and resp.status_code != 202
                     and _kyc_ok(data))
        # Which field, if any, turned an otherwise positive answer down. A code
        # the bank accepted but we refused is spent, so this must be visible.
        held_by = "-"
        for item in (data, _ci_get(data, "data"), _ci_get(data, "result")):
            for key in ("message", "otpStatus", "verificationStatus"):
                value = _ci_get(item, key)
                if isinstance(value, str) and re.search(
                        r"\b(?:pending|processing|queued|in[ _-]?progress|failed|rejected|declined)\b",
                        value, re.I):
                    if completed:
                        held_by = key
                    completed = False
        log.log(
            logging.WARNING if held_by != "-" else logging.INFO,
            "wema_wallet_otp_validate kind=%s status=%s success=%s has_tracking=%s "
            "held_by=%s bank_code=%s bank_status=%s message_fingerprint=%s",
            "bvn" if bvn else "nin", resp.status_code, completed, bool(tracking_id),
            held_by, _bank_enum(data, "code"), _bank_enum(data, "statusCode"),
            _fingerprint(_msg(data)),
        )
        return {"success": completed,
                "message": _msg(data), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)
    except ValueError:
        return {"success": False, "message": "Invalid bank response"}


def resend_wallet_otp(phone: str, tracking_id: str, *, bvn: bool = False) -> dict:
    """Ask the bank to re-send the same identity's code to the same registered line.

    Worth stating because it is the step customers reach for when nothing arrives:
    a resend cannot redirect the code to the handset they are holding. It goes back
    to the number on the NIN/BVN record. When that line is unreachable the answer is
    the face route (``create_wallet_with_face``), not another resend.
    """
    if not wema_live():
        return {"success": not _mock_blocked(), "mock": True, "message": "OTP resent (demo)"}
    try:
        product = "wallet_bvn" if bvn else "wallet_nin"
        path = "/api/CustomerAccount/ResendOtpRequest/ResendOtp"
        body = {"trackingId": tracking_id, "phoneNumber": phone}
        resp = _post(product, path, body)
        # 6 Dec 2026: the BVN (account-creation) API answered this path with the
        # gateway's own 404 "Resource not found" - the operation is not
        # published there, only on the wallet-creation API that serves NIN.
        # Ask that API once; the result is logged either way so it is known
        # whether it accepts a BVN request's tracking id.
        if bvn and resp.status_code == 404:
            log.info("wema_wallet_otp_resend_bvn_unpublished retrying_on=wallet_nin")
            resp = _post("wallet_nin", path, body)
        # The spec documents ResendOtp as 200 No-Content: a bare .json() on an empty
        # body raises ValueError (not a RequestException) and would crash a genuine
        # success. Only an empty 2xx body is the documented no-content response.
        if 200 <= resp.status_code < 300 and not (resp.content or b"").strip():
            log.info(
                "wema_wallet_otp_resend kind=%s status=%s success=True empty_body=True",
                "bvn" if bvn else "nin", resp.status_code,
            )
            return {"success": True, "message": "OTP resent"}
        try:
            data = resp.json()
        except ValueError:
            return {"success": False, "message": "Invalid bank response"}
        log.info(
            "wema_wallet_otp_resend kind=%s status=%s success=%s empty_body=False",
            "bvn" if bvn else "nin", resp.status_code, _kyc_ok(data),
        )
        if resp.status_code == 404:
            # The gateway's "Resource not found" means nothing to a customer.
            # The code cannot be sent again; the face check needs no code.
            return {"success": False, "code": "resend_unavailable",
                    "message": "We couldn't send a new code just now. Enter the code you "
                               "already received, or try again later."
                               if face_verify_paused() else
                               "We couldn't send a new code just now. Use Face check "
                               "instead - it doesn't need a code - or enter the code "
                               "you already received."}
        return {"success": 200 <= resp.status_code < 300 and _kyc_ok(data),
                "message": _msg(data)}
    except requests.RequestException as exc:
        return _unreachable(exc)


def address_verify_live() -> bool:
    """Whether the bank can verify a residential address for real.

    Address verification is the Tier 3 upgrade call, so it rides the Account Upgrade
    subscription. Partnership verification stays unavailable when unkeyed;
    a document upload cannot substitute for the bank's completed check.
    """
    return _product_live("upgrade")


def tier2_upgrade_live() -> bool:
    """Whether the bank can take a Tier 2 upgrade (account + live face photo)
    for real. Same Account Upgrade subscription as Tier 3."""
    return _product_live("upgrade")


def _face_key() -> str:
    """The value ALAT's face-biometric web app expects as `x_tk`.

    It is the CHANNEL ID (the x-api-key), not an APIM subscription key. Wema
    confirmed this directly, with a sample URL whose x_tk is the same GUID shape as
    the channel id — subscription keys are 32 hex characters with no dashes, so the
    two are not interchangeable and sending the wrong one simply fails the check.

    Worth stating plainly because of where this value goes: `x_tk` travels in a URL
    the CUSTOMER'S BROWSER loads, so it is readable by the customer, their history,
    and anything with sight of the address bar. Treat the channel id as public.
    That it is only half the credential pair — every APIM call also needs
    Ocp-Apim-Subscription-Key, which never leaves our server — is what makes the
    bank's design survivable. Never put a subscription key here.
    """
    return settings.WEMA.get("CHANNEL_ID", "")


def face_verify_live() -> bool:
    """Whether the ALAT face-biometric web app can be used for real.

    Needs the channel id (what ALAT calls x_tk — see _face_key) and a base URL. It
    does NOT need a product subscription key: the web app authenticates the customer,
    not us.
    """
    if wema_simulation():
        return False
    if face_cb_mode() == "none":
        return False
    if not (_face_key() and settings.WEMA.get("FACE_VERIFY_URL")):
        return False
    # Server-to-server callbacks require the verifier IP allowlist. Browser-delivered
    # callbacks are admitted only from the exact configured HTTPS origin and are not
    # trusted on origin alone: wema_face_callback proves the returned correlation by
    # submitting it to Wema's authenticated without-OTP endpoint before changing KYC.
    if getattr(settings, "DEBUG", False) or getattr(settings, "TESTING", False):
        return True
    origins = settings.WEMA.get("FACE_CALLBACK_ORIGINS") or ()
    has_https_origin = any(str(origin).startswith("https://") for origin in origins)
    return bool(settings.WEMA.get("FACE_CALLBACK_IPS") or has_https_origin)


FACE_PAUSED_TEXT = "The face check is temporarily not available."


def face_verify_paused() -> bool:
    """The bank's own face page is out of order: say so, never open it."""
    return bool(settings.WEMA.get("FACE_PAUSED"))


#: Hostname labels that mark a verifier as non-production. Matched as WHOLE
#: dot/dash-separated labels, never as substrings: the production host is
#: ``face-verification.azurewebsites.net``, and a substring rule broad enough to
#: be useful is one "test" away from condemning it — a gate that can never go
#: green gets deleted, which is worse than one that is slightly narrow.
_NONPROD_HOST_LABELS = frozenset({
    "dev", "development", "devtest", "qa", "uat", "sit", "test", "testing",
    "sandbox", "staging", "stage", "pilot", "demo", "preprod", "preproduction",
    "nonprod", "beta",
})


def face_verify_on_nonprod_host() -> bool:
    """True while the face app points at one of ALAT's non-production verifiers.

    Separate from face_verify_live() because these hosts answer happily — they
    just do not prove anything about a real person, which makes them exactly the
    kind of thing that survives to production unnoticed. This is a go-live gate:
    a tier lifted by a verifier that decides nothing is a tier lifted on nothing.

    Replaces an earlier check that looked for ``-dev.`` alone. When Wema moved us
    to ``face-verification-pilot`` that rule stopped applying — a different
    hostname, the identical problem — and the preflight reported "live verifier"
    on a verifier that was nothing of the kind. Matching the whole family is the
    fix; matching by LABEL rather than substring is what keeps the real host able
    to pass.

    A URL with no scheme still gets classified rather than waved through:
    ``urlparse`` puts a bare host in ``path``, and a missing ``https://`` in an
    env var is precisely the config slip this gate should survive.
    """
    from urllib.parse import urlparse

    raw = (settings.WEMA.get("FACE_VERIFY_URL", "") or "").strip().lower()
    if not raw:
        # Nothing configured is not a non-production host — the face rail simply
        # is not live, which the preflight reports on its own separate line.
        return False
    parsed = urlparse(raw)
    host = parsed.hostname or parsed.path.split("/", 1)[0].split(":", 1)[0]
    labels = {part for chunk in host.split(".") for part in chunk.split("-") if part}
    return bool(labels & _NONPROD_HOST_LABELS)



def face_cb_mode() -> str:
    """Return registered, session, or none for the hosted verifier callback."""
    mode = str(settings.WEMA.get("FACE_CB_MODE") or "").strip().lower()
    if mode in {"registered", "session", "none"}:
        return mode
    return "registered" if settings.WEMA.get("FACE_INCLUDE_CALLBACK", True) else "none"


def face_verification_url(identity_type: str, identity_value: str, callback_url: str) -> str:
    """Build the customer-facing URL for ALAT's face-biometric web app.

    Query shape is the bank's: `?{bvn|nin}={value}&x_tk={key}&cb_uri={callback}`.
    On success it POSTs {success, c_id, id, id_type} to `cb_uri`.

    We pass cb_uri, never rd_uri. A redirect hands the result to whatever opened the
    page — which for WhatsApp onboarding is a browser we do not control, and for the
    app is a WebView whose navigation a determined user can drive by hand. The server
    callback is the only variant where the bank tells US the outcome directly.

    SECURITY: `x_tk` is the channel id (see _face_key), and the bank's design puts it
    in a URL the customer's browser loads — so treat the channel id as public. It is
    only half the credential pair; every APIM call also needs a subscription key,
    which never leaves our server. A subscription key must never be sent here.
    """
    from urllib.parse import quote, urlencode

    base = (settings.WEMA.get("FACE_VERIFY_URL", "") or
            "https://face-verification-pilot.azurewebsites.net").rstrip("/")
    kind = "bvn" if str(identity_type).lower() == "bvn" else "nin"
    params = {kind: identity_value, "x_tk": _face_key()}
    if face_cb_mode() != "none":
        params["cb_uri"] = callback_url
    query = urlencode(params, quote_via=quote)
    return f"{base}/?{query}"


def _face_account_diagnostic(data, http_status: int) -> dict:
    """Classify the raw bank error without retaining identity, contact data or keys.

    Customer-facing _msg intentionally hides bank-branded errors. Diagnostics must
    classify BEFORE that filter, and emit only fixed categories, never raw text.
    """
    parts = []
    stack = [data]
    for _ in range(100):
        if not stack:
            break
        value = stack.pop()
        if isinstance(value, dict):
            stack.extend(list(value.values())[:30])
        elif isinstance(value, list):
            stack.extend(value[:30])
        elif isinstance(value, str):
            parts.append(value[:2000])
    text = " ".join(parts).lower()
    category = "provider_rejected"
    if re.search(r"\b(?:already\s+exist\w*|duplicate)\b", text):
        category = "existing_customer"
    elif http_status in (401, 403) or _VAS_NOT_ENTITLED_RE.search(text):
        category = "authentication_or_entitlement"
    elif "correlation" in text and re.search(r"invalid|expired|not found|fail|required", text):
        category = "invalid_correlation"
    elif re.search(r"phone|mobile", text) and re.search(r"invalid|required|not recogni", text):
        category = "invalid_phone"
    elif re.search(r"bvn|nin|identity", text) and re.search(r"invalid|mismatch|not found", text):
        category = "invalid_identity"
    elif isinstance(data, dict) and isinstance(data.get("errors"), dict):
        category = "request_validation"
    elif http_status >= 500 or http_status in (408, 429) or re.search(
            r"\b(?:internal server error|gateway unavailable)\b", text):
        category = "gateway_unavailable"
    return {"failure_category": category, "http_status": http_status}


@_new_partnership_instruction
def create_wallet_with_face(phone: str, email: str, *, identity_type: str,
                            identity_value: str, correlation_id: str) -> dict:
    """Create a Tier-1 partnership NUBAN after Wema's hosted face check.

    This is the documented OTP alternative. The hosted verifier returns the
    correlationId to our authenticated callback; only then do we call the
    ``*-withoutOtp-v2`` account-creation endpoint. It is deliberately separate
    from ``upgrade_tier2``: this proves one BVN/NIN and creates Tier 1, while the
    Tier-2 endpoint needs both identities plus a Prembly-approved live image.
    """
    kind = "bvn" if str(identity_type).lower() == "bvn" else "nin"
    if not _product_live("face_account"):
        if _mock_blocked():
            return {"success": False,
                    "message": "Face-based account creation is not configured",
                    "account_state": "rejected", "failure_category": "unconfigured",
                    "diagnostic": _product_config_diag("face_account")}
        return {"success": True, "mock": True, "tracking_id": "mock-face"}
    if not correlation_id:
        return {"success": False, "message": "Missing face verification reference"}
    path = f"/api/partnership/tier1-{kind}-withoutOtp-v2"
    body = {
        "phoneNumber": phone,
        "email": email,
        kind: identity_value,
        "correlationId": correlation_id,
    }
    try:
        resp = _post_edge_retry("face_account", path, body)
        try:
            data = resp.json()
        except ValueError:
            log.warning("wema_face_account_failed status=%s category=invalid_response", resp.status_code)
            return {"success": False, "message": "Invalid bank response",
                    "account_state": "unknown", "failure_category": "invalid_response",
                    "http_status": resp.status_code}
        envelope = {str(key).casefold(): value for key, value in data.items()} if isinstance(data, dict) else {}
        detail = envelope.get("data")
        d = detail if isinstance(detail, dict) else {}
        # This result attests a browser-supplied c_id. Account existence proves
        # nothing about that correlation, even when accompanied by status=True.
        # Inspect the raw envelope: the customer-facing message filter can hide a
        # bank-branded duplicate error, and errors may be nested or multi-valued.
        duplicate = False
        response_values = [data]
        while response_values and not duplicate:
            value = response_values.pop()
            if isinstance(value, dict):
                response_values.extend(value.values())
            elif isinstance(value, list):
                response_values.extend(value)
            elif isinstance(value, str):
                duplicate = bool(re.search(r"\b(?:already\s+exist\w*|duplicate)\b", value, re.I))
        ok = (200 <= resp.status_code < 300 and _kyc_ok(data)
              and (detail is None or isinstance(detail, dict)) and not duplicate)
        message = _msg({key: _ci_get(data, key) for key in
                        ("message", "errorMessage", "errorMessages", "errors")})
        diagnostic = {} if ok else _face_account_diagnostic(data, resp.status_code)
        account_state = ("awaiting_callback" if ok else
                         "review_required" if duplicate else
                         "rejected" if resp.status_code in (400, 401, 403, 404, 422) else "unknown")
        if not ok:
            log.warning(
                "wema_face_account_failed status=%s category=%s bank_code=%s bank_status=%s "
                "request_id=%s message_fingerprint=%s",
                resp.status_code, diagnostic["failure_category"], _bank_enum(data, "code"),
                _bank_enum(data, "statusCode"),
                _gateway_request_id(getattr(resp, "headers", None) or {}) or "-",
                _fingerprint(message),
            )
        return {
            "success": ok,
            "message": message,
            "tracking_id": str(_ci_get(d, "trackingId") or ""),
            "account_status": str(_ci_get(d, "accountGenerationStatus") or ""),
            "account_state": account_state,
            "http_status": resp.status_code,
            **diagnostic,
            "raw": data,
        }
    except (requests.RequestException, ValueError) as exc:
        response = getattr(exc, "response", None)
        log.warning("wema_face_account_failed category=gateway_unavailable error_type=%s "
                    "http_status=%s request_id=%s host=%s",
                    type(exc).__name__, getattr(response, "status_code", None),
                    _gateway_request_id(getattr(response, "headers", None) or {}) or "-",
                    _host(_url("face_account", path)))
        return {"success": False, "message": "Bank gateway unavailable",
                "account_state": "unknown", "failure_category": "gateway_unavailable"}


def _ci_get(mapping, *names, default=""):
    if not isinstance(mapping, dict):
        return default
    lowered = {str(k).casefold(): v for k, v in mapping.items()}
    for name in names:
        value = lowered.get(str(name).casefold())
        if value not in (None, ""):
            return value
    return default


def _find_account_payload(value):
    if isinstance(value, dict):
        number = _ci_get(value, "accountNumber", "account_number", "nuban",
                         "walletAccountNumber", "accountNo", "account")
        if number:
            return value
        for key in ("data", "result", "response", "customer", "account", "accounts"):
            found = _find_account_payload(value.get(key))
            if found:
                return found
    if isinstance(value, list):
        for item in value:
            found = _find_account_payload(item)
            if found:
                return found
    return {}


def get_account_details(phone: str, *, bvn: bool = False) -> dict:
    """Step 3 — fetch the created account (poll until accountNumber is populated).

    The same Partnership account can be opened through three products: BVN OTP
    (account-creation), NIN OTP (wallet-creation) and the hosted face check
    (create-account-face). Each product's lookup only sees what that product
    opened, so asking one product missed accounts the others created: the face
    route reported "customer already exists" while the BVN lookup said "not
    found". Ask each live product, the customer's own route first, and return
    the first that holds an account. Absence requires a clear answer on every lookup.
    """
    if not wema_live():
        if _mock_blocked():
            return {"success": False, "message": "Bank account creation is not configured"}
        return _mock_account(f"phone:{phone}", "")
    order = (("wallet_bvn", "face_account", "wallet_nin") if bvn
             else ("wallet_nin", "face_account", "wallet_bvn"))
    misses = []
    for product in order:
        if product != order[0] and not _product_live(product):
            continue
        result = _get_account_details_from(product, phone)
        misses.append(result)
        if result.get("success") and result.get("account_number"):
            if product != order[0]:
                log.info("wema_account_details_found_via product=%s", product)
            return result
    return _account_lookup_miss(misses)


def _account_lookup_miss(results):
    # The operator recovery command and face callback use "not_found" to
    # permit a fresh account request. One incomplete read must block it.
    for result in results:
        if (result.get("account_lookup_state") != "not_found"
                or result.get("account_number") or result.get("mock")):
            return {**result, "account_lookup_state": "unknown"}
    return results[0]


def _safe_bank_text(text: str) -> str:
    """The bank's refusal wording for a log line, with digits and addresses masked.

    Word by word, because the face page's result can come from anyone: the pattern
    this used for addresses started again at every letter, and one 64 KB word held
    the whole service for seven seconds."""
    words = _LOG_UNSAFE.sub(" ", str(text or "")).split()
    text = " ".join("[email]" if "@" in word else word for word in words)
    return re.sub(r"\d", "#", text)[:120].strip() or "-"


def _phone_form(phone: str) -> str:
    """Which spelling of a number was sent ("local", "intl", "plus", "other"), for logs."""
    text = str(phone or "").strip()
    digits = re.sub(r"\D", "", text)
    if text.startswith("+"):
        return "plus"
    if len(digits) == 11 and digits.startswith("0"):
        return "local"
    if len(digits) == 13 and digits.startswith("234"):
        return "intl"
    return "other"


def _lookup_phone_spellings(phone: str) -> list[str]:
    """Every spelling of a Nigerian number the bank may have filed an account under.

    The account is filed under the number in the bank's own spelling, and the bank
    writes it in the local 11-digit form ("08031234567") in its callbacks, while
    WhatsApp customers are held as "2348031234567". On 2 Dec 2026 a customer's
    account was created (the bank's callback said so) yet every lookup by the
    stored number answered 400. Ask in the local form first, then as stored, then
    in the international form; each ask is a read, so asking again is harmless."""
    digits = re.sub(r"\D", "", str(phone or ""))
    spellings = []
    if len(digits) == 13 and digits.startswith("234"):
        spellings.append("0" + digits[3:])
    elif len(digits) == 11 and digits.startswith("0"):
        spellings.append(digits)
    spellings.append(str(phone or "").strip())
    if len(digits) == 11 and digits.startswith("0"):
        spellings.append("234" + digits[1:])
    elif len(digits) == 13 and digits.startswith("234"):
        spellings.append(digits)
    seen = []
    for value in spellings:
        if value and value not in seen:
            seen.append(value)
    return seen or [str(phone or "")]


def _get_account_details_from(product: str, phone: str) -> dict:
    misses = []
    for spelling in _lookup_phone_spellings(phone):
        result = _get_account_details_once(product, spelling)
        misses.append(result)
        if result.get("success") and result.get("account_number"):
            if spelling != phone:
                log.info("wema_account_details_found_by_spelling product=%s", product)
            return result
        if (result.get("diagnostic") or {}).get("error_type"):
            break  # the gateway did not answer; asking again in another spelling won't help
    return _account_lookup_miss(misses)


def _get_account_details_once(product: str, phone: str) -> dict:
    try:
        resp = _get(product, "/api/CustomerAccount/GetPartnershipAccountDetails",
                    {"phoneNumber": phone})
        try:
            data = resp.json()
        except ValueError:
            log.warning("wema_account_details_bad_json product=%s status=%s",
                        product, resp.status_code)
            return {"success": False, "message": "Invalid bank response"}
        d = _find_account_payload(data)
        num = str(_ci_get(d, "accountNumber", "account_number", "nuban",
                          "walletAccountNumber", "accountNo", "account") or "").strip()
        account_name = str(_ci_get(d, "accountName", "account_name", "nubanName") or "").strip()
        if not account_name:
            account_name = " ".join(str(x).strip() for x in (
                _ci_get(d, "firstName", "firstname"),
                _ci_get(d, "lastName", "lastname"),
            ) if str(x or "").strip()).strip()
        envelope_ok = 200 <= resp.status_code < 300 and _kyc_ok(data)
        log.info("wema_account_details_read product=%s status=%s envelope_keys=%s has_account=%s "
                 "phone_form=%s bank_code=%s bank_status=%s bank_message=%s",
                 product, resp.status_code,
                 sorted(str(k) for k in data.keys()) if isinstance(data, dict) else type(data).__name__,
                 bool(num), _phone_form(phone), _bank_enum(data, "code"),
                 _bank_enum(data, "statusCode"),
                 _safe_bank_text(_msg(data)) if not num else "-")
        # An empty/malformed success is not evidence that a retry is safe.
        not_found = (envelope_ok and not num and isinstance(_ci_get(data, "data"), dict)
                     and not _ci_get(data, "errors", "error")
                     and _msg(data).strip().casefold().rstrip(".") == "account details not found")
        return {"success": envelope_ok and bool(num), "account_number": num,
                "http_status": resp.status_code,
                "account_lookup_state": "found" if envelope_ok and num else "not_found" if not_found else "unknown",
                "account_name": account_name, "bank_name": "Wema Bank",
                "email": _ci_get(d, "email", "emailAddress"), "message": _msg(data), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def lift_debit_restriction(account_number: str, *, bvn: bool | None = None,
                             place: bool = False) -> dict:
    """Lift (or place) the Post-No-Debit hold on a provisioned NUBAN.

    ``bvn=True/False`` selects the known creation product.  ``None`` is used by
    callbacks/reconciliation, where the original identity rail is no longer
    available: try both account-creation products and accept only an authenticated
    success. LiftPnd is idempotent, so this safely repairs accounts that were
    previously retried against the wrong product.

    When no product lifts a hold, an authenticated account-status read showing
    an ACTIVE account with no restriction also counts (``already_clear``): there
    was no hold to lift. ``attempts`` lists every product's answer for logs."""
    if not wema_live():
        return {"success": not _mock_blocked(), "mock": True}

    products = (("wallet_bvn", "wallet_nin") if bvn is None else
                (("wallet_bvn",) if bvn else ("wallet_nin",)))
    # An account opened by the hosted face check belongs to that product.
    products = products + ("face_account",)
    results = []
    for product in products:
        if product == "face_account" and not _product_live(product):
            continue
        try:
            response = _post(product, "/api/CustomerAccount/PartnerDebitRestrictionManagement",
                             {"pndType": "PlacePnd" if place else "LiftPnd",
                              "accountNumber": account_number})
            data = response.json()
            result = {"success": (200 <= response.status_code < 300
                                  and response.status_code != 202 and _ok(data)),
                      "message": _msg(data), "raw": data,
                      "product": product, "http_status": response.status_code}
        except (requests.RequestException, ValueError) as exc:
            result = _unreachable(exc)
            result["product"] = product
            result["unreachable"] = True
        results.append(result)
        if result["success"]:
            if not place:
                _clear_debit_refusal(account_number)
            result["attempts"] = _pnd_attempts(results)
            return result

    attempts = _pnd_attempts(results)
    # On the live gateway (2026-11-13) only the BVN product answered this
    # operation; the NIN and face products returned the gateway's own 404
    # "Resource not found", which says nothing about the account. Report the
    # bank's real reason rather than whichever product happened to be asked last.
    answered = [r for r in results if not r.get("unreachable")]
    informative = [r for r in answered
                   if "resource not found" not in str(r.get("message") or "").casefold()]
    last = dict((informative or answered or results or
                 [{"success": False, "message": "Request failed"}])[-1])
    last["attempts"] = attempts

    # No product lifted a hold. That is also what the bank answers when there is
    # no hold to lift ("Request to lift pnd on this account is not permitted",
    # observed 2026-11-13 on an ACTIVE, unrestricted face-opened account), so ask
    # the bank whether the account is restricted at all. A readable balance proves
    # only that an account exists, so it is not asked; only an authenticated
    # account-status read saying ACTIVE with no restriction counts. Skipped when
    # the gateway never answered, and while a debit refusal is on record (below).
    if not place and answered:
        if _debit_refusal_recorded(account_number):
            last["debit_refused_recently"] = True
            return last
        status = get_kyc_status(account_number)
        if _restriction_clear(status):
            evidence = {"account_status": str(status.get("account_status") or "").strip(),
                        "restriction_status": str(status.get("restriction_status") or "")}
            log.info("wema_pnd_already_clear account=%s attempts=%s evidence=%s",
                     _mask_account(account_number), describe_pnd_attempts(attempts), evidence)
            return {"success": True, "already_clear": True,
                    "message": "No debit restriction is registered",
                    "product": "upgrade", "attempts": attempts, "evidence": evidence}
    return last


def _pnd_attempts(results: list) -> list:
    """Each product's answer to a PND request, without the raw envelope."""
    return [{"product": r.get("product", ""), "http_status": r.get("http_status"),
             "message": str(r.get("message") or ""), "unreachable": bool(r.get("unreachable"))}
            for r in results]


def describe_pnd_attempts(attempts) -> str:
    """One log-safe line: product:http_status:message per attempt, digits masked."""
    parts = []
    for a in attempts or ():
        if not isinstance(a, dict):
            continue
        message = re.sub(r"\d{4,}", "#", str(a.get("message") or ""))
        status = "unreachable" if a.get("unreachable") else a.get("http_status")
        parts.append(f"{a.get('product', '')}:{status}:{_log_safe(message, 80)}")
    return "|".join(parts) or "none"


def _restriction_clear(status) -> bool:
    """Whether an account-status read says the NUBAN can be debited.

    Requires an authenticated, non-mock read of an ACTIVE account whose
    restriction field says there is none. The bank reports "no restriction" as
    a BLANK value (the core-banking freeze code is a space when no freeze is
    held; a debit freeze is a letter such as "D"), so blank counts only when the
    bank actually sent the field. A missing field is not evidence of anything.
    """
    if not isinstance(status, dict) or status.get("success") is not True or status.get("mock"):
        return False
    if str(status.get("account_status") or "").strip().casefold() != "active":
        return False
    restriction = status.get("restriction_status")
    if not isinstance(restriction, str):
        return False
    text = restriction.strip().casefold()
    if text == "none":
        return True
    return text == "" and status.get("restriction_reported") is True


# A bank that refuses a debit for a restriction outranks a status read that said
# there was none. While such a refusal is on record the status read is not
# trusted for that account: otherwise every retry would debit, be refused and be
# refunded. A genuine lift clears it; otherwise it expires and is asked again.
_DEBIT_REFUSAL_TTL = 24 * 3600


def _debit_refusal_key(account_number: str) -> str:
    return "wema:debit-refused:" + _fingerprint(account_number)


# The marker saves the customer a debit-and-refund round trip; it is not what
# keeps money safe (the bank refuses the debit and the ledger refunds it). So a
# cache outage must never fail a payout check: reads fail open, writes are logged.
def record_debit_refusal(account_number: str) -> None:
    """Remember that the bank refused a debit from this NUBAN for a restriction."""
    from django.core.cache import cache

    if not account_number:
        return
    try:
        cache.set(_debit_refusal_key(account_number), True, _DEBIT_REFUSAL_TTL)
    except Exception:                                    # noqa: BLE001 — see above
        log.warning("wema_debit_refusal_not_recorded account=%s",
                    _mask_account(account_number), exc_info=True)


def _debit_refusal_recorded(account_number: str) -> bool:
    from django.core.cache import cache

    if not account_number:
        return False
    try:
        return bool(cache.get(_debit_refusal_key(account_number)))
    except Exception:                                    # noqa: BLE001 — see above
        log.warning("wema_debit_refusal_unreadable account=%s",
                    _mask_account(account_number), exc_info=True)
        return False


def _clear_debit_refusal(account_number: str) -> None:
    from django.core.cache import cache

    if not account_number:
        return
    try:
        cache.delete(_debit_refusal_key(account_number))
    except Exception:                                    # noqa: BLE001 — see above
        log.warning("wema_debit_refusal_not_cleared account=%s",
                    _mask_account(account_number), exc_info=True)


# Only a hold on the PAYING account: a recipient-side restriction ("Beneficiary
# account is restricted") must not block the sender's future transfers.
_DEBIT_RESTRICTION_RE = re.compile(
    r"\bpnd\b|post[\s_-]*no[\s_-]*debit|\bdebit[\s_-]*(?:freeze|frozen|restrict\w*)"
    r"|\b(?:source|debit|sender'?s?|originator)[\s_-]+account\b[^.]{0,40}"
    r"\b(?:restricted|frozen|freeze|on hold)\b",
    re.I,
)


def is_debit_restriction_message(message) -> bool:
    """Whether a bank refusal blames a hold on the paying account."""
    return bool(_DEBIT_RESTRICTION_RE.search(str(message or "")))


def get_kyc_status(account_number: str) -> dict:
    """Read a partnership NUBAN's KYC/tier + restriction state from the ALAT
    Account-Upgrade product (partner-account-kyc-status). Read-only — used to
    reconcile the account's real tier / PND state with our records.

    Returns {success, tier, account_status, restriction_status,
    address_verification, name}."""
    if not _product_live("upgrade"):
        if _mock_blocked():
            return {"success": False, "message": "Account services are not configured",
                    "diagnostic": _product_config_diag("upgrade")}
        return {"success": True, "mock": True, "tier": "", "restriction_status": ""}
    try:
        response = _get("upgrade", "/api/partnership/partner-account-kyc-status",
                        {"accountNumber": account_number})
        if not 200 <= response.status_code < 300 or response.status_code == 202:
            return {"success": False, "message": "Bank verification status is unavailable"}
        data = response.json()
        if not isinstance(data, dict):
            return {"success": False, "message": "Invalid bank verification status"}
        d = data.get("data", {}) or {}
        if not isinstance(d, dict):
            return {"success": False, "message": "Invalid bank verification status"}
        success = _kyc_ok(data) and bool(d)
        if success:
            # Display evidence only. Never use this snapshot to grant a tier.
            try:
                from wallet.tier_snapshot import remember_tier
                remember_tier(account_number, d.get("accountTier"))
            except Exception:  # A cache outage must not change the bank response.
                log.warning("wema_tier_snapshot_unavailable")
        return {"success": success, "tier": d.get("accountTier", ""),
                "account_status": d.get("accountStatus", ""),
                "restriction_status": d.get("restrictionStatus", ""),
                # Blank is how the bank says "no restriction"; absent says nothing.
                "restriction_reported": isinstance(d.get("restrictionStatus"), str),
                "address_verification": d.get("addressVerificationStatus", ""),
                "name": d.get("accountName", ""), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)
    except ValueError:
        return {"success": False, "message": "Invalid bank verification status"}


def _residential_address(address) -> dict:
    """Map a free-form/partial address into ALAT's residentialAddress object. Accepts a
    string (used as fullAddress) or a dict of the known fields."""
    fields = ("buildingNumber", "apartment", "street", "city", "town", "state", "lga",
              "lcda", "landmark", "additionalInformation", "country", "fullAddress", "postalCode")
    if not isinstance(address, dict):
        return {"fullAddress": str(address or ""), "country": "Nigeria"}
    out = {k: address.get(k, "") for k in fields}
    if not out.get("country"):
        out["country"] = "Nigeria"
    if not out.get("fullAddress"):
        out["fullAddress"] = " ".join(v for v in (address.get("street"), address.get("city"),
                                                  address.get("state")) if v)
    return out


def _upgrade_response(resp) -> dict:
    try:
        data = resp.json()
    except ValueError:
        if resp.status_code == 202:
            return {"success": False, "pending": True, "message": "Bank verification is pending"}
        raise
    accepted = 200 <= resp.status_code < 300 and _kyc_ok(data, allow_pending=True)
    # A successful request can mean the bank merely queued its verification.
    # Preserve that distinction before any caller changes KYC flags or limits.
    pending = resp.status_code == 202
    rejected = False
    containers = [data]
    for item in containers:
        if not isinstance(item, dict):
            continue
        containers.extend(value for key in ("data", "result", "response")
                          if isinstance(value := _ci_get(item, key), dict))
        pending = pending or _ci_get(item, "pending") is True
        for key in ("status", "verificationStatus", "addressVerificationStatus", "message"):
            value = _ci_get(item, key)
            if key != "message" and (value is False or isinstance(value, str) and value.casefold() in
                    {"false", "failed", "rejected", "declined", "unsuccessful", "not verified"}):
                rejected = True
            if isinstance(value, str) and re.search(
                    r"\b(pending|processing|queued|initiated|submitted|accepted|scheduled|awaiting|in[ _-]?progress)\b",
                    value, re.I):
                pending = True
    return {"success": accepted and not pending and not rejected and _kyc_ok(data),
            "pending": bool(pending and not rejected and accepted),
            "message": _msg(data), "raw": data}


#: The one route a Tier 2 upgrade is sent to. Named once so the route check below
#: cannot drift from the call it is there to check.
TIER2_UPGRADE_PATH = "/api/partnership/partner-account-upgrade-tier2"

#: How long the bank's answer to a Tier 2 upgrade is waited for in the background.
#: From 20 to 26 December 2026 all six sent at sign-up were cut off at
#: REQUEST_TIMEOUT, so the bank's yes, or its reason for a no, was never seen.
TIER2_ANSWER_TIMEOUT = (10, 180)


@_new_partnership_instruction
def upgrade_tier2(account_number: str, *, bvn: str = "", nin: str = "", live_image: str = "",
                  late=None) -> dict:
    """Upgrade a partnership NUBAN to Tier 2 at the bank (partner-account-upgrade-tier2
    {accountNumber, nin, bvn, liveImageOfFace}).

    Best-effort sync of the account's BANK-side tier (and thus its NUBAN limits) when
    the user completes the matching Zitch KYC step — it does NOT change Zitch's own tier
    policy. Fails soft in production when unkeyed.

    With ``late``, the caller still waits REQUEST_TIMEOUT at most and then gets
    ``pending``; the one request stays open on its own thread for up to
    TIER2_ANSWER_TIMEOUT, and ``late(result)`` is called there. It is never sent twice."""
    if not _product_live("upgrade"):
        return {"success": not _mock_blocked(), "mock": True}
    body = {"accountNumber": account_number, "nin": nin, "bvn": bvn,
            "liveImageOfFace": live_image}
    if late is None:
        return _send_tier2(body)
    guard, answered, state = threading.Lock(), threading.Event(), {"left": False}

    def run():
        try:
            result = _send_tier2(body, timeout=TIER2_ANSWER_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - it may be with the bank: the read-back decides
            result = _unreachable(exc, pending=True)
        with guard:
            state["result"] = result
            answered.set()
            left = state["left"]
        if left:
            late(result)

    threading.Thread(target=run, name="wema-tier2", daemon=True).start()
    answered.wait(REQUEST_TIMEOUT)
    with guard:
        if "result" in state:
            return state["result"]
        state["left"] = True
    log.info("wema_tier2_answer_slow waited=%s", REQUEST_TIMEOUT)
    return {"success": False, "pending": True, "message": "Bank verification is pending"}


def _send_tier2(body: dict, **options) -> dict:
    try:
        resp = _post("upgrade", TIER2_UPGRADE_PATH, body, **options)
        log.info("wema_tier2_response http_status=%s gateway_id=%s", getattr(resp, "status_code", None),
                 _gateway_request_id(getattr(resp, "headers", None)) or "-")
        return _upgrade_response(resp)
    except requests.RequestException as exc:
        # A read timeout means the bank has the request and may still upgrade
        # the account (it often takes longer than our timeout): that is not a
        # refusal. Only a request that never left counts as a failure.
        sent = isinstance(exc, requests.ReadTimeout)
        return _unreachable(exc, pending=sent)
    except ValueError:
        return {"success": False, "message": "Invalid bank response"}


#: How long the route check waits. Shorter than TIER2_ANSWER_TIMEOUT on purpose:
#: the only question is whether the bank's service answers at all, and an operator
#: is sitting in front of a page while it does.
TIER2_PROBE_TIMEOUT = (10, 60)


def _answered_by(response) -> str:
    """Who sent this answer. The bank's own service answers in JSON, whatever it
    thinks of the request; the gateway in front of it refuses with a page of its
    own, which is how the Tier 2 outage looks from here."""
    if response is None:
        return "nothing"
    try:
        data = response.json()
    except (ValueError, TypeError, AttributeError):
        return "gateway"
    return "service" if isinstance(data, (dict, list)) else "gateway"


@_new_partnership_instruction
def tier2_route_probe() -> dict:
    """Ask the Tier 2 upgrade route to answer, with nothing in the request to act on.

    From 20 December 2026 every Tier 2 upgrade came back as the gateway's own page
    after two minutes, so the request never reached the bank's Tier 2 service.
    Nothing else Zitch calls is on that route: the hourly tier read is a GET on the
    same product and keeps answering, so it cannot say whether the upgrade itself is
    back. Only a customer's live face could, which means waiting for a customer and
    spending their time on a route that may still be down.

    So this sends the one request with every field empty. There is no account number,
    no BVN, no NIN and no face in it, so the bank has nothing to upgrade and nobody
    to upgrade it for. That leaves two answers, and they are the two worth telling
    apart: its service refusing an empty request, which means the route is back, or
    the gateway's page again, which means it is not.
    """
    if not _product_live("upgrade"):
        return {"asked": False, "route_live": False,
                "verdict": "The Account Upgrade product is not keyed on this deploy, "
                           "so nothing was sent to the bank.",
                "diagnostic": _product_config_diag("upgrade")}
    started = time.monotonic()
    error = ""
    try:
        response = _post("upgrade", TIER2_UPGRADE_PATH,
                         {"accountNumber": "", "nin": "", "bvn": "", "liveImageOfFace": ""},
                         timeout=TIER2_PROBE_TIMEOUT)
    except requests.RequestException as exc:
        response = getattr(exc, "response", None)
        error = type(exc).__name__
    seconds = round(time.monotonic() - started, 1)
    status = getattr(response, "status_code", None)
    source = _answered_by(response)
    # The gateway refuses an unauthenticated or unknown route in JSON of its own, so
    # a reply alone does not mean the Tier 2 service saw the request. Those answers
    # name a different problem, on our side of the line, and must not read as "working".
    turned_back = status in (401, 403, 404)
    if turned_back:
        source = "gateway"
    live = source == "service"
    message = ""
    if live:
        try:
            message = _msg(response.json())
        except (ValueError, TypeError, AttributeError):
            message = ""
    if live:
        verdict = ("The bank's Tier 2 service answered, so the route is working again. "
                   "It refused this empty request, which is the answer to expect: there "
                   "was nothing in it to upgrade. A real Tier 2 check can be tried.")
    elif turned_back:
        verdict = (f"The gateway turned the request back with {status} before the Tier 2 "
                   "service saw it. That is not the outage customers are hitting: it is "
                   "this deploy's Account Upgrade key or route. Check the preflight above.")
    elif source == "gateway":
        verdict = ("The bank's gateway answered with a page of its own instead of passing "
                   "the request on, so its Tier 2 service never saw this request. This is "
                   "the same failure customers are getting.")
    else:
        verdict = (f"No answer at all within {seconds} seconds. This is the same failure "
                   "customers are getting.")
    log.info("wema_tier2_route_probe route_live=%s answered_by=%s http_status=%s seconds=%s "
             "error_type=%s", live, source, status, seconds, error or "-")
    return {"asked": True, "route_live": live, "answered_by": source,
            "http_status": status, "seconds": seconds,
            "error_type": error, "bank_message": message, "verdict": verdict}


@_new_partnership_instruction
def upgrade_tier3(account_number: str, address) -> dict:
    """Upgrade a partnership NUBAN to Tier 3 at the bank via address verification
    (partner-account-upgrade-tier3 {residentialAddress{...}, accountNumber}). Best-effort
    bank-side sync (see upgrade_tier2)."""
    if not _product_live("upgrade"):
        return {"success": not _mock_blocked(), "mock": True}
    try:
        resp = _post("upgrade", "/api/partnership/partner-account-upgrade-tier3",
                     {"accountNumber": account_number,
                      "residentialAddress": _residential_address(address)})
        return _upgrade_response(resp)
    except requests.ReadTimeout as exc:
        # It may be with the bank: its address webhook or read-back decides.
        return _unreachable(exc, pending=True)
    except requests.RequestException as exc:
        return _unreachable(exc)
    except ValueError:
        return {"success": False, "message": "Invalid bank response"}


# ---------------------------------------------------------------------------
# Account maintenance — balance + history (credit detection is by polling)
# ---------------------------------------------------------------------------
def get_balance(account_number: str) -> dict:
    if not _product_live("acct_mgt"):
        if _mock_blocked():
            return {"success": False, "message": "Account services are not configured",
                    "diagnostic": _product_config_diag("acct_mgt")}
        return {"success": True, "mock": True, "balance_naira": Decimal("0.00")}
    try:
        resp = _get("acct_mgt",
                    f"/api/AccountMaintenance/CustomerAccount/GetAccountV2/accountNumber/{account_number}")
        try:
            data = resp.json()
        except ValueError:
            return {"success": False, "balance_naira": None,
                    "message": "Invalid bank response",
                    "diagnostic": {"http_status": resp.status_code}}
        if not isinstance(data, dict):
            return {"success": False, "balance_naira": None,
                    "message": "Request failed", "diagnostic": _response_meta(resp, data),
                    "raw": data}
        r = data.get("result")
        if not isinstance(r, dict):
            r = {}
        # GetAccountV2 uses the account-maintenance envelope {result, successful,
        # message} — no status/hasError — so _ok() alone would report every valid
        # read as a failure (same envelope handled in get_transactions).
        balance = _naira(r.get("availableBalance"))
        ok = 200 <= resp.status_code < 300 and _ok(data) and balance is not None
        return {"success": ok, "balance_naira": balance if ok else None,
                "wallet_status": r.get("walletStatus", ""), "message": _msg(data),
                "diagnostic": _response_meta(resp, data), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def check_pool_account_balance(account_number: str) -> dict:
    """Read the channel's bill-payment pool and require an exact account match."""
    configured = str(settings.WEMA.get("SOURCE_ACCOUNT") or "").strip()
    if (not re.fullmatch(r"[0-9]{10}", configured) or account_number != configured
            or not _product_live("bills")):
        return {"success": False, "balance_naira": None, "message": "Pool balance is not configured"}
    try:
        # Wema's Bills Payment spec accepts no account parameter. Because no
        # account goes in the request, an unlabelled amount is not proof of funds
        # in the specific settlement account configured by the operator.
        resp = _get("bills", "/api/PartnerPayment/CheckPoolAccountBalance")
        try:
            data = resp.json()
        except ValueError:
            data = None
        envelope = data if isinstance(data, dict) else {}
        details = envelope.get("result", envelope.get("data", envelope))
        details = details if isinstance(details, dict) else {}
        reported = [str(details[field]).strip() for field in ("poolAccountNumber", "accountNumber", "walletNumber")
                    if details.get(field) is not None]
        matches = bool(reported and all(number == configured for number in reported))
        balance = _naira(details.get("availableBalance"))
        ok = bool(200 <= resp.status_code < 300 and _ok(envelope) and matches and balance is not None)
        return {"success": ok, "balance_naira": balance if ok else None,
                "account_number_returned": bool(reported), "account_matches": matches,
                "available_balance_returned": balance is not None,
                "message": _msg(envelope), "diagnostic": _response_meta(resp, data), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def get_source_account_balance(account_number: str) -> dict:
    """Keep the existing balance read, falling back to the matched pool only."""
    result = get_balance(account_number)
    if not result.get("success") and (result.get("diagnostic") or {}).get("http_status") == 400:
        pool = check_pool_account_balance(account_number)
        if pool.get("success"):
            return pool
    return result


def _history_is_incomplete(containers: list[dict], row_count: int) -> bool:
    """Reject pagination/truncation that the duration-only contract cannot drain.

    ALAT documents a complete result[] for the requested from/to interval, with
    no page or cursor input. Never acknowledge just one page as full coverage.
    """
    for container in containers:
        for key, value in container.items():
            name = str(key).replace("_", "").replace("-", "").casefold()
            if name in {"hasmore", "hasnextpage", "truncated", "istruncated"}:
                if value is True or str(value).strip().casefold() in {"true", "1"}:
                    return True
            elif name in {"next", "nextpage", "nextcursor", "nextlink", "continuationtoken"}:
                if value not in (None, "", False, 0):
                    return True
            elif name in {"total", "totalcount", "totalrecords", "totalitems", "totalpages", "pagecount"}:
                try:
                    total = int(value)
                except (TypeError, ValueError):
                    return True
                limit = 1 if name in {"totalpages", "pagecount"} else row_count
                if total > limit:
                    return True
            elif name == "complete" and value is False:
                return True
            elif name in {"pagination", "paging", "metadata", "meta"} and isinstance(value, dict):
                if _history_is_incomplete([value], row_count):
                    return True
    return False


# Which rows a statement holds depends on how its `to` is written, and the bank
# does not document it. Production, 13-14 November 2026:
#   - `to` as today's bare date stopped at the previous midnight: the first row
#     changed at 00:00 WAT exactly, before that night's transfer was sent;
#   - `to` as tomorrow's date was accepted and still ended on yesterday's rows,
#     while the bank's balance already held that morning's deposit.
# So no one spelling is assumed. A day can be asked for several ways; reconcile
# asks all of them on each run (probe_history_to_forms), the one whose answer
# reaches furthest is remembered, and every other read uses it first. The bare
# date stays in the list, so the worst case is what it always was.
#   week-ahead   seven days on, asked first. The bank dates a transaction made
#                after its end of day, or at a weekend, on its next business
#                day: on Saturday 14 November 2026 a N21,000 deposit came back
#                dated Monday 16 November (`transactionDate` 14 Nov), so every
#                window ending on the Saturday or Sunday missed it. A week
#                covers a weekend and a public holiday after it. Asked first
#                because it holds everything the narrower ones do, so the
#                worker's minute poll, a balance check and a notification find
#                such a deposit at once, not after the next reconcile probe.
#                Readers that must stay inside their dates (a customer's
#                statement, the evidence report) drop the later rows
#                themselves, by transaction_day.
#   next-day     the following date, i.e. up to the first instant of tomorrow
#   end-of-day   the same date at 23:59:59
#   now          the current time in Lagos (only when the day is today)
#   now-utc      the current time in UTC, marked Z (only when the day is today)
#   plain        the bare date
_HISTORY_TO_FORM_KEY = "wema:history:to-form"
_HISTORY_TO_PROVEN_KEY = "wema:history:to-form-proven"


def _history_to_values(date_to: str) -> list[tuple[str, str]]:
    """(name, value) for each way to ask through the end of `date_to`, in the
    order tried. A value that is not a bare date is the caller's own instant
    and is sent as given."""
    from datetime import UTC, date, timedelta

    from django.utils import timezone

    text = str(date_to or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return [("as-given", date_to)]
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return [("as-given", date_to)]
    values = [("week-ahead", (day + timedelta(days=7)).isoformat()),
              ("next-day", (day + timedelta(days=1)).isoformat()),
              ("end-of-day", f"{text}T23:59:59")]
    now = timezone.localtime()
    if day == now.date():
        values.append(("now", now.strftime("%Y-%m-%dT%H:%M:%S")))
        values.append(("now-utc", now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")))
    values.append(("plain", text))
    return values


def transaction_day(tx) -> "date | None":
    """The calendar day a statement row's money moved, or None.

    `transactionDate` ("14 Nov 2026") is preferred because `date` can be the
    bank's business date instead: a Saturday deposit comes back dated the
    Monday after. `date` is used when `transactionDate` is missing or unreadable.
    """
    from datetime import datetime as _datetime

    from django.utils import timezone
    from django.utils.dateparse import parse_date, parse_datetime

    if not isinstance(tx, dict):
        return None
    for key in ("transactionDate", "date"):
        raw = str(tx.get(key) or "").strip()
        if not raw:
            continue
        try:
            moment = parse_datetime(raw)
        except ValueError:
            moment = None
        if moment is not None:
            return (timezone.localtime(moment) if timezone.is_aware(moment) else moment).date()
        try:
            day = parse_date(raw)
        except ValueError:
            day = None
        if day is not None:
            return day
        for fmt in ("%d %b %Y", "%d %B %Y"):
            try:
                return _datetime.strptime(raw, fmt).date()
            except ValueError:
                continue
    return None


def _history_note(key: str, value=None, timeout: int = 3600):
    """Read (no value) or write a small statement-request note in the shared
    cache. A cache that is down reads as "nothing noted": the default order is
    used, which is always safe."""
    from django.core.cache import cache

    try:
        if value is None:
            return cache.get(key)
        cache.set(key, value, timeout=timeout)
    except Exception:  # noqa: BLE001 - notes only ever save a round trip
        pass
    return None


def _history_window_refused(result: dict) -> bool:
    """True when the bank turned the request itself down (a 4xx that is not
    sign-in or rate limiting), as opposed to an outage or an empty statement.

    An empty statement whose account check then failed is an outage, not a
    refusal, although it carries the statement's 400. Read as a refusal, one
    failed GetAccountV2 on a quiet account moved every reader off the week-ahead
    `to` for an hour, and those reads missed the deposits Wema dates on the next
    business day: the weekend deposits of 14 November 2026, again.
    """
    if result.get("error_code") == "history_account_visibility_unconfirmed":
        return False
    status = (result.get("diagnostic") or {}).get("http_status")
    # 404 and 405 answer for the ROUTE, not for the request: no `to` spelling can
    # make a missing endpoint appear. Read as a refusal they cost four requests
    # per statement and shuffled the preferred spelling on whichever one happened
    # to answer, which is the flip-flopping of 30 December 2026 on a route the
    # same gateway was failing with 502s and 500s.
    return (isinstance(status, int) and 400 <= status < 500
            and status not in (401, 403, 404, 405, 408, 429))


def _history_newest(rows: list) -> dict:
    """The latest row by `date`, reduced to what places it in time: the two
    timestamps as the bank wrote them and whether it is a credit or a debit."""
    rows = [row for row in rows if isinstance(row, dict)]
    if not rows:
        return {"date": "", "transaction_date": "", "kind": ""}
    row = max(rows, key=lambda item: str(item.get("date") or "").strip())
    return {"date": str(row.get("date") or "").strip()[:32],
            "transaction_date": str(row.get("transactionDate") or "").strip()[:32],
            "kind": f"{str(row.get('creditType') or '').strip()}/{str(row.get('type') or '').strip()}"[:40]}


def probe_history_to_forms(account_number: str, date_from: str, date_to: str) -> list[dict]:
    """Ask for the same statement every way `to` can be spelled.

    Returns one entry per spelling with what came back: whether it answered,
    how many rows and credits, and the newest row's timestamp. Nothing here
    names a customer. The spelling that reaches furthest (newest row, then most
    rows; the earlier one on a tie) is remembered for get_transactions.
    """
    if not _product_live("acct_mgt"):
        return []
    found = []
    best = None
    for form, value in _history_to_values(date_to):
        result = _history_request(account_number, date_from, value)
        rows = result.get("transactions") if result.get("success") else []
        rows = rows if isinstance(rows, list) else []
        newest = _history_newest(rows)
        entry = {
            "form": form,
            "ok": bool(result.get("success")),
            "http_status": (result.get("diagnostic") or {}).get("http_status"),
            "rows": len(rows),
            "credits": sum(1 for row in rows
                           if str(row.get("creditType") or "").strip().casefold() == "credit"),
            "newest": newest["date"],
            "newest_transaction_date": newest["transaction_date"],
            "newest_kind": newest["kind"],
        }
        found.append(entry)
        if entry["ok"] and rows and (
                best is None or (entry["newest"], entry["rows"]) > (best["newest"], best["rows"])):
            best = entry
    if best is not None:
        _history_note(_HISTORY_TO_FORM_KEY, best["form"], timeout=6 * 3600)
        _history_note(_HISTORY_TO_PROVEN_KEY, True, timeout=7 * 86400)
        for entry in found:
            entry["chosen"] = entry is best
    return found


def get_transactions(account_number: str, date_from: str, date_to: str, keyword: str = "") -> dict:
    """Transaction history — the source for detecting inbound credits (creditType=='Credit').

    Covers `date_from` through the END of `date_to`, as far as the bank returns
    it. The result names the `to` spelling that was answered in ``to_form``.
    """
    if not _product_live("acct_mgt"):
        if _mock_blocked():
            return {"success": False, "message": "Account services are not configured",
                    "diagnostic": _product_config_diag("acct_mgt")}
        return {"success": True, "mock": True, "transactions": []}
    values = _history_to_values(date_to)
    if len(values) == 1:
        return _history_request(account_number, date_from, values[0][1], keyword)
    # The spelling last seen to reach furthest goes first; the rest keep their order.
    preferred = _history_note(_HISTORY_TO_FORM_KEY)
    values.sort(key=lambda item: item[0] != preferred)
    plain = dict(values)["plain"]
    refused = refused_status = None
    result = {}
    for index, (form, value) in enumerate(values):
        result = _history_request(account_number, date_from, value, keyword)
        result["to_form"] = form
        last = index == len(values) - 1
        if not result.get("success"):
            if last or not _history_window_refused(result):
                return result
            if refused is None:
                refused, refused_status = form, (result.get("diagnostic") or {}).get("http_status")
            continue
        if refused is not None:
            # A spelling was turned down and this one answered: use it first for
            # an hour instead of asking twice on every read.
            _history_note(_HISTORY_TO_FORM_KEY, form)
            log.warning("wema_history_to_form_refused refused=%s using=%s http_status=%s",
                        refused, form, refused_status)
        if form == "plain":
            return result
        if result.get("transactions"):
            _history_note(_HISTORY_TO_PROVEN_KEY, True, timeout=7 * 86400)
        elif not _history_note(_HISTORY_TO_PROVEN_KEY):
            # "Nothing", from a spelling that has not yet returned a row here. A
            # wider window can only hold more rows than the plain one, so if the
            # plain date has rows the bank is answering this spelling wrongly:
            # keep the plain answer rather than read an account as empty.
            check = _history_request(account_number, date_from, plain, keyword)
            if check.get("success") and check.get("transactions"):
                _history_note(_HISTORY_TO_FORM_KEY, "plain")
                log.warning("wema_history_to_form_hides_rows form=%s", form)
                check["to_form"] = "plain"
                return check
        return result
    return result


def _history_request(account_number: str, date_from: str, date_to: str, keyword: str = "") -> dict:
    """One statement request, with `to` sent exactly as given."""
    try:
        body = {"accountNumber": account_number, "from": date_from, "to": date_to}
        if keyword:
            # Optional in the bank's spec; sent only for a real search.
            body["keyWord"] = keyword
        resp = _post_edge_retry("acct_mgt", "/api/AccountMaintenance/CustomerAccount/transhistoryV2",
                          body)
        data = resp.json()
        if not isinstance(data, dict):
            return {"success": False, "transactions": [], "message": "Request failed",
                    "diagnostic": _response_meta(resp, data), "raw": data}
        if _is_empty_history_response(resp, data):
            # ALAT can use this response for an account the channel cannot see.
            # Prove visibility on the same Account Management product before
            # treating the window as complete or advancing the credit checkpoint.
            account = get_balance(account_number)
            if not account.get("success") or account.get("mock"):
                return {"success": False, "transactions": [], "complete": False,
                        "message": "Bank transaction history is temporarily unavailable",
                        "error_code": "history_account_visibility_unconfirmed",
                        "diagnostic": _response_meta(resp, data), "raw": data}
            return {"success": True, "transactions": [], "empty": True, "complete": True,
                    "message": "No transactions found",
                    "diagnostic": _response_meta(resp, data), "raw": data}
        # This envelope uses {successful, result[], message} rather than status/hasError.
        ok = 200 <= resp.status_code < 300 and _ok(data)
        rows = data.get("result", data.get("data"))
        containers = [data]
        # Account-Maintenance deployments have returned both result[] and
        # data:{result[]} / data:{transactions[]} envelopes. Accept all documented
        # shapes so a successful statement cannot be mistaken for an empty wallet.
        if isinstance(rows, dict):
            containers.append(rows)
            rows = rows.get("result", rows.get("transactions", rows.get("data")))
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return {"success": False, "transactions": [], "complete": False,
                    "message": "Invalid bank transaction history", "error_code": "malformed_history",
                    "diagnostic": _response_meta(resp, data), "raw": data}
        if _history_is_incomplete(containers, len(rows)):
            return {"success": False, "transactions": [], "complete": False,
                    "message": "Incomplete bank transaction history", "error_code": "incomplete_history",
                    "diagnostic": _response_meta(resp, data), "raw": data}
        return {"success": ok, "transactions": rows, "complete": ok,
                "message": _msg(data), "diagnostic": _response_meta(resp, data), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)
    except ValueError:
        return {"success": False, "transactions": [], "complete": False,
                "message": "Invalid bank transaction history", "error_code": "malformed_history"}


# transhistoryV2 `status` is not a settlement-status field in every bank response.
# Wema supplied a successful statement containing a posted Credit with status=Default,
# a bank transaction ID, matching RRN and a resulting account balance. Live rows
# also remain Default across repeated polls. Accept that *complete posted-history
# shape* as bank evidence; do not accept a bare Default, Pending or Failed row.
_TX_SETTLED = {"successfull", "successful"}


def normalize_transaction(tx: dict) -> dict:
    """Flatten one ALAT TransactionHistoryModel row to the fields reconciliation
    needs: {reference, amount_naira, is_credit, settled, status, narration, sender}.

    `referenceId` (fallback `tranId`) is the unique per-transaction key used as
    the ledger idempotency guard; `creditType == "Credit"` marks an inbound
    deposit; `settled` is False for a row the documented `status` marks Failed/
    Pending, so the funding sweep (apply_wema_credit) never credits a deposit that
    hasn't actually landed."""
    if not isinstance(tx, dict):
        return {"reference": "", "amount_naira": None, "is_credit": False,
                "settled": False, "status": "", "narration": "", "sender": ""}
    ref = str(tx.get("referenceId") or tx.get("tranId") or "").strip()
    # A Default row is fundable only when the authenticated history has the
    # independent posted-record fields in Wema's own sample: a transaction ID,
    # matching retrieval reference and resulting balance. The caller also requires
    # a successful API envelope. A receipt or an unconfirmed/incomplete row alone
    # never creates spendable Zitch funds.
    is_credit = str(tx.get("creditType") or "").strip().lower() == "credit"
    status = str(tx.get("status") or "").strip().lower()
    rrn = str(tx.get("rrn") or "").strip()
    posted_default = (
        status == "default" and is_credit
        and bool(str(tx.get("referenceId") or "").strip())
        and bool(str(tx.get("tranId") or "").strip())
        and rrn == ref
        and _naira(tx.get("balance")) is not None
    )
    return {"reference": ref, "amount_naira": _naira(tx.get("amount")),
            "is_credit": is_credit, "settled": status in _TX_SETTLED or posted_default,
            "status": status, "narration": tx.get("narration") or "",
            "sender": tx.get("sender") or tx.get("senderAccountNumber") or ""}


# ---------------------------------------------------------------------------
# Payout — bank list, name enquiry, transfer, status
# ---------------------------------------------------------------------------
def get_banks() -> dict:
    if not wema_live():
        if _mock_blocked():
            return {"success": False, "message": "Transfers are not configured"}
        return {"success": True, "mock": True,
                "banks": [{"bank_name": "Wema Bank", "bank_code": "035"}]}
    try:
        data = _get("debit", "/api/Shared/GetAllBanks").json()
        raw = data.get("result", []) or []
        rows = raw if isinstance(raw, list) else [raw]
        banks = [{"bank_name": b.get("bankName", ""), "bank_code": b.get("bankCode", "")}
                 for b in rows if b.get("bankCode")]
        return {"success": _ok(data), "banks": banks, "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def get_nip_charges() -> dict:
    """The NIP transfer fee schedule (GET /debit-wallet/api/Shared/GetNIPCharges).

    Returns {success, charges: [{name, transaction_type, charge, lower, upper}], terms,
    terms_url}. Each band applies a `charge` to amounts in [lower, upper]; `nip_fee_for`
    resolves the fee for a given amount."""
    if not wema_live():
        if _mock_blocked():
            return {"success": False, "message": "Transfers are not configured"}
        return {"success": True, "mock": True, "charges": []}
    try:
        data = _get("debit", "/api/Shared/GetNIPCharges").json()
        r = data.get("result", {}) or {}
        raw = r.get("chargeFees", []) or []
        charges = [{"name": c.get("chargeFeeName", ""), "transaction_type": c.get("transactionType"),
                    "charge": _naira(c.get("charge")), "lower": _naira(c.get("lower")),
                    "upper": _naira(c.get("upper"))}
                   for c in (raw if isinstance(raw, list) else [raw]) if isinstance(c, dict)]
        return {"success": _ok(data), "charges": charges,
                "terms": r.get("termsAndConditions", ""),
                "terms_url": r.get("termsAndConditionsUrl", ""), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def nip_fee_for(amount_naira, charges: list) -> Decimal | None:
    """The NIP fee that applies to `amount_naira` from a `get_nip_charges()` charge list,
    matching the first band whose [lower, upper] contains the amount (upper<=0 means open-
    ended). Returns None when no band matches (caller decides a default)."""
    amt = _naira(amount_naira)
    if amt is None:
        return None
    for c in charges or []:
        lo, up, ch = c.get("lower"), c.get("upper"), c.get("charge")
        if ch is None or lo is None:
            continue
        if amt >= lo and (up is None or up <= 0 or amt <= up):
            return ch
    return None


# The name check is a read: asking it again cannot move money. On 3 Dec 2026 the
# bank answered it with HTTP 502 twice (16:02 and 20:46 UTC) while its other
# routes were answering normally seconds earlier, and each 502 ended a WhatsApp
# transfer at the first attempt. A gateway that could not reach its upstream
# (502/503/504) or a connection that never opened is asked again, inside a time
# budget, before the customer is told the check is unavailable. A read timeout
# is not repeated: it has already spent the caller's whole wait.
_NAME_ENQUIRY_RETRY_STATUSES = frozenset({502, 503, 504})
_NAME_ENQUIRY_RETRY_DELAYS = (0.5, 1.5)
_NAME_ENQUIRY_BUDGET = 20.0


def _name_enquiry_retryable(exc: Exception) -> bool:
    if isinstance(exc, requests.HTTPError):
        return getattr(getattr(exc, "response", None), "status_code",
                       None) in _NAME_ENQUIRY_RETRY_STATUSES
    if isinstance(exc, requests.ReadTimeout):
        return False
    return isinstance(exc, (requests.ConnectionError, requests.ConnectTimeout))


def _name_enquiry_get(account_number: str, bank_code: str,
                      timeout: tuple[float, float] | None) -> requests.Response:
    """The name-enquiry GET, asked again when the gateway itself fell over.

    An interactive caller's own timeout is its whole wait (a WhatsApp form must
    answer within seconds), so the budget is that timeout; otherwise it is
    _NAME_ENQUIRY_BUDGET. No attempt starts once the budget is spent.
    """
    path = f"/api/Shared/AccountNameEnquiry/{bank_code}/{account_number}"
    budget = float(sum(timeout)) if timeout is not None else _NAME_ENQUIRY_BUDGET
    started = time.monotonic()
    for delay in (*_NAME_ENQUIRY_RETRY_DELAYS, None):
        try:
            return _get("debit", path, timeout=timeout)
        except requests.RequestException as exc:
            if (delay is None or not _name_enquiry_retryable(exc)
                    or time.monotonic() - started + delay >= budget):
                raise
            log.info("wema_name_enquiry_retry bank_code=%s error_type=%s http_status=%s wait_s=%s",
                     bank_code, type(exc).__name__,
                     getattr(getattr(exc, "response", None), "status_code", None), delay)
            time.sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def resolve_account(account_number: str, bank_code: str, *,
                    timeout: tuple[float, float] | None = None) -> dict:
    """Name enquiry — (account number, bank code) -> holder name."""
    if not wema_live():
        if _mock_blocked():
            return {"success": False, "message": "Name enquiry is not configured"}
        return {"success": True, "mock": True, "name": "ADEYEMI WILLIAM"}
    try:
        resp = _name_enquiry_get(account_number, bank_code, timeout)
        data = resp.json()
        r = data.get("result") if isinstance(data, dict) else None
        r = r if isinstance(r, dict) else {}
        raw_name = r.get("accountName")
        # Runs of blanks inside the name are collapsed: the rail pads a fixed-width
        # field and returned "TUNDE  EXAMPLE" (31 Dec 2026), which the confirm
        # card and the failure line printed as given. The padding is the field's,
        # not the person's. Nothing else about the name is touched.
        name = " ".join(raw_name.split()) if isinstance(raw_name, str) else ""
        returned_bank = str(r.get("bankCode") or bank_code).strip()
        returned_account = str(r.get("accountNumber") or account_number).strip()
        out = {"success": (200 <= resp.status_code < 300 and resp.status_code != 202
                           and _ok(data) and bool(name)
                           and returned_bank == str(bank_code).strip()
                           and returned_account == str(account_number).strip()),
               "name": name, "bank_code": returned_bank, "raw": data}
        if not out["success"]:
            # Carry the gateway's own reason (brand-stripped by _msg) rather than
            # letting the caller fall back to a bare "could not verify". The rail
            # blames the account number for BOTH an unknown account and a bank code
            # it doesn't recognise, and that reason is the only clue which side is
            # wrong — our bank_codes are a NIBSS/Paystack mirror, not the rail's own
            # list (see wema_banks_sync).
            out["message"] = _msg(data)
            # Which check refused it, by name. On 16 Nov 2026 a Moniepoint enquiry
            # came back with an accountName and was still refused, and the log
            # could not say whether the name was blank, the envelope flagged an
            # error, or the bank/account echoed back did not match.
            why = {"http_ok": 200 <= resp.status_code < 300 and resp.status_code != 202,
                   "envelope_ok": bool(_ok(data)), "has_name": bool(name),
                   "bank_match": returned_bank == str(bank_code).strip(),
                   "account_match": returned_account == str(account_number).strip()}
            log.warning(
                "wema_name_enquiry_failed bank_code=%s account=%s failed=%s meta=%s raw=%s",
                bank_code, _mask_account(account_number),
                ",".join(k for k, v in why.items() if not v) or "-",
                _response_meta(resp, data), _trim(data),
            )
        return out
    except (requests.RequestException, ValueError) as exc:
        # The status and the gateway's own request id are what the bank needs to
        # find the call in its logs; no request id means something in front of
        # the API gateway answered.
        failed = getattr(exc, "response", None)
        log.warning("wema_name_enquiry_unanswered bank_code=%s account=%s error_type=%s "
                    "http_status=%s request_id=%s",
                    bank_code, _mask_account(account_number), type(exc).__name__,
                    getattr(failed, "status_code", None),
                    _gateway_request_id(getattr(failed, "headers", None)) or "-")
        return {**_unreachable(exc), "unreachable": True}


TRANSFER_SETTLED_STATUSES = {
    "SUCCESS", "SUCCESSFUL", "SUCCESSFULL", "COMPLETED", "PAID", "APPROVED",
    "SETTLED", "CREDITED", "DELIVERED", "EXECUTED",
    # Wema confirmed the payment status legend uses 200 as terminal success.
    "200",
}
TRANSFER_FAILED_STATUSES = {
    "FAILED", "FAILURE", "REVERSED", "DECLINED", "CANCELLED", "CANCELED",
    "REJECTED", "RETURNED", "NOT_PROCESSED", "EXPIRED",
    "REFUNDED", "BLOCKED", "INSUFFICIENT_FUNDS",
    "INSUFFICIENT FUNDS", "INVALID_ACCOUNT", "INVALID ACCOUNT",
    # Wema confirmed the same payment legend used by VAS: 400 is a terminal
    # business failure and 401 is an authentication/API refusal. A 401 returned by
    # a *status lookup* is handled contextually below and remains pending, because
    # failure to ask the question is not evidence that the original payment failed.
    "400", "401",
}
TRANSFER_AMBIGUOUS_STATUSES = {"TIMED_OUT", "TIMEDOUT", "TIMEOUT"}


def classify_transfer_status(status: str, *, envelope_ok: bool = True) -> str:
    """Classify an ALAT transfer without treating APIM acceptance as settlement.

    The public contract does not enumerate every in-flight spelling.  Therefore a
    known success settles, a known terminal failure can be refunded, and every
    other status (including blank/new spellings) is ambiguous and remains pending.
    A negative APIM envelope is a definitive provider rejection because a response
    was received; transport failures are handled separately as ambiguous.
    """
    normalized = str(status or "").strip().upper()
    # A processor timeout can arrive inside a successfully received HTTP/body
    # response after the recipient was credited. It is not a failed payment.
    if normalized in TRANSFER_AMBIGUOUS_STATUSES:
        return "pending"
    if not envelope_ok:
        return "failed"
    if normalized in TRANSFER_SETTLED_STATUSES:
        return "success"
    if normalized in TRANSFER_FAILED_STATUSES:
        return "failed"
    return "pending"


def _transfer_value(result: dict, *names, default=""):
    """Read ALAT transfer fields despite camel/Pascal-case response drift."""
    if not isinstance(result, dict):
        return default
    folded = {str(k).casefold(): v for k, v in result.items()}
    for name in names:
        value = folded.get(name.casefold())
        if value not in (None, ""):
            return value
    return default


def _transfer_payload(data: dict) -> dict:
    """Find the status-bearing object in direct and nested ALAT envelopes."""
    if not isinstance(data, dict):
        return {}
    queue = [data.get("result"), data.get("data"), data]
    seen = set()
    while queue:
        item = queue.pop(0)
        if not isinstance(item, dict) or id(item) in seen:
            continue
        seen.add(id(item))
        keys = {str(k).casefold() for k in item}
        # A nested envelope's status:true describes the request, not the money.
        # Continue to its data/result instead of hiding the actual payment status.
        # Retain status:false so contradictory failure evidence cannot be skipped.
        if (keys & {"transactionstatus", "transferstatus"}
                or any(str(k).casefold() == "status" and (type(v) is not bool or v is False)
                       for k, v in item.items())):
            return item
        queue.extend(item.get(k) for k in ("data", "result") if isinstance(item.get(k), dict))
    return {}


def _transfer_result(data: dict, reference: str, result: dict, *,
                     lookup: bool = False, http_status: int | None = None) -> dict:
    """Normalise a transfer envelope into success / pending / failed.

    ``lookup=True`` for confirm_transfer_status. A negative envelope on the transfer
    POST is a verdict on the transfer — the bank read the instruction and refused it,
    so a refund is right. A negative envelope on a STATUS QUERY is not a verdict on
    anything: it means we failed to ask the question. The commonest cause is benign
    (ALAT answers `hasError: true` for a reference its status store has not indexed
    yet, which is normal seconds after send, exactly when the callback fires), and
    treating it as "the transfer failed" refunds a sender whose recipient was already
    paid — unrecoverably, because the row then goes terminal and is never re-swept.

    So a lookup only ever yields a definitive failure when the bank actually named a
    terminal status. Anything else stays PENDING for the poller, which is what this
    function's caller has always claimed to do on the transport-error path.
    """
    statuses = [value for key, value in result.items()
                if str(key).casefold() in {"status", "transactionstatus", "transferstatus"}
                and value not in (None, "")
                and not (str(key).casefold() == "status" and type(value) is bool)]
    status = str(statuses[0]).strip().upper() if statuses else ""
    # Never let field order choose between paid/rejected/in-flight evidence.
    malformed_status = any(type(value) not in (str, int) for value in statuses)
    status_outcomes = {classify_transfer_status(value) for value in statuses}
    conflicting_status = malformed_status or len(status_outcomes) > 1
    if conflicting_status:
        status = "CONFLICTING_STATUS"
    envelope = _envelope_outcome(data)
    if (conflicting_status or status in TRANSFER_AMBIGUOUS_STATUSES
            or (envelope is True and _ci_get(result, "status", default=None) is False)):
        outcome = "pending"
    elif lookup and (envelope is not True or status == "401"
                     or (http_status is not None and not 200 <= http_status < 300)):
        outcome = "pending"
    elif not lookup and http_status in (400, 401, 403, 404, 422):
        # A refusal cannot simultaneously prove a successful payment. Contradictory
        # HTTP/body evidence needs reconciliation; a plain refusal is terminal.
        outcome = ("pending" if envelope is True or status in TRANSFER_SETTLED_STATUSES
                   else "failed")
    elif http_status is not None and not 200 <= http_status < 300:
        outcome = "pending"
    elif envelope is None:
        outcome = "pending"
    elif envelope is False and status in TRANSFER_SETTLED_STATUSES:
        # A negative envelope and a success status contradict one another. A
        # direct payout may already have executed, so never refund this shape.
        outcome = "pending"
    else:
        outcome = classify_transfer_status(status, envelope_ok=envelope is True)
    return {
        "success": outcome == "success",
        "pending": outcome == "pending",
        "status": status,
        "reference": _transfer_value(result, "transactionReference", "reference",
                                     default=reference),
        "platform_reference": _transfer_value(
            result, "platformTransactionReference", "platformReference"),
        "message": _transfer_value(result, "message", "statusDescription") or _msg(data),
        "raw": data,
    }


def _parse_transfer(data: dict, reference: str, *, http_status: int | None = None) -> dict:
    result = _transfer_result(data, reference, _transfer_payload(data), http_status=http_status)
    if str(result.get("reference") or "").strip() != str(reference).strip():
        result.update(success=False, pending=True, reference_mismatch=True,
                      message="Bank response did not identify this transaction")
    return result


@_new_partnership_instruction
def transfer(amount_naira, reference: str, narration: str, *, source_account: str,
             destination_account: str, destination_bank_code: str, destination_bank_name: str,
             destination_name: str) -> dict:
    """ProcessClientTransfer — debit source wallet, credit destination (intra/inter bank).

    Requires the opaque ``securityInfo`` value (see _security_info). ``reference`` is
    our idempotency key; poll confirm_transfer_status(reference) for terminal state.
    """
    if not wema_live():
        if _mock_blocked():
            return {"success": False, "message": "Transfers are not configured"}
        return {"success": True, "mock": True, "status": "SUCCESS", "reference": reference,
                "platform_reference": "WEMA-SIM-" + secrets.token_hex(6)}
    try:
        body = {
            "securityInfo": _security_info(op="transfer", reference=reference, amount=amount_naira),
            "amount": float(amount_naira),
            "destinationBankCode": destination_bank_code,
            "destinationBankName": destination_bank_name,
            "destinationAccountNumber": destination_account,
            "destinationAccountName": destination_name,
            "sourceAccountNumber": source_account,
            "narration": narration,
            "transactionReference": reference,
            "useCustomNarration": bool(narration),
        }
        resp = _post("debit", "/api/Shared/ProcessClientTransfer", body)
        data = resp.json()
        out = _parse_transfer(data, reference, http_status=resp.status_code)
        if out.get("pending"):
            log.info(
                "wema_transfer_pending ref=%s source=%s dest=%s bank_code=%s meta=%s raw=%s",
                reference, _mask_account(source_account), _mask_account(destination_account),
                destination_bank_code, _response_meta(resp, data), _trim(data),
            )
        elif not out["success"]:
            log.warning(
                "wema_transfer_failed ref=%s source=%s dest=%s bank_code=%s meta=%s raw=%s",
                reference, _mask_account(source_account), _mask_account(destination_account),
                destination_bank_code, _response_meta(resp, data), _trim(data),
            )
        return out
    except (requests.RequestException, ValueError) as exc:
        # The transfer POST is non-idempotent.  A timeout, broken connection, or
        # non-JSON response may occur after Wema accepted the instruction, so the
        # only safe outcome is PENDING until confirm_transfer_status resolves it.
        return _unreachable(exc, pending=True)


def _status_not_asked(reference: str) -> dict:
    """The answer to a status lookup this process could not make.

    A real-money deploy whose service has no bank keys (a cron or worker missing
    its environment) has asked the bank nothing, so it knows nothing. That must
    read as PENDING: a bare ``success: False`` is what a declined transfer looks
    like, and the callback and poller would refund a payout the bank may have paid.
    """
    return {"success": False, "pending": True, "status": "PENDING", "reference": reference,
            "message": "Bank status service is not configured"}


def confirm_transfer_status(reference: str, *, platform_reference: str = "") -> dict:
    """Poll terminal transfer status using both references returned by ALAT.

    ProcessClientTransfer returns our transactionReference and Wema's
    platformTransactionReference. In production ALAT has indexed some payouts
    under only one of them. Query the client reference first, then the platform
    reference when available. Every distinct reference is queried even after a
    terminal answer: contradictory terminal answers are not safe evidence for
    either settlement or refund. A terminal answer is authoritative only when its
    response carries one of the transaction's known references. Unknown,
    unbound, conflicting, or unreachable lookups remain PENDING.
    """
    if not wema_live():
        if _mock_blocked():
            return _status_not_asked(reference)
        return {"success": True, "mock": True, "status": "SUCCESS", "reference": reference}

    candidates = []
    for value in (reference, platform_reference):
        value = str(value or "").strip()
        if value and value not in candidates:
            candidates.append(value)

    known_references = set(candidates)
    results = []
    terminal_results = []
    for lookup_reference in candidates:
        try:
            resp = _get(
                "debit",
                f"/api/IntraBankTransfer/ConfirmClientTransferStatus/{lookup_reference}",
            )
            data = resp.json()
            payload = _transfer_payload(data)
            result = _transfer_result(
                data, reference, payload, lookup=True, http_status=resp.status_code)
            result["lookup_reference"] = lookup_reference
            results.append(result)

            # Preserve the lookup-aware classification from _transfer_result.
            # Reclassifying the raw status here would turn a numeric 401 lookup
            # failure back into a terminal payment failure and could manufacture a
            # false conflict against a successful fallback reference.
            outcome = ("success" if result.get("success")
                       else "pending" if result.get("pending")
                       else "failed")
            response_references = {
                str(value).strip()
                for value in (
                    _transfer_value(payload, "transactionReference", "reference"),
                    _transfer_value(
                        payload, "platformTransactionReference", "platformReference"),
                )
                if str(value or "").strip()
            }
            reference_bound = bool(response_references & known_references)
            lookup_ok = 200 <= resp.status_code < 300 and _ok(data)

            # A status-query error describes the lookup, not the transfer. Likewise,
            # a terminal answer for an unrelated (or unidentified) transaction must
            # never settle/refund the row whose reference was in the URL.
            if not lookup_ok:
                result.update({
                    "success": False,
                    "pending": True,
                    "lookup_error": True,
                })
            elif outcome in {"success", "failed"} and not reference_bound:
                result.update({
                    "success": False,
                    "pending": True,
                    "reference_mismatch": True,
                    "message": "Bank status response did not identify this transfer",
                })
                log.error(
                    "wema_transfer_status_reference_mismatch ref=%s platform_ref=%s "
                    "lookup_ref=%s response_refs=%s status=%s",
                    _fingerprint(reference),
                    _fingerprint(str(platform_reference or "")),
                    _fingerprint(lookup_reference),
                    ",".join(sorted(_fingerprint(value) for value in response_references)),
                    _log_safe(result.get("status", "")),
                )
            elif outcome in {"success", "failed"}:
                terminal_results.append((outcome, result))
        except (requests.RequestException, ValueError) as exc:
            result = _unreachable(exc, pending=True)
            result.update({"reference": reference,
                           "lookup_reference": lookup_reference})
            results.append(result)

    terminal_outcomes = {outcome for outcome, _result in terminal_results}
    if len(terminal_outcomes) > 1:
        conflict_details = [
            {
                "lookup_reference": item.get("lookup_reference", ""),
                "status": item.get("status", ""),
                "outcome": outcome,
            }
            for outcome, item in terminal_results
        ]
        log.error(
            "wema_transfer_status_conflict ref=%s platform_ref=%s outcomes=%s",
            _fingerprint(reference),
            _fingerprint(str(platform_reference or "")),
            ",".join(
                f"{_fingerprint(item['lookup_reference'])}:{item['outcome']}:"
                f"{_log_safe(item['status'])}"
                for item in conflict_details
            ),
        )
        return {
            "success": False,
            "pending": True,
            "status": "CONFLICT",
            "reference": reference,
            "conflict": True,
            "conflict_type": "transfer_status",
            "message": "Bank returned conflicting terminal transfer statuses",
            "lookup_results": conflict_details,
        }

    if terminal_results:
        outcome, result = terminal_results[0]
        if outcome == "failed":
            # The bank's own reason for a failed transfer was recorded nowhere.
            log.warning(
                "wema_transfer_status_failed ref=%s status=%s message=%s",
                _log_safe(reference, 40), _log_safe(result.get("status", ""), 40),
                _log_safe(result.get("message", "")),
            )
        return result

    # Prefer an identified in-flight answer to an earlier lookup error or
    # reference mismatch when all lookups remain non-terminal.
    result = next((item for item in results
                   if item.get("status")
                   and not item.get("lookup_error")
                   and not item.get("reference_mismatch")), None)
    result = result or (results[0] if results else None) or {
        "success": False,
        "pending": True,
        "status": "",
        "reference": reference,
        "message": "Transfer status is not available yet",
    }
    log.warning(
        "wema_transfer_status_unresolved ref=%s platform_ref=%s "
        "lookup_ref=%s status=%s",
        reference, _fingerprint(str(platform_reference or "")),
        _fingerprint(str(result.get("lookup_reference") or "")),
        result.get("status", ""),
    )
    return result

def refund_collected_order(amount_naira, reference: str, narration: str, *,
                           destination_account: str) -> dict:
    """credit_wallet for returning money an order already collected.

    Not new business, so it is not stopped while the partnership is paused or
    archived: the customer has paid and received nothing, and this is the only
    thing that gives the money back.
    """
    send = getattr(credit_wallet, "__wrapped__", credit_wallet)
    return send(amount_naira, reference, narration, destination_account=destination_account)


@_new_partnership_instruction
def credit_wallet(amount_naira, reference: str, narration: str, *, destination_account: str) -> dict:
    """FundWallet — push a credit into a wallet from the channel funding account.

    Requires ``securityInfo``. Used to credit a user's wallet from our settlement
    balance (NOT for detecting third-party deposits — that's polling). Poll
    confirm_credit_status(reference) when the initial result is ambiguous.
    """
    if not wema_live():
        if _mock_blocked():
            return {"success": False, "message": "Wallet crediting is not configured"}
        return {"success": True, "mock": True, "status": "SUCCESS", "reference": reference}
    try:
        body = {
            "securityInfo": _security_info(op="credit", reference=reference, amount=amount_naira),
            "destinationAccountNumber": destination_account,
            "amount": float(amount_naira),
            "narration": narration,
            "transactionReference": reference,
            "useCustomNarration": bool(narration),
        }
        resp = _post("credit", "/api/IntraBankTransfer/FundWallet", body)
        return _parse_transfer(resp.json(), reference, http_status=resp.status_code)
    except (requests.RequestException, ValueError) as exc:
        # FundWallet is non-idempotent.  A transport failure or invalid response
        # may happen after ALAT accepted the credit, so never report a retryable
        # terminal failure until the authenticated credit status endpoint resolves it.
        return _unreachable(exc, pending=True)


def confirm_credit_status(reference: str) -> dict:
    """Poll terminal status of a FundWallet credit by our transactionReference."""
    if not wema_live():
        if _mock_blocked():
            return _status_not_asked(reference)
        return {"success": True, "mock": True, "status": "SUCCESS", "reference": reference}
    try:
        resp = _get("credit", f"/api/IntraBankTransfer/ConfirmClientTransferStatus/{reference}")
        data = resp.json()
        payload = _transfer_payload(data)
        result = _transfer_result(data, reference, payload, lookup=True,
                                  http_status=resp.status_code)
        returned_reference = str(_transfer_value(payload, "transactionReference", "reference")).strip()
        if not result["pending"] and returned_reference != str(reference).strip():
            result.update(success=False, pending=True, reference_mismatch=True,
                          message="Bank status response did not identify this credit")
        if not result["status"]:
            log.warning("wema_credit_status_unresolved ref=%s meta=%s raw=%s",
                        _log_safe(reference), _response_meta(resp, data),
                        _log_safe(_trim(data), limit=400))
        return result
    except (requests.RequestException, ValueError) as exc:
        # A failed status lookup cannot disprove the credit; retain PENDING and
        # reconcile again rather than issuing a duplicate FundWallet request.
        return _unreachable(exc, pending=True)


# ---------------------------------------------------------------------------
# VAS — airtime / data / bills (the only VAS rail)
#
# The Client (single-account) variants debit the user's own NUBAN
# (accountNumber / customerAccount) — matching the per-user-balance model — so
# `source_account` is the sender's wallet.account_number (never a pool fallback).
# Money-movement calls carry securityInfo (nullable in
# sandbox). Purchases mirror the VTU contract: success => delivered; a network
# error returns pending=True so the caller never refunds a maybe-delivered buy.
# Data/bills need Wema's own packageCode/packageId catalog, which differs from our
# own stored plan codes — run `manage.py seed_wema_plans` to map them, and see
# docs/wema-migration.md. A purchase that answers PROCESSING can only be settled by
# requerying against a configured status legend; see _vas_legend and
# providers.vas_can_settle, which refuses a purchase this deploy could not settle.
# ---------------------------------------------------------------------------
def _vas_live(product: str) -> bool:
    """Whether a VAS product may make real calls with its documented key."""
    return _product_live(product)


def _vas_source() -> str:
    """No pool fallback: Partnership debits only the customer's own account.

    Wema's pool (PartnerPayment) endpoints are a separately profiled product
    Zitch does not use. Falling back to WEMA_SOURCE_ACCOUNT would have spent
    Zitch's corporate account on behalf of a customer with no account of their
    own, so a purchase with no customer source now fails closed instead.
    """
    return ""


def _vas_submitted(product: str, reference: str, resp, data, out: dict) -> dict:
    """Log a purchase the bank's reply left unsettled, as transfer() does.

    Such a purchase is then settled only by the bank's callbacks. Without this
    line nothing recorded what the bank had answered, so a purchase that stayed
    pending could not be told apart from one the bank had never received.
    """
    if out.get("pending"):
        log.warning("wema_vas_purchase_pending ref=%s product=%s status=%s meta=%s raw=%s",
                    _log_safe(reference), product, _log_safe(out.get("status") or ""),
                    _response_meta(resp, data), _trim(data))
    elif not out.get("success"):
        # 6 Dec 2026: two airtime purchases were authorised by our callback and then
        # answered HTTP 400 "Something went wrong. Please try again". The log held
        # only that one line, which gave Wema nothing to trace. Keep the whole
        # (redacted) reply and the gateway's request id so the failure can be raised
        # with the bank by reference.
        log.error("wema_vas_failed_detail ref=%s product=%s status=%s meta=%s raw=%s",
                  _log_safe(reference), product, _log_safe(out.get("status") or ""),
                  _response_meta(resp, data), _trim(data, 2000))
    return out


def _vas_unanswered(product: str, reference: str, exc: Exception) -> dict:
    """A purchase the gateway gave no readable answer to. It is held, because
    nothing here shows whether the bank took the instruction, and it is logged,
    because until now it was held in silence."""
    response = getattr(exc, "response", None)
    refusal = _conflict_refusal(response)
    if refusal:
        # 16 Nov 2026: two Ikeja PayBills came back 409 with result.status "Failed"
        # and "Authentication Failed". Authentication is decided before the bank
        # processes anything (see _VAS_NOT_ENTITLED_RE), and no authorisation
        # callback ever arrived for either, so nothing was executed: refund now
        # rather than hold the customer's money for the 20-minute release.
        log.error("wema_vas_refused ref=%s product=%s http_status=409 by=conflict message=%r "
                  "(definitive failure — refunding, not left pending)",
                  _log_safe(reference), product, _log_safe(refusal))
        log.error("wema_vas_failed_detail ref=%s product=%s status=REFUSED_409 meta=%s raw=%s",
                  _log_safe(reference), product, *_unanswered_evidence(response, 2000))
        return {"success": False, "pending": False, "status": "REFUSED_409",
                "reference": reference, "message": refusal}
    log.warning("wema_vas_purchase_unanswered ref=%s product=%s error_type=%s http_status=%s "
                "meta=%s raw=%s (held PENDING)", _log_safe(reference), product,
                type(exc).__name__, getattr(response, "status_code", None),
                *_unanswered_evidence(response))
    return {"success": False, "pending": True, "message": f"Bank gateway unreachable: {exc}"}


def _conflict_refusal(response) -> str:
    """The refusal message of a 409 that is an explicit authentication refusal, else "".

    Only an HTTP 409 whose body says result.status "Failed" AND carries wording
    _VAS_NOT_ENTITLED_RE recognises (refused at the gate, before processing). Any
    other 409 - a duplicate reference among them - stays ambiguous and pending.
    """
    if response is None or getattr(response, "status_code", None) != 409:
        return ""
    try:
        data = response.json()
    except ValueError:
        return ""
    r = data.get("result") if isinstance(data, dict) else None
    if not isinstance(r, dict):
        return ""
    status = r.get("status")
    message = _first_text(r.get("message")) or _msg(data)
    if (isinstance(status, str) and status.strip().upper() == "FAILED"
            and message and _VAS_NOT_ENTITLED_RE.search(message)):
        return message
    return ""


def _unanswered_evidence(response, limit: int = 300) -> tuple:
    """What an ambiguous reply (408/409/425/429/5xx) said, redacted, for the log.

    On 16 November 2026 an Ikeja prepaid PayBill came back HTTP 409 and the log
    held only the status, so nobody could tell a duplicate reference from a
    business refusal. The body still decides nothing here: the purchase stays
    PENDING and is settled by the bank's callbacks, or returned once the bank can
    no longer ask to authorise it (providers.vas_never_authorised).
    """
    if response is None:
        return None, None
    try:
        data = response.json()
    except ValueError:
        return {"http_status": response.status_code}, _trim(getattr(response, "text", "") or "", limit)
    return _response_meta(response, data), _trim(data, limit)


@_new_biller_instruction
def purchase_airtime(amount_naira, reference: str, phone: str, network: str, *,
                     source_account: str = "") -> dict:
    """Airtime purchase debiting the user's NUBAN (Client single-account variant)."""
    if not _vas_live("airtime"):
        if _mock_blocked():
            return {"success": False, "message": "Airtime is not configured"}
        return {"success": True, "mock": True, "status": "SUCCESS", "reference": reference}
    src = source_account or _vas_source()
    if not src:
        return {"success": False, "message": "Airtime is temporarily unavailable"}
    try:
        body = {"transactionReference": reference, "accountNumber": src, "network": network,
                "phoneNumber": phone, "amount": float(amount_naira),
                "securityInfo": _security_info(op="airtime", reference=reference, amount=amount_naira),
                "clientId": settings.WEMA.get("CHANNEL_ID", "")}
        resp = _post("airtime", "/api/Airtime/Client/PurchaseAirtime", body)
        data = resp.json()
        return _vas_submitted("airtime", reference, resp, data,
                              _parse_vas(data, reference, http_status=resp.status_code))
    except requests.RequestException as exc:
        return _vas_unanswered("airtime", reference, exc)


def _flatten_data_plans(result, network: str = "") -> list:
    """Flatten ALAT's GetDataPlans envelope (result[] of {networkProvider,
    dataPackages[]: {id, name, amount, validity_Period, ...}}) into normalised plan
    rows. Each row's ``code`` is the dataPackage ``id`` — the integer packageCode
    PurchaseData expects. Optionally filter to one network (normalised substring)."""
    want = re.sub(r"[^a-z0-9]", "", network.lower()) if network else ""
    rows = []
    for grp in result if isinstance(result, list) else []:
        if not isinstance(grp, dict):
            continue
        prov = str(grp.get("networkProvider") or grp.get("network") or "")
        if want and want not in re.sub(r"[^a-z0-9]", "", prov.lower()):
            continue
        for pkg in grp.get("dataPackages") or grp.get("packages") or []:
            if not isinstance(pkg, dict):
                continue
            rows.append({
                "code": str(pkg.get("id") or pkg.get("packageCode") or ""),
                "name": pkg.get("name") or pkg.get("dataPlan") or "",
                "amount": pkg.get("amount"),
                "network": prov,
                "validity": pkg.get("validity_Period") or pkg.get("validity") or "",
                "description": pkg.get("description") or "",
            })
    return rows


def get_data_plans(network: str = "") -> dict:
    """Wema's own data-plan catalog, flattened to {code, name, amount, network,
    validity, description} rows (``code`` = the dataPackage id PurchaseData wants).

    ALAT returns every network in one call, nested as result[].dataPackages[]
    (no server-side network filter), so `network` filters client-side."""
    if not _vas_live("airtime"):
        if _mock_blocked():
            return {"success": False, "message": "Data is not configured"}
        return {"success": True, "mock": True, "plans": []}
    try:
        data = _get("airtime", "/api/Data/GetDataPlans").json()
        ok = _ok(data)
        return {"success": ok,
                "plans": _flatten_data_plans(data.get("result", []) or [], network),
                "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


@_new_biller_instruction
def purchase_data(amount_naira, reference: str, phone: str, network: str, package_code: str, *,
                  source_account: str = "") -> dict:
    """Data purchase (Client single-account). `package_code` is Wema's plan code."""
    if not _vas_live("airtime"):
        if _mock_blocked():
            return {"success": False, "message": "Data is not configured"}
        return {"success": True, "mock": True, "status": "SUCCESS", "reference": reference}
    src = source_account or _vas_source()
    if not src:
        return {"success": False, "message": "Data is temporarily unavailable"}
    try:
        body = {"transactionReference": reference, "accountNumber": src, "phoneNumber": phone,
                # int32 in the bank's spec; a quoted number is refused by strict parsers.
                "packageCode": _as_int(package_code), "amount": float(amount_naira), "network": network,
                "securityInfo": _security_info(op="data", reference=reference, amount=amount_naira),
                "clientId": settings.WEMA.get("CHANNEL_ID", "")}
        resp = _post("airtime", "/api/Data/Client/PurchaseData", body)
        data = resp.json()
        return _vas_submitted("data", reference, resp, data,
                              _parse_vas(data, reference, http_status=resp.status_code))
    except requests.RequestException as exc:
        return _vas_unanswered("data", reference, exc)


def _bill_package_id(value) -> int | None:
    """ALAT's packageId is a positive int32, never a biller id or legacy code."""
    code = str(value).strip()
    if not code.isascii() or not code.isdecimal() or len(code) > 10:
        return None
    number = int(code)
    return number if 0 < number <= 2_147_483_647 else None


def _valid_bill_package(package, biller) -> bool:
    """Check the nested package ID and explicit parent ID when ALAT supplies one."""
    return (isinstance(package, dict)
            and _bill_package_id(package.get("id")) is not None
            and (package.get("billerId") is None
                 or str(package["billerId"]) == str(biller.get("id"))))


def _flatten_bills(result) -> list:
    """Flatten ALAT's GetAllBills envelope (result[] categories -> billers[] ->
    packages[]) into purchasable rows keyed by the PackageViewModel ``id`` — the
    integer packageId ValidateCustomer / PayBill expect. A biller without a valid
    package is not a purchasable row; its id is not a package id."""
    rows = []
    for cat in result if isinstance(result, list) else []:
        if not isinstance(cat, dict):
            continue
        cat_name = cat.get("name") or ""
        billers = cat.get("billers")
        for biller in billers if isinstance(billers, list) else []:
            if not isinstance(biller, dict):
                continue
            base = {"biller": biller.get("name") or "", "biller_id": biller.get("id"),
                    "category": cat_name, "identifier": biller.get("identifier") or "",
                    "requires_validation": bool(biller.get("requiredValidation")),
                    "charge": biller.get("charge")}
            pkgs = biller.get("packages") or []
            if isinstance(pkgs, list):
                for pkg in pkgs:
                    if not _valid_bill_package(pkg, biller):
                        continue
                    rows.append({**base, "code": str(pkg["id"]),
                                 "name": pkg.get("name") or biller.get("name") or "",
                                 "amount": pkg.get("amount"),
                                 "is_amount_editable": pkg.get("isAmountEditable"),
                                 "min_amount": pkg.get("minAmount"),
                                 "max_amount": pkg.get("maxAmount")})
    return rows


def get_bills() -> dict:
    """Wema biller catalog, flattened to {code, name, amount, biller, category,
    identifier, requires_validation, charge} rows (``code`` = the packageId
    ValidateCustomer / PayBill want). ALAT nests it as
    result[] categories -> billers[] -> packages[]."""
    if not _vas_live("bills"):
        if _mock_blocked():
            return {"success": False, "message": "Bills are not configured"}
        return {"success": True, "mock": True, "bills": []}
    try:
        response = _get("bills", "/api/BillsPayment/GetAllBills")
        data = response.json()
        result = data.get("result") if isinstance(data, dict) else None
        ok = 200 <= response.status_code < 300 and _ok(data) and isinstance(result, list)
        if not ok:
            return {"success": False, "bills": [], "message": "Bank bill catalogue unavailable", "raw": data}
        return {"success": True, "bills": _flatten_bills(result), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)
    except ValueError:
        return {"success": False, "bills": [], "message": "Unreadable bank bill catalogue"}


def _bill_customer_address(result: dict) -> str:
    """The customer's address from a ValidateCustomer result, whatever ALAT calls it.

    customerAddress (their card-issue spelling) and address are tried first; then any
    field whose name contains "address", at the top level or one level down (some
    billers put customer details in a nested object such as otherInfo).
    """
    def pick(obj):
        if not isinstance(obj, dict):
            return ""
        for key in ("customerAddress", "address", "Address", "CustomerAddress"):
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for key, value in obj.items():
            if "address" in str(key).lower() and isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    found = pick(result)
    if found:
        return found[:200]
    for value in (result or {}).values():
        found = pick(value)
        if found:
            return found[:200]
    return ""


def validate_bill_customer(identifier: str, package_id: str) -> dict:
    """Validate a bill customer identifier (meter/smartcard) -> customer name + address.

    The ADDRESS is read as well as the name. providers.vtu_verify_customer has always
    returned a ``customer_address`` and the electricity flow shows it on the confirm
    card and persists it on the ledger row — it is how a customer catches a mistyped
    meter number before paying. This parser did not read the field at all, so on this
    rail the address was silently always empty: the confirm card showed a name and a
    blank address, and the receipt had nothing to check against.

    VERIFY-BEFORE-LIVE, like the rest of this client: ALAT's exact field spelling is
    not confirmed from CI, so all the plausible ones are read defensively and a miss
    degrades to "" (the pre-existing behaviour) rather than an error.
    """
    if not _vas_live("bills"):
        if _mock_blocked():
            return {"success": False, "message": "Bills are not configured"}
        return {"success": True, "mock": True, "name": "ADEYEMI WILLIAM",
                "address": "12 Marina Road, Lagos"}
    code = _bill_package_id(package_id)
    if code is None:
        return {"success": False, "message": "This biller package is not configured correctly."}
    try:
        body = {"channelId": settings.WEMA.get("CHANNEL_ID", ""), "identifier": identifier,
                "packageId": code}
        response = _post("bills", "/api/BillsPayment/ValidateCustomer", body)
        data = response.json()
        result = data.get("result") if isinstance(data, dict) else None
        r = result if isinstance(result, dict) else {}
        # ALAT distinguishes transport success from identifier validation.
        # Older successful responses omit isValidated and still return a name.
        valid_envelope = 200 <= response.status_code < 300 and _ok(data) and bool(r)
        if not valid_envelope or r.get("isValidated", True) is not True:
            invalid_identifier = valid_envelope and r.get("isValidated") is False
            # Without this a refused check left no trace: on 16 Nov 2026 every Ikeja
            # meter failed for over ten minutes after a key change and the logs
            # held nothing. Status, flags and the bank's message only - no identifier.
            log.warning("wema_bill_validate_failed package=%s meta=%s is_validated=%s "
                        "result_message=%r", _log_safe(str(package_id)),
                        _response_meta(response, data), r.get("isValidated"),
                        _log_safe(_first_text(r.get("message")) or ""))
            return {"success": False,
                    "message": ("The selected biller could not verify this customer number."
                                if invalid_identifier else
                                "The biller could not verify this customer number. Please try again."),
                    "raw": data}
        address = _bill_customer_address(r)
        if not address:
            # Field NAMES only (never values), so the real spelling can be read
            # from the logs: the confirm card showed "Not provided by the disco"
            # for an Ikeja meter on 16 Nov 2026 with the two spellings tried before.
            log.info("wema_bill_validate_no_address keys=%s", sorted(str(k) for k in r)[:30])
        return {"success": True,
                "name": r.get("customerName") or r.get("name", ""),
                "address": address,
                "raw": data}
    except requests.RequestException as exc:
        # Flagged like the name enquiry: the meter/smartcard was never checked,
        # so the chat must not tell the customer to check their number.
        return {**_unreachable(exc), "unreachable": True}
    except ValueError:
        # An unreadable body (a gateway error page) is no answer either.
        return {"success": False, "unreachable": True,
                "message": "The biller returned an unreadable validation response."}


#: Field names a prepaid-meter token could arrive under. A PREPAID electricity
#: purchase is worthless without it — the customer types the token into the meter to
#: get the units, and a receipt that omits it is money spent on nothing they can use,
#: recoverable only by calling support. _parse_vas returns only the settle/refund
#: shape, so the token was being dropped on the floor and every prepaid receipt went
#: out tokenless. VERIFY-BEFORE-LIVE, like the rest of this client: ALAT's exact
#: spelling is not confirmable from CI, so the plausible ones are all read and a miss
#: degrades to no token rather than an error.
#: A bare "pin" is deliberately NOT read: it is generic enough to be something else
#: entirely, and this value is printed on a customer receipt.
_TOKEN_FIELDS = ("token", "meterToken", "rechargePin", "rechargeToken",
                 "purchaseToken", "creditToken", "stdToken")


#: Text fields a bill's token can be written into ("Token: 1234-5678-...").
_TOKEN_TEXT_FIELDS = ("message", "narration", "title", "description")
#: A meter token has 16 to 24 digits (20 for the STS tokens Nigerian discos issue),
#: written plain or in groups separated by one space or dash. Nothing else a bill
#: response carries has that many digits and no more: account numbers have 10,
#: phone and meter numbers 11 to 13, and NIP session ids 30.
_METER_TOKEN_DIGITS = (16, 24)
_GROUPED_DIGITS = re.compile(r"\d+(?:([ -])\d+(?:\1\d+)*)?")
_TOKEN_WORD = re.compile(r"\btoken\b", re.I)


def _meter_token_shape(text: str) -> str:
    """``text`` itself when the whole of it is shaped like a meter token, else ""."""
    text = str(text or "").strip()
    match = _GROUPED_DIGITS.fullmatch(text)
    digits = len(re.sub(r"\D", "", text)) if match else 0
    low, high = _METER_TOKEN_DIGITS
    return text if low <= digits <= high else ""


def _token_in_text(text) -> str:
    """The token written after the word "token" in a message, or ""."""
    text = str(text or "")
    for word in _TOKEN_WORD.finditer(text):
        tail = text[word.end():word.end() + 80]
        start = re.search(r"\d", tail)
        if start is None or start.start() > 15:
            continue
        run = _GROUPED_DIGITS.match(tail, start.start())
        groups, separator = re.split(r"[ -]", run.group()), run.group(1) or ""
        # Stop at the token's 20 digits: a separator also separates the token
        # from whatever number follows it ("... 7890 23.4kWh").
        kept, count = [], 0
        for group in groups:
            if count >= 20:
                break
            kept.append(group)
            count += len(group)
        token = _meter_token_shape(separator.join(kept))
        if token:
            return token
    return ""


def _vas_token(data: dict) -> str:
    """The prepaid-meter token in a bills response or callback, or "" when there isn't one.

    Looked for in the purchase ``result``, the callback's ``data`` envelope and the
    top level: first under a field named for it, then in ``value`` (live results
    carry one the published schema does not list), then written into a message.
    ``value`` and messages are read only when what they hold is shaped like a
    token, so an amount, an account number or a reference is never taken for one.
    """
    if not isinstance(data, dict):
        return ""
    sources = [source for source in (data.get("result"), data.get("data"), data)
               if isinstance(source, dict)]
    for source in sources:
        for field in _TOKEN_FIELDS:
            value = str(source.get(field) or "").strip()
            if value:
                return value
    for source in sources:
        value = source.get("value")
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            token = _meter_token_shape(str(value))
            if token:
                return token
    for source in sources:
        for field in _TOKEN_TEXT_FIELDS:
            token = _token_in_text(source.get(field))
            if token:
                return token
    return ""


@_new_biller_instruction
def pay_bill(amount_naira, reference: str, *, package_id: str, identifier: str, source_account: str = "",
             email: str = "", phone: str = "", name: str = "", charge=0) -> dict:
    """Pay a bill debiting the user's NUBAN (Client PayBill variant).

    Carries the prepaid-meter ``token`` through when the response has one — see
    _TOKEN_FIELDS for why that matters and how loosely it is read.
    """
    if not _vas_live("bills"):
        if _mock_blocked():
            return {"success": False, "message": "Bills are not configured"}
        # Marked MOCK in the value itself: it reaches a receipt, and a plausible-looking
        # string there would be indistinguishable from a real meter token.
        return {"success": True, "mock": True, "status": "SUCCESS", "reference": reference,
                "token": "MOCK-0000-0000-0000-0000"}
    src = source_account or _vas_source()
    if not src:
        return {"success": False, "message": "Bill payment is temporarily unavailable"}
    code = _bill_package_id(package_id)
    if code is None:
        return {"success": False, "message": "This biller package is not configured correctly."}
    try:
        body = {"clientId": settings.WEMA.get("CHANNEL_ID", ""), "customerAccount": src,
                "amount": float(amount_naira), "charge": float(charge),
                "transactionReference": reference, "packageId": code,
                "customerIdentifier": identifier, "customerEmail": email,
                "customerPhoneNumber": _local_phone(phone), "customerName": name,
                "securityInfo": _security_info(op="bill", reference=reference, amount=amount_naira)}
        resp = _post("bills", "/api/Shared/PayBill", body)
        data = resp.json()
        res = _vas_submitted("bills", reference, resp, data, _parse_vas(
            data, reference, product="bills", http_status=resp.status_code))
        if not res.get("success") and not res.get("pending"):
            _log_bill_refusal(reference, resp, body)
        token = _vas_token(data)
        return {**res, "token": token} if token else res
    except requests.RequestException as exc:
        _log_bill_refusal(reference, getattr(exc, "response", None), body)
        return _vas_unanswered("bills", reference, exc)


def _local_phone(phone: str) -> str:
    """A Nigerian number in the local 11-digit form the other ALAT products take
    ("08031234567"). PayBill went out with "2348031234567" while airtime, which
    the bank accepts, sends the local form; anything else is left as given."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 13 and digits.startswith("234"):
        return "0" + digits[3:]
    return str(phone or "")


def _body_shape(body: dict) -> dict:
    """Each field we sent, as type and length only: enough for the bank to compare
    with what it expects, without a single value leaving the building."""
    shape = {}
    for key, value in (body or {}).items():
        if value is None:
            shape[key] = "null"
        elif isinstance(value, bool):
            shape[key] = "bool"
        elif isinstance(value, (int, float)):
            shape[key] = type(value).__name__ + ("" if value else ":0")
        else:
            shape[key] = f"str:{len(str(value))}" if str(value) else "str:empty"
    return shape


def _log_bill_refusal(reference: str, response, body: dict) -> None:
    """Everything the bank said about a refused PayBill, and the shape of what we
    sent. Until 16 Nov 2026 only the first 300 characters of the reply were kept,
    which cut it off exactly where errorMessages begins - the bank's own reason
    for every "Authentication Failed" was never seen on our side."""
    if response is None:
        return
    try:
        data = response.json()
    except ValueError:
        data = {"text": getattr(response, "text", "") or ""}
    result = data.get("result") if isinstance(data, dict) else None
    errors = {
        "http_status": getattr(response, "status_code", None),
        "status": (result or {}).get("status") if isinstance(result, dict) else None,
        "message": (result or {}).get("message") if isinstance(result, dict) else None,
        "errorMessage": data.get("errorMessage") if isinstance(data, dict) else None,
        "errorMessages": data.get("errorMessages") if isinstance(data, dict) else None,
        "request_id": _gateway_request_id(getattr(response, "headers", {}) or {}),
    }
    log.error("wema_bill_refused ref=%s detail=%s sent=%s", _log_safe(reference),
              _trim(errors, 1200), json.dumps(_body_shape(body), sort_keys=True))


def vas_status(reference: str, txn_type: str = "") -> dict:
    """Requery a VAS purchase by our transactionReference (settle/refund helper).

    The airtime/data status check takes an INTEGER ``transactionType`` (1 = airtime,
    2 = data); the bills check takes only the reference. Both return the confirmed
    payment ``transactionStatus`` legend (200 success, 400 failure, 401 API/auth
    failure), decoded through a product-scoped configured map. See _parse_vas."""
    if txn_type == "remita":
        # ProcessRemitaPayment is synchronous and ALAT exposes NO Remita status
        # endpoint, so a timed-out Remita payment can't be auto-requeried — leave it
        # PENDING for manual reconciliation (never auto-settle/refund, never mis-route
        # to the airtime status endpoint).
        return {"success": False, "pending": True, "status": "REMITA_MANUAL", "reference": reference}
    product = "bills" if txn_type == "bill" else "airtime"
    if not _vas_live(product):
        if _mock_blocked():
            # This requeries an already-submitted, ambiguous purchase. Missing
            # credentials on a cron cannot prove delivery failed, so never refund.
            return {"success": False, "pending": True, "status": "UNCONFIGURED",
                    "reference": reference,
                    "message": "VAS status service is not configured"}
        return {"success": True, "mock": True, "status": "SUCCESS", "reference": reference}
    try:
        if product == "bills":
            resp = _post("bills", "/api/PartnerPayment/checktransactionstatus",
                         {"transactionReference": reference})
        else:
            resp = _post("airtime", "/api/PartnerPayment/CheckTransactionStatus",
                         {"transactionReference": reference,
                          "transactionType": 2 if txn_type == "data" else 1})
        data = resp.json()
        # Keep the legend product-scoped even though the current confirmed payment
        # values are the same (200/400/401); a future product-specific bank change
        # must not silently reinterpret another rail's in-flight rows.
        res = _parse_vas(data, reference, product=product,
                         http_status=resp.status_code, requery=True)
        # A bill that settles on REQUERY rather than synchronously must still carry
        # its prepaid token, or a late-settled purchase delivers units the customer is
        # never told how to claim. settle_or_refund copies result keys onto the row's
        # meta on success, so the token survives there for the receipt.
        token = _vas_token(data) if product == "bills" else ""
        return {**res, "token": token} if token else res
    except ValueError:
        return {"success": False, "pending": True, "status": "INVALID_RESPONSE",
                "reference": reference, "message": "Invalid bank status response"}
    except requests.RequestException as exc:
        return {"success": False, "pending": True, "message": f"Bank gateway unreachable: {exc}"}


def vas_status_entitlement(product: str = "airtime") -> tuple[bool, str]:
    """Prove current status-query access, never purchase entitlement or settlement.

    The synthetic reference moves no money. Keep transport/envelope evidence
    here: vas_status deliberately turns failed lookups into Pending to protect
    historical money, which cannot establish readiness for a new purchase.
    There is no positive cache; stale product access cannot authorize new sales.
    """
    product = {"bill": "bills", "data": "airtime"}.get(product, product)
    if product not in {"airtime", "bills"}:
        return False, "Unsupported status-query product."
    if not _vas_live(product):
        # No real status call is applicable. Credential/simulation readiness is
        # enforced separately; existing isolated mocks do not need reconciliation.
        return True, ""
    reference = f"ZITCH-PREFLIGHT-{secrets.token_hex(6).upper()}"
    body = {"transactionReference": reference}
    if product == "airtime":
        body["transactionType"] = 1
    path = ("/api/PartnerPayment/checktransactionstatus" if product == "bills"
            else "/api/PartnerPayment/CheckTransactionStatus")
    try:
        response = _post(product, path, body)
        data = response.json()
    except (requests.RequestException, ValueError, TypeError):
        return False, "Status-query service could not be verified."
    return _vas_status_access_response(data, response.status_code, reference)


def _vas_status_access_response(data, http_status, reference) -> tuple[bool, str]:
    """Accept only documented status evidence or the exact no-record envelope."""
    unavailable = (False, "Status-query service returned an unconfirmed response.")
    if not isinstance(data, dict):
        return unavailable
    # Wema answers an unprofiled channel with HTTP 400 and a plain refusal.
    # Name it, so operators ask the bank instead of debugging our parser.
    refusal = data.get("errorMessage")
    if (isinstance(refusal, str) and data.get("hasError") is True
            and (_VAS_NOT_ENTITLED_RE.search(refusal.strip().casefold())
                 or "not been profiled" in refusal.casefold())):
        return False, "Status-query product is not profiled or authentication was refused."
    if http_status != 200:
        return unavailable
    result = data.get("result")
    if result is not None and not isinstance(result, dict):
        return unavailable
    result = result or {}
    # Never echo provider text, which can contain account/reference details.
    messages = [container.get(key) for container in (data, result)
                for key in ("message", "errorMessage")]
    if any(message is not None and not isinstance(message, str) for message in messages):
        # The confirmed contract uses strings. Selecting the first string from
        # an array/object could hide contradictory refusal evidence beside it.
        return unavailable
    normalized_messages = [message.strip().casefold().rstrip(".") for message in messages if message]
    if any(_VAS_NOT_ENTITLED_RE.search(message) or "product_not_profiled" in message
           for message in normalized_messages):
        return False, "Status-query product is not profiled or authentication was refused."
    outcome = _envelope_outcome(data)
    extra_codes = ("code", "errorCode", "error_code", "responseCode",
                   "response_code", "statusCode", "status_code")
    if (any(key in container for container in (data, result) for key in extra_codes)
            or "transactionStatus" in data):
        # This endpoint's documented outcome lives in result.transactionStatus.
        # An extra transport/error code has no confirmed semantics here.
        return unavailable
    # This is the established empty synthetic-reference response, not a generic
    # HTTP404/400 or a substring match on an arbitrary provider error message.
    if (outcome is False and data.get("hasError") is True and not result
            and normalized_messages and all(message in {"record not found", "transaction not found"}
                                            for message in normalized_messages)
            and not any(data.get(key) for key in ("errors", "error", "errorMessages"))):
        return True, ""
    if any(_NEGATIVE_STATUS_RE.search(message) for message in normalized_messages):
        return unavailable
    if outcome is not True or not result:
        return unavailable
    for key, expected in (("hasError", False), ("success", True), ("successful", True)):
        if key in result and result[key] is not expected:
            return unavailable
    if "pending" in result and result["pending"] is not None and result["pending"] is not False:
        return unavailable
    returned_reference = result.get("transactionReference")
    if returned_reference is not None and returned_reference != reference:
        return unavailable
    if any(result.get(key) for key in ("errors", "error", "errorMessage", "errorMessages")):
        return unavailable
    # The confirmed PartnerPayment query contract returns integer
    # transactionStatus: 200 (success), 400 (failure), 401 (API/auth refusal).
    # Here 200/400 prove only that the query was answered; no ledger is settled.
    code = result.get("transactionStatus")
    if type(code) is not int or code not in (200, 400):
        return unavailable
    if "status" in result:
        text_status = result["status"]
        if not isinstance(text_status, str):
            return unavailable
        expected = ({"SUCCESS", "SUCCESSFUL", "SUCCESSFULL", "COMPLETED"} if code == 200
                    else {"FAILED", "FAILURE", "DECLINED", "REJECTED", "REVERSED", "NOT_PROCESSED"})
        if text_status.strip().upper() not in expected:
            return unavailable
    return True, ""


_VAS_OUTCOMES = ("success", "pending", "failed")
_VAS_OUTCOME_ALIASES = {
    # Backward-compatible parsing for an obsolete ambiguous label. Wema has since
    # confirmed 200=success; current configuration must use `200=success`. If an old
    # deployment still says success_or_pending, fail safe instead of silently
    # reinterpreting its configuration as terminal success.
    "success_or_pending": "pending",
    "pending_or_success": "pending",
    # A timeout cannot prove non-delivery. This deployed label combines a
    # terminal refusal with an ambiguous timeout; never refund from it.
    "failed_insufficient_funds_or_network_timeout": "pending",
    # On the original purchase this is a terminal refusal (the instruction was not
    # authenticated). _parse_vas overrides it to PENDING on a status requery, where
    # 401 only proves that the lookup itself failed.
    "unauthorized_authentication_failed_or_invalid_api": "failed",
}

# Which env-backed legend decodes each product's integer transactionStatus. Remita
# has its own: it is a DIFFERENT ALAT product with its own contract, and it used
# to fall through to the airtime legend by way of _parse_vas's default argument. On a
# deploy that buys Remita but not Airtime/Data — which is the shape of our
# subscription — that meant the airtime legend was never set, so every integer-shaped
# Remita result decoded to PENDING and every debited bill payment waited on a human.
_LEGEND_SETTING = {
    "airtime": "VAS_STATUS_LEGEND",
    "bills": "BILLS_STATUS_LEGEND",
    "remita": "REMITA_STATUS_LEGEND",
}


def _vas_legend(product: str) -> dict[str, str]:
    """The configured integer→outcome map for a VAS status check, or {} when unset.

    The live integration's confirmed payment legend (16 Nov 2026) is 200=success,
    400=failed, 401=unauthorized/authentication-failed/invalid-API, 404=not found and
    500=internal server error. Production maps it as
    ``200=success 400=failed 401=failed 404=pending 500=pending``: neither a 404 nor a
    500 proves the purchase did not run, so both stay pending, and a purchase the bank
    never asked to authorise is still released by providers.vas_never_authorised. This still reads a separate
    map per product from configuration: contract changes then fail closed instead of
    silently reclassifying in-flight money.

    Parsing is strict on purpose. An entry that isn't a known ``<int>=outcome`` pair
    is DROPPED with an error, not defaulted, because the fallback for an unknown code
    (leave the purchase PENDING) is the only money-safe outcome: a typo that silently
    resolved to ``success`` would settle undelivered top-ups.
    """
    setting = _LEGEND_SETTING.get(product)
    if setting is None:
        return {}
    raw = str(settings.WEMA.get(setting) or "").strip()
    if not raw:
        return {}
    legend: dict[str, str] = {}
    invalid_codes = set()
    for entry in raw.replace(",", " ").split():
        code, sep, outcome = entry.partition("=")
        outcome = outcome.strip().lower()
        outcome = _VAS_OUTCOME_ALIASES.get(outcome, outcome)
        code = code.strip()
        valid_code = code.isascii() and code.isdigit() and len(code) <= 10
        if not sep or not valid_code or outcome not in _VAS_OUTCOMES:
            log.error("wema_vas_legend_bad_entry product=%s (left PENDING)", product)
            if valid_code:
                invalid_codes.add(str(int(code)))
            continue
        code = str(int(code))
        if code in legend and legend[code] != outcome:
            invalid_codes.add(code)
        legend[code] = outcome
    for code in invalid_codes:
        # Order must never decide a monetary outcome when config contradicts itself.
        legend.pop(code, None)
    return legend


#: 4xx codes that mean the gateway understood the request and REFUSED it, so nothing
#: was executed — the same set, and the same reasoning, as the deliberate exclusions
#: documented above _raise_if_ambiguous. A refusal is a definitive failure.
_VAS_REFUSED_HTTP = (400, 401, 403, 404, 422)
#: The subset that refuses us the PRODUCT rather than the individual request: APIM
#: answers these when the tenant is not subscribed/profiled for the ALAT product at
#: all ("You've not been profiled to use this service"). They are the only refusals a
#: REQUERY may act on — see _parse_vas.
_VAS_NOT_ENTITLED_HTTP = (401, 403)
#: The same refusal as it actually arrives: in the BODY, under HTTP 200. Narrow on
#: purpose — only wording that says the PRODUCT is closed to us, never a per-request
#: complaint, because this decides whether a customer's debit is refunded.
_VAS_NOT_ENTITLED_RE = re.compile(
    r"""(
        \bnot\s+(?:been\s+)?profiled\b
      | \bnot\s+subscribed\b
      | \bsubscription\s+(?:key\s+)?(?:is\s+)?(?:invalid|not\s+found)\b
      | \b(?:access\s+denied|unauthori[sz]ed|not\s+authori[sz]ed|forbidden)\b
      # ALAT's generic rejection, and the one a customer actually reported seeing on
      # a ₦55 top-up. It belongs here for the same reason as the rest: authentication
      # is decided BEFORE the request is processed, so a purchase refused at that gate
      # was never fulfilled and its debit must go back rather than hang.
      | \bauthentication\s+fail(?:ed|ure)\b
      | \binvalid\s+credentials?\b
    )""",
    re.I | re.X,
)


def _parse_vas(data: dict, reference: str, product: str = "airtime", *,
               http_status: int | None = None, requery: bool = False) -> dict:
    """Normalise a VAS response to the {success, pending, status, reference} shape
    settle_or_refund expects.

    Two response shapes: a purchase carries a STRING ``result.status``
    (SUCCESS/PROCESSING/…), while the PartnerPayment status-check may carry only an
    INTEGER ``result.transactionStatus``. The confirmed payment legend is 200
    success, 400 failure and 401 API/auth failure. On the integer-only shape the
    outcome is still decided by the configured
    legend (``WEMA_VAS_STATUS_LEGEND`` / ``WEMA_BILLS_STATUS_LEGEND``); with no
    legend, or for a code the legend doesn't cover, we report ``pending`` — never
    auto-settle (which would strand a failed purchase debited) or auto-refund (which
    would double-spend a delivered one) on an un-decodable code — and surface the raw
    code for review.

    ``http_status`` is what stops a REFUSED call from being read as an in-flight one.
    A refusal carries no status string, so without it the "no status ⇒ pending" default
    below swallowed the refusal and the debit hung forever: production sat on six
    airtime rows the gateway was answering "You've not been profiled to use this
    service" — requeried every ten minutes, never settling, never refunding, the
    customer debited the whole time. A non-ambiguous 4xx is the gateway saying it
    understood and refused, so nothing was executed and a definitive failure is the
    truthful answer. Transport-ambiguous 408/409/425/429/5xx responses are raised
    before parsing and remain pending.

    On REQUERY, every HTTP/envelope error is a failure of the lookup, NOT a
    verdict on the earlier purchase. It must stay pending, even if an error body
    also contains a numeric code which a configured legend recognises."""
    if not isinstance(data, dict):
        return {"success": False, "pending": True, "status": "INVALID_RESPONSE",
                "reference": reference}
    r = data.get("result", {}) or {}
    if not isinstance(r, dict):
        r = {}
    raw_status = r.get("status")
    if raw_status is None and "transactionStatus" not in r:
        raw_status = data.get("status")
    # Envelope booleans describe the API call, never the purchase outcome.
    status = raw_status.strip().upper() if isinstance(raw_status, str) else ""
    envelope_outcome = _envelope_outcome(data)
    # A refusal is settled FIRST, ahead of every branch below, because a request the
    # gateway declined to execute has no outcome for them to read: no status string to
    # trust, and no transactionStatus worth decoding against a legend.
    #
    # What the refusal PROVES depends entirely on which request was refused, and the
    # two cases are opposite:
    #
    #   PURCHASE  - refused before it ran, so nothing was executed and the debit must
    #               go back. Any 4xx, or an entitlement refusal in the body, is a
    #               definitive failure.
    #   REQUERY   - the refusal is of the QUESTION, not of the purchase. Selling
    #               airtime and reading its status are DIFFERENT ALAT products with
    #               separate entitlements: this tenant's purchases authenticate on the
    #               Wallet Services subscription while PartnerPayment status answers
    #               "You've not been profiled to use this service". So a refused lookup
    #               says nothing about whether the units were delivered, and refunding
    #               on it could pay a customer back for airtime they already received.
    #               It stays PENDING and is flagged, never settled.
    #
    # An earlier version of this function read the requery refusal as proof that the
    # purchase had not run. That was wrong for the reason above, and it is the reading
    # this comment exists to stop coming back.
    refused_message = _first_text(r.get("message")) or _msg(data)
    # ALAT does not always put the refusal in the status line. Production answers an
    # un-entitled product with HTTP *200*, hasError true and the refusal in the body,
    # which a status-code check cannot see. Requires the error envelope as well as the
    # wording, so a delivered purchase that merely mentions authorisation is untouched.
    refused_body = (_envelope_outcome(data) is False
                    and bool(_VAS_NOT_ENTITLED_RE.search(refused_message)))
    if requery:
        # 401/403 (no entitlement for the status product) and the body-borne form of
        # the same refusal. Both mean "we cannot read this"; neither means "it failed".
        if http_status in _VAS_NOT_ENTITLED_HTTP or refused_body:
            log.warning("wema_vas_lookup_refused ref=%s product=%s http_status=%s "
                        "message=%r (outcome unknown — held PENDING, not refunded)",
                        _log_safe(reference), product, http_status,
                        _log_safe(refused_message))
            return {"success": False, "pending": True, "lookup_refused": True,
                    "status": "", "reference": r.get("transactionReference", reference),
                    "message": refused_message, "raw": data}
        if ((http_status is not None and not 200 <= http_status < 300)
                or envelope_outcome is not True):
            return {"success": False, "pending": True, "status": "LOOKUP_ERROR",
                    "reference": reference, "message": refused_message, "raw": data}
        returned_reference = str(r.get("transactionReference") or "").strip()
        if returned_reference and returned_reference != reference:
            return {"success": False, "pending": True, "status": "REFERENCE_MISMATCH",
                    "reference": reference, "raw": data}
        if status and "transactionStatus" in r:
            text_outcome = ("success" if status in ("SUCCESS", "SUCCESSFUL", "SUCCESSFULL", "COMPLETED")
                            else "failed" if status in ("FAILED", "FAILURE", "DECLINED", "REJECTED", "REVERSED", "NOT_PROCESSED")
                            else "pending")
            code_outcome = _vas_legend(product).get(str(r["transactionStatus"]).strip())
            if code_outcome is not None and code_outcome != text_outcome:
                return {"success": False, "pending": True, "status": "CONFLICTING_STATUS",
                        "reference": reference, "raw": data}
    elif http_status in _VAS_REFUSED_HTTP or refused_body:
        log.error("wema_vas_refused ref=%s product=%s http_status=%s "
                  "by=%s message=%r (definitive failure — refunding, not left pending)",
                  _log_safe(reference), product, http_status,
                  "http" if http_status in _VAS_REFUSED_HTTP else "envelope",
                  _log_safe(refused_message))
        return {"success": False, "pending": False, "status": f"REFUSED_{http_status}",
                "reference": r.get("transactionReference", reference),
                "message": refused_message, "raw": data}
    if not status and "transactionStatus" in r:
        code = r.get("transactionStatus")
        outcome = _vas_legend(product).get(str(code).strip())
        # The same 401 legend has opposite evidentiary value depending on which
        # request returned it: direct purchase => refused; status query => lookup
        # failed, original delivery unknown. Never refund from a failed lookup.
        if requery and str(code).strip() == "401":
            outcome = "pending"
        if envelope_outcome is None:
            outcome = "pending"
        elif envelope_outcome is False and outcome != "failed":
            # A direct/requery response that simultaneously says the envelope
            # failed and the payment succeeded is contradictory. Hold it rather
            # than settling or refunding from field precedence.
            outcome = "pending"
        # `code` is the gateway's, not ours: it is whatever JSON arrived in
        # transactionStatus, so it is sanitised alongside the reference rather than
        # trusted to be the small integer the enum documents.
        if outcome is None:
            log.warning("wema_vas_status_code ref=%s product=%s transactionStatus=%s "
                        "(no legend entry — left pending)",
                        _log_safe(reference), product, _log_safe(code))
        else:
            log.info("wema_vas_status_decoded ref=%s product=%s transactionStatus=%s -> %s",
                     _log_safe(reference), product, _log_safe(code), outcome)
        return {"success": outcome == "success", "pending": outcome in (None, "pending"),
                "status": f"CODE_{code}",
                "reference": r.get("transactionReference", reference),
                "message": _msg(data), "raw": data}
    ok = envelope_outcome is True
    ref = r.get("transactionReference", reference)
    msg = r.get("message") or _msg(data)
    # hasError=false is NOT itself a delivery confirmation. A purchase — or a requery
    # of a reference the bank never recorded — can answer hasError=false with an
    # empty/absent result and no status string; settling on that would mark an
    # undelivered top-up Successful with no refund. Require a positive status signal,
    # mirroring the integer-only branch above, which also refuses to guess.
    if not status:
        return {"success": False, "pending": True, "status": "",
                "reference": ref, "message": msg, "raw": data}
    # An explicit failure string must refund, not settle — previously any non-pending
    # status with hasError=false was treated as success, so a FAILED/DECLINED buy left
    # the customer debited for nothing.
    if envelope_outcome is None:
        return {"success": False, "pending": True, "status": status,
                "reference": ref, "message": msg, "raw": data}
    if status in ("FAILED", "FAILURE", "DECLINED", "REJECTED", "REVERSED", "NOT_PROCESSED"):
        return {"success": False, "pending": False, "status": status,
                "reference": ref, "message": msg, "raw": data}
    if envelope_outcome is False:
        return {"success": False, "pending": True, "status": "CONFLICTING_ENVELOPE",
                "reference": ref, "message": msg, "raw": data}
    success = ok and status in ("SUCCESS", "SUCCESSFUL", "SUCCESSFULL", "COMPLETED")
    return {"success": success, "pending": not success, "status": status,
            "reference": ref, "message": msg, "raw": data}


# ---------------------------------------------------------------------------
# Remita — pay a Remita RRR (bill payment) debiting the user's NUBAN.
#
# validate_rrr -> confirm the RRR + amount before paying; pay_remita -> the money call
# (carries securityInfo; mirrors the bill/VAS contract — success => paid; a network
# error returns pending=True so the caller never refunds a maybe-paid bill).
# ---------------------------------------------------------------------------
def validate_rrr(rrr: str) -> dict:
    """Validate a Remita Retrieval Reference (RRR) -> {success, name, amount, message}."""
    if not _vas_live("remita"):
        if _mock_blocked():
            return {"success": False, "message": "Remita is not configured"}
        return {"success": True, "mock": True, "name": "ADEYEMI WILLIAM", "amount": None}
    try:
        channel = settings.WEMA.get("CHANNEL_ID", "")
        data = _get("remita", f"/api/RemitaPayment/ValidateRrr/{rrr}/{channel}").json()
        r = data.get("result") or data.get("data") or {}
        if not isinstance(r, dict):
            r = {}
        envelope = _envelope_outcome(data)
        envelope_present = any(
            key in data
            for key in (
                "status", "success", "successful", "hasError", "pending",
                "errors", "error", "errorMessage", "errorMessages",
            )
        )
        validated = r.get("isValidated") if "isValidated" in r else None
        validation_ok = validated is True if "isValidated" in r else None
        success = (
            envelope is True and validation_ok is not False
            or validation_ok is True and not envelope_present
        )
        return {"success": success,
                "name": r.get("name") or r.get("customerName", ""), "amount": _naira(r.get("amount")),
                "message": r.get("message") or _msg(data), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


@_new_biller_instruction
def pay_remita(amount_naira, reference: str, *, rrr: str, source_account: str = "", charge=0,
               email: str = "", phone: str = "", name: str = "", payer_name: str = "",
               payer_email: str = "", payer_number: str = "", description: str = "") -> dict:
    """Pay a Remita RRR debiting the user's NUBAN (ProcessRemitaPayment)."""
    if not _vas_live("remita"):
        if _mock_blocked():
            return {"success": False, "message": "Remita is not configured"}
        return {"success": True, "mock": True, "status": "SUCCESS", "reference": reference}
    src = source_account or _vas_source()
    if not src:
        return {"success": False, "message": "Remita is temporarily unavailable"}
    try:
        body = {"channelId": settings.WEMA.get("CHANNEL_ID", ""), "customerAccount": src,
                "amount": float(amount_naira), "charge": float(charge),
                "transactionReference": reference, "customerEmail": email,
                "customerPhoneNumber": phone, "customerName": name, "channelType": "API",
                "accountName": name, "rrr": rrr, "payerEmail": payer_email or email,
                "payerName": payer_name or name, "payerNumber": payer_number or phone,
                "description": description or f"Remita {rrr}",
                "securityInfo": _security_info(op="remita", reference=reference, amount=amount_naira)}
        resp = _post("remita", "/api/RemitaPayment/ProcessRemitaPayment", body)
        return _parse_vas(resp.json(), reference, product="remita",
                          http_status=resp.status_code)
    except requests.RequestException as exc:
        return {"success": False, "pending": True, "message": f"Bank gateway unreachable: {exc}"}


def remita_receipt(rrr: str) -> dict:
    """Fetch a Remita payment receipt for a paid RRR (PrintRemitaReceipt)."""
    if not _vas_live("remita"):
        return {"success": not _mock_blocked(), "mock": True, "receipt": None}
    try:
        data = _get("remita", f"/api/RemitaPayment/PrintRemitaReceipt/{rrr}").json()
        return {"success": _ok(data),
                "receipt": data.get("result") or data.get("data"), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


# ---------------------------------------------------------------------------
# Buy-Now-Pay-Later (ALAT BNPL) — external credit against the user's NUBAN.
#
# Distinct auth (merchant headers, see _bnpl_headers) and a multi-step flow: offers
# (eligibility) -> consent (accountNumber, amount, tenor) -> accept terms -> poll status
# -> liquidate. This is REAL debt: only the read-only `offers` step is exposed to end
# users today; the commitment steps (consent/accept/liquidate) are built here but gated
# behind a product/compliance decision (see the loans app).
# ---------------------------------------------------------------------------
def _bnpl_live() -> bool:
    """BNPL creates real debt: simulation and every credential fail closed."""
    if wema_simulation():
        return False
    m = settings.WEMA
    keys = m.get("KEYS") or {}
    return bool(keys.get("bnpl") and m.get("BNPL_MERCHANT_ID") and m.get("BNPL_AUTH_KEY"))


def bnpl_offers() -> dict:
    """Get the BNPL product offers a customer is eligible for (read-only)."""
    if not _bnpl_live():
        if _mock_blocked():
            return {"success": False, "message": "BNPL is not configured"}
        return {"success": True, "mock": True, "offers": []}
    try:
        data = _get("bnpl", "/api/Eligibility/productoffers").json()
        rows = data.get("result") if isinstance(data, dict) else None
        if rows is None:
            rows = data.get("data") if isinstance(data, dict) else None
        if rows is None:
            rows = data if isinstance(data, list) else [data]
        rows = rows if isinstance(rows, list) else [rows]
        ok = _ok(data) if isinstance(data, dict) and ("status" in data or "hasError" in data) else bool(rows)
        return {"success": ok, "offers": rows, "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


@_new_partnership_instruction
def bnpl_consent(account_number: str, product_amount, tenor: int, customer_reference: str, *,
                 equity_amount=0) -> dict:
    """Request BNPL consent for a loan against the NUBAN (ConsentRequest)."""
    if not _bnpl_live():
        if _mock_blocked():
            return {"success": False, "message": "BNPL is not configured"}
        return {"success": True, "mock": True, "eligibility_id": "BNPL-SIM-" + secrets.token_hex(6),
                "account_name": "ADEYEMI WILLIAM"}
    try:
        data = _post("bnpl", "/api/Eligibility/ConsentRequest",
                     {"accountNumber": account_number, "productAmount": float(product_amount),
                      "equityAmount": float(equity_amount or 0), "tenor": int(tenor),
                      "customerReference": customer_reference}).json()
        r = data.get("response", {}) or {}
        if not isinstance(r, dict):
            r = {}
        return {"success": _ok(data),
                "eligibility_id": r.get("eligibilityId") or data.get("eligibilityId", ""),
                "account_name": r.get("accountName", ""),
                "message": data.get("message") or _msg(data), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def bnpl_accept_terms(eligibility_id: str, accepted: bool = True) -> dict:
    """Accept (or decline) the BNPL loan terms (AcceptTerms — a 200 No-Content endpoint)."""
    if accepted:
        blocked = _partnership_archive_result()
        if blocked is not None:
            return blocked
    if not _bnpl_live():
        return {"success": not _mock_blocked(), "mock": True}
    try:
        resp = _post("bnpl", "/api/LoanApplication/AcceptTerms",
                     {"eligibilityId": eligibility_id, "isTermsAccepted": bool(accepted)})
        if resp.status_code < 300 and not (resp.content or b"").strip():
            return {"success": True}
        try:
            data = resp.json()
        except ValueError:
            return {"success": resp.status_code < 300}
        return {"success": _ok(data), "message": _msg(data), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


def bnpl_status(customer_reference: str) -> dict:
    """Poll a BNPL loan application's status by our customer reference."""
    if not _bnpl_live():
        return {"success": not _mock_blocked(), "mock": True, "status": "PENDING"}
    try:
        # ALAT spells the query param "customeReference" (sic).
        data = _get("bnpl", "/api/LoanApplication/loan-application-status",
                    {"customeReference": customer_reference}).json()
        r = data.get("result") or data.get("data") or data
        status = (r.get("status") if isinstance(r, dict) else "") or ""
        return {"success": _ok(data), "status": str(status), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


@_new_partnership_instruction
def bnpl_liquidate(customer_reference: str, *, amount=None) -> dict:
    """Liquidate (early-repay) a BNPL loan (loan-liquidation)."""
    if not _bnpl_live():
        return {"success": not _mock_blocked(), "mock": True}
    try:
        body = {"customerReference": customer_reference}
        if amount is not None:
            body["amount"] = float(amount)
        data = _post("bnpl", "/api/LoanApplication/loan-liquidation", body).json()
        return {"success": _ok(data), "message": _msg(data), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


# ---------------------------------------------------------------------------
# Virtual Naira Card — ALAT Card-Management product (/card-management).
#
# ALAT keys a customer's virtual card by their NUBAN (accountNo), NOT a card token,
# so the "card_token" the cards app stores IS the account number. Three operations
# map to real endpoints: issue (partnerCard/virtualCard, funded at creation),
# reveal (partnerCard/virtual-card-details/{accountNo}) and a PERMANENT block
# (partnerCard/hotlistCard). ALAT's virtual-card product exposes NO reversible
# freeze and NO incremental top-up, so card_set_status(active=True) and card_fund
# report "unsupported" (the generic CARD_ISSUER, still the default, supports both) —
# they never fake a success against money/state ALAT can't move.
#
# Mock-first with a deterministic fake card offline; fails closed in production when
# unkeyed so a misconfigured deploy never fabricates a card that looks real.
#
# VERIFY-BEFORE-LIVE: issue/reveal return an OPAQUE `data` field whose structure
# isn't in the OpenAPI (masked PAN / expiry / CVV / card ref) and the virtualCard
# request's `cardKey` (card product id) must come from Wema — confirm both against
# Wema's card integration guide before go-live. (retrieveCard/{accountNo} is an
# alternative reveal endpoint if virtual-card-details doesn't return the full PAN/CVV.)
# ---------------------------------------------------------------------------
def _card_live() -> bool:
    """Whether the separately subscribed Virtual Naira Card product is live."""
    return _product_live("card")


def card_opted_in() -> bool:
    """Whether Wema should be AUTO-SELECTED as the card backend.

    Deliberately stricter than _card_live(): it requires a dedicated WEMA_CARD_KEY.
    The wallet key authenticates the product, but letting that alone flip the backend
    would silently move every wallet-keyed deploy onto the Wema card rail, which
    supports neither reversible freeze nor top-up while the generic CARD_ISSUER
    supports both. CARD_PROVIDER=wema still forces it explicitly.
    """
    keys = settings.WEMA.get("KEYS") or {}
    return bool(settings.WEMA.get("CHANNEL_ID") and keys.get("card"))


def _card_data(data: dict) -> dict:
    """Best-effort dict view of ALAT's opaque card `data`/`result` field, which the
    OpenAPI types only as a string — it may arrive as a nested object or a JSON
    string. Returns {} when it can't be read as an object."""
    d = data.get("result")
    if d is None:
        d = data.get("data")
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except (ValueError, TypeError):
            return {}
    return d if isinstance(d, dict) else {}


@_new_partnership_instruction
def card_issue(holder: str, customer_ref: str, *, account_number: str = "", email: str = "",
               phone: str = "", amount=0, address: str = "") -> dict:
    """Issue a virtual Naira card against the customer's NUBAN.

    Returns {success, card_token, brand, last4, expiry}. ALAT keys the card by the
    account number, so ``card_token`` is the NUBAN (the app reveals/blocks by it). A
    live issue needs the user's provisioned NUBAN; without one it fails closed."""
    if not _card_live():
        if _mock_blocked():
            return {"success": False, "message": "Card issuing is not configured"}
        seed = int(hashlib.sha256((account_number or customer_ref or holder or "x").encode()).hexdigest(), 16)
        return {"success": True, "mock": True,
                "card_token": account_number or ("wema_" + f"{seed % 10**12:012d}"),
                "brand": "Verve", "last4": f"{seed % 10000:04d}",
                "expiry": f"{1 + seed % 12:02d}/{29 + seed % 3}"}
    if not account_number:
        return {"success": False, "message": "Set up your Zitch account before creating a card"}
    if not settings.WEMA.get("CARD_PRODUCT_KEY"):
        return {"success": False, "message": "Card issuing is not configured"}
    try:
        body = {"emailaddress": email, "phoneNumber": phone, "amount": float(amount or 0),
                "accountNo": account_number, "customerAddress": address,
                "cardKey": settings.WEMA.get("CARD_PRODUCT_KEY", ""), "currency": "NGN"}
        data = _post("card", "/api/Partner/partnerCard/virtualCard", body).json()
        # Do not coerce gateway strings: ``"false"`` and ``"failed"`` are
        # truthy in Python but are explicit negative evidence, not success.
        # One strict decision across the whole envelope. Checking one positive
        # field first would let ``successful: true`` override a simultaneous
        # ``hasError: true`` / ``status: false`` and falsely claim issuance.
        ok = _envelope_outcome(data) is True
        d = _card_data(data)
        pan = str(d.get("maskedPan") or d.get("cardPan") or d.get("cardNumber") or "")
        return {"success": ok, "card_token": account_number,
                "brand": d.get("scheme") or d.get("brand") or "Verve",
                "last4": pan[-4:] if pan else "",
                "expiry": d.get("expiryDate") or d.get("expiry") or "",
                "message": _msg(data), "raw": data}
    except requests.RequestException as exc:
        # Issuance is a non-idempotent POST.  A lost response cannot prove that
        # no card was created, so callers must hold the durable intent for review.
        return _unreachable(exc, pending=True)


def card_set_status(card_token: str, active: bool, *, masked_pan: str = "") -> dict:
    """Block a virtual card (permanent hotlist). ``card_token`` is the NUBAN.

    ALAT has no reversible freeze, so unfreezing (active=True) is reported
    unsupported rather than faked; blocking (active=False) hotlists the card
    permanently (also passes the masked PAN when the caller has it)."""
    # This is a provider capability, not a live-credentials condition. Never let
    # simulation/mock mode teach a direct or admin caller that a permanent Wema
    # hotlist can be reversed.
    if active:
        return {"success": False, "unsupported": True, "permanent_block": True,
                "message": "This card was blocked and can't be reactivated — request a new card."}
    if not _card_live():
        if _mock_blocked():
            return {"success": False, "message": "Card issuing is not configured"}
        return {"success": True, "mock": True, "permanent_block": True}
    try:
        data = _post("card", "/api/Partner/partnerCard/hotlistCard", {},
                     params={"maskedPan": masked_pan, "accountNumber": card_token}).json()
        outcome = _envelope_outcome(data)
        return {
            "success": outcome is True,
            "pending": outcome is None,
            "permanent_block": True,
            "message": _msg(data),
            "raw": data,
        }
    except requests.RequestException as exc:
        # Hotlisting is an irreversible POST. A lost response may mean the card
        # is already permanently blocked, so local state must not guess either
        # success or failure until a reload/requery confirms it.
        return {**_unreachable(exc, pending=True), "permanent_block": True}


@_new_partnership_instruction
def card_fund(card_token: str, amount) -> dict:
    """Incremental top-up. ALAT's virtual card is funded at issue and exposes no
    top-up endpoint, so a live call reports unsupported (the caller refunds the
    debit) rather than faking a success against a card it can't move."""
    # Unsupported by the product in every environment. Returning mock success in
    # development would hide integration bugs and advertise a capability that can
    # never work after go-live.
    return {"success": False, "unsupported": True,
            "message": "Top-up isn't supported for this card"}


def card_reveal(card_token: str) -> dict:
    """Fetch card details for a one-time reveal (never persisted). ``card_token`` is
    the NUBAN ALAT keys the card by."""
    if not _card_live():
        if _mock_blocked():
            return {"success": False, "message": "Card issuing is not configured"}
        seed = int(hashlib.sha256(card_token.encode()).hexdigest(), 16)
        pan = "5061" + "".join(str((seed >> (i * 4)) % 10) for i in range(12))
        return {"success": True, "mock": True, "pan": pan, "cvv": f"{seed % 1000:03d}"}
    try:
        data = _get("card", f"/api/Partner/partnerCard/virtual-card-details/{card_token}").json()
        d = _card_data(data)
        # Contradictory flags are unknown, not success; a reveal response must
        # not expose card details unless its complete envelope is explicitly
        # positive.
        ok = _envelope_outcome(data) is True
        return {"success": ok and bool(d),
                "pan": d.get("cardPan") or d.get("cardNumber") or d.get("pan", ""),
                "cvv": d.get("cvv") or d.get("cvv2", ""), "raw": data}
    except requests.RequestException as exc:
        return _unreachable(exc)


# ---------------------------------------------------------------------------
# KYC — Nigeria identity (BVN / NIN / vNIN)
#
# ALAT has NO standalone BVN/NIN/vNIN lookup: its "Full KYC" product opens/upgrades
# accounts and returns the holder's name only AFTER a full OTP account-creation
# round-trip. So identity is verified by the NUBAN provisioning flow (the
# /api/wallet/wema/* endpoints -> create_wallet_request / validate_wallet_otp /
# get_account_details), and the holder name ALAT returns is name-matched against the
# user's registered name (holder_name_mismatch) before the KYC tier is lifted — see
# wallet.views.wema_wallet_verify_otp.
#
# The verify_bvn / verify_nin / verify_vnin entry points are kept for the
# provider-agnostic contract but no longer call a (non-existent) lookup endpoint: in
# production they direct the caller to account setup; dev/tests keep a mock so the
# offline KYC flow still exercises. Identity NEVER mock-passes in production, so a
# misconfigured deploy can't fabricate one.
# ---------------------------------------------------------------------------
def _name_tokens(name: str) -> set:
    """Significant lowercased word tokens of a holder name (drops 1-char bits),
    for tolerant BVN/NIN name comparison."""
    return {t for t in re.sub(r"[^a-z ]", " ", (name or "").lower()).split() if len(t) > 1}


def holder_name_mismatch(supplied: str, resolved: str) -> bool:
    """Fail-closed legal-name comparison for identity-backed onboarding.

    Names must be present on both sides and share at least two significant tokens
    (normally first name + surname). Order and extra middle names are tolerated,
    but one common name is not enough evidence to lift a financial KYC tier.
    Missing/unreadable bank data is a mismatch and routes the customer to review.

    Used to name-match the holder record ALAT returns during NUBAN provisioning
    against the user's registered name before the KYC tier is lifted, so a BVN/NIN
    that demonstrably belongs to someone else can't lift the requester's tier."""
    a, b = _name_tokens(supplied), _name_tokens(resolved)
    return not (a and b and len(a & b) >= 2)


def _identity_unavailable_standalone() -> dict:
    """What verify_* returns in production: ALAT can't verify a number standalone, so
    route the user to account setup, where provisioning does the real name-matched
    check. otp_required signals the app to run the NUBAN OTP flow."""
    return {"success": False, "otp_required": True,
            "message": "Verify your identity when you set up your Zitch account."}


def verify_bvn(bvn: str, name: str = "", date_of_birth: str = "", mobile: str = "") -> dict:
    """BVN verification entry point (provider-agnostic contract).

    ALAT has no standalone BVN lookup — verification happens in the name-matched
    NUBAN account-creation flow. In production this directs the caller there; dev and
    tests keep a mock so the offline flow still works."""
    if len(bvn) != 11 or not bvn.isdigit():
        return {"success": False, "message": "BVN must be 11 digits"}
    if mock_disabled_in_prod():
        return _identity_unavailable_standalone()
    return {"success": True, "mock": True, "first_name": "", "last_name": ""}


def verify_nin(nin: str, name: str = "") -> dict:
    """NIN verification entry point — see verify_bvn. ALAT has no standalone NIN
    lookup; verification is the name-matched NUBAN account-creation flow."""
    if len(nin) != 11 or not nin.isdigit():
        return {"success": False, "message": "NIN must be 11 digits"}
    if mock_disabled_in_prod():
        return _identity_unavailable_standalone()
    return {"success": True, "mock": True, "first_name": "", "last_name": ""}


def verify_vnin(vnin: str, name: str = "") -> dict:
    """Virtual-NIN (16-char) verification entry point — see verify_bvn. No standalone
    ALAT lookup; verification is the name-matched NUBAN account-creation flow."""
    if not vnin or len(vnin) != 16:
        return {"success": False, "message": "Virtual NIN must be 16 characters"}
    if mock_disabled_in_prod():
        return _identity_unavailable_standalone()
    return {"success": True, "mock": True, "first_name": "", "last_name": ""}


# ---------------------------------------------------------------------------
# Diagnostics — mirrors mono diagnostics
# ---------------------------------------------------------------------------
# Names and free text a transfer answer echoes back: the recipient's name and
# the customer's own note. Kept in the forensic table, never in a log line.
_LOG_ONLY_REDACT = frozenset({
    "narration", "remark", "remarks", "description", "destinationaccountname",
    "beneficiaryname", "sendername", "customername", "originatorname", "name",
    "firstname", "lastname", "fullname",
})


def _log_redact(value):
    if isinstance(value, dict):
        return {k: "[redacted]" if str(k).lower().replace("_", "").replace("-", "") in _LOG_ONLY_REDACT
                else _log_redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_log_redact(v) for v in value]
    return value


def _trim(raw, limit: int = 500):
    """Short, printable, PII-minimised provider response for diagnostics."""
    if raw is None:
        return None
    from whatsapp.models import WebhookEvent

    safe = (WebhookEvent.redact(_log_redact(raw)) if isinstance(raw, (dict, list))
            else str(raw))
    s = safe if isinstance(safe, str) else json.dumps(safe, default=str)
    # Defence in depth for provider fields whose names are not in the known model.
    s = re.sub(r"(?<!\d)\d{10,16}(?!\d)", "[identifier redacted]", s)
    s = mask_emails(s, lambda *_: "[email redacted]")
    return s[:limit]


def wema_probe(account_number: str = "", bank_code: str = "", phone: str = "",
               bvn: str = "", nin: str = "", otp: str = "", tracking_id: str = "") -> dict:
    """Live self-test against the configured Wema gateway (returns NO secrets).

    Runs the real calls a deploy needs, so ops can see exactly what auth /
    connectivity error the sandbox returns — without the app, a NUBAN, or a shell.
    Read-only by default. Two optional provisioning steps let you create a test
    NUBAN end-to-end from the browser:
      * phone + bvn/nin              -> step 1: start creation (sends a real OTP)
      * phone + otp + tracking_id    -> step 2: validate OTP + fetch the NUBAN
    """
    out = {"config": wema_diagnostics()}
    if not (wema_live() or wema_simulation()):
        out["hint"] = ("Wema keys are not fully configured — set WEMA_CHANNEL_ID + "
                       "WEMA_WALLET_KEY (and per-product keys). No live call was made.")
        return out

    # 1) Bank list — the simplest authenticated call (debit product, `access` header).
    banks = get_banks()
    out["banks"] = {"ok": banks.get("success"), "count": len(banks.get("banks", []) or []),
                    "message": banks.get("message", ""), "raw": _trim(banks.get("raw"))}

    # 1b) …and whether OUR payout codes match the rail's. This is the read-only half
    # of `manage.py wema_banks_sync`, exposed here because a wrong bank code surfaces
    # to the user as "account enquiry failed, confirm that the account number is
    # valid" — indistinguishable from a bad account number without this comparison,
    # and not everyone operating the deploy has a shell. Bank names/codes are public
    # reference data, so nothing here is redacted. Skipped in mock mode, whose stub
    # list would report every bank as missing.
    if banks.get("success") and not banks.get("mock"):
        from transfers.services import compare_bank_codes

        cmp = compare_bank_codes(banks.get("banks") or [])
        out["bank_codes"] = {
            "ok": cmp["ok"], "agree": len(cmp["agree"]), "rail_count": cmp["remote_count"],
            # Only the actionable rows travel — the agreeing ones are just a count.
            "differ": cmp["differ"], "ambiguous": cmp["ambiguous"], "unmatched": cmp["unmatched"],
            # Each unmatched bank carries its own shortlist of likely rail names
            # (see `suggestions` on those rows); only the COUNT of the rail's
            # leftovers travels, because the live rail returns ~1000 of them and
            # the full list buried the names that mattered.
            "rail_unmatched_count": cmp["rail_unmatched_count"],
            "hint": ("Codes match the rail." if cmp["ok"] else
                     "Recipient resolution uses these codes; a wrong one reads to the user as "
                     "'account enquiry failed'. Fix from Django admin (Banks -> Sync bank codes "
                     "from the payout rail) or `manage.py wema_banks_sync --apply`."),
        }

    # 2) Name enquiry — the read used before every transfer.
    if account_number and bank_code:
        enq = resolve_account(account_number, bank_code)
        out["name_enquiry"] = {"ok": enq.get("success"), "name": enq.get("name", ""),
                               "message": enq.get("message", ""), "raw": _trim(enq.get("raw"))}

    # 3) Data plans — tests the airtime/VAS product subscription (read-only).
    plans = get_data_plans()
    out["airtime_product"] = {"ok": plans.get("success"), "message": plans.get("message", ""),
                              "raw": _trim(plans.get("raw"))}

    using_bvn = bool(bvn)
    # 4a) Provision step 2 — validate OTP + fetch the created NUBAN.
    if phone and otp and tracking_id:
        val = validate_wallet_otp(phone, otp, tracking_id, bvn=using_bvn)
        acct = get_account_details(phone, bvn=using_bvn) if val.get("success") else {}
        out["wallet_verify"] = {"ok": val.get("success") and bool(acct.get("account_number")),
                                "account_number": acct.get("account_number", ""),
                                "account_name": acct.get("account_name", ""),
                                "message": val.get("message", "") or acct.get("message", ""),
                                "raw": _trim(val.get("raw"))}
    # 4b) Provision step 1 — start creation (sends a real OTP).
    elif phone and (bvn or nin):
        cw = create_wallet_request(phone, f"{phone}@zitch.app", bvn=bvn, nin=nin)
        out["wallet_create"] = {"ok": cw.get("success"), "tracking_id": cw.get("tracking_id", ""),
                                "message": cw.get("message", ""), "raw": _trim(cw.get("raw"))}
    return out


def wema_diagnostics() -> dict:
    m = settings.WEMA
    keys = m.get("KEYS") or {}
    configured_security = (m.get("SECURITY_INFO", "") or "").strip()
    out = {"base_url": m["BASE_URL"], "channel_id_set": bool(m.get("CHANNEL_ID")),
           "wallet_key_set": bool(keys.get("wallet")),
           "product_keys_set": {name: bool(keys.get(name)) for name in
                                ("wallet", "card", "airtime", "bills", "upgrade",
                                 "kyc", "remita", "bnpl")},
           "security_info_set": bool(configured_security),
           "security_info_strong": len(configured_security) >= 32,
           # False above only means WEMA_SECURITY_INFO is unset — money calls still
           # derive a nonblank per-reference HMAC from SECRET_KEY. This says whether
           # an effective private seed exists without exposing it.
           "security_info_effective": bool(security_info_value()),
           "wema_live": wema_live(), "keys_configured": wema_keys_configured(),
           "simulation": wema_simulation()}
    if not wema_live():
        # A simulation deploy WITH keys reads identically to an unconfigured one on
        # wema_live alone, and they need opposite fixes — so say which it is.
        if wema_simulation():
            out["status"] = "simulation"
            out["hint"] = (
                "WEMA_SIMULATION is on, so every Wema call is mocked and no real money "
                "or identity moves — even though the keys are "
                + ("present" if wema_keys_configured() else "absent")
                + ". Clear WEMA_SIMULATION to make real calls; wema_preflight hard-fails "
                  "while it is set.")
        else:
            out["status"] = "keys_incomplete"
            out["hint"] = ("Set WEMA_CHANNEL_ID + WEMA_WALLET_KEY (and the per-product keys) and the "
                           "live WEMA_BASE_URL. WEMA_SIMULATION=true tests the flow without live keys.")
        return out
    # securityInfo is OUR value, echoed back by the bank to the authentication callback
    # (Wema, 2026-07-27), never a bank-issued scheme. Its boolean is reported above;
    # wema_preflight enforces it as a go-live gate.
    out["status"] = "configured"
    out["hint"] = ("Keys present. Confirm the live host and tx-status legend against Wema's "
                   "integration guide before go-live.")
    return out
