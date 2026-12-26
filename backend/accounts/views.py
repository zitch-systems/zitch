import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.db import IntegrityError, transaction as db_transaction
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse
from django.utils import timezone

from common.phones import normalize_nigerian_mobile
from common.photos import PhotosBusy, PhotoTooLarge, open_photo
from common.http import (api, fail, mask_pii, ok, require_user, resolve_token, text_field,
                         verify_transaction_pin)
from common.ratelimit import (
    clear_login_failures,
    client_ip,
    count_in_window,
    login_locked,
    note_login_failure,
    note_operator_login_failure,
    operator_login_locked,
    ratelimit,
)

log = logging.getLogger("zitch.security")
from utility import wema
from utility.liveness import (TIER2_LIVENESS_UNAVAILABLE, tier2_face_available,
                              verify_tier2_liveness)
from utility.providers import (
    email_live, kyc_verify_address, kyc_verify_id_document,
    kyc_provider, kyc_verify_nin_document, mock_disabled_in_prod, send_email, send_sms,
    sms_live,
    verify_bvn, verify_nin,
)
from wallet.models import Wallet, WemaFaceSession, WemaProvisioningAttempt
from wallet.services import (attach_existing_bank_account, get_or_create_wallet,
                             wema_account_reference)

from . import signup_alert
from .models import (
    same_device,
    email_in_use,
    user_by_unique_email,
    IdentityProof, LoginChallenge, OTP, AccessToken, PushDevice, RefreshToken, User, hash_identifier,
    password_rejection, record_identity_proof, rehydrate_verified_identity_flags,
)

# The shared design system in common.emails is the only place email HTML lives.
# This alias keeps the name that accounts, whatsapp and admin already import.
from common.emails import branded_message as _branded_email  # noqa: E402


def _session_device_id(request) -> str:
    """Per-install identifier to bind a newly issued customer session."""
    return (request.headers.get("X-Zitch-Device") or "").strip()[:64]


def spend_account_namespace(user) -> str:
    """Stable, pseudonymous account identity for device-local spend attempts.

    A device can be shared by multiple Zitch customers. The mobile app needs a
    stable account namespace so an unresolved idempotency key from one customer
    is never replayed by another. This random value is persisted on the user: it
    survives access-token, signing-secret and region rotation and contains no PII.
    """
    namespace = getattr(user, "spend_namespace", None)
    if namespace:
        return str(namespace)
    if not getattr(user, "pk", None):
        raise ValueError("A persisted user is required for a spend namespace")

    # During an expand/contract deployment the previous release can create a
    # user without this newly-added field. Claim the NULL with one conditional
    # UPDATE: concurrent requests either write the candidate or observe the UUID
    # written by the winner; neither can overwrite the other. A savepoint keeps
    # the vanishingly unlikely UUID collision from poisoning an outer atomic
    # request so a fresh candidate can be tried safely.
    for _attempt in range(3):
        candidate = uuid.uuid4()
        try:
            with db_transaction.atomic():
                claimed = User.objects.filter(
                    pk=user.pk, spend_namespace__isnull=True,
                ).update(spend_namespace=candidate)
        except IntegrityError:
            continue
        if claimed:
            user.spend_namespace = candidate
            return str(candidate)

        namespace = (User.objects.filter(pk=user.pk)
                     .values_list("spend_namespace", flat=True).first())
        if namespace:
            user.spend_namespace = namespace
            return str(namespace)
        raise User.DoesNotExist("User disappeared while assigning spend namespace")

    raise RuntimeError("Unable to allocate a unique spend namespace")


def _session_payload(user, request) -> dict:
    """The fields every authenticating endpoint returns, so a session is issued
    the same way whether it came from a sign-in, a signup OTP or a password reset.

    `access_token` stays short-lived (TOKEN_TTL_HOURS) and `refresh_token` carries
    the session past it. `expires_in` is advertised so a client CAN renew ahead of
    the expiry; the app today does not, it refreshes on the 401 and retries the
    request transparently, which the customer never sees. The field is here so
    pre-emptive renewal doesn't need a second API change to become possible.
    """
    device_id = _session_device_id(request)
    refresh = RefreshToken.issue(user, device_id=device_id)
    access = AccessToken.issue(user, device_id=device_id, session_started_at=refresh.family_started)
    return {"access_token": access.key,
            "refresh_token": refresh.key,
            "account_namespace": spend_account_namespace(user),
            "expires_in": int(settings.TOKEN_TTL_HOURS) * 3600}


def _signup_sms_budget_ok() -> bool:
    """A platform-wide hourly cap on signup codes to new numbers.

    The per-number daily cap stops abuse of one number, not a run across thousands
    of numbers an attacker controls (SMS pumping), which Zitch pays for.
    SIGNUP_SMS_HOURLY_LIMIT (default 300; 0 disables) bounds that bill.
    """
    limit = int(getattr(settings, "SIGNUP_SMS_HOURLY_LIMIT", 300) or 0)
    if limit <= 0:
        return True
    return count_in_window(f"signup_sms_budget:{timezone.now():%Y%m%d%H}", 3700) <= limit


REMINDER_COOLDOWN_SECONDS = 600
REMINDER_DAILY_LIMIT = 3


def _reminder_allowed(phone: str) -> bool:
    """At most one "you already have an account" reminder per number every ten
    minutes, and a few a day. Uses the shared cache (Redis in production)."""
    digest = hashlib.sha256(phone.encode()).hexdigest()[:32]
    if not cache.add(f"signup_reminder:recent:{digest}", 1, REMINDER_COOLDOWN_SECONDS):
        return False
    return count_in_window(f"signup_reminder:day:{digest}", 24 * 3600) <= REMINDER_DAILY_LIMIT


def _otp_on_cooldown(phone: str, purpose: str = OTP.SIGNUP) -> bool:
    """True if no new code may be issued for this phone right now: one was issued
    within the resend cooldown, or the day's allowance for this purpose is spent.

    Each code allows OTP.MAX_ATTEMPTS guesses. With only the 20-second cooldown,
    one caller could keep requesting codes for a victim's number and try about
    21,600 six-digit guesses a day against a password reset - roughly a 2% chance
    of taking the account every day. OTP_DAILY_CODE_LIMIT codes per purpose in any
    24 hours bounds that to a few dozen guesses. Rows are never deleted, so the
    count needs no cache and survives restarts.
    """
    now = timezone.now()
    issued = OTP.objects.filter(phone=phone)
    if issued.filter(created__gte=now - timedelta(seconds=OTP.RESEND_COOLDOWN_SECONDS)).exists():
        return True
    limit = int(getattr(settings, "OTP_DAILY_CODE_LIMIT", 10) or 0)
    return limit > 0 and issued.filter(
        purpose=purpose, created__gte=now - timedelta(hours=24)).count() >= limit


def _signup_on_cooldown(phone: str, existing) -> bool:
    """_otp_on_cooldown for a sign-up request, the same whether or not the number
    has an account (`existing`).

    A number with an account is sent no sign-up code, so no OTP row starts its
    cooldown or counts towards its day: a request and a resend straight after got
    200 and 429 for a new number but 200 and 200 for a customer's. A reset code,
    which only a customer's number is sent, did start it. So its requests are
    noted in the cache (_take_signup_send) and held to the same two limits. An
    account with no password yet is sent real codes on a resend; those rows
    still count, because they bound the guesses.
    """
    if existing is None:
        return _otp_on_cooldown(phone)
    if cache.get(f"signup_resend_wait:{phone}"):
        return True
    limit = int(getattr(settings, "OTP_DAILY_CODE_LIMIT", 10) or 0)
    sent = OTP.objects.filter(phone=phone, purpose=OTP.SIGNUP,
                              created__gte=timezone.now() - timedelta(hours=24)).count()
    return 0 < limit <= max(sent, cache.get(f"signup_resend_day:{phone}") or 0)


def _take_signup_send(phone: str, existing) -> bool:
    """Spend one of this hour's sign-up sends; False once they are gone.

    Every number spends one, with an account or without: when only new numbers
    did, a spent hour refused a new number and answered a customer's as usual.
    """
    if not _signup_sms_budget_ok():
        log.error("signup_sms_budget_exhausted — signup codes paused for this hour")
        return False
    if existing is not None:
        cache.set(f"signup_resend_wait:{phone}", 1, OTP.RESEND_COOLDOWN_SECONDS)
        count_in_window(f"signup_resend_day:{phone}", 24 * 3600)
    return True


def _is_operator(user) -> bool:
    return bool(user.is_staff or user.is_superuser)


def _otp_code() -> str:
    """A 6-digit one-time code from a CSPRNG. Must never use the `random` module:
    its Mersenne-Twister stream is predictable from observed outputs, and a
    guessable code here would let an attacker verify a number they don't own or
    reset another user's password."""
    return f"{secrets.randbelow(1_000_000):06d}"


def _delivery_must_be_real() -> bool:
    """True on any deploy where a mocked "sent" would be a lie told to a real person.

    The provider wrappers return a MOCK SUCCESS when unconfigured (utility.providers):
    useful in local dev and in tests, dishonest anywhere a customer is waiting on a
    code. Deliberately NOT mock_disabled_in_prod(), which exempts simulation deploys —
    a simulation deploy fakes MONEY, not people: its codes still have to reach a real
    handset.
    """
    return not settings.DEBUG and not getattr(settings, "TESTING", False)


def _test_otp_phone(phone: str) -> bool:
    """True when `phone` is the configured TEST-ONLY bypass number (settings.TEST_OTP).

    That pair exists precisely so signup can be walked end to end while a real sender
    ID awaits carrier approval — i.e. exactly while the SMS rail cannot deliver — and
    OTP.verify_code accepts its fixed code with no SMS involved. So the guard below
    must not lock it out.
    """
    test = settings.TEST_OTP
    return bool(test["PHONE"] and test["CODE"] and phone == test["PHONE"])


def _otp_undeliverable(phone: str) -> bool:
    """True when a signup OTP for `phone` cannot actually reach anyone.

    The signup code is SMS-only (see phone_verification), and send_sms returns a mock
    success when TERMII_API_KEY is unset — so an unkeyed production deploy answers
    "a verification code has been sent" and sends nothing, with no error anywhere.
    That silent failure is the whole reason this check exists; the KYC identity flow
    below already refuses on the same grounds.

    Safe against enumeration, which is what the rest of this endpoint is built to
    resist: the answer is a property of the DEPLOY's configuration and is identical
    for every number (bar the test pair), so it cannot tell a registered number apart
    from an unregistered one.
    """
    if _test_otp_phone(phone):
        return False
    return _delivery_must_be_real() and not sms_live()


def _weak_password(password: str, user=None) -> str | None:
    """Returns a user-facing reason if the password is unacceptable, else None.

    Delegates to accounts.models.password_rejection, which is also what the
    WhatsApp signup Flow calls. The rule has to be one function: the strength
    tick-boxes on the sign-up screen ("a letter, a number, a special character")
    were CLIENT-side only, so a direct API call could set a password the app
    would have refused to let anyone type — and once WhatsApp became a second
    front door, two independent rules would have meant the weaker one is the one
    that gets used.
    """
    return password_rejection(password, user) or None


def _signup_contacts(data):
    """Validate untrusted contact input before creating a challenge or sending."""
    raw_phone = data.get("phone")
    raw_email = data.get("email", "")
    if raw_email is None:
        raw_email = ""
    if not isinstance(raw_phone, str) or not isinstance(raw_email, str):
        return "", "", fail("Enter a valid phone number and email address")
    phone, email = raw_phone.strip(), raw_email.strip()
    if not re.fullmatch(r"\+?[0-9]{8,15}", phone):
        return "", "", fail("Enter a valid phone number")
    # One number, one spelling. +234..., 234... and 080... were three different
    # sign-ups: a second account that could never sign in by phone (sign-in
    # resolves to the first), and three sets of codes sent to one handset.
    from common.phones import normalize_nigerian_mobile
    phone = normalize_nigerian_mobile(phone)
    if not phone:
        # Accounts are Nigerian (BVN/NIN, a Wema account), and every sign-up
        # sends an SMS code: an international number would let anyone run up
        # the SMS bill on premium-rate destinations.
        return "", "", fail("Enter a Nigerian mobile number")
    if email:
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email

        try:
            validate_email(email)
        except ValidationError:
            return "", "", fail("Enter a valid email address")
        if len(email) > 254:
            return "", "", fail("Enter a valid email address")
    return phone, email, None


def _signup_email(phone: str, supplied: str = "", *, resend: bool = False) -> str:
    """The email a new sign-up code for `phone` carries into the account it creates.

    The code goes to the phone, but the email beside it is whatever the caller
    typed, and the caller need not own the phone. Taking it from the latest request
    let anyone who knew a number in mid-sign-up put their own address on the
    account (and the email is a recovery channel). So the requests for this number
    over the last day, the window the code allowance counts, settle it:
      * a resend continues the sign-up in progress and never takes an email from
        the request;
      * requests that all name one email keep it;
      * two different emails mean someone else asked too, so the code carries no
        email: the account is created without one, and the customer adds and
        proves it in the app.
    """
    signup = OTP.objects.filter(phone=phone, purpose=OTP.SIGNUP).order_by("-created", "-pk")
    recent = list(signup.filter(created__gte=timezone.now() - timedelta(hours=24))
                  .values_list("email", flat=True))
    if resend:
        if not recent:
            prior = signup.first()
            return prior.email if prior else supplied
        supplied = recent[0]
    if any((email or "").strip().lower() != supplied.strip().lower() for email in recent):
        log.warning("signup_email_contested phone=%r", mask_pii(phone))
        return ""
    return supplied


def _challenge_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _new_device_challenge(user, request) -> tuple[str, str]:
    """(challenge, enrolment): a one-time challenge when this sign-in comes from a
    device the account has never used and a face check can actually be run for it,
    "" otherwise; and, when there is no challenge, how the device is enrolled by the
    session about to be issued (KnownDevice.enrolment).

    Not challenged, and signed in as before:
      * an account with no remembered device yet (the device it signs in from now
        becomes its first), so existing customers are not locked out on rollout;
      * a known device;
      * an account a face check cannot be matched for (no verified BVN with proof,
        or unverified contact details), or when the face provider is switched off.
        Each of those is logged, so the gap is visible rather than silent.
      * any account while the check is suspended (settings.NEW_DEVICE_SIGNIN_FACE_CHECK),
        which is logged for each new-device sign-in it lets through. Those devices
        are enrolled as CHECK_SUSPENDED and count as new once the check is back,
        first devices included: the suspension must not leave behind devices that
        nobody checked but that the check would then trust.
    An HTTP sign-in without the device header counts as a new device: stripping
    one attacker-controlled header must not skip the check.
    """
    from accounts.models import KnownDevice
    from common.risk import parse_device
    from utility.liveness import _identity, tier2_face_available

    devices = KnownDevice.objects.filter(user=user)
    device_id = parse_device(request)["id"]
    known = devices.filter(device_id=device_id).first() if device_id else None
    if known is not None and known.trusted:
        return "", known.enrolment
    if not settings.NEW_DEVICE_SIGNIN_FACE_CHECK:
        if known is None:
            log.warning("new_device_signin_unchallenged user=%s reason=check_suspended", user.pk)
        return "", KnownDevice.CHECK_SUSPENDED
    if not devices.exists():
        return "", KnownDevice.NOT_REQUIRED
    identity = _identity(user)
    if not (identity and identity[0] == "bvn" and user.phone_verified):
        log.warning("new_device_signin_unchallengeable user=%s reason=no_bvn_face_reference", user.pk)
        return "", KnownDevice.NOT_REQUIRED
    if not tier2_face_available():
        log.warning("new_device_signin_unchallengeable user=%s reason=face_provider_off", user.pk)
        return "", KnownDevice.NOT_REQUIRED
    raw = secrets.token_urlsafe(32)
    LoginChallenge.objects.create(
        user=user, key=_challenge_hash(raw), device_id=device_id,
        expires_at=timezone.now() + timedelta(minutes=LoginChallenge.TTL_MINUTES))
    # The device id is a client header: log a short fingerprint of it, never the
    # raw text, so a crafted header cannot write into the log.
    device_tag = hashlib.sha256(device_id.encode()).hexdigest()[:12] if device_id else "-"
    log.warning("new_device_signin_challenged user=%s device=%s", user.pk, device_tag)
    return raw, ""


def _open_challenge(request):
    """(challenge, None) for a live challenge presented from the device that
    signed in, or (None, refusal)."""
    from common.risk import parse_device

    raw = request.data.get("challenge")
    refusal = fail("This sign-in has expired. Sign in again.", status=401, code="challenge_invalid")
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 200:
        return None, refusal
    row = LoginChallenge.objects.select_related("user").filter(key=_challenge_hash(raw.strip())).first()
    if (row is None or row.consumed_at is not None or row.expires_at <= timezone.now()
            or row.failed_checks >= LoginChallenge.MAX_FAILED_CHECKS or not row.user.is_active
            or not same_device(row.device_id, parse_device(request)["id"])):
        return None, refusal
    return row, None


@api
@ratelimit("signin_face_start", limit=10, window=600)
def signin_face_start(request):
    """POST /api/signin/face/start/ {challenge} -> {session, url}: the Prembly face
    check for a new-device sign-in, matched against the account's verified BVN."""
    from utility.liveness import start_tier2_liveness

    row, refusal = _open_challenge(request)
    if refusal:
        return refusal
    # Each challenge gets its own session, linked to it as it is created.
    result = start_tier2_liveness(row.user, purpose="login", challenge=row)
    return JsonResponse(result, status=503 if result.get("unavailable") else
                        202 if result.get("pending") else 200 if result.get("success") else 409)


@api
@ratelimit("signin_face_status", limit=60, window=600)
def signin_face_status(request):
    """POST /api/signin/face/status/ {challenge, session} -> the session (tokens)
    once the face check for this challenge has passed; pending or failed until then."""
    from common.risk import evaluate_login
    from utility.liveness import verify_tier2_liveness

    row, refusal = _open_challenge(request)
    if refusal:
        return refusal
    session = str(request.data.get("session") or "")
    # The session must be this challenge's own: one linked to another sign-in as
    # well (as sessions were before each challenge got its own) opens neither.
    if (row.face_session_id is None or str(row.face_session.state) != session
            or LoginChallenge.objects.filter(face_session_id=row.face_session_id).exclude(pk=row.pk).exists()):
        return fail("Start the face check again.", status=409, code="face_session_mismatch")
    result = verify_tier2_liveness(row.user, {"session": session}, purpose="login")
    if not result.get("success"):
        if result.get("status") == "failed":
            LoginChallenge.objects.filter(pk=row.pk).update(failed_checks=F("failed_checks") + 1)
        return JsonResponse(result, status=503 if result.get("unavailable") else
                            202 if result.get("pending") else 400)
    with db_transaction.atomic():
        current = LoginChallenge.objects.select_for_update().get(pk=row.pk)
        if current.consumed_at is not None or current.expires_at <= timezone.now():
            return fail("This sign-in has expired. Sign in again.", status=401, code="challenge_invalid")
        current.consumed_at = timezone.now()
        current.save(update_fields=["consumed_at"])
    # Now the device is the customer's: score and remember it as any sign-in does.
    from accounts.models import KnownDevice
    evaluate_login(request, row.user, enrolment=KnownDevice.FACE_CHECK)
    log.warning("new_device_signin_confirmed user=%s", row.user.pk)
    return ok(**_session_payload(row.user, request), message="Signed in")


@ratelimit("signin", limit=10, window=300)
@api
def signin(request):
    """POST /api/sigin/  {email_or_phone, password} -> {access_token}"""
    raw_ident = text_field(request.data, "email_or_phone").strip()
    password = text_field(request.data, "password")
    if not raw_ident or not password:
        return fail("Email/phone and password are required")
    # +234 / 234 / spaced forms are the same phone: one lookup, one lockout bucket.
    ident = normalize_nigerian_mobile(raw_ident) or raw_ident

    if login_locked("user", ident, settings.USER_LOGIN_MAX_FAILS):
        log.warning("signin_locked ident=%r ip=%s", mask_pii(ident), client_ip(request))
        return fail("Too many failed attempts. Please wait before trying again.", status=429)

    user = (User.objects.filter(Q(phone__in={ident, raw_ident}) | Q(username=raw_ident)).first()
            or user_by_unique_email(raw_ident))
    # The lockout belongs to the account, not to the spelling typed: a guess by
    # phone also counts against the email and username, so knowing all three
    # buys no extra guesses (each had its own 8 per window).
    account_idents = _account_login_identifiers(user) if user is not None else set()
    # A staff account's password is the same one the operator sign-in forms
    # check, so a guess here is a guess there: it shares their counter. Without
    # this, the customer form was eight more tries at an operator's password
    # after the operator forms had locked. Read and counted, never cleared: a
    # sign-in here proves the password only, not the second factor.
    if (any(login_locked("user", i, settings.USER_LOGIN_MAX_FAILS) for i in account_idents)
            or operator_login_locked(user)):
        log.warning("signin_locked ident=%r ip=%s", mask_pii(ident), client_ip(request))
        return fail("Too many failed attempts. Please wait before trying again.", status=429)
    if user is None:
        make_password(password)  # same hashing cost as a real check: no timing oracle
    # The password before the account's state, for the same reason: a frozen
    # account that skipped the hashing answered at once, which said it is frozen.
    if user is None or not user.check_password(password) or not user.is_active:
        # Security event: surfaces credential-stuffing / targeted brute force in
        # the logs (the per-IP rate limiter caps it; this makes it observable).
        for bucket in {ident} | account_idents:
            note_login_failure("user", bucket, settings.USER_LOGIN_LOCKOUT_SECONDS)
        note_operator_login_failure(user)
        log.warning("signin_failed ident=%r ip=%s", mask_pii(ident), client_ip(request))
        return fail("Incorrect details", status=401)

    for bucket in {ident} | account_idents:
        clear_login_failures("user", bucket)
    get_or_create_wallet(user)
    # A device this account has never used gets no session until a face check
    # proves it is the customer (decided Nov 2026: every new-device sign-in).
    # Checked before evaluate_login, which would otherwise remember the device.
    challenge, enrolment = _new_device_challenge(user, request)
    if challenge:
        return ok(success=False, code="new_device_face_required", challenge=challenge,
                  face_provider="prembly",
                  message="You're signing in on a new device. Confirm it's you with a quick face check.")
    # Score the device this sign-in came from and remember it. Deliberately does not
    # gate the sign-in: the password was correct, and refusing on a heuristic would
    # lock out customers who bought a new phone. What it buys is a durable trail from
    # the first minute of a takeover instead of a reconstruction from rotated logs —
    # and it is what makes the new-device step-up on a large spend meaningful.
    from common.risk import evaluate_login
    evaluate_login(request, user, enrolment=enrolment)
    return ok(**_session_payload(user, request), message="Signed in")


@ratelimit("otp_send", limit=5, window=60)
@api
def phone_verification(request):
    """POST /api/phone_verification/ {email, phone} -> sends a signup OTP.

    Does NOT disclose whether the number already has an account — that would let
    anyone enumerate Zitch customers (for targeted phishing / SIM-swap). The
    reply is identical whether the number is new, already registered, or on
    cooldown; an already-registered owner is told to sign in via SMS to the
    number they control, not in the API response. Mirrors password_forgot below.
    """
    phone, email, contact_error = _signup_contacts(request.data)
    if contact_error is not None:
        return contact_error
    if _otp_undeliverable(phone):
        return fail("SMS verification is temporarily unavailable. Please try again later.",
                    status=503)
    existing = User.objects.filter(phone=phone).first()
    if not _signup_on_cooldown(phone, existing):
        if not _take_signup_send(phone, existing):
            # SMS pumping: many different numbers, each under its own daily cap.
            return fail("SMS verification is temporarily unavailable. Please try again later.",
                        status=503)
        if existing is not None and not _reminder_allowed(phone):
            # Already reminded recently. No OTP row is written for this branch, so
            # without this an IP-rotating caller could SMS/email the owner forever.
            delivery = {"success": True}
        elif existing is not None:
            # Owner-only channels: tell the real number / their email on file,
            # never the API caller.
            reminder = "You already have a Zitch account. Open the app to sign in, or use 'Forgot password' to reset."
            delivery = send_sms(phone, reminder)
            send_email(existing.email or "", "Zitch sign-in reminder", reminder,
                       html=_branded_email("You already have a Zitch account", reminder,
                                           note="If this wasn't you, you can safely ignore this email."))
        else:
            code = _otp_code()
            OTP.issue(phone=phone, code=code, email=_signup_email(phone, email))
            # SMS ONLY: the signup OTP proves control of the PHONE (the identity
            # being registered). Emailing it to the caller-supplied, unverified
            # `email` would let an attacker receive the code for someone else's
            # number and squat/deny that account (and misdirect P2P sends keyed on
            # phone). The email is still stored for the account, just never sent the
            # code. Account-recovery flows, by contrast, email the address on file.
            delivery = send_sms(phone, f"Your Zitch verification code is {code}")
        if not delivery.get("success"):
            return fail("SMS verification is temporarily unavailable. Please try again later.", status=503)
    return ok(message="If this number can be registered, a verification code has been sent.")


# One answer for every sign-up or reset code that did not work: wrong, expired,
# used, out of guesses, or never sent. Only a number that really was sent a code
# can expire or run out of guesses, so separate answers for those (the last was a
# 429) told anyone who asked for a code and typed six wrong ones who has an account.
CODE_REFUSED_MESSAGE = "That code is wrong or has expired. Check it, or request a new one."


@ratelimit("otp_verify", limit=20, window=60)
@api
def verify_otp(request):
    """POST /api/verify_otp/ {otp, phone, first_name, last_name, ...}

    The account is created when the password is set (17 Nov 2026):

    * ``check_only: true`` confirms the code without using it and creates
      nothing, so the app can show "Create a password" next.
    * ``password`` with the same code creates the account with that password
      and the verified phone in one step and returns the session.

    A request with neither (an app build from before this change) keeps the old
    behaviour: the account is created here and the password set afterwards.
    """
    raw_phone, raw_code = request.data.get("phone"), request.data.get("otp")
    check_only = request.data.get("check_only") is True
    raw_password = request.data.get("password")
    if raw_password is not None and not isinstance(raw_password, str):
        return fail("Enter a valid password")
    password = raw_password or ""
    # Optional: the email this sign-up was started with. The app sends none today;
    # a client that does gets a refusal when the code was asked for with another.
    raw_email = request.data.get("email")
    if raw_email is not None and not isinstance(raw_email, str):
        return fail("Enter a valid email address")
    submitted_email = (raw_email or "").strip().lower()
    if not isinstance(raw_phone, str) or not isinstance(raw_code, str):
        return fail("Phone and OTP are required")
    phone, code = raw_phone.strip(), raw_code.strip()
    if not phone or not code:
        return fail("Phone and OTP are required")
    # The customer's legal name is captured at register (before this OTP round-trip)
    # and sent here so the account is created WITH a name. It matters beyond display:
    # the dedicated funding account (Wema NUBAN) is later opened in this name, and an
    # account with no holder name can't be safely funded by transfer — the payer has
    # no name to confirm against. Trim + length-cap to the User field width.
    names = [request.data.get(field) or "" for field in ("first_name", "last_name")]
    if not all(isinstance(value, str) for value in names):
        return fail("Enter your first and last name")
    first_name, last_name = (value.strip()[:150] for value in names)
    if password and not check_only:
        # Refused before the code is touched, so a weak password costs nothing.
        weak = _weak_password(password)
        if weak:
            return fail(weak, code="weak_password")
    with db_transaction.atomic():
        # Existing accounts always lock before their challenge, matching contact
        # verification/reset. The challenge itself serializes first-time signup.
        user = User.objects.select_for_update().filter(phone=phone).first()
        otp = (OTP.objects.select_for_update().filter(phone=phone, purpose=OTP.SIGNUP)
               .order_by("-created", "-pk").first())
        # Select the newest challenge including consumed ones: an old unused
        # code must never reopen after a newer code has already been used.
        if otp is None or otp.used or otp.is_expired or otp.too_many_attempts:
            return fail(CODE_REFUSED_MESSAGE, status=400)
        if not otp.verify_code(code):
            OTP.objects.filter(pk=otp.pk, used=False, attempts__lt=OTP.MAX_ATTEMPTS).update(
                attempts=F("attempts") + 1)
            return fail(CODE_REFUSED_MESSAGE, status=400)
        # Checked only after the code: whoever holds it holds the phone, and only
        # they may learn that the code was asked for with a different email.
        if submitted_email and otp.email and submitted_email != otp.email.strip().lower():
            log.warning("signup_email_mismatch phone=%r ip=%s", mask_pii(phone), client_ip(request))
            return fail("This code was sent for a sign-up with a different email. Go back and start again.",
                        status=409, code="signup_email_mismatch")
        # The account carries the code's email, or none when that email belonged
        # to another account at creation (dropped silently, see below).
        expected_email = (otp.email or "").strip().lower()
        if user is not None and expected_email and email_in_use(expected_email, exclude_pk=user.pk):
            expected_email = ""
        if user is not None and (not user.is_active or user.has_usable_password()
                                 or (user.email or "").strip().lower() != expected_email):
            log.warning("signup_otp_for_existing_account phone=%r ip=%s",
                        mask_pii(phone), client_ip(request))
            return fail(CODE_REFUSED_MESSAGE, status=400)
        if user is None and User.objects.filter(username=phone).exists():
            # Older contact edits could leave a retired phone as another user's
            # unique username. SMS proof never authorizes merging those accounts.
            return fail("We need to review this phone number before registration. Contact Zitch Support.",
                        status=409, code="registration_review_required")
        if check_only:
            # The code is right; it stays unused until the password arrives with it.
            return ok(success=True, verified=True, message="Code confirmed")
        if not OTP.objects.filter(pk=otp.pk, used=False,
                                  attempts__lt=OTP.MAX_ATTEMPTS).update(used=True):
            return fail(CODE_REFUSED_MESSAGE, status=400)
        created = False
        if user is None:
            try:
                with db_transaction.atomic():
                    user, created = User.objects.get_or_create(
                        phone=phone,
                        # An email another account already uses is dropped
                        # silently; the customer can add their own in the app.
                        defaults={"username": phone,
                                  "email": "" if email_in_use(otp.email) else (otp.email or ""),
                                  "first_name": first_name, "last_name": last_name,
                                  "password": make_password(password or None),
                                  "phone_verified": True},
                    )
            except IntegrityError:
                return fail("We need to review this phone number before registration. Contact Zitch Support.",
                            status=409, code="registration_review_required")
            # Another onboarding channel can create this phone while signup was
            # waiting. Require a fresh challenge against that current account,
            # rather than edit a user that we could not lock before the OTP.
            if not created:
                return fail(CODE_REFUSED_MESSAGE, status=400)
        fields = ["phone_verified", "tier"]
        user.phone_verified = True
        if password and not user.has_usable_password():
            user.set_password(password)
            fields.append("password")
        if (first_name or last_name) and not (user.first_name or user.last_name):
            user.first_name, user.last_name = first_name, last_name
            fields.extend(["first_name", "last_name"])
        user.recompute_tier()
        user.save(update_fields=fields)
        get_or_create_wallet(user)
        if created:
            signup_alert.announce(user)
        payload = _session_payload(user, request)
    # The phone that proved the number is the account's first known device.
    # Remembering nothing here let whoever signed in next become that device.
    from accounts.models import KnownDevice
    from common.risk import evaluate_login
    evaluate_login(request, user, enrolment=KnownDevice.SIGNUP)
    return ok(**payload, message="Verified")


@ratelimit("otp_send", limit=5, window=60)
@api
def resend_verify_otp(request):
    """POST /api/resend_verify_otp/ {phone, email?}

    Carries the email from the original phone_verification forward so the
    verified user is created with the right email and set-password works.
    A supplied `email` is used only when this number has no sign-up to continue:
    anyone can ask for a resend, so it must never change the email of a sign-up
    someone else started (see _signup_email).
    """
    phone, supplied_email, contact_error = _signup_contacts(request.data)
    if contact_error is not None:
        return contact_error
    if _otp_undeliverable(phone):
        return fail("SMS verification is temporarily unavailable. Please try again later.",
                    status=503)
    existing = User.objects.filter(phone=phone).first()
    if _signup_on_cooldown(phone, existing):
        return fail("Please wait a moment before requesting another code", status=429)
    # The hourly cap was only on the first request, so a run across many numbers
    # went through this endpoint uncapped.
    if not _take_signup_send(phone, existing):
        return fail("SMS verification is temporarily unavailable. Please try again later.",
                    status=503)
    # A SIGNUP OTP authenticates into the matching account (verify_otp resolves the
    # phone to the existing user), so minting one here and DELIVERING it to a
    # client-supplied email would be a full, password-less account takeover from
    # just a phone number. Guard exactly like phone_verification:
    #   * an established account (has a usable password) is never sent a fresh
    #     signup OTP — reply with the same generic message, no enumeration;
    #   * a mid-signup account (created but no password yet) may still resend, but
    #     only to its OWN email on file — never a client-supplied address.
    if existing is not None and existing.has_usable_password():
        return ok(message="OTP resent")
    if existing is not None:
        email = existing.email or ""
    else:
        email = _signup_email(phone, supplied_email, resend=True)
    code = _otp_code()
    OTP.issue(phone=phone, code=code, email=email)
    # SMS ONLY, same reason as phone_verification: a signup OTP authenticates into
    # the matching account, so it must reach only the PHONE being registered —
    # never a client-supplied email. The email is stored for the account record.
    delivery = send_sms(phone, f"Your Zitch verification code is {code}")
    if not delivery.get("success"):
        return fail("SMS verification is temporarily unavailable. Please try again later.", status=503)
    return ok(message="OTP resent")


# ------------------------------ ACCOUNT RECOVERY ------------------------------
def _send_after_answering(*sends) -> None:
    """Run these sends on their own thread, so the answer does not wait for them.

    For an answer that must not show whether there was anything to send: waiting
    for the SMS and email providers made it a second slower exactly when the
    account exists. It also held one of the web process's eight request threads,
    for up to a minute when a provider stalls. Only for sends whose result the
    answer does not use. Tests run them in place.
    """
    def run():
        for send in sends:
            try:
                send()
            except Exception:  # noqa: BLE001 - one channel failing must not cost the other
                log.warning("deferred_send_failed", exc_info=True)

    if getattr(settings, "TESTING", False):
        return run()
    try:
        threading.Thread(target=run, name="account-send", daemon=True).start()
    except RuntimeError:            # no more threads: the customer still needs the code
        run()


@ratelimit("otp_send", limit=5, window=60)
@api
def password_forgot(request):
    """POST /api/password/forgot/ {email_or_phone} — send a reset code to a
    registered account, looked up by phone OR email.

    Always returns the same success message whether or not the account exists,
    so the endpoint can't be used to enumerate accounts.
    """
    raw_ident = request.data.get("email_or_phone")
    if raw_ident is None or raw_ident == "":
        raw_ident = request.data.get("phone", "")
    if not isinstance(raw_ident, str) or len(raw_ident) > 254:
        return fail("Enter a valid phone number or email address")
    ident = raw_ident.strip()
    if not ident:
        return fail("Phone or email is required")
    if not re.fullmatch(r"\+?[0-9]{8,15}", ident):
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email

        try:
            validate_email(ident)
        except ValidationError:
            return fail("Enter a valid phone number or email address")
    user = (User.objects.filter(phone__in={ident, normalize_nigerian_mobile(ident) or ident}).first()
            or user_by_unique_email(ident))
    # An operator's password is never reset through the customer flow: a code sent
    # to a staff member's phone would otherwise be a path to an operator session.
    if (user is not None and user.is_active and user.phone and not _is_operator(user)
            and not _otp_on_cooldown(user.phone, OTP.RESET)):
        code = _otp_code()
        OTP.issue(phone=user.phone, code=code, email=user.email or "", purpose=OTP.RESET)
        message = f"Your Zitch password reset code is {code}"
        # An email nobody has proven (typed into WhatsApp, or at app sign-up,
        # where only the phone is verified) is not a recovery channel. Until the
        # in-app round-trip verifies it, the reset code goes to the phone alone,
        # which is the identity every account actually authenticated with.
        reset_email = "" if _email_unproven_for_recovery(user) else (user.email or "")
        html = _branded_email("Reset your password",
                              "Use this code to reset your Zitch password.",
                              code=code,
                              note="If you didn't request a reset, ignore this email — your password is unchanged.")
        _send_after_answering(
            lambda: send_sms(user.phone, message),
            lambda: send_email(reset_email, "Your Zitch password reset code", message, html=html))
    return ok(message="If that account exists, a reset code has been sent.")


@ratelimit("otp_verify", limit=20, window=60)
@api
def password_reset(request):
    """POST /api/password/reset/ {email_or_phone, otp, password} -> {access_token}

    Verifies a RESET code and sets a new password. The account is looked up by
    phone OR email. Revokes every existing session (a reset means the old
    credential is gone) and returns a fresh token so the resetting device is
    signed in.
    """
    raw_ident = request.data.get("email_or_phone") or request.data.get("phone") or ""
    raw_code = request.data.get("otp") or ""
    password = request.data.get("password") or ""
    if not all(isinstance(value, str) for value in (raw_ident, raw_code, password)):
        return fail("Phone/email, reset code and password are required")
    ident, code = raw_ident.strip(), raw_code.strip()
    if not ident or not code:
        return fail("Phone/email and reset code are required")
    weak = _weak_password(password)
    if weak:
        return fail(weak)

    # Resolve the account first; a generic 400 if unknown so the endpoint can't
    # be used to tell a registered identifier from an unregistered one.
    with db_transaction.atomic():
        phones = {ident, normalize_nigerian_mobile(ident) or ident}
        user = (User.objects.select_for_update().filter(phone__in=phones).first()
                or user_by_unique_email(ident, User.objects.select_for_update()))
        if user is None or not user.is_active or not user.phone or _is_operator(user):
            return fail(CODE_REFUSED_MESSAGE, status=400)
        otp = (OTP.objects.select_for_update().filter(phone=user.phone, purpose=OTP.RESET)
               .order_by("-created", "-pk").first())
        if (otp is None or otp.used or (otp.email or "").strip().lower()
                != (user.email or "").strip().lower() or otp.is_expired or otp.too_many_attempts):
            return fail(CODE_REFUSED_MESSAGE, status=400)
        if not otp.verify_code(code):
            OTP.objects.filter(pk=otp.pk, used=False, attempts__lt=OTP.MAX_ATTEMPTS).update(
                attempts=F("attempts") + 1)
            return fail(CODE_REFUSED_MESSAGE, status=400)
        if not OTP.objects.filter(pk=otp.pk, used=False,
                                  attempts__lt=OTP.MAX_ATTEMPTS).update(used=True):
            return fail(CODE_REFUSED_MESSAGE, status=400)
        user.set_password(password)
        user.save(update_fields=["password"])
        # Reset and session revocation share the challenge's transaction, so a
        # duplicate request cannot change the password or revoke the winner.
        user.end_sessions()
        # The new-device rule covers recovery too: a reset code alone must not
        # open a session on a phone this account has never used. The password
        # is changed either way; only the session waits for the face check.
        challenge, enrolment = _new_device_challenge(user, request)
        if challenge:
            return ok(success=True, code="new_device_face_required", challenge=challenge,
                      face_provider="prembly",
                      message="Your password is reset. You're on a new device, so confirm it's you with a quick face check.")
        payload = _session_payload(user, request)
    # A session issued here is a sign-in like any other: score and remember the device.
    from common.risk import evaluate_login
    evaluate_login(request, user, enrolment=enrolment)
    return ok(**payload, message="Password reset")


@api
@require_user
@db_transaction.atomic
def logout(request):
    """POST /api/logout/ {access_token} — revokes the presented token.

    Server-side revocation so a signed-out (or otherwise leaked-then-cleared)
    token can't be replayed for the remainder of its TTL.
    """
    # Serialize logout with notification registration. A registration that was
    # authenticated before logout must not recreate the revoked subscription.
    User.objects.select_for_update().only("pk").get(pk=request.user_obj.pk)
    # A signed-out phone must stop receiving private account alerts. Scope the
    # removal to this installation so tablets/other phones stay subscribed.
    device_id = _session_device_id(request)
    if device_id:
        PushDevice.objects.filter(user=request.user_obj, device_id=device_id).update(enabled=False)
    presented_access = AccessToken.objects.filter(
        key=AccessToken._hash(resolve_token(request))).first()
    if presented_access is not None:
        # Every access token of this sign-in, not only the one presented: each
        # refresh mints a new one and the earlier ones stayed valid after
        # "sign out" until they expired.
        AccessToken.revoke_session(request.user_obj.pk, presented_access.session_started_at)
        presented_access.delete()
    # Deleting only the access token would leave the refresh chain live, so
    # "sign out" would mean "signed out for a few hours". Revoke the presented
    # chain when the client sends it, and fall back to this install's chains
    # when it doesn't — an older client that has no refresh token to send must
    # still get a real sign-out.
    presented = request.data.get("refresh_token") or ""
    presented = presented.strip() if isinstance(presented, str) else ""
    if presented:
        row = RefreshToken.objects.filter(key=RefreshToken._hash(presented),
                                          user=request.user_obj).first()
        if row is not None:
            RefreshToken.revoke_family(row.user_id, row.family)
    elif device_id:
        RefreshToken.objects.filter(user=request.user_obj, device_id=device_id,
                                    revoked_at__isnull=True).update(
            revoked_at=timezone.now())
    return ok(message="Logged out")


@ratelimit("token_refresh", limit=60, window=300)
@api
def token_refresh(request):
    """POST /api/token/refresh/ {refresh_token} -> a new access + refresh pair.

    Deliberately NOT behind @require_user: the whole point is to be reachable
    with an access token that has already expired. The refresh token is the only
    credential, and RefreshToken.rotate does every check.

    One 401 message for every refusal — unknown, expired, revoked, reused, wrong
    device, deactivated account. Naming which one would tell a caller holding a
    stolen token whether it was ever valid, whether the chain is still live, and
    whether they guessed the device, so the distinction stays in the logs (where
    a `refresh_token_reuse` line is a theft signal worth alerting on) and out of
    the response.
    """
    presented = text_field(request.data, "refresh_token").strip()
    fresh, outcome = RefreshToken.rotate(presented, device_id=_session_device_id(request))
    if fresh is None:
        log.info("token_refresh_refused reason=%s ip=%s", outcome, client_ip(request))
        return fail("Your session has expired. Please sign in again.", status=401)
    user = outcome
    access = AccessToken.issue(user, device_id=fresh.device_id, session_started_at=fresh.family_started)
    return ok(access_token=access.key, refresh_token=fresh.key,
              account_namespace=spend_account_namespace(user),
              expires_in=int(settings.TOKEN_TTL_HOURS) * 3600,
              message="Session renewed")


@api
@require_user
def push_register(request):
    """POST /api/push/register/ {token, platform}.

    Expo tokens are opaque credentials for addressing a device, not proof of a
    user. Ownership therefore comes exclusively from the authenticated session;
    a client-supplied user id is never accepted.
    """
    token = request.data.get("token") or ""
    if not isinstance(token, str):
        return fail("Invalid push token")
    token = token.strip()
    if len(token) > 255 or not re.fullmatch(r"(?:Exponent|Expo)PushToken\[[A-Za-z0-9_-]+\]", token):
        return fail("Invalid push token")
    platform = request.data.get("platform") or ""
    if not isinstance(platform, str):
        return fail("Invalid device platform")
    platform = platform.strip().lower()
    if platform not in ("android", "ios"):
        return fail("Invalid device platform")
    device_id = _session_device_id(request)
    with db_transaction.atomic():
        User.objects.select_for_update().only("pk").get(pk=request.user_obj.pk)
        raw_session = resolve_token(request)
        session = AccessToken.objects.select_for_update().filter(
            key=AccessToken._hash(raw_session), user=request.user_obj,
            scope=AccessToken.APP).first()
        if session is None or AccessToken.resolve(
                raw_session, required_scope=AccessToken.APP, device_id=device_id) is None:
            return fail("Invalid or expired session", status=401)
        if not session.device_id:
            return fail("Sign in again to enable notifications on this device.", status=409,
                        code="device_session_required")
        epoch = session.session_started_at or session.created
        stale = fail("A newer sign-in controls notifications on this device.", status=409,
                     code="push_session_superseded")
        if PushDevice.objects.filter(user=request.user_obj, device_id=session.device_id,
                                      session_started_at__gt=epoch).exists():
            return stale
        # The unique token arbitrates first-registration races across different
        # users. get_or_create retries a concurrent insert; select_for_update
        # then holds that winning row before examining or changing ownership.
        device, created = PushDevice.objects.select_for_update().get_or_create(
            token=token, defaults={"user": request.user_obj, "device_id": session.device_id,
                                   "platform": platform, "enabled": False,
                                   "session_started_at": epoch})
        if not created:
            watermark = device.session_started_at or device.last_seen
            legacy_owner = (device.session_started_at is None and device.enabled
                            and device.user_id == request.user_obj.pk)
            if not legacy_owner and (watermark > epoch or (not device.enabled and watermark >= epoch)):
                return stale
        # Rotation must retire this customer's previous token on this install.
        # A supplied device header alone cannot remove another customer's token,
        # or authorize cleanup for older sessions without an installation binding.
        PushDevice.objects.filter(user=request.user_obj, device_id=session.device_id).exclude(
            token=token).update(enabled=False, session_started_at=epoch)
        device.user = request.user_obj
        device.device_id = session.device_id
        device.platform = platform
        device.enabled = True
        device.session_started_at = epoch
        device.save(update_fields=["user", "device_id", "platform", "enabled",
                                   "session_started_at", "last_seen"])
    return ok(message="Notifications enabled")


def _account_login_identifiers(user) -> set[str]:
    """Every identifier the sign-in form finds this account by (lockout buckets)."""
    return {value.strip().lower() for value in (user.phone, user.email, user.username)
            if value and value.strip()}


def _session_password_check(request, user, password: str):
    """(accepted, refusal) for the account password presented inside a session.

    Each check is a password guess like a sign-in, so it shares the account's
    sign-in lockout: per-IP limits alone let one session token keep guessing from
    many addresses. Refused (429) while the account is locked, and a wrong password
    counts. The sign-in lockout is kept per identifier typed, so the check reads
    and counts every identifier the sign-in form finds this account by.
    """
    identifiers = _account_login_identifiers(user)
    if (any(login_locked("user", ident, settings.USER_LOGIN_MAX_FAILS) for ident in identifiers)
            or operator_login_locked(user)):
        log.warning("session_password_locked user=%s ip=%s", user.pk, client_ip(request))
        return False, fail("Too many failed attempts. Please wait before trying again.", status=429)
    if password and user.check_password(password):
        return True, None
    if password:
        for ident in identifiers:
            note_login_failure("user", ident, settings.USER_LOGIN_LOCKOUT_SECONDS)
        # A staff account's password is also its operator password (see signin).
        note_operator_login_failure(user)
        log.warning("session_password_failed user=%s ip=%s", user.pk, client_ip(request))
    return False, None


@api
# Rate-limited because this endpoint CHECKS the current password, which makes it
# a password-guessing oracle for anyone holding a session token — and one that
# completely bypasses the signin lockout, since that counts failures against the
# login form. Unlimited silent guesses at the credential that gates email/phone
# changes and the PIN-reset fallback is not something a session token should buy.
@ratelimit("set_password", limit=10, window=300)
@require_user
def set_password(request):
    """POST /api/set-password/ {access_token, password}

    Authenticated: acts on the token's user. Previously this looked the user up
    by an email in the body with no auth, letting anyone overwrite any account's
    password (and an empty email matched an arbitrary blank-email account).
    """
    password = request.data.get("password") or ""
    current = request.data.get("current_password") or ""
    if not isinstance(password, str) or not isinstance(current, str):
        return fail("Enter a valid password")
    # Changing an EXISTING password requires the current one, so a stolen session
    # token alone can't overwrite it. First-time onboarding runs set-password
    # before any real password exists. Legacy signup rows used an empty hash;
    # current signups use an explicitly unusable password. Neither is a credential.
    # Revoke other sessions on a credential change: any token issued before this
    # change is now invalid. Keep the caller's current token so the onboarding
    # flow (set-password -> set-pin) and a change-password screen don't 401.
    # ...and the REFRESH chains behind them, exactly as password_reset does above
    # and for the same reason. Deleting only access tokens left a stolen refresh
    # family alive for up to REFRESH_ABSOLUTE_DAYS, so the victim performed the one
    # remediation everybody knows — change your password — was told "Password set",
    # and the attacker kept minting fresh access tokens the whole time. Device
    # binding is no obstacle: the device id is a client-supplied header.
    #
    # Every chain goes, the caller's included, and the caller is handed a new one in
    # the response: keeping theirs alive would mean deciding which chain is the
    # victim's on the strength of that same spoofable header.
    with db_transaction.atomic():
        user = User.objects.select_for_update().get(pk=request.user_obj.pk)
        if not user.is_active:
            return fail("Your session has expired. Please sign in again.", status=401)
        if user.password and user.has_usable_password():
            accepted, refusal = _session_password_check(request, user, current)
            if refusal is not None:
                return refusal
            if not accepted:
                return fail("Enter your current password to change it",
                            status=403, code="current_password_required")
        weak = _weak_password(password, user)
        if weak:
            return fail(weak)
        user.set_password(password)
        user.save(update_fields=["password"])
        user.tokens.exclude(key=AccessToken._hash(resolve_token(request))).delete()
        user.refresh_tokens.all().update(revoked_at=timezone.now())
        # The phones just signed out stop getting this account's alerts too.
        user.push_devices.exclude(device_id=_session_device_id(request)).update(enabled=False)
        fresh = RefreshToken.issue(user, device_id=_session_device_id(request))
    return ok(message="Password set", refresh_token=fresh.key)


def _masked_phone(phone: str) -> str:
    return f"•••••{(phone or '')[-4:]}"


@ratelimit("otp_send", limit=5, window=60)
@api
@require_user
def pin_reset_start(request):
    """POST /api/pin/reset/start/ {access_token} -> {success, phone_hint, expires_in}

    Step one of the forgot-PIN reset: SMS a one-time code to the account's
    verified phone. Step two is set-transaction-pin with {pin, password,
    reset_code}. The password alone used to be enough to replace an existing
    PIN, so a stolen password (which also buys a session on any device while
    the new-device face check is suspended) reached the money. The SMS code is
    the factor the password holder does not have.

    Draws on the same caps as every other code: the per-phone resend cooldown
    and daily allowance (_otp_on_cooldown), and the per-hour PIN reset SMS cap
    shared with the WhatsApp reset.
    """
    from .pin_reset import pin_reset_sms_allowed

    with db_transaction.atomic():
        user = User.objects.select_for_update().get(pk=request.user_obj.pk)
        if not user.is_active:
            return fail("Your session has expired. Please sign in again.", status=401)
        if not user.transaction_pin:
            return fail("You don't have a transaction PIN yet. Set one directly.",
                        status=400, code="no_pin")
        if not user.phone or not user.phone_verified:
            return fail("We can't reset your PIN by SMS because your phone number isn't "
                        "verified. Contact Zitch support.",
                        status=403, code="pin_reset_unavailable")
        if _otp_undeliverable(user.phone):
            return fail("We can't send SMS codes right now. Please try again shortly.",
                        status=503, code="sms_unavailable")
        if _otp_on_cooldown(user.phone, OTP.PIN_RESET):
            return fail("Wait a little before requesting another code.",
                        status=429, code="otp_cooldown")
        if not pin_reset_sms_allowed(user):
            log.warning("app_pin_reset_sms_capped user=%s", user.pk)
            return fail("We've already sent several PIN reset codes in the last hour. "
                        "Use the latest code, or try again later.",
                        status=429, code="otp_cooldown")
        # Only the newest code is ever live.
        OTP.objects.filter(phone=user.phone, purpose=OTP.PIN_RESET, used=False).update(used=True)
        code = _otp_code()
        challenge = OTP.issue(phone=user.phone, code=code, email=user.email or "",
                              purpose=OTP.PIN_RESET)
        phone = user.phone
    # SMS ONLY: the code proves possession of the account's verified phone.
    # Sent outside the row lock, like the email code.
    try:
        delivery = send_sms(phone, f"Zitch: {code} is your PIN reset code. It expires in "
                                   f"{OTP.EXPIRY_MINUTES} minutes. Never share it.")
    except Exception:
        delivery = {"success": False}
    if not isinstance(delivery, dict) or delivery.get("success") is not True:
        OTP.objects.filter(pk=challenge.pk, used=False).update(used=True)
        return fail("We could not send your code. Please try again shortly.",
                    status=503, code="sms_unavailable")
    return ok(success=True, phone_hint=_masked_phone(phone),
              expires_in=OTP.EXPIRY_MINUTES * 60,
              message=f"We sent a code by SMS to {_masked_phone(phone)}")


def _check_pin_reset_code(user, raw_code):
    """Spend one PIN_RESET code. Returns None on a match (the code is then
    used), else the refusal. A small allowance: PIN_RESET_CODE_MAX_ATTEMPTS
    wrong codes burn it."""
    from .pin_reset import PIN_RESET_CODE_MAX_ATTEMPTS

    code = "".join(ch for ch in str(raw_code or "") if ch.isdigit())
    otp = (OTP.objects.select_for_update().filter(phone=user.phone, purpose=OTP.PIN_RESET)
           .order_by("-created", "-pk").first()) if user.phone else None
    if otp is None or otp.used:
        return fail("That code isn't valid. Request a new code.",
                    status=403, code="pin_reset_code_invalid")
    if otp.is_expired:
        OTP.objects.filter(pk=otp.pk).update(used=True)
        return fail("That code has expired. Request a new code.",
                    status=403, code="pin_reset_code_expired")
    if len(code) != 6 or not otp.verify_code(code):
        attempts = otp.attempts + 1
        burned = attempts >= PIN_RESET_CODE_MAX_ATTEMPTS
        OTP.objects.filter(pk=otp.pk).update(attempts=attempts, used=burned)
        if burned:
            log.warning("app_pin_reset_code_exhausted user=%s", user.pk)
            return fail("Too many incorrect codes. Request a new code.",
                        status=429, code="pin_reset_code_exhausted")
        left = PIN_RESET_CODE_MAX_ATTEMPTS - attempts
        return fail(f"That code isn't right. {left} attempt(s) left.",
                    status=403, code="pin_reset_code_invalid", attempts_left=left)
    if not OTP.objects.filter(pk=otp.pk, used=False).update(used=True):
        return fail("That code isn't valid. Request a new code.",
                    status=403, code="pin_reset_code_invalid")
    return None


@api
@ratelimit("set_pin", limit=10, window=300)
@require_user
def set_transaction_pin(request):
    """POST /api/set-transaction-pin/ {access_token, pin, old_pin?, password?, reset_code?}

    First-time set (onboarding) needs only the session token. REPLACING an
    already-set PIN needs either:

    * ``old_pin`` - the change-PIN path, through the PIN lockout; or
    * ``password`` AND ``reset_code`` - the forgot-PIN path. The code is sent
      by /api/pin/reset/start/ to the account's verified phone. The password
      alone is refused with ``pin_reset_code_required``: a stolen password
      already buys a session, so it must not also buy the PIN. The owner is
      emailed afterwards.
    """
    from accounts.models import transaction_pin_rejection
    from common.http import evaluate_transaction_pin

    raw_pin = request.data.get("pin") or ""
    raw_old_pin = request.data.get("old_pin") or ""
    password = request.data.get("password") or ""
    raw_reset_code = request.data.get("reset_code") or ""
    if not all(isinstance(value, str)
               for value in (raw_pin, raw_old_pin, password, raw_reset_code)):
        return fail("Enter a valid PIN", code="weak_pin")
    pin, old_pin, reset_code = raw_pin.strip(), raw_old_pin.strip(), raw_reset_code.strip()
    rejected = transaction_pin_rejection(pin)
    if rejected:
        return fail(rejected, code="weak_pin")
    reset_by_sms = False
    with db_transaction.atomic():
        user = User.objects.select_for_update().get(pk=request.user_obj.pk)
        if not user.is_active:
            return fail("Your session has expired. Please sign in again.", status=401)
        if user.transaction_pin:
            if password or reset_code:
                # Forgot-PIN: password AND a live SMS code. The code's presence is
                # checked first, so an older app that sends only the password gets
                # a clear refusal without spending a sign-in attempt.
                if not reset_code:
                    return fail("For your security, we now send a code to your phone "
                                "before you can reset your PIN. Update the app and try again.",
                                status=403, code="pin_reset_code_required")
                if not password:
                    return fail("Enter your account password to reset your PIN",
                                status=403, code="current_password_required")
                # A password guess like any sign-in: it shares the sign-in lockout.
                ok_pwd, refusal = _session_password_check(request, user, password)
                if refusal is not None:
                    return refusal
                if not ok_pwd:
                    return fail("Incorrect password", status=403, code="invalid_password")
                code_error = _check_pin_reset_code(user, reset_code)
                if code_error is not None:
                    return code_error
                reset_by_sms = True
            elif old_pin:
                # old_pin MUST go through the brute-force-protected checker
                # (lockout after PIN_MAX_ATTEMPTS) - a raw check_transaction_pin
                # here let a stolen token guess the PIN unlimited times and
                # overwrite it.
                ok_old, code, message = evaluate_transaction_pin(user, old_pin)
                if code == "pin_locked":
                    return fail(message, status=403, code="pin_locked")
                if not ok_old:
                    return fail("Enter your current PIN to change it",
                                status=403, code="current_pin_required")
            else:
                # First-time setup whose answer was lost: the app moves on when it
                # sees this code. The PIN on the account is not changed.
                return fail("Enter your current PIN to change it",
                            status=403, code="password_required")
        # set_transaction_pin also clears pin_reset_required and the whole
        # brute-force lockout (counter, deadline and escalation strikes), so a
        # legitimate reset isn't blocked by a stale lock against the PIN it just
        # replaced. Saving the named set rather than a hand-written list is what
        # keeps this in step when that method grows.
        user.set_transaction_pin(pin)
        user.save(update_fields=list(User.PIN_UPDATE_FIELDS))
        if reset_by_sms:
            # There is no post-reset hold on outbound money anywhere in the
            # codebase (the WhatsApp reset has none either); this email to the
            # verified address is the owner's alert.
            from .pin_reset import email_pin_changed_notice

            log.warning("app_pin_reset_by_password_and_sms user=%s", user.pk)
            db_transaction.on_commit(
                lambda: email_pin_changed_notice(user, channel="in the Zitch app"))
    return ok(message="Transaction PIN set")


@api
@ratelimit("verify_pin", limit=5, window=300)
@require_user
def verify_pin(request):
    """POST /api/verify-transaction-pin/ {access_token, pin} -> {success}

    Confirms the caller knows their own PIN without moving money. It exists for one
    caller: turning on biometric payment approval, which caches the PIN on-device
    behind the OS biometric ACL and replays it for every later payment. Caching an
    UNVERIFIED PIN meant a single typo auto-submitted a wrong PIN on every payment
    sheet from then on, escalating the lockout — 60 minutes, then 24 hours, across
    the app AND WhatsApp — while nothing told the customer which credential was
    wrong or that they had ever mistyped it.

    Routed through verify_transaction_pin, the same brute-force-protected checker
    every money endpoint already uses, so this is not a softer oracle than the
    payment path: a wrong guess costs an attempt and locks out identically. The
    extra ratelimit bounds it further, since unlike a payment there is no amount,
    recipient or balance to make guessing expensive.
    """
    pin_err = verify_transaction_pin(request.user_obj, request.data.get("pin"))
    if pin_err:
        return pin_err
    return ok(success=True)


def _email_change_reauth(request, user, data):
    from common.http import evaluate_transaction_pin

    password = data.get("password") or data.get("current_password") or ""
    raw_pin = data.get("transaction_pin") or data.get("pin") or ""
    if isinstance(password, str) and isinstance(raw_pin, str):
        if password:
            accepted, refusal = _session_password_check(request, user, password)
            if refusal is not None:
                return refusal
            if accepted:
                return None
        if raw_pin.strip():
            accepted, code, message = evaluate_transaction_pin(user, raw_pin.strip())
            if accepted:
                return None
            if code == "pin_locked":
                return fail(message, status=403, code=code)
    return fail("Enter your current password or transaction PIN to change your email.",
                status=403, code="reauth_required")


# The customer can edit the email from sign-up until it is verified; once it is,
# it is fixed (review, 17 Nov 2026). Receipts, alerts and password resets go to
# it, so a verified inbox is never swapped for another from inside the app.
EMAIL_LOCKED_MESSAGE = "Your email is verified, so it can't be changed."
NAME_LOCKED_MESSAGE = ("Your name is verified with your bank, so it can't be changed here. "
                       "Contact Zitch Support to correct it.")
# The operator consoles email the second sign-in code to this address
# (admin_api.views._email_code_error). The app asks only for the password before
# changing it, and the password is what that code exists to back up: moved from
# here, an operator's codes would go to whoever had learned their password.
OPERATOR_EMAIL_MESSAGE = ("This is a staff account. Its sign-in codes go to its email address, "
                          "so a super admin has to change it.")


def _name_is_verified(user) -> bool:
    """Whether a verified identity or a bank account stands behind the name."""
    from wallet.models import Wallet

    return bool(user.bvn_verified or user.nin_verified
                or Wallet.objects.filter(user_id=user.pk).exclude(account_number="").exists())


@api
@ratelimit("update_info", limit=10, window=300)
@require_user
def update_info(request):
    """POST /api/update_info/ {first_name, last_name, email, phone, access_token}

    Changing the email requires the current password (or transaction PIN), and
    drops its verified flag. Phone replacement needs a Support review until an
    authenticated replacement-number proof route is available.

    Both halves are load-bearing. password_forgot mails the reset code to whatever
    `user.email` currently holds, so without re-authentication a stolen session token
    alone bought a full takeover: swap the email, request a reset, set a new password
    — and password_reset then deletes the real owner's tokens, locking them out of
    the account they can no longer recover. That defeats the control set_password two
    functions above exists to provide.

    And an address the account has never proven must not stay marked verified: the
    KYC ladder and the phone_verified first-spend gate both read those flags, so
    keeping them would silently rest a tier on an unproven contact. Clearing them
    re-runs the ordinary OTP round-trip, which is the only thing that can restore it.

    A name-only update needs neither: it moves no trust and gates nothing.
    """
    data = request.data
    values = [data.get(field) or "" for field in ("email", "phone", "first_name", "last_name")]
    if not all(isinstance(value, str) for value in values):
        return fail("Enter valid account details")
    new_email, new_phone, first_name, last_name = (value.strip() for value in values)
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    if new_email:
        if len(new_email) > 254:
            return fail("Enter a valid email address")
        try:
            validate_email(new_email)
        except ValidationError:
            return fail("Enter a valid email address")
    if new_phone and not re.fullmatch(r"\+?[0-9]{8,15}", new_phone):
        return fail("Enter a valid phone number")
    if len(first_name) > 150 or len(last_name) > 150:
        return fail("First and last names must each be 150 characters or fewer")
    # Only validate uniqueness when the value is actually changing, so a plain
    # name update never trips on the user's own (or a legacy duplicate) value.
    # phone is unique in the DB — the pre-check turns a clash into a clean error
    # instead of a 500; email isn't unique but a clash would make sign-in (which
    # matches by email) ambiguous, so we guard it too.
    try:
        with db_transaction.atomic():
            # Authentication may have fetched this user before a KYC callback or
            # credential reset committed. Re-authenticate and edit the current
            # row; never write a full stale user over durable identity proof.
            user = User.objects.select_for_update().get(pk=request.user_obj.pk)
            if not user.is_active:
                return fail("Your session has expired. Please sign in again.", status=401)
            changing_phone = bool(new_phone and new_phone != (user.phone or ""))
            changing_email = bool(new_email and new_email.lower() != (user.email or "").lower())
            if changing_phone and User.objects.filter(phone=new_phone).exclude(pk=user.pk).exists():
                return fail("That phone number is already in use")
            if changing_phone:
                # Signup OTP deliberately cannot authenticate an established
                # account, and native KYC has no replacement-phone verifier.
                # Keep the proven phone/username and recovery access intact.
                return fail("To change your phone number, contact Zitch Support so we can verify the replacement safely.",
                            status=403, code="phone_change_unavailable")
            if changing_email and _is_operator(user):
                return fail(OPERATOR_EMAIL_MESSAGE, status=403, code="operator_email_locked")
            if changing_email and user.email_verified:
                # Fixed once verified (review, 17 Nov 2026).
                return fail(EMAIL_LOCKED_MESSAGE, status=403, code="email_locked")
            changing_name = bool((first_name and first_name != (user.first_name or ""))
                                 or (last_name and last_name != (user.last_name or "")))
            if changing_name and _name_is_verified(user):
                # The name the bank checked: recipients' name checks, statements and
                # the payer's confirmation all read it, so it is not free text once
                # an identity or bank account stands behind it. The app always
                # resends the current name, which still passes.
                return fail(NAME_LOCKED_MESSAGE, status=403, code="name_locked")
            if changing_email and User.objects.filter(email__iexact=new_email).exclude(pk=user.pk).exists():
                return fail("That email is already in use")
            if changing_email:
                error = _email_change_reauth(request, user, data)
                if error is not None:
                    return error
            fields = []
            if first_name:
                user.first_name = first_name
                fields.append("first_name")
            if last_name:
                user.last_name = last_name
                fields.append("last_name")
            if new_email:
                user.email = new_email
                fields.append("email")
                if changing_email:
                    user.email_verified = False
                    fields.append("email_verified")
            old_phone = user.phone
            if new_phone:
                user.phone = new_phone
                fields.append("phone")
                if changing_phone:
                    user.phone_verified = False
                    fields.append("phone_verified")
            if changing_email or changing_phone:
                # Retire challenges for the previous contact snapshot, including
                # reset codes that may have reached a now-retired inbox/phone.
                OTP.objects.filter(phone=old_phone, used=False).update(used=True)
                user.recompute_tier()
                fields.append("tier")
            if fields:
                user.save(update_fields=fields)
    except IntegrityError:
        # The phone constraint can race the friendly pre-check on another user.
        return fail("That phone number is already in use")
    return ok(message="Account updated",
              email_verified=user.email_verified, phone_verified=user.phone_verified)


def avatar_url(request, user) -> str:
    """Absolute URL for a user's profile photo, or '' if none set."""
    from django.core.files.storage import default_storage

    if not user.avatar:
        return ""
    return request.build_absolute_uri(default_storage.url(user.avatar))


@api
@ratelimit("avatar_upload", limit=10, window=600)
@require_user
def avatar_upload(request):
    """POST /api/profile/avatar/ {access_token, image}
    `image` is a base64 data URL (or bare base64). Stores the photo and returns
    its absolute URL. -> {success, message, avatar}
    """
    import base64
    import binascii
    import secrets
    from io import BytesIO

    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    from PIL import Image, ImageOps

    user = request.user_obj
    raw = (text_field(request.data, "image") or text_field(request.data, "avatar")).strip()
    if not raw:
        return fail("No image provided")

    if raw.startswith("data:"):
        _, _, b64 = raw.partition(",")
    else:
        b64 = raw

    try:
        blob = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        return fail("Invalid image data")
    if not blob:
        return fail("Empty image")
    if len(blob) > 3 * 1024 * 1024:
        return fail("Image too large (max 3MB)")

    # Decode the image rather than trusting a caller-controlled data-URL MIME or
    # filename. Re-encoding removes EXIF/GPS metadata, bounds decompression cost
    # and ensures object storage never serves arbitrary bytes as an image.
    try:
        with open_photo(blob) as source:
            # Shrunk first, because turning it upright makes a second copy.
            source.thumbnail((1024, 1024))
            image = ImageOps.exif_transpose(source)
            if image.mode in ("RGBA", "LA"):
                rgba = image.convert("RGBA")
                flattened = Image.new("RGB", rgba.size, "white")
                flattened.paste(rgba, mask=rgba.getchannel("A"))
                image = flattened
            elif image.mode != "RGB":
                image = image.convert("RGB")
            output = BytesIO()
            image.save(output, format="JPEG", quality=88, optimize=True)
            blob = output.getvalue()
    except PhotoTooLarge:       # a 69-byte file can claim to be 30000x30000
        return fail("Image dimensions are too large")
    except PhotosBusy:
        return fail("We're busy with other photos. Try again in a moment.", status=503)
    except (OSError, SyntaxError, ValueError):
        return fail("Invalid image data")

    # Store and persist the replacement before deleting the previous object. A
    # transient object-storage failure must not erase the user's working photo.
    previous = user.avatar
    path = default_storage.save(
        f"avatars/{user.id}-{secrets.token_hex(4)}.jpg", ContentFile(blob),
    )
    try:
        user.avatar = path
        user.save(update_fields=["avatar"])
    except Exception:
        # The database still points at the previous photo; avoid orphaning the
        # newly uploaded object if that update fails.
        default_storage.delete(path)
        raise
    if previous and previous != path:
        try:
            default_storage.delete(previous)
        except Exception:
            # The account now points at the valid replacement. Cleanup can be
            # retried later; do not turn a successful upload into a client error.
            pass
    return ok(success=True, message="Photo updated",
              avatar=avatar_url(request, user))


# --------------------------------- KYC ---------------------------------
# Partnership OTP/face completions retain their server-bound bank attempts.
# Only durable proof can mark an identity verified or supply its legal account name.
def _reserve_wallet_account(user, bvn: str = "", nin: str = "") -> None:
    """Best-effort: mint the user's dedicated funding account once KYC supplies a
    BVN/NIN. Never lets a provider hiccup fail the KYC response — it's retried on
    the next KYC action (and lazily via /api/wallet/account/)."""
    from wallet.services import ensure_reserved_account

    try:
        ensure_reserved_account(user, bvn=bvn, nin=nin)
    except Exception:  # noqa: BLE001 — reservation must never break verification
        log.warning("reserve_account_failed user=%s", user.id, exc_info=True)


def _sync_wema_tier3(user, address: dict) -> None:
    """Best-effort: lift the user's Wema NUBAN to Tier 3 at the bank (address
    verification) so its bank-side limits track the user's verified KYC. Needs only
    the address + account number (NOT BVN/NIN, which we don't retain — so the Tier-2
    face upgrade, which does require them, is intentionally not auto-synced). Never
    breaks the KYC response; a hiccup is logged and can be re-synced later."""
    from utility.providers import partnership_new_business_allowed
    if not partnership_new_business_allowed(user):
        return
    acct = getattr(getattr(user, "wallet", None), "account_number", "") or ""
    if not acct:
        return
    try:
        from utility import wema
        res = wema.upgrade_tier3(acct, address)
        if not res.get("success"):
            log.info("wema_tier3_sync_soft_fail user=%s msg=%s", user.id, res.get("message", ""))
    except Exception:  # noqa: BLE001 — a provider hiccup must never break KYC
        log.warning("wema_tier3_sync_error user=%s", user.id, exc_info=True)


_TIER_NAMES = {0: "Unverified", 1: "Verified", 2: "Enhanced", 3: "Premium"}
MAX_KYC_IMAGE_BASE64 = 2_800_000  # ~2 MiB decoded; bounds memory/PII exposure
_IDENTITY_CONFLICT_MESSAGE = (
    "This identity is already linked to another account. Contact support if this is unexpected."
)


def _identity_owned_by_another_user(user, identity_type: str, raw: str) -> bool:
    field = "bvn_hash" if identity_type == "bvn" else "nin_hash"
    return User.objects.exclude(pk=user.pk).filter(
        **{field: hash_identifier(raw)}
    ).exists()


@db_transaction.atomic
def _save_verified_identity(user, identity_type: str, raw: str,
                            source: str = IdentityProof.IDENTITY_PROVIDER_OTP,
                            provider_reference: str = "", verified_name: str = "") -> bool:
    """Atomically claim a verified BVN/NIN for exactly one Zitch user.

    The pre-check gives a clean response in the common case; the database unique
    constraint and inner savepoint close the concurrent-request race.
    """
    User.objects.select_for_update().only("pk").get(pk=user.pk)
    # A parallel contact/identity verification can complete while this request
    # is waiting. Recompute the tier from every current prerequisite, rather
    # than overwriting a newer tier from the caller's stale flags.
    user.refresh_from_db(fields=["phone_verified", "email_verified", "bvn_verified",
        "nin_verified", "bvn_hash", "nin_hash", "face_verified", "address_verified", "tier"])
    if (getattr(user, f"{identity_type}_verified") and not hmac.compare_digest(
            getattr(user, f"{identity_type}_hash"), hash_identifier(raw))):
        return False
    if _identity_owned_by_another_user(user, identity_type, raw):
        return False
    if identity_type == "bvn":
        user.set_bvn(raw)
        user.bvn_verified = True
        fields = ["bvn_hash", "bvn_last4", "bvn_verified"]
    else:
        user.set_nin(raw)
        user.nin_verified = True
        fields = ["nin_hash", "nin_last4", "nin_verified"]
    user.recompute_tier()
    try:
        with db_transaction.atomic():
            user.save(update_fields=fields + ["tier"])
            record_identity_proof(user, identity_type, raw, source=source,
                                  provider_reference=provider_reference, verified_name=verified_name)
    except IntegrityError:
        return False
    return True


def _email_verification_required(user) -> bool:
    """Chat-onboarded accounts must confirm their email in the app before any
    KYC step. The email was typed during a WhatsApp signup — one typo from being
    someone else's inbox — and an address nobody has proved control of must not
    become the recovery channel for a money account.

    It fires only when the address is still UNVERIFIED, so a signup whose email
    code round-trip succeeded passes straight through. That is now the common
    case rather than the exception: the signup Flow sends the code, and it also
    sets an app password, so these customers sign in directly instead of
    arriving through the OTP password reset this gate once leaned on."""
    # KYC ownership is proved by the Wema-registered SMS OTP or Wema face
    # biometric.  Email is an account-recovery control, not a Wema KYC factor;
    # never block BVN/NIN/face/address verification on an email code.
    #
    # This answers ONE question — "may the KYC ladder open?" — and the answer is
    # now always yes. It used to answer a second, unrelated one as well (see
    # _email_unproven_for_recovery), and collapsing it to False silently took that
    # protection with it. Keep the two apart: they are the same fact serving
    # different purposes, and only one of them was meant to be retired.
    return False


def _email_unproven_for_recovery(user) -> bool:
    """Whether this address is too unproven to be a PASSWORD-RECOVERY channel.

    Deliberately NOT the same question as _email_verification_required. That one
    asks whether to block KYC, and the answer is now always no. This one asks
    whether to send a reset code to the inbox — and for a chat-onboarded account
    it is still yes-it-is-unproven, for the reason that has not changed: the
    address was typed into a WhatsApp conversation and nobody has ever proved
    control of it. One typo and the reset code for a money account lands in a
    stranger's inbox.

    Both used to read the same predicate. When that predicate was hardcoded to
    False to open the KYC ladder, this suppression went with it and reset codes
    began going to unverified chat-typed addresses. Splitting them is what lets
    the KYC decision stand without giving that away.

    App sign-up is no different (Dec 2026): it verifies the phone, never the
    inbox, and the email is whatever the sign-up request said. A stranger who
    knew a number in mid-sign-up could put their own address there and then be
    emailed the reset code. So only a verified email is a recovery channel.

    The phone still gets the code either way, and it is the identity these
    accounts actually authenticated with — so nobody is locked out by this.
    """
    return not user.email_verified


def _email_gate(user):
    if _email_verification_required(user):
        return fail("Confirm your email address first — check Settings → Verify email.",
                    status=403)
    return None


@ratelimit("otp_send", limit=5, window=60)
@api
@require_user
def email_verify_start(request):
    """POST /api/email/verify/start/ {access_token} — email a code to the address
    on file. EMAIL ONLY, never SMS: this code proves control of the inbox, and
    delivering it to the phone would verify nothing."""
    # The address and its challenge change together, under the same user lock
    # confirmation takes. A resend cooldown must never quietly replace the
    # inbox while an older inbox's code remains live.
    with db_transaction.atomic():
        user = User.objects.select_for_update().get(pk=request.user_obj.pk)
        if not user.is_active:
            return fail("Your session has expired. Please sign in again.", status=401)
        supplied_email = request.data.get("email") or ""
        if user.email_verified:
            # A verified email is fixed (review, 17 Nov 2026): it can be edited
            # until it is verified, never after.
            if (isinstance(supplied_email, str) and supplied_email.strip()
                    and supplied_email.strip().lower() != (user.email or "").strip().lower()):
                return fail(EMAIL_LOCKED_MESSAGE, status=403, code="email_locked")
            return ok(success=True, message="Email already verified", **_kyc_state(user))
        if not isinstance(supplied_email, str):
            return fail("Enter a valid email address")
        new_email = supplied_email.strip().lower()
        if new_email:
            from django.core.exceptions import ValidationError
            from django.core.validators import validate_email

            try:
                validate_email(new_email)
            except ValidationError:
                return fail("Enter a valid email address")
            if len(new_email) > 254:
                return fail("Enter a valid email address")
            if User.objects.filter(email__iexact=new_email).exclude(pk=user.pk).exists():
                return fail("That email is already on another account")
        target = new_email or (user.email or "").strip().lower()
        if target != (user.email or "").strip().lower() and _is_operator(user):
            return fail(OPERATOR_EMAIL_MESSAGE, status=403, code="operator_email_locked")
        if not target:
            return fail("No email address on this account — include one in the request")
        if _otp_on_cooldown(user.phone, OTP.EMAIL):
            return fail("Wait a few seconds before requesting a new email code or changing the address.",
                        status=429, code="otp_cooldown")
        if target != (user.email or "").strip().lower():
            error = _email_change_reauth(request, user, request.data)
            if error is not None:
                return error
            user.email = target
            user.save(update_fields=["email"])
            OTP.objects.filter(phone=user.phone, used=False).update(used=True)
        OTP.objects.filter(phone=user.phone, purpose=OTP.EMAIL, used=False).update(used=True)
        code = _otp_code()
        challenge = OTP.issue(phone=user.phone, code=code, email=target, purpose=OTP.EMAIL)
    # Keep the external delivery call outside the database locks. Its result
    # does not authorize a different contact if another request changes it.
    try:
        delivery = send_email(target, "Confirm your email for Zitch",
                              f"Your Zitch email confirmation code is {code}",
                              html=_branded_email("Confirm your email",
                                  "Enter this code in Zitch to confirm your email address.",
                                  code=code,
                                  note="If you didn't request this, you can ignore this email."))
    except Exception:
        delivery = {"success": False}
    if (not isinstance(delivery, dict) or delivery.get("success") is not True
            or (delivery.get("mock") and mock_disabled_in_prod())):
        OTP.objects.filter(pk=challenge.pk, used=False).update(used=True)
        return fail("We could not send your email code. Please try again shortly.", status=503)
    # success=True is load-bearing, not decoration: the app advances to the code
    # screen on this flag, and ok() deliberately does not default it (a queued
    # transfer answers 200 with success LEFT OUT so it reads as "processing").
    # Dropping it here strands the customer on the email step with a 200 that the
    # app reads as a failure — and email is a Tier 1 requirement, so the whole
    # ladder stops. It has been dropped once already; leave it explicit.
    return ok(success=True, message=f"We sent a code to {target}")


@ratelimit("otp_verify", limit=20, window=60)
@api
@require_user
def email_verify_confirm(request):
    """POST /api/email/verify/confirm/ {access_token, otp} — mark the email
    verified. Filtered to purpose=EMAIL so a signup or reset code can never
    stand in for inbox control."""
    raw_code = request.data.get("otp") or ""
    if not isinstance(raw_code, str) or not raw_code.strip():
        return fail("Enter the code from the email")
    code = raw_code.strip()
    with db_transaction.atomic():
        # Consistent user -> OTP order serializes contact edits, guesses and
        # single-use consumption. Derive the tier from the current KYC flags.
        user = User.objects.select_for_update().get(pk=request.user_obj.pk)
        if not user.is_active:
            return fail("Your session has expired. Please sign in again.", status=401)
        otp = (OTP.objects.select_for_update().filter(phone=user.phone, purpose=OTP.EMAIL)
               .order_by("-created", "-pk").first())
        target = (user.email or "").strip().lower()
        if (otp is None or otp.used or otp.is_expired or not target
                or (otp.email or "").strip().lower() != target):
            return fail("Invalid or expired code. Request a new code for your current email address.",
                        status=400)
        if otp.too_many_attempts:
            return fail("Too many incorrect attempts. Request a new code.", status=429)
        if not otp.verify_code(code):
            otp.attempts += 1
            otp.save(update_fields=["attempts"])
            return fail("Invalid code", status=400)
        # The conditional claim additionally prevents a duplicate grant on
        # databases without row locks; no older challenge can reopen afterward.
        if not OTP.objects.filter(pk=otp.pk, used=False).update(used=True):
            return fail("Invalid or expired code", status=400)
        user.email_verified = True
        user.recompute_tier()
        user.save(update_fields=["email_verified", "tier"])
    return ok(success=True, message="Email verified", **_kyc_state(user))


def _repair_unbacked_wema_identity_flags(user) -> None:
    """Rehydrate identity flags from local proof rows; never clear them on a read.

    This intentionally does not depend on the live Wema switch. Rehydration reads
    only our durable proof/provisioning records and must work during pilot, simulation,
    or a temporary gateway outage; otherwise completed BVN verification is shown again.
    """
    fields = rehydrate_verified_identity_flags(user)
    if fields:
        log.info("rehydrated_wema_identity_flags user=%s fields=%s", user.id, fields)


def _kyc_state(user) -> dict:
    _repair_unbacked_wema_identity_flags(user)
    from wallet.identity import accepted_identity_pending
    from wallet.services import customer_funding_account
    from wallet.address_verification import tier3_address_capability
    from wallet.views import TIER2_FACE_UNAVAILABLE, tier2_face_available, tier2_face_pending

    funding = customer_funding_account(user)
    held = bool(funding.get("legacy_funding_review"))
    identity_processing = False if held else accepted_identity_pending(user)
    wallet = Wallet.objects.filter(user=user).only(
        "bank_tier", "account_number", "identity_upgrade_required").first()
    bank_tier = wallet.bank_tier if wallet and not held else 0
    # Surfaced so the app can offer the combined upgrade BEFORE the customer
    # types an identity that the bank will refuse. Learning this only from a
    # failed submission is what made both the app and WhatsApp ask for a number
    # they could not use.
    identity_upgrade_required = bool(
        not held and wallet and wallet.account_number and wallet.identity_upgrade_required)
    bank_limits = {
        key: (str(value) if value is not None else None)
        for key in ("single_inflow", "daily_spend", "max_balance")
        for value in [wema.bank_tier_limit(bank_tier, key)]
    }
    return {
        "identity_processing": identity_processing,
        **({"pending": True, "account_setup_state": "processing", "otp_required": False}
           if identity_processing else {}),
        "tier": user.tier,
        "tier_name": _TIER_NAMES.get(user.tier, "Unverified"),
        "transaction_limit": str(user.transaction_limit),
        # The lower of ours and the bank's own cap at the account's bank tier:
        # the amount a transfer can actually reach today.
        "daily_transfer_limit": str(
            user.daily_transfer_limit if held else _daily_transfer_reachable(user, wallet)),
        "daily_bill_limit": str(user.daily_bill_limit),
        "bvn_verified": user.bvn_verified,
        "nin_verified": user.nin_verified,
        "face_verified": user.face_verified,
        "address_verified": user.address_verified,
        # Verify Tier 2 (Account limits): what tapping it will find. "ready" = the
        # bank confirmed the details sent at sign-up, so it applies at once;
        # "processing" = still with the bank; "not_confirmed" = refused, or never
        # sent, so the customer enters NIN and face again.
        "tier2_state": tier2_claim_state(user),
        "tier2_review": user.tier2_review,
        # Verify Tier 3: "done", "processing" (sent to the bank), "not_confirmed"
        # (the bank refused it: enter the address again) or "not_sent".
        "tier3_state": tier3_claim_state(user),
        # "rejected" when the bank refused the address: the Tier 3 page then says
        # the details need review. Not shown anywhere before the customer taps Tier 3.
        "tier3_review": "rejected" if user.tier3_review == "rejected" else "",
        # Details the bank refused, for the app's "Details need review" pop-up
        # (17 Nov 2026: a refusal shows on its own; nothing else does). "at"
        # tells one refusal from the next, so a dismissed one stays dismissed.
        "details_review": _details_review(user),
        "address_verification_pending": user.address_verification_pending,
        "address_verification_state": ("verified" if user.address_verified else
                                       "pending" if user.address_verification_pending else "not_verified"),
        **tier3_address_capability(),
        "address_verification_required": True,
        # The customer's own address as given, so the Tier 3 step can show what
        # will be checked. Never marks anything verified.
        "address": user.address or "",
        # Every tier's caps, so the app's tier ladder shows the real numbers
        # instead of a copy that drifts from these tables.
        "tier_ladder": [
            {"tier": t, "name": _TIER_NAMES[t],
             "per_transfer": str(User.shown_transfer_limit(
                 t, banked=bool(wallet and wallet.account_number and not held))),
             "daily_transfer": str(User.shown_daily_transfer_limit(
                 t, banked=bool(wallet and wallet.account_number and not held))),
             "daily_bill": str(User.DAILY_BILL_LIMITS[t])}
            for t in (1, 2, 3)
        ],
        "account_provider": "partnership",
        "legacy_funding_review": held,
        "identity_upgrade_required": identity_upgrade_required,
        "id_document_verified": user.id_document_verified,
        "email": user.email or "",
        "email_verified": user.email_verified,
        "phone_verified": user.phone_verified,
        # True only for chat-onboarded accounts that haven't confirmed their
        # email in the app yet — the one state where the KYC ladder is closed.
        "email_verification_required": _email_verification_required(user),
        "large_txn_threshold": str(User.LARGE_TXN_THRESHOLD),
        # Separate from Zitch's verification/spend ladder: these are enforced by
        # Wema on the dedicated NUBAN itself.
        "bank_tier": bank_tier,
        "has_wema_account": bool(not held and wallet and wallet.account_number),
        "bank_upgrade_required": bool(not held and wallet and wallet.account_number and (
            bank_tier < 2 or not (user.tier1_identity_verified and user.face_verified)
        )),
        "bank_tier_limits": bank_limits,
        # Which rail each step runs on, so the screen renders what will ACTUALLY
        # happen rather than a fixed set of inputs. The face and address steps look
        # completely different on the bank rail — one opens the bank's own verifier,
        # the other stops asking for a document — and a screen that guesses wrong
        # either asks for a file nobody will read or hides the only working button.
        # Two different face products exist and must never share a flag:
        # - Wema hosted face is an alternative to SMS OTP for proving one BVN/NIN.
        # - Prembly live selfie is the Tier-2 biometric sent with BVN+NIN to upgrade.
        # Older app builds understand face_rail=document, which safely keeps the
        # generic Tier-2 face card on Prembly instead of mislabelling Wema identity
        # proof as a Tier-2 face pass.
        "identity_verification_provider": "wema",
        "identity_face_available": not held and wema.face_verify_live(),
        "identity_verification_methods": (["sms_otp", "wema_face"]
                                          if not held and wema.face_verify_live()
                                          else ["sms_otp"]),
        "face_rail": "document",
        # Tier 2 is one live face photo sent to the bank with this account. The
        # app captures it with its own camera module; no third-party liveness
        # SDK, and no BVN/NIN re-entry once Tier 1 is verified.
        "tier2_face_rail": "wema",
        "tier2_face_flow": "wema_selfie",
        "tier2_requires_nin": False,
        "tier2_requires_identity": True,
        # Only while the check is still worth waiting for: a sign-up check past
        # its 24 hours is "not confirmed", and the Tier 2 page then asks again.
        "tier2_face_pending": (not user.face_verified and tier2_face_pending(user)
                               and tier2_claim_state(user) == "processing"),
        "tier2_face_available": tier2_face_available(),
        "tier2_unavailable_reason": "" if tier2_face_available() else TIER2_FACE_UNAVAILABLE,
        "address_rail": "wema",
        **({key: value for key, value in funding.items()
            if key in {"provider", "has_account", "account_setup_state", "available",
                       "spending_available", "bill_payments_available", "transfers_available",
                       "can_fund", "legacy_funding_review", "message"}}
           if held or funding.get("account_setup_state") == "bank_history_review" else {}),
    }


def _kyc_image_error(value) -> str | None:
    if not isinstance(value, str) or not value:
        return "Upload a clear image"
    if len(value) > MAX_KYC_IMAGE_BASE64:
        return "Image is too large. Choose a photo under 2 MB."
    return None


@api
@require_user
def set_transaction_limit(request):
    """POST /api/limits/transaction/ {access_token, limit, pin}

    Lets a customer tighten their own per-transaction limit. `limit` is a naira
    amount, or the string "off"/"" to remove the self-limit and go back to the
    tier ceiling.

    THE LIMIT CAN ONLY GO DOWN. The tier ceiling is a KYC/compliance bound and is
    not negotiable from settings: a higher limit is earned by verifying identity,
    never by asking. So a value above the ceiling is refused rather than clamped —
    silently storing something other than what the customer typed, on the screen
    that tells them what their limit is, would be its own bug.

    The PIN is required for the same reason it guards a payment. A self-imposed
    limit is a control a thief holding a live session would want gone first, and
    raising it back to the ceiling is worth exactly as much to them as a transfer.
    It goes through the brute-force-protected checker, so this cannot be used as
    an unlimited PIN oracle.
    """
    from common.http import evaluate_transaction_pin

    user = request.user_obj
    # Not `str(value or "")`: a JSON 0 is falsy, and that turned "freeze my spending
    # at 0" into "" = remove the limit entirely.
    value = request.data.get("limit")
    raw = "" if value is None else str(value).strip().lower()
    pin = text_field(request.data, "pin").strip()

    if not user.transaction_pin:
        return fail("Set a transaction PIN first", status=403, code="no_pin")
    ok_pin, code, message = evaluate_transaction_pin(user, pin)
    if not ok_pin:
        return fail(message, status=403, code=code)

    ceiling = user.tier_transaction_limit
    if raw in ("", "off", "none", "null"):
        chosen = None
    else:
        try:
            # Commas and a naira sign are how people write an amount; rejecting
            # "50,000" as malformed would be pedantry, not validation.
            chosen = Decimal(raw.replace(",", "").replace("\u20a6", "").strip())
        except (InvalidOperation, ValueError):
            return fail("Enter the limit as a number, e.g. 50000")
        # Order matters. is_finite() first, because NaN compares False against
        # everything and Infinity would sail past a naive upper bound. The ceiling
        # next, because it is what bounds the magnitude \u2014 quantize() on something
        # like 1e9999 RAISES rather than returning a value, so it can only run
        # once the number is known to be sane. A test pins each of the three.
        if not chosen.is_finite():
            return fail("Enter the limit as a number, e.g. 50000")
        if chosen < 0:
            return fail("A limit cannot be negative")
        if chosen > ceiling:
            return fail(
                f"Your Tier {user.tier} limit is \u20a6{ceiling:,.0f} per transaction. "
                "Verify more of your identity to raise it.",
                code="above_tier_ceiling")
        if chosen != chosen.quantize(Decimal("0.01")):
            return fail("Enter the limit to at most two decimal places")

    user.self_txn_limit = chosen
    user.save(update_fields=["self_txn_limit"])
    return ok(success=True,
              message=("Limit removed \u2014 your tier limit applies" if chosen is None
                       else "Transaction limit updated"),
              **_limit_state(user))


def _daily_transfer_reachable(user, wallet) -> Decimal:
    """What the customer can really send today in total: ours, or the bank's daily
    cap on their account when that is lower. The same rule bank_spend_error
    enforces, including Tier 1 for an account whose bank tier is not read yet."""
    from utility import wema

    if wallet is None or not wallet.account_number:
        return user.daily_transfer_limit
    cap = wema.bank_tier_limit(wallet.bank_tier or 1, "daily_spend")
    return user.daily_transfer_limit if cap is None else min(user.daily_transfer_limit, cap)


def _limit_state(user) -> dict:
    """What the limits screen renders. `self_txn_limit` is null when unset, which
    the app shows as "tier default" rather than as zero — a customer who has
    frozen their own spending at 0 is a different state from one who never set a
    limit, and the two must not read the same.

    The transfer figures are the ones a payment can reach (22 Dec 2026): this page
    said ₦1,000,000 a day beside an Account limits page saying ₦100,000."""
    from wallet.models import Wallet

    wallet = Wallet.objects.filter(user=user).only("bank_tier", "account_number").first()
    daily = _daily_transfer_reachable(user, wallet)
    return {
        "tier": user.tier,
        "tier_transaction_limit": str(min(user.tier_transaction_limit, daily)),
        "self_txn_limit": None if user.self_txn_limit is None else str(user.self_txn_limit),
        "transaction_limit": str(min(user.transaction_limit, daily)),
        "daily_transfer_limit": str(daily),
        "daily_bill_limit": str(user.daily_bill_limit),
    }


@api
@require_user
def transaction_limits(request):
    """POST /api/limits/ {access_token} -> the customer's limits and their ceiling."""
    return ok(success=True, **_limit_state(request.user_obj))


#: A Tier 2 check the bank has not answered for this long is treated as not
#: confirmed: the customer is offered the NIN and face check again rather than
#: "Processing" for ever.
TIER2_REVIEW_PATIENCE = timedelta(hours=24)
#: The same for a Tier 3 address check: five days, then "not confirmed" and the
#: customer may send the address again.
TIER3_REVIEW_PATIENCE = timedelta(days=5)


def apply_confirmed_tier(user, tier: int) -> int:
    """The customer asked for a tier the bank already confirmed (Verify on
    Account limits, or Upgrade in the chat): lift the sign-up hold and recompute.
    Returns the tier the account is on now, which can still be lower when Tier 1
    is unfinished (a verified phone and BVN or NIN come first)."""
    with db_transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        locked.tier_cap = max(locked.tier_cap, tier)
        locked.recompute_tier()
        locked.save(update_fields=["tier_cap", "tier"])
    user.refresh_from_db()
    log.info("kyc_tier_claimed user=%s wanted=%s tier=%s", user.pk, tier, user.tier)
    return user.tier


NEEDS_TIER1 = "Finish Tier 1 first: verify your phone number and BVN."


def tier2_claim_state(user) -> str:
    """Where Tier 2 stands for Verify Tier 2: done, ready, processing or not_confirmed."""
    from wallet.views import tier2_face_pending

    if user.tier >= 2:
        return "done"
    if user.tier1_identity_verified and user.face_verified:
        return "ready"
    if user.tier2_review == "rejected":
        return "not_confirmed"
    if user.tier2_review == "pending" or tier2_face_pending(user):
        at = user.tier2_review_at
        if at and timezone.now() - at > TIER2_REVIEW_PATIENCE:
            return "not_confirmed"
        return "processing"
    return "not_confirmed"


def tier3_claim_state(user) -> str:
    """Where Tier 3 stands. An address is verified by Wema's address webhook,
    which ties the result to this account and request (wallet.wema_callbacks);
    the bank's account status alone never makes it "ready". A "ready" address
    applies when the customer taps Tier 3."""
    if user.tier >= 3:
        return "done"
    if user.address_verified:
        return "ready"
    if user.tier3_review == "rejected":
        return "not_confirmed"
    if user.address_verification_pending or user.tier3_review == "pending":
        if _tier3_review_expired(user):
            return "not_confirmed"
        return "processing"
    return "not_sent"


def _details_review(user) -> list:
    """The tiers whose details the bank refused, still below that tier."""
    rows = []
    for tier, state, at in ((2, user.tier2_review, user.tier2_review_at),
                            (3, user.tier3_review, user.tier3_review_at)):
        if state == "rejected" and user.tier < tier:
            rows.append({"tier": tier, "at": at.isoformat() if at else ""})
    return rows


def _tier3_review_expired(user) -> bool:
    """A Tier 3 address check the bank has not answered within five days. One
    the bank's webhook already passed never expires: it is waiting only for the
    bank's own record to show Tier 3, and sending the address again would be wrong."""
    from wallet.wema_callbacks import TIER3_BANK_OK

    if user.tier3_review == TIER3_BANK_OK:
        return False
    at = user.tier3_review_at or user.address_verification_requested_at
    return bool(at and timezone.now() - at > TIER3_REVIEW_PATIENCE)


@api
@ratelimit("kyc_claim_tier", limit=20, window=600)
@require_user
def kyc_claim_tier(request):
    """POST /api/kyc/claim/ {access_token, tier: 2|3}
    -> {success, state: upgraded|processing|needs_review|not_confirmed|needs_tier1|needs_tier2, ...kyc state}

    The customer taps Tier 2 or Tier 3 (Account limits, or the identity screen).
    Zitch's own limiter (17 Nov 2026): sign-up sends the details to the bank in
    the background and nothing is shown until this tap. Then: a tier the bank
    confirmed applies now ("upgraded"); one it is still checking is "processing";
    details the bank refused are "needs_review" (the app's "Details need review"
    pop-up); and none sent, or no answer in time, is "not_confirmed" (enter them
    on the Tier 2 or Tier 3 page). Nothing new is sent to the bank: a pending
    check is only read back.
    """
    from wallet.address_verification import refresh_address_verification
    from wallet.views import confirm_wema_tier2, _TIER2_PENDING_KEY

    user = request.user_obj
    try:
        wanted = int(request.data.get("tier"))
    except (TypeError, ValueError, OverflowError):
        return fail("Choose Tier 2 or Tier 3", code="tier_required")
    if wanted not in (2, 3):
        return fail("Choose Tier 2 or Tier 3", code="tier_required")

    if wanted == 3:
        state3 = tier3_claim_state(user)
        if state3 == "processing":
            # A webhook-passed address whose bank record has caught up finishes here.
            refresh_address_verification(user)
            user.refresh_from_db()
            state3 = tier3_claim_state(user)
        if state3 == "ready" and user.tier >= 2:
            # The bank verified the address (its webhook): the tap lifts the cap.
            apply_confirmed_tier(user, 3)
            state3 = tier3_claim_state(user)
        if state3 == "done":
            return ok(success=True, state="upgraded", **_kyc_state(user))
        if state3 == "processing":
            return ok(success=True, state="processing", **_kyc_state(user))
        if state3 == "not_confirmed":
            refused = user.tier3_review == "rejected"
            return ok(success=True, state="needs_review" if refused else "not_confirmed",
                      **_kyc_state(user))
        if user.tier < 2:
            return ok(success=True, state="needs_tier2",
                      message="Verify Tier 2 first.", **_kyc_state(user))
        # Nothing sent yet: the customer enters the address on the Tier 3 page.
        return ok(success=True, state="not_confirmed", **_kyc_state(user))

    if user.tier >= 2:
        return ok(success=True, state="upgraded", **_kyc_state(user))
    state = tier2_claim_state(user)
    if state == "processing":
        # Read the bank's answer back; nothing is submitted again.
        marker = cache.get(_TIER2_PENDING_KEY.format(user.pk))
        hashed = {k: v for k, v in marker.items() if k in ("bvn", "nin")} if isinstance(marker, dict) else {}
        confirm_wema_tier2(user, hashed=hashed)
        user.refresh_from_db()
        state = tier2_claim_state(user)
    if state == "ready":
        if apply_confirmed_tier(user, 2) < 2:
            # Confirmed by the bank, but Tier 1 is unfinished: never report an
            # upgrade the account did not get.
            return ok(success=True, state="needs_tier1", message=NEEDS_TIER1, **_kyc_state(user))
        return ok(success=True, state="upgraded", **_kyc_state(user))
    if state == "done":
        return ok(success=True, state="upgraded", **_kyc_state(user))
    if state == "not_confirmed" and user.tier2_review == "rejected":
        return ok(success=True, state="needs_review", **_kyc_state(user))
    return ok(success=True, state=state, **_kyc_state(user))


@api
@ratelimit("kyc_status", limit=300, window=600)
@require_user
def kyc_status(request):
    """POST /api/kyc/status/ {access_token} -> tier + verification flags"""
    from wallet.views import refresh_tier2_face

    refresh_tier2_face(request.user_obj)
    # Reload retained address state without treating bank account status as
    # proof for a submitted address. Keep _kyc_state free of provider I/O;
    # callers also use it while holding user/action locks.
    if request.user_obj.address_verification_pending:
        from wallet.address_verification import refresh_address_verification
        refresh_address_verification(request.user_obj)
    return ok(success=True, **_kyc_state(request.user_obj))


def _simulate_provision_account(user) -> str:
    """Provision a mock NUBAN for a test user the way the OTP flow does in simulation:
    get_account_details returns a demo account when WEMA_SIMULATION is on. Idempotent —
    returns the existing number untouched, or the freshly minted one ('' on a
    miss/conflict)."""
    wallet = get_or_create_wallet(user)
    if wallet.account_number:
        return wallet.account_number
    acct = wema.get_account_details(user.phone or "", bvn=True)
    num = (acct.get("account_number") or "").strip()
    if not num or Wallet.objects.filter(account_number=num).exclude(pk=wallet.pk).exists():
        return wallet.account_number
    wallet.account_number = num
    wallet.account_name = acct.get("account_name") or (user.get_full_name() or "").strip() or "ZITCH USER"
    wallet.bank_name = acct.get("bank_name") or "Wema Bank"
    wallet.account_reference = wema_account_reference(user)
    try:
        wallet.save(update_fields=["account_number", "account_name", "bank_name",
                                   "account_reference", "updated"])
    except IntegrityError:
        return wallet.account_number
    wema.lift_debit_restriction(num, bvn=True)  # mock-lifts the PND hold in simulation
    return num


def apply_simulated_kyc(user, tier: int = 3) -> tuple[str, dict]:
    """Apply test-only KYC to one already-authenticated user.

    Shared by the token-protected HTTP endpoint and the WhatsApp simulation
    command. The caller still owns its authentication gate; this helper owns
    the simulation-only invariant and the single implementation of the state
    change. No real BVN or NIN is stored.
    """
    if not wema.wema_simulation():
        raise ValueError("Simulation is disabled")
    if tier not in (1, 2, 3):
        raise ValueError("tier must be 1, 2, or 3")

    # Set the flags recompute_tier() derives the tier from (see User.recompute_tier):
    # tier 1 = either identity, tier 2 = both identities + face, tier 3 += address. Deterministic,
    # namespaced hashes populate audit/support fields without inventing real IDs.
    # Namespace simulation hashes away from the real 11-digit identity domain, so
    # a test customer can never collide with a legitimate BVN/NIN by chance.
    user.bvn_hash = hash_identifier(f"simulation:bvn:{user.id}")
    user.bvn_last4 = f"{user.id:04d}"[-4:]
    user.nin_hash = hash_identifier(f"simulation:nin:{user.id}")
    user.nin_last4 = f"{user.id:04d}"[-4:]
    user.email_verified = True
    user.phone_verified = True
    user.bvn_verified = True
    user.nin_verified = True
    user.face_verified = tier >= 2
    user.address_verified = tier >= 3
    user.id_document_verified = tier >= 3
    user.recompute_tier()
    # Persist the contact flags too. The old endpoint assigned them in memory but
    # omitted them from update_fields, so an unverified test account could appear
    # verified in the response and revert on the next request.
    user.save(update_fields=["bvn_hash", "bvn_last4", "nin_hash", "nin_last4",
                             "email_verified", "phone_verified",
                             "bvn_verified", "nin_verified", "face_verified",
                             "address_verified", "id_document_verified", "tier"])

    account_number = _simulate_provision_account(user)
    log.warning("simulate_kyc_used phone=%s tier=%s account=%s — simulation is enabled; "
                "disable WEMA_SIMULATION before go-live",
                mask_pii(user.phone or ""), user.tier, mask_pii(account_number))
    return account_number, _kyc_state(user)


@api
@ratelimit("simulate_kyc", limit=30, window=60)
def simulate_kyc(request):
    """POST /api/dev/simulate-kyc/ {token, phone, tier?} -> {success, ...kyc, account_number}

    TEST-ONLY. Marks a test user KYC-verified to the requested tier (default 3) and
    provisions a mock NUBAN, so the app's KYC-gated features — tiers, virtual account,
    higher limits — can be walked without real identity data or deliverable ownership
    OTPs. Same three-gate lockdown as /api/dev/simulate-deposit/ (and the SAME token),
    ALL required:

      1. WEMA_SIMULATION on (else 404 — cannot exist on a live-money deploy).
      2. SIMULATE_DEPOSIT_TOKEN set and matching (constant-time compare).
      3. tier in 1..3 for an existing user.

    Every use is logged loudly; wema_preflight HARD-FAILS while the token is set.
    Remove SIMULATE_DEPOSIT_TOKEN before go-live.
    """
    # Gate 1 — simulation only. 404 so a live deploy gives no hint the route exists.
    if not wema.wema_simulation():
        return fail("Not found", status=404)
    # Gate 2 — shared-secret token (the same one that gates simulate-deposit).
    configured = settings.SIMULATE_DEPOSIT_TOKEN
    supplied = (request.data.get("token") or "").strip()
    if not configured or not hmac.compare_digest(supplied, configured):
        return fail("Forbidden", status=403)
    # Gate 3 — target user + tier.
    phone = (request.data.get("phone") or "").strip()
    if not phone:
        return fail("phone is required")
    try:
        tier = int(request.data.get("tier", 3))
    except (TypeError, ValueError):
        return fail("tier must be 1, 2, or 3")
    if tier not in (1, 2, 3):
        return fail("tier must be 1, 2, or 3")
    user = User.objects.filter(phone=phone).first()
    if user is None:
        return fail("No user with that phone", status=404)

    account_number, state = apply_simulated_kyc(user, tier)
    return ok(success=True, account_number=account_number,
              message="Simulated KYC applied", **state)


_KYC_BVN_TTL = 600  # seconds an unconfirmed BVN code stays valid
_KYC_BVN_MAX_ATTEMPTS = 5  # wrong OTP guesses before the pending code is burned


def _pending_identity_fernet():
    """Short-lived encryption for a BVN/NIN awaiting its ownership OTP.

    The user model deliberately retains only keyed hashes and last-four digits.
    A raw value is needed once, after the OTP, to atomically claim that hash and
    provision the bank account. Keep it encrypted in the shared cache for ten
    minutes instead of placing plaintext identity data in Redis.
    """
    from cryptography.fernet import Fernet

    digest = hashlib.sha256(
        b"zitch-pending-identity-v1\0" + settings.SECRET_KEY.encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _pending_identity_encrypt(kind: str, raw: str) -> str:
    return _pending_identity_fernet().encrypt(f"{kind}:{raw}".encode()).decode()


def _pending_identity_decrypt(kind: str, token: str) -> str:
    from cryptography.fernet import InvalidToken

    try:
        clear = _pending_identity_fernet().decrypt(
            (token or "").encode(), ttl=_KYC_BVN_TTL).decode()
    except (InvalidToken, UnicodeDecodeError):
        return ""
    prefix = f"{kind}:"
    return clear[len(prefix):] if clear.startswith(prefix) else ""


def _start_identity_ownership_challenge(user, kind: str, raw: str, result: dict, *, challenge_key=None):
    """Send an ownership OTP without weakening live identity proof.

    Prembly can additionally deliver the same code to its verified record email.
    Email never substitutes for mandatory SMS acceptance, and account-profile
    contacts are never used as live identity ownership destinations.
    """
    from common.phones import normalize_nigerian_mobile
    from utility.providers import _record_email, identity_otp_delivery_payload

    prembly = (kyc_provider() == "prembly" or result.get("provider") == "prembly")
    require_real_delivery = prembly or _delivery_must_be_real()
    if result.get("success") is not True or (result.get("mock") and require_real_delivery):
        return fail("Identity verification is temporarily unavailable.", status=503,
                    code="identity_phone_unavailable")
    simulated = bool(result.get("mock") and not mock_disabled_in_prod())
    destination = user.phone if simulated else result.get("phone")
    if not normalize_nigerian_mobile(destination):
        return fail(
            f"The identity provider did not return a phone for this {kind.upper()}. "
            "Please contact support for review.",
            status=503,
            code="identity_phone_unavailable",
        )

    destination = destination.strip()
    sms_possible = sms_live() or not require_real_delivery
    if not sms_possible:
        return fail("Identity verification is temporarily unavailable.", status=503)

    code = _otp_code()
    message = (f"Zitch: {code} is your {kind.upper()} verification code. "
               "It expires in 10 minutes. Never share it.")
    sms_result = send_sms(destination, message)
    if (not isinstance(sms_result, dict) or sms_result.get("success") is not True
            or (require_real_delivery and sms_result.get("mock"))):
        return fail("We could not deliver the verification code. Please try again.", status=503)

    delivery = {"delivery": f"registered phone •••••{destination[-4:]}"}
    if prembly:
        email = _record_email(result)
        email_status = "not_available"
        if email:
            email_status = "unavailable"
            if email_live():
                try:
                    email_result = send_email(email, f"Your Zitch {kind.upper()} verification code",
                                              message, timeout=5,
                                              html=_branded_email(
                                                  f"Verify your {kind.upper()}",
                                                  "Enter this code in Zitch to verify your identity.",
                                                  code=code,
                                                  note="This code expires in 10 minutes. Never share it."))
                    email_status = ("accepted" if isinstance(email_result, dict)
                                    and email_result.get("success") is True
                                    and not email_result.get("mock") else "failed")
                except Exception as exc:  # email is supplementary; keep accepted SMS usable
                    log.warning("identity_email_delivery_failed error_type=%s", type(exc).__name__)
                    email_status = "failed"
        delivery = identity_otp_delivery_payload(destination, email=email, email_status=email_status)

    cache.set(
        challenge_key or f"kyc_identity:{kind}:{user.id}",
        {
            "code_hash": OTP.hash_code(code),
            "identity": _pending_identity_encrypt(kind, raw),
            "verified_name": _pending_identity_encrypt("name", " ".join(
                str(result.get(field) or "").strip() for field in ("first_name", "middle_name", "last_name")
            ).strip()) if not simulated else "",
            "attempts": 0,
            "expires_at": timezone.now().timestamp() + _KYC_BVN_TTL,
        },
        _KYC_BVN_TTL,
    )
    return ok(success=True, otp_required=True, **delivery,
              identity_verification_provider="prembly",
              message=f"We sent a verification code to your {delivery['delivery']}.")

@db_transaction.atomic
def _confirm_identity_ownership_challenge(user, kind: str, otp: str, *, challenge_key=None, consume=True):
    if not isinstance(otp, str) or not re.fullmatch(r"[0-9]{6}", otp.strip()):
        return None, fail("Enter the six-digit verification code.", status=400)
    otp = otp.strip()
    # The shared cache's get/set operations are not a compare-and-swap. The
    # customer row serializes parallel confirmations so wrong attempts are not
    # lost and a consumed code cannot be returned to two requests.
    User.objects.select_for_update().only("pk").get(pk=user.pk)
    cache_key = challenge_key or f"kyc_identity:{kind}:{user.id}"
    pending = cache.get(cache_key)
    if not pending:
        return None, fail(f"Your code expired — start {kind.upper()} verification again", status=400)
    remaining = int(pending.get("expires_at", timezone.now().timestamp() + _KYC_BVN_TTL)
                    - timezone.now().timestamp())
    if remaining <= 0:
        cache.delete(cache_key)
        return None, fail(f"Your code expired — start {kind.upper()} verification again", status=400)
    if not hmac.compare_digest(pending.get("code_hash", ""), OTP.hash_code(otp)):
        attempts = int(pending.get("attempts", 0)) + 1
        if attempts >= _KYC_BVN_MAX_ATTEMPTS:
            cache.delete(cache_key)
            return None, fail("Too many incorrect attempts — start verification again",
                              status=429, code="too_many_attempts")
        pending["attempts"] = attempts
        cache.set(cache_key, pending, remaining)
        return None, fail(
            f"Incorrect code. {_KYC_BVN_MAX_ATTEMPTS - attempts} attempt(s) left.",
            status=400,
        )
    raw = _pending_identity_decrypt(kind, pending.get("identity", ""))
    user._provider_verified_name = _pending_identity_decrypt("name", pending.get("verified_name", ""))
    if consume:
        cache.delete(cache_key)
    if not raw:
        return None, fail("This verification could not be recovered. Please start again.", status=400)
    return raw, None


def _use_wema_identity_flow(user=None) -> bool:
    from utility.providers import partnership_new_business_allowed
    if not partnership_new_business_allowed(user):
        return False
    # Unconfigured local tests retain their offline identity fixture. Configured,
    # simulated and production deployments all use the ownership-bound bank flow.
    return (kyc_provider() == "wema" and
            (wema.wema_live() or wema.wema_simulation() or mock_disabled_in_prod()))


def _partnership_identity_gate(user):
    """Historical funding holds cannot select a different identity/account rail."""
    from wallet.partnership import REVIEW_MESSAGE, partnership_allowed
    if not partnership_allowed(user):
        return fail(REVIEW_MESSAGE, status=409, code="legacy_funding_review",
                    account_provider="partnership", legacy_funding_review=True,
                    account_setup_state="legacy_funding_review")
    return None


def _lookup_identity(user, kind: str, raw: str) -> dict:
    """Offline identity fixtures; configured deployments use the bank OTP flow."""
    if kind == "bvn":
        return verify_bvn(raw, name=user.get_full_name() or "", mobile=user.phone or "")
    return verify_nin(raw, name=user.get_full_name() or "")


def _start_bank_identity(request, kind):
    from wallet.views import start_wema_identity

    raw = request.data.get(kind)
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{11}", raw.strip()):
        return fail(f"Enter your 11-digit {kind.upper()}")
    user, raw = request.user_obj, raw.strip()
    if (getattr(user, f"{kind}_verified") and get_or_create_wallet(user).account_number
            and hmac.compare_digest(hash_identifier(raw), getattr(user, f"{kind}_hash") or "")):
        # The answer to an earlier code was lost on its way to the app.
        return ok(success=True, already=True, message=f"Your {kind.upper()} is already verified.",
                  **_kyc_state(user))
    response = start_wema_identity(user, **{kind: raw})
    body = json.loads(response.content)
    if body.get("reused") and body.get("tracking_id"):
        # The earlier request is still open: the bank sends nothing unless asked.
        from whatsapp.router import bank_resend

        bank_resend(user, body["tracking_id"], bvn=kind == "bvn")
    return response


def _confirm_bank_identity(request, kind):
    from wallet.views import complete_wema_provisioning

    user = request.user_obj
    tracking = request.data.get("tracking_id")
    otp = request.data.get("otp")
    if not isinstance(tracking, str) or not isinstance(otp, str):
        return fail("Enter the bank verification code and tracking reference", status=400)
    tracking, otp = tracking.strip(), otp.strip()
    # The route's identity kind is a further constraint, never a replacement for
    # the server-bound attempt or the authenticated session owner.
    if not WemaProvisioningAttempt.objects.filter(
            user=user, tracking_id=tracking, identity_type=kind,
            status=WemaProvisioningAttempt.PENDING).exists():
        if getattr(user, f"{kind}_verified") and WemaProvisioningAttempt.objects.filter(
                user=user, tracking_id=tracking, identity_type=kind,
                status=WemaProvisioningAttempt.VERIFIED).exists():
            # This code already worked; its answer was lost on its way to the app.
            return ok(success=True, already=True, message=f"Your {kind.upper()} is verified.",
                      **_kyc_state(user))
        return fail("This verification request has expired. Start account setup again.", status=400)
    payload, status = complete_wema_provisioning(user, otp, tracking)
    if payload.get("success"):
        payload.update(_kyc_state(user))
    return JsonResponse(payload, status=status)


@api
@ratelimit("kyc_bvn_start", limit=5, window=300)
@require_user
def kyc_bvn_start(request):
    """POST /api/kyc/bvn/start {access_token, bvn}

    Name-matches the BVN, then sends a registered-phone OTP that proves
    ownership before saving identity proof. The server selects the provider.
    """
    user = request.user_obj
    gate = _email_gate(user) or _partnership_identity_gate(user)
    if gate:
        return gate
    if _use_wema_identity_flow(user):
        return _start_bank_identity(request, "bvn")
    bvn = request.data.get("bvn")
    if not isinstance(bvn, str) or not re.fullmatch(r"[0-9]{11}", bvn.strip()):
        return fail("Enter your 11-digit BVN")
    bvn = bvn.strip()
    if _identity_owned_by_another_user(user, "bvn", bvn):
        return fail(_IDENTITY_CONFLICT_MESSAGE, status=409)
    result = _lookup_identity(user, "bvn", bvn)
    if not result.get("success"):
        return fail(result.get("message", "BVN verification failed"), status=400)
    return _start_identity_ownership_challenge(user, "bvn", bvn, result)


@api
@ratelimit("kyc_bvn_confirm", limit=20, window=300)
@require_user
def kyc_bvn_confirm(request):
    """POST /api/kyc/bvn/confirm {access_token, otp} — confirm the BVN code and
    mark the BVN verified."""
    user = request.user_obj
    gate = _email_gate(user) or _partnership_identity_gate(user)
    if gate:
        return gate
    if request.data.get("tracking_id") or _use_wema_identity_flow(user):
        return _confirm_bank_identity(request, "bvn")
    bvn, error = _confirm_identity_ownership_challenge(
        user, "bvn", request.data.get("otp")
    )
    if error:
        return error
    if not _save_verified_identity(user, "bvn", bvn, verified_name=getattr(user, "_provider_verified_name", "")):
        return fail(_IDENTITY_CONFLICT_MESSAGE, status=409)
    _reserve_wallet_account(user, bvn=bvn)
    return ok(success=True, message="BVN verified", **_kyc_state(user))


@api
@ratelimit("kyc_bvn", limit=5, window=300)
@require_user
def kyc_bvn(request):
    """POST /api/kyc/bvn/ {access_token, bvn} -> verifies BVN, recomputes tier"""
    user = request.user_obj
    gate = _email_gate(user) or _partnership_identity_gate(user)
    if gate:
        return gate
    if _use_wema_identity_flow(user):
        return _start_bank_identity(request, "bvn")
    if mock_disabled_in_prod():
        return fail(
            "BVN ownership requires a verification code. Update the app and use the BVN verification flow.",
            status=409,
            code="ownership_challenge_required",
        )
    bvn = request.data.get("bvn")
    if not isinstance(bvn, str) or not re.fullmatch(r"[0-9]{11}", bvn.strip()):
        return fail("Enter your 11-digit BVN")
    bvn = bvn.strip()
    if _identity_owned_by_another_user(user, "bvn", bvn):
        return fail(_IDENTITY_CONFLICT_MESSAGE, status=409)
    result = _lookup_identity(user, "bvn", bvn)
    if not result.get("success"):
        return fail(result.get("message", "BVN verification failed"), status=400)
    if not _save_verified_identity(user, "bvn", bvn):
        return fail(_IDENTITY_CONFLICT_MESSAGE, status=409)
    _reserve_wallet_account(user, bvn=bvn)
    return ok(success=True, message="BVN verified", **_kyc_state(user))


@api
@ratelimit("kyc_nin", limit=5, window=300)
@require_user
def kyc_nin(request):
    """POST /api/kyc/nin/ {access_token, nin} -> verifies NIN, recomputes tier"""
    user = request.user_obj
    gate = _email_gate(user) or _partnership_identity_gate(user)
    if gate:
        return gate
    if _use_wema_identity_flow(user):
        return _start_bank_identity(request, "nin")
    nin = request.data.get("nin")
    if not isinstance(nin, str) or not re.fullmatch(r"[0-9]{11}", nin.strip()):
        return fail("Enter your 11-digit NIN")
    nin = nin.strip()
    if _identity_owned_by_another_user(user, "nin", nin):
        return fail(_IDENTITY_CONFLICT_MESSAGE, status=409)
    # Pass the account name so a NIN that demonstrably belongs to someone else is
    # rejected (mirrors kyc_bvn) — otherwise any valid NIN would lift the tier.
    result = _lookup_identity(user, "nin", nin)
    if not result.get("success"):
        return fail(result.get("message", "NIN verification failed"), status=400)
    # The redesigned flow also uploads the NIN slip/ID image; verify it when sent.
    image = request.data.get("nin_image") or ""
    if image:
        image_error = _kyc_image_error(image)
        if image_error:
            return fail(image_error)
        doc = kyc_verify_nin_document(image)
        if not doc.get("success"):
            return fail(doc.get("message", "Couldn't verify your NIN document"), status=400)
    # Keep the fast mock path only for local/test suites. A production deploy —
    # including the explicit simulation environment — exercises the same OTP
    # state machine as live KYC, with the destination policy above.
    if not settings.DEBUG and not getattr(settings, "TESTING", False):
        return _start_identity_ownership_challenge(user, "nin", nin, result)
    if not _save_verified_identity(user, "nin", nin, verified_name=getattr(user, "_provider_verified_name", "")):
        return fail(_IDENTITY_CONFLICT_MESSAGE, status=409)
    _reserve_wallet_account(user, nin=nin)
    return ok(success=True, message="NIN verified", **_kyc_state(user))


@api
@ratelimit("kyc_nin_confirm", limit=20, window=300)
@require_user
def kyc_nin_confirm(request):
    """Confirm control of the phone registered against the NIN."""
    user = request.user_obj
    gate = _email_gate(user) or _partnership_identity_gate(user)
    if gate:
        return gate
    if request.data.get("tracking_id") or _use_wema_identity_flow(user):
        return _confirm_bank_identity(request, "nin")
    nin, error = _confirm_identity_ownership_challenge(
        user, "nin", request.data.get("otp")
    )
    if error:
        return error
    if not _save_verified_identity(user, "nin", nin, verified_name=getattr(user, "_provider_verified_name", "")):
        return fail(_IDENTITY_CONFLICT_MESSAGE, status=409)
    _reserve_wallet_account(user, nin=nin)
    return ok(success=True, message="NIN verified", **_kyc_state(user))


FACE_SESSION_TTL_MINUTES = 20


def face_identity_error(user, identity_type: str, raw: str) -> str:
    """Why this identity may NOT open a face session for this user, or "".

    Wema's hosted face flow is itself an ownership proof for a BVN/NIN, so an
    unverified identity is allowed. What it may never do is replace a different
    identity of the same type that this Zitch account has already proved. Global
    uniqueness is checked separately before the session is created and again in the
    callback transaction.
    """
    if not getattr(user, f"{identity_type}_verified", False):
        return ""
    stored = getattr(user, f"{identity_type}_hash", "") or ""
    if not stored or not hmac.compare_digest(hash_identifier(raw), stored):
        return (f"That {identity_type.upper()} isn't the one on this account. "
                f"Enter the {identity_type.upper()} you verified.")
    return ""


def _face_callback_url(state: str) -> str:
    """The absolute URL ALAT POSTs the face-check result to.

    Carries the per-session state and NOTHING ELSE. It deliberately does not carry
    WEMA_CALLBACK_TOKEN, even though every other bank callback does, because this URL
    is not a server-to-server secret: it is handed to the customer, rendered in a
    WebView address bar and WhatsApp's in-app browser, passed through Meta as a CTA
    target, and logged by ALAT's own web app. The token guards the payout
    AUTHORISATION endpoint, so putting it here published the secret that decides
    whether a transfer may proceed — to every customer who verified their face.

    The state is 32 bytes of CSPRNG, single-use and bound to one user, which is the
    right shape for a value that must appear in a URL somebody can read.

    The state rides in the QUERY STRING, not the path, so the part ALAT registers is
    constant. They whitelist cb_uri values at their end, and an exact-match whitelist
    cannot accept a URL whose last path segment changes every session — it would admit
    one customer once and reject every one after. `/webhooks/wema/face` is the same
    string forever; only `?s=` moves. The old path form is still routed for sessions
    opened before this shipped.
    """
    base = (settings.ZITCH_LINKS.get("API_BASE", "") or "").rstrip("/")
    callback = f"{base}/webhooks/wema/face"
    if wema.face_cb_mode() == "registered":
        return callback
    return f"{callback}?{urlencode({'s': state})}"


@api
@ratelimit("kyc_face_start", limit=10, window=600)
@require_user
def kyc_face_start(request):
    """POST /api/kyc/face/start/ {access_token, bvn|nin, prefer_face?} -> {url, session}

    Opens ALAT's hosted face-biometric ownership check. This is an alternative to
    Wallet Service SMS OTP for proving one BVN/NIN and creating Tier 1; it is not the
    Prembly live-selfie requirement for a Tier-2 account upgrade.

    The BVN/NIN is used to build the URL and then discarded — only its keyed hash is
    kept on the session, which is what the bank's callback is later matched against.

    `prefer_face` is the caller saying "I am asking for the face route ON PURPOSE",
    and it exists because the answer below for an identity with a live OTP attempt
    is "enter the code Wema already sent". That is the right DEFAULT — the code is
    usually in the customer's hand and re-proving the same identity twice is waste
    — but it is the wrong answer to the one person who needs this endpoint most:
    someone whose code never arrived. The code goes to the line registered against
    the BVN/NIN, which is very often not the phone they are holding, so "we already
    sent it" is not help, it is the dead end restated. With this flag the pending
    attempt is left alive (either proof creates the same account, whichever the
    bank returns first) and a real face session is opened instead.
    """
    from utility.providers import partnership_new_business_allowed
    user = request.user_obj
    if not partnership_new_business_allowed(user):
        return (_partnership_identity_gate(user) or
                fail("Identity verification is temporarily unavailable.", status=503,
                     code="identity_verification_unavailable"))
    gate = _email_gate(user)
    if gate:
        return gate
    from wallet.identity import accepted_identity_pending
    from wallet.account_recovery import active_account_recovery, start_recovery_session
    has_account = Wallet.objects.filter(user=user).exclude(account_number="").exists()
    if (accepted_identity_pending(user)
            or not has_account and WemaProvisioningAttempt.objects.filter(
                user=user, status=WemaProvisioningAttempt.PENDING,
                otp_verified_at__isnull=False).exists()):
        return JsonResponse({**_kyc_state(user), "success": True, "status": "processing",
                             "pending": True, "otp_required": False, "account_setup_state": "processing",
                             "message": "Your identity check is accepted. Your bank account is still being prepared."}, status=202)
    recovery = active_account_recovery(user)
    if (not has_account and recovery is None
            and WemaFaceSession.objects.filter(user=user, status=WemaFaceSession.VERIFIED).exists()):
        return fail("Your identity check is complete, but your funding account needs review. "
                    "Please do not repeat verification.", status=409,
                    code="account_issuance_review", account_setup_state="review_required")
    bvn, nin = request.data.get("bvn") or "", request.data.get("nin") or ""
    if not isinstance(bvn, str) or not isinstance(nin, str):
        return fail("Enter your 11-digit BVN or NIN")
    bvn, nin = bvn.strip(), nin.strip()
    if bvn and nin:
        return fail("Choose BVN or NIN for this identity check.")
    prefer_face = str(request.data.get("prefer_face") or "").strip().lower() in ("1", "true", "yes", "on")
    # NO blanket "BVN already verified -> 409" here, deliberately.
    #
    # A guard like that reads as obviously right and is not: it made every branch
    # below unreachable for a BVN. Those branches are what answer the case that
    # actually matters — an identity that IS verified but whose NUBAN never
    # landed (a provisioning callback we missed, a cleared test account, a
    # half-finished setup). They hand back the existing account, or the pending
    # OTP attempt, or reconnect the account from the bank, and only open a fresh
    # face session when there is genuinely nothing to recover. Short-circuiting
    # to 409 put those customers back in the dead end that work was done to
    # remove, and left the face route — the ONLY way such a user gets an account
    # — permanently closed to them.
    #
    # Repeated face checks are still refused, just further down and with a useful
    # answer: a verified identity with an account returns 200 `already=True`
    # without opening a session, and a DIFFERENT identity is refused outright by
    # face_identity_error.
    identity_type, raw = ("bvn", bvn) if bvn else ("nin", nin)
    if not re.fullmatch(r"[0-9]{11}", raw):
        return fail("Enter your 11-digit BVN or NIN")
    if _identity_owned_by_another_user(user, identity_type, raw):
        return fail(_IDENTITY_CONFLICT_MESSAGE, status=409)
    stored_hash = getattr(user, f"{identity_type}_hash", "") or ""
    identity_hash = hash_identifier(raw)
    if recovery is not None and (recovery.identity_type != identity_type
                                  or recovery.identity_hash != identity_hash):
        return fail("Use the verified identity approved for account recovery.", status=409)
    if (getattr(user, f"{identity_type}_verified", False)
            and hmac.compare_digest(identity_hash, stored_hash)):
        # Verified identity, but the NUBAN it was supposed to mint never landed
        # (a provisioning callback we missed, a cleared test account, a half-finished
        # setup). Answering only "already verified" here dead-ends funding screens.
        wallet = get_or_create_wallet(user)
        if wallet.account_number:
            return ok(success=True, status="verified", already=True,
                      account_number=wallet.account_number,
                      message=f"{identity_type.upper()} is already verified",
                      **_kyc_state(user))
        pending = WemaProvisioningAttempt.objects.filter(
            user=user,
            identity_type=identity_type,
            identity_hash=identity_hash,
            status=WemaProvisioningAttempt.PENDING,
            expires_at__gt=timezone.now(),
        ).order_by("-created").first()
        # Not when the caller explicitly asked for the face route: see prefer_face
        # above. Pointing someone at a code they have already told us never
        # arrived is what made this screen a dead end in the first place.
        if pending is not None and not prefer_face:
            return ok(**{"success": True, "status": "account_otp_pending", "already": True,
                         "otp_required": True, "tracking_id": pending.tracking_id,
                         "using_bvn": identity_type == "bvn",
                         "otp_destination": "", "otp_destination_kind": identity_type,
                         "account_setup_state": "otp_pending",
                         "message": (f"{identity_type.upper()} is verified. Enter the bank code from "
                                     "the phone registered on it to finish creating your account."),
                         **_kyc_state(user)})
        try:
            recovered, _detail = attach_existing_bank_account(
                user, using_bvn=identity_type == "bvn")
        except Exception:  # noqa: BLE001 — fall through to a fresh face check
            recovered = None
            log.warning("face_start_readback_failed user=%s", user.id, exc_info=True)
        if recovered is not None and recovered.account_number:
            return ok(success=True, status="verified", already=True,
                      account_number=recovered.account_number,
                      account_name=recovered.account_name,
                      bank_name=recovered.bank_name,
                      message="Your bank account was already set up — we've reconnected it.",
                      **_kyc_state(user))
        if recovery is None and WemaFaceSession.objects.filter(
                user=user, identity_type=identity_type, identity_hash=identity_hash,
                status=WemaFaceSession.VERIFIED).exists():
            return fail(
                "Your identity is already verified, but your funding account needs "
                "review. Please do not repeat verification.", status=409)
        # Nothing to reconnect: open a real face session. The callback re-proves
        # the SAME identity (a different one is still refused there) and creates
        # the account, which is the only way this user gets one.
    binding = face_identity_error(user, identity_type, raw)
    if binding:
        return fail(binding, status=400)
    if wema.face_verify_paused():
        verified = user.bvn_verified or user.nin_verified
        return fail(f"{wema.FACE_PAUSED_TEXT} "
                    + ("Your verified details are safe. Please try again later." if verified
                       else "Please use the SMS code instead."),
                    status=503, code="face_paused")
    if not wema.face_verify_live():
        # Never fabricate a passed biometric check. Off a configured deploy this is
        # an outage, and in local development it stays an outage too: a mock that
        # marked face_verified would lift a tier and clear the large-transfer
        # step-up on nothing at all.
        return fail("Face verification is temporarily unavailable. Please try again later.",
                    status=503)
    # Recovery reads above may take time. Recheck current account/proof state
    # under the same wallet -> user lock order used by account completion before
    # inserting another challenge. No provider read runs inside this block.
    wallet = get_or_create_wallet(user)
    with db_transaction.atomic():
        wallet = Wallet.objects.select_for_update().get(pk=wallet.pk)
        user = User.objects.select_for_update().get(pk=user.pk)
        if not user.is_active or not partnership_new_business_allowed(user):
            return fail("This identity check is unavailable for your account.", status=409)
        # OTP validation commits acceptance under the attempt lock before it
        # acquires wallet/user locks. Wait for that decision rather than reading
        # its pre-acceptance row while a bank response is being committed.
        list(WemaProvisioningAttempt.objects.select_for_update().filter(
            user=user, status=WemaProvisioningAttempt.PENDING))
        recovery = active_account_recovery(user, identity_type=identity_type, identity_hash=identity_hash)
        waiting = (accepted_identity_pending(user)
                   or not wallet.account_number and WemaProvisioningAttempt.objects.filter(
                       user=user, status=WemaProvisioningAttempt.PENDING,
                       otp_verified_at__isnull=False).exists())
        completed_without_account = (not wallet.account_number and WemaFaceSession.objects.filter(
            user=user, status=WemaFaceSession.VERIFIED).exists())
        if completed_without_account and not waiting and recovery is None:
            return fail("Your identity check is complete, but your funding account needs review. "
                        "Please do not repeat verification.", status=409,
                        code="account_issuance_review", account_setup_state="review_required")
        binding = face_identity_error(user, identity_type, raw)
        if binding:
            return fail(binding, status=400)
        if _identity_owned_by_another_user(user, identity_type, raw):
            return fail(_IDENTITY_CONFLICT_MESSAGE, status=409)
        already_verified = bool(wallet.account_number and getattr(user, f"{identity_type}_verified"))
        if not waiting and not already_verified:
            session = recovery if recovery else WemaFaceSession.objects.create(
                user=user,
                state=secrets.token_urlsafe(32)[:64],
                identity_type=identity_type,
                identity_hash=hash_identifier(raw),
                expires_at=timezone.now() + timedelta(minutes=FACE_SESSION_TTL_MINUTES),
            )
    if waiting:
        return JsonResponse({**_kyc_state(user), "success": True, "status": "processing",
                             "pending": True, "otp_required": False, "account_setup_state": "processing",
                             "message": "Your identity check is accepted. Your bank account is still being prepared."}, status=202)
    if already_verified:
        return ok(success=True, status="verified", already=True, account_number=wallet.account_number,
                  message=f"{identity_type.upper()} is already verified", **_kyc_state(user))
    if recovery:
        start_recovery_session(session, minutes=FACE_SESSION_TTL_MINUTES)
    url = wema.face_verification_url(identity_type, raw, _face_callback_url(session.state))
    log.info("wema_face_start user=%s type=%s session=%s", user.id, identity_type, session.state[:8])
    return ok(success=True, url=url, session=session.state,
              expires_in=max(0, int((session.expires_at - timezone.now()).total_seconds())),
              message="Complete the face check to continue.")


@api
@ratelimit("kyc_face_status", limit=120, window=600)
@require_user
def kyc_face_status(request):
    """GET/POST /api/kyc/face/status/ {access_token, session} -> {status}

    Polled by the app while the customer is inside the bank's web app, because the
    result arrives on OUR server (cb_uri) rather than back through the WebView.

    Scoped to the caller's own sessions, so the handle is not a lookup oracle for
    somebody else's verification state.
    """
    user = request.user_obj
    state = request.data.get("session") or request.GET.get("session") or ""
    if not isinstance(state, str):
        return fail("Unknown verification session", status=404)
    state = state.strip()
    session = WemaFaceSession.objects.filter(user=user, state=state).first() if state else None
    if session is None:
        return fail("Unknown verification session", status=404)
    status = session.status
    if status == WemaFaceSession.PENDING and session.expired:
        status = "expired"
    elif (status == WemaFaceSession.PENDING
          and session.account_failure_category in ("gateway_unavailable", "invalid_response")):
        # The face check finished but the bank could not be reached to confirm
        # it. The session stays open for its link; the app, which starts a new
        # one on retry, is told this attempt is over rather than left polling.
        status = WemaFaceSession.FAILED
    has_account = bool(get_or_create_wallet(user).account_number)
    account_state = "ready" if has_account else session.account_state
    if account_state == "unknown" and status == WemaFaceSession.VERIFIED:
        account_state = "review_required"
    elif account_state == "unknown" and status == WemaFaceSession.PENDING:
        account_state = "awaiting_verification"
    elif (account_state == "awaiting_callback"
          and session.updated < timezone.now() - timedelta(hours=1)):
        account_state = "review_required"
    return ok(**{"success": True, "status": status, "account_setup_state": account_state,
                 "account_review_required": account_state in ("review_required", "rejected", "unknown"),
                 **_kyc_state(user)})


@api
@ratelimit("kyc_face_submit", limit=10, window=600)
@require_user
def kyc_face(request):
    """POST /api/kyc/face/ {access_token, selfie?}

    Require server-attested interactive liveness; an image or client callback
    cannot authorize a tier upgrade, including in simulation.
    """
    user = request.user_obj
    gate = _email_gate(user)
    if gate:
        return gate
    selfie = request.data.get("selfie") or request.data.get("image") or ""
    # Bound legacy image submissions without treating them as live-session proof.
    if selfie:
        image_error = _kyc_image_error(selfie)
        if image_error:
            return fail(image_error)
    result = verify_tier2_liveness(user, request.data)
    if not result.get("success"):
        return fail(result.get("message", "Face verification failed"),
                    status=503 if result.get("unavailable") else 400,
                    code=result.get("code", "face_verification_failed"))
    # The session service commits proof and flags under the same identity lock.
    user.refresh_from_db()
    return ok(success=True, message="Face verification recorded", **_kyc_state(user))


@api
@ratelimit("kyc_liveness_start", limit=5, window=600)
@require_user
def kyc_liveness_start(request):
    from utility.liveness import start_tier2_liveness

    gate = _email_gate(request.user_obj)
    if gate:
        return gate
    result = start_tier2_liveness(request.user_obj)
    return JsonResponse(result, status=503 if result.get("unavailable") else
                        202 if result.get("pending") else 200 if result.get("success") else 409)


@api
@ratelimit("kyc_liveness_status", limit=60, window=600)
@require_user
def kyc_liveness_status(request):
    user = request.user_obj
    result = verify_tier2_liveness(user, request.data)
    user.refresh_from_db()
    return JsonResponse({**_kyc_state(user), **result}, status=503 if result.get("unavailable") else
                        202 if result.get("pending") else 200 if result.get("success") else 400)


_NIGERIAN_STATES = frozenset({
    "Abia", "Adamawa", "Akwa Ibom", "Anambra", "Bauchi", "Bayelsa", "Benue", "Borno",
    "Cross River", "Delta", "Ebonyi", "Edo", "Ekiti", "Enugu", "FCT", "Gombe", "Imo",
    "Jigawa", "Kaduna", "Kano", "Katsina", "Kebbi", "Kogi", "Kwara", "Lagos", "Nasarawa",
    "Niger", "Ogun", "Ondo", "Osun", "Oyo", "Plateau", "Rivers", "Sokoto", "Taraba",
    "Yobe", "Zamfara",
})


def _address_part(data, key, limit):
    value = data.get(key)
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


@api
@ratelimit("kyc_address_save", limit=10, window=600)
@require_user
def kyc_address_save(request):
    """POST /api/kyc/address/save/ {access_token, house_number, street, state, lga}

    Keeps the address the customer gives at sign-up. Nothing is checked or
    upgraded here: Tier 3 still needs bank evidence for this address
    (verify_kyc_address). An address that is verified, or waiting on a review,
    is evidence and cannot be replaced from the app.
    """
    data = request.data
    house = _address_part(data, "house_number", 20)
    street = _address_part(data, "street", 120)
    state = _address_part(data, "state", 40)
    lga = _address_part(data, "lga", 60)
    if not house or not street:
        return fail("Enter your house number and street.")
    match = next((s for s in _NIGERIAN_STATES if s.lower() == state.lower()), "")
    if not match:
        return fail("Choose your state from the list.")
    if not lga:
        return fail("Enter your local government area.")
    with db_transaction.atomic():
        user = User.objects.select_for_update().get(pk=request.user_obj.pk)
        if user.address_verified or user.address_verification_pending:
            return fail("Your address is already with us for Tier 3. Contact Zitch Support to change it.",
                        status=409, code="address_locked")
        user.set_address(f"{house} {street}, {lga}, {match}")
        user.save(update_fields=["address"])
    return ok(success=True, message="Address saved", address=user.address)


@api
@ratelimit("kyc_tier3_send", limit=6, window=600)
@require_user
def kyc_tier3_send(request):
    """POST /api/kyc/tier3/send/ {access_token, house_number, street, state, lga}
    -> {success, sent, tier3_state, address}

    Saves the address and sends it to the bank as its own Tier 3 request
    (partner-account-upgrade-tier3). Sign-up calls this at the same moment as the
    separate Tier 2 request; the Tier 3 page calls it again when the bank refused
    the address. Zitch never raises Tier 3 from the bank's answer (it cannot tie
    that answer to this address), so the customer sees Processing, not Tier 3.
    Without an account number yet, the address is only saved.
    """
    gate = _email_gate(request.user_obj)
    if gate:
        return gate
    data = request.data
    house = _address_part(data, "house_number", 20)
    street = _address_part(data, "street", 120)
    state = _address_part(data, "state", 40)
    lga = _address_part(data, "lga", 60)
    if not house or not street:
        return fail("Enter your house number and street.")
    match = next((s for s in _NIGERIAN_STATES if s.lower() == state.lower()), "")
    if not match:
        return fail("Choose your state from the list.")
    if not lga:
        return fail("Enter your local government area.")
    sent, state3, address = send_tier3_address(request.user_obj, house, street, match, lga)
    if state3 == "unreachable":
        # Installed apps know this answer: saved, not confirmed, send it again.
        state3 = "not_confirmed"
    return ok(success=True, sent=sent, tier3_state=state3, address=address)


def saved_address_parts(saved: str):
    """``(house, street, lga, state)`` from an address saved as "12 Allen Avenue,
    Ikeja, Lagos" (how sign-up keeps it, app or chat), or None when it is not in
    that shape. The house number is the opening word with a digit in it ("12",
    or "Plot 4B")."""
    parts = [p.strip() for p in str(saved or "").split(",") if p.strip()]
    if len(parts) < 3:
        return None
    state = next((s for s in _NIGERIAN_STATES if s.lower() == parts[-1].lower()), "")
    lga = parts[-2]
    words = ", ".join(parts[:-2]).split()
    n = 1 if words and re.search(r"[0-9]", words[0]) else (
        2 if len(words) > 2 and re.search(r"[0-9]", words[1]) else 0)
    house, street = " ".join(words[:n]), " ".join(words[n:])
    if not (state and lga and house and street):
        return None
    return house, street, lga, state


def _bank_reason(message) -> str:
    """A bank's refusal text for the log: control characters dropped, digit runs
    of four or more masked, at most 200 characters."""
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(message or ""))
    return re.sub(r"\d{4,}", lambda m: "#" * len(m.group(0)), text).strip()[:200]


def _bank_status(raw) -> str:
    """The status fields of a bank answer (status, code, successful...), never its
    data: enough to tell a refusal from an unexpected envelope."""
    if not isinstance(raw, dict):
        return type(raw).__name__
    keys = ("status", "statusCode", "code", "responseCode", "successful", "isSuccessful",
            "hasError", "verificationStatus", "addressVerificationStatus")
    found = {k: raw[k] for k in keys if k in raw and isinstance(raw[k], (str, int, bool, type(None)))}
    inner = raw.get("result") if isinstance(raw.get("result"), dict) else raw.get("data")
    if isinstance(inner, dict):
        found.update({f"result.{k}": inner[k] for k in keys
                      if k in inner and isinstance(inner[k], (str, int, bool, type(None)))})
    return ",".join(f"{k}={_bank_reason(str(v))[:40]}" for k, v in found.items()) or "-"


_ADDRESS_ALREADY_VERIFIED = re.compile(r"address\b.*\balready\b.*\bverified|already\b.*\bverified\b.*\baddress", re.I)


def bank_says_address_verified(res) -> bool:
    """Whether the bank refused a Tier 3 request only because it has already
    verified this account's address ("Customer's Address has already been
    verified")."""
    if not isinstance(res, dict):
        return False
    return bool(_ADDRESS_ALREADY_VERIFIED.search(str(res.get("message") or "")))


def send_tier3_address(user, house, street, state, lga):
    """Save the address and send it to the bank as its own Tier 3 request.
    Returns ``(sent, tier3_state, address)``. Used by the app (sign-up and the
    Tier 3 page) and the WhatsApp chat. Never raises Tier 3 itself: a sent
    address shows Processing until Wema's address webhook answers for it."""
    with db_transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        if user.address_verified or (user.address_verification_pending
                                     and not _tier3_review_expired(user)):
            return False, tier3_claim_state(user), user.address
        user.set_address(f"{house} {street}, {lga}, {state}")
        user.save(update_fields=["address"])
    wallet = Wallet.objects.filter(user=user).first()
    if not wallet or not wallet.account_number:
        return False, "not_sent", user.address
    res = wema.upgrade_tier3(wallet.account_number, {
        "buildingNumber": house, "street": street, "lga": lga, "state": state,
        "city": lga, "fullAddress": user.address, "country": "Nigeria"})
    if res.get("mock") and not res.get("success"):
        # The bank's upgrade service is not set up here: nothing was sent.
        return False, "not_sent", user.address
    now = timezone.now()
    if res.get("success") or res.get("pending") or res.get("mock"):
        User.objects.filter(pk=user.pk).update(
            address_verification_pending=True, address_verification_requested_at=now,
            address_verification_account_number=wallet.account_number,
            tier3_review="pending", tier3_review_at=now)
        log.info("kyc_tier3_sent user=%s account=%s", user.pk, wallet.account_number)
        return True, "processing", user.address
    if bank_says_address_verified(res):
        # 20 Dec 2026: "Customer's Address has already been verified" was taken
        # as a refusal, so a customer the bank had already passed was told Tier 3
        # was not approved and was asked for the address again. The bank has
        # passed THIS account's address: record it the way its address webhook
        # does, and finish Tier 3 once its own record shows Tier 3 (until then
        # the reconcile job keeps checking; the note never expires).
        from wallet.wema_callbacks import TIER3_BANK_OK, grant_tier3_once_bank_shows_it

        User.objects.filter(pk=user.pk).update(
            address_verification_pending=True, address_verification_requested_at=now,
            address_verification_account_number=wallet.account_number,
            tier3_review=TIER3_BANK_OK, tier3_review_at=now)
        log.info("kyc_tier3_already_verified user=%s account=%s", user.pk, wallet.account_number)
        outcome = grant_tier3_once_bank_shows_it(user, wallet)
        return True, ("ready" if outcome in ("verified", "already_verified") else "processing"), user.address
    from wallet.views import _never_reached_bank
    if _never_reached_bank(res):
        # The address is saved; the bank has not refused anything.
        log.warning("kyc_tier3_unreachable user=%s", user.pk)
        return False, "unreachable", user.address
    # Nothing is with the bank any more. Left set by an earlier send that was never
    # answered, the flag blocked the corrected address for five days.
    User.objects.filter(pk=user.pk).update(
        address_verification_pending=False, tier3_review="rejected", tier3_review_at=now)
    # The bank's own reason, readable. mask_pii kept only the first four and last
    # two characters ("Cust***ed"), which hid why every attempt failed (5 Dec
    # 2026). It is the bank's status text, not an identifier: only runs of
    # digits (an account or BVN it might echo) are masked.
    log.warning("kyc_tier3_refused user=%s message=%r status=%s", user.pk,
                _bank_reason(res.get("message")), _bank_status(res.get("raw")))
    return True, "not_confirmed", user.address


@api
@ratelimit("kyc_address", limit=10, window=600)
@require_user
def kyc_address(request):
    """Expose retained address status; new Tier 3 verification is unavailable
    until the bank supplies authenticated evidence bound to the submitted address."""
    return verify_kyc_address(request.user_obj, request.data)


def verify_kyc_address(user, data):
    """Preserve address evidence until correlated bank verification is supported.

    An account-level Tier 3/Completed result cannot certify the address entered
    here. This gate also applies to held Partnership customers and alternative
    KYC settings: neither an OCR result nor a provider-mode change can bypass it.
    """
    gate = _email_gate(user)
    if gate:
        return gate
    from wallet.address_verification import (
        ADDRESS_VERIFICATION_UNAVAILABLE_MESSAGE, refresh_address_verification,
        tier3_address_capability,
    )

    refresh_address_verification(user)
    if user.address_verified:
        return ok(success=True, message="Address verified", **_kyc_state(user))
    if user.address_verification_pending:
        return JsonResponse({
            **_kyc_state(user), **tier3_address_capability(),
            "success": False, "pending": True, "review_required": True,
            "code": "address_verification_review_required",
            "message": "Your submitted address verification needs review. Please contact Zitch Support; do not submit it again.",
        }, status=202)
    if not (user.tier1_identity_verified and user.face_verified
            and user.phone_verified):
        return fail("Complete Tier 2 identity and liveness verification before verifying your address.",
                    status=409, upgrade_required=True, required_tier=2)
    # This free-text endpoint stays closed: a Tier 3 address is sent through
    # kyc_tier3_send or the WhatsApp Tier 3 page, which take it in parts.
    return fail(ADDRESS_VERIFICATION_UNAVAILABLE_MESSAGE, status=503,
                success=False, code="address_verification_unavailable",
                tier3_address_available=False,
                tier3_address_unavailable_reason=ADDRESS_VERIFICATION_UNAVAILABLE_MESSAGE)


def submit_tier3_address(user, data):
    """The WhatsApp Tier 3 page's address form (17 Nov 2026): a refused address
    is entered again there and sent as its own Tier 3 request, exactly as the app
    and the chat send one (send_tier3_address). Only the bank's address webhook
    can verify it. The app's old /api/kyc/address/ stays closed
    (verify_kyc_address)."""
    from wallet.address_verification import (
        ADDRESS_VERIFICATION_UNAVAILABLE_MESSAGE, refresh_address_verification,
        tier3_address_capability,
    )

    refresh_address_verification(user)
    if user.address_verified:
        return ok(success=True, message="Address verified", **_kyc_state(user))
    if user.address_verification_pending:
        return JsonResponse({**_kyc_state(user), "success": False, "pending": True,
                             "message": "Your address is being verified."}, status=202)
    if not (user.tier1_identity_verified and user.face_verified and user.phone_verified):
        return fail("Complete Tier 2 identity and liveness verification before verifying your address.",
                    status=409, upgrade_required=True, required_tier=2)
    # Sent as its own Tier 3 request, the same way as the app and the chat
    # (send_tier3_address); the result arrives by the bank's address webhook.
    data = data if isinstance(data, dict) else {}
    house = str(data.get("buildingNumber") or data.get("house") or "").strip()[:24]
    street = str(data.get("street") or "").strip()[:100]
    lga = str(data.get("lga") or "").strip()[:60]
    typed_state = str(data.get("state") or "").strip()
    state = next((s for s in _NIGERIAN_STATES if s.lower() == typed_state.lower()), "")
    if not (house and street and lga):
        return fail("Enter your house number, street and LGA.", status=400)
    if not state:
        return fail("Enter a Nigerian state, for example Lagos.", status=400)
    _sent, state3, _address = send_tier3_address(user, house, street, state, lga)
    if state3 in ("ready", "done"):
        user.refresh_from_db()
        return ok(success=True, message="Address verified", **_kyc_state(user))
    if state3 == "processing":
        user.refresh_from_db()
        return JsonResponse({**_kyc_state(user), "success": False, "pending": True,
                             "message": "Your address is being verified."}, status=202)
    if state3 == "not_confirmed":
        return fail("We could not verify this address. Check every field and try again.", status=400)
    return fail(ADDRESS_VERIFICATION_UNAVAILABLE_MESSAGE, status=503,
                success=False, code="address_verification_unavailable",
                **tier3_address_capability())


@api
@ratelimit("kyc_id_document", limit=10, window=600)
@require_user
def kyc_id_document(request):
    """POST /api/kyc/id/ {access_token, image, doc_type?}

    Verifies a government-issued ID document (Tier 3): passport / driver's
    licence / voter's card / NIN slip. Only the verified flag and the document
    type are retained — never the raw image.
    """
    user = request.user_obj
    gate = _email_gate(user)
    if gate:
        return gate
    image = request.data.get("image") or request.data.get("document") or ""
    doc_type = text_field(request.data, "doc_type").strip()[:32]
    image_error = _kyc_image_error(image)
    if image_error:
        return fail(image_error)
    result = kyc_verify_id_document(image, doc_type=doc_type)
    if not result.get("success"):
        return fail(result.get("message", "Couldn't verify your ID document"), status=400)
    user.id_document_type = doc_type or "generic"
    user.id_document_verified = True
    user.recompute_tier()
    user.save(update_fields=["id_document_type", "id_document_verified", "tier"])
    return ok(success=True, message="ID document verified", **_kyc_state(user))


def prembly_face_complete(request):
    """Provider redirect is informational; only authenticated readback grants KYC."""
    response = HttpResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>Return to Zitch</title><main><h1>Return to Zitch</h1>'
        '<p>Your camera session has ended. Return to the Zitch app or your secure '
        'WhatsApp verification page and choose Check verification to confirm your result.</p>'
        '<p>This page does not confirm a verification result.</p></main></html>')
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
    return response
