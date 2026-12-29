import re

from django.db import models

# Network / provider ids match the values the Expo app sends.
NETWORKS = [("1", "MTN"), ("2", "GLO"), ("3", "Airtel"), ("4", "9mobile")]
PLAN_TYPES = [("1", "SME"), ("2", "SME2"), ("3", "Gifting"), ("4", "Corporate")]
CABLE_PROVIDERS = [("1", "GoTV"), ("2", "DSTV"), ("3", "StarTimes")]


class DataPlan(models.Model):
    network = models.CharField(max_length=2, choices=NETWORKS)
    plan_type = models.CharField(max_length=2, choices=PLAN_TYPES)
    name = models.CharField(max_length=60)          # e.g. "1.5GB"
    validity = models.CharField(max_length=40)       # e.g. "30 days"
    plan_code = models.CharField(max_length=40, unique=True)
    # Wema's own packageCode for this plan (it differs from our own plan_code).
    # Blank until synced by `manage.py seed_wema_plans`. Wema is now the ONLY VAS
    # rail, so a blank code no longer routes the plan elsewhere — it makes the plan
    # unbuyable, and providers.vtu_purchase refuses it as a configuration error
    # rather than debiting a customer for something it cannot fulfil. Run the sync
    # before offering data.
    wema_code = models.CharField(max_length=60, blank=True, default="")
    price = models.DecimalField(max_digits=10, decimal_places=2)
    active = models.BooleanField(default=True)

    @classmethod
    def available(cls, **filters):
        from . import vtpass

        plans = cls.objects.filter(active=True, **filters)
        prefix = {"plan_code__startswith": vtpass.PLAN_PREFIX}
        if vtpass.selected("data"):
            return plans.filter(**prefix)
        # A plan with no bank package code has no route on the bank rail: listing
        # it meant a debit and a refund for every purchase (as CablePlan below).
        return plans.exclude(**prefix).exclude(wema_code="")

    @property
    def size(self) -> str:
        """The main allowance alone: "1.5GB" of "1.5GB + 1GB YT Night"."""
        return re.split(r" \+ | \(", self.name, maxsplit=1)[0]

    @property
    def extras(self) -> str:
        """The rest of the name, for the line under the size: "plus 1GB YT Night" for
        a bonus, or "3.15GB + 3GB Night" when it says what the size is made of."""
        rest = self.name[len(self.size):].strip()
        if rest.startswith("+"):
            return "plus " + rest[1:].strip()
        return rest.replace("(", "").replace(")", "")

    def __str__(self):
        return f"{self.get_network_display()} {self.name} ({self.validity})"


class CablePlan(models.Model):
    provider = models.CharField(max_length=2, choices=CABLE_PROVIDERS)
    name = models.CharField(max_length=80)
    validity = models.CharField(max_length=40, blank=True, default="30 days")
    cable_plan_code = models.CharField(max_length=40, unique=True)
    # Wema's own packageId/packageCode for this bouquet (it differs from our own
    # cable_plan_code). Blank until synced by `manage.py seed_wema_plans`; as with
    # DataPlan.wema_code, a blank code now makes the bouquet unbuyable rather than
    # routing it to a second rail — there is no second rail.
    wema_code = models.CharField(max_length=60, blank=True, default="")
    price = models.DecimalField(max_digits=10, decimal_places=2)
    # The bank's charge for this provider's bills (GetAllBills biller ``charge``),
    # synced with the code. PayBill refuses a bill without it, and the bank takes
    # it from the customer's account on top of the price, so it is shown and
    # debited with the bill.
    wema_charge = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    active = models.BooleanField(default=True)

    @classmethod
    def available(cls, **filters):
        from . import vtpass

        plans = cls.objects.filter(active=True, **filters)
        prefix = {"cable_plan_code__startswith": vtpass.PLAN_PREFIX}
        if vtpass.selected("cable"):
            return plans.filter(**prefix)
        return plans.exclude(**prefix).exclude(wema_code="")

    @classmethod
    def available_for_provider(cls, provider):
        return cls.available(provider=provider)

    def __str__(self):
        return f"{self.get_provider_display()} {self.name}"


class WemaBiller(models.Model):
    """A Wema/ALAT bills-catalogue code for a service that has no plan catalogue.

    Data and cable carry their Wema code on the plan row itself (DataPlan.wema_code /
    CablePlan.wema_code) because the customer picks a bundle. Electricity and betting
    have no bundle to pick — the customer types a meter number or a betting ID and an
    amount — so their Wema `packageId` has nowhere to live. This table is where it
    lives, and without a row the service cannot route at all.

    Keyed by the same `service_id` the app and the WhatsApp router already send
    ("ikeja-electric", "bet9ja-betting"), so routing is a lookup rather than another
    naming scheme to keep in sync.

    A missing row takes that ONE service off sale and leaves every mapped service
    working: providers._wema_vas_route returns None for it and the purchase is refused
    before any debit. That per-service granularity is the point, because the codes are
    synced from a live catalogue (`manage.py seed_wema_plans --only billers`) and a
    partial sync must degrade service-by-service rather than break what it did map.
    """
    service_id = models.CharField(max_length=60)
    # A historical blank electricity variant is retained for audit but cannot
    # route either meter type. Bookmakers and other unvaried billers use blank.
    meter_type = models.CharField(max_length=8, blank=True, default="",
                                  choices=[("", "Not specified"), ("prepaid", "Prepaid"), ("postpaid", "Postpaid")])
    # ALAT's integer packageId — what ValidateCustomer and PayBill actually take.
    package_id = models.CharField(max_length=60)
    # The biller this package belongs to, kept for operator review of a synced
    # catalogue; not sent in any request.
    biller_id = models.CharField(max_length=60, blank=True, default="")
    name = models.CharField(max_length=120, blank=True, default="")
    # The bank's charge for this biller (GetAllBills ``charge``). PayBill refuses
    # a bill without it ("'Charge' must not be empty"); the bank takes it from the
    # customer's account on top of the amount, so it is shown and debited too.
    charge = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    active = models.BooleanField(default=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["service_id", "meter_type"], name="uniq_wema_biller_variant"),
            models.CheckConstraint(condition=models.Q(meter_type__in=["", "prepaid", "postpaid"]),
                                   name="wema_biller_variant_valid"),
        ]

    def __str__(self):
        return f"{self.service_id} {self.meter_type or '(unspecified)'} -> {self.package_id}"


class ScheduledJobRun(models.Model):
    """One run of a periodic job for one scheduled slot (utility/schedule.py).

    The unique (job, slot) row is the claim: two scheduler runs that overlap can
    never both start the same slot, a slot that failed is retried on the next
    run until it succeeds or runs out of attempts, and a slot the cron missed
    entirely (an outage, a deploy) is run on the next run instead of being lost.
    """
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    STATUSES = [(RUNNING, "Running"), (SUCCEEDED, "Succeeded"), (FAILED, "Failed")]

    job = models.CharField(max_length=64)
    slot = models.DateTimeField()
    status = models.CharField(max_length=16, choices=STATUSES, default=RUNNING)
    attempts = models.PositiveSmallIntegerField(default=0)
    started = models.DateTimeField(null=True, blank=True)
    finished = models.DateTimeField(null=True, blank=True)
    exit_code = models.SmallIntegerField(null=True, blank=True)
    elapsed_ms = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("job", "slot"), name="uniq_scheduled_job_slot"),
        ]
        indexes = [models.Index(fields=("job", "-slot"), name="scheduled_job_latest")]

    def __str__(self):
        return f"{self.job} @ {self.slot:%Y-%m-%d %H:%M} {self.status}"


class CustomerIssue(models.Model):
    """A problem a customer ran into, kept until the operator has been told.

    Recorded by ``utility.customer_issues``: a request that crashed, a payment
    that failed, a chat reply or Flow screen that told the customer "Something
    went wrong". The ``customer_issue_digest`` job emails the new ones together
    every few minutes, so the operator hears about every customer who hit a
    problem without one email per problem. No PII: a user id, a masked number,
    a reference and a short reason only.
    """
    REQUEST_CRASH = "request_crash"
    PAYMENT_FAILED = "payment_failed"
    CHAT_ERROR = "chat_error"
    FLOW_ERROR = "flow_error"
    KINDS = [(REQUEST_CRASH, "Request crashed"), (PAYMENT_FAILED, "Payment failed"),
             (CHAT_ERROR, "Chat error reply"), (FLOW_ERROR, "Flow error screen")]

    kind = models.CharField(max_length=32, choices=KINDS)
    user_id = models.BigIntegerField(null=True, blank=True)
    reference = models.CharField(max_length=80, blank=True, default="")
    summary = models.CharField(max_length=300, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=("notified_at", "created"), name="customer_issue_pending")]

    def __str__(self):
        return f"{self.kind} user={self.user_id} {self.reference}"
