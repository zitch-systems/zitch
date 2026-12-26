"""
Django settings for the Zitch API.

PostgreSQL is mandatory outside the Django test runner. Local development and
GitHub Actions may opt into SQLite explicitly; Render can never fall back to an
ephemeral local ledger. See .env.example for the full list.
"""
import os
import sys
from decimal import Decimal
from pathlib import Path

import dj_database_url
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).lower() in {"1", "true", "yes", "on"}


def env_bool_secure(name: str, default: bool) -> bool:
    """Like env_bool, but a variable that is present and blank keeps the default.

    For security switches whose default is "on in production": copying a blank
    line from .env.example into a dashboard must not quietly turn the check off.
    Only an explicit false/0/no/off disables it.
    """
    raw = os.environ.get(name, "").strip()
    return default if not raw else raw.lower() in {"1", "true", "yes", "on"}


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-insecure-change-me")
# Key for hashing government IDs (BVN/NIN) at rest — see accounts.hash_identifier.
# Defaults to SECRET_KEY (so existing hashes keep verifying), but should be set to
# its own value and PINNED: unlike SECRET_KEY it must never rotate, or every stored
# BVN/NIN hash becomes unverifiable (the raw value is intentionally not retained).
KYC_HASH_KEY = os.environ.get("DJANGO_KYC_HASH_KEY", "") or SECRET_KEY
# Key for hashing one-time codes (signup / password-reset OTPs) at rest — see
# accounts.OTP.hash_code. Defaults to SECRET_KEY. Unlike KYC_HASH_KEY it may rotate
# freely: codes are single-use and expire in minutes, so a rotation only invalidates
# codes still in flight.
OTP_HASH_KEY = os.environ.get("DJANGO_OTP_HASH_KEY", "") or SECRET_KEY
# Secure by default: a real deploy must never accidentally run in debug (which
# would disable the HTTPS redirect, secure cookies, and the fail-closed provider
# mock guards below). Local dev opts in with DJANGO_DEBUG=true (see .env.example).
DEBUG = env_bool("DJANGO_DEBUG", False)
# The management command itself is an explicit test-only SQLite context. Other
# local/CI commands must opt in below; a deployed process can never silently
# fall back from the shared PostgreSQL ledger to an ephemeral SQLite file.
TESTING = "test" in sys.argv

# Fail closed: an unset host list allows everything ONLY in debug (convenient for
# LAN/device testing). In production (DEBUG off) an unset DJANGO_ALLOWED_HOSTS
# yields an empty list so Django rejects unknown Host headers instead of silently
# trusting them. Render sets the env explicitly (and RENDER_HOST is appended).
ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "*" if DEBUG else "").split(",")
    if h.strip()
]
RENDER_HOST = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
if RENDER_HOST:
    ALLOWED_HOSTS.append(RENDER_HOST)

# CSRF_TRUSTED_ORIGINS is set below, next to BLOCK_RENDER_ORIGIN, which it uses.

INSTALLED_APPS = [
    "accounts.admin_config.ZitchAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "corsheaders",
    "accounts",
    "wallet",
    "utility",
    "exams",
    "loans",
    "savings",
    "betting",
    "transfers",
    "cards",
    "convert",
    "banklink",
    "whatsapp",
    "portal",
    "console",
    "admin_api",
    "compliance",
]

# Wema Partnership is the sole active account and transfer integration.
# Historical funding records stay read-only for accounting and audit evidence.
BANK_ACCOUNT_PROVIDER = "partnership"
# Keep the restoration inert in production until Wema bank UAT and financial
# reconciliation are approved. A source merge or presence of old keys cannot
# by itself authorize new bank accounts or payment instructions.
WEMA_CUTOVER_APPROVED = env_bool("WEMA_CUTOVER_APPROVED", False)
WEMA_PARTNERSHIP_MODE = os.environ.get("WEMA_PARTNERSHIP_MODE", "active").strip().lower()
WEMA_BILLER_MODE = os.environ.get("WEMA_BILLER_MODE", "active").strip().lower()

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "common.middleware.RenderOriginGuardMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "common.middleware.BrowserPolicyMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# CORS: Expo web and Wema's hosted face verifier call the API cross-origin.
# The face verifier performs its callback from the customer's browser, so its exact
# origin must be present or the browser stops after OPTIONS and never sends POST.
# Derive it from WEMA_FACE_VERIFY_URL so pilot/production cannot drift. Operators
# may add an explicit comma-separated WEMA_FACE_CALLBACK_ORIGINS during a host
# migration; no wildcard is ever used on this KYC boundary.
def _url_origin(value: str) -> str:
    from urllib.parse import urlsplit

    parsed = urlsplit((value or "").strip())
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""


_face_callback_origins = {
    o.rstrip("/")
    for o in os.environ.get("WEMA_FACE_CALLBACK_ORIGINS", "").split(",")
    if o.strip()
}
# Use the SAME effective URL for CORS and the customer-facing link. Otherwise
# an unset env var sends customers to Pilot while rejecting its browser callback.
_face_verify_url = os.environ.get(
    "WEMA_FACE_VERIFY_URL", "https://face-verification-pilot.azurewebsites.net")
_derived_face_origin = _url_origin(_face_verify_url)
if _derived_face_origin:
    _face_callback_origins.add(_derived_face_origin)

# Production allows only first-party web origins (zitch_api/origins.py), the
# face verifier origin(s) above and exact HTTPS extras an operator lists in the
# comma-separated CORS_ALLOWED_ORIGINS env var. No wildcard or regex is ever
# used, and plain-HTTP entries (localhost dev servers) are ignored unless DEBUG
# is on, where every origin is allowed anyway. The native mobile app sends no
# Origin header and the operator portal/console are same-origin, so neither
# depends on this list.
from zitch_api.origins import cors_allowed_origins, csrf_trusted_origins  # noqa: E402


def _warn_ignored_origins(variable: str, rejected: list[str]) -> None:
    if rejected:
        # Report only how many entries were dropped, never their text: an
        # operator may have pasted something sensitive into the variable.
        sys.stderr.write(
            f"WARNING: ignoring {len(rejected)} {variable} entries that are not "
            f"exact {'http(s)' if DEBUG else 'https'} origins\n")


CORS_ALLOW_ALL_ORIGINS = DEBUG
CORS_ALLOWED_ORIGINS, _rejected_cors = cors_allowed_origins(
    os.environ.get("CORS_ALLOWED_ORIGINS", ""), debug=DEBUG,
    face_origins=_face_callback_origins)
_warn_ignored_origins("CORS_ALLOWED_ORIGINS", _rejected_cors)
CORS_ALLOWED_ORIGIN_REGEXES: list[str] = []
CORS_ALLOW_CREDENTIALS = False

ROOT_URLCONF = "zitch_api.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],  # project-wide overrides (admin chrome)
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "zitch_api.wsgi.application"

_database_url = os.environ.get("DATABASE_URL", "").strip()
_sqlite_override = env_bool("DJANGO_ALLOW_SQLITE", False)
_hosted_on_render = env_bool("RENDER", False) or bool(RENDER_HOST)
_safe_sqlite_context = TESTING or (
    _sqlite_override
    and not _hosted_on_render
    and (DEBUG or env_bool("GITHUB_ACTIONS", False))
)
if not _database_url and not _safe_sqlite_context:
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(
        "DATABASE_URL is required outside the Django test runner. Local/CI "
        "SQLite requires DJANGO_ALLOW_SQLITE=true together with DJANGO_DEBUG=true "
        "or GITHUB_ACTIONS=true, and is never allowed on Render."
    )

DATABASES = {
    "default": dj_database_url.config(
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
        conn_max_age=600,
        # A reused connection is pinged before each request, so a database restart
        # or failover costs one reconnect instead of an error on every thread.
        conn_health_checks=True,
        ssl_require=env_bool("DJANGO_DB_SSL", not DEBUG and bool(_database_url)),
    )
}
_database_engine = str(DATABASES["default"].get("ENGINE") or "")
_is_postgresql = _database_engine.endswith("postgresql")
_is_sqlite = _database_engine.endswith("sqlite3")
if not _is_postgresql and not (_is_sqlite and _safe_sqlite_context):
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(
        "Production DATABASE_URL must use PostgreSQL; refusing a local/ephemeral "
        f"database backend ({_database_engine or 'unset'})."
    )

AUTH_USER_MODEL = "accounts.User"

# /admin/ is the only login surface that goes through authenticate(); the API
# login views resolve the identifier themselves. Stock ModelBackend matches on
# username alone, so an operator seeded with DJANGO_SUPERUSER_EMAIL could sign
# into the operator portal with their email and still be refused by /admin/.
# This backend accepts username, email or phone — see accounts/auth_backends.py.
AUTHENTICATION_BACKENDS = ["accounts.auth_backends.UsernameOrEmailOrPhoneBackend"]

# Server-side strength rules, enforced via validate_password() in the password
# endpoints (the client's "letter + number" hints are advisory and bypassable by
# a direct API call). Blocks too-short, top-20k-common, all-numeric, and
# user-detail-similar passwords on a money account.
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Lagos"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"

# User-uploaded media (profile photos). Render's local disk is ephemeral and is
# not served by this production URLconf, so a live deploy must use durable object
# storage. The S3 backend also works with compatible providers via ENDPOINT_URL.
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"
AWS_STORAGE_BUCKET_NAME = os.environ.get("AWS_STORAGE_BUCKET_NAME", "").strip()
AWS_S3_ENDPOINT_URL = os.environ.get("AWS_S3_ENDPOINT_URL", "").strip() or None
AWS_S3_REGION_NAME = os.environ.get("AWS_S3_REGION_NAME", "").strip() or None
AWS_S3_CUSTOM_DOMAIN = os.environ.get("AWS_S3_CUSTOM_DOMAIN", "").strip() or None
AWS_QUERYSTRING_AUTH = env_bool("AWS_QUERYSTRING_AUTH", True)

_default_storage = {
    "BACKEND": "django.core.files.storage.FileSystemStorage",
}
if AWS_STORAGE_BUCKET_NAME:
    _default_storage = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": AWS_STORAGE_BUCKET_NAME,
            "access_key": os.environ.get("AWS_ACCESS_KEY_ID", "").strip() or None,
            "secret_key": os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip() or None,
            "endpoint_url": AWS_S3_ENDPOINT_URL,
            "region_name": AWS_S3_REGION_NAME,
            "custom_domain": AWS_S3_CUSTOM_DOMAIN,
            "default_acl": None,
            "file_overwrite": False,
            "querystring_auth": AWS_QUERYSTRING_AUTH,
        },
    }

STORAGES = {
    "default": _default_storage,
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- App-specific config ---
TOKEN_TTL_HOURS = int(os.environ.get("TOKEN_TTL_HOURS", "24"))
# Admin/operator (staff-scoped) tokens expire far sooner than app sessions — a
# leaked back-office token is high blast-radius, so keep the window short.
ADMIN_TOKEN_TTL_HOURS = int(os.environ.get("ADMIN_TOKEN_TTL_HOURS", "2"))

# --- Refresh tokens (accounts.RefreshToken) -------------------------------
# The app used to be signed out every TOKEN_TTL_HOURS, which is why biometric
# sign-in kept falling back to email+password. The alternative fix — a longer
# access-token window — is strictly worse: an access token rides on EVERY API
# call, so a longer life multiplies the value of one intercepted bearer, and it
# cannot be ended early. A refresh token goes to one endpoint, rotates on every
# use, and revokes as a family, so the access token stays short and this carries
# the session.
#
# Idle window: a session survives this long between refreshes. Absolute: the
# whole chain dies this long after the password was last proven, however active
# it has been, so a session cannot outlive its credential indefinitely.
REFRESH_TOKEN_TTL_DAYS = int(os.environ.get("REFRESH_TOKEN_TTL_DAYS", "30"))
REFRESH_ABSOLUTE_DAYS = int(os.environ.get("REFRESH_ABSOLUTE_DAYS", "90"))
# How long after a refresh the SAME device may present the token it just spent
# and be given a new one, provided the replacement was never used. That is a
# reply lost on a bad network, which used to sign the customer out as a theft.
# 0 turns the allowance off. See accounts.RefreshToken._retry_after_lost_reply.
REFRESH_RETRY_GRACE_SECONDS = int(os.environ.get("REFRESH_RETRY_GRACE_SECONDS", "120"))

# Manual wallet credit guardrails (admin_api.wallet_credit). A single manual
# credit can't exceed ADMIN_MAX_MANUAL_CREDIT, and one operator's manual credits
# can't exceed ADMIN_MANUAL_CREDIT_DAILY_CAP in a rolling 24h — so a compromised
# or rogue operator account can't mint unlimited balance in one action or a
# drip. Raise via env for a treasury operator if genuinely needed.
ADMIN_MAX_MANUAL_CREDIT = int(os.environ.get("ADMIN_MAX_MANUAL_CREDIT", "500000"))
ADMIN_MANUAL_CREDIT_DAILY_CAP = int(os.environ.get("ADMIN_MANUAL_CREDIT_DAILY_CAP", "2000000"))

# Per-account login lockout (common.ratelimit). After ADMIN_LOGIN_MAX_FAILS bad
# attempts against one operator identifier, further attempts are refused for
# ADMIN_LOGIN_LOCKOUT_SECONDS regardless of source IP.
ADMIN_LOGIN_MAX_FAILS = int(os.environ.get("ADMIN_LOGIN_MAX_FAILS", "5"))
ADMIN_LOGIN_LOCKOUT_SECONDS = int(os.environ.get("ADMIN_LOGIN_LOCKOUT_SECONDS", "900"))
USER_LOGIN_MAX_FAILS = int(os.environ.get("USER_LOGIN_MAX_FAILS", "8"))
USER_LOGIN_LOCKOUT_SECONDS = int(os.environ.get("USER_LOGIN_LOCKOUT_SECONDS", "900"))

# Per-IP rate limiting (see common/ratelimit). Off under tests so the shared
# process cache can't bleed counts across unrelated cases; a dedicated test
# re-enables it. In production, back the cache with Redis (or rate-limit at the
# edge) for accurate limits across workers.
if TESTING:
    # A checked-out repo or CI environment may contain real provider keys.  Tests
    # must never turn fixture data into a live SMS/email/WhatsApp/bank request;
    # provider-specific tests mock the HTTP call they mean to exercise.
    TEST_RUNNER = "common.test_runner.NoNetworkDiscoverRunner"
    # Manifest storage requires collectstatic output and breaks Django's admin
    # test client in a clean checkout. Production keeps the hashed manifest;
    # tests only need deterministic URL generation.
    STORAGES["staticfiles"] = {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    }
# Bound JSON/KYC uploads before parsing. The KYC UI caps decoded images at about
# 2 MiB; 4 MiB leaves base64 + JSON overhead without allowing unbounded bodies.
API_MAX_BODY_BYTES = int(os.environ.get("API_MAX_BODY_BYTES", str(4 * 1024 * 1024)))
DATA_UPLOAD_MAX_MEMORY_SIZE = API_MAX_BODY_BYTES
# Current mobile clients use Authorization: Bearer. Body tokens are retained only
# for local/test compatibility because bodies are routinely captured by WAF and
# error telemetry while auth headers receive special redaction.
ALLOW_BODY_ACCESS_TOKEN = env_bool("ALLOW_BODY_ACCESS_TOKEN", DEBUG or TESTING)
# The Django admin shares the operator TOTP policy and verifies its session's
# current factor. Keep this additional privileged surface available locally,
# but require an explicit deployment opt-in for compliance and recovery work.
DJANGO_ADMIN_ENABLED = env_bool("DJANGO_ADMIN_ENABLED", DEBUG or TESTING)
# Detailed rail/provider health data belongs behind authenticated diagnostics.
# Tests retain it to cover the diagnostic calculations; deployed liveness is
# deliberately a minimal, topology-free response.
PUBLIC_HEALTH_DETAILS = env_bool("DJANGO_PUBLIC_HEALTH_DETAILS", DEBUG or TESTING)
# Force-off under tests regardless of any RATELIMIT_ENABLE in the environment /
# .env, so a dev's local rate-limit setting can't bleed shared cache counts into
# unrelated test cases (RateLimitTests opts back in via override_settings).
RATELIMIT_ENABLE = False if TESTING else env_bool("RATELIMIT_ENABLE", True)
# One-time codes a phone may be sent per purpose (sign-up, password reset, email
# confirmation) in any 24 hours. Each code allows five guesses; see
# accounts.views._otp_on_cooldown. 0 disables the cap.
OTP_DAILY_CODE_LIMIT = max(0, int(os.environ.get("OTP_DAILY_CODE_LIMIT", "10") or 10))
# Number of trusted reverse-proxy hops represented at the RIGHT side of
# X-Forwarded-For. Render is one hop. Taking the configured right-side entry
# prevents a client from prepending a fake address to rotate rate-limit buckets.
RATELIMIT_TRUSTED_PROXY_HOPS = max(
    0, int(os.environ.get("RATELIMIT_TRUSTED_PROXY_HOPS", "1"))
)

# Third-party credentials. Blank key => that integration runs in MOCK mode so
# the full flow is testable without external accounts.
# Virtual-card backend: "wema" or "issuer". Explicit value wins; blank => AUTO (Wema's
# Virtual Naira Card once WEMA_CARD_KEY is set, else the generic CARD_ISSUER — so cards
# never break on a deploy without a Wema card key). See utility.providers.card_provider.
CARD_PROVIDER = os.environ.get("CARD_PROVIDER", "").strip().lower()
# Wallet FUND-IN backend — "wema" (the sole rail); blank => wema. Wema funds by bank
# transfer to an OTP-provisioned NUBAN (credited by the reconcile_wema poller). See
# utility.providers.payment_provider.
PAYMENT_PROVIDER = os.environ.get("PAYMENT_PROVIDER", "").strip().lower()
# The bank-PAYOUT + recipient name-enquiry rail — "wema" (the sole rail); blank =>
# wema. Set WEMA_CHANNEL_ID + WEMA_WALLET_KEY + WEMA_SOURCE_ACCOUNT (or
# WEMA_SIMULATION=true to test the flow without live keys). See
# utility.providers.payout_provider.
PAYOUT_PROVIDER = os.environ.get("PAYOUT_PROVIDER", "").strip().lower()
# Bill fulfillment rail. VTpass sandbox uses a non-production checkout.
VAS_PROVIDER = os.environ.get("VAS_PROVIDER", "wema").strip().lower()
VTPASS = {
    "MODE": os.environ.get("VTPASS_MODE", "sandbox").strip().lower(),
    "SETTLEMENT_ACCOUNT": os.environ.get("VTPASS_SETTLEMENT_ACCOUNT", "").strip(),
    "SETTLEMENT_ACCOUNT_NAME": os.environ.get("VTPASS_SETTLEMENT_ACCOUNT_NAME", "").strip(),
    "SETTLEMENT_BANK_CODE": os.environ.get("VTPASS_SETTLEMENT_BANK_CODE", "").strip(),
    "WEMA_APPROVAL_REFERENCE": os.environ.get("VTPASS_WEMA_APPROVAL_REFERENCE", "").strip(),
    "API_KEY": os.environ.get("VTPASS_API_KEY", "").strip(),
    "PUBLIC_KEY": os.environ.get("VTPASS_PUBLIC_KEY", "").strip(),
    "SECRET_KEY": os.environ.get("VTPASS_SECRET_KEY", "").strip(),
}
# Tier 1 is always Wema Partnership: BVN or NIN with bank OTP/hosted face proof.
# Tier 2 requires authenticated Prembly interactive liveness and a bank upgrade;
# Tier 3 requires bank completion tied to the submitted address and request.
# Unimplemented evidence adapters remain unavailable, regardless of credentials.
KYC_PROVIDER = "wema"
# Fraud velocity guard: max outbound money movements per user per 10 minutes
# (common.http.check_velocity, applied on every send path). 0 disables. Off in
# tests (suites legitimately hammer one user far faster than any human).
VELOCITY_MAX_OUT_10MIN = 0 if TESTING else int(os.environ.get("VELOCITY_MAX_OUT_10MIN", "20"))
# Minutes of WhatsApp silence before the channel re-confirms identity (app
# biometric, or PIN) ahead of revealing a balance or account details. Off in
# tests for the same reason as the velocity brake: nearly every suite drives a
# cold conversation straight at a read, and a gate they all have to step around
# stops testing the read. whatsapp.tests.IdleReauthTests sets it explicitly.
# SystemSetting("wa_reauth_idle_minutes") overrides this at runtime.
WA_REAUTH_IDLE_MINUTES = 0 if TESTING else int(os.environ.get("WA_REAUTH_IDLE_MINUTES", "15"))
# (Observability: the Sentry init lives at the bottom of this file — already wired.)
# Wema / ALAT (Banking-as-a-Service) — the SOLE money-movement rail: fund-in
# (dedicated NUBANs via a BVN/NIN + OTP flow, which also verifies identity — ALAT has
# no standalone KYC lookup) AND bank payouts + recipient name enquiry + balance, VAS
# (airtime/data/bills) and a NUBAN-keyed virtual card. Azure APIM: a per-PRODUCT
# subscription key (Ocp-Apim-Subscription-Key) + a channel id (x-api-key / access).
# Sandbox host https://apiplayground.alat.ng (LIVE differs — set WEMA_BASE_URL).
# We do NOT credit from a webhook. Wallet Services does publish a Transaction
# Notification API (the bank POSTs debit/credit events to a URL profiled against our
# channelId), and wallet.wema_callbacks does receive it — but ALAT signs nothing, so
# a handler that credited on that payload would be a money-printing primitive for
# anyone who learns the URL. Deposits AND payout settlement are therefore decided by
# the reconcile_wema poller, which re-reads balances over the authenticated APIM
# channel; the notification is only ever a trigger. Blank keys => MOCK; WEMA_SIMULATION=true serves the mock
# flow even in prod (no real money or debt). securityInfo is a per-reference
# HMAC derived from WEMA_SECURITY_INFO, a private seed chosen by Zitch. See utility.wema.
# Wema's payment legend (16 Nov 2026): 200 success, 400 failed, 401 unauthorized /
# authentication failed / invalid API, 404 not found, 500 internal server error.
# 404 and 500 stay pending: neither proves the purchase did not run.
WEMA_CONFIRMED_PAYMENT_LEGEND = (
    "200=success,400=failed,401=unauthorized_authentication_failed_or_invalid_api,"
    "404=pending,500=pending")
WEMA = {
    "BASE_URL": os.environ.get("WEMA_BASE_URL", "https://apiplayground.alat.ng"),
    # Optional per-product host override for cases where Wema profiles one live
    # product on a different APIM host. Values should be the host only; product
    # paths such as /account-upgrade are appended by utility.wema._url.
    "BASE_URLS": {
        "acct_mgt": os.environ.get("WEMA_ACCT_MGT_BASE_URL", ""),
        "bills": os.environ.get("WEMA_BILLS_BASE_URL", ""),
        "wallet_bvn": os.environ.get("WEMA_ACCOUNT_CREATION_BASE_URL", ""),
        "wallet_nin": os.environ.get("WEMA_WALLET_CREATION_BASE_URL", ""),
        "upgrade": os.environ.get("WEMA_UPGRADE_BASE_URL", ""),
        "face_account": os.environ.get("WEMA_FACE_ACCOUNT_BASE_URL", ""),
    },
    "CHANNEL_ID": os.environ.get("WEMA_CHANNEL_ID", ""),   # x-api-key / access value
    "KEYS": {
        # Wallet Services covers wallet creation, credit/debit wallet, account
        # management, notifications and bills. Every product sold separately in
        # the portal requires its own key; never borrow this key across products.
        "wallet": os.environ.get("WEMA_WALLET_KEY", ""),
        # The BVN onboarding path calls /account-creation, which the portal sells as
        # its own product ("Account Creation - Address Verification") separately from
        # Wallet Services. It falls back to the wallet key, which is right when one
        # subscription covers both and an APIM 401 on every signup when it does not —
        # so make it settable without a code change. Leave blank unless Wema issued a
        # distinct key for Account Creation.
        "wallet_bvn": os.environ.get("WEMA_ACCOUNT_CREATION_KEY", ""),
        # Partnership Account - Face Biometric Authentication. Most Wema tenants
        # profile this under the account-creation subscription, so retain that as
        # the explicit fallback while allowing a separately-issued key.
        "face_account": (os.environ.get("WEMA_FACE_ACCOUNT_KEY", "")
                         or os.environ.get("WEMA_ACCOUNT_CREATION_KEY", "")),
        "acct_mgt": os.environ.get("WEMA_ACCT_MGT_KEY", ""),
        "card": os.environ.get("WEMA_CARD_KEY", ""),       # Virtual Naira Card
        "airtime": os.environ.get("WEMA_AIRTIME_KEY", ""), # Airtime and Data API
        "bills": os.environ.get("WEMA_BILLS_KEY", ""),     # optional override; Wallet Services covers bills
        "upgrade": os.environ.get("WEMA_UPGRADE_KEY", ""), # Account Upgrade API
        "kyc": os.environ.get("WEMA_KYC_KEY", ""),         # Partnership Account KYC
        "remita": os.environ.get("WEMA_REMITA_KEY", ""),   # Remita Payment
        "bnpl": os.environ.get("WEMA_BNPL_KEY", ""),       # Buy-Now-Pay-Later
    },
    # The card product id ("cardKey") ALAT's virtualCard request expects — distinct
    # from the subscription key above. Supplied by Wema; blank until then.
    "CARD_PRODUCT_KEY": os.environ.get("WEMA_CARD_PRODUCT_KEY", ""),
    # BNPL uses a DIFFERENT auth scheme from the rest of the rail: merchant headers
    # (x-merchant-id + x-merchant-authorization-key) alongside the APIM subscription
    # key above. Supplied by Wema when the BNPL product is enabled.
    "BNPL_MERCHANT_ID": os.environ.get("WEMA_BNPL_MERCHANT_ID", ""),
    "BNPL_AUTH_KEY": os.environ.get("WEMA_BNPL_AUTH_KEY", ""),
    # Our own Wema pool/settlement NUBAN that funds outbound transfers (the
    # sourceAccountNumber on ProcessClientTransfer). Required for Wema payouts.
    "SOURCE_ACCOUNT": os.environ.get("WEMA_SOURCE_ACCOUNT", ""),
    "SECURITY_INFO": os.environ.get("WEMA_SECURITY_INFO", ""),
    "SIMULATION": env_bool("WEMA_SIMULATION", False),
    # Bank-called callbacks (see wallet/wema_callbacks.py). ALAT signs nothing, so the
    # secret lives in the URL path the bank profiles; _PREV keeps a rotation overlap.
    "CALLBACK_TOKEN": os.environ.get("WEMA_CALLBACK_TOKEN", ""),
    "CALLBACK_TOKEN_PREV": os.environ.get("WEMA_CALLBACK_TOKEN_PREV", ""),
    # Source-IP allowlist of the bank's gateway egress addresses. Production is
    # fail-closed by default; use the profiling environment to validate the trusted
    # proxy hop and observed Wema source before enabling live money.
    "CALLBACK_ENFORCE_IPS": env_bool_secure(
        "WEMA_CALLBACK_ENFORCE_IPS", not DEBUG and not TESTING),
    "CALLBACK_IPS": [ip for ip in os.environ.get(
        "WEMA_CALLBACK_IPS", "135.236.18.76,74.178.162.156,51.124.2.107").split(",") if ip.strip()],
    # Payout authorisation: only authorise a PENDING bank payout younger than this
    # (seconds). In production a missing/mismatched value denies the payout: Wema
    # confirmed this is a private value chosen by Zitch and echoed to the callback.
    "AUTH_MAX_AGE": int(os.environ.get("WEMA_AUTH_MAX_AGE", "900") or 900),
    "AUTH_REQUIRE_SECURITY_INFO": env_bool_secure(
        "WEMA_AUTH_REQUIRE_SECURITY_INFO", not DEBUG and not TESTING),
    # VAS status legends. The live payment legend confirmed for this integration is
    # 200=success, 400=failed, 401=unauthorized/authentication-failed/invalid-API.
    # Keep the maps product-scoped and environment-backed so a future bank contract
    # change cannot silently reinterpret historical or in-flight payments. Without
    # the legend a timed-out VAS purchase
    # can never be auto-settled or auto-refunded: it stays PENDING forever, because
    # guessing either way loses money (settle a failure and the customer is debited
    # for nothing; refund a delivered top-up and we pay twice).
    #
    # These exist so that the moment Wema supplies the legend it is a Render env var,
    # not a code change and a deploy. Format is `code=outcome` pairs, comma or space
    # separated, where outcome is exactly one of success | pending | failed, plus
    # explicit Wema aliases like success_or_pending where the bank's code is
    # ambiguous:
    #
    #   WEMA_VAS_STATUS_LEGEND="200=success,400=failed,401=unauthorized_authentication_failed_or_invalid_api"
    #
    # Codes absent from the legend keep today's behaviour (PENDING, logged), and an
    # unparseable entry is dropped with an error rather than defaulting — so a typo
    # can never turn an unknown code into a settlement. See utility.wema._vas_legend.
    # Wema's confirmed payment outcomes are the default for airtime/data and bills,
    # so a deploy without the variables can still settle or refund a purchase. The
    # variables override them.
    "VAS_STATUS_LEGEND": (os.environ.get("WEMA_VAS_STATUS_LEGEND", "")
                          or WEMA_CONFIRMED_PAYMENT_LEGEND),
    "BILLS_STATUS_LEGEND": (os.environ.get("WEMA_BILLS_STATUS_LEGEND", "")
                            or WEMA_CONFIRMED_PAYMENT_LEGEND),
    # Remita is its own ALAT product with its own status enum, so it gets its own
    # legend rather than borrowing the airtime one.
    "REMITA_STATUS_LEGEND": os.environ.get("WEMA_REMITA_STATUS_LEGEND", ""),
    # ALAT's face-biometric web app (Account Creation product). Liveness is a hosted
    # WEB flow, not an API call: the customer is sent here with their BVN/NIN and the
    # bank returns a correlationId proving the check passed.
    #
    # Pilot is the approved Wema environment for this rollout. Keep this non-secret
    # fallback so a worker/API env-var drift cannot resurrect the old DEV host.
    "FACE_VERIFY_URL": _face_verify_url,
    # The bank's own face page fails on their side (26 Dec 2026). Paused, the face
    # option stays on every BVN step and says it is temporarily not available.
    # Set to false once the bank has fixed the page. Tier 2's face check is ours
    # and is not affected.
    "FACE_PAUSED": env_bool("WEMA_FACE_PAUSED", not TESTING),
    # Pilot diagnostic only: Wema's pilot page currently fails when cb_uri is
    # supplied. Keep enabled for the real flow; disable only to isolate the
    # hosted verifier before Wema confirms its callback contract.
    # "registered" sends the exact URL Wema whitelisted; "session" appends
    # per-verification state for verifier deployments that support prefix matching;
    # "none" is diagnostic only because no result can reach us.
    "FACE_CB_MODE": (
        os.environ.get("WEMA_FACE_CB_MODE", "").strip().lower()
        or ("registered" if env_bool("WEMA_FACE_INCLUDE_CALLBACK", True) else "none")
    ),
    # Legacy compatibility for older environments; face_cb_mode() prefers the
    # explicit mode above.
    "FACE_INCLUDE_CALLBACK": env_bool("WEMA_FACE_INCLUDE_CALLBACK", True),
    # Source IPs the face verifier calls us back from. SEPARATE from CALLBACK_IPS:
    # that list is ALAT's transaction gateway, and the face app is a different Azure
    # host. The face callback carries no shared token (its URL is shown to the
    # customer), so this allowlist IS its authentication — without it, anyone who
    # reads the URL out of their own browser could assert their own face check.
    "FACE_CALLBACK_IPS": [ip.strip() for ip in
                          os.environ.get("WEMA_FACE_CALLBACK_IPS", "").split(",") if ip.strip()],
    # Exact browser origins allowed to transport the hosted verifier result. Origin
    # is not authentication; browser callbacks are independently validated against
    # Wema's authenticated without-OTP account endpoint before KYC state changes.
    "FACE_CALLBACK_ORIGINS": sorted(_face_callback_origins),
}

# How long a debited-but-unresolved movement may sit before the reconcile crons
# page. Below these the sweeps are doing their job (a bank or an aggregator
# taking minutes to confirm is ordinary); above them the customer has been
# debited for something that neither arrived nor reversed, and no other control
# reports that state. Tunable per environment because the right threshold is a
# function of how slow the rails actually are in production.
WEMA_PAYOUT_STUCK_HOURS = int(os.environ.get("WEMA_PAYOUT_STUCK_HOURS", "2") or 2)
WEMA_RECONCILE_FAIL_INCOMPLETE = env_bool("WEMA_RECONCILE_FAIL_INCOMPLETE", False)
VTU_PURCHASE_STUCK_HOURS = int(os.environ.get("VTU_PURCHASE_STUCK_HOURS", "2") or 2)

# How far back the Wema reversal matcher looks for a customer's own payout
# references. A returned NIP transfer comes back in hours or days; the window
# also bounds the cost of the sweep, which substring-scans this set against
# every polled credit row.
WEMA_REVERSAL_LOOKBACK_DAYS = int(
    os.environ.get("WEMA_REVERSAL_LOOKBACK_DAYS", "30") or 30)

# Fraud: a spend at or above this from a device the account has NEVER authenticated
# from requires face verification first (see common.risk.new_device_step_up_error).
# The shape of the fraud it addresses is a stolen password arriving on a new handset
# and moving as much as the tier allows — which the tier cap alone cannot see.
# Deliberately BELOW LARGE_TXN_THRESHOLD (₦100,000): the point is to catch a drain
# that stays under the existing face gate. Set to 0 to disable.
# SUSPENDED on 1 Dec 2026 at the owner's request, with the sign-in check below:
# the default is 0 (off). Set RISK_NEW_DEVICE_FACE_THRESHOLD=50000 to bring it back.
RISK_NEW_DEVICE_FACE_THRESHOLD = Decimal(
    os.environ.get("RISK_NEW_DEVICE_FACE_THRESHOLD", "0") or "0")
# The face check at sign-in on a device the account has never used
# (accounts.views._new_device_challenge). SUSPENDED on 1 Dec 2026 at the owner's
# request, as a temporary measure: with it off, a correct password signs in on
# any device, as it did before November 2026. Set NEW_DEVICE_SIGNIN_FACE_CHECK=1
# to bring it back; no deploy of new code is needed. The face check on a large
# spend from a new device (RISK_NEW_DEVICE_FACE_THRESHOLD above) is a separate
# switch, suspended on the same day.
NEW_DEVICE_SIGNIN_FACE_CHECK = os.environ.get(
    "NEW_DEVICE_SIGNIN_FACE_CHECK", "0").strip().lower() in ("1", "true", "yes", "on")
# Operator second factor, required. With it on, money-/settings-capable roles must pass
# one at every sign-in: their authenticator code, or else a code emailed to them (even
# with OPS_LOGIN_EMAIL_CODE off), so it locks out nobody who has not set up an
# authenticator. See admin_api.views._mfa_required_for. An operator who HAS set up an
# authenticator is always asked for it regardless of this flag.
OPS_REQUIRE_MFA = env_bool("OPS_REQUIRE_MFA", False)
# Operator sign-in code by email (accounts.OperatorLoginCode): after a correct
# password, the operator console, the admin API and the Django admin email a
# 6-digit code to the operator's address and finish sign-in only with it. An
# operator with an authenticator app uses that instead. On unless set to false
# (an emergency switch if email delivery breaks). The test runner defaults it off
# so the many tests that sign in with a password keep testing what they test;
# the sign-in code tests switch it on.
OPS_LOGIN_EMAIL_CODE = env_bool("OPS_LOGIN_EMAIL_CODE", not TESTING)
# Application-layer encryption for operator TOTP seeds.  Comma-separated, current
# write key first and old decrypt-only keys after it.  Defaulting to SECRET_KEY keeps
# deployments safe on upgrade; production can move to a dedicated KMS-managed value
# with an overlap window.
TOTP_ENCRYPTION_KEYS = [
    value.strip() for value in os.environ.get("TOTP_ENCRYPTION_KEYS", "").split(",")
    if value.strip()
] or [SECRET_KEY]
# Maker/checker on registered high-risk operator actions. Broadcast campaigns opt in
# unconditionally; this flag additionally enables the manual-credit workflow.
OPS_REQUIRE_DUAL_APPROVAL = env_bool("OPS_REQUIRE_DUAL_APPROVAL", False)

# AML transaction monitoring (compliance.services). The threshold is the one the
# compliance QA response gives a regulator: "threshold breaches (₦5M+)". Raising a case
# does NOT block the transaction — see docs/compliance-operations.md for why, and for the
# one place the code and the policy wording differ.
AML_THRESHOLD_NGN = Decimal(os.environ.get("AML_THRESHOLD_NGN", "5000000"))
AML_VELOCITY_MIN_ROWS_24H = int(os.environ.get("AML_VELOCITY_MIN_ROWS_24H", "40"))
# Open banking — Mono: link an external bank, read balance/transactions, and fund
# the wallet from it via DirectPay (see utility.mono + the banklink app). The
# Connect widget runs client-side with PUBLIC_KEY; server calls use SECRET_KEY
# (mono-sec-key header). Blank SECRET_KEY => MOCK mode. WEBHOOK_SECRET is the
# shared secret compared against the mono-webhook-secret header.
MONO = {
    "BASE_URL": os.environ.get("MONO_BASE_URL", "https://api.withmono.com"),
    "SECRET_KEY": os.environ.get("MONO_SECRET_KEY", ""),
    "PUBLIC_KEY": os.environ.get("MONO_PUBLIC_KEY", ""),
    "WEBHOOK_SECRET": os.environ.get("MONO_WEBHOOK_SECRET", ""),
    # Bank-linking SIMULATION: when on, the Mono mock flow runs even in production
    # (DEBUG off) so the link/fund flow is fully testable in a real build without
    # real Mono keys. No real bank is contacted and no real money moves. Keep it
    # OFF for a live deployment; set MONO_SIMULATION=true to demo/test.
    "SIMULATION": env_bool("MONO_SIMULATION", False),
}
# Funding the wallet FROM a linked bank (Mono DirectPay). OFF by default, and it
# must stay off until DirectPay money is settled into the customer's own partner-
# bank account: DirectPay pays Zitch's Mono account, not the customer's NUBAN, so
# crediting the ledger raises a balance that nothing at the bank backs, and a send
# drawn from that NUBAN then fails or drifts settlement. Off, /api/banklink/fund/
# refuses and any DirectPay success that still arrives is held for operator review
# (funding-review queue), never credited. Linking and balances keep working.
BANKLINK_DIRECTPAY_FUNDING_ENABLED = env_bool("BANKLINK_DIRECTPAY_FUNDING_ENABLED", False)
# SMS / OTP — Termii, the sole SMS rail. Blank API_KEY => mock mode (send_sms returns
# a silent success and nothing leaves the box). Sending is the easy part: the usual
# reason OTPs stop arriving is SENDER-ID APPROVAL, a carrier decision we don't control,
# so a keyed deploy still needs the sender ID approved and DND-whitelisted below. The
# stopgap while approval is pending is the TEST_OTP pair further down, not another rail.
TERMII = {
    # Termii serves several regional hosts and the dashboard shows the one for YOUR
    # account, so this is configurable rather than assumed.
    "BASE_URL": os.environ.get("TERMII_BASE_URL", "https://v3.api.termii.com").rstrip("/"),
    "API_KEY": os.environ.get("TERMII_API_KEY", "").strip(),
    "SENDER_ID": os.environ.get("TERMII_SENDER_ID", "Zitch").strip(),
    # "dnd" is the TRANSACTIONAL route and the only correct one for OTP: most Nigerian
    # lines are DND-registered, and Termii documents the "generic" route as promotional
    # only. The sender ID must be whitelisted for DND or messages are accepted and
    # never delivered — the failure mode /sms-diagnose exists to make visible.
    "CHANNEL": os.environ.get("TERMII_CHANNEL", "dnd").strip() or "dnd",
}
# TEST-ONLY OTP bypass — LEAVE UNSET IN PRODUCTION. When BOTH TEST_OTP_PHONE and
# TEST_OTP_CODE are set, that ONE phone number accepts that fixed OTP code in every
# OTP flow, so the app can be walked end-to-end while a real SMS sender ID awaits
# carrier approval. Every other number still requires a real delivered code. Use is
# logged loudly (zitch.security) and `manage.py wema_preflight` HARD-FAILS while it
# is set, so it cannot slip into go-live. Remove both env vars before launch.
# With DEBUG off these two ALSO require ALLOW_PRODUCTION_TEST_OTP=true or the app
# refuses to boot — see production_checks.validate_production_configuration.
TEST_OTP = {
    "PHONE": os.environ.get("TEST_OTP_PHONE", "").strip(),
    "CODE": os.environ.get("TEST_OTP_CODE", "").strip(),
}
# TEST-ONLY simulated-deposit token — LEAVE UNSET IN PRODUCTION. When set (AND
# WEMA_SIMULATION is on), POST /api/dev/simulate-deposit/ with this token credits a
# mock wallet deposit, so the app can be walked fund -> transfer -> airtime end to
# end with fake money. The endpoint 404s whenever WEMA_SIMULATION is off, so it can
# never fabricate real money on a live deploy. `manage.py wema_preflight` HARD-FAILS
# while this is set. Remove it before launch.
SIMULATE_DEPOSIT_TOKEN = os.environ.get("SIMULATE_DEPOSIT_TOKEN", "").strip()
# Platform-wide cap on signup codes sent to new numbers per hour (SMS-pumping
# guard). 0 disables it.
SIGNUP_SMS_HOURLY_LIMIT = int(os.environ.get("SIGNUP_SMS_HOURLY_LIMIT", "300") or 300)
# Transactional email — Resend. NOT a fallback for the SIGNUP OTP: that code is
# SMS-only by design (accounts.views.phone_verification), because the email on a
# signup request is caller-supplied and unverified — mailing the code there would
# hand an attacker the code for someone else's number. Resend does carry codes for
# ACCOUNT RECOVERY, where the address is the one already on file, plus alerts and
# statements. Resend has no SMS product at all, so an OTP that never arrives BY TEXT
# is never a Resend problem however healthy the account looks: check the Termii rail
# above via /sms-diagnose. Blank API_KEY => mock mode (silent success).
# FROM_EMAIL MUST be on a Resend-verified domain or every send is REJECTED (dropped).
# The verified sending domain is `send.zitch.ng` (DKIM + SPF verified) — NOT the bare
# `zitch.ng` root — so the default sends from a `send.zitch.ng` address with a friendly
# "Zitch" display name. Resend accepts the "Name <addr>" form.
RESEND = {
    "BASE_URL": os.environ.get("RESEND_BASE_URL", "https://api.resend.com"),
    "API_KEY": os.environ.get("RESEND_API_KEY", ""),
    "FROM_EMAIL": os.environ.get("RESEND_FROM_EMAIL", "Zitch <no-reply@send.zitch.ng>"),
}
# Where an NDPR/GDPR data-subject EXPORT is delivered. Deliberately a fixed address set
# in the environment, not something the operator running the export chooses: the export
# is the complete personal record of one customer, so the destination must not be
# selectable from a session that might be stolen. Unset => the admin export refuses,
# rather than falling back to showing the record in a browser.
COMPLIANCE_EXPORT_EMAIL = os.environ.get("COMPLIANCE_EXPORT_EMAIL", "").strip()
# Who is emailed when a background job or money check raises an error-level alert
# (utility/alerts.py). Comma-separated. Falls back to the back-office super admin's
# address. With no recipient and no SENTRY_DSN, the scheduled jobs keep failing their
# cron run on a finding, because that is then the only alarm anyone would see.
OPS_ALERT_EMAILS = [
    address.strip()
    for address in (os.environ.get("OPS_ALERT_EMAILS", "").strip()
                    or os.environ.get("DJANGO_SUPERUSER_EMAIL", "")).split(",")
    if address.strip()
]
# Who is emailed when a new customer signs up (accounts/signup_alert.py).
# Comma-separated; blank sends nothing.
SIGNUP_ALERT_EMAILS = [address.strip() for address in os.environ.get("SIGNUP_ALERT_EMAILS", "").split(",")
                       if address.strip()]
# Old balance differences that were checked and left as they are, as
# "user id:ledger minus bank", comma-separated (wallet/known_differences.py). The
# scheduled checks stop emailing about exactly these amounts; any change is emailed.
KNOWN_BALANCE_DIFFERENCES = os.environ.get("KNOWN_BALANCE_DIFFERENCES", "").strip()
# The same alert is emailed again at most this often (it is still logged every time).
OPS_ALERT_REPEAT_SECONDS = max(300, int(os.environ.get("OPS_ALERT_REPEAT_SECONDS", "21600") or 21600))
# The partner bank's fee on a transfer to another bank (wallet/transfer_fees.py):
# Wema's NIP schedule charge plus VAT, taken from the sender's own account by the
# bank and debited by Zitch as its own "Transfer fee" row so the two balances
# agree. Transfers to these bank codes (or any Wema/ALAT name) are on-us and free.
TRANSFER_FEE_ENABLED = env_bool("TRANSFER_FEE_ENABLED", True)
TRANSFER_FEE_VAT_RATE = os.environ.get("TRANSFER_FEE_VAT_RATE", "") or "0.075"
TRANSFER_FEE_FREE_BANK_CODES = tuple(
    code.strip() for code in (os.environ.get("TRANSFER_FEE_FREE_BANK_CODES", "") or "035,000017").split(",")
    if code.strip())
# After the bank refuses a product at authentication (our access, not the
# customer), that product takes no payments for this long: wallet.services
# product_refusal_paused. 0 switches the pause off.
VAS_REFUSED_PAUSE_SECONDS = max(0, int(os.environ.get("VAS_REFUSED_PAUSE_SECONDS", "900") or 0))
# After this many refusals of one product in a row, with nothing delivered in
# between, the operator is emailed (wallet.services._note_refusal_run). 0 = off.
VAS_REFUSAL_RUN_ALERT = max(0, int(os.environ.get("VAS_REFUSAL_RUN_ALERT", "3") or 0))
# Stamp duty the bank takes from the sender of a transfer of this size or more,
# debited with the NIP fee in the same "Transfer fee" row. ON_US charges it on
# transfers to another Wema account too; set it only if the bank is seen to.
TRANSFER_STAMP_DUTY = os.environ.get("TRANSFER_STAMP_DUTY", "") or "50.00"
TRANSFER_STAMP_DUTY_THRESHOLD = os.environ.get("TRANSFER_STAMP_DUTY_THRESHOLD", "") or "10000"
TRANSFER_STAMP_DUTY_ON_US = env_bool("TRANSFER_STAMP_DUTY_ON_US", False)
# Credit/debit alerts, per channel (see wallet/alerts.py). Email defaults ON —
# it is effectively free and customers expect an alert on every movement. SMS
# defaults OFF: at Nigerian per-message rates, one alert per transaction is a
# real recurring cost, and that is a business decision rather than something to
# switch on silently. Set TXN_ALERTS_SMS=true to enable it; it only takes effect
# once TERMII_API_KEY is set too (without a key SMS counts as off and one warning
# is logged, instead of queuing alerts that can never send).
TXN_ALERTS = {
    "EMAIL": os.environ.get("TXN_ALERTS_EMAIL", "true").strip().lower() != "false",
    "SMS": os.environ.get("TXN_ALERTS_SMS", "").strip().lower() == "true",
    # On by default, unlike SMS: a WhatsApp message costs us nothing per send and
    # lands in the thread the customer already banks in. For someone who signed
    # up on WhatsApp and has never opened the app, it is the only alert they will
    # actually see.
    "WHATSAPP": os.environ.get("TXN_ALERTS_WHATSAPP", "true").strip().lower() != "false",
    # Native push is free and requested explicitly during signup. A customer can
    # still revoke permission in OS settings; then no token is registered.
    "PUSH": os.environ.get("TXN_ALERTS_PUSH", "true").strip().lower() != "false",
}
# KYC — selfie/liveness + address + ID-document (image/biometric) — Prembly
# (IdentityPass). Blank => mock mode.
PREMBLY = {
    "BASE_URL": os.environ.get("PREMBLY_BASE_URL", "https://api.prembly.com"),
    "API_KEY": os.environ.get("PREMBLY_API_KEY", ""),
    "APP_ID": os.environ.get("PREMBLY_APP_ID", ""),
    # A LIVE SDK workflow containing the interactive Face Liveliness check.
    # Enable only after validating its authenticated session response contract.
    "FACE_WIDGET_ID": os.environ.get("PREMBLY_FACE_WIDGET_ID", ""),
    "FACE_WIDGET_KEY": os.environ.get("PREMBLY_FACE_WIDGET_KEY", ""),
    "ORGANISATION_ID": os.environ.get("PREMBLY_ORGANISATION_ID", ""),
    "FACE_SDK_ENABLED": env_bool("PREMBLY_FACE_SDK_ENABLED", False),
}
# Tier 2 live face check (wallet/face_check.py): the app and the WhatsApp page
# send a straight selfie and head-turn frames, checked here before the photo
# goes to the bank. The WhatsApp page always requires it. App builds released
# before it send one photo without a proof; keep accepting those (quality
# checked, logged) until the new app is out, then set this to true.
TIER2_LIVENESS_REQUIRED = env_bool("TIER2_LIVENESS_REQUIRED", False)
# Prembly supplies BVN/NIN lookup and the registered-phone ownership challenge
# for VAS, alongside selfie/liveness, address and document-image verification.
# Historical bank identity attempts retain their own completion handlers.
# Card issuer (virtual cards) — generic provider.  Credentials alone never turn
# on an unverified money/card contract: LIVE_ENABLED is a separate go-live gate.
CARD_ISSUER = {
    "BASE_URL": os.environ.get("CARD_ISSUER_BASE_URL", ""),
    "API_KEY": os.environ.get("CARD_ISSUER_API_KEY", ""),
    "BRAND": os.environ.get("CARD_ISSUER_BRAND", "Verve"),
    "LIVE_ENABLED": env_bool("CARD_ISSUER_LIVE_ENABLED", False),
}

# WhatsApp Cloud API (Meta). Runtime mode is explicit: disabled | sandbox | live.
# Production defaults to disabled when credentials are absent; local/test defaults
# to sandbox. This prevents an intentionally unconfigured production channel from
# becoming an unsigned public webhook.
WHATSAPP = {
    "MODE": os.environ.get("WHATSAPP_MODE", "").strip().lower(),
    "BASE_URL": os.environ.get("WHATSAPP_BASE_URL", "https://graph.facebook.com/v26.0"),
    "TOKEN": os.environ.get("WHATSAPP_TOKEN", ""),
    "PHONE_NUMBER_ID": os.environ.get("WHATSAPP_PHONE_NUMBER_ID", ""),
    "VERIFY_TOKEN": os.environ.get("WHATSAPP_VERIFY_TOKEN", ""),
    "APP_SECRET": os.environ.get("WHATSAPP_APP_SECRET", ""),
    "BUSINESS_NUMBER": os.environ.get("WHATSAPP_BUSINESS_NUMBER", ""),  # for wa.me deep links
    "ALLOW_CHAT_SIGNUP": True,  # resolved from the environment below
    # Pre-approved UTILITY template used to deliver a credit/debit alert when the
    # customer is OUTSIDE WhatsApp's 24-hour customer-service window — the case
    # for a transaction they did in the app, or a payout that settles hours after
    # they last chatted. Meta refuses free-form text there, so without a template
    # the alert silently never lands. Two body variables, both single-line:
    # {{1}} = the alert summary, {{2}} = the reference. The template must be
    # created and approved in WhatsApp Manager (see the "Credit and debit alerts"
    # section of docs/whatsapp-production-operations.md); a blank value disables
    # the fallback (in-window free-form still works).
    "TXN_ALERT_TEMPLATE": os.environ.get("WHATSAPP_TXN_ALERT_TEMPLATE", "txn_alert").strip(),
    "TXN_ALERT_TEMPLATE_LANG": os.environ.get("WHATSAPP_TXN_ALERT_TEMPLATE_LANG", "en_US").strip(),
    # Approved template, English (US), with a VIDEO header and no variables: carries
    # the how-to video to customers who have not written in 24 hours. Blank = they
    # get it after their next message.
    "HOW_TO_TEMPLATE": os.environ.get("WHATSAPP_HOW_TO_TEMPLATE", "").strip(),
}

# Public-facing links shown in the WhatsApp menu and help. Env-overridable so a
# store listing or a support number can change without a deploy; a blank value
# simply omits that line rather than printing a dead link.
ZITCH_LINKS = {
    "WEBSITE": os.environ.get("ZITCH_WEBSITE_URL", "https://zitch.ng"),
    "APP": os.environ.get("ZITCH_APP_URL", "https://zitch.ng/app"),
    # This service's own public origin — used to mint absolute links back to
    # ourselves (the deep-link approval bounce page). Separate from WEBSITE,
    # which is the marketing site.
    "API_BASE": os.environ.get("ZITCH_API_BASE", "https://api.zitch.ng").rstrip("/"),
    # Origin of the short approve link (<base>/a/<code>). The landing site
    # forwards /a/* to API_BASE (landing/_redirects); blank = the long link.
    "SHORT_BASE": os.environ.get("ZITCH_SHORT_LINK_BASE", "https://zitch.ng").rstrip("/"),
    # Support handle as a bare MSISDN (2348…); rendered as a wa.me deep link.
    # Defaults to the business number so "chat support" always resolves.
    "SUPPORT_WA": os.environ.get("ZITCH_SUPPORT_WHATSAPP", ""),
    "SUPPORT_EMAIL": os.environ.get("ZITCH_SUPPORT_EMAIL", "support@zitch.ng"),
    # Shown on the signup Flow's privacy notice. These are the pages a customer
    # is told to review before consenting, so they must resolve: a dead link
    # there is worse than no notice, because the notice asserts they were able
    # to read it.
    "PRIVACY": os.environ.get("ZITCH_PRIVACY_URL", "https://zitch.ng/privacy.html"),
    "TERMS": os.environ.get("ZITCH_TERMS_URL", "https://zitch.ng/terms.html"),
}
# Social profiles for the email footer. Env-driven and omitted when blank —
# the same never-print-a-dead-link rule the WhatsApp menu follows. Deliberately
# NOT defaulted to guessed handles: a handle we don't actually own is exactly
# what a squatter turns into a phishing surface.
SOCIAL_LINKS = {name: url for name, url in {
    "X": os.environ.get("ZITCH_SOCIAL_X", "").strip(),
    "Instagram": os.environ.get("ZITCH_SOCIAL_INSTAGRAM", "").strip(),
    "Facebook": os.environ.get("ZITCH_SOCIAL_FACEBOOK", "").strip(),
    "TikTok": os.environ.get("ZITCH_SOCIAL_TIKTOK", "").strip(),
    "LinkedIn": os.environ.get("ZITCH_SOCIAL_LINKEDIN", "").strip(),
}.items() if url}

# WhatsApp Flows — the secure PIN pad. When a published Flow ID + our RSA private
# key are set (and the WhatsApp channel is live), a money confirm sends an
# encrypted Flow whose masked PIN field never reaches the chat; the submit hits
# our data-exchange endpoint. App approval is available if the Flow cannot open.
# The PRIVATE_KEY decrypts Meta's request; its public half is uploaded to the WABA once.
WHATSAPP_FLOW = {
    "FLOW_ID": os.environ.get("WHATSAPP_FLOW_ID", ""),
    "PRIVATE_KEY": os.environ.get("WHATSAPP_FLOW_PRIVATE_KEY", ""),
    "PRIVATE_KEY_PASSPHRASE": os.environ.get("WHATSAPP_FLOW_PRIVATE_KEY_PASSPHRASE", ""),
    "CTA": os.environ.get("WHATSAPP_FLOW_CTA", "Confirm with PIN"),
    # Whether the non-terminal RESULT screen is live on Meta's side. The Flow
    # JSON and the endpoint are a contract, and the publish is a manual step
    # that does not run from a deploy — so this code can reach production before
    # the screen does, and answering a screen Meta has never heard of is the
    # "Couldn't load content" failure.
    #
    # Defaults ON now. It defaulted OFF while the fallback was believed harmless,
    # and it is not: falling back meant answering {"screen": "SUCCESS", "data":
    # {status, message}}, and "SUCCESS" is Meta's RESERVED completion value, so
    # that response can never render — it IS the "Couldn't load content" failure,
    # not the safe behaviour it was guarding. RESULT is published (verify with
    # `publish_flow`, or whatsapp_flow_published on /healthz), so the off position
    # now trades a working screen for a guaranteed error. Set
    # WHATSAPP_FLOW_RESULT_SCREEN=false only to reproduce the old ending.
    "RESULT_SCREEN": os.environ.get("WHATSAPP_FLOW_RESULT_SCREEN", "true").strip().lower()
                     in ("1", "true", "yes", "on"),
    # Same gate, same reason, for the signup page that sets the app password.
    # OFF means signup goes straight from the phone step to the PIN, exactly as
    # it does today, and the account is created with no app password. Turn it on
    # only once `publish_flow` lists SIGNUP_PASSWORD among the live screens —
    # answering with a screen Meta has not published is the "Couldn't load
    # content" failure, and here it would land in the middle of a signup.
    "PASSWORD_SCREEN": os.environ.get("WHATSAPP_FLOW_PASSWORD_SCREEN", "").strip().lower()
                       in ("1", "true", "yes", "on"),
    # Same gate, same reason, for the privacy notice that now precedes signup.
    # OFF means a signup opens directly on SIGNUP_SCREEN exactly as it does
    # today, and no consent is recorded. Turn it on only once `publish_flow`
    # lists PRIVACY_NOTICE among the live screens — opening a Flow on a screen
    # Meta has not published is the 131009 "screen not allowed as first screen"
    # rejection, and here it would take out signup entirely rather than degrade
    # it, because it is the FIRST screen.
    "PRIVACY_SCREEN": os.environ.get("WHATSAPP_FLOW_PRIVACY_SCREEN", "").strip().lower()
                      in ("1", "true", "yes", "on"),
    # Release 2 screens (whatsapp/release2.py). Same gate, same reason as the
    # two above: each defaults OFF and changes nothing until it is turned on,
    # which must only happen once `publish_flow` lists its screens among the
    # live ones. See flow_assets/README.md, "Release 2 go-live".
    #   DETAILS_SCREEN         SIGNUP_DETAILS / DETAILS_CHAIN (names, phone, email)
    #   VERIFY_PASSWORD_SCREEN VERIFY_PASSWORD (SMS code + app password)
    #   LOGIN_ONE_SCREEN       LOGIN_SCREEN / LOGIN_RETRY (email code + PIN)
    #   BILL_FORM              BILL_SCREEN / BILL_CHAIN / BILL_AMOUNT (electricity)
    #   MENU_FORM              MENU / TRANSFER_CHAIN / VTU_CHAIN (+ BILL_CHAIN)
    "DETAILS_SCREEN": os.environ.get("WHATSAPP_FLOW_DETAILS_SCREEN", "").strip().lower()
                      in ("1", "true", "yes", "on"),
    "VERIFY_PASSWORD_SCREEN": os.environ.get("WHATSAPP_FLOW_VERIFY_PASSWORD_SCREEN", "").strip().lower()
                              in ("1", "true", "yes", "on"),
    # VERIFY_RESUME: the same page as an opening page, for "Continue sign-up".
    # OFF opens the details page again instead.
    "VERIFY_RESUME_SCREEN": os.environ.get("WHATSAPP_FLOW_VERIFY_RESUME_SCREEN", "").strip().lower()
                            in ("1", "true", "yes", "on"),
    "LOGIN_ONE_SCREEN": os.environ.get("WHATSAPP_FLOW_LOGIN_ONE_SCREEN", "").strip().lower()
                        in ("1", "true", "yes", "on"),
    "BILL_FORM": os.environ.get("WHATSAPP_FLOW_BILL_FORM", "").strip().lower()
                 in ("1", "true", "yes", "on"),
    "MENU_FORM": os.environ.get("WHATSAPP_FLOW_MENU_FORM", "").strip().lower()
                 in ("1", "true", "yes", "on"),
    # Release 3 screens (whatsapp/release3.py). Same gate, same reason: OFF
    # until `publish_flow` lists the screens as live. See flow_assets/README.md,
    # "Release 3 go-live".
    #   VTU_ONE_SCREEN    VTU_FORM / VTU_FORM_CHAIN / VTU_PLAN (airtime or data
    #                     on one page, the data plan on a second)
    #   TRANSFER_FORM_V2  SEND_MONEY / SEND_MONEY_CHAIN (the redesigned send form)
    "VTU_ONE_SCREEN": os.environ.get("WHATSAPP_FLOW_VTU_ONE_SCREEN", "").strip().lower()
                      in ("1", "true", "yes", "on"),
    "TRANSFER_FORM_V2": os.environ.get("WHATSAPP_FLOW_TRANSFER_FORM_V2", "").strip().lower()
                        in ("1", "true", "yes", "on"),
    # Release 4 screens (whatsapp/release4.py). Same gate, same reason: OFF
    # until `publish_flow` lists the screens as live. See flow_assets/README.md,
    # "Release 4 go-live".
    #   BILL_CABLE_FORM  BILL_TYPE / BILL_TYPE_CHAIN / CABLE_SCREEN / CABLE_PLAN
    #                    ("Which bill?", and cable TV paid in the form)
    #   SIGNUP_BVN_FORM  SIGNUP_BVN / SIGNUP_BVN_RETRY / SIGNUP_ADDRESS (the BVN
    #                    with the bank's SMS code, and the address, in sign-up)
    "BILL_CABLE_FORM": os.environ.get("WHATSAPP_FLOW_BILL_CABLE_FORM", "").strip().lower()
                       in ("1", "true", "yes", "on"),
    "SIGNUP_BVN_FORM": os.environ.get("WHATSAPP_FLOW_SIGNUP_BVN_FORM", "").strip().lower()
                       in ("1", "true", "yes", "on"),
    # The sign-up link (whatsapp/signup_web.py). After the password the chat
    # sends one web page (/s/<code>) for BVN, NIN, face check, address and PIN,
    # in place of the form's BVN and address pages. Needs SIGNUP_BVN_FORM. No
    # Flow republish: the password page answers with the form's result page.
    "SIGNUP_LINK": os.environ.get("WHATSAPP_FLOW_SIGNUP_LINK", "").strip().lower()
                   in ("1", "true", "yes", "on"),
    # Release 5 (the approved design on existing pages). Changes the data of
    # PIN_SCREEN / PIN_CHAIN / PIN_RETRY (title, cta) and BILL_AMOUNT, and sends
    # sign-up to SIGNUP_PIN after the address. Flip it in the same change as
    # WHATSAPP_FLOW_ID once the Release 5 Flow is published: the live Flow
    # rejects the new properties, and the new Flow requires them.
    "DESIGN_V5": os.environ.get("WHATSAPP_FLOW_DESIGN_V5", "").strip().lower()
                 in ("1", "true", "yes", "on"),
}

# WhatsApp sign-in also texts its one-time code to the account's phone (the
# approved design). The code still needs the account PIN beside it.
WHATSAPP_LOGIN_SMS_CODE = os.environ.get("WHATSAPP_LOGIN_SMS_CODE", "true").strip().lower() \
    not in ("0", "false", "no", "off")

# LLM intent layer for WhatsApp. Blank API_KEY => AI off (deterministic router
# handles everything). The model only proposes intents; it never moves money.
LLM = {
    "API_KEY": os.environ.get("LLM_API_KEY", ""),
    "MODEL": os.environ.get("LLM_MODEL", ""),
    # Save-time DNS validation cannot prevent rebinding after the check. Built-in
    # provider endpoints cover production without making the app an SSRF client.
    "ALLOW_CUSTOM_ENDPOINT": env_bool("LLM_ALLOW_CUSTOM_ENDPOINT", DEBUG or TESTING),
}

# FX rail — Fincra (multi-currency conversion). Blank SECRET_KEY => MOCK mode
# (deterministic rates, auto-settle) so conversion is testable without keys.
FINCRA = {
    "BASE_URL": os.environ.get("FINCRA_BASE_URL", "https://api.fincra.com"),
    "SECRET_KEY": os.environ.get("FINCRA_SECRET_KEY", ""),
    "BUSINESS_ID": os.environ.get("FINCRA_BUSINESS_ID", ""),
}

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# --- Production security hardening ----------------------------------------
# All default ON whenever DEBUG is off (any real deploy) and stay OFF in local
# dev and tests. Render terminates TLS at its proxy and forwards
# X-Forwarded-Proto, which SECURE_PROXY_SSL_HEADER (above) teaches Django to
# trust — so the HTTPS redirect and secure-cookie flags behave correctly behind
# it. Each stays env-overridable for unusual setups (e.g. a non-TLS network).
# "Production" = a real deploy: debug off AND not the test runner. Folding
# `not TESTING` in keeps the suite (which Django runs with DEBUG off) from
# tripping the fail-fast guards while still hardening every real deploy.
_PROD = not DEBUG and not TESTING
BLOCK_RENDER_ORIGIN = env_bool("DJANGO_BLOCK_RENDER_ORIGIN", _PROD)
# Exact origins from the comma-separated CSRF_TRUSTED_ORIGINS env var (HTTPS
# only unless DEBUG; no wildcards). The Render hostname is added only while the
# origin guard above lets requests reach it.
CSRF_TRUSTED_ORIGINS, _rejected_csrf = csrf_trusted_origins(
    os.environ.get("CSRF_TRUSTED_ORIGINS", ""), debug=DEBUG,
    render_host=RENDER_HOST, block_render_origin=BLOCK_RENDER_ORIGIN)
_warn_ignored_origins("CSRF_TRUSTED_ORIGINS", _rejected_csrf)
SECURE_SSL_REDIRECT = env_bool("DJANGO_SSL_REDIRECT", _PROD)
# Keep the "/healthz" liveness and "/readyz" readiness probes answering over
# plain HTTP so a platform health check never trips on the HTTPS redirect (both
# return booleans only, no secrets). Render's probe (render.yaml healthCheckPath)
# is /readyz and a 3xx counts as healthy there, so while /readyz was redirected
# the probe passed without ever touching the database or Redis. The marketing
# landing at "/" redirects to HTTPS like everything else.
SECURE_REDIRECT_EXEMPT = [r"^healthz$", r"^readyz$"]
SESSION_COOKIE_SECURE = env_bool("DJANGO_SESSION_COOKIE_SECURE", _PROD)
CSRF_COOKIE_SECURE = env_bool("DJANGO_CSRF_COOKIE_SECURE", _PROD)
SESSION_COOKIE_AGE = int(os.environ.get("DJANGO_SESSION_COOKIE_AGE", "7200"))
SESSION_EXPIRE_AT_BROWSER_CLOSE = env_bool("DJANGO_SESSION_EXPIRE_AT_BROWSER_CLOSE", _PROD)
# HSTS — tell browsers to use HTTPS only. One year, including subdomains; preload
# stays opt-in (it's the hard-to-reverse part — enable once you're ready to
# submit the domain to the browser preload list).
SECURE_HSTS_SECONDS = int(os.environ.get("DJANGO_HSTS_SECONDS", str(31536000 if _PROD else 0)))
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("DJANGO_HSTS_INCLUDE_SUBDOMAINS", _PROD)
SECURE_HSTS_PRELOAD = env_bool("DJANGO_HSTS_PRELOAD", False)
# W021 nags to enable HSTS preload; it's a deliberate opt-in (submitting to the
# browser preload list is hard to undo), gated behind DJANGO_HSTS_PRELOAD above.
# Silence the nag so `check --deploy` stays a green, meaningful CI gate.
SILENCED_SYSTEM_CHECKS = ["security.W021"]

# Fail fast: a real deploy must never run on the insecure dev SECRET_KEY — a
# loud boot error beats a silently forgeable signing key.
if _PROD and SECRET_KEY == "dev-insecure-change-me":
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured("DJANGO_SECRET_KEY must be set to a strong value when DJANGO_DEBUG is off.")

# Resolve and validate the WhatsApp runtime state now that production is known.
_wa_mode = WHATSAPP["MODE"]
if not _wa_mode:
    if WHATSAPP["TOKEN"] and WHATSAPP["PHONE_NUMBER_ID"]:
        _wa_mode = "live"
    else:
        _wa_mode = "disabled" if _PROD else "sandbox"
if _wa_mode not in {"disabled", "sandbox", "live"}:
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured("WHATSAPP_MODE must be disabled, sandbox, or live.")
if _PROD and _wa_mode == "sandbox":
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured("WHATSAPP_MODE=sandbox is forbidden in production.")
WHATSAPP["MODE"] = _wa_mode
# Opening an account IS the first thing a new number asks the channel for, so it
# is on by default — in production too. What used to keep it off was the PIN, and
# the PIN is no longer collected here: `_pin_in_chat_allowed()` is dev/test-only,
# so a live deploy either takes the PIN through the encrypted Flow or creates the
# account without one (unspendable until the app sets it). That guard does not
# depend on this switch, which is why turning signup on cannot put a PIN in a
# thread. Set the env var to false to send new numbers to the app instead.
WHATSAPP["ALLOW_CHAT_SIGNUP"] = env_bool("WHATSAPP_ALLOW_CHAT_SIGNUP", True)
# Webhook commands are queued in production and run through the same worker path —
# inline by default only for local development/tests. The env override exists for
# deployments where NO background execution can be trusted: on a hobby-tier host the
# web-drain daemon thread is reaped when the instance recycles or spins down after the
# response — silently, before it claims a row, leaving attempts=0 and no log line —
# and there is no worker service. Inline runs the message through the same job
# function inside the request, which is the one execution context such a host
# guarantees. Costs webhook latency (the reply is sent before Meta gets its 200);
# acceptable at chat volumes, and Meta tolerates slow acks far better than lost ones.
WHATSAPP_PROCESS_INLINE = env_bool("WHATSAPP_PROCESS_INLINE", not _PROD)
# Flow PIN submissions never run the payment on the request thread in
# production, even when WHATSAPP_PROCESS_INLINE is on. Inline, the endpoint held
# Meta's 10-second data-exchange for the name check, the bank call, the settle
# wait, the receipt render AND the chat sends (~10s in production logs), so the
# Confirm spinner ran long after the bank had already answered. Queued, the
# endpoint answers the moment the ledger settles (see _await_settlement).
WHATSAPP_FLOW_INLINE = env_bool("WHATSAPP_FLOW_INLINE", not _PROD)
# How many inbound WhatsApp messages the worker processes at once. Different
# SENDERS only — per-sender order is enforced in whatsapp.jobs._claim_inbound —
# so this is what stops one customer's voice note or bank-rail wait from holding
# up everybody else's reply. Raise it only alongside the DB connection pool.
WHATSAPP_WORKER_CONCURRENCY = int(os.environ.get("WHATSAPP_WORKER_CONCURRENCY", "4") or 4)
# Reconciliation is owned by the dedicated Wema cron in production. Keeping it
# off the WhatsApp message worker prevents multiple worker processes from polling
# and notifying on the same settlement at once.
WHATSAPP_WORKER_RECONCILE = env_bool("WHATSAPP_WORKER_RECONCILE", False)
# The worker checks one account at a time between the full reconciliation runs.
# Every 5 seconds (the old default) is about 17,000 statement requests a day
# for a single account, around the clock. A customer who asks for their
# balance still has their own statement read at that moment (deposit_sync).
WEMA_RECENT_CREDIT_POLL_SECONDS = max(0, int(
    os.environ.get("WEMA_RECENT_CREDIT_POLL_SECONDS", "60") or 60))
if WEMA_RECENT_CREDIT_POLL_SECONDS:
    WEMA_RECENT_CREDIT_POLL_SECONDS = max(5, WEMA_RECENT_CREDIT_POLL_SECONDS)
# First delivery and retries share the durable outbox. Provider refusals retain
# their per-delivery backoff independently of how often the worker checks it.
WHATSAPP_ALERT_RETRY_INTERVAL_SECONDS = float(
    os.environ.get("WHATSAPP_ALERT_RETRY_INTERVAL_SECONDS", "0.25") or 0.25)
WHATSAPP_ALERT_RETRY_LOOKBACK_DAYS = int(
    os.environ.get("WHATSAPP_ALERT_RETRY_LOOKBACK_DAYS", "2") or 2)
WHATSAPP_ALERT_RETRY_LIMIT = int(
    os.environ.get("WHATSAPP_ALERT_RETRY_LIMIT", "50") or 50)
# A balance request (WhatsApp or app) reads that customer's recent statement
# first (wallet/deposit_sync.py). The worker's recent-credit poll above reaches
# each account in turn, so with many accounts the customer asking is rarely the
# one it is reading. The reply waits at most WAIT seconds before showing the
# balance as it stands (0 skips the read); no account is read for a balance
# request more than once per MIN_INTERVAL.
WEMA_DEPOSIT_SYNC_MIN_INTERVAL_SECONDS = float(
    os.environ.get("WEMA_DEPOSIT_SYNC_MIN_INTERVAL_SECONDS", "") or 15)
WEMA_DEPOSIT_SYNC_WAIT_SECONDS = float(os.environ.get("WEMA_DEPOSIT_SYNC_WAIT_SECONDS", "") or 5)
# A customer shown how to pay in (the app's Add money screen, the chat's account
# details) or just given a new account number is about to send money. The worker
# reads that account's statement every POLL_SECONDS for MINUTES afterwards, so the
# deposit is credited and alerted seconds after Wema posts it (wallet/deposit_sync.py).
# 0 minutes turns it off. Shares the statement readers' backoff after a refusal.
WEMA_EXPECTED_DEPOSIT_MINUTES = float(os.environ.get("WEMA_EXPECTED_DEPOSIT_MINUTES", "") or 15)
WEMA_EXPECTED_DEPOSIT_POLL_SECONDS = max(5.0, float(
    os.environ.get("WEMA_EXPECTED_DEPOSIT_POLL_SECONDS", "") or 10))
# The web service also drains the inbound queue in a bounded background thread
# after acknowledging a webhook, so a stopped/crashed/never-created worker service
# cannot silently swallow every reply. Rows are claimed with SELECT FOR UPDATE, so
# this never double-processes alongside a healthy worker. Set to "false" only when
# a dedicated worker is confirmed running and you want the web dynos doing nothing
# but serving HTTP.
WHATSAPP_WEB_DRAIN = env_bool("WHATSAPP_WEB_DRAIN", True)
# How long the Flows endpoint may wait for a just-authorised payment to settle
# before it answers Meta. The payment is queued either way — this only decides
# whether the Flow's closing screen can say "Successful" or has to say "Pending",
# and the chat receipt carries the real outcome regardless.
#
# Deliberately bounded. Meta allows the data-exchange roughly 10 seconds and shows
# the customer "Couldn't load content. Try again later." past that — the failure
# that moving execution off this thread was introduced to fix — so this must stay
# below that ceiling. It also holds a gunicorn thread (--threads 8), and the web
# dyno serves /healthz on the same pool. Set to 0 to answer instantly again.
#
# Zero under the test runner: the suite drives the queue itself, so there is
# never anything to wait FOR, and a default budget would add its full length to
# every queued-execution test. The tests that exercise the wait set it back.
# How long a bank transfer the bank answered "processing" waits for its outcome
# before the customer is told so. The bank usually confirms within a few seconds;
# reporting at once produced "still processing" followed by "successful" a moment
# later, and no receipt. 0 reports immediately.
PAYOUT_SETTLE_WAIT_SECONDS = 0.0 if TESTING else max(0.0, min(
    float(os.environ.get("PAYOUT_SETTLE_WAIT_SECONDS", "10") or 0), 15.0))
# Eight seconds, not six: live transfers on 19 Dec were confirmed 7.0-7.2 s into
# the exchange, just after a 6 s wait had given up. The exchange's own deadline
# (whatsapp.flows.handle_flow_request, 8.5 s) still bounds it, so the answer
# leaves at most 8 s in, well inside Meta's 10 s.
WHATSAPP_FLOW_SETTLE_WAIT = 0.0 if TESTING else max(0.0, min(
    float(os.environ.get("WHATSAPP_FLOW_SETTLE_WAIT", "8") or 0), 8.0))
# Messages, photos and voice notes from one number that the assistant's model reads in
# 24 hours; past it the chat's own parser answers. Each is a paid call. 0 = no limit.
WHATSAPP_AI_DAILY_LIMIT = max(0, int(os.environ.get("WHATSAPP_AI_DAILY_LIMIT", "200") or 200))
# "typing..." under the chat while a message is being answered.
WHATSAPP_TYPING_INDICATOR = env_bool("WHATSAPP_TYPING_INDICATOR", True)
# How recently the bank must have named the account holder for a transfer to go
# without asking it the same question again after the PIN. The confirm card shows
# that name; this only covers the seconds between the card and the PIN. 0 always
# asks again. Never more than two minutes, the life of an unconfirmed card.
# Zero under the test runner, so the tests of the second enquiry still reach it.
WHATSAPP_NAME_CHECK_FRESH_SECONDS = 0.0 if TESTING else max(0.0, min(
    float(os.environ.get("WHATSAPP_NAME_CHECK_FRESH_SECONDS", "90") or 0), 120.0))
WHATSAPP_QUEUE_KEY = os.environ.get("WHATSAPP_QUEUE_KEY", "").strip()
WHATSAPP_QUEUE_KEY_PREV = os.environ.get("WHATSAPP_QUEUE_KEY_PREV", "").strip()
if not WHATSAPP_QUEUE_KEY and not _PROD:
    WHATSAPP_QUEUE_KEY = SECRET_KEY

_WHATSAPP_EGRESS_ONLY_COMMANDS = {
    "reconcile_wema",
    "run_maturities",
}
_wa_command = sys.argv[1] if len(sys.argv) > 1 else ""
_wa_requires_full_live_config = _wa_command not in _WHATSAPP_EGRESS_ONLY_COMMANDS

if _wa_mode == "live" and _wa_requires_full_live_config:
    from django.core.exceptions import ImproperlyConfigured

    required = {
        "WHATSAPP_TOKEN": WHATSAPP["TOKEN"],
        "WHATSAPP_PHONE_NUMBER_ID": WHATSAPP["PHONE_NUMBER_ID"],
        "WHATSAPP_APP_SECRET": WHATSAPP["APP_SECRET"],
        "WHATSAPP_VERIFY_TOKEN": WHATSAPP["VERIFY_TOKEN"],
        "WHATSAPP_BUSINESS_NUMBER": WHATSAPP["BUSINESS_NUMBER"],
        "WHATSAPP_QUEUE_KEY": WHATSAPP_QUEUE_KEY,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise ImproperlyConfigured(
            "Live WhatsApp configuration is incomplete: " + ", ".join(missing)
        )
    if len(WHATSAPP_QUEUE_KEY.encode()) < 32:
        raise ImproperlyConfigured("WHATSAPP_QUEUE_KEY must be at least 32 bytes in live mode")
    if WHATSAPP_QUEUE_KEY_PREV and len(WHATSAPP_QUEUE_KEY_PREV.encode()) < 32:
        raise ImproperlyConfigured(
            "WHATSAPP_QUEUE_KEY_PREV must be at least 32 bytes when configured"
        )

# --- Cache ------------------------------------------------------------------
# Rate limits, the idempotency-fallback bucket, and the WhatsApp throttle all sit
# on Django's cache, which is only correct across gunicorn workers when the cache
# is SHARED. Point CACHES at Redis by setting REDIS_URL; the default stays the
# in-process LocMem cache (single worker / dev) so no extra infra is required to
# boot. Tests always use LocMem for isolation.
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
# A dedicated, isolated test deployment may deliberately exercise simulated
# provider flows with DEBUG off. Requiring this second explicit switch prevents
# a single stale simulation flag from silently turning off real money rails.
ALLOW_PRODUCTION_SIMULATION = env_bool("ALLOW_PRODUCTION_SIMULATION", False)
# The test-OTP bypass is refused on a live deploy for the same reason: one number
# signing in with a fixed code is an account takeover if the pair ever leaks. But a
# pre-launch deploy has a real need for it — SMS cannot deliver until a sender ID is
# carrier-approved, so without this there is NO way to sign in on the deployed host
# and the app cannot be walked end to end. Requiring a second explicit switch keeps
# the bypass a deliberate act rather than a stale env var nobody noticed. It does NOT
# make the deploy launch-ready: `wema_preflight` still HARD-FAILS on TEST_OTP, so
# go-live readiness cannot pass while the bypass is on.
ALLOW_PRODUCTION_TEST_OTP = env_bool("ALLOW_PRODUCTION_TEST_OTP", False)
# Multi-worker deployments must share rate-limit/idempotency state. Operators can
# opt out only for a deliberately single-process environment.
REQUIRE_SHARED_CACHE = env_bool("DJANGO_REQUIRE_SHARED_CACHE", _PROD)

from zitch_api.production_checks import validate_production_configuration

validate_production_configuration(
    is_production=_PROD,
    test_otp_phone=TEST_OTP["PHONE"],
    test_otp_code=TEST_OTP["CODE"],
    allow_test_otp=ALLOW_PRODUCTION_TEST_OTP,
    simulate_deposit_token=SIMULATE_DEPOSIT_TOKEN,
    wema_simulation=WEMA["SIMULATION"],
    mono_simulation=MONO["SIMULATION"],
    allow_simulation=ALLOW_PRODUCTION_SIMULATION,
    redis_url=REDIS_URL,
    require_shared_cache=REQUIRE_SHARED_CACHE,
)

if REDIS_URL and not TESTING:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            # redis-py waits forever by default; a stalled cache would then hold
            # every request thread (and the /readyz probe) until the instance is
            # replaced. Fail fast so callers reach their own fallbacks.
            "OPTIONS": {"socket_connect_timeout": 5, "socket_timeout": 5},
        }
    }

# --- Logging --------------------------------------------------------------
# A fintech must be able to answer "who tried to brute-force this account / which
# payout failed / why did this 500" after the fact. Render (and most PaaS)
# capture stdout, so log there and ship to a retained aggregator via a log drain.
# The `zitch` logger carries app + security/money-audit events (auth failures,
# PIN lockouts, settled money movements); tune verbosity with DJANGO_LOG_LEVEL.
LOG_LEVEL = os.environ.get("DJANGO_LOG_LEVEL", "INFO").upper()
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "()": "common.logging.RedactingFormatter",
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        },
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "standard"},
    },
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        # 5xx are reported (and, when wired, captured by Sentry below).
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        # Application + security/money-audit stream.
        "zitch": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
        "whatsapp": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
        # These two are top-level logger names rather than living under "zitch",
        # so without an entry here they inherit root's WARNING and every log.info
        # they make is dropped before it reaches a handler. That silently cost us
        # the NUBAN provisioning trail in production — wema_account_provisioned
        # (which records whether an account came from the OTP flow or the bank's
        # callback), wema_bank_tier_synced, wema_credit_unsettled and
        # reserved_funding_duplicate have never once appeared in Render's logs.
        # ("zitch.security" needs no entry: a dotted name inherits its level from
        # "zitch" and propagates into that logger's handler.)
        "wallet": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
        "banklink": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
    },
}

# --- Error reporting (Sentry) --------------------------------------------
# Enabled only when SENTRY_DSN is set AND sentry-sdk is installed, so dev/test
# never phone home. PII is never sent (fintech); add SENTRY_DSN (sync:false) in
# the Render dashboard to turn it on.
SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
if SENTRY_DSN and not TESTING:
    try:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration

        from common.telemetry import scrub_event as _scrub_sentry_event

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=[DjangoIntegration()],
            environment=os.environ.get("SENTRY_ENVIRONMENT", "production" if _PROD else "development"),
            traces_sample_rate=float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0")),
            send_default_pii=False,
            # Identity enrollment and bank callbacks must not enter error telemetry.
            max_request_body_size="never",
            include_local_variables=False,
            # The bank callback token rides in the URL path; strip it from events.
            before_send=_scrub_sentry_event,
            before_send_transaction=_scrub_sentry_event,
        )
    except Exception:  # noqa: BLE001 — observability must never break boot
        pass

# Seconds a VAS purchase waits for the bank's settlement callback before the
# customer is told it is "still processing" (whatsapp.router_tail._await_settlement).
# Zero under tests so pending-path tests stay fast and deterministic.
VTU_PENDING_GRACE_SECONDS = 0 if TESTING else float(os.environ.get("VTU_PENDING_GRACE_SECONDS", "5"))
