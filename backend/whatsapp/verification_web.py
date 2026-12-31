"""PIN-gated, action-scoped mobile web verification; never an API session.

Router contract: ``start_verification(user, msisdn, 2 | 3) -> https URL``.
An inactive/mismatched link raises ValueError. A new link retires earlier web
verification actions for that phone. Other WhatsApp actions are untouched.

Tier 3 calls accounts.views.verify_kyc_address, the service shared with the
kyc_address API, retaining its validation/provider decisions and shared rate limit.
The API's JSON/bearer
transport is replaced ONLY here by a bounded form and action-scoped PIN proof.
No AccessToken is issued, and no caller can choose an endpoint or account.

Tier 2 uses its own link (face_page): a Zitch camera page whose selfie goes
to the bank's Tier 2 upgrade with this account. The bank's read-back, not the
submission, raises the tier. No third-party liveness vendor is involved.
"""
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import ImproperlyConfigured, RequestDataTooBig, SuspiciousOperation
from django.db import transaction
from django.http import HttpResponseRedirect
from django.middleware.csrf import rotate_token
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.csrf import csrf_exempt, csrf_protect, ensure_csrf_cookie
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from common.http import evaluate_transaction_pin
from common.photos import open_photo
from common.ratelimit import ratelimit
from utility.providers import partnership_new_business_allowed

from .liveness import liveness_context, secure_camera_headers
from .models import PendingAction, WhatsAppLink

log = logging.getLogger("whatsapp")

TTL_SECONDS = 15 * 60
ACTION_TYPE = "verification_web"
PIN, READY = "web_pin", "web_ready"
PROCESSING, COMPLETE, REVIEW = "web_processing", "web_complete", "web_review"
SALT = "whatsapp.verification.web.v1"
MAX_IMAGE_BYTES = 2_000_000
MAX_REQUEST_BYTES = MAX_IMAGE_BYTES + 32_768
ADDRESS_FIELDS = {
    "buildingNumber": 24, "street": 100, "city": 60, "state": 60,
    "lga": 60,
}
# Asked for until 26 Dec 2026. A page opened before then still posts them: they are ignored.
OLD_ADDRESS_FIELDS = {"landmark", "postalCode"}



def _public_origin():
    value = (getattr(settings, "ZITCH_LINKS", {}).get("API_BASE") or "").rstrip("/")
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.netloc or parts.username or parts.password
            or parts.path or parts.query or parts.fragment):
        raise ImproperlyConfigured("ZITCH_LINKS.API_BASE must be an HTTPS origin")
    return value


def _credential_stamp(user):
    # Revokes web grants after a phone, login password or transaction PIN change.
    value = json.dumps([user.pk, user.phone, user.password, user.transaction_pin])
    return salted_hmac(SALT + ".credentials", value, algorithm="sha256").hexdigest()


def _link_stamp(link):
    return [link.created.isoformat(), link.linked_at.isoformat() if link.linked_at else ""]


def _binding(pa):
    payload = pa.payload
    value = json.dumps([
        pa.pk, pa.user_id, pa.msisdn, pa.action_type, pa.expires_at.isoformat(),
        pa.created.isoformat(), payload.get("tier"), payload.get("link_id"),
        payload.get("link_stamp"), payload.get("credentials"), payload.get("nonce"),
    ], separators=(",", ":"))
    return salted_hmac(SALT + ".binding", value, algorithm="sha256").hexdigest()


def _verification_allowed(user, tier):
    """Keep KYC identity proof independent of unresolved banking balances.

    Tier 2 needs a verified Tier 1 identity and a bank account to upgrade; the
    upgrade service itself re-checks the bank's eligibility. This only opens
    the verification page; it NEVER lifts the separate bank funding and spend
    holds. Tier 3 still follows the bank's eligibility/upgrade policy,
    including its global lifecycle switch.
    """
    if tier == 2:
        # Tier 2 upgrades a bank account; with no account there is nothing to
        # upgrade, and the customer would finish liveness for no result.
        from wallet.models import Wallet
        has_account = Wallet.objects.filter(user_id=user.pk).exclude(account_number="").exists()
        return bool(user.is_active and user.tier1_identity_verified and has_account)
    return partnership_new_business_allowed(user)


def start_verification(user, msisdn, tier):
    """Create one 15-minute, PIN-gated capability for an already linked phone."""
    origin = _public_origin()
    if isinstance(tier, bool) or str(tier) not in ("2", "3"):
        raise ValueError("Verification tier must be 2 or 3")
    tier = int(tier)
    msisdn = str(msisdn or "").removeprefix("+")
    if not re.fullmatch(r"[1-9][0-9]{7,14}", msisdn):
        raise ValueError("An active WhatsApp link is required")
    with transaction.atomic():
        current = get_user_model().objects.select_for_update().filter(
            pk=user.pk, is_active=True).first()
        link = WhatsAppLink.objects.select_for_update().filter(
            user_id=user.pk, wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE).first()
        if current is None or link is None:
            raise ValueError("An active WhatsApp link is required")
        if not _verification_allowed(current, tier):
            raise ValueError("This verification is unavailable for your account")
        PendingAction.objects.filter(
            user=current, msisdn=msisdn, action_type=ACTION_TYPE,
            state__in=(PIN, READY),
        ).update(state="web_retired", expires_at=timezone.now())
        pa = PendingAction.objects.create(
            user=current, msisdn=msisdn, action_type=ACTION_TYPE, state=PIN,
            expires_at=timezone.now() + timedelta(seconds=TTL_SECONDS),
            payload={"tier": tier, "link_id": link.pk, "link_stamp": _link_stamp(link),
                     "credentials": _credential_stamp(current),
                     "nonce": secrets.token_hex(32)},
        )
        # The URL carries an opaque action id and MAC, never a phone, identity,
        # credential or an app/API bearer token. Binding data remains server-side.
        token = signing.dumps({"p": pa.pk, "b": _binding(pa)}, salt=SALT)
    return origin + reverse("whatsapp_verification", kwargs={"token": token})


def _decode(token):
    if not isinstance(token, str) or len(token) > 512:
        return None
    try:
        value = signing.loads(token, salt=SALT, max_age=TTL_SECONDS)
        if (isinstance(value, dict) and type(value.get("p")) is int
                and 0 < value["p"] < 2**63 and isinstance(value.get("b"), str)
                and len(value["b"]) == 64):
            return value
    except (signing.BadSignature, ValueError, TypeError):
        pass
    return None


def _resolve(claims, *, lock=False, status_only=False):
    """Called inside an atomic block when mutating: user -> link -> action locks."""
    if claims is None:
        return None, None
    pa = PendingAction.objects.filter(pk=claims["p"], action_type=ACTION_TYPE).first()
    if pa is None or not isinstance(pa.payload, dict):
        return None, None
    users, links, actions = get_user_model().objects, WhatsAppLink.objects, PendingAction.objects
    if lock:
        users, links, actions = (users.select_for_update(), links.select_for_update(),
                                actions.select_for_update())
    user = users.filter(pk=pa.user_id, is_active=True).first()
    link = links.filter(pk=pa.payload.get("link_id"), user_id=pa.user_id,
                        wa_msisdn=pa.msisdn, status=WhatsAppLink.ACTIVE).first()
    if lock:
        pa = actions.filter(pk=claims["p"], action_type=ACTION_TYPE).first()
    readable_pending = bool(pa and status_only and pa.state == REVIEW
                            and pa.payload.get("address_pending") is True)
    if (not pa or not user or not link or pa.user_id != user.pk or pa.expired
            or (pa.state not in (PIN, READY) and not readable_pending) or pa.payload.get("tier") not in (2, 3)
            or pa.payload.get("link_id") != link.pk or pa.msisdn != link.wa_msisdn
            or pa.payload.get("link_stamp") != _link_stamp(link)
            or not hmac.compare_digest(pa.payload.get("credentials", ""), _credential_stamp(user))
            or not hmac.compare_digest(claims["b"], _binding(pa))):
        return None, None
    # Recheck existing, unsubmitted grants after a lifecycle switch or an
    # individual migration. Retained credentials must not keep the old address
    # form open. Submitted operations resolve outside this capability reader;
    # their processing/review/completion records remain untouched.
    if not _verification_allowed(user, pa.payload.get("tier")):
        return None, None
    return pa, user


def _cookie_name(pa):
    return f"__Secure-wa_verify_{pa.pk}"


def _has_proof(request, pa, user):
    proof = request.COOKIES.get(_cookie_name(pa), "")
    expected = pa.payload.get("browser_proof", "")
    readable_pending = pa.state == REVIEW and pa.payload.get("address_pending") is True
    return bool((pa.state == READY or readable_pending) and expected and len(proof) == 43
                and not user.pin_locked and not user.pin_reset_required
                and hmac.compare_digest(hashlib.sha256(proof.encode()).hexdigest(), expected))


def _page(request, screen="closed", *, status=200, message="", **context):
    return render(request, "whatsapp/verification_web.html", {
        "screen": screen, "message": message, "nonce": request.verification_nonce,
        **context,
    }, status=status)


def _proof_required():
    # Keep this predicate identical to the shared address service. Re-evaluate
    # for every form display/submission; no client field decides the provider.
    from accounts.views import kyc_provider

    return kyc_provider() != "wema"


def _bank_address_unavailable():
    from accounts.views import kyc_provider, wema

    return kyc_provider() == "wema" and not wema.address_verify_live()


def _pending_page(request):
    # A sent address is Processing, as in the app and the chat: never a
    # support review (review, Nov 2026).
    return _page(request, "pending", status=202, can_refresh=True, needs_review=False)


def _form(request, pa, user, *, message="", status=200, values=None, refresh_status=True):
    if not _has_proof(request, pa, user):
        if pa.state == REVIEW:
            return _page(request, status=403)
        return _page(request, "pin", status=status, message=message)
    if pa.payload["tier"] == 2:
        if user.face_verified and user.tier >= 2:
            return _page(request, "face_complete")
        # Older PIN-gated Tier 2 links now hand over to the camera page.
        token = request.path.rstrip("/").rsplit("/", 1)[-1]
        return _page(request, "tier2", status=status, message=message,
                     face_url=reverse("whatsapp_face", kwargs={"token": token}))
    from accounts.views import _kyc_state

    if refresh_status and user.address_verification_pending:
        from wallet.address_verification import refresh_address_verification

        refresh_address_verification(user)
    address_status = (_kyc_state(user) if refresh_status else {
        "address_verified": user.address_verified,
        "address_verification_pending": user.address_verification_pending})
    if address_status.get("address_verified"):
        return _page(request, "complete")
    if address_status.get("address_verification_pending"):
        return _pending_page(request)
    if pa.state == REVIEW:
        return _page(request, "review", status=503)
    from wallet.address_verification import tier3_address_capability

    capability = tier3_address_capability()
    if capability["tier3_address_available"] is False:
        return _page(request, "unavailable", status=503,
                     message=capability["tier3_address_unavailable_reason"])
    if not (user.tier1_identity_verified and user.face_verified
            and user.phone_verified and user.tier >= 2):
        return _page(request, "unavailable", status=409,
                     message="Complete Tier 2 identity verification before verifying your address. "
                             "Return to WhatsApp to continue.")
    if _bank_address_unavailable():
        return _page(request, "unavailable", status=503,
                     message="Address verification is temporarily unavailable. Your address has not been submitted. "
                             "Please try again later or return to WhatsApp.")
    from .lgas import LGAS_BY_STATE

    return _page(request, "address", status=status, message=message,
                 values=values or {}, lgas={state: list(names) for state, names in LGAS_BY_STATE.items()},
                 proof_required=_proof_required())


@sensitive_variables()
def _address_data(request):
    allowed = {"action", "csrfmiddlewaretoken", *ADDRESS_FIELDS, *OLD_ADDRESS_FIELDS}
    if (set(request.POST) - allowed or set(request.FILES) - {"document"}
            or any(len(request.POST.getlist(k)) != 1 for k in request.POST)
            or len(request.FILES.getlist("document")) > 1):
        return None, {}, "Submit the address form using the fields shown on this page."
    values = {name: request.POST.get(name, "").strip() for name in ADDRESS_FIELDS}
    for name, limit in ADDRESS_FIELDS.items():
        if (not values[name] or len(values[name]) > limit
                or any(ord(char) < 32 for char in values[name])):
            return None, values, "Enter a building number, street, city, state and LGA within the field limits."
    from .lgas import LGAS_BY_STATE

    state = next((s for s in LGAS_BY_STATE if s.lower() == values["state"].lower()), "")
    lga = next((name for name in LGAS_BY_STATE.get(state, ()) if name.lower() == values["lga"].lower()), "")
    if not lga:
        return None, values, "Choose your state and LGA from the list."
    values.update(state=state, lga=lga)
    address = f"{values['buildingNumber']} {values['street']}"
    if len(address) < 6 or len(", ".join([address, values["city"], values["state"]])) > 255:
        return None, values, "Enter a full residential address of at most 255 characters."
    data = {**values, "address": address, "country": "Nigeria"}
    if not _proof_required():
        # A stale document-rail page may still submit a file after configuration
        # changes. Do not read/forward/retain that unnecessary image on the bank rail.
        return data, values, ""
    upload = request.FILES.get("document")
    if upload is None:
        return None, values, "Upload a proof-of-address photo: a utility bill or bank statement."
    if upload.size > MAX_IMAGE_BYTES:
        return None, values, "Choose a JPEG or PNG photo under 2 MB."
    raw = upload.read(MAX_IMAGE_BYTES + 1)
    try:
        # Checked but never decoded, so it may be larger than a photo we read.
        with open_photo(raw, max_pixels=20_000_000) as proof:
            if (proof.format not in ("JPEG", "PNG") or len(raw) > MAX_IMAGE_BYTES
                    or getattr(proof, "n_frames", 1) != 1):
                raise ValueError("Invalid image")
            proof.verify()
    except (OSError, ValueError, SyntaxError):
        return None, values, "Choose a readable JPEG or PNG photo under 2 MB."
    # Explicit fields only. Never forward account ids, client verification flags,
    # URLs, bearer credentials, or an arbitrary operation from the request.
    return {**data, "document": base64.b64encode(raw).decode("ascii")}, values, ""


@ratelimit("kyc_address", limit=10, window=600)
@sensitive_variables()
def _run_address_operation(request, user, data):
    """The sole supported backend operation; authorization already passed.

    Same rate-limit scope as accounts.kyc_address; the service retains all KYC
    prerequisites, identity proof and provider checks. No headers, cookies or
    client-supplied authentication are passed to it.
    """
    from accounts.views import submit_tier3_address

    return submit_tier3_address(user, data)


@sensitive_variables()
def _submit(request, claims):
    action = request.POST.get("action", "")
    if action in ("tier2", "face_status"):
        # Tier 2 now runs on the camera page (face_page), not on this form.
        return _page(request, "unavailable", status=410,
                     message="Open the Tier 2 link from WhatsApp to take your selfie.")
    if action == "status":
        # Readback may make a bank GET and lock Wallet -> User. Authenticate in
        # a short transaction, then release User/Link/Action before that call.
        with transaction.atomic():
            pa, user = _resolve(claims, lock=True, status_only=True)
            if pa is None:
                return _page(request, status=410)
            if (pa.payload["tier"] != 3
                    or set(request.POST) - {"action", "csrfmiddlewaretoken"} or request.FILES
                    or any(len(request.POST.getlist(k)) != 1 for k in request.POST)):
                return _page(request, "error", status=400,
                             message="Use the status button on this page.")
            if not _has_proof(request, pa, user):
                return _page(request, "pin", status=403,
                             message="Enter your transaction PIN to continue.")
        response = _form(request, pa, user)
        current, current_user = _resolve(claims, status_only=True)
        if current is None or not _has_proof(request, current, current_user):
            return _page(request, status=410)
        return response
    with transaction.atomic():
        pa, user = _resolve(claims, lock=True)
        if pa is None:
            return _page(request, status=410)
        if action == "pin":
            if (set(request.POST) - {"action", "pin", "csrfmiddlewaretoken"}
                    or request.FILES or any(len(request.POST.getlist(k)) != 1 for k in request.POST)):
                return _page(request, "pin", status=400, message="Enter your transaction PIN.")
            if user.pin_reset_required:
                return _page(request, "pin", status=403,
                             message="Reset your transaction PIN in WhatsApp before continuing.")
            raw_pin = request.POST.get("pin", "")
            # Malformed guesses spend the same cross-channel attempt budget too.
            passed, code, message = evaluate_transaction_pin(user, raw_pin[:128])
            if not passed:
                return _page(request, "pin", status=429 if code == "pin_locked" else 403,
                             message=message)
            proof = secrets.token_urlsafe(32)
            pa.payload["browser_proof"] = hashlib.sha256(proof.encode()).hexdigest()
            pa.state = READY
            pa.save(update_fields=["payload", "state"])
            rotate_token(request)
            response = HttpResponseRedirect(request.path, status=303)
            response.set_cookie(_cookie_name(pa), proof,
                                max_age=max(1, int((pa.expires_at - timezone.now()).total_seconds())),
                                secure=True, httponly=True, samesite="Strict", path=request.path)
            return response
        if not _has_proof(request, pa, user):
            return _page(request, "pin", status=403,
                         message="Enter your transaction PIN to continue.")
        if action != "address" or pa.payload["tier"] != 3:
            return _page(request, "unavailable", status=400,
                         message="This action is not available from this verification link.")
        if not (user.tier1_identity_verified and user.face_verified
                and user.phone_verified and user.tier >= 2):
            return _form(request, pa, user, refresh_status=False)
        if user.address_verified:
            return _page(request, "complete")
        if user.address_verification_pending:
            return _pending_page(request)
        from wallet.address_verification import tier3_address_capability

        if tier3_address_capability()["tier3_address_available"] is False:
            return _form(request, pa, user, refresh_status=False)
        if _bank_address_unavailable():
            return _form(request, pa, user, refresh_status=False)
        data, values, error = _address_data(request)
        if error:
            return _form(request, pa, user, status=400, message=error, values=values, refresh_status=False)
        # Commit the claim BEFORE making a provider call. A timeout/crash must not
        # roll back to READY and allow a second external verification. Conditional
        # update also guards DBs where select_for_update is unavailable (SQLite).
        if not PendingAction.objects.filter(pk=pa.pk, state=READY).update(state=PROCESSING):
            return _page(request, status=409)

    try:
        result = _run_address_operation(request, user, data)
        body = json.loads(result.content)
        user.refresh_from_db()
        verified = (result.status_code == 200 and isinstance(body, dict)
                    and body.get("success") is True and user.address_verified)
    except Exception:  # Do not log exception text, images, identities or provider payloads.
        PendingAction.objects.filter(pk=pa.pk, state=PROCESSING).update(state=REVIEW)
        return _page(request, "review", status=503)
    if verified:
        PendingAction.objects.filter(pk=pa.pk, state=PROCESSING).update(state=COMPLETE)
        response = _page(request, "complete")
        response.delete_cookie(_cookie_name(pa), path=request.path, samesite="Strict")
        return response
    if result.status_code == 202 and isinstance(body, dict) and body.get("pending") is True:
        pa.payload["address_pending"] = True
        PendingAction.objects.filter(pk=pa.pk, state=PROCESSING).update(state=REVIEW, payload=pa.payload)
        return _pending_page(request)
    if result.status_code in (400, 403, 409, 413, 422, 429):
        # Only an explicit rejection permits correction/retry. Never echo raw
        # provider messages; they may contain identity numbers or uploaded data.
        PendingAction.objects.filter(pk=pa.pk, state=PROCESSING).update(state=READY)
        messages = {
            403: "Verification was refused. Check your account verification status in WhatsApp.",
            409: "Your account is not ready for this step. Check its status in WhatsApp.",
            429: "Too many verification requests. Wait a few minutes before trying again.",
        }
        # Re-resolve after dispatch: unlink/reset/expiry must take effect even on
        # an error page returned by a slow provider.
        current, current_user = _resolve(claims)
        if current is None:
            return _page(request, status=410)
        correction = "We could not verify this address. Check every address field."
        if _proof_required():
            correction += " Use a clear utility bill or bank statement showing your name and address."
        return _form(request, current, current_user, status=result.status_code, values=values,
                     message=messages.get(result.status_code, correction))
    PendingAction.objects.filter(pk=pa.pk, state=PROCESSING).update(state=REVIEW)
    return _page(request, "review", status=503)


@csrf_protect
@ensure_csrf_cookie
@ratelimit("wa_verification_web", limit=60, window=300)
def _protected(request, token):
    claims = _decode(token)
    if request.method == "POST":
        return _submit(request, claims)
    pa, user = _resolve(claims, status_only=True)
    if pa is None:
        return _page(request, status=410)
    authenticated = _has_proof(request, pa, user)
    response = _form(request, pa, user)
    if authenticated:
        current, current_user = _resolve(claims, status_only=True)
        if current is None or not _has_proof(request, current, current_user):
            return _page(request, status=410)
    return response


@sensitive_post_parameters()
@csrf_exempt
def verification_page(request, token):
    """GET + POST on one resource. Inner csrf_protect is mandatory.

    Defer global middleware CSRF handling to _protected so even CSRF rejections
    get this outer security-header envelope. This is NOT a CSRF exemption: the
    inner standard Django middleware checks tokens/cookies and secure origins.
    """
    request.verification_nonce = secrets.token_urlsafe(24)
    try:
        if request.method not in ("GET", "POST"):
            response = _page(request, status=405)
            response["Allow"] = "GET, POST"
        elif not request.is_secure() or request.build_absolute_uri("/").rstrip("/") != _public_origin():
            response = _page(request, status=403)
        elif request.method == "POST" and (
            request.headers.get("Origin") != _public_origin()
            or request.headers.get("Sec-Fetch-Site") == "cross-site"
        ):
            response = _page(request, status=403)
        elif request.method == "POST" and int(request.META.get("CONTENT_LENGTH") or 0) > MAX_REQUEST_BYTES:
            response = _page(request, "error", status=413,
                             message="Choose a JPEG or PNG proof-of-address photo under 2 MB.")
        elif request.method == "POST" and request.content_type not in (
            "application/x-www-form-urlencoded", "multipart/form-data"
        ):
            response = _page(request, "error", status=415, message="Use the verification form to continue.")
        else:
            response = _protected(request, token)
    except (RequestDataTooBig, SuspiciousOperation, ValueError):
        response = _page(request, "error", status=400, message="We could not read this form. Please try again.")
    response["Cache-Control"] = "no-store, private, max-age=0"
    response["Pragma"] = "no-cache"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "DENY"
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    response["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response["Content-Security-Policy"] = (
        "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; "
        f"style-src 'nonce-{request.verification_nonce}'; "
        f"script-src 'nonce-{request.verification_nonce}'; connect-src 'self'; "
        "font-src 'self'; object-src 'none'"
    )
    return response


# --------------------------------------------------------------------------- #
# Tier 2 face link: WhatsApp -> Zitch camera page -> bank. No PIN, no vendor.
# --------------------------------------------------------------------------- #
#: Link-preview fetchers open the URL before the customer taps it. A preview
#: gets the closed page and never reaches the camera or the bank.
_PREVIEW_AGENTS = ("facebookexternalhit", "facebookcatalog", "whatsapp/", "meta-externalagent",
                   "twitterbot", "slackbot", "telegrambot", "discordbot", "bot", "crawler", "spider")
FACE_PROCESSING, FACE_PENDING, FACE_FAILED = "web_face_processing", "web_face_pending", "web_face_failed"
#: A JPEG selfie from the page is ~100-300 KB; base64 adds a third.
MAX_FACE_REQUEST_BYTES = 3_000_000


def _is_preview_fetch(request) -> bool:
    agent = (request.headers.get("User-Agent") or "").lower()
    return not agent or any(marker in agent for marker in _PREVIEW_AGENTS)


def _android_in_app(request) -> bool:
    """WhatsApp's in-app browser on Android is a WebView ("; wv)"), where the
    camera often never opens."""
    agent = request.headers.get("User-Agent") or ""
    return "Android" in agent and "; wv)" in agent


def _chrome_handoff(request, url: str):
    """Reopen this page in Chrome, where the camera works. If the WebView cannot
    follow an intent link, stay here (``?stay=1``) and use the photo picker."""
    from django.http import HttpResponse
    from django.utils.html import escape

    parts = urlsplit(url)
    intent = (f"intent://{parts.netloc}{parts.path}"
              "#Intent;scheme=https;package=com.android.chrome;end")
    fallback = url + "?stay=1"
    nonce = request.verification_nonce

    def script_string(value):
        # json.dumps alone leaves "</script>" and "<!--" able to end or bend
        # the script block the value is written into.
        return (json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e")
                .replace("&", "\\u0026"))

    body = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Opening camera</title><style nonce='{nonce}'>body{{font-family:sans-serif;"
        "padding:32px;color:#14532d}a{color:#166534}</style></head><body>"
        "<p>Opening the camera…</p>"
        f"<p><a href='{escape(fallback)}'>Tap here if it does not open</a></p>"
        f"<script nonce='{nonce}'>"
        f"location.href={script_string(intent)};"
        f"setTimeout(function(){{location.replace({script_string(fallback)});}},1500);"
        "</script></body></html>")
    return HttpResponse(body)


def _face_resolve(claims, *, lock=False):
    """Like _resolve, but also reads a face check already submitted from this link."""
    if claims is None:
        return None, None
    actions = PendingAction.objects.select_for_update() if lock else PendingAction.objects
    pa = actions.filter(pk=claims["p"], action_type=ACTION_TYPE).first()
    if pa is None or pa.state not in (FACE_PROCESSING, FACE_PENDING, FACE_FAILED, COMPLETE):
        return _resolve(claims, lock=lock)
    if (not isinstance(pa.payload, dict) or pa.payload.get("tier") != 2
            or not hmac.compare_digest(claims["b"], _binding(pa))):
        return None, None
    user = get_user_model().objects.filter(pk=pa.user_id, is_active=True).first()
    return (pa, user) if user else (None, None)


def _face_get(request, token):
    from wallet import selfie
    from wallet.views import tier2_face_available

    pa, user = _face_resolve(_decode(token))
    if pa is None or pa.payload.get("tier") != 2:
        return _page(request, status=410)
    if (user.face_verified and user.tier >= 2) or pa.state == COMPLETE:
        return _face_state(_page(request, "face_complete"), "complete")
    if pa.state in (FACE_PROCESSING, FACE_PENDING):
        return _face_state(_page(request, "face_pending", status=202), "pending")
    if pa.state == FACE_FAILED or pa.expired:
        return _page(request, status=410)
    if not tier2_face_available() or not selfie.face_checks_available():
        return _page(request, "unavailable", status=503, message=FACE_UNAVAILABLE)
    if _is_preview_fetch(request):
        return _page(request, "closed", status=200)
    if _android_in_app(request) and request.GET.get("stay") != "1":
        return _chrome_handoff(request, _public_origin() + request.path)
    return _face_state(render(request, "whatsapp/face_camera.html", {
        **liveness_context(request.verification_nonce),
        "picker_only": request.GET.get("stay") == "1",
        "return_to": _chat_link(),
    }), "open")


def _face_state(response, state):
    """Where this link stands: ``open`` (no face check claimed yet), ``pending``
    or ``complete``. The camera page reads it when the answer to its own POST
    was lost (no network, a gateway error), so it never tells the customer the
    check was sent when it was not, and never sends a second one."""
    response["X-Face-State"] = state
    return response


def _chat_link() -> str:
    """Where "Return to WhatsApp" goes: Zitch's own chat. A bare https://wa.me/
    has no chat to open and WhatsApp shows "Couldn't open this chat link"; with
    no business number configured, whatsapp:// still brings WhatsApp forward."""
    raw = (getattr(settings, "WHATSAPP", {}) or {}).get("BUSINESS_NUMBER") or ""
    digits = re.sub(r"\D", "", str(raw))
    return f"https://wa.me/{digits}" if len(digits) >= 10 else "whatsapp://send"


def _json(http_status, **body):
    from django.http import JsonResponse

    return JsonResponse(body, status=http_status)


def _face_link_closed(pa, user):
    """The answer for a link that can no longer take a photo, or None."""
    if pa is None or pa.payload.get("tier") != 2 or pa.state == FACE_FAILED:
        return _json(410, status="closed", message="This link has closed. Reply 8 in WhatsApp for a new one.")
    if pa.state in (FACE_PROCESSING, FACE_PENDING):
        return _json(202, status="pending", message=FACE_PENDING_TEXT)
    if user.face_verified and user.tier < 2:
        # The bank already confirmed the check sent at sign-up; the customer
        # asking here is the same as tapping Verify Tier 2. No second photo.
        from accounts.views import apply_confirmed_tier

        apply_confirmed_tier(user, 2)
    if pa.state == COMPLETE or (user.face_verified and user.tier >= 2):
        return _json(200, status="verified", message="Tier 2 is already complete.")
    return None


@sensitive_variables("image", "turns", "bvn", "nin")
def _face_post(request, token):
    """Check the live face here (the straight photo and the head-turn frames),
    then send BVN, NIN and the photo to the bank once (Wema Tier 2). A photo
    the bank could not use, or a turn that did not happen, is refused before
    the link is claimed, so the customer simply tries again. Retry after a
    bank answer only on an explicit refusal. BVN/NIN are never stored or
    logged raw."""
    from wallet import face_check
    from wallet.views import upgrade_wema_identity

    if (request.content_type not in ("application/x-www-form-urlencoded", "multipart/form-data")
            or set(request.POST) - {"image", "turns", "bvn", "nin", "csrfmiddlewaretoken"}
            or request.FILES or any(len(request.POST.getlist(k)) != 1 for k in request.POST)):
        return _json(400, status="retry", field="face", message="Take the photo using this page.")
    # Base64 never contains a comma: "image" is 1-3 straight photos (the
    # server keeps the clearest) and "turns" the head-turn frames.
    image = [frame for frame in request.POST.get("image", "").split(",") if frame]
    turns = [frame for frame in request.POST.get("turns", "").split(",") if frame]
    bvn, nin = request.POST.get("bvn", "").strip(), request.POST.get("nin", "").strip()
    if not (re.fullmatch(r"[0-9]{11}", bvn) and re.fullmatch(r"[0-9]{11}", nin)):
        return _json(400, status="retry", field="ids", message="Enter your 11-digit BVN and NIN.")
    if not turns:
        # A page loaded before the head-turn step existed.
        return _json(400, status="retry", field="face", code="liveness_missing",
                     message=FACE_REFRESH_TEXT)
    if len(image) > face_check.MAX_FRONTAL_FRAMES or len(turns) > face_check.MAX_TURN_FRAMES:
        return _json(400, status="retry", field="face", message="Take the photo using this page.")
    pa, user = _face_resolve(_decode(token))
    closed = _face_link_closed(pa, user)
    if closed:
        return closed
    checked = face_check.check_live_face(image, turns)
    face_check.log_outcome("whatsapp", user, checked)
    if checked.code == "face_check_unavailable":
        return _json(503, status="retry", field="face", code=checked.code, message=checked.message)
    if not checked.ok:
        return _json(422, status="retry", field="face", code=checked.code, message=checked.message)
    with transaction.atomic():
        pa, user = _face_resolve(_decode(token), lock=True)
        closed = _face_link_closed(pa, user)
        if closed:
            return closed
        # Claim before the bank call: a timeout or a double tap must not send
        # the photo twice.
        if not PendingAction.objects.filter(pk=pa.pk, state__in=(PIN, READY)).update(state=FACE_PROCESSING):
            return _json(409, status="pending", message=FACE_PENDING_TEXT)
    try:
        response = upgrade_wema_identity(user, {"bvn": bvn, "nin": nin}, checked=checked.frontal)
        body = json.loads(response.content)
    except Exception:  # Never log the image, identities or provider payloads.
        PendingAction.objects.filter(pk=pa.pk, state=FACE_PROCESSING).update(state=FACE_PENDING)
        _ack_face_pending(pa)
        return _json(202, status="pending", message=FACE_PENDING_TEXT)
    if response.status_code == 200 and body.get("success") is True:
        _finish_face(pa, "verified")
        return _json(200, status="verified", message="Tier 2 verification complete.")
    if response.status_code == 202:
        PendingAction.objects.filter(pk=pa.pk, state=FACE_PROCESSING).update(state=FACE_PENDING)
        _ack_face_pending(pa)
        return _json(202, status="pending", message=FACE_PENDING_TEXT)
    # An explicit refusal: allow another try from the same link. Only our own
    # validation messages are shown; bank text may carry account details. A
    # BVN/NIN problem keeps the checked photo; anything else needs a new one.
    PendingAction.objects.filter(pk=pa.pk, state=FACE_PROCESSING).update(state=pa.state)
    # bank_unavailable is our own text too: nothing reached the bank, so the
    # customer is told to try again rather than that the photo failed.
    own = response.status_code in (400, 409, 429) or body.get("code") == "bank_unavailable"
    if not own and _bank_ids_mismatch(body.get("message")):
        # The selfie passed; the bank says the NIN and BVN do not belong to the
        # same person. A new photo cannot fix that, so ask for the numbers.
        return _json(422, status="retry", field="ids", code="ids_mismatch",
                     message=FACE_IDS_MISMATCH_TEXT)
    message = (body.get("message") if own else "") or FACE_RETRY_TEXT
    field = "ids" if own and re.search(r"\b(BVN|NIN)\b", message) else "face"
    return _json(response.status_code if own else 422, status="retry", field=field, message=message)


FACE_IDS_MISMATCH_TEXT = ("Your bank says this NIN does not match your BVN. Your photo is fine. "
                          "Check both numbers and enter the NIN registered to the same name "
                          "and date of birth as your BVN.")


def _bank_ids_mismatch(text):
    """True when the bank refused because the NIN and BVN records differ."""
    text = str(text or "").lower()
    return "mismatch" in text and "nin" in text and "bvn" in text


def _ack_face_pending(pa):
    """Tell the chat, once, that the face check reached the bank and the result
    will follow. Without it the customer returns to WhatsApp to silence until
    the bank finishes. Never raises: the bank already has the photo."""
    from .router import reply

    try:
        with transaction.atomic():
            current = PendingAction.objects.select_for_update().filter(pk=pa.pk).first()
            if (current is None or "face_ack" in (current.payload or {})
                    or "face_notified" in (current.payload or {})):
                return False
            current.payload["face_ack"] = True
            current.save(update_fields=["payload"])
        reply(pa.msisdn, FACE_RECEIVED_TEXT)
        return True
    except Exception:  # noqa: BLE001 - the result message still follows
        log.warning("wa_face_ack_failed")
        return False


def _finish_face(pa, outcome):
    """Record the outcome on the link and tell the customer in WhatsApp, once.
    A confirmed Tier 2 also sends the sign-up address for Tier 3, quietly."""
    from .router import reply

    with transaction.atomic():
        current = PendingAction.objects.select_for_update().filter(pk=pa.pk).first()
        if current is None or "face_notified" in (current.payload or {}):
            return False
        current.payload["face_notified"] = outcome
        current.state = COMPLETE if outcome == "verified" else FACE_FAILED
        current.save(update_fields=["payload", "state"])
    reply(pa.msisdn, FACE_DONE_TEXT if outcome == "verified" else FACE_FAILED_TEXT)
    if outcome == "verified":
        send_address_with_tier2(pa.user, pa.msisdn)
    return True


def send_address_with_tier2(user, msisdn) -> str:
    """Tier 2 is done on WhatsApp: send the address saved at sign-up as the
    Tier 3 request (17 Nov 2026). Nothing is said to the customer about it -
    not that it was sent, nor when the bank verifies it. Only a refusal is
    reported, so they can correct it. Tier 3 applies when they tap it.
    Never raises: Tier 2 is already complete."""
    from accounts.views import saved_address_parts, send_tier3_address

    try:
        user.refresh_from_db()
        parts = saved_address_parts(user.address)
        if not parts or user.address_verified:
            return "skipped"
        house, street, lga, state = parts
        _sent, state3, _address = send_tier3_address(user, house, street, state, lga)
        if state3 == "not_confirmed":
            notify_tier3_refused(user, msisdn)
        return state3
    except Exception:  # noqa: BLE001 - never undo or misreport Tier 2
        log.warning("wa_tier3_with_tier2_failed user=%s", getattr(user, "pk", None))
        return "error"


TIER3_REFUSED_TEXT = ("⚠️ *Your address could not be verified.*\n\n"
                      "Tap *Enter address* to enter it again.")
#: When the address page cannot be opened right now.
ADDRESS_PAGE_DOWN_TEXT = "Please try again later: reply *8*, then tap *Upgrade to Tier 3*."


def send_address_page(user, msisdn, body: str) -> bool:
    """Send `body` with an "Enter address" button that opens the Tier 3 page,
    where a refused address is entered again (17 Nov 2026). Never raises."""
    sent = send_address_page_result(user, msisdn, body)
    return bool(sent.get("success")) and sent.get("address_page") is not False


def send_address_page_result(user, msisdn, body: str) -> dict:
    """`send_address_page`, returning Meta's answer for the message that went
    out (the button, or the plain fallback text), so the notification outbox
    can tell a refused send from a delivered one."""
    from wallet.address_verification import tier3_address_capability

    from .providers import send_cta_url
    from .router import reply

    capability = tier3_address_capability()
    if capability.get("tier3_address_available") is False:
        # The page answers 503 while address verification is unavailable, so
        # a button would only lead the customer through a PIN to a dead end.
        sent = reply(msisdn, body.split("\n\n")[0] + "\n\n"
                     + capability["tier3_address_unavailable_reason"])
        return {**sent, "address_page": False} if isinstance(sent, dict) else {"success": False}
    try:
        url = start_verification(user, msisdn, 3)
    except Exception:  # noqa: BLE001 - account not eligible or origin misconfigured
        log.warning("wa_tier3_address_page_unavailable user=%s", getattr(user, "pk", None))
        sent = reply(msisdn, body.split("\n\n")[0] + "\n\n" + ADDRESS_PAGE_DOWN_TEXT)
        return {**sent, "address_page": False} if isinstance(sent, dict) else {"success": False}
    sent = send_cta_url(msisdn, body, url, cta="Enter address",
                        footer="The link expires in 15 minutes")
    return sent if isinstance(sent, dict) else {"success": False}


def send_face_page_result(user, msisdn, body: str) -> dict:
    """Send `body` with an "Enter NIN" button that opens a fresh Tier 2 page
    (BVN, NIN and the face check), returning Meta's answer. Never raises."""
    from wallet.views import tier2_face_available

    from .providers import send_cta_url
    from .router import reply

    url = ""
    try:
        if tier2_face_available():
            url = face_link(user, msisdn)
    except Exception:  # noqa: BLE001 - account not eligible or origin misconfigured
        log.warning("wa_tier2_face_page_unavailable user=%s", getattr(user, "pk", None))
    if url:
        sent = send_cta_url(msisdn, body, url, cta="Enter NIN",
                            footer="The link expires in 15 minutes")
    else:
        sent = reply(msisdn, body.split("\n\n")[0] + "\n\nYour account still works as normal. "
                     "To try again later, reply *8*, then tap *Upgrade to Tier 2*.")
    return sent if isinstance(sent, dict) else {"success": False}


TIER2_TRY_AGAIN_TEXT = ("❌ *Tier 2 verification failed.*\n\n"
                        "Please try again. Tap *Verify face*, enter your BVN and NIN, then take "
                        "the face check.")
#: The same for the template, which cannot carry the 15-minute link.
TIER2_TRY_AGAIN_LINE = ("Tier 2 verification failed. Please try again: reply 8 in this chat, "
                        "then tap Upgrade to Tier 2.")


def ask_to_retry_tier2(user) -> tuple[bool, str]:
    """Staff ask a customer to take the Tier 2 check again: a message with a
    fresh link. Returns (sent, what to tell the member of staff)."""
    from django.core.cache import cache

    from wallet.alerts import send_alert_template, whatsapp_window_open
    from wallet.views import ask_tier2_again, refresh_tier2_face, tier2_face_available

    from .how_to_video import asked_to_stop
    from .providers import send_cta_url

    link = WhatsAppLink.objects.filter(user=user, status=WhatsAppLink.ACTIVE).first()
    if link is None:
        return False, "This user has no linked WhatsApp number"
    msisdn = link.wa_msisdn
    if asked_to_stop([msisdn]):
        return False, "This customer asked us to stop sending messages"
    if not _verification_allowed(user, 2):
        return False, "This customer needs a verified BVN or NIN and an account number first"
    if not tier2_face_available():
        return False, "The Tier 2 face check is unavailable right now"
    # The bank may have confirmed the earlier check since: only reads.
    refresh_tier2_face(user)
    ask_tier2_again(user)
    user.refresh_from_db()
    if user.face_verified:
        return False, "The bank has already confirmed this customer's Tier 2"
    now = timezone.now()
    open_checks = PendingAction.objects.filter(
        user=user, action_type=ACTION_TYPE, payload__tier=2, expires_at__gt=now)
    if open_checks.filter(state=FACE_PROCESSING).exists():
        return False, "This customer's face check is being sent to the bank now"
    # A new link closes the one before it, perhaps while the customer is on it.
    if (open_checks.filter(state__in=(PIN, READY)).exists()
            or not cache.add(f"wa_tier2_try_again:{user.pk}", 1, 60)):
        return False, "This customer already has an open link. Try again in 15 minutes"
    if not whatsapp_window_open(msisdn):
        sent = send_alert_template(msisdn, TIER2_TRY_AGAIN_LINE, "Tier 2", log_ref=f"tier2:{user.pk}")
        done = "Message sent without the link: they last wrote over a day ago. It asks them to reply 8"
    else:
        try:
            url = face_link(user, msisdn)
        except (ValueError, ImproperlyConfigured):
            log.warning("wa_tier2_try_again_no_link user=%s", user.pk)
            return False, "The link could not be made for this customer"
        sent = send_cta_url(msisdn, TIER2_TRY_AGAIN_TEXT, url, cta="Verify face",
                            footer="The link expires in 15 minutes", allow_text_fallback=False)
        done = "Message and link sent. The link works for 15 minutes"
    if not (isinstance(sent, dict) and sent.get("success") is True):
        # Nobody has the link: it must not stop the next try.
        open_checks.filter(state__in=(PIN, READY)).update(state="web_retired", expires_at=now)
        cache.delete(f"wa_tier2_try_again:{user.pk}")
        log.warning("wa_tier2_try_again_not_sent user=%s", user.pk)
        return False, "WhatsApp did not accept the message. Please try again"
    log.info("wa_tier2_try_again_sent user=%s", user.pk)
    return True, done


def notify_tier3_refused(user, msisdn: str = "") -> bool:
    """Tell the customer in WhatsApp that the bank refused their address. The
    only Tier 3 message sent unasked. Never raises."""
    from .models import WhatsAppLink

    try:
        if not msisdn:
            link = WhatsAppLink.objects.filter(user=user, status=WhatsAppLink.ACTIVE).first()
            msisdn = link.wa_msisdn if link else ""
        if not msisdn:
            return False
        return send_address_page(user, msisdn, TIER3_REFUSED_TEXT)
    except Exception:  # noqa: BLE001
        log.warning("wa_tier3_refused_notice_failed user=%s", getattr(user, "pk", None))
        return False


@csrf_protect
@ensure_csrf_cookie
@ratelimit("wa_verification_face", limit=30, window=300)
def _face_protected(request, token):
    if request.method == "POST":
        return _face_post(request, token)
    return _face_get(request, token)


@sensitive_post_parameters()
@csrf_exempt
def face_page(request, token):
    """The Tier 2 link WhatsApp sends: a Zitch camera page, then the bank.

    No PIN here, by design. The link is a 15-minute signed capability bound to
    the linked WhatsApp number, the account's current login/PIN stamp and this
    action, and Tier 2 only completes when the bank matches the live photo to
    the BVN/NIN record behind this account and its read-back shows Tier 2.
    Someone holding a forwarded link cannot pass that with their own face.
    This is NOT a CSRF exemption: the inner csrf_protect checks every POST.
    """
    request.verification_nonce = secrets.token_urlsafe(24)
    if request.method not in ("GET", "POST"):
        response = _page(request, status=405)
        response["Allow"] = "GET, POST"
    elif not request.is_secure() or request.build_absolute_uri("/").rstrip("/") != _public_origin():
        response = _page(request, status=403)
    elif request.method == "POST" and (
        request.headers.get("Origin") != _public_origin()
        or request.headers.get("Sec-Fetch-Site") == "cross-site"
    ):
        response = _json(403, status="retry", message="Open this link from WhatsApp.")
    elif request.method == "POST" and int(request.META.get("CONTENT_LENGTH") or 0) > MAX_FACE_REQUEST_BYTES:
        response = _json(413, status="retry", message="That photo is too large. Please take it again.")
    else:
        try:
            response = _face_protected(request, token)
        except (RequestDataTooBig, SuspiciousOperation, ValueError):
            response = _json(400, status="retry", message="We could not read that photo. Please take it again.")
    # Same nonce-only CSP as before, plus 'wasm-unsafe-eval' for the on-device
    # liveness model (self-hosted; see whatsapp/liveness.py).
    return secure_camera_headers(response, request.verification_nonce)


FACE_SWEEP_LIMIT = 20
#: How long a check from the face page stays with notify_face_results: two of the
#: bank's days, so one is not dropped when the worker was down.
FACE_SWEEP_WINDOW = timedelta(hours=48)
#: How long the bank is asked about a Tier 2 check it has not answered.
TIER2_FOLLOW_UP = timedelta(days=7)
FACE_UNAVAILABLE = ("Tier 2 face verification is temporarily unavailable. Your verified "
                    "identity is saved. Please try again later.")
FACE_PENDING_TEXT = ("Your bank is checking your photo. We'll message you in WhatsApp "
                     "with the result - you can close this page.")
FACE_RETRY_TEXT = ("Your bank could not confirm your face. Take the photo again in good "
                   "light, facing the camera, with nothing covering your face.")
FACE_REFRESH_TEXT = ("This page has been updated. Refresh it, then take the face check again. "
                     "Your link still works.")
FACE_RECEIVED_TEXT = ("📸 *Face check received.*\n\n"
                      "Your bank is now verifying your Tier 2 upgrade. We'll message you "
                      "here with the result. This can take up to 24 hours.")
FACE_DONE_TEXT = ("✅ *Tier 2 verification complete.*\n\n"
                  "Your face check passed and your account limits have been upgraded.")
FACE_FAILED_TEXT = ("❌ *Your face check wasn't confirmed.*\n\n"
                    "Nothing changed on your account. Reply *8* to try again in good light.")


def notify_face_results(limit: int = FACE_SWEEP_LIMIT) -> int:
    """Finish face checks the bank was still processing, and tell the customer.

    Only reads back the bank's tier (refresh_tier2_face); the photo is never
    sent again. A check the bank has not answered in a day is not a failure: it
    goes to check_sent_tier2. Returns how many customers were notified."""
    from accounts.views import TIER2_REVIEW_PATIENCE
    from wallet.views import _set_tier2_review, refresh_tier2_face, tier2_face_pending

    now = timezone.now()
    actions = (PendingAction.objects
               .filter(action_type=ACTION_TYPE, created__gte=now - FACE_SWEEP_WINDOW, state=FACE_PENDING)
               .exclude(payload__has_key="face_notified")
               .select_related("user")
               .order_by("created")[:limit])
    notified = 0
    for pa in actions:
        user = pa.user
        tracked = tier2_face_pending(user)
        refresh_tier2_face(user)
        user.refresh_from_db()          # the app may have read the bank meanwhile
        if user.face_verified:
            notified += _finish_face(pa, "verified")
            continue
        refused = (user.tier2_review == "rejected" and user.tier2_review_at
                   and user.tier2_review_at >= pa.created)
        if not refused and now - pa.created >= TIER2_REVIEW_PATIENCE:
            _hand_over_unanswered(pa)
        elif tier2_face_pending(user) or (user.tier2_review == "pending" and not tracked):
            continue                    # with the bank, also when the marker was lost
        else:
            # The bank refused it, or holds the account in another name.
            if user.tier2_review == "pending":
                _set_tier2_review(user, "rejected")
            notified += _finish_face(pa, "refused")
    return notified


def _hand_over_unanswered(pa) -> None:
    """A day passed and the bank said nothing. check_sent_tier2 says so once and
    goes on asking the bank."""
    with transaction.atomic():
        current = PendingAction.objects.select_for_update().filter(pk=pa.pk).first()
        if current is None or "face_notified" in (current.payload or {}):
            return
        current.payload["face_notified"] = "no_answer"
        current.save(update_fields=["payload"])
        # Sent before every request the bank took was marked (28 Dec 2026).
        get_user_model().objects.filter(pk=pa.user_id, face_verified=False).exclude(
            tier2_review="pending").update(tier2_review="pending", tier2_review_at=pa.created)


def tier2_ongoing(user) -> bool:
    """The bank has this customer's Tier 2 check and has not answered. For the
    chat only: the app offers the check again after 24 hours
    (accounts.views.tier2_claim_state)."""
    from wallet.views import tier2_face_pending

    if user.face_verified or user.tier >= 2 or user.tier2_review == "rejected":
        return False
    if user.tier2_review == "pending" and user.tier2_review_at:
        return timezone.now() - user.tier2_review_at < TIER2_FOLLOW_UP
    return tier2_face_pending(user)


def _tier2_candidates(groups, limit):
    """Resume each queue after the last customer examined, even on a cache hit."""
    from django.core.cache import cache
    from django.db.models import Case, IntegerField, When

    if limit <= 0:
        return
    turn = "wa:t2:turn:v1"
    start = cache.get(turn, 0) % len(groups)
    cache.set(turn, (start + 1) % len(groups), 3600)
    for name, group in groups[start:] + groups[:start]:
        key = f"wa:t2:cursor:v1:{name}"
        cursor = cache.get(key)
        # Stable order even if a customer leaves the queue. Wrap in one query.
        if cursor is not None:
            group = group.order_by(Case(When(pk__lt=cursor, then=0), default=1,
                                        output_field=IntegerField()), "-pk")
        else:
            group = group.order_by("-pk")
        for user in group[:limit]:
            cache.set(key, user.pk, 3600)
            yield user


def check_sent_tier2(limit: int = FACE_SWEEP_LIMIT) -> None:
    """Follow up NIN and face checks sent at sign-up or in the app, and ones from
    the face page the bank did not answer in a day.

    Nobody asked the bank about these again unless the customer did, so its
    answer was missed once the read-back window closed (26 Dec 2026). A yes is
    recorded and Tier 2 applies at once, without a message. No answer after
    a day is told once, and the bank is still asked every hour for the rest of
    the week. Until then a check from the face page is notify_face_results'."""
    from accounts.views import TIER2_REVIEW_PATIENCE
    from wallet.models import CustomerNotice
    from wallet.notices import TIER2_NO_ANSWER
    from wallet.views import tier2_face_pending

    now = timezone.now()
    face = PendingAction.objects.filter(action_type=ACTION_TYPE, payload__tier=2)
    users = (get_user_model().objects
             .filter(is_active=True, tier2_review="pending", face_verified=False,
                     tier2_review_at__gte=now - TIER2_FOLLOW_UP)
             .exclude(pk__in=_with_the_face_page(face).values("user_id"))
             # Before 28 Dec 2026 a check with no answer could be told as "failed".
             # Those customers get no second message about it. (The link is made up
             # to 15 minutes before the photo is sent.)
             .exclude(pk__in=face.filter(state=FACE_FAILED, payload__face_notified="failed",
                                         created__gte=now - TIER2_FOLLOW_UP - timedelta(hours=1))
                      .values("user_id"))
             .order_by("-pk"))
    # Each kind has its own places, so one with nothing owed yet, or already told,
    # never keeps a customer who is owed the message waiting.
    told = CustomerNotice.objects.filter(
        kind=CustomerNotice.TIER2_REFUSED, subject=TIER2_NO_ANSWER).values("user_id")
    day_old = now - TIER2_REVIEW_PATIENCE
    groups = [
        ("due", users.filter(tier2_review_at__lt=day_old).exclude(pk__in=told)),
        ("recent", users.filter(tier2_review_at__gte=day_old)),
        ("told", users.filter(tier2_review_at__lt=day_old, pk__in=told)),
    ]
    asked = 0
    for user in _tier2_candidates(groups, limit):
        try:
            asked += _check_sent_tier2(user, expired=now - user.tier2_review_at > TIER2_REVIEW_PATIENCE,
                                       tracked=tier2_face_pending(user))
        except Exception:  # noqa: BLE001 - one customer must not stop the rest
            asked += 1
            log.warning("wa_sent_tier2_check_failed user=%s", user.pk, exc_info=True)
        if asked >= limit:
            break


def _check_sent_tier2(user, *, expired: bool, tracked: bool) -> bool:
    """True when the bank was asked."""
    from django.core.cache import cache

    from wallet import views as wallet_views
    from wallet.address_verification import bank_tier_number
    from wallet.models import Wallet
    from wallet.notices import queue_tier2_no_answer

    if tracked and not expired:
        confirmed = wallet_views.refresh_tier2_face(user)
    elif expired:
        # One last look before saying it was not confirmed; hourly at most, when
        # the bank cannot be asked.
        if not cache.add(f"wa_sent_tier2_last_look:{user.pk}", 1, 3600):
            return False
        account = (Wallet.objects.filter(user=user).values_list("account_number", flat=True).first() or "")
        if not account:
            return False
        status = wallet_views.wema_provider.get_kyc_status(account)
        if not status.get("success") or status.get("mock"):
            return True                 # no answer from the bank: next sweep
        if bank_tier_number(status.get("tier")) not in (2, 3):
            log.info("wa_sent_tier2_no_answer user=%s", user.pk)
            queue_tier2_no_answer(user)
            return True
        wallet_views.confirm_wema_tier2(user, account_number=account)
        user.refresh_from_db()
        confirmed = user.face_verified
    else:
        return False
    if confirmed:
        tier2_confirmed_late(user)
    return True


def _with_the_face_page(actions):
    """The face checks notify_face_results still has to report."""
    return actions.filter(
        state=FACE_PENDING, created__gte=timezone.now() - FACE_SWEEP_WINDOW,
    ).exclude(payload__has_key="face_notified")


def face_result_awaited(user) -> bool:
    """The customer sent this check from the face page, which reports it itself."""
    return _with_the_face_page(PendingAction.objects.filter(
        user=user, action_type=ACTION_TYPE, payload__tier=2)).exists()


def tier2_confirmed_late(user) -> None:
    """The bank said yes after sign-up had moved on. Same steps as the sweep."""
    log.info("wa_sent_tier2_confirmed user=%s", user.pk)
    _send_saved_address(user)


def _send_saved_address(user) -> None:
    """Tier 2 is confirmed: the bank can now take the address kept at sign-up."""
    from accounts.views import saved_address_parts, send_tier3_address
    from wallet.notices import queue_tier3_refused

    user.refresh_from_db()
    parts = saved_address_parts(user.address)
    if not parts or user.address_verified or user.address_verification_pending:
        return
    house, street, lga, state = parts
    _sent, state3, _address = send_tier3_address(user, house, street, state, lga)
    if state3 == "not_confirmed":
        user.refresh_from_db()
        queue_tier3_refused(user, user.tier3_review_at)


def face_link(user, msisdn) -> str:
    """The Tier 2 link WhatsApp sends: one tap to the Zitch camera page."""
    url = start_verification(user, msisdn, 2)
    token = url.rstrip("/").rsplit("/", 1)[-1]
    return _public_origin() + reverse("whatsapp_face", kwargs={"token": token})
