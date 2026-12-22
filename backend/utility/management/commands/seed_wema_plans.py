"""Sync Wema/ALAT's VAS catalogue codes onto our seeded plans.

Wema fulfils a data or cable purchase against its OWN packageCode/packageId, which
differs from the plan_code we seed. Until a plan carries a `wema_code`,
utility.providers.vtu_purchase has nothing to send and REFUSES the purchase (before
any debit) — so running this command is what puts data/cable on sale at all, not an
optional optimisation. Electricity requires a distinct prepaid/postpaid package.
Airtime needs no catalogue. Every live product still requires status-query access;
catalogue mapping does not grant the bank subscription or settlement permission.

A data plan is mapped only to the one package with its price, size and validity.
Cable matching requires an exact subscription biller and an unambiguous monthly
bouquet name from the bank catalogue.
Run it with LIVE Wema keys and REVIEW the result — the ALAT catalogue field names are
VERIFY-BEFORE-LIVE (this reads `packageCode`/`packageId`/`code`/`price`/`name` defensively).

    python manage.py seed_wema_plans            # sync data, cable and electricity
    python manage.py seed_wema_plans --dry-run  # report matches, write nothing
    python manage.py seed_wema_plans --only data
"""
import re
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand

from utility import vtpass, wema
from utility.models import CablePlan, DataPlan, WemaBiller

_NET = {"1": "mtn", "2": "glo", "3": "airtel", "4": "9mobile", "MTN": "mtn",
        "GLO": "glo", "AIRTEL": "airtel", "9MOBILE": "9mobile", "ETISALAT": "9mobile"}


def _num(v):
    try:
        return Decimal(str(v).replace(",", "").replace("₦", "").strip()).quantize(Decimal("0.01"))
    except (TypeError, ValueError, InvalidOperation):
        return None


def _norm(s: str) -> str:
    """Lowercased alphanumerics only — so '1.5GB' == '1.5 gb'."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _code(row: dict) -> str:
    for k in ("packageCode", "packageId", "code", "planCode", "productCode", "id"):
        if row.get(k):
            return str(row[k])
    return ""


def _price(row: dict):
    for k in ("price", "amount", "cost", "faceValue"):
        if row.get(k) is not None:
            n = _num(row[k])
            if n is not None:
                return n
    return None


def _name(row: dict) -> str:
    for k in ("name", "planName", "size", "description", "bouquet", "productName"):
        if row.get(k):
            return str(row[k])
    return ""


_CABLE_BILLERS = {"1": "gotv", "2": "dstvsubscription", "3": "startimespayments"}


def _cable_bouquet(name, provider):
    name = _norm(name).removeprefix(provider)
    return name.removesuffix("monthly").removesuffix("bouquet")



def _charge(value):
    """The bank's per-biller charge as a Decimal, or None when it is absent or
    not a plausible fee. PayBill refuses a bill without one."""
    try:
        charge = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return charge if charge.is_finite() and 0 <= charge < 100_000 else None

_MB = {"mb": 1, "gb": 1000, "tb": 1_000_000}
_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}


def _sizes(text) -> list:
    """Every data size written in the text, in MB. '1.5GB' is 1500 and never 15GB."""
    return [Decimal(n) * _MB[unit] for n, unit in
            re.findall(r"(?<![\d.,])(\d+(?:\.\d+)?)\s*(mb|gb|tb)(?![a-z])", str(text or "").lower())]


def _days(text) -> set:
    """Every validity written in the text, in days ('30 days', '1 Month', 'weekly')."""
    text = str(text or "").lower()
    found = {int(n) * _DAYS[unit] for n, unit in
             re.findall(r"(?<![\d.,])(\d+)\s*-?\s*(day|week|month|year)", text)}
    found |= {days for word, days in (("daily", 1), ("weekly", 7), ("monthly", 30)) if word in text}
    return found


def _package_size(row):
    """The size of a bank package in MB, or None when it states none or several."""
    sizes = _sizes(row.get("name")) or _sizes(row.get("description"))
    return sizes[0] if len(sizes) == 1 else None


def _package_days(row):
    """How long a bank package lasts in days, or None when that is not clear."""
    stated = str(row.get("validity") or "").strip()
    if stated.isdecimal():
        return int(stated)
    days = _days(stated) if stated else _days(row.get("name")) or _days(row.get("description"))
    return days.pop() if len(days) == 1 else None


def _unique_data_match(plan, rows):
    """The one bank package that is this plan (price, size and validity), or None."""
    sizes, days = _sizes(plan.name), _days(plan.validity)
    if len(sizes) != 1 or len(days) != 1:
        return None
    hits = [r for r in rows if _code(r) and _price(r) == plan.price
            and _package_size(r) == sizes[0] and _package_days(r) in days]
    return hits[0] if len(hits) == 1 else None


def _describe(row) -> str:
    """A bank package as a person needs to read it before trusting a match."""
    return (f"{_code(row)} [{' '.join(_name(row).split())[:60]} | "
            f"{str(row.get('validity') or 'validity not given')[:20]} | N{_price(row)}]")


def _near(plan, rows) -> list:
    """Bank packages at this plan's price or of its size, to map or reprice by hand."""
    size = _sizes(plan.name)[:1]
    return [r for r in rows if _code(r)
            and (_price(r) == plan.price or (size and _package_size(r) == size[0]))]


class Command(BaseCommand):
    help = "Map Wema catalogue package IDs onto data/cable plans and electricity meter variants."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report matches; write nothing.")
        parser.add_argument("--only", choices=["data", "cable", "billers"],
                            help="Sync only one catalogue.")

    def handle(self, *args, **opts):
        dry, only = opts["dry_run"], opts.get("only")
        if not (wema.wema_live() or wema.wema_simulation()):
            self.stdout.write(self.style.WARNING(
                "Wema is not configured (no live keys). Set WEMA_CHANNEL_ID + the VAS "
                "product keys, then re-run. Nothing changed."))
            return
        if only in (None, "data"):
            self._sync_data(dry)
        if only in (None, "cable"):
            self._sync_cable(dry)
        if only in (None, "billers"):
            self._sync_billers(dry)

    def _sync_data(self, dry):
        # wema.get_data_plans() flattens ALAT's result[].dataPackages[] into
        # {code, name, amount, network} rows (code = the dataPackage id); passing a
        # network filters client-side.
        #
        # A plan is mapped only to the ONE package with its price, size and validity.
        # Price alone is not enough: the customer reads "1.5GB, 30 days" and the bank
        # delivers whatever the code says, so a lone package at the same price used
        # to be sold under our name whatever it held. Anything else is left unmapped:
        # a blank code keeps the plan off sale (DataPlan.available) instead of
        # mis-delivering it, and a code that no longer matches is cleared. Every line
        # names the bank's package, so the result can be read before it is trusted.
        matched = off_sale = 0
        by_net: dict[str, list] = {}
        for net_key in ("1", "2", "3", "4"):
            res = wema.get_data_plans(_NET.get(net_key, ""))
            # An empty list is an answer that did not carry the catalogue, not a bank
            # that stopped selling data: it must not take every plan off sale.
            if res.get("success") and res.get("plans"):
                by_net[net_key] = res["plans"]
        for plan in DataPlan.objects.exclude(plan_code__startswith=vtpass.PLAN_PREFIX):
            label = f"  data  {plan.get_network_display():8} {plan.name:12}"
            if plan.network not in by_net:
                # This network's catalogue did not load: change nothing.
                self.stdout.write(self.style.WARNING(f"{label} unchanged; the bank's list did not load"))
                continue
            rows = by_net[plan.network]
            hit = _unique_data_match(plan, rows)
            code = _code(hit) if hit else ""
            if hit:
                matched += 1
                self.stdout.write(f"{label} -> {_describe(hit)}")
            else:
                off_sale += 1
                near = _near(plan, rows)
                self.stdout.write(self.style.WARNING(
                    f"{label} -> no package with this price, size and validity; off sale until "
                    f"mapped by hand. Closest: {'; '.join(map(_describe, near[:6])) or 'none'}"))
            if plan.wema_code != code and not dry:
                plan.wema_code = code
                plan.save(update_fields=["wema_code"])
        self.stdout.write(self.style.SUCCESS(
            f"data: {matched} plan(s) mapped, {off_sale} off sale{' (dry-run)' if dry else ''}"))

    def _sync_cable(self, dry):
        from django.db import transaction

        res = wema.get_bills()
        raw = res.get("raw") if res.get("success") is True and not res.get("mock") else None
        categories = raw.get("result") if isinstance(raw, dict) else None
        if not isinstance(categories, list):
            self.stdout.write(self.style.WARNING("cable: catalogue unavailable; no plans changed"))
            return

        packages, charges = {}, {}
        for category in categories:
            if not isinstance(category, dict) or _norm(str(category.get("name", ""))) != "cabletv":
                continue
            nested = category.get("billers")
            for biller in nested if isinstance(nested, list) else []:
                if not isinstance(biller, dict):
                    continue
                biller_name = _norm(str(biller.get("name", "")))
                rows = biller.get("packages")
                valid = [row for row in rows if wema._valid_bill_package(row, biller)] if isinstance(rows, list) else []
                packages.setdefault(biller_name, []).append(valid)
                charges.setdefault(biller_name, []).append(_charge(biller.get("charge")))

        matched = 0
        with transaction.atomic():
            plans = CablePlan.objects.filter(active=True)
            if not dry:
                plans = plans.select_for_update()
            for plan in plans:
                provider = _norm(plan.get_provider_display())
                name = _cable_bouquet(plan.name, provider)
                billers = packages.get(_CABLE_BILLERS.get(plan.provider), [])
                rows = billers[0] if len(billers) == 1 and isinstance(billers[0], list) else []
                candidates = [row for row in rows if isinstance(row, dict)
                              and _cable_bouquet(_name(row), provider) == name]
                if len(candidates) != 1:
                    self.stdout.write(self.style.WARNING(f"  cable {plan.name}: no unique package match"))
                    continue
                hit = candidates[0]
                code, price = str(hit.get("id") or ""), _price(hit)
                if (not code.isascii() or not code.isdecimal() or len(code) > 10
                        or not 0 < int(code) <= 2_147_483_647
                        or price is None or not price.is_finite() or not 0 < price < 100_000_000):
                    continue
                found = charges.get(_CABLE_BILLERS.get(plan.provider), [])
                charge = found[0] if len(found) == 1 and found[0] is not None else plan.wema_charge
                if (plan.wema_code, plan.price, plan.wema_charge) == (code, price, charge):
                    continue
                matched += 1
                self.stdout.write(f"  cable {plan.name}: package {code}, price {plan.price} -> {price}, "
                                  f"charge {plan.wema_charge} -> {charge}")
                if not dry:
                    plan.wema_code, plan.price, plan.wema_charge = code, price, charge
                    plan.save(update_fields=["wema_code", "price", "wema_charge"])
        self.stdout.write(self.style.SUCCESS(f"cable: {matched} bouquet(s) mapped{' (dry-run)' if dry else ''}"))

    # Exact biller identities observed in the live Electricity catalogue. A
    # distributor/state substring is insufficient: other categories sell unrelated
    # products under the same state name. Package IDs always come from nested
    # packages, never from a biller ID or the flattened catalogue's fallback.
    _DISCO_BILLERS = {
        "ikeja": "Ikeja Electricity",
        "eko": "EKEDC",
        "abuja": "AEDC",
        "kano": "Kano Electricity Distribution Company",
        "port harcourt": "Porthacourt Electricity Distribution Company",
        "jos": "Jos Electricity Distribution Company",
        "kaduna": "Kaduna Electric Distribution Company",
        "enugu": "Enugu Electricity Distribution Company",
        "ibadan": "Ibadan Electricity Distribution Company",
    }

    def _sync_billers(self, dry):
        """Map exact electricity billers and explicit prepaid/postpaid packages.

        A missing or ambiguous match changes nothing. Existing unspecified rows
        remain historical evidence and cannot route electricity; betting mappings
        are maintained separately. Dry-run does not write any model.
        """
        from django.db import transaction
        from utility.views import DISCO_NAMES

        res = wema.get_bills()
        raw = res.get("raw") if res.get("success") is True else None
        categories = raw.get("result") if isinstance(raw, dict) else None
        if not isinstance(categories, list):
            self.stdout.write(self.style.WARNING(
                "billers: nested catalogue unavailable — no mappings changed"))
            return
        billers = []
        for category in categories:
            if not isinstance(category, dict) or _norm(str(category.get("name", ""))) != "electricity":
                continue
            nested = category.get("billers")
            if isinstance(nested, list):
                billers.extend(row for row in nested if isinstance(row, dict))
        mapped = unresolved = 0
        updates = []
        for disco in sorted(DISCO_NAMES.values()):
            service_id = f"{disco.lower()}-electric"
            identity = _norm(self._DISCO_BILLERS.get(disco.lower(), ""))
            hits = [row for row in billers
                    if identity and _norm(str(row.get("name", ""))) == identity]
            packages = hits[0].get("packages") if len(hits) == 1 else None
            for meter_type in ("prepaid", "postpaid"):
                candidates = []
                if isinstance(packages, list):
                    for package in packages:
                        if not isinstance(package, dict):
                            continue
                        # Only an explicit, single meter type is sufficient. A
                        # package naming both types cannot safely select either.
                        words = re.findall(r"\b(?:pre|post)[ -]?paid\b",
                                           str(package.get("name", "")).lower())
                        variants = {_norm(word) for word in words}
                        if variants == {meter_type} and wema._valid_bill_package(package, hits[0]):
                            candidates.append(package)
                if len(candidates) != 1:
                    unresolved += 1
                    self.stdout.write(self.style.WARNING(
                        f"  biller {service_id:26} {meter_type:8} "
                        f"{len(candidates)} package candidate(s), {len(hits)} biller(s) "
                        "— mapping unchanged"))
                    continue
                package = candidates[0]
                code = str(package["id"]).strip()
                mapped += 1
                charge = _charge(package.get("charge"))
                if charge is None:
                    charge = _charge(hits[0].get("charge"))
                self.stdout.write(f"  biller {service_id:26} {meter_type:8} -> {code} "
                                  f"({hits[0]['name']}) charge {charge}")
                values = {
                    "package_id": code,
                    "biller_id": str(hits[0].get("id") or "")[:60],
                    "name": str(package.get("name", ""))[:120],
                }
                if charge is not None:
                    values["charge"] = charge
                updates.append((service_id, meter_type, values))
        if not dry:
            with transaction.atomic():
                for service_id, meter_type, values in updates:
                    # Keep an existing operator stop. A legacy unspecified stop
                    # also applies when splitting it into new variant rows.
                    legacy_stopped = WemaBiller.objects.filter(
                        service_id=service_id, meter_type="", active=False).exists()
                    row, created = WemaBiller.objects.get_or_create(
                        service_id=service_id, meter_type=meter_type,
                        defaults={**values, "active": not legacy_stopped})
                    if not created:
                        for key, value in values.items():
                            setattr(row, key, value)
                        row.save(update_fields=[*values, "updated"])
        self.stdout.write(self.style.SUCCESS(
            f"billers: {mapped} variant(s) matched, {unresolved} unresolved"
            f"{' (dry-run)' if dry else ''}"))
        if unresolved:
            self.stdout.write(
                "  Unresolved variants were not changed. Missing variant mappings "
                "cannot route payments; review existing mappings separately.")
