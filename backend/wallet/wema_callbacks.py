"""Wema / ALAT bank-called webhooks.

ALAT requires the partner to PROFILE callback URLs with the bank BEFORE the rails
work at all — its integration guide states the Account Creation Callback URL must be
configured "before initiating wallet creation requests", and that an unprofiled
Authentication Callback URL produces authentication-failed errors on transactions.

Three are profiled for dev, four for production:
  account       — the created NUBAN is delivered here (requestType 2)
  authorize     — the bank ASKS US whether a payout may proceed; we answer
                  {transactionReference, authorized}
  transaction   — debit/credit status updates (requestType 3)
  notification  — production-only real-time debit/credit notifications

SECURITY MODEL. ALAT signs nothing, so these endpoints stack what is available:
a secret in the URL path and a source-IP allowlist against the bank's published
egress addresses, both applied BEFORE the body is parsed.

The allowlist compares `_callback_source_ip()`, NOT the shared `client_ip()`: a fixed
trusted-proxy hop count resolves to this platform's own internal address (every bank
callback has been observed arriving as 10.30.1.250), which can never match a bank
egress IP — so enforcement would refuse every genuine callback while looking correctly
configured. See `_callback_source_ip` for how the caller is recovered safely through
the Render and Cloudflare proxy chain.

There is deliberately NO per-IP rate limit. The shared rate limiter still buckets on
`client_ip()`, which on this deployment is that same platform-internal address for all
bank traffic — so a per-IP bucket would be shared by every callback rather than
isolating an attacker, throttling real callbacks while bounding nobody. The cost of
abuse is bounded per-reference instead (see the requery cooldown below). On top of
that, money-moving handlers bound what a callback can do:

  * `authorize` answers true only when OUR OWN ledger already holds a fresh PENDING
    bank payout under that exact reference. Possessing the URL is not sufficient.
  * `transaction` re-queries bank transfers over authenticated APIM. Explicit VAS
    outcomes require both the URL secret and a bank-allowlisted source IP, even
    when general callback IP enforcement is disabled. Ambiguous outcomes requery.
  * Notification amounts are never trusted. A credit notification only identifies a
    wallet; its authenticated Wema transaction history is fetched before any ledger
    credit is applied.

Failure is always closed: any error answers "not authorized" / changes no state.
"""
import hashlib
import hmac
import json
import logging
import re
from datetime import datetime, timedelta
from functools import wraps

from django.db import IntegrityError, transaction as db_transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.views.decorators.csrf import csrf_exempt

from common.http import id_type, mask_pii
from common.ratelimit import rightmost_public_ip
from common.text import storable
from utility import wema as wema_provider
from utility.alerts import alert

from .models import Transaction
from .services import (is_bank_payout, is_vas_purchase, merge_transaction_meta,
                       provision_wema_account, settle_or_refund)

log = logging.getLogger("zitch.security")

# Wema's gateway egress addresses — the source of every callback. 51.124.2.107
# started delivering transaction callbacks on 2 Dec 2026 (first seen 17:03 UTC).
DEFAULT_CALLBACK_IPS = ("135.236.18.76", "74.178.162.156", "51.124.2.107")


def callback_ips() -> set:
    """Every address a Wema callback may come from: the configured list plus the
    known gateway addresses. An environment list that predates a new gateway
    address must not silently refuse the bank's callbacks."""
    return set(_conf("CALLBACK_IPS") or ()) | set(DEFAULT_CALLBACK_IPS)

_REF_MAX = 64          # Transaction.reference is max_length=64
_SECURITY_INFO_MAX = 4096
CALLBACK_BODY_MAX = 64 * 1024

# Shortest gap between two BANK requeries for the same reference. Without it this
# endpoint is a 1:1 amplifier into ALAT's own API — one inbound callback, one
# outbound confirm_transfer_status — so anyone holding the URL can drive unbounded
# traffic against the bank in our name and burn our API quota. A second callback for
# the same reference inside the window carries no information the first didn't, so
# skipping the requery costs nothing: the row is still recorded, and the reconcile
# poller remains the backstop.
REQUERY_COOLDOWN = 30  # seconds

# Authorisation denials that are NORMAL bank behaviour rather than a signal. ALAT
# retries, so a payout we already settled gets asked about again — alerting on those
# pages an operator for the protocol working correctly, and drowns the reasons that
# do matter (an unknown reference, a non-payout reference, a securityInfo mismatch).
_BENIGN_DENIALS = {"state_Successful", "state_Failed", "stale"}


def _conf(key, default=None):
    from django.conf import settings
    return (settings.WEMA or {}).get(key, default)


def _fingerprint(value: str) -> str:
    """Non-reversible marker for an opaque credential, safe to log/audit."""
    if not value:
        return ""
    return f"sha256:{hashlib.sha256(value.encode()).hexdigest()[:12]}/{len(value)}"


def _notification_business_date(body: dict):
    """Best-effort transaction date from Wema's notification envelope."""
    keys = {str(key).casefold(): key for key in body}
    raw = str(
        body.get(keys.get("transactiondate"))
        or body.get(keys.get("date"))
        or ""
    ).strip()
    if not raw:
        return timezone.localdate()
    # Both parsers RAISE on a well-formed but impossible date (30 February),
    # and localtime overflows at the calendar's ends.
    try:
        parsed_dt = parse_datetime(raw)
        if parsed_dt is not None:
            return (timezone.localtime(parsed_dt).date() if timezone.is_aware(parsed_dt)
                    else parsed_dt.date())
        parsed_date = parse_date(raw)
    except (ValueError, OverflowError):
        return timezone.localdate()
    if parsed_date is not None:
        return parsed_date
    for fmt in ("%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return timezone.localdate()


def _notification_ok():
    """ALAT's notification contract documents a plain `OK()` 200 response."""
    return HttpResponse("OK()", status=200, content_type="text/plain")


def _callback_token_match(supplied: str) -> str:
    """Return the configured slot that matched, without exposing the token.

    An unconfigured token is allowed only in local development and tests.
    """
    current = (_conf("CALLBACK_TOKEN", "") or "").strip()
    previous = (_conf("CALLBACK_TOKEN_PREV", "") or "").strip()
    if not current and not previous:
        from django.conf import settings

        return "local" if settings.DEBUG or getattr(settings, "TESTING", False) else ""
    # Compare bytes: compare_digest raises TypeError on non-ASCII str, which
    # would turn a junk path into a 500 instead of a recorded rejection.
    supplied_b = (supplied or "").strip().encode()
    matches_current = bool(current and hmac.compare_digest(supplied_b, current.encode()))
    matches_previous = bool(previous and hmac.compare_digest(supplied_b, previous.encode()))
    if matches_current:
        return "current"
    if matches_previous:
        return "overlap"
    return ""


def _token_ok(supplied: str) -> bool:
    return bool(_callback_token_match(supplied))


def _callback_source_ip(request) -> str:
    """The caller's own address, for CALLBACK AUTHENTICATION only: the right-most
    PUBLIC entry in X-Forwarded-For, falling back to REMOTE_ADDR.

    Deliberately NOT client_ip(). That helper takes a fixed number of hops from the
    right, and on this platform the entries to the right of the caller are the host's
    own internal addresses — every bank callback has been observed arriving as
    10.30.1.250 under RATELIMIT_TRUSTED_PROXY_HOPS=1. Compared against a list of bank
    egress IPs that private address can never match, so enforcement refuses every
    genuine callback while the configuration looks perfectly correct. A hop count also
    has to be re-tuned by hand whenever the platform changes its topology, and when it
    is wrong it fails silently and closed — which on the account-creation route means
    customers simply never get a NUBAN.

    Right-most PUBLIC is normally not spoofable the way left-most is. A caller can
    only PREPEND to this header; every trusted hop APPENDS. So a forged
    ``X-Forwarded-For: 135.236.18.76`` arrives as
    ``135.236.18.76, <caller's real address>, 10.30.1.250`` and the caller's real
    address still wins the scan. Reading left-most, by contrast, would hand the
    allowlist to anyone who can set a header. On the custom domain the right-most
    public hop is Cloudflare itself, so CF-Connecting-IP is accepted only after that
    hop is verified against Cloudflare's published networks.
    """
    return rightmost_public_ip(request)


def _face_browser_origin(request) -> str:
    """Return an exact allowed hosted-verifier origin, or an empty string.

    Origin is only a transport signal. It is trivial to spoof outside a browser, so
    the face handler must validate the returned correlation ID with Wema's
    authenticated API before changing KYC state.
    """
    origin = (request.META.get("HTTP_ORIGIN", "") or "").strip().rstrip("/")
    allowed = {str(value).strip().rstrip("/")
               for value in (_conf("FACE_CALLBACK_ORIGINS") or ()) if str(value).strip()}
    return origin if origin and origin in allowed else ""


def _ip_ok(request, kind: str = "") -> tuple:
    """(allowed, ip). The address is resolved by _callback_source_ip — see there for
    why a fixed trusted-proxy hop count cannot work for this comparison.
    """
    from django.conf import settings
    ip = _callback_source_ip(request)
    if getattr(settings, "DEBUG", False) or getattr(settings, "TESTING", False):
        return True, ip
    if kind == "face":
        # Wema may deliver this callback server-to-server from its published IPs or
        # from the hosted verifier running in the customer's browser. Browser origin
        # permits transport only; the handler independently proves its correlation
        # against Wema before it grants identity verification.
        server_ip = ip in set(_conf("FACE_CALLBACK_IPS") or ())
        return (server_ip or bool(_face_browser_origin(request))), ip
    if wema_provider.wema_simulation() or not _conf("CALLBACK_ENFORCE_IPS", False):
        return True, ip
    allowed = callback_ips()
    return (ip in allowed), ip


def wema_callback(kind: str, token_required: bool = True):
    """csrf-exempt, POST-only, IP authenticated, JSON-parsed — and token
    authenticated unless `token_required` is False.

    Order is load-bearing: transport auth runs before the body is parsed or anything
    from it is logged, so an unauthenticated flood can't write attacker-controlled
    text into our logs or audit trail.
    """
    def outer(view):
        @csrf_exempt
        @wraps(view)
        def inner(request, token="", *args, **kwargs):
            from whatsapp.models import WebhookEvent
            from whatsapp.ops import record_webhook

            source = f"wema.{kind}"
            # A refused call is recorded with NO body: the point of refusing before
            # parsing is that nothing attacker-controlled gets written anywhere, and
            # persisting it to a table operators read would undo that. The IP and the
            # outcome are what an investigation needs, and they are not attacker-chosen.
            if request.method != "POST":
                record_webhook(source, outcome=WebhookEvent.REJECTED_METHOD,
                               http_status=405, remote_ip=_callback_source_ip(request))
                return JsonResponse({"message": "Method not allowed"}, status=405)
            token_slot = _callback_token_match(token) if token_required else ""
            if token_required and not token_slot:
                refused_from = _callback_source_ip(request)
                log.warning("wema_cb_bad_token kind=%s ip=%s", kind, refused_from)
                record_webhook(source, outcome=WebhookEvent.REJECTED_TOKEN,
                               http_status=403, remote_ip=refused_from)
                return JsonResponse({"message": "Forbidden"}, status=403)
            allowed, ip = _ip_ok(request, kind)
            if kind == "face":
                request.wema_face_server_trusted = (
                    ip in set(_conf("FACE_CALLBACK_IPS") or ())
                )
                request.wema_face_browser_origin = _face_browser_origin(request)
            if not allowed:
                log.warning("wema_cb_bad_ip kind=%s ip=%s", kind, ip)
                if token_required:
                    # The secret token was right, so this is almost certainly the bank
                    # calling from an address not yet allowed. The bank does not resend:
                    # on 2 Dec 2026 a transaction callback from its new gateway was
                    # refused this way and the purchase it settled stayed Pending for
                    # days, while a warning nobody was emailed sat in the log. Email
                    # it at once, once per address.
                    alert("Wema callback refused: right token, unlisted source IP. The bank "
                          "does not resend, so whatever it reported is lost",
                          level="error", kind=kind, ip=ip, dedupe=f"wema-callback-ip:{ip}",
                          next_step="Confirm the address with Wema and add it to "
                                    "WEMA_CALLBACK_IPS. A purchase left Pending by it: "
                                    "python manage.py resolve_vas_purchase --reference <ref>")
                else:
                    # Anyone can reach an untokened route, so its refusals stay out of
                    # the operator's inbox.
                    alert("Wema callback from unexpected source IP", level="warning",
                          kind=kind, ip=ip)
                record_webhook(source, outcome=WebhookEvent.REJECTED_IP,
                               http_status=403, remote_ip=ip)
                return JsonResponse({"message": "Forbidden"}, status=403)
            if token_slot in {"current", "overlap"} and _conf("CALLBACK_TOKEN_PREV"):
                log.info("wema_callback_cutover kind=%s token_slot=%s", kind, token_slot)
            try:
                declared_size = int(request.META.get("CONTENT_LENGTH") or 0)
            except (TypeError, ValueError):
                declared_size = 0
            if declared_size > CALLBACK_BODY_MAX:
                record_webhook(source, outcome=WebhookEvent.BAD_BODY, verified=True,
                               http_status=413, remote_ip=ip, action="body_too_large")
                return JsonResponse({"message": "Payload too large"}, status=413)
            try:
                raw_body = request.body or b"{}"
                if len(raw_body) > CALLBACK_BODY_MAX:
                    record_webhook(source, outcome=WebhookEvent.BAD_BODY, verified=True,
                                   http_status=413, remote_ip=ip, action="body_too_large")
                    return JsonResponse({"message": "Payload too large"}, status=413)
                body = storable(json.loads(raw_body))
                if not isinstance(body, dict):
                    body = {}
                parsed = True
            except (ValueError, UnicodeDecodeError, RecursionError):
                # RecursionError: a body of nothing but "[" nests past the parser.
                log.warning("wema_cb_bad_json kind=%s ip=%s", kind, ip)
                body = {}
                parsed = False
            request.wema_body = body
            request.wema_ip = ip
            request.wema_action = ""
            # Written in `finally` so a handler that RAISES still leaves evidence the
            # call arrived — the case where evidence matters most, and the one a
            # record-on-success-only log loses. The row is immutable, so it is written
            # once, at the end, when both the status the bank saw and whatever the
            # handler decided are known.
            status = 500
            try:
                response = view(request, *args, **kwargs)
                status = getattr(response, "status_code", 200)
                return response
            except Exception:
                request.wema_action = "handler_error"
                # Answered here, not re-raised: Django logs an unhandled error
                # with the request path, and this path ends in the shared value
                # that authenticates the bank.
                log.exception("wema_cb_handler_error kind=%s ip=%s", kind, ip)
                return JsonResponse({"message": "Server error"}, status=500)
            finally:
                record_webhook(
                    source,
                    outcome=WebhookEvent.ACCEPTED if parsed else WebhookEvent.BAD_BODY,
                    verified=True, http_status=status, remote_ip=ip, payload=body,
                    reference=_callback_reference(body),
                    action=getattr(request, "wema_action", ""))
        return inner
    return outer


def _callback_reference(body: dict) -> str:
    """The correlation key from a callback envelope, for looking events up later.

    ALAT spells it differently per callback (and nests some under ``data``), so this
    tries the known spellings in order rather than assuming one shape. Empty when
    none is present — a missing reference is not worth failing a callback over.
    """
    transaction_data = _transaction_callback_data(body)
    if transaction_data:
        return str(transaction_data["transactionReference"])[:_REF_MAX]
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    for key in ("transactionReference", "transactionRef", "reference",
                "customTransactionReference", "nuban", "accountNumber"):
        for holder in (body, data):
            value = holder.get(key)
            if value:
                return (_fingerprint(str(value)) if key in ("nuban", "accountNumber")
                        else str(value))
    return ""


# ---------------------------------------------------------------------------
# 1. Account Creation callback (requestType 2)
# ---------------------------------------------------------------------------
def _account_envelope(body: dict) -> dict:
    """The account/address callback with its keys in one spelling.

    Wema documents {title, message, requestType, data: {nuban, nubanName, ...}},
    but production (2 Dec 2026) sent {Title, Message, Request: 2, Data: {NUBAN,
    NUBANName, NUBANStatus, PhoneNumber, Email, Type, CustomerID, RequestId}}.
    Matching the documented spelling only quarantined the first real account the
    bank opened for us. Keys are matched case-insensitively, ``Request`` counts as
    ``requestType`` when it is a plain value, and ``data`` keys come back lower-case.
    """
    top = {str(key).casefold(): value for key, value in (body or {}).items()}
    raw = top.get("data")
    data = ({str(key).casefold(): value for key, value in raw.items()}
            if isinstance(raw, dict) else raw)
    request_type = top.get("requesttype")
    if request_type in (None, "") and isinstance(top.get("request"), (int, str)):
        request_type = top.get("request")
    return {"title": top.get("title"), "message": top.get("message"),
            "requestType": request_type, "data": data}


@wema_callback("account")
def wema_account_callback(request):
    """The bank delivers the freshly minted NUBAN here.

    Payload: {title, message, data: {email, nuban, nubanName, phoneNumber,
    nubanStatus, type}, requestType: 2}.

    Provisions idempotently, then completes any saved bank-accepted OTP through
    the authenticated holder-name check. The callback alone cannot lift KYC.
    Always answers 200 — a non-2xx invites a retry of an already recorded event.
    """
    body = _account_envelope(request.wema_body)
    # The address-verification result has this callback's envelope. Wema may send
    # it here; an account that is already ours is never "provisioned" again, so
    # without this it would vanish as a no-op.
    if is_address_callback(body):
        raw = body.get("data") if isinstance(body.get("data"), dict) else {}
        account = re.sub(r"\D", "", str(raw.get("nuban") or ""))
        from .models import Wallet as _Wallet
        if account and _Wallet.objects.filter(account_number=account).exists():
            request.wema_action = "address:" + settle_address_verification(
                account, address_callback_outcome(body))
            return JsonResponse(ADDRESS_CB_RESPONSE, status=200)
    # Treat a malformed ``data`` value as an empty object.  The callback is an
    # untrusted network boundary; calling ``.get`` on a list/string here would turn
    # a bad bank payload into a 500 and retry storm instead of quarantining it.
    raw_data = body.get("data")
    data = raw_data if isinstance(raw_data, dict) else {}
    nuban = str(data.get("nuban") or data.get("accountnumber") or
                data.get("account_number") or data.get("walletnumber") or "").strip()
    phone = str(data.get("phonenumber") or data.get("phone") or "").strip()
    email = str(data.get("email") or data.get("emailaddress") or "").strip()
    name = str(data.get("nubanname") or data.get("accountname") or
               data.get("account_name") or "").strip()
    status = str(data.get("nubanstatus") or data.get("status") or
                 data.get("walletstatus") or "").strip()

    valid_schema = (
        str(body.get("requestType") or "").strip() == "2"
        and isinstance(raw_data, dict)
        and re.fullmatch(r"\d{10}", nuban) is not None
        and str(data.get("type") or "").strip() == "1"
        and status.lower() == "active"
        and bool(phone or email)
    )
    if not valid_schema:
        request.wema_action = "quarantined:invalid_schema"
        log.warning("wema_account_cb_invalid_schema ip=%s request_type=%r data_keys=%s",
                    request.wema_ip, body.get("requestType"),
                    sorted(data) if isinstance(data, dict) else [])
        alert("Invalid Wema account callback quarantined", level="warning",
              request_type=str(body.get("requestType") or ""), has_nuban=bool(nuban),
              bank_status=status[:32])
        return JsonResponse({"status": True}, status=200)

    user = _resolve_user(phone=phone, email=email)
    if user is None:
        # Never guess. An unmatched NUBAN is a real operational event — the account
        # exists at the bank and money can land in it — so alert rather than drop.
        log.warning("wema_account_cb_no_user nuban=%s ip=%s", mask_pii(nuban), request.wema_ip)
        alert("Wema account callback for an unknown customer", level="warning",
              nuban_fingerprint=_fingerprint(nuban), has_phone=bool(phone), has_email=bool(email))
        return JsonResponse({"status": True}, status=200)

    wallet, outcome = provision_wema_account(
        user, account_number=nuban, account_name=name, bank_name="Wema Bank",
        source="callback")
    if outcome.startswith("conflict"):
        log.warning("wema_account_cb_conflict user=%s nuban=%s outcome=%s",
                    user.id, mask_pii(nuban), outcome)
        alert("Wema account callback conflicted with an existing wallet",
              level="error", user_id=user.id, nuban_fingerprint=_fingerprint(nuban),
              outcome=outcome)
        return JsonResponse({"status": True}, status=200)

    if outcome == "provisioned":
        # Best-effort PND lift: ALAT places a Post-No-Debit hold on a new Tier-1
        # NUBAN, so it can receive but not send until lifted. A failure here still
        # leaves a usable funding account; the OTP flow and poller retry it.
        #
        # "Best-effort" has to mean it too. lift_debit_restriction only catches
        # RequestException, so anything else — a gateway body in an unexpected shape,
        # a bug in this path — escaped and 500'd a callback whose real work (the
        # wallet above) had ALREADY succeeded. The bank then sees a failed delivery
        # for an account it created, and retries something that cannot get better.
        # Swallow broadly and let the poller retry the lift: acknowledging the
        # provisioning matters more than reporting a hold we can fix later.
        pnd = {}
        try:
            pnd = wema_provider.lift_debit_restriction(nuban)
            lifted = bool(pnd.get("success"))
        except Exception:                        # noqa: BLE001 — see above
            log.exception("wema_pnd_lift_error_cb user=%s account=%s",
                          user.id, mask_pii(nuban))
            lifted = False
        if lifted:
            wallet.pnd_lifted = True
            wallet.save(update_fields=["pnd_lifted", "updated"])
        else:
            log.warning("wema_pnd_lift_failed_cb user=%s account=%s attempts=%s",
                        user.id, mask_pii(nuban),
                        wema_provider.describe_pnd_attempts(
                            pnd.get("attempts") if isinstance(pnd, dict) else None))

    # OTP acceptance can precede the account callback; no code replay is needed.
    try:
        from .identity import finish_pending_identities

        finish_pending_identities(user)
    except Exception:  # noqa: BLE001 — the durable attempt remains retryable
        log.exception("wema_callback_identity_completion_failed user=%s", user.id)

    if outcome == "provisioned":
        # The chat told this customer "we'll message you here as soon as it's
        # ready" and nothing else is listening when the bank sends the number.
        # Queued once per account number, so a repeated callback adds nothing.
        from .services import notify_funding_account_reconnected

        notify_funding_account_reconnected(user)

    log.info("wema_account_cb user=%s nuban=%s outcome=%s bank_status=%s",
             user.id, mask_pii(nuban), outcome, status)
    return JsonResponse({"status": True}, status=200)


def _resolve_user(*, phone: str = "", email: str = ""):
    """Find the customer a callback refers to. Returns None rather than guessing.

    Phone is authoritative (it is unique on the user) and is tried in every Nigerian
    spelling, since the bank sends local 070... form while we may hold +234...
    Email is only a fallback and only when it identifies EXACTLY ONE user: the field
    is not unique, so a `.first()` on a duplicated address could attach a bank account
    to the wrong customer.
    """
    from accounts.models import User
    from utility.providers import _ng_msisdn
    if phone:
        digits = "".join(ch for ch in phone if ch.isdigit())
        local = "0" + digits[-10:] if len(digits) >= 10 else ""
        for value in {v for v in (phone, digits, local, _ng_msisdn(phone)) if v}:
            user = User.objects.filter(phone=value).first()
            if user is not None:
                return user
    # A customer with no email was registered with the bank as "<phone>@zitch.app"
    # (wallet.views.start_wema_identity), and the bank echoes that address back.
    # The account can be filed under the number on the BVN record rather than
    # ours, so that address is then the only thing tying the callback to the user.
    local_part, _, domain = email.strip().rpartition("@")
    if local_part and domain.casefold() == "zitch.app":
        user = User.objects.filter(phone=local_part).first()
        if user is not None:
            return user
    if email:
        matches = list(User.objects.filter(email__iexact=email)[:2])
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            log.warning("wema_cb_ambiguous_email matches=%d", len(matches))
    return None


# ---------------------------------------------------------------------------
# 2. Authentication callback — the payout authorisation gate
# ---------------------------------------------------------------------------
def _auth_callback_fields(body: dict) -> tuple:
    """(transactionReference, securityInfo) from an authentication callback.

    ALAT does not send the same envelope shape on every callback, and the
    transaction callback already had to grow ``_transaction_callback_data`` because
    production payloads arrived with the reference nested under ``data`` (or a
    JSON-string ``data``) rather than at the top level. The authentication callback
    is the same bank on the same rail, so it can nest the same way — and a
    reference we fail to find here denies a perfectly good payout as
    ``no_reference``, which ALAT surfaces to the customer as the generic
    "Authentication Failed". So look in the same places, and read ``securityInfo``
    from whichever object carried the reference (falling back to the top level for
    a mixed shape). Widening where we READ the fields changes nothing about the
    decision: `_authorize_payout` still gates on our own PENDING ledger row.
    """
    holder = _transaction_callback_data(body) or {}

    top = {str(key).casefold(): value for key, value in body.items()}

    def pick(key: str) -> str:
        # Key spelling is matched case-insensitively at both levels: the reference
        # already was, and a "SecurityInfo" read as absent denies every payout.
        return str(holder.get(key) or top.get(key.casefold()) or "")

    return pick("transactionReference").strip(), pick("securityInfo")


@wema_callback("auth")
def wema_authenticate_callback(request):
    """The bank asks whether a payout may proceed; we answer authorized true/false.

    This is the only endpoint whose response moves money, so the decision rests on
    OUR ledger, not on the request: we authorise only a payout we ourselves put in
    flight moments ago and which is still PENDING. An attacker holding the URL and
    calling from an allowed address still cannot authorise anything.

    Every refusal returns the identical body — no message, no detail — so the endpoint
    is not an oracle for "is a payout in flight right now".

    Always 200: the bank parses the body, not the status code.
    """
    body = request.wema_body
    ref_raw, security_info_raw = _auth_callback_fields(body)
    ref = ref_raw[:_REF_MAX]
    security_info = security_info_raw[:_SECURITY_INFO_MAX]

    authorized = False
    reason = "denied"
    try:
        authorized, reason = _authorize_payout(ref, security_info, request.wema_ip)
    except Exception as exc:                                  # noqa: BLE001 — fail closed
        log.exception("wema_auth_cb_error ref=%s", ref)
        alert("Wema authentication callback errored — payout denied", level="error",
              reference=ref, error=str(exc))
        authorized, reason = False, "error"

    log.info("wema_auth_cb ref=%s authorized=%s reason=%s si=%s ip=%s",
             ref, authorized, reason, _fingerprint(security_info), request.wema_ip)
    # The single most forensically valuable fact on the rail: whether we let a payout
    # proceed, and why not. Durable, unlike the log line above.
    request.wema_action = f"authorized:{reason}" if authorized else f"denied:{reason}"
    # Alert on denials that mean something. A retry against an already-settled payout
    # is the bank behaving normally; paging on it trains operators to ignore the alert
    # that matters. Always logged above either way.
    if not authorized and reason not in _BENIGN_DENIALS:
        alert("Wema payout authorisation denied", level="warning",
              reference=ref, reason=reason)
    return JsonResponse({"transactionReference": ref, "authorized": bool(authorized)},
                        status=200)


def _authorize_payout(ref: str, security_info: str, ip: str) -> tuple:
    """(authorized, reason). Every condition must hold; there is no path to True that
    skips the ledger lookup."""
    if not ref:
        return False, "no_reference"

    if _conf("AUTH_REQUIRE_SECURITY_INFO", False):
        # Recompute the per-transaction HMAC from the reference ALAT echoed. The
        # configured seed itself never crosses the wire. Missing seed/reference and
        # every mismatch deny before the ledger row can be authorized.
        expected = (wema_provider.security_info_for_reference(ref) or "").strip()
        if not expected or not hmac.compare_digest(security_info.strip(), expected):
            return False, "security_info_mismatch"

    max_age = int(_conf("AUTH_MAX_AGE", 900) or 900)
    with db_transaction.atomic():
        from .models import BillFundingBinding, Wallet
        from .services import LimitExceeded, biller_source_for_transaction

        if ref.startswith("ZVRF"):
            from utility.vtpass_checkout import authorize_refund

            return authorize_refund(ref, max_age)

        bound_user_id = BillFundingBinding.objects.filter(transaction__reference=ref).values_list(
            "transaction__user_id", flat=True).first()
        if bound_user_id is not None:
            # Same order as debit/block/refund: a concurrent restriction cannot
            # race a new bill authorization or deadlock its refund handler.
            Wallet.objects.select_for_update().get(user_id=bound_user_id)
        txn = (Transaction.objects.select_for_update()
               .filter(reference=ref, direction=Transaction.OUT).first())
        if txn is None:
            return False, "unknown_reference"
        # Two kinds of outbound money reach this gate, and BOTH are ours to answer
        # for. A bank payout, and — since every VAS purchase moved onto this bank —
        # an airtime/data/bill purchase, which the bank now asks about the same way.
        #
        # This used to admit only the payout, on the reasoning that "a VTU purchase
        # or internal transfer reference must never authorise a bank payout". That
        # held while VAS ran on a separate provider this bank never asked about. It
        # stopped holding when VAS moved here, and the effect was total: the bank
        # asked whether our own airtime purchase could proceed, we answered no, and
        # it told the customer "Authentication Failed" on a top-up we had already
        # debited them for.
        #
        # The fear behind the old rule is still respected, because authorising IS
        # per-reference: saying yes to an airtime reference authorises that airtime
        # purchase and nothing else — it cannot release a payout. What must stay out
        # is anything we did not put in flight as outbound provider money, and
        # meta.reconcile is exactly that marker: run_provider_purchase sets it
        # atomically with the debit, BEFORE the provider call, which is the very
        # window this callback arrives in. An internal transfer never carries it.
        vas_purchase = bound_user_id is not None or is_vas_purchase(txn)
        if not is_bank_payout(txn) and not vas_purchase:
            return False, "not_a_bank_payout_or_vas_purchase"
        if txn.transaction_status != Transaction.PENDING:
            # SUCCESS => already treated as sent; FAILED => already refunded.
            return False, f"state_{txn.transaction_status}"
        quarantine = (txn.meta or {}).get("wema_reversal_quarantine") or {}
        if isinstance(quarantine, dict) and quarantine.get("active") is True:
            # A correlated returned credit is awaiting audited reconciliation.
            # Authorizing the original payout while that hold is active could let
            # money leave after it has already returned (or only partly returned).
            return False, "reversal_quarantined"
        age = (timezone.now() - txn.created).total_seconds()
        if age > max_age:
            return False, "stale"

        if (txn.meta or {}).get("vas_rail") == "vtpass":
            from utility.vtpass_checkout import collection_authorizable

            if not collection_authorizable(txn):
                return False, "bill_collection_unavailable"

        if bound_user_id is not None:
            try:
                biller_source_for_transaction(txn.reference, amount=txn.amount)
            except LimitExceeded:
                return False, "bill_funding_unavailable"

        meta = dict(txn.meta or {})
        prior = meta.get("wema_auth") or {}
        meta["wema_auth"] = {
            "at": timezone.now().isoformat(),
            "ip": ip,
            "count": int(prior.get("count") or 0) + 1,
            "security_info": _fingerprint(security_info),
        }
        txn.meta = meta
        txn.save(update_fields=["meta"])
    return True, "authorized"


def _is_bill(txn) -> bool:
    """An electricity, cable or other bill purchase (the PayBill rail)."""
    from .services import biller_transaction_type

    meta = txn.meta if isinstance(txn.meta, dict) else {}
    return meta.get("vas_type") == "bill" or biller_transaction_type(txn.service) == "bill"


def _requery_cooled(txn) -> bool:
    """True when this reference was already requeried inside REQUERY_COOLDOWN.

    Read off the ledger row's own last-callback stamp rather than a cache, so the
    bound survives a restart, an empty cache and a worker change. A missing or
    unparseable stamp means "not cooled" — the safe direction, since the cost of a
    false negative is one extra requery, while a false positive would skip a
    settlement the bank was trying to tell us about.
    """
    stamp = ((txn.meta or {}).get("wema_callback") or {}).get("received")
    if not stamp:
        return False
    seen = parse_datetime(str(stamp))
    if seen is None:
        return False
    if timezone.is_naive(seen):
        seen = timezone.make_aware(seen)
    return (timezone.now() - seen).total_seconds() < REQUERY_COOLDOWN


_TERMINAL_CALLBACK_STATUSES = frozenset({
    "successful", "success", "completed", "complete", "200",
    "failed", "failure", "declined", "rejected", "reversed", "400", "401",
})


def _prior_callback_terminal(txn) -> bool:
    """Whether the last callback recorded on this row already carried a final status."""
    status = str(((txn.meta or {}).get("wema_callback") or {}).get("status") or "")
    return status.casefold().strip() in _TERMINAL_CALLBACK_STATUSES


def _callback_dict(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and len(value) <= 65536:
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


_TRANSACTION_REFERENCE_KEYS = (
    "transactionReference",
    "transactionReferenceId",
    "transactionRef",
    "clientTransactionReference",
    "customTransactionReference",
    "reference",
    "referenceId",
)
_TRANSACTION_ENVELOPE_KEYS = ("data", "request", "result", "transaction", "payload")


def _transaction_callback_data(body: dict) -> dict:
    """Return the nested object that carries Wema's transaction reference.

    ALAT has sent this callback in several shapes: objects and JSON strings under
    ``data`` or ``request``, sometimes with another envelope inside. Walk only
    those known envelope keys, with a small depth bound, and accept the reference
    spellings used by ALAT's other endpoints. This is deliberately not a generic
    recursive walk of attacker-controlled JSON.

    The extracted reference identifies an existing outgoing transaction; the
    handler separately validates whether its outcome can be trusted.
    """
    queue = [(body, 0)]
    seen = set()
    while queue:
        candidate, depth = queue.pop(0)
        data = _callback_dict(candidate)
        if not data or id(data) in seen:
            continue
        seen.add(id(data))

        # Preserve the provider's object so status/STAN metadata is taken from the
        # same envelope as the reference. Match key spelling case-insensitively:
        # .NET serializers have changed the initial capital in live integrations.
        keys = {str(key).casefold(): key for key in data}
        for name in _TRANSACTION_REFERENCE_KEYS:
            actual = keys.get(name.casefold())
            if actual is not None and str(data.get(actual) or "").strip():
                normalized = dict(data)
                normalized["transactionReference"] = str(data[actual]).strip()
                for field in ("status", "transactionStatus", "transactionStan", "platformTransactionReference",
                              "originalTxnTransactionDate", "orinalTxnTransactionDate", "securityInfo"):
                    source_key = keys.get(field.casefold())
                    if source_key is not None:
                        normalized[field] = data[source_key]
                return normalized

        if depth >= 4:
            continue
        for name in _TRANSACTION_ENVELOPE_KEYS:
            actual = keys.get(name.casefold())
            if actual is not None:
                queue.append((data.get(actual), depth + 1))
    return {}


# ---------------------------------------------------------------------------
# 3. Transaction callback (requestType 3)
# ---------------------------------------------------------------------------
@wema_callback("txn")
def wema_transaction_callback(request):
    """Status update for a debit/credit.

    Bank transfers are verified over APIM. Explicit VAS outcomes may settle only
    from a configured bank source IP, after the decorator validates the URL token.
    A final status from the bank's own address bypasses the requery cooldown: for
    a VAS purchase it settles directly; for a payout it is asked about once (the
    first final status after a non-final one). Wema's confirmed direct legend
    is 200=success, 400=failed, 401=authentication/API refusal; lookup failures are
    still handled separately and never decide the earlier payment.
    Settlement is idempotent, including duplicated and out-of-order callbacks.

    Never credits a wallet: the payload has no amount and no account number.
    """
    body = request.wema_body
    data = _transaction_callback_data(body)
    ref = str(data.get("transactionReference") or "").strip()[:_REF_MAX]
    payload_status = str(data.get("status") or data.get("transactionStatus") or "").strip()

    if not ref:
        log.warning("wema_txn_cb_no_reference ip=%s keys=%s", request.wema_ip, sorted(body))
        return JsonResponse({"status": True}, status=200)

    txn = Transaction.objects.filter(reference=ref, direction=Transaction.OUT).first()
    if txn is None:
        txn = Transaction.objects.filter(
            direction=Transaction.OUT,
            meta__wema_transfer__platform_reference=ref,
        ).first()
    if (txn is not None and (txn.meta or {}).get("vas_rail") == "vtpass") or ref.startswith("ZVRF"):
        # This callback concerns a collection/refund leg. The reconciler reads
        # authoritative transfer status before it can advance the VTpass order.
        request.wema_action = "vtpass_bank_leg_status_received"
        return JsonResponse({"status": True}, status=200)

    if txn is None:
        log.warning("wema_txn_cb_unknown ref=%s ip=%s", ref, request.wema_ip)
        alert("Wema transaction callback for an unknown reference", level="warning",
              reference=ref, payload_status=payload_status)
        return JsonResponse({"status": True}, status=200)

    outcome = "noop"
    bank_source = request.wema_ip in callback_ips()
    # A bill's final status is where its prepaid-meter token can come back: PayBill
    # itself only ever answers "pending". Read only from the bank's own addresses,
    # so a caller holding the URL elsewhere cannot put a token on a receipt.
    bill = _is_bill(txn)
    # `data` is the parsed envelope that carried the reference: it covers the
    # callbacks that arrive with `data` as a JSON string rather than an object.
    token = ((wema_provider._vas_token(body) or wema_provider._vas_token({"data": data}))
             if bill and bank_source else "")
    if bill:
        # Field names only, never values: where the bank put the token, if anywhere.
        log.info("wema_bill_cb_shape ref=%s keys=%s data_keys=%s token_found=%s",
                 ref, sorted(str(key) for key in body)[:20],
                 sorted(str(key) for key in data)[:20], bool(token))
    if txn.transaction_status == Transaction.PENDING:
        callback_outcome = payload_status.casefold().strip()
        vas_purchase = is_vas_purchase(txn)
        trusted_vas = vas_purchase and bank_source
        terminal_success = callback_outcome in {
            "successful", "success", "completed", "complete", "200",
        }
        terminal_failure = callback_outcome in {
            "failed", "failure", "declined", "rejected", "reversed", "400", "401",
        }
        if trusted_vas and (terminal_success or terminal_failure):
            result = {
                "success": terminal_success, "pending": False,
                "status": "CALLBACK_SUCCESS" if terminal_success else "CALLBACK_FAILED",
                "reference": ref, "message": payload_status,
            }
            if terminal_success and token:
                # settle_or_refund copies a successful result onto the row, where the
                # alert, the receipt and the app's transaction screen all read it.
                result["token"] = token
            outcome = settle_or_refund(txn, result)
        elif _requery_cooled(txn) and not (
                bank_source and (terminal_success or terminal_failure)
                and is_bank_payout(txn) and not _prior_callback_terminal(txn)):
            # A payout's first final status ("Successful" after "Pending") from
            # the bank's own address is still asked about once: skipping it left
            # the payout Processing until the 5-minute sweep.
            # Recorded below, just not re-asked. Duplicated and out-of-order callbacks
            # are normal here, and the poller still sweeps anything left pending.
            outcome = "requery_cooled"
        elif is_bank_payout(txn):
            transfer_meta = (txn.meta or {}).get("wema_transfer") or {}
            platform_reference = str(
                transfer_meta.get("platform_reference") or "")
            result = wema_provider.confirm_transfer_status(
                txn.reference, platform_reference=platform_reference)
            outcome = settle_or_refund(txn, result)
        elif vas_purchase:
            from utility import providers
            result = providers.vtu_requery(ref, bank_callback=True)
            outcome = settle_or_refund(txn, result)
        else:
            # Card funding and every future provider rail have their own
            # reconciliation contract. A Wema callback sharing only a reference
            # must never settle/refund them through the VAS state machine.
            outcome = "wrong_reconciliation_rail"
            log.warning("wema_txn_cb_wrong_rail ref=%s ip=%s", ref, request.wema_ip)
    else:
        outcome = f"already_{txn.transaction_status}"
        if (txn.transaction_status == Transaction.FAILED and bank_source
                and is_vas_purchase(txn)
                and payload_status.casefold().strip() in {
                    "successful", "success", "completed", "complete", "200"}):
            # The row was refunded and the bank now says it delivered. Nothing is
            # settled or moved (settle_or_refund answers "failed" for a row already
            # Failed); it stamps the row and tells the operator, where this used to
            # log "already_Failed" and nothing else.
            settle_or_refund(txn, {
                "success": True, "pending": False, "status": "CALLBACK_SUCCESS",
                "reference": ref, "message": payload_status,
            })
            outcome = "delivered_after_refund"
        elif (txn.transaction_status == Transaction.FAILED and bank_source
                and is_bank_payout(txn)
                and payload_status.casefold().strip() in {
                    "successful", "success", "completed", "complete", "200"}):
            # A payout refunded on the bank's earlier refusal (or a failed status)
            # that the bank now reports delivered. Left as "already_Failed", the
            # recipient kept the money and so did the customer, with nothing for
            # an operator to see. The body alone is not trusted: ask the bank once,
            # and only a confirmed delivery opens the provider-success-after-refund
            # review (settle_or_refund holds it for two operators; no money moves).
            late = (txn.meta or {}).get("wema_late_success") or {}
            asked = parse_datetime(str(late.get("at") or "")) if late else None
            if late.get("outcome") == "quarantined":
                outcome = "delivered_after_refund_held"
            elif asked is not None and (timezone.now() - asked).total_seconds() < REQUERY_COOLDOWN:
                # Asked recently and the bank did not confirm: a duplicate
                # callback does not ask again inside the cooldown.
                outcome = "already_Failed_unconfirmed"
            else:
                transfer_meta = (txn.meta or {}).get("wema_transfer") or {}
                result = wema_provider.confirm_transfer_status(
                    txn.reference,
                    platform_reference=str(transfer_meta.get("platform_reference") or ""))
                checked = settle_or_refund(txn, result) if result.get("success") else "not_confirmed"
                merge_transaction_meta(txn, {"wema_late_success": {
                    "outcome": checked, "at": timezone.now().isoformat()}})
                if checked == "quarantined":
                    outcome = "delivered_after_refund_held"
                    alert("Bank delivered a transfer that was already refunded", level="error",
                          reference=txn.reference)
                else:
                    outcome = "already_Failed_unconfirmed"
        if (token and txn.transaction_status == Transaction.SUCCESS
                and not str((txn.meta or {}).get("token") or "").strip()):
            # Paid already (a synchronous answer, or an earlier callback without
            # it): keep the token for the receipt and the app all the same.
            merge_transaction_meta(txn, {"token": token})
            log.info("wema_bill_cb_late_token ref=%s", ref)

    # Bank identifiers are stamped under a namespaced key so raw provider text never
    # merges into the ledger's own meta (and never reaches a customer unfiltered).
    prior = (txn.meta or {}).get("wema_callback") or {}
    merge_transaction_meta(txn, {"wema_callback": {
        "status": payload_status,
        "stan": str(data.get("transactionStan") or ""),
        "platform_reference": str(data.get("platformTransactionReference") or ""),
        "txn_date": str(data.get("orinalTxnTransactionDate")
                        or data.get("originalTxnTransactionDate") or ""),
        # A cooled callback asked nothing, so it must not restart the window:
        # otherwise a stream of callbacks keeps every later one cooled too.
        "received": (prior.get("received") if outcome == "requery_cooled" and prior.get("received")
                     else timezone.now().isoformat()),
    }})

    log.info("wema_txn_cb ref=%s payload_status=%s outcome=%s", ref, payload_status, outcome)
    return JsonResponse({"status": True}, status=200)


# ---------------------------------------------------------------------------
# 4. Transaction Notification (production only)
# ---------------------------------------------------------------------------
@wema_callback("notify")
def wema_notification_callback(request):
    """Use ALAT's documented notification as a prompt to reconcile one wallet.

    The callback itself is not a source of truth: its amount, narration and type are
    deliberately ignored for accounting. The account number selects an existing Wema
    wallet, then the normal idempotent credit path consumes rows fetched through the
    authenticated Account Management API. Returning 200 on every valid callback keeps
    transient provider/read failures eligible for the scheduled reconciler.
    """
    body = request.wema_body
    keys = {str(key).casefold(): key for key in body}
    account = str(body.get(keys.get("accountnumber"), "") or "").strip()[:20]
    transaction_type = str(
        body.get(keys.get("transactiontype"), "") or ""
    ).strip().casefold()
    log.info("wema_notify_cb keys=%s ip=%s account_present=%s type=%s",
             sorted(body), request.wema_ip, bool(account), transaction_type)

    # Debit notifications cannot create a funding credit, and outgoing settlements
    # are handled by the transaction callback/status requery path.
    if not account or transaction_type != "credit":
        request.wema_action = "ignored:not_credit_or_missing_account"
        return _notification_ok()

    from .reconciliation import reconcile_recent_credits
    from .services import wema_provisioned_wallets
    from wallet.partnership import retired_funding_destination

    if retired_funding_destination(account):
        request.wema_action = "ignored:retired_funding_account"
        return _notification_ok()
    wallet = wema_provisioned_wallets().filter(account_number=account).select_related("user").first()
    if wallet is None:
        log.warning("wema_notify_unknown_account account_suffix=%s ip=%s",
                    account[-4:], request.wema_ip)
        request.wema_action = "ignored:unknown_account"
        return _notification_ok()

    business_date = _notification_business_date(body)
    try:
        window = (business_date - timedelta(days=2), business_date + timedelta(days=1))
    except OverflowError:
        # A date at the calendar's edge cannot have days added to it.
        today = timezone.localdate()
        window = (today - timedelta(days=2), today + timedelta(days=1))
    applied, error = reconcile_recent_credits(wallet, *window)
    request.wema_action = f"pending:{error}" if error else f"reconciled:{applied}"
    log.info("wema_notify_reconciled account_suffix=%s applied=%s result=%s",
             account[-4:], applied, error or "ok")
    return _notification_ok()


# No shared token on this one. Its URL is given to the CUSTOMER — it is the cb_uri
# inside the bank page's address — so a token here would be published rather than
# kept. The per-session state carries the entropy instead, and the source-IP
# allowlist carries the authentication.
def _record_face_account_outcome(session, result):
    """Persist operational evidence, never the raw bank response or identity."""
    state = result.get("account_state") or (
        "awaiting_callback" if result.get("success") and not result.get("mock") else "unknown")
    if state not in {"awaiting_callback", "rejected", "review_required", "unknown"}:
        state = "unknown"
    category = result.get("failure_category", "")
    if category not in {"existing_customer", "authentication_or_entitlement",
                        "invalid_correlation", "invalid_phone", "invalid_identity",
                        "request_validation", "gateway_unavailable", "provider_rejected",
                        "invalid_response", "unconfigured"}:
        category = ""
    code = result.get("http_status")
    session.account_state = state
    session.account_failure_category = category
    session.account_http_status = code if type(code) is int and 100 <= code <= 599 else None
    session.save(update_fields=["account_state", "account_failure_category", "account_http_status", "updated"])


#: What the bank's page shows, and then posts, when its own server or connection
#: failed, as opposed to a face it looked at and refused. Read from the page's code on
#: 22 Dec 2026: "Something went wrong" is its text for any answer of 500 and above.
_FACE_PAGE_FAULT = re.compile(
    r"something went wrong|network error|connection timeout|an error occurred", re.I)


def _face_result_shape(body) -> tuple[str, str]:
    """(field names, reason) of a face result, for one log line.

    Looks one level down too, where some of the bank's answers keep their error. The
    body can come from the customer's browser, so nothing in it is trusted to be
    short, on one line, or free of personal numbers: field names keep letters only
    and the reason has its digits and addresses masked."""
    fields = []
    for key, value in list(body.items())[:12]:
        fields.append((str(key), value))
        if isinstance(value, dict):
            fields += [(f"{key}.{inner}", item) for inner, item in list(value.items())[:12]]
    fields = fields[:24]
    names = [re.sub(r"[^A-Za-z_.]", "", key)[:32] for key, _value in fields]
    said = next((value for key, value in fields
                 if isinstance(value, str) and value.strip()
                 and re.search(r"message|reason|error|description|title", key, re.I)), "")
    return (",".join(name for name in names if name) or "-",
            wema_provider._safe_bank_text(" ".join(said.split())) or "-")


@wema_callback("face", token_required=False)
def wema_face_callback(request, state=""):
    """The bank reports the outcome of a face-biometric check.

    Payload: {success, c_id, id, id_type} — `c_id` is the correlationId proving the
    check passed, `id` the BVN/NIN it was run against.

    THE PAYLOAD DOES NOT SAY WHO THIS IS. It names an identity number, and an
    identity number is not a secret: it appears on forms, in bank branches, and in
    every breach dump. Honouring it on its own would let anyone who reaches this URL
    lift the tier of whichever customer holds that BVN. So the decision rests on the
    session we minted instead:

      * `state` must match a session we opened for one specific user and that is still
        waiting for its result;
      * the returned identity must hash to the one that session was opened with;
      * the session must not have expired. A pass consumes it. A try that did not pass
        does not: the customer may use the same link again until it expires.

    UNLESS the deployment runs the default "registered" callback mode, where the URL
    the bank holds is one exact whitelisted string and there is no state to carry —
    see FACE_CB_MODE. There the session is found by the identity instead, which is
    strictly weaker: a caller naming a BVN that happens to have a verification in
    flight is believed. What still has to hold is that a PENDING, unexpired session
    exists for that exact identity, that it is consumed on first use, and — carrying
    the weight now that the handle is gone — that the call came from
    FACE_CALLBACK_IPS. That allowlist is not optional in this mode: `_ip_ok` refuses
    everything while it is empty, and face_verify_live() hides the rail rather than
    offer a check nothing can authenticate.

    Only then is the session's BVN or NIN marked verified. This hosted Wema check is
    the ownership-proof alternative to Wallet Service SMS OTP; it is NOT the
    Prembly live-selfie check used for Tier 2, so it must never set ``face_verified``.
    Always answers 200 — a non-2xx invites a retry of something already recorded.
    """
    from accounts.models import (IdentityProof, User, hash_identifier,
                                 record_identity_proof)

    from .models import WemaFaceSession

    # Two shapes reach this view. `/face?s=<state>` is what we hand out now — a fixed
    # path is the only thing ALAT can whitelist once and have keep working, since the
    # state differs on every verification. `/face/<state>` is the older form, still
    # routed so a session opened before the change still lands. Neither is more
    # trusted than the other: the state is checked the same way below either way.
    if not state:
        state = str(request.GET.get("s") or "")[:64]

    body = request.wema_body
    correlation = str(body.get("c_id") or body.get("correlationId") or "")[:160]
    identity = str(body.get("id") or body.get("identity") or "")
    returned_kind = str(body.get("id_type") or body.get("idType") or "").strip().lower()
    claimed = str(body.get("success") or "").strip().casefold() in {
        "1", "true", "yes", "successful", "success"
    }
    # ALAT names the identity number "id", and the decorator records this body into
    # WebhookEvent — the one table we keep deliberately immutable — after we return.
    # Replace it in place with a non-reversible marker so a raw BVN is never written
    # there. Scrubbed here rather than by the global redaction list because "id" is
    # also every WhatsApp message's correlation handle, where redacting it would
    # blind the forensic trail instead of protecting anything.
    if identity:
        if "id" in body:
            body["id"] = _fingerprint(identity)
        if "identity" in body:
            body["identity"] = _fingerprint(identity)
    # Log key names and outcomes only — never the identity number itself. `mode` says
    # which shape the bank used, because "no state" is a legitimate registered callback
    # on one deployment and a call from nowhere on another, and the two look identical
    # in a log that omits it. `keys` and `said` are the only record of WHY a check
    # failed on a page we do not run.
    keys, said = _face_result_shape(body)
    log.info("wema_face_cb state=%s mode=%s success=%s has_cid=%s ip=%s browser=%s keys=%s said=%s",
             (state or "")[:8], wema_provider.face_cb_mode(), claimed,
             bool(correlation), request.wema_ip,
             bool(getattr(request, "wema_face_browser_origin", "")), keys, said)

    # Set only when a browser-delivered result has been proven by Wema's
    # authenticated API. Reused after commit so account creation is not submitted
    # twice for the same correlation.
    provider_validated_account = None

    with db_transaction.atomic():
        pending = WemaFaceSession.completable().select_for_update().select_related("user")
        if state:
            session = pending.filter(state=state).first()
        elif identity and wema_provider.face_cb_mode() == "registered":
            # Nothing per-verification can ride in a URL matched as an exact string, so
            # the identity is all there is to match on. Newest first: a customer who
            # retried has more than one session open for the same BVN, and the one
            # they are looking at is the last one we minted.
            by_identity = pending.filter(identity_hash=hash_identifier(identity))
            if returned_kind in (WemaFaceSession.BVN, WemaFaceSession.NIN):
                by_identity = by_identity.filter(identity_type=returned_kind)
            candidates = list(by_identity.order_by("-created"))
            # But "newest" is only safe while every candidate is the SAME PERSON.
            # A BVN is not a secret, so anyone can open a session against someone
            # else's — and if they open theirs last, newest-first would hand them the
            # victim's completed check. The replacement guards further down catch that
            # only once the victim is ALREADY verified, which is exactly the case
            # where the race does not matter. So refuse an ambiguous callback outright
            # and let both parties retry: a face check nobody can attribute must
            # verify nobody. Impossible in "session" mode, where the state names one.
            if len({candidate.user_id for candidate in candidates}) > 1:
                log.warning("wema_face_ambiguous_identity accounts=%s",
                            len({candidate.user_id for candidate in candidates}))
                alert("Face callback matched pending sessions on two accounts",
                      level="warning", accounts=len({c.user_id for c in candidates}))
                request.wema_action = "denied:ambiguous_identity"
                return JsonResponse({"status": True}, status=200)
            session = candidates[0] if candidates else None
            if session is not None:
                request.wema_action = "matched:by_identity"
        else:
            session = None
        if session is None:
            request.wema_action = "denied:unknown_session"
            return JsonResponse({"status": True}, status=200)
        if session.expired:
            session.status = WemaFaceSession.FAILED
            session.save(update_fields=["status", "updated"])
            request.wema_action = "denied:expired"
            return JsonResponse({"status": True}, status=200)
        if not claimed or not correlation:
            request.wema_action = "denied:not_verified"
            if session.account_failure_category in ("", WemaFaceSession.NOT_PASSED):
                session.status = WemaFaceSession.FAILED
                session.account_failure_category = WemaFaceSession.NOT_PASSED
                session.save(update_fields=["status", "account_failure_category", "updated"])
                user_id, failed_kind, session_id = session.user_id, session.identity_type, session.pk
                page_fault = bool(_FACE_PAGE_FAULT.search(said))
                db_transaction.on_commit(lambda: _tell_whatsapp_face_failed(
                    user_id, failed_kind, session_id, page_fault=page_fault))
            # Otherwise the bank was asked about an earlier pass on this link and has
            # not answered yet. That record and the open link stay as they are.
            return JsonResponse({"status": True}, status=200)
        if session.status == WemaFaceSession.FAILED:
            # A pass after a failed try on the same link. Everything below applies to
            # it as to a first try, and saves its own result.
            session.status = WemaFaceSession.PENDING
            session.account_failure_category = ""
            session.save(update_fields=["status", "account_failure_category", "updated"])
        if not hmac.compare_digest(hash_identifier(identity), session.identity_hash):
            # The bank verified a face against a DIFFERENT identity than the one this
            # session was opened with. Never lift a tier on that.
            session.status = WemaFaceSession.FAILED
            session.save(update_fields=["status", "updated"])
            log.warning("wema_face_identity_mismatch state=%s user=%s",
                        (state or "")[:8], session.user_id)
            alert("Wema face callback identity mismatch", level="warning",
                  session=(state or "")[:8])
            request.wema_action = "denied:identity_mismatch"
            return JsonResponse({"status": True}, status=200)
        if returned_kind and returned_kind != session.identity_type:
            session.status = WemaFaceSession.FAILED
            session.save(update_fields=["status", "updated"])
            request.wema_action = "denied:identity_type_mismatch"
            return JsonResponse({"status": True}, status=200)

        # Lock the user as well as the session. Two face sessions for two different
        # BVNs could otherwise both observe an unverified user and both succeed,
        # leaving the last writer as the account identity while retaining two proof
        # rows. Serialising here makes the second callback hit the replacement guard.
        user = User.objects.select_for_update().get(pk=session.user_id)
        kind = session.identity_type
        if session.is_account_recovery:
            from .account_recovery import active_account_recovery
            from utility.providers import partnership_new_business_allowed
            # A delayed/replayed result from the original attempt is not a fresh
            # customer challenge. Leave the authorized session open for its result.
            if WemaFaceSession.objects.exclude(pk=session.pk).filter(
                    user=user, correlation_id=correlation).exists():
                request.wema_action = "denied:reused_recovery_correlation"
                return JsonResponse({"status": True}, status=200)
            active = active_account_recovery(user, identity_type=kind, identity_hash=session.identity_hash)
            lookup = (wema_provider.get_account_details(user.phone, bvn=kind == "bvn")
                      if active and active.pk == session.pk else {})
            if (not partnership_new_business_allowed(user)
                    or lookup.get("mock") or lookup.get("account_number")
                    or lookup.get("account_lookup_state") != "not_found"):
                session.status = WemaFaceSession.FAILED
                session.account_state = "review_required"
                session.account_failure_category = "recovery_lookup_unresolved"
                session.save(update_fields=["status", "account_state", "account_failure_category", "updated"])
                request.wema_action = "denied:recovery_lookup_unresolved"
                return JsonResponse({"status": True}, status=200)
        flag_field = f"{kind}_verified"
        hash_field = f"{kind}_hash"
        last4_field = f"{kind}_last4"

        # A browser Origin is not proof: non-browser clients can spoof it. Validate
        # the correlation through Wema's authenticated without-OTP endpoint before
        # persisting any identity proof. Existing-account responses are deliberately
        # not accepted because they do not prove Wema evaluated this correlation.
        if (getattr(request, "wema_face_browser_origin", "")
                and not getattr(request, "wema_face_server_trusted", False)):
            provider_validated_account = wema_provider.create_wallet_with_face(
                user.phone or "", user.email or f"{user.phone}@zitch.app",
                identity_type=kind, identity_value=identity,
                correlation_id=correlation,
            )
            _record_face_account_outcome(session, provider_validated_account)
            # Neither an existing NUBAN nor echoed identity/contact values establish
            # that Wema validated this c_id. Only an explicit, non-simulated success
            # from the authenticated correlation request can attest a browser claim.
            if (provider_validated_account.get("success") is not True
                    or provider_validated_account.get("mock")):
                bank_unreachable = (not provider_validated_account.get("mock")
                                    and provider_validated_account.get("failure_category")
                                    in {"gateway_unavailable", "invalid_response"})
                if bank_unreachable:
                    # The bank never judged this correlation, so nothing is granted
                    # and nothing is spent: the session stays open until it expires
                    # and the customer's link works again once the bank answers.
                    request.wema_action = "deferred:provider_unreachable"
                    log.warning("wema_face_browser_correlation_unconfirmed user=%s kind=%s",
                                user.id, id_type(kind))
                    user_id, session_id = user.id, session.pk
                    db_transaction.on_commit(lambda: _tell_whatsapp_face_retry(
                        user_id, kind, correlation=correlation, session_id=session_id))
                    return JsonResponse({"status": True}, status=200)
                session.status = WemaFaceSession.FAILED
                session.save(update_fields=["status", "updated"])
                request.wema_action = "denied:provider_correlation_validation"
                log.warning("wema_face_browser_correlation_rejected user=%s kind=%s",
                            user.id, id_type(kind))
                # The bank already holds an account for an identity this customer
                # proved BEFORE this callback. Nothing here is granted on the
                # browser claim; the read-back needs that earlier proof and a
                # matching holder name, and runs after commit, outside the locks.
                if (provider_validated_account.get("failure_category") == "existing_customer"
                        and getattr(user, flag_field, False)
                        and hmac.compare_digest(getattr(user, hash_field, "") or "",
                                                session.identity_hash)):
                    user_id = user.id
                    db_transaction.on_commit(
                        lambda: _reconnect_existing_customer(user_id, kind))
                return JsonResponse({"status": True}, status=200)

        # A successful face check may CLAIM an unverified identity, but it may not
        # replace a different identity this account has already proven. The global
        # uniqueness check closes the race with another customer claiming the same
        # identity through OTP at the same time; the database constraint is the final
        # guard and the inner savepoint lets us turn that collision into a clean deny.
        stored_hash = getattr(user, hash_field, "") or ""
        if getattr(user, flag_field, False) and not hmac.compare_digest(
                stored_hash, session.identity_hash):
            session.status = WemaFaceSession.FAILED
            session.save(update_fields=["status", "updated"])
            request.wema_action = "denied:verified_identity_replacement"
            return JsonResponse({"status": True}, status=200)
        if User.objects.exclude(pk=user.pk).filter(
                **{hash_field: session.identity_hash}).exists():
            session.status = WemaFaceSession.FAILED
            session.save(update_fields=["status", "updated"])
            request.wema_action = "denied:identity_owned"
            return JsonResponse({"status": True}, status=200)

        setattr(user, hash_field, session.identity_hash)
        setattr(user, last4_field, identity[-4:])
        setattr(user, flag_field, True)
        user.recompute_tier()
        try:
            with db_transaction.atomic():
                user.save(update_fields=[hash_field, last4_field, flag_field, "tier"])
                record_identity_proof(
                    user, kind, session.identity_hash,
                    source=IdentityProof.WEMA_FACE,
                    provider_reference=correlation,
                    prehashed=True,
                )
        except IntegrityError:
            session.status = WemaFaceSession.FAILED
            session.save(update_fields=["status", "updated"])
            request.wema_action = "denied:identity_race"
            return JsonResponse({"status": True}, status=200)

        session.status = WemaFaceSession.VERIFIED
        session.correlation_id = correlation
        session.save(update_fields=["status", "correlation_id", "updated"])

    # A face pass can also replace OTP in Tier-1 account creation. The creation call
    # is intentionally outside the database transaction: an APIM timeout must not
    # hold locks or roll back genuine identity proof. Wema's profiled account callback
    # remains the authoritative NUBAN delivery; the local recheck observes a callback
    # which may already have attached the account.
    account_started = True
    account_failed = False
    from .services import attach_existing_bank_account, get_or_create_wallet
    wallet = get_or_create_wallet(user)
    if not wallet.account_number:
        account = provider_validated_account or wema_provider.create_wallet_with_face(
            user.phone or "", user.email or f"{user.phone}@zitch.app",
            identity_type=kind, identity_value=identity,
            correlation_id=correlation,
        )
        _record_face_account_outcome(session, account)
        account_started = bool(account.get("success") and account.get("account_started", True))
        account_failed = not account_started
        # Recheck locally on BOTH outcomes: an authenticated account callback may
        # already have attached the NUBAN. No unsupported phone lookup or duplicate
        # creation attempt is made here.
        try:
            recovered, _detail = attach_existing_bank_account(
                user, using_bvn=kind == "bvn")
            if recovered and recovered.account_number:
                account_started = True
                account_failed = False
        except Exception:  # noqa: BLE001 — callback/reconcile remains authoritative
            log.warning("wema_face_account_readback_failed user=%s", user.id,
                        exc_info=True)
        if account_failed:
            log.warning(
                "wema_face_account_start_failed user=%s kind=%s message_fingerprint=%s",
                user.id, id_type(kind),
                _fingerprint(str(account.get("message") or "")),
            )
            alert("Wema face identity passed but account creation did not start",
                  level="error", user_id=user.id, identity_type=kind)
    wallet.refresh_from_db(fields=["account_number"])
    request.wema_action = "verified"
    _tell_whatsapp_face_passed(
        user, kind,
        account_pending=bool(account_started and not wallet.account_number),
        account_failed=account_failed,
    )
    return JsonResponse({"status": True}, status=200)


def _reconnect_existing_customer(user_id: int, kind: str) -> None:
    """Attach the account the bank already holds for a verified customer.

    Without this the customer is left on a failed face check with no message, and
    replying 6 sends them through BVN and face again for the same refusal.
    """
    from accounts.models import User
    from whatsapp.models import PendingAction, WhatsAppLink

    from .services import attach_existing_bank_account, notify_funding_account_reconnected

    try:
        user = User.objects.get(pk=user_id)
        wallet, detail = attach_existing_bank_account(user, using_bvn=kind == "bvn")
    except Exception:  # noqa: BLE001 - the repair sweep retries this read-back
        log.warning("wema_face_existing_reconnect_failed user=%s", user_id, exc_info=True)
        return
    if wallet is not None and wallet.account_number:
        log.info("wema_face_existing_account_reconnected user=%s kind=%s", user_id, kind)
        notify_funding_account_reconnected(user)
        return
    log.warning("wema_face_existing_account_unresolved user=%s kind=%s detail=%s",
                user_id, kind, str(detail or "")[:160])
    try:
        PendingAction.objects.filter(user=user, action_type="add_account").delete()
        msisdn = (WhatsAppLink.objects
                  .filter(user=user, status=WhatsAppLink.ACTIVE)
                  .exclude(wa_msisdn="")
                  .values_list("wa_msisdn", flat=True).first())
        if msisdn:
            from whatsapp.router import EXISTING_ACCOUNT_RECONNECT_MESSAGE, reply
            reply(msisdn, EXISTING_ACCOUNT_RECONNECT_MESSAGE.format(kind=kind.upper()))
    except Exception:  # noqa: BLE001
        log.warning("wema_face_existing_notify_failed user=%s", user_id, exc_info=True)


def _tell_whatsapp_face_retry(user_id: int, kind: str, *, correlation: str = "",
                              session_id=None) -> None:
    """The face check finished but the bank could not be reached to confirm it.

    Without this the customer, who did everything right, hears nothing: the
    callback answers 200 either way. Their session is left open, so the link they
    already have works again once the bank answers. Sent through the outbox
    (``wallet.notices``): once per face check, retried on a Meta error, and
    dropped if the bank confirms the check before it goes out."""
    from accounts.models import User

    from .notices import queue_face_retry

    try:
        user = User.objects.get(pk=user_id)
        queue_face_retry(user, kind, correlation=correlation, session_id=session_id)
    except Exception:  # noqa: BLE001 - a messaging hiccup must not fail the callback
        log.warning("wa_face_retry_notify_failed user=%s", user_id, exc_info=True)


def _tell_whatsapp_face_failed(user_id: int, kind: str, session_id, *, page_fault: bool) -> None:
    """A try did not pass on the bank's own page. The customer sees only the page's
    "Something went wrong", so say what it means here and what they can do next.
    Once per link: the page reports every failed try."""
    from accounts.models import User

    from .notices import queue_face_failed

    try:
        queue_face_failed(User.objects.get(pk=user_id), kind, session_id, page_fault=page_fault)
    except Exception:  # noqa: BLE001 - a messaging hiccup must not fail the callback
        log.warning("wa_face_failed_notify_failed user=%s", user_id, exc_info=True)


def _tell_whatsapp_face_passed(user, identity_type: str,
                               *, account_pending: bool = False,
                               account_failed: bool = False) -> None:
    """Close the loop for a customer who started this in chat.

    The result arrives on OUR server, so a chat customer is left staring at a link
    with no idea whether it worked. Sent AFTER the transaction commits and never
    allowed to fail the callback: the tier is already lifted, and a messaging hiccup
    must not turn a completed verification into a 500 the bank will retry.
    """
    from whatsapp.models import PendingAction, WhatsAppLink

    try:
        # If account creation started, this face result replaced the bank SMS code
        # and the old action must stop intercepting later messages. When account
        # creation failed, keep that OTP action alive as the customer's fallback.
        if not account_failed:
            PendingAction.objects.filter(
                user=user, action_type="add_account",
            ).delete()
        msisdn = (WhatsAppLink.objects
                  .filter(user=user, status=WhatsAppLink.ACTIVE)
                  .exclude(wa_msisdn="")
                  .values_list("wa_msisdn", flat=True).first())
        if not msisdn:
            return
        from whatsapp.router import reply
        if account_failed:
            account_note = ("\n\n⚠️ Your identity is verified, but we could not confirm "
                            "account creation. Account setup needs review. Please do not "
                            "repeat BVN or face verification; no funding account is ready yet.")
            if PendingAction.objects.filter(
                    user=user, action_type="add_account", state="otp",
                    expires_at__gt=timezone.now()).exists():
                account_note += " If you received the existing setup code, you can still enter the SMS code."
        elif account_pending:
            account_note = ("\n\n🏦 Your account is being created; we'll confirm the "
                            "account number when the bank sends it.")
        else:
            account_note = ""
        reply(msisdn, f"✅ *{identity_type.upper()} verified by face.*\n\n"
                      f"You're now Tier {user.tier} — up to "
                      f"₦{user.transaction_limit:,.0f} per transaction."
                      + account_note)
    except Exception:  # noqa: BLE001
        log.warning("wa_face_notify_failed user=%s", user.id, exc_info=True)


# ---------------------------------------------------------------------------
# Tier 3 address verification callback
# ---------------------------------------------------------------------------
#: What Wema asked us to answer with (17 Nov 2026).
ADDRESS_CB_RESPONSE = {
    "title": "Account Upgraded Successfully",
    "message": ("Address has been verified and account upgraded successfully for the "
                "account with details below"),
}
_ADDRESS_FAILED_WORDS = re.compile(
    r"\b(fail(ed|ure)?|reject(ed)?|declin(ed|e)|unsuccessful|not\s+(verified|found|successful)|"
    r"unverified|mismatch|invalid|denied)\b", re.I)
_ADDRESS_DONE_WORDS = re.compile(r"\b(upgraded|verified|successful(ly)?|approved|completed?)\b", re.I)


def address_callback_outcome(body: dict) -> str:
    """"verified", "rejected" or "" (says neither) from an address callback's
    title and message. A failure word wins over a success word."""
    text = " ".join(str(body.get(key) or "") for key in ("title", "message"))
    if _ADDRESS_FAILED_WORDS.search(text):
        return "rejected"
    return "verified" if _ADDRESS_DONE_WORDS.search(text) else ""


def is_address_callback(body: dict) -> bool:
    """An address-verification result: it talks about the address or an upgrade.
    The account-opening callback has the same envelope (requestType 2, data.nuban),
    so this is how the two are told apart when Wema sends one to the other's URL."""
    text = " ".join(str(body.get(key) or "") for key in ("title", "message"))
    return bool(re.search(r"\b(address|upgrade[ds]?)\b", text, re.I))


@wema_callback("address")
def wema_address_callback(request):
    """Wema reports the result of a Tier 3 address verification
    (partner-account-upgrade-tier3).

    Payload, as Wema gave it on 17 Nov 2026:
        {title, message, data: {email, nuban, nubanName, type, nubanStatus,
         phoneNumber}, requestType: 2}
    with title "Account Upgraded Successfully" and message "Address has been
    verified and account upgraded successfully ..." when it passes, and title
    "Address verification failed" / message "Address verification failed for
    customer with details below" when it fails. We answer with the success
    title and message. Wema calls from 135.236.18.76 and 74.178.162.156
    (DEFAULT_CALLBACK_IPS).

    Tier 3 is granted only when all of these hold:
      * the call passed the path key and source-IP checks (the decorator);
      * data.nuban is a Zitch wallet's account;
      * that customer has an address sent to the bank for THAT account and still
        waiting (send_tier3_address allows one at a time, so the callback can only
        be about that request);
      * the bank's own partner-account-kyc-status read-back shows Tier 3.
    Zitch's own limiter (17 Nov 2026): a verified address is recorded, but the
    account moves to Tier 3 only when the customer taps Tier 3 (kyc_claim_tier).
    A refusal stops the wait and is reported to the customer in WhatsApp; a
    pass is never announced. Always answers 200.
    """
    raw_body = request.wema_body
    body = _account_envelope(raw_body)
    outcome = address_callback_outcome(body)
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    top = {str(key).casefold(): value for key, value in (raw_body or {}).items()}
    account = re.sub(r"\D", "", str(data.get("nuban") or data.get("accountnumber")
                                     or top.get("nuban") or top.get("accountnumber") or ""))
    log.info("wema_address_cb account=%s outcome=%s ip=%s",
             _fingerprint(account) if account else "-", outcome or "unclear", request.wema_ip)
    request.wema_action = "address:" + settle_address_verification(account, outcome)
    return JsonResponse(ADDRESS_CB_RESPONSE, status=200)


def settle_address_verification(account: str, outcome: str) -> str:
    """Apply an address-verification result to the customer behind `account`.
    Returns what happened, for the webhook record."""
    from accounts.models import User

    from .models import Wallet

    if len(account) != 10:
        return "no_account"
    wallet = Wallet.objects.filter(account_number=account).select_related("user").first()
    if wallet is None:
        return "unknown_account"
    user = wallet.user
    if user.address_verified:
        return "already_verified"
    waiting = (user.address_verification_pending or user.tier3_review == "pending")
    if not waiting or (user.address_verification_account_number
                       and user.address_verification_account_number != account):
        log.warning("wema_address_cb_no_request user=%s outcome=%s", user.pk, outcome)
        return "no_pending_request"
    if outcome == "rejected":
        refused_at = timezone.now()
        User.objects.filter(pk=user.pk).update(
            address_verification_pending=False, tier3_review="rejected",
            tier3_review_at=refused_at)
        # A refusal is the one result the customer is told about; a pass is
        # silent and Tier 3 applies when they tap it (17 Nov 2026). It arrives
        # long after they last wrote, so it goes through the outbox, which
        # sends the approved template once their 24-hour window has closed.
        from .notices import queue_tier3_refused
        queue_tier3_refused(user, refused_at)
        return "rejected"
    if outcome != "verified":
        return "unclear"
    # The webhook ties this result to this account and the one address we sent.
    # Remember it before reading the bank back: Wema sends a webhook once and does
    # not retry, so if its own record lags, the reconcile job (every five minutes)
    # finishes Tier 3 from this note once the record shows it.
    User.objects.filter(pk=user.pk).update(tier3_review=TIER3_BANK_OK,
                                           tier3_review_at=timezone.now())
    return grant_tier3_once_bank_shows_it(user, wallet)


def grant_tier3_once_bank_shows_it(user, wallet, status=None) -> str:
    """Wema's webhook said the address passed (``tier3_review`` is TIER3_BANK_OK).
    Record it as verified once the bank's own record shows Tier 3: "verified",
    or "unconfirmed" while the record still lags. ``status`` is a read-back the
    caller already has; otherwise the bank is read here.

    The account stays below Tier 3 until the customer taps Tier 3: that tap
    (kyc_claim_tier → apply_confirmed_tier) is what lifts the cap."""
    from accounts.models import User
    from wallet.address_verification import bank_tier_number

    from .models import Wallet

    if status is None:
        status = wema_provider.get_kyc_status(wallet.account_number)
    if (not isinstance(status, dict) or status.get("success") is not True or status.get("mock")
            or bank_tier_number(status.get("tier")) < 3):
        log.warning("wema_address_unconfirmed user=%s tier=%r", user.pk,
                    status.get("tier") if isinstance(status, dict) else None)
        return "unconfirmed"
    with db_transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        if locked.address_verified:
            return "already_verified"
        if (locked.tier3_review != TIER3_BANK_OK
                or locked.address_verification_account_number not in ("", wallet.account_number)):
            # A new address was sent meanwhile, or this note is not ours to settle.
            return "no_pending_request"
        locked.address_verified = True
        locked.address_verification_pending = False
        locked.tier3_review, locked.tier3_review_at = "", None
        # Held below Tier 3 until the customer taps it, whatever the cap was before.
        locked.tier_cap = min(locked.tier_cap, 2)
        locked.recompute_tier()
        locked.save(update_fields=["address_verified", "address_verification_pending",
                                   "tier3_review", "tier3_review_at", "tier_cap", "tier"])
        Wallet.objects.filter(pk=wallet.pk).update(bank_tier=3)
    log.info("wema_address_verified user=%s tier=%s", user.pk, locked.tier)
    return "verified"


#: ``tier3_review`` when Wema's webhook said the address passed but the bank's
#: own record did not show Tier 3 yet. It does not expire: the bank answered.
TIER3_BANK_OK = "bank_ok"

