import hashlib
import hmac
import logging
import re
import secrets
import unicodedata
import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import AbstractUser
from django.db import IntegrityError, models, transaction
from django.db.models.functions import Lower
from django.utils import timezone

log = logging.getLogger("zitch.security")


def transaction_pin_rejection(pin: str) -> str:
    """Return a customer-safe reason when a newly chosen PIN is unacceptable.

    This policy lives server-side because the mobile warning is only a usability
    aid: an attacker can call the API directly, and WhatsApp creates the same PIN
    through a separate encrypted Flow. Existing legacy PIN hashes remain
    verifiable; the rule applies only when a customer chooses a new PIN.
    """
    if not re.fullmatch(r"\d{6}", pin or ""):
        return "Your PIN must be exactly 6 digits"

    # Block repeated blocks (000000, 121212, 123123) and cyclic straight runs
    # (123456, 654321, 789012). These are among the first guesses made against a
    # short numeric secret and defeat much of the value of the attempt lockout.
    for width in range(1, len(pin)):
        if len(pin) % width == 0 and pin[:width] * (len(pin) // width) == pin:
            return "Choose a less predictable PIN; repeated or sequential digits are not allowed"
    digits = [int(char) for char in pin]
    ascending = all((digits[index] - digits[index - 1]) % 10 == 1
                    for index in range(1, len(digits)))
    descending = all((digits[index - 1] - digits[index]) % 10 == 1
                     for index in range(1, len(digits)))
    if ascending or descending:
        return "Choose a less predictable PIN; repeated or sequential digits are not allowed"
    return ""


#: The composition rules the sign-up screen has always drawn tick-boxes for.
#: They lived ONLY in the mobile client, so they were advice, not policy: a
#: direct API call could set "password" and be accepted, because Django's
#: configured validators require length and non-numeric but neither a digit nor
#: a symbol. Now that WhatsApp creates the same credential through a second
#: front door, the rule has to live in one place both doors call, or the two
#: channels disagree about what a valid password is — and the weaker one becomes
#: the one attackers use.
_PASSWORD_MIN = 8


def password_rejection(password: str, user=None) -> str:
    """Return a customer-safe reason when a chosen password is unacceptable, or
    "" when it is fine.

    Composition first, then Django's configured validators (common-password,
    too-similar-to-your-own-details, all-numeric). Composition is checked first
    because its messages name the missing ingredient, which is what someone
    typing at a phone keyboard can act on; Django's are the backstop for the
    passwords that satisfy the tick-boxes and are still terrible ("Password1!").

    Existing password hashes are untouched: this runs only when a customer
    CHOOSES a password, exactly as transaction_pin_rejection does for PINs.
    """
    pw = password or ""
    if len(pw) < _PASSWORD_MIN:
        return f"Your password must be at least {_PASSWORD_MIN} characters"
    if not re.search(r"[A-Za-z]", pw):
        return "Your password must include a letter"
    if not re.search(r"[0-9]", pw):
        return "Your password must include a number"
    if not re.search(r"[^A-Za-z0-9]", pw):
        return "Your password must include a special character, like ! @ # $"

    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError

    try:
        validate_password(pw, user)
    except ValidationError as exc:
        return " ".join(exc.messages)
    return ""


def hash_identifier(value: str) -> str:
    """Keyed HMAC-SHA256 of a sensitive government ID (BVN/NIN). Keyed with a
    secret that is not in the database, so the small 11-digit space can't be
    brute-forced from a DB leak the way a plain SHA-256 could. Deterministic, so
    it still supports audit / duplicate-detection.

    The key is KYC_HASH_KEY, which DEFAULTS to SECRET_KEY for backward
    compatibility (existing hashes — including those written by migration 0009 —
    keep verifying). Set KYC_HASH_KEY explicitly and pin it: unlike SECRET_KEY
    (which may be rotated), it must NEVER change, or every stored BVN/NIN hash
    becomes unverifiable since the raw value is not retained."""
    if not value:
        return ""
    # A digit of another script ("\u0663") is the same digit: the same number typed
    # that way must not pass for a different person's.
    value = "".join(str(unicodedata.decimal(ch, ch)) for ch in value)
    key = getattr(settings, "KYC_HASH_KEY", "") or settings.SECRET_KEY
    return hmac.new(key.encode(), value.encode(), hashlib.sha256).hexdigest()


def same_device(stored: str, presented: str) -> bool:
    """Constant-time comparison of two device ids.

    As bytes: hmac.compare_digest raises TypeError on a non-ASCII str, which
    made a header such as "café" a server error on every signed-in request.
    """
    return hmac.compare_digest(str(stored or "").encode("utf-8", "surrogatepass"),
                               str(presented or "").encode("utf-8", "surrogatepass"))


class User(AbstractUser):
    """Custom user keyed by phone, with a hashed transaction PIN.

    `username` is kept (Django requires it) but we authenticate by phone/email.
    """

    # KYC tiers (CBN-style; adjust to your licence). Tier requirements ascend:
    #   There is no Tier 0 (17 Nov 2026): every account starts at Tier 1.
    #   Sign-up cannot finish without a verified phone and BVN, and money still
    #   cannot leave until both are verified (common.http._FIRST_SPEND_CHECKS).
    #   Tier 1 — Verified:   phone + BVN or NIN.
    #   Tier 2 — Enhanced:   + provider-verified interactive liveness.
    #   Tier 3 — Premium:    + residential address verified.
    # See recompute_tier(). The per-tier caps below live on the user, so they apply
    # identically in the app and on WhatsApp.
    TIER_LIMITS = {1: Decimal("50000"), 2: Decimal("200000"), 3: Decimal("5000000")}
    # Per-day aggregate caps by tier, on top of the per-transaction limit.
    DAILY_TRANSFER_LIMITS = {1: Decimal("50000"), 2: Decimal("1000000"), 3: Decimal("5000000")}
    DAILY_BILL_LIMITS = {1: Decimal("20000"), 2: Decimal("100000"), 3: Decimal("500000")}
    # Single transfers at/above this require step-up (face) verification, which is
    # a Tier 2 attribute — so a Tier 1 customer cannot move >= this in one go.
    LARGE_TXN_THRESHOLD = Decimal("100000")

    # Transaction-PIN brute-force policy: after this many wrong PINs in a row,
    # lock further attempts. A stolen session token then can't be used to guess
    # the short PIN (10k combos) that gates money movement.
    #
    # The lockout ESCALATES, because one round of five wrong guesses reads very
    # differently from two. The first is what a real customer does when they have
    # forgotten which PIN they set — an hour is enough to break an accidental
    # loop without stranding them. Sitting out that hour and immediately burning
    # five more is not forgetfulness; it is someone working through a keyspace,
    # so the second lock is a day. That also changes the arithmetic for an
    # attacker: 10k combinations at 5 per day is ~5 years, where at 5 per hour it
    # would be ~three months.
    #
    # Escalation is capped at the 24-hour tier rather than growing without bound.
    # An unbounded ladder mostly punishes the locked-out customer, and the real
    # way out of a repeat lock is a PIN reset (verified identity + a live SMS
    # code), which is deliberately NOT gated on the lock — see _start_pin_reset.
    PIN_MAX_ATTEMPTS = 5
    PIN_LOCKOUT_MINUTES = 30                    # first lock: 30 minutes
    PIN_LOCKOUT_ESCALATED_MINUTES = 24 * 60     # locked again without a correct PIN since

    phone = models.CharField(max_length=20, unique=True, null=True, blank=True)
    # Immutable, non-secret identity used only to namespace durable client-side
    # idempotency attempts. Unlike a token or SECRET_KEY-derived digest it stays
    # stable across sign-ins, token rotation, region moves and secret rotation.
    # Nullable for expand/contract safety: Render currently applies migrations
    # while the previous release is still serving.  That older code does not
    # know this column and can therefore insert NULL during the cutover window.
    # Current code supplies a UUID by default, and session/recipient payloads
    # repair any legacy NULL atomically before exposing the namespace.
    spend_namespace = models.UUIDField(
        default=uuid.uuid4, unique=True, null=True, editable=False,
    )
    #: A limit the CUSTOMER chose for themselves, at or below their tier ceiling.
    #: NULL means "no self-limit" and the tier ceiling applies — deliberately
    #: distinct from 0, which is a customer who has frozen their own spending.
    #: Only ever tightens `transaction_limit`; see that property.
    self_txn_limit = models.DecimalField(max_digits=14, decimal_places=2,
                                        null=True, blank=True)
    transaction_pin = models.CharField(max_length=128, blank=True, default="")
    #: The hash of the PIN chosen at the start of a WhatsApp sign-up. It pays for
    #: nothing until use_signup_pin() makes it the transaction PIN, at the end.
    signup_pin = models.CharField(max_length=128, blank=True, default="", db_default="")
    pin_failed_attempts = models.PositiveSmallIntegerField(default=0)
    pin_locked_until = models.DateTimeField(null=True, blank=True)
    #: Consecutive lockouts with no correct PIN in between — the escalation
    #: counter, not a lifetime tally. Cleared by a correct PIN, by setting a new
    #: PIN, and by an operator unlock, so a customer who locks themselves out
    #: once and then banks normally for months starts from the one-hour tier
    #: again rather than inheriting a day-long lock from last year.
    pin_lockout_strikes = models.PositiveSmallIntegerField(default=0)

    # --- KYC ---
    tier = models.PositiveSmallIntegerField(default=1)
    # BVN/NIN are never read back by the app (the provider re-checks the value at
    # submit time; only the *_verified flags are ever returned), so the raw number
    # is NOT kept at rest — a DB leak then can't expose it. Instead store a keyed
    # HMAC (for audit / duplicate-detection) plus the last 4 digits for support.
    bvn_hash = models.CharField(max_length=64, blank=True, default="")
    bvn_last4 = models.CharField(max_length=4, blank=True, default="")
    bvn_verified = models.BooleanField(default=False)
    # Consent captured on the WhatsApp signup Flow's privacy notice. Recorded,
    # not just displayed: under the Nigeria Data Protection Act the obligation
    # is to be able to DEMONSTRATE that consent was given, so a notice whose
    # acceptance leaves no trace is decorative. The version pins WHICH wording
    # was accepted, because the policy will change and "they agreed" is not an
    # answer to "to what".
    privacy_consent_at = models.DateTimeField(null=True, blank=True)
    privacy_consent_version = models.CharField(max_length=32, blank=True, default="")
    nin_hash = models.CharField(max_length=64, blank=True, default="")
    nin_last4 = models.CharField(max_length=4, blank=True, default="")
    nin_verified = models.BooleanField(default=False)
    face_verified = models.BooleanField(default=False)
    # The highest tier that may apply. 2 holds a verified address until the
    # customer taps Tier 3; Tier 2 applies as soon as the bank confirms it (26 Dec
    # 2026; 1 held it for a tap before). 3 = no cap, the default.
    tier_cap = models.PositiveSmallIntegerField(default=3)
    # Where the bank's Tier 2 check stands when it is not confirmed yet:
    # "pending" (sent, no answer) or "rejected" (the bank refused it). Empty once
    # confirmed, or when nothing was sent.
    tier2_review = models.CharField(max_length=12, blank=True, default="")
    tier2_review_at = models.DateTimeField(null=True, blank=True)
    # The same for the address sent to the bank as its own Tier 3 request
    # (sign-up sends Tier 2 and Tier 3 separately, at the same time). Zitch never
    # raises Tier 3 from the bank's answer: it cannot tell which address or
    # request that answer is about (partnership audit, 10 Oct 2026). "rejected"
    # lets the customer enter the address again; a sent request also sets
    # address_verification_pending.
    tier3_review = models.CharField(max_length=12, blank=True, default="")
    tier3_review_at = models.DateTimeField(null=True, blank=True)
    # Tier 3: a verified residential address. We keep the (non-sensitive) address
    # string for support/records and a verified flag the tier logic reads.
    address = models.CharField(max_length=255, blank=True, default="")
    address_verified = models.BooleanField(default=False)
    # An accepted bank request is not completed address proof. Retain its state
    # so reopening app/chat cannot submit the same verification again.
    address_verification_pending = models.BooleanField(default=False)
    address_verification_requested_at = models.DateTimeField(null=True, blank=True)
    address_verification_account_number = models.CharField(max_length=20, blank=True, default="")
    # Chat-onboarded accounts carry credentials collected over WhatsApp: name,
    # email and PIN, but never a password and never a verified contact channel.
    # The flag gates the app-side upgrade: KYC (and therefore any tier above the
    # unverified floor) stays closed until the email collected in chat is
    # re-verified in the app; the phone re-verifies itself because these accounts
    # have no usable password, so entering the app at all runs the OTP-backed
    # password-reset flow against the same number.
    onboarded_via_whatsapp = models.BooleanField(default=False)
    # Proof the customer controls the SIM, not merely a signed-in messenger.
    # App signup sets it (the signup OTP is exactly this proof). A WhatsApp
    # signup does NOT: a WhatsApp session survives a SIM swap, so possession of
    # the chat is weaker than possession of the number, and the chat KYC flow
    # runs its own SMS round-trip to earn it. Existing accounts are backfilled
    # True by the migration — every one of them came through the app OTP.
    phone_verified = models.BooleanField(default=False)
    # Set by the in-app email OTP round-trip. Deliberately consulted by recovery:
    # an UNVERIFIED chat-collected email is one typo away from being someone
    # else's inbox, so it must never receive a password-reset code.
    email_verified = models.BooleanField(default=False)
    # Tier 3: a verified government-issued ID document (passport / driver's licence
    # / voter's card / NIN slip). Only the verified flag and the document type are
    # retained — never the raw document image.
    id_document_type = models.CharField(max_length=32, blank=True, default="")
    id_document_verified = models.BooleanField(default=False)

    # Profile photo: storage-relative path (e.g. "avatars/3-ab12.png"); resolved
    # to an absolute URL via MEDIA_URL when returned to the app.
    avatar = models.CharField(max_length=255, blank=True, default="")

    #: True for accounts still holding a 4-digit PIN from before the 6-digit
    #: rule. They may still sign in and receive money; they must set a new PIN
    #: before money can leave. Set by data migration, cleared by
    #: set_transaction_pin.
    pin_reset_required = models.BooleanField(default=False)

    #: Transaction PINs are 6 digits. Enforced at the entry points rather than
    #: here, so existing 4-digit hashes stay verifiable — an account keeps
    #: working right up until it is asked to set a new one.
    PIN_LENGTH = 6

    #: Everything set_transaction_pin touches. Callers that save with
    #: update_fields MUST splat this, or the parts they omit are silently
    #: dropped — which is exactly how a WhatsApp PIN reset used to leave the old
    #: PIN's lockout in place, so the customer set a new PIN and still could not
    #: spend. Naming the set once is what stops the surfaces drifting again.
    PIN_UPDATE_FIELDS = ("transaction_pin", "signup_pin", "pin_reset_required",
                         "pin_failed_attempts", "pin_locked_until",
                         "pin_lockout_strikes")

    def set_transaction_pin(self, raw_pin: str) -> None:
        self._put_transaction_pin(make_password(raw_pin))

    def use_signup_pin(self) -> bool:
        """Sign-up is finished: the PIN chosen at its start begins to work."""
        if not self.signup_pin or self.transaction_pin:
            return False
        self._put_transaction_pin(self.signup_pin)
        return True

    def _put_transaction_pin(self, hashed: str) -> None:
        self.transaction_pin = hashed
        self.signup_pin = ""
        # Setting a PIN is what clears the reset demand, whichever surface set
        # it. The flag is the only thing that knows a hash is a short old one:
        # a hash cannot be measured, so the length has to be recorded when it
        # changes rather than inferred later.
        self.pin_reset_required = False
        # A lockout is brute-force state about the PIN being REPLACED, so it
        # cannot outlive it. Every surface that sets a PIN has already proved
        # identity by a route the lock does not gate (the app's password, or the
        # chat's verified-identity + live SMS code), so carrying the lock over
        # would only punish the customer who just did the recovery we told them
        # to do — and on the 24-hour tier that is a day of being unable to pay
        # with a PIN they now know.
        self.pin_failed_attempts = 0
        self.pin_locked_until = None
        self.pin_lockout_strikes = 0

    def check_transaction_pin(self, raw_pin: str) -> bool:
        if not self.transaction_pin:
            return False
        return check_password(raw_pin, self.transaction_pin)

    def set_bvn(self, raw: str) -> None:
        """Store only a keyed hash + the last 4 of the BVN — never the raw number."""
        self.bvn_hash = hash_identifier(raw)
        self.bvn_last4 = (raw or "")[-4:]

    def set_nin(self, raw: str) -> None:
        """Store only a keyed hash + the last 4 of the NIN — never the raw number."""
        self.nin_hash = hash_identifier(raw)
        self.nin_last4 = (raw or "")[-4:]

    @property
    def pin_locked(self) -> bool:
        """True while the transaction PIN is temporarily locked after too many
        wrong attempts (see PIN_MAX_ATTEMPTS / PIN_LOCKOUT_MINUTES)."""
        return self.pin_locked_until is not None and timezone.now() < self.pin_locked_until

    @property
    def pin_lock_is_escalated(self) -> bool:
        """True when the CURRENT lock is a repeat one (the 24-hour tier). Surfaces
        offer the PIN reset here: an hour is worth waiting out, a day is not, and
        a customer on their second lock is the one who most likely cannot
        remember the PIN at all."""
        return self.pin_locked and self.pin_lockout_strikes >= 2

    @property
    def tier_transaction_limit(self) -> Decimal:
        """The ceiling KYC allows at this tier. The compliance bound, and the one
        a customer can never raise."""
        return self.TIER_LIMITS.get(self.tier, self.TIER_LIMITS[1])

    @property
    def transaction_limit(self) -> Decimal:
        """What this account may actually move in one transaction.

        The tier ceiling, unless the customer has set themselves a LOWER one. The
        min() is the whole point and is deliberately not a max(): a self-imposed
        limit is a guardrail against a bad day or a stolen session, so it may only
        ever tighten what KYC already allows. Raising a limit is earned by
        verifying identity, never by asking for it in settings.

        min() also means a stale self-limit can never become a loophole in the
        other direction — a customer who set 500,000 at Tier 3 and later dropped
        to Tier 1 is bounded by Tier 1, not by the number they once chose.
        """
        ceiling = self.tier_transaction_limit
        chosen = self.self_txn_limit
        return min(ceiling, chosen) if chosen is not None else ceiling

    @property
    def daily_transfer_limit(self) -> Decimal:
        return self.DAILY_TRANSFER_LIMITS.get(self.tier, self.DAILY_TRANSFER_LIMITS[1])

    @classmethod
    def shown_daily_transfer_limit(cls, tier: int, banked: bool = True) -> Decimal:
        """The daily transfer limit a customer at `tier` really has, for display.

        A customer with a partner-bank account is also held to the bank's own
        daily spend cap for that tier (wallet.services.bank_spend_error). The
        effective limit is the lower of the two; the Tier 2 configured value was
        restored to N100,000 after a live bank refusal on 20 Dec 2026.
        """
        from utility.wema import bank_tier_limit

        ours = cls.DAILY_TRANSFER_LIMITS.get(tier, cls.DAILY_TRANSFER_LIMITS[1])
        cap = bank_tier_limit(tier, "daily_spend") if banked else None
        return ours if cap is None else min(ours, cap)

    @classmethod
    def shown_transfer_limit(cls, tier: int, banked: bool = True) -> Decimal:
        """The most one transfer can be at `tier`, for display.

        Never more than the day's total: "₦200,000 per transfer, ₦100,000 a day"
        promises a transfer the bank refuses.
        """
        return min(cls.TIER_LIMITS.get(tier, cls.TIER_LIMITS[1]),
                   cls.shown_daily_transfer_limit(tier, banked=banked))

    @property
    def daily_bill_limit(self) -> Decimal:
        return self.DAILY_BILL_LIMITS.get(self.tier, self.DAILY_BILL_LIMITS[1])

    @property
    def tier1_identity_verified(self) -> bool:
        """Either completed bank-supported identity satisfies Tier 1."""
        return self.bvn_verified or self.nin_verified

    def recompute_tier(self) -> None:
        """Derive the KYC tier from the verifications completed (ascending):
        Every account is at least Tier 1: there is no Tier 0 (17 Nov 2026).
        Both sign-ups verify the phone by SMS code and the BVN before they
        finish, and money cannot leave before both are verified
        (common.http._FIRST_SPEND_CHECKS). Tier 2 adds the bank-confirmed face
        check; Tier 3 the verified address. Email is never required."""
        has_identity = self.tier1_identity_verified

        if not self.phone_verified or not has_identity:
            earned = 1
        elif self.face_verified and self.address_verified:
            earned = 3
        elif self.face_verified:
            earned = 2
        else:
            earned = 1
        # A tier the bank confirmed applies once the customer asks for it
        # (tier_cap). The cap never takes away Tier 1.
        self.tier = min(earned, max(1, self.tier_cap))

    def set_address(self, raw: str) -> None:
        self.address = (raw or "").strip()[:255]

    def end_sessions(self) -> int:
        """Sign this account out of every phone and console now, and stop its
        alerts going to those phones (the app registers again at sign-in).
        Returns how many sessions were open."""
        ended = self.tokens.all().delete()[0]
        self.refresh_tokens.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
        self.push_devices.filter(enabled=True).update(enabled=False)
        return ended

    class Meta(AbstractUser.Meta):
        indexes = [
            # sign-in matches email case-insensitively (Q(email__iexact=...)); a
            # functional LOWER(email) index turns that branch from a full user-table
            # scan into an index lookup — sign-in is both hot and a brute-force
            # target, so the scan is a DoS amplifier as the user table grows.
            models.Index(Lower("email"), name="user_email_lower_idx"),
        ]
        constraints = [
            # Wema rejects reused BVNs/NINs.  Enforce the same ownership boundary
            # locally (scoped to non-empty hashes so unverified users coexist).
            models.UniqueConstraint(
                fields=["bvn_hash"], condition=~models.Q(bvn_hash=""),
                name="uniq_user_bvn_hash",
            ),
            models.UniqueConstraint(
                fields=["nin_hash"], condition=~models.Q(nin_hash=""),
                name="uniq_user_nin_hash",
            ),
        ]

    def __str__(self):
        return self.phone or self.email or self.username


class PremblyFaceSession(models.Model):
    """A server-created live camera session; never stores biometric images."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="prembly_face_sessions")
    state = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    provider_session_id = models.CharField(max_length=160, unique=True, null=True)
    widget_id = models.CharField(max_length=128)
    identity_type = models.CharField(max_length=8)
    identity_hash = models.CharField(max_length=64)
    credential_stamp = models.CharField(max_length=64)
    status = models.CharField(max_length=16, default="starting")
    created = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    verified_at = models.DateTimeField(null=True)
    # What the face check is for. "tier2_liveness" upgrades the customer;
    # "login" only confirms it is them signing in on a new device and changes
    # nothing about their verification. A session never serves the other purpose.
    purpose = models.CharField(max_length=24, default="tier2_liveness")


class LoginChallenge(models.Model):
    """A sign-in from a device this account has never used, waiting for a face check.

    The password was right, but no session exists yet: tokens are issued only once
    a Prembly face check for this account passes (accounts.views.signin_face_status).
    The raw challenge is returned once and only its hash is kept; it is bound to the
    device that signed in, expires quickly, allows a few failed checks, and is used
    at most once.
    """

    TTL_MINUTES = 15
    MAX_FAILED_CHECKS = 3

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="login_challenges")
    key = models.CharField(max_length=64, unique=True)
    device_id = models.CharField(max_length=64, blank=True, default="")
    face_session = models.ForeignKey(PremblyFaceSession, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="login_challenges")
    failed_checks = models.PositiveSmallIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)


class IdentityProof(models.Model):
    """Durable proof that a sensitive identity was verified by a trusted rail.

    User.bvn_verified/User.nin_verified are convenient current-state flags; this
    model records why the flag is allowed to stay true after a refresh or repair.
    It deliberately stores only the keyed identity hash and last four digits.
    """

    BVN = "bvn"
    NIN = "nin"
    WEMA_WALLET_OTP = "wema_wallet_otp"
    WEMA_FACE = "wema_face"
    WEMA_TIER2 = "wema_tier2"
    IDENTITY_PROVIDER_OTP = "identity_provider_otp"

    IDENTITY_CHOICES = ((BVN, "BVN"), (NIN, "NIN"))
    SOURCE_CHOICES = (
        (WEMA_WALLET_OTP, "Wema wallet OTP"),
        (WEMA_FACE, "Wema hosted face verification"),
        (WEMA_TIER2, "Wema Tier 2 upgrade"),
        (IDENTITY_PROVIDER_OTP, "Identity provider OTP"),
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="identity_proofs")
    identity_type = models.CharField(max_length=8, choices=IDENTITY_CHOICES)
    identity_hash = models.CharField(max_length=64)
    identity_last4 = models.CharField(max_length=4, blank=True, default="")
    source = models.CharField(max_length=32, choices=SOURCE_CHOICES)
    provider_reference = models.CharField(max_length=128, blank=True, default="")
    # Provider-returned legal name, retained only after ownership verification.
    # Mutable profile names are never an authority for a bank account name.
    verified_name = models.CharField(max_length=150, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "identity_type", "identity_hash", "source"],
                name="uniq_identity_proof_source",
            ),
        ]


def record_identity_proof(user: User, identity_type: str, raw_or_hash: str, *,
                          source: str, provider_reference: str = "",
                          prehashed: bool = False, verified_name: str = "",
                          last4: str = "") -> IdentityProof:
    identity_hash = raw_or_hash if prehashed else hash_identifier(raw_or_hash)
    last4 = last4 if prehashed else (raw_or_hash or "")[-4:]
    defaults = {"identity_last4": last4, "provider_reference": provider_reference[:128]}
    if verified_name:
        defaults["verified_name"] = " ".join(verified_name.split())[:150]
    proof, _ = IdentityProof.objects.update_or_create(
        user=user,
        identity_type=identity_type,
        identity_hash=identity_hash,
        source=source,
        defaults=defaults,
    )
    return proof


def identity_has_proof(user: User, identity_type: str, identity_hash: str = "") -> bool:
    qs = IdentityProof.objects.filter(user=user, identity_type=identity_type)
    if identity_hash:
        qs = qs.filter(identity_hash=identity_hash)
    return qs.exists()


def rehydrate_verified_identity_flags(user: User) -> list[str]:
    """Restore BVN/NIN flags from durable ownership proof.

    This is deliberately one-way. A read path may repair a missing flag, but it
    must never clear a verified identity and send the customer back to BVN/NIN.
    Historical reconciliation marked attempts verified when an account was
    attached, without proving OTP ownership. Attempt status alone cannot restore
    identity. Completed OTP flows now write IdentityProof atomically.
    """
    # A status request can race with a callback completing verification. Derive
    # the tier from the locked, current row, never an earlier request's flags.
    with transaction.atomic():
        current = User.objects.select_for_update().get(pk=user.pk)
        fields = _rehydrate_locked_identity_flags(current)
        for field in ("phone_verified", "email_verified", "bvn_verified", "nin_verified",
                      "bvn_hash", "nin_hash", "bvn_last4", "nin_last4", "face_verified",
                      "address_verified", "tier"):
            setattr(user, field, getattr(current, field))
        return fields


def _rehydrate_locked_identity_flags(user: User) -> list[str]:
    from wallet.models import WemaFaceSession

    fields: list[str] = []
    for identity_type, flag, hash_field, last4_field in (
        (IdentityProof.BVN, "bvn_verified", "bvn_hash", "bvn_last4"),
        (IdentityProof.NIN, "nin_verified", "nin_hash", "nin_last4"),
    ):
        if getattr(user, flag, False):
            continue
        proof = (
            IdentityProof.objects.filter(user=user, identity_type=identity_type)
            .order_by("-created")
            .first()
        )
        source_hash = proof.identity_hash if proof else ""
        source_last4 = proof.identity_last4 if proof else ""
        # A NUBAN can arrive before ownership is proved. Neither an account
        # number nor a pending OTP attempt is evidence that its owner passed KYC.
        # A successful Wema face callback is also durable identity proof. This
        # fallback matters when face verification commits before account recovery:
        # the later WhatsApp read must not reopen BVN/NIN just because the
        # provisioning attempt was never created or was left pending.
        if not source_hash:
            face = (
                WemaFaceSession.objects.filter(
                    user=user,
                    identity_type=identity_type,
                    status=WemaFaceSession.VERIFIED,
                )
                .order_by("-updated")
                .first()
            )
            source_hash = face.identity_hash if face else ""
            # Face sessions retain only the keyed hash; it cannot reveal last4.
            source_last4 = ""
        if not source_hash:
            continue
        stored_hash = getattr(user, hash_field)
        if stored_hash and not hmac.compare_digest(stored_hash, source_hash):
            # Evidence for one identity cannot verify a different stored value.
            continue
        setattr(user, hash_field, getattr(user, hash_field) or source_hash)
        setattr(user, last4_field, getattr(user, last4_field) or source_last4)
        setattr(user, flag, True)
        fields.extend([hash_field, last4_field, flag])
    previous_tier = user.tier
    user.recompute_tier()
    if user.tier != previous_tier:
        fields.append("tier")
    if not fields:
        return []
    try:
        with transaction.atomic():
            user.save(update_fields=fields)
    except IntegrityError:
        # Do not return a verified in-memory user after the ownership constraint
        # rejected the write. Keep both the DB and the response unverified.
        user.refresh_from_db(fields=fields + ["tier"])
        log.warning("identity_flag_rehydrate_conflict user=%s fields=%s", user.id, fields)
        return []
    return fields


class AccessToken(models.Model):
    """Opaque bearer token for the app's `access_token`.

    Only the SHA-256 hash of the token is stored — never the token itself — so a
    database leak (backup, SQLi, stray query log) can't be replayed as a live
    session, the same reason passwords are hashed. The raw token exists only in
    the issuing response and the client's keychain. SHA-256 (not a slow KDF) is
    correct here: the token is 256 bits of CSPRNG output, so there is nothing to
    brute-force.
    """

    # A token is minted for exactly one surface. An `app` token drives the mobile
    # app; an `admin` token drives the staff back-office. They are NOT
    # interchangeable: a stolen app token must never reach an admin endpoint, and
    # admin tokens expire far sooner (ADMIN_TOKEN_TTL_HOURS). `resolve` enforces
    # the split, so scope is a hard boundary, not a hint.
    APP = "app"
    ADMIN = "admin"
    SCOPES = [(APP, APP), (ADMIN, ADMIN)]

    key = models.CharField(max_length=64, unique=True, db_index=True)  # sha256 hex of the token
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="tokens")
    scope = models.CharField(max_length=8, choices=SCOPES, default=APP, db_index=True)
    # New mobile sessions are bound to the per-install keychain identifier sent on
    # the request that authenticated them.  Existing rows remain unbound so this can
    # deploy without signing every tester out; every newly issued app token is bound.
    # The identifier is not a hardware ID or a secret, but requiring the same value
    # stops a bearer copied out of logs/storage from working on a different client.
    device_id = models.CharField(max_length=64, blank=True, default="")
    # Stable across access-token refreshes: orders notification ownership by
    # authentication, not by the last bearer renewal or network arrival.
    session_started_at = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    @staticmethod
    def _hash(raw: str) -> str:
        return hashlib.sha256((raw or "").encode()).hexdigest()

    @classmethod
    def revoke_session(cls, user_id: int, session_started_at) -> int:
        """Delete every access token minted for one sign-in. Returns the count."""
        if session_started_at is None:
            return 0
        return cls.objects.filter(user_id=user_id,
                                  session_started_at=session_started_at).delete()[0]

    @classmethod
    def issue(cls, user, scope: str = APP, device_id: str = "", session_started_at=None) -> "AccessToken":
        """Create a session token. The DB stores only the hash; the returned
        instance carries the RAW token on `.key` (in memory, unsaved) for the
        caller to hand to the client — do not re-save the instance afterwards.

        `scope` binds the token to a surface (app vs admin) — mint admin tokens
        with `scope=AccessToken.ADMIN` so they resolve only on staff endpoints
        and inherit the shorter admin TTL."""
        raw = secrets.token_hex(32)
        bound_device = (device_id or "").strip()[:64] if scope == cls.APP else ""
        tok = cls.objects.create(key=cls._hash(raw), user=user, scope=scope,
                                 device_id=bound_device,
                                 session_started_at=session_started_at or timezone.now())
        tok.key = raw  # transient: expose the raw token to the caller without persisting it
        return tok

    @classmethod
    def resolve(cls, key: str, required_scope: str | None = None,
                device_id: str | None = None):
        """Resolve a raw token to its user, or None if it is unknown, expired,
        out of scope, or belongs to a deactivated account.

        `required_scope` (when given) rejects a token minted for a different
        surface — an app token presented to an admin endpoint resolves to None
        even though the row is otherwise valid. Admin-scoped tokens expire after
        ADMIN_TOKEN_TTL_HOURS; app tokens after TOKEN_TTL_HOURS."""
        if not key:
            return None
        try:
            tok = cls.objects.select_related("user").get(key=cls._hash(key))
        except cls.DoesNotExist:
            return None
        if required_scope is not None and tok.scope != required_scope:
            return None
        # `None` is the trusted non-HTTP compatibility path used by internal code and
        # tests. HTTP always supplies a string (possibly empty), so stripping the
        # header cannot bypass a binding.
        if tok.device_id and device_id is not None:
            presented_device = (device_id or "").strip()[:64]
            if not same_device(tok.device_id, presented_device):
                log.warning("session_device_mismatch user=%s token=%s", tok.user_id,
                            tok.pk)
                return None
        if tok.scope == cls.ADMIN:
            ttl_hours = getattr(settings, "ADMIN_TOKEN_TTL_HOURS", 2)
        else:
            ttl_hours = settings.TOKEN_TTL_HOURS
        if timezone.now() - tok.created > timedelta(hours=ttl_hours):
            tok.delete()
            return None
        # A frozen / deactivated account must lose every live session
        # immediately — freezing a user revokes their tokens, but a token that
        # slips through (race, cached lookup) is still refused here.
        if not tok.user.is_active:
            return None
        return tok.user

    def __str__(self):
        return f"{self.user} · {self.key[:8]}…"


class RefreshToken(models.Model):
    """The long-lived half of a mobile session, used only to mint access tokens.

    The problem it solves: TOKEN_TTL_HOURS is 24, so the app signed a customer
    out once a day and biometric sign-in fell back to email+password. The two
    ways to stop that are raising the access-token window or adding this. Raising
    the window is strictly worse — an access token travels on every single API
    call, so a longer life multiplies the value of one intercepted or
    log-scraped bearer, and there is no way to end it early short of deleting
    the row. A refresh token is presented to exactly ONE endpoint, rotates on
    every use, and can be revoked as a family. So the access token gets SHORTER,
    not longer, and this carries the session.

    Three properties do the security work:

    * **Rotation.** Each refresh mints a new refresh token and burns the old
      one. A stolen token is therefore only useful until the real client next
      refreshes.
    * **Reuse detection.** Because rotation burns the old token, a SECOND
      presentation of one is proof that two parties hold it — the definition of
      a theft. That revokes the whole family, so the attacker and the victim are
      both signed out and the victim notices, which is the outcome to want.
      Silently issuing a fresh token to whoever asked would hide the breach.
    * **An absolute ceiling.** Rotation alone lets a family live forever. The
      family expires REFRESH_ABSOLUTE_DAYS after the password was last proven,
      so a session cannot outlive the credential behind it indefinitely.

    Only the SHA-256 hash is stored, for the same reason as AccessToken: 256 bits
    of CSPRNG output has nothing to brute-force, and a leaked backup must not be
    replayable.
    """

    key = models.CharField(max_length=64, unique=True, db_index=True)  # sha256 hex
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="refresh_tokens")
    # Every token minted from one sign-in shares a family id, so reuse detection
    # can revoke the whole chain rather than the single presented row — which
    # would leave the thief's newer token working.
    family = models.CharField(max_length=32, db_index=True)
    # Bound to the install that signed in, exactly as the access token is: a
    # refresh token lifted from storage or a log must not work on another client.
    device_id = models.CharField(max_length=64, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    # When the family began — carried forward across rotations so the absolute
    # ceiling measures from the sign-in, not from the last refresh.
    family_started = models.DateTimeField(default=timezone.now)
    # Set when this row is spent. A spent row is KEPT (not deleted) because its
    # existence is what makes a replay detectable.
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    # The hash of the token this one was rotated into. It is what lets a retry
    # after a lost reply be told apart from a theft (see _retry_after_lost_reply).
    # db_default: the release still serving during a deploy creates tokens
    # without this column (predeploy.sh migrates before the switch).
    replaced_by = models.CharField(max_length=64, blank=True, default="", db_default="")

    class Meta:
        indexes = [models.Index(fields=["user", "family"])]

    #: Why a refresh was refused. The endpoint maps all of them to one 401
    #: message — telling a caller WHICH of these it hit is a free oracle — but
    #: they are distinguished here so the logs and the tests can tell a routine
    #: expiry from a live token theft.
    UNKNOWN = "unknown"
    REUSED = "reused"
    REVOKED = "revoked"
    EXPIRED = "expired"
    DEVICE = "device_mismatch"
    INACTIVE = "inactive"

    @staticmethod
    def _hash(raw: str) -> str:
        return hashlib.sha256((raw or "").encode()).hexdigest()

    @classmethod
    def _idle_ttl(cls) -> timedelta:
        return timedelta(days=int(getattr(settings, "REFRESH_TOKEN_TTL_DAYS", 30)))

    @classmethod
    def _absolute_ttl(cls) -> timedelta:
        return timedelta(days=int(getattr(settings, "REFRESH_ABSOLUTE_DAYS", 90)))

    @classmethod
    def issue(cls, user, device_id: str = "", family: str = "",
              family_started=None) -> "RefreshToken":
        """Mint a refresh token. As with AccessToken.issue, the returned instance
        carries the RAW token on `.key` in memory and the DB holds only its hash,
        so the instance must not be re-saved."""
        raw = secrets.token_hex(32)
        tok = cls.objects.create(
            key=cls._hash(raw), user=user,
            family=family or secrets.token_hex(16),
            device_id=(device_id or "").strip()[:64],
            family_started=family_started or timezone.now())
        tok.key = raw  # transient
        return tok

    @classmethod
    def revoke_family(cls, user_id: int, family: str) -> int:
        """Kill every token in one sign-in's chain. Returns the number closed.

        The chain's access tokens go with it. They were left alone, so when a
        stolen refresh token was detected and the chain closed, the access token
        the thief had already minted kept working until it expired.
        """
        started = cls.objects.filter(user_id=user_id, family=family).values_list(
            "family_started", flat=True).first()
        AccessToken.revoke_session(user_id, started)
        return cls.objects.filter(user_id=user_id, family=family,
                                  revoked_at__isnull=True).update(
            revoked_at=timezone.now())

    @classmethod
    def rotate(cls, raw: str, device_id: str | None = None):
        """Spend `raw` and return (new_refresh_token, user), or (None, reason).

        Row-locked and single-statement-guarded: two requests racing with the
        same token must not both succeed, because "two holders" is precisely the
        signal reuse detection exists to catch. The winning UPDATE is conditional
        on used_at still being NULL, so the loser is treated as a replay.
        """
        from django.db import transaction as db_transaction

        if not raw:
            return None, cls.UNKNOWN
        with db_transaction.atomic():
            tok = (cls.objects.select_for_update()
                   .select_related("user")
                   .filter(key=cls._hash(raw)).first())
            if tok is None:
                return None, cls.UNKNOWN
            now = timezone.now()
            if tok.used_at is not None:
                retried = cls._retry_after_lost_reply(tok, device_id, now)
                if retried is not None:
                    return retried, tok.user
                # A second presentation of a spent token: the real client and
                # someone else both hold this chain. End the whole family.
                revoked = cls.revoke_family(tok.user_id, tok.family)
                log.warning("refresh_token_reuse user=%s family=%s revoked=%s",
                            tok.user_id, tok.family, revoked)
                return None, cls.REUSED
            if tok.revoked_at is not None:
                return None, cls.REVOKED
            if (now - tok.created > cls._idle_ttl()
                    or now - tok.family_started > cls._absolute_ttl()):
                return None, cls.EXPIRED
            # Same binding rule as the access token, including the `None`
            # compatibility path for internal callers and tests. HTTP always
            # passes a string, so stripping the header cannot bypass a binding.
            if tok.device_id and device_id is not None:
                if not same_device(tok.device_id, (device_id or "").strip()[:64]):
                    log.warning("refresh_device_mismatch user=%s family=%s",
                                tok.user_id, tok.family)
                    return None, cls.DEVICE
            if not tok.user.is_active:
                return None, cls.INACTIVE
            # Conditional burn — the loser of a race sees 0 rows updated and is
            # sent back through the reuse path on its next attempt.
            burned = cls.objects.filter(pk=tok.pk, used_at__isnull=True).update(used_at=now)
            if not burned:
                return None, cls.REUSED
            fresh = cls.issue(tok.user, device_id=tok.device_id,
                              family=tok.family, family_started=tok.family_started)
            cls.objects.filter(pk=tok.pk).update(replaced_by=cls._hash(fresh.key))
        return fresh, tok.user

    @classmethod
    def _retry_grace(cls) -> timedelta:
        return timedelta(seconds=max(0, int(getattr(
            settings, "REFRESH_RETRY_GRACE_SECONDS", 120))))

    @classmethod
    def _retry_after_lost_reply(cls, tok, device_id, now):
        """A new token for a client whose last refresh reply never arrived, or None.

        The server rotates and commits, then the reply is lost on a bad network.
        The app still holds the old token, so its next refresh presents a spent
        one. That used to be read as theft: the family was revoked, the customer
        was signed out, and a `refresh_token_reuse` line was logged for what was
        a dropped connection.

        It is treated as a retry only when all of these hold, and the caller
        holds this row's lock:

        * the token is bound to a device and the same device presents it;
        * it was spent no longer ago than REFRESH_RETRY_GRACE_SECONDS (0 turns
          this off);
        * the token it was rotated into has never been presented, which is what
          a lost reply looks like and what a thief racing the real client
          cannot keep true for long.

        The undelivered replacement is then burned without a successor of its
        own, so it can never use this path. If anyone does hold it (the theft
        case: the real client got its reply, and a thief replayed the old token
        inside the window), presenting it is an ordinary replay that ends the
        family. Theft is still detected at the real client's next refresh, as it
        is for a thief holding the current token; it is not hidden.
        """
        grace = cls._retry_grace()
        if not grace or tok.revoked_at is not None or not tok.replaced_by:
            return None
        if not tok.device_id or device_id is None or not same_device(
                tok.device_id, (device_id or "").strip()[:64]):
            return None
        if now - tok.used_at > grace or not tok.user.is_active:
            return None
        if (now - tok.created > cls._idle_ttl()
                or now - tok.family_started > cls._absolute_ttl()):
            return None
        replacement = (cls.objects.select_for_update()
                       .filter(key=tok.replaced_by, user_id=tok.user_id,
                               family=tok.family).first())
        if (replacement is None or replacement.used_at is not None
                or replacement.revoked_at is not None):
            return None
        cls.objects.filter(pk=replacement.pk).update(used_at=now)
        fresh = cls.issue(tok.user, device_id=tok.device_id,
                          family=tok.family, family_started=tok.family_started)
        cls.objects.filter(pk=tok.pk).update(replaced_by=cls._hash(fresh.key))
        log.info("refresh_retry_after_lost_reply user=%s family=%s",
                 tok.user_id, tok.family)
        return fresh

    def __str__(self):
        return f"{self.user} · {self.family[:8]}…"


class OTP(models.Model):
    """One-time code sent during phone verification or account recovery.

    `purpose` keeps a recovery code from being accepted by the signup verifier
    (which would mint a token for an existing account without a password) and
    vice-versa — each verifier filters to its own purpose.
    """

    SIGNUP = "signup"
    RESET = "reset"
    EMAIL = "email"           # in-app verification of a chat-collected email
    PIN_RESET = "pin_reset"   # app forgot-PIN: replaces an existing PIN with the password
    PURPOSES = [(SIGNUP, SIGNUP), (RESET, RESET), (EMAIL, EMAIL), (PIN_RESET, PIN_RESET)]

    phone = models.CharField(max_length=20, db_index=True)
    # The raw 6-digit code is NEVER stored — only its keyed hash. A 6-digit code
    # has just 10^6 possibilities, so a plain SHA-256 would be trivially reversed
    # from a DB leak; HMAC with a server-side secret means an attacker needs the
    # secret too. Without this, a leaked backup / read replica / SQL-injection
    # would hand out live signup codes (which authenticate straight into the
    # matching account) and reset codes (which reset the password).
    code_hash = models.CharField(max_length=64)
    email = models.EmailField(blank=True, default="")
    purpose = models.CharField(max_length=10, choices=PURPOSES, default=SIGNUP)
    created = models.DateTimeField(auto_now_add=True)
    used = models.BooleanField(default=False)
    attempts = models.PositiveSmallIntegerField(default=0)

    EXPIRY_MINUTES = 10
    MAX_ATTEMPTS = 5          # wrong guesses before a code is burned
    RESEND_COOLDOWN_SECONDS = 20  # min gap between codes for a phone

    @staticmethod
    def hash_code(raw: str) -> str:
        """Keyed HMAC-SHA256 of a one-time code. Keyed with OTP_HASH_KEY (which
        defaults to SECRET_KEY) so the tiny code space is not offline-brute-forceable
        from a DB leak. Codes are single-use and expire in EXPIRY_MINUTES, so —
        unlike the BVN/NIN hash — surviving a key rotation does not matter: a
        rotation only invalidates codes still in flight, which lapse in minutes."""
        key = getattr(settings, "OTP_HASH_KEY", "") or settings.SECRET_KEY
        return hmac.new(key.encode(), (raw or "").encode(), hashlib.sha256).hexdigest()

    def verify_code(self, raw: str) -> bool:
        """Constant-time compare of a submitted code against the stored hash.

        TEST-ONLY signup bypass: when BOTH settings.TEST_OTP["PHONE"] and ["CODE"]
        are set, that one phone accepts the fixed code only for SIGNUP. Password
        reset never accepts it; a leaked test pair therefore cannot take over an
        established account. Use is logged without the number, and go-live
        preflight hard-fails while configured.
        """
        test = settings.TEST_OTP
        if (self.purpose == self.SIGNUP and test["PHONE"] and test["CODE"]
                and self.phone == test["PHONE"]
                and hmac.compare_digest(raw or "", test["CODE"])):
            log.warning("test_otp_bypass_used purpose=%s — TEST_OTP is set; "
                        "REMOVE TEST_OTP_PHONE/TEST_OTP_CODE before go-live", self.purpose)
            return True
        return hmac.compare_digest(self.code_hash, self.hash_code(raw))

    @classmethod
    def issue(cls, phone, code, email="", purpose=None):
        """Create an OTP row, storing only the hash of `code`."""
        return cls.objects.create(
            phone=phone, code_hash=cls.hash_code(code),
            email=email, purpose=purpose or cls.SIGNUP)

    @property
    def is_expired(self) -> bool:
        return timezone.now() - self.created > timedelta(minutes=self.EXPIRY_MINUTES)

    @property
    def too_many_attempts(self) -> bool:
        return self.attempts >= self.MAX_ATTEMPTS

    def __str__(self):
        return f"{self.phone} · {self.purpose}"


class KnownDevice(models.Model):
    """A device install this user has authenticated from before.

    The point is the *negative*: "this account has never signed in from here" is the
    signal that separates a stolen password from the real customer on a new handset.
    A device being listed here proves nothing on its own — the id is a client-supplied
    value and an attacker on a compromised phone inherits a legitimate one.

    Rows are written by `common.risk.remember_device` on first sight and refreshed at
    most hourly, so this does not become a write per API call.

    `enrolment` records how the device came to be remembered. A device let in
    without a face check only because the new-device check was suspended
    (settings.NEW_DEVICE_SIGNIN_FACE_CHECK off) is not trusted once the check is
    back: it is checked like a new device, and passing makes it trusted. Rows from
    before this was recorded are LEGACY and stay trusted, as they always were.
    """

    LEGACY = ""                          # remembered before enrolment was recorded
    SIGNUP = "signup"                    # the phone whose SMS code created the account
    FACE_CHECK = "face_check"            # passed the new-device face check
    NOT_REQUIRED = "not_required"        # no check was due: first device, or none can run
    CHECK_SUSPENDED = "check_suspended"  # let in unchecked because the check was off
    ENROLMENT_CHOICES = [(LEGACY, "Before enrolment was recorded"), (SIGNUP, "Sign-up"),
                         (FACE_CHECK, "Face check"), (NOT_REQUIRED, "No check due"),
                         (CHECK_SUSPENDED, "Check suspended")]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="known_devices")
    # The per-install id from lib/deviceIntegrity.ts (keychain-persisted, not a
    # hardware identifier).
    device_id = models.CharField(max_length=64)
    os = models.CharField(max_length=16, blank=True, default="")
    model = models.CharField(max_length=48, blank=True, default="")
    brand = models.CharField(max_length=32, blank=True, default="")
    last_ip = models.CharField(max_length=64, blank=True, default="")
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now_add=True)
    # db_default too: the release still serving during a deploy inserts rows
    # without this column, and they must land as LEGACY, as they would have.
    enrolment = models.CharField(max_length=16, blank=True, default=LEGACY, db_default=LEGACY,
                                 choices=ENROLMENT_CHOICES)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "device_id"], name="uniq_user_device"),
        ]
        indexes = [models.Index(fields=["user", "-last_seen"], name="device_user_seen_idx")]

    @property
    def trusted(self) -> bool:
        """Known for the new-device sign-in check (see `enrolment`)."""
        return self.enrolment != self.CHECK_SUSPENDED

    def __str__(self):
        return f"u_{self.user_id} {self.device_id[:12]} {self.model}"


class PushDevice(models.Model):
    """One Expo push token belonging to an authenticated app installation.

    Tokens can rotate and a shared handset can later sign in as another user, so
    ``token`` is globally unique and registration transfers ownership atomically.
    The install id lets logout revoke only this phone's notifications instead of
    silencing every device on the account.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="push_devices")
    token = models.CharField(max_length=255, unique=True)
    device_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    platform = models.CharField(max_length=16, blank=True, default="")
    enabled = models.BooleanField(default=True)
    # Retained even when disabled so delayed requests cannot restore an older
    # customer's binding after logout, rotation, or provider invalidation.
    session_started_at = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"u_{self.user_id} {self.platform} {self.token[:24]}…"


class OperatorLoginCode(models.Model):
    """A one-time code emailed to an operator at sign-in: the console's second factor.

    The password alone no longer opens the operator console, the admin API or
    the Django admin. After a correct password, a 6-digit code goes to the email
    address on the operator's account, and sign-in finishes only with that code.
    An operator who has set up an authenticator app uses that instead.

    Like OTP, only a keyed hash of the code is stored. A code lasts ten minutes,
    allows five wrong tries, works once, and a newer code replaces older ones.
    """

    EXPIRY_MINUTES = 10
    MAX_ATTEMPTS = 5
    RESEND_AFTER_SECONDS = 60      # a repeat sign-in within this reuses the code just sent
    MAX_PER_HOUR = 10              # codes sent to one operator per hour

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="operator_login_codes")
    code_hash = models.CharField(max_length=64)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    used = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=["user", "-created"], name="opcode_user_created")]

    @property
    def is_expired(self) -> bool:
        return timezone.now() - self.created > timedelta(minutes=self.EXPIRY_MINUTES)

    def matches(self, raw: str) -> bool:
        return hmac.compare_digest(self.code_hash, OTP.hash_code(raw))

    def __str__(self):
        return f"login code for user {self.user_id}"


class OperatorTotp(models.Model):
    """A staff member's TOTP second factor.

    Scoped to OPERATORS, not customers: an operator session can credit wallets, decide
    KYC and change runtime settings, so a stolen operator password is worth far more
    than a customer's. Customers are protected by the transaction PIN instead, which is
    a second factor on the thing that matters (money) rather than on sign-in.

    The seed is application-encrypted before it reaches the database.  That does not
    defeat a fully compromised app host, but it materially protects SQL-only access,
    copied backups and accidental query exports.  Key material lives outside the
    database and supports a first-writes/rest-decrypt rotation list.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                related_name="operator_totp")
    secret = models.CharField(max_length=255)
    # Enrolment is two-step: a secret is issued, then proved with a live code. An
    # unconfirmed row must NOT gate login, or a half-finished enrolment locks the
    # operator out of the portal with no way back in.
    confirmed = models.BooleanField(default=False)
    # The last step consumed, so a code cannot be replayed inside its own window.
    last_step = models.BigIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    def plaintext_secret(self) -> str:
        """Return the seed in memory, failing closed if ciphertext is damaged."""
        from cryptography.fernet import InvalidToken

        from .secret_fields import decrypt_operator_totp

        try:
            return decrypt_operator_totp(self.secret)
        except InvalidToken:
            log.error("operator_totp_decrypt_failed user=%s", self.user_id)
            return ""

    def save(self, *args, **kwargs):
        # Centralize encryption in the model so admin scripts and future call sites
        # cannot accidentally persist a raw seed.  Include the field when a narrow
        # update_fields save (e.g. burning a TOTP step) also upgrades legacy plaintext.
        from cryptography.fernet import InvalidToken

        from .secret_fields import decrypt_operator_totp, encrypt_operator_totp

        try:
            # Decrypt+encrypt also rotates a ciphertext written under an older key
            # whenever the operator next consumes a code and burns last_step.
            encrypted = encrypt_operator_totp(decrypt_operator_totp(self.secret))
        except InvalidToken:
            # Preserve damaged ciphertext for incident analysis.  Authentication
            # already fails closed in plaintext_secret().
            encrypted = self.secret
        changed = encrypted != self.secret
        self.secret = encrypted
        if changed and kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"secret"}
        return super().save(*args, **kwargs)

    def __str__(self):
        state = "confirmed" if self.confirmed else "pending"
        return f"{self.user_id} totp ({state})"


def user_by_unique_email(email, queryset=None):
    """The one account with this email, or None when none or several share it.

    Emails are not unique in the table (older rows, and channels that store an
    unverified address), so `.first()` on an email could pick someone else's
    account. An ambiguous email resolves to nobody.
    """
    email = (email or "").strip()
    if not email:
        return None
    qs = User.objects.all() if queryset is None else queryset
    matches = list(qs.filter(email__iexact=email)[:2])
    return matches[0] if len(matches) == 1 else None


def email_in_use(email, exclude_pk=None) -> bool:
    email = (email or "").strip()
    if not email:
        return False
    qs = User.objects.filter(email__iexact=email)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    return qs.exists()
