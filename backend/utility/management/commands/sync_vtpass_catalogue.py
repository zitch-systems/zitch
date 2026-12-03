"""Refresh VTpass data plans and cable bouquets from its service-variations API."""
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from utility import vtpass
from utility.models import CablePlan, DataPlan


class Command(BaseCommand):
    help = "Refresh Zitch's VTpass data plans and cable bouquets."

    def add_arguments(self, parser):
        parser.add_argument("--sandbox-partial", action="store_true")

    def handle(self, *args, **options):
        if not vtpass.catalogue_ready():
            raise CommandError("Configure the VTpass environment and API keys before syncing.")
        partial = options["sandbox_partial"]
        if partial and (vtpass.mode() != "sandbox" or not vtpass.sandbox_enabled()):
            raise CommandError("Partial catalogue import requires the isolated sandbox.")
        errors = []
        for service, choice in (vtpass.DATA | vtpass.CABLE).items():
            rows = vtpass.variations(service)
            try:
                count = sync_service(service, choice, rows, partial=partial)
            except ValueError as exc:
                errors.append(f"{service}: {exc}")
            else:
                self.stdout.write(f"{service}: {count} active plans")
        if errors:
            if not partial:
                raise CommandError("\n".join(errors))
            self.stderr.write("Some sandbox services had no usable plans: " + "; ".join(errors))


def sync_service(service, choice, rows, *, partial=False):
    data = service in vtpass.DATA
    model = DataPlan if data else CablePlan
    field = "plan_code" if data else "cable_plan_code"
    prefix = f"{vtpass.PLAN_PREFIX}{choice}:"
    plans = {}
    conflicts = set()
    for item in rows:
        if not isinstance(item, dict):
            if partial:
                continue
            raise ValueError("invalid catalogue response")
        code = str(item.get("variation_code") or "").strip()
        name = str(item.get("name") or "").strip()
        try:
            price = Decimal(str(item.get("variation_amount")))
        except InvalidOperation:
            if partial:
                continue
            raise ValueError("invalid plan price") from None
        key = prefix + code
        if (not code or not name or len(key) > model._meta.get_field(field).max_length
                or not price.is_finite() or price <= 0 or price > Decimal("99999999.99")
                or price != price.quantize(Decimal("0.01"))):
            if partial:
                continue
            raise ValueError("invalid plan")
        validity = str(item.get("validity") or "")[:40]
        defaults = {"name": name[:model._meta.get_field("name").max_length],
                    "price": price, "validity": validity, "active": True}
        if data:
            defaults.update(network=choice, plan_type="1")
        else:
            defaults.update(provider=choice)
        if key in conflicts:
            continue
        if key in plans:
            if not partial:
                raise ValueError("duplicate plan")
            if price != plans[key]["price"]:
                conflicts.add(key)
                del plans[key]
            continue
        plans[key] = defaults
    if not plans:
        raise ValueError("empty catalogue, existing plans retained")

    with transaction.atomic():
        for key, defaults in plans.items():
            model.objects.update_or_create(**{field: key}, defaults=defaults)
        model.objects.filter(**{f"{field}__startswith": prefix}).exclude(
            **{f"{field}__in": plans}).update(active=False)
    return len(plans)
