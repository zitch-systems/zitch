"""Bounded, server-side filtering for the staff portal's read endpoints."""
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import wraps
from zoneinfo import ZoneInfo

from django.db.models import Case, Exists, OuterRef, Q, Value, When
from django.db.models.functions import Concat

from accounts.models import User
from common.http import fail, whole_number
from common.phones import normalize_nigerian_mobile
from wallet.models import FundingIntent, ReversalEvidence, Transaction
from whatsapp.models import ConversationState, WhatsAppLink

LAGOS = ZoneInfo("Africa/Lagos")


class InvalidFilter(ValueError):
    pass


def filtered(view):
    """Keep bad filter input distinct from no filter, especially user_id."""
    @wraps(view)
    def read(request):
        try:
            return view(request, Filters(request.data))
        except InvalidFilter as exc:
            return fail(str(exc), code="invalid_filter")
    return read


class Filters:
    def __init__(self, data):
        self.data = data
        self.q = self.text("q")
        self.page = self.integer("page", 1)
        self.size = self.integer("page_size", None, maximum=100)
        self.start = self.day("from")
        self.end = self.day("to")
        if self.start and self.end and self.start > self.end:
            raise InvalidFilter("Start date must be on or before end date.")

    def text(self, key):
        value = self.data.get(key, "")
        if not isinstance(value, str) or len(value) > 160:
            raise InvalidFilter(f"Invalid {key}. Use up to 160 characters.")
        return value.strip()

    def choice(self, key, choices):
        value = self.text(key).lower()
        if value in ("", "all"):
            return ""
        if value not in choices:
            raise InvalidFilter(f"Invalid {key} filter.")
        return value

    def integer(self, key, default, maximum=2**63 - 1):
        if key not in self.data:
            return default
        value = whole_number(self.data[key])
        if value is None or not 1 <= value <= maximum:
            raise InvalidFilter(f"Invalid {key}.")
        return value

    def day(self, key):
        value = self.text(key)
        if not value:
            return None
        try:
            d = date.fromisoformat(value)
            if d.isoformat() == value and 1900 <= d.year <= 9998:
                return datetime.combine(d, time.min, tzinfo=LAGOS)
        except ValueError:
            pass
        raise InvalidFilter("Use a valid date in YYYY-MM-DD format.")

    def dates(self, qs, field="created"):
        if self.start:
            qs = qs.filter(**{field + "__gte": self.start})
        if self.end:
            qs = qs.filter(**{field + "__lt": self.end + timedelta(days=1)})
        return qs

    def amount(self, key):
        raw = str(self.data.get(key, "")).strip()
        if not raw:
            return None
        if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", raw):
            raise InvalidFilter("Enter a non-negative amount with up to two decimal places.")
        return Decimal(raw)

    def paginate(self, qs, default=100):
        total = qs.count()
        size = self.size or default
        # A resolution or a handover can remove the last result on a page.
        page = min(self.page, max(1, (total + size - 1) // size))
        start = (page - 1) * size
        return qs[start:start + size], {"total": total, "page": page, "page_size": size}


def customer_matches(q):
    """Use a subquery for related records, without joining or loading all matches."""
    qs = User.objects.all()
    if not q:
        return qs
    if re.fullmatch(r"#[0-9]{1,18}", q):
        return qs.filter(pk=int(q[1:]))
    cond = (Q(full_name__icontains=q) | Q(username__icontains=q)
            | Q(email__icontains=q) | Q(phone__icontains=q))
    phone = normalize_nigerian_mobile(q)
    if phone:
        cond |= Q(phone__endswith=phone[1:])
    return qs.alias(full_name=Concat("first_name", Value(" "), "last_name")).filter(cond)


def customers(f):
    qs = f.dates(customer_matches(f.q).filter(is_staff=False), "date_joined")
    tier = f.choice("tier", ("0", "1", "2", "3"))
    if tier:
        qs = qs.filter(tier=int(tier))
    return qs.order_by("-date_joined", "-pk")


def users(f):
    qs = customers(f)
    status = f.choice("status", ("active", "frozen"))
    if status:
        qs = qs.filter(is_active=status == "active")
    link = f.choice("link", ("linked", "unlinked"))
    if link:
        linked = WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE, user_id=OuterRef("pk"))
        qs = qs.filter(Exists(linked) if link == "linked" else ~Exists(linked))
    # Same precedence as _kyc_level: report the strongest completed check.
    kyc = f.choice("kyc", ("pending", "bvn", "nin", "face"))
    if kyc:
        qs = qs.filter(face_verified=kyc == "face")
        if kyc != "face":
            qs = qs.filter(nin_verified=kyc == "nin")
        if kyc in ("bvn", "pending"):
            qs = qs.filter(bvn_verified=kyc == "bvn")
    return qs


# First match wins both in the table and in the query. In particular a refund
# must not match 'fund' and a Convert entry must be selectable under FX.
SERVICES = {
    "refund": ("refund", "reversal"), "transfer": ("transfer",),
    "fx": ("fx", "convert"), "fund": ("fund", "top-up", "deposit"),
    "airtime": ("airtime",), "data": ("data",), "electricity": ("electric",),
    "cable": ("cable", "dstv", "gotv", "startimes"), "exam": ("exam", "waec", "jamb"),
    "betting": ("betting",), "card": ("card",), "loan": ("loan",),
    "save": ("save", "saving"),
}


def txn_type(service):
    s = (service or "").lower()
    return next((kind for kind, keys in SERVICES.items() if any(k in s for k in keys)), "other")


def _status_filter(qs, status):
    """Mirror wallet.review_state before paging. CASE handles absent JSON keys."""
    active = ReversalEvidence.objects.filter(state__in=(ReversalEvidence.ACTIVE, ReversalEvidence.CONFLICT))
    funding = FundingIntent.objects.filter(reference=OuterRef("reference"), meta__funding_review__active=True)
    applied = Case(When(meta__card_balance_applied=True, then=True), default=False)
    card = Q(meta__card_funding=True) & (
        Q(transaction_status=Transaction.PENDING, meta__reconcile=True)
        | (Q(meta__card_balance_review=True) & ~applied)
    )
    review = (Q(meta__wema_reversal_quarantine__active=True) | card | Exists(funding)
              | Exists(active.filter(payout_id=OuterRef("pk")))
              | Exists(active.filter(associated_payouts__pk=OuterRef("pk"))))
    return qs.alias(display_status=Case(
        When(review, then=Value("under_review")),
        When(meta__flagged=True, then=Value("flagged")),
        When(transaction_status=Transaction.SUCCESS, then=Value("successful")),
        When(transaction_status=Transaction.FAILED, then=Value("failed")),
        default=Value("pending"),
    )).filter(display_status=status)


def ledger(f):
    qs = Transaction.objects.select_related("user")
    uid = f.integer("user_id", None)
    if uid is not None:
        qs = qs.filter(user_id=uid)
    qs = f.dates(qs)
    kind = f.choice("type", (*SERVICES, "other"))
    if kind:
        qs = qs.alias(kind=Case(*[
            When(service__icontains=word, then=Value(key))
            for key, words in SERVICES.items() for word in words
        ], default=Value("other"))).filter(kind=kind)
    status = f.choice("status", ("successful", "failed", "pending", "flagged", "under_review"))
    if status:
        qs = _status_filter(qs, status)
    channels = ("app", "whatsapp", "reserved_account", "admin")
    channel = f.choice("channel", (*channels, "other"))
    if channel:
        qs = qs.alias(source=Case(
            When(Q(meta__channel__isnull=True) | Q(meta__channel=None) | Q(meta__channel=""), then=Value("app")),
            *[When(meta__channel=c, then=Value(c)) for c in channels],
            default=Value("other"),
        )).filter(source=channel)
    direction = f.choice("direction", ("in", "out"))
    if direction:
        qs = qs.filter(direction=direction)
    currency = f.choice("currency", ("ngn", "usd", "gbp", "cad", "cny"))
    if currency:
        qs = qs.filter(currency=currency.upper())
    low, high = f.amount("min_amount"), f.amount("max_amount")
    if low is not None and high is not None and low > high:
        raise InvalidFilter("Minimum amount cannot exceed maximum.")
    if low is not None:
        qs = qs.filter(amount__gte=low)
    if high is not None:
        qs = qs.filter(amount__lte=high)
    if f.q:
        search = (Q(reference__icontains=f.q) | Q(service__icontains=f.q)
                  | Q(meta__description__icontains=f.q))
        if uid is None:
            search |= Q(user_id__in=customer_matches(f.q).values("pk"))
        qs = qs.filter(search)
    oldest = f.choice("sort", ("newest", "oldest")) == "oldest"
    return qs.order_by("created", "pk") if oldest else qs.order_by("-created", "-pk")


def inbox(qs, f):
    """Filter on conversation state and on the actual latest activity per number."""
    links = WhatsAppLink.objects.filter(status=WhatsAppLink.ACTIVE)
    states = ConversationState.objects.all()
    if f.q:
        matches = links.filter(user_id__in=customer_matches(f.q).values("pk"))
        phone = normalize_nigerian_mobile(f.q)
        qs = qs.filter(Q(msisdn__icontains=phone[1:] if phone else f.q.lstrip("+") or f.q)
                       | Q(msisdn__in=matches.values("wa_msisdn")))
    link = f.choice("link", ("linked", "unlinked"))
    if link:
        linked = Q(msisdn__in=links.values("wa_msisdn"))
        qs = qs.filter(linked if link == "linked" else ~linked)
    status = f.choice("status", ("bot", "human", "paused"))
    if status == "bot":  # Missing state is a bot conversation with its AI switch on.
        qs = qs.exclude(msisdn__in=states.exclude(status="bot").values("msisdn"))
    elif status:
        qs = qs.filter(msisdn__in=states.filter(status=status).values("msisdn"))
    from . import attention

    needs = f.choice("attention", attention.CHOICES)
    if needs:
        qs = qs.filter(msisdn__in=attention.matching(needs))
    ai = f.choice("ai", ("on", "off"))
    if ai:
        off = Q(msisdn__in=states.filter(ai_enabled=False).values("msisdn"))
        qs = qs.filter(off if ai == "off" else ~off)
    return f.dates(qs, "last").order_by("-last", "msisdn")


def product(qs, f, section, now):
    """Keep product status and date semantics consistent with the row labels."""
    if f.q:
        identifier = Q(last4=f.q) if section == "cards" else Q(reference__icontains=f.q)
        qs = qs.filter(identifier | Q(user_id__in=customer_matches(f.q).values("pk")))
    if section == "loans":
        date_field = "due_date"
        states = {
            "active": Q(status="active", due_date__gte=now),
            "overdue": Q(status="active", due_date__lt=now),
            "repaid": Q(status="repaid"),
        }
    elif section == "savings":
        date_field = "matures_at"
        states = {
            "active": Q(paid_out=False, matures_at__gt=now),
            "matured": Q(paid_out=False, matures_at__lte=now),
            "paid": Q(paid_out=True),
        }
    else:
        date_field = "created"
        states = {"active": Q(status="active"), "frozen": Q(status="frozen")}
    status = f.choice("status", states)
    return f.dates(qs.filter(states[status]) if status else qs, date_field)


def webhook_events(qs, f):
    if f.q:
        qs = qs.filter(Q(source__icontains=f.q) | Q(reference__icontains=f.q) | Q(action__icontains=f.q))
    outcome = f.choice("outcome", dict(qs.model.OUTCOMES))
    if outcome:
        qs = qs.filter(outcome=outcome)
    verified = f.choice("verified", ("yes", "no"))
    if verified:
        qs = qs.filter(verified=verified == "yes")
    return f.dates(qs)
