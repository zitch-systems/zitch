"""Seed sample data + cable plans so the app's pickers are populated.

Run: python manage.py seed_plans
Idempotent — safe to run repeatedly. Replace these with the real plan catalogue
from your aggregator before go-live.
"""
from django.core.management.base import BaseCommand

from utility.models import CablePlan, DataPlan


def _seed(model, lookup, shown, starting):
    """Create the row from the seed, or refresh only how it is shown.

    This command runs on EVERY deploy (predeploy.sh). `shown` (names, colours,
    descriptions) stays authoritative here. `starting` (price, active, the
    provider's service id) is applied only when the row is new: operators change
    those in Django admin when a provider reprices or a product breaks, and a
    deploy must not quietly undo that.
    """
    row, created = model.objects.get_or_create(**lookup, defaults={**shown, **starting})
    if not created:
        changed = [k for k, v in shown.items() if getattr(row, k) != v]
        for k in changed:
            setattr(row, k, shown[k])
        if changed:
            row.save(update_fields=changed)
    return row, created

DATA = {
    # network: plan_type: [(name, validity, code, price)]
    "1": {  # MTN
        "1": [("1.5GB", "30 days", "mtn-sme-1500", 1000), ("3GB", "30 days", "mtn-sme-3000", 1500),
              ("6GB", "30 days", "mtn-sme-6000", 2500), ("11GB", "30 days", "mtn-sme-11000", 4500)],
        "3": [("2GB", "30 days", "mtn-gift-2000", 1400), ("40GB", "30 days", "mtn-gift-40000", 11000)],
    },
    "2": {  # GLO
        "1": [("2GB", "30 days", "glo-sme-2000", 1000), ("5.8GB", "30 days", "glo-sme-5800", 2000)],
    },
    "3": {  # Airtel
        "1": [("1.5GB", "30 days", "airtel-sme-1500", 1000), ("10GB", "30 days", "airtel-sme-10000", 4000)],
    },
    "4": {  # 9mobile
        "1": [("1GB", "30 days", "9mobile-sme-1000", 1000), ("11GB", "30 days", "9mobile-sme-11000", 5000)],
    },
}

# DStv and GOtv replaced every package on 5 November 2026. The prices here only start
# a new row: seed_wema_plans sets the bank's own price with its package number, and a
# row the bank has no package for stays off sale.
CABLE = {
    "1": [("GOtv Easy", "30 days", "gotv-easy", 4000), ("GOtv Starter", "30 days", "gotv-starter", 6000),
          ("GOtv Select", "30 days", "gotv-select", 11000), ("GOtv Sports", "30 days", "gotv-sports", 21000)],
    "2": [("DStv Starter", "30 days", "dstv-starter", 6000), ("DStv Select", "30 days", "dstv-select", 11000),
          ("DStv Sports", "30 days", "dstv-sports", 21000), ("DStv Premium", "30 days", "dstv-premium", 44500)],
    # The bank sells StarTimes bouquets separately for antenna (DTT) and dish (DTH)
    # decoders, so the customer has to be able to say which.
    "3": [("StarTimes Nova (Antenna)", "30 days", "startimes-nova-antenna", 1900),
          ("StarTimes Nova (Dish)", "30 days", "startimes-nova-dish", 1900),
          ("StarTimes Basic (Antenna)", "30 days", "startimes-basic-antenna", 3700),
          ("StarTimes Basic (Dish)", "30 days", "startimes-basic-dish", 5100),
          ("StarTimes Classic (Antenna)", "30 days", "startimes-classic-antenna", 5500),
          ("StarTimes Classic (Dish)", "30 days", "startimes-classic-dish", 6800),
          ("StarTimes Super (Antenna)", "30 days", "startimes-super-antenna", 8800),
          ("StarTimes Super (Dish)", "30 days", "startimes-super-dish", 9000)],
}
# Seeded before; no longer sold by the provider, or not a single package at the bank.
RETIRED_CABLE = ["gotv-smallie", "gotv-jolli", "gotv-max", "dstv-padi", "dstv-yanga", "dstv-compact",
                 "startimes-nova", "startimes-basic"]


class Command(BaseCommand):
    help = "Seed sample data and cable plans."

    def handle(self, *args, **options):
        d = c = 0
        for net, types in DATA.items():
            for ptype, plans in types.items():
                for name, validity, code, price in plans:
                    _seed(DataPlan, {"plan_code": code},
                          {"name": name, "validity": validity},
                          {"network": net, "plan_type": ptype, "price": price, "active": True})
                    d += 1
        for prov, plans in CABLE.items():
            for name, validity, code, price in plans:
                CablePlan.objects.get_or_create(
                    cable_plan_code=code,
                    defaults={"provider": prov, "name": name, "validity": validity,
                              "price": price, "active": True},
                )
                c += 1

        # Kept for past purchases. One that still has a package number is left for the
        # catalogue sync, which clears the number only once the bank stops listing it.
        CablePlan.objects.filter(cable_plan_code__in=RETIRED_CABLE, wema_code="", active=True).update(active=False)

        # Exam PIN products (WAEC / NECO / JAMB / NABTEB).
        from exams.models import ExamProduct
        # "waec" is the result checker (VTpass waec/waecdirect). The registration
        # PIN is a different, dearer product ("waec-registration"). NECO and
        # NABTEB are not sold by any rail we use, so they start switched off
        # until an operator maps them.
        EXAMS = [
            ("waec", "WAEC", "Result Checker PIN", 3500, "waec", True),
            ("neco", "NECO", "Result Token", 1300, "neco-result", False),
            ("jamb", "JAMB", "UTME / DE PIN", 6200, "jamb", True),
            ("nabteb", "NABTEB", "Result Checker", 1000, "nabteb", False),
        ]
        e = 0
        for code, name, desc, price, service_id, active in EXAMS:
            _seed(ExamProduct, {"code": code},
                  {"name": name, "description": desc},
                  {"price": price, "service_id": service_id, "active": active})
            e += 1
        # Earlier seeds mapped the WAEC result checker to the registration PIN and
        # rewrote it on every deploy. Correct only that exact seeded value; any
        # other service id was set by an operator and is left alone.
        ExamProduct.objects.filter(code="waec", service_id="waec-registration").update(service_id="waec")

        # Betting platforms.
        from betting.models import BettingPlatform
        BETTING = [
            ("bet9ja", "Bet9ja", "#0B7A3B"),
            ("sporty", "SportyBet", "#E1241B"),
            ("onexbet", "1xBet", "#1A6BB5"),
            ("betking", "BetKing", "#1B1B1B"),
            ("nairabet", "NairaBet", "#1E8B45"),
            ("msport", "MSport", "#E8530E"),
        ]
        b = 0
        for code, name, color in BETTING:
            _seed(BettingPlatform, {"code": code},
                  {"name": name, "color": color},
                  {"service_id": f"{code}-betting", "active": True})
            b += 1

        # Payout banks — the full NIP list users expect in the picker (commercial
        # banks + the fintechs/PSBs Nigerians actually send to). `bank_code` is
        # the Paystack/NIBSS transfer code, verified against two independent
        # mirrors of Paystack's GET /bank (they agreed on every code). The rail
        # resolves recipients in ITS OWN code space, so reconcile these against
        # its live bank list before go-live: `manage.py wema_banks_sync` prints
        # ours vs theirs and `--apply` takes theirs. A stale code here surfaces to
        # the user as "account enquiry failed", never as a bank problem.
        # Heritage Bank is deliberately absent (licence revoked June 2024).
        # Logos are served from our own site, zitch.ng/assets/banks/ (Cloudflare,
        # cached at the edge): 96 px copies of the ichtrojan/nigerian-banks files
        # (the backing store of nigerianbanks.xyz). Fetching the originals from
        # raw.githubusercontent.com made the picker slow — some were 100-200 KB —
        # and a throttled request fell back to a monogram. The app also bundles
        # these same files (lib/bankLogos.ts), so new builds need no download.
        # Blank logo -> the app renders a colored monogram instead.
        # `popular` marks the high-volume banks the auto-detect name-enquiry
        # sweep probes (see transfers.services.detect_account_banks) — sweeping
        # all ~40 banks per typed account would be slow and costly.
        from transfers.models import Bank
        LOGO = "https://zitch.ng/assets/banks/{}.png".format
        BANKS = [
            # code, name, color, bank_code, logo, popular
            ("access", "Access Bank", "#F68B1F", "044", LOGO("access-bank"), True),
            ("gtb", "GTBank", "#DD4F05", "058", LOGO("guaranty-trust-bank"), True),
            ("zenith", "Zenith Bank", "#E31B23", "057", LOGO("zenith-bank"), True),
            ("uba", "UBA", "#DA291C", "033", LOGO("united-bank-for-africa"), True),
            ("firstbank", "First Bank", "#003B65", "011", LOGO("first-bank-of-nigeria"), True),
            ("fcmb", "FCMB", "#5C2D91", "214", LOGO("first-city-monument-bank"), True),
            ("fidelity", "Fidelity Bank", "#232E83", "070", LOGO("fidelity-bank"), True),
            ("wema", "Wema Bank", "#990D81", "035", LOGO("wema-bank"), True),
            ("opay", "OPay", "#1DCF9F", "999992", LOGO("paycom"), True),
            ("palmpay", "PalmPay", "#6C25D9", "999991", LOGO("palmpay"), True),
            ("kuda", "Kuda", "#40196D", "50211", LOGO("kuda-bank"), True),
            ("moniepoint", "Moniepoint MFB", "#0357EE", "50515", LOGO("moniepoint-mfb-ng"), True),
            ("sterling", "Sterling Bank", "#D6001C", "232", LOGO("sterling-bank"), True),
            ("union", "Union Bank", "#009FDF", "032", LOGO("union-bank-of-nigeria"), True),
            ("stanbic", "Stanbic IBTC", "#0033A1", "221", LOGO("stanbic-ibtc-bank"), True),
            ("ecobank", "Ecobank", "#0066B3", "050", LOGO("ecobank-nigeria"), True),
            ("carbon", "Carbon", "#5E5CE6", "565", "", False),
            ("citi", "Citibank Nigeria", "#004685", "023", LOGO("citibank-nigeria"), False),
            ("fairmoney", "FairMoney MFB", "#5A31F4", "51318", "", False),
            ("globus", "Globus Bank", "#0082CA", "00103", LOGO("globus-bank"), False),
            ("gomoney", "GoMoney", "#00C6A2", "100022", "", False),
            ("hope", "Hope PSB", "#009E49", "120002", "", False),
            ("jaiz", "Jaiz Bank", "#009A49", "301", "", False),
            ("keystone", "Keystone Bank", "#FDB913", "082", LOGO("keystone-bank"), False),
            ("lotus", "Lotus Bank", "#005647", "303", LOGO("lotus-bank"), False),
            ("mint", "Mint MFB", "#00B8A9", "50304", "", False),
            ("momo", "MoMo PSB (MTN)", "#FFCC00", "120003", "", False),
            ("nova", "Nova Bank", "#1B3764", "561", "", False),
            ("optimus", "Optimus Bank", "#003057", "107", "", False),
            ("parallex", "Parallex Bank", "#003E7E", "104", "", False),
            ("polaris", "Polaris Bank", "#93268F", "076", LOGO("polaris-bank"), False),
            ("premiumtrust", "PremiumTrust Bank", "#1B2A5C", "105", "", False),
            # Providus & Unity merged into ProvidusUnity (June 2026); both codes
            # still resolve on NIP during the transition, so both stay listed.
            ("providus", "Providus Bank", "#FDB515", "101", "", False),
            ("unity", "Unity Bank", "#8CC63F", "215", "", False),
            ("rubies", "Rubies MFB", "#C4112F", "125", "", False),
            ("scb", "Standard Chartered", "#0473EA", "068", LOGO("standard-chartered-bank"), False),
            ("signature", "Signature Bank", "#0E4D2C", "106", "", False),
            ("smartcash", "SmartCash PSB (Airtel)", "#ED1C24", "120004", "", False),
            ("sparkle", "Sparkle MFB", "#FF2E57", "51310", LOGO("sparkle-microfinance-bank"), False),
            ("suntrust", "SunTrust Bank", "#F26522", "100", "", False),
            ("taj", "TAJ Bank", "#522E91", "302", LOGO("taj-bank"), False),
            ("titan", "Titan Trust Bank", "#002855", "102", "", False),
            ("vbank", "V Bank (VFD MFB)", "#F42F4B", "566", "", False),
        ]
        # NOTE the split defaults. This command runs on EVERY deploy (predeploy.sh), so
        # anything in `defaults` is rewritten every time. `bank_code` must NOT be:
        # the codes above are a NIBSS/Paystack mirror, while payouts resolve in the
        # rail's own code space, and `wema_banks_sync` (or the Django-admin action)
        # reconciles them against the rail's live list. Re-seeding those away on the
        # next deploy would silently reintroduce "account enquiry failed" for every
        # bank the rail codes differently — a self-healing bug that reappears at the
        # worst possible moment. So the seed value is a STARTING point, applied when
        # the row is new or its code is blank, and presentation fields (name, colour,
        # logo, popularity) stay authoritative here.
        bk = restored = 0
        for code, name, color, bank_code, logo, popular in BANKS:
            # A popular bank is always offered. Any other one stays off once it
            # is retired (admin, or wema_banks_sync --retire, which never takes
            # a popular one): every deploy used to bring it back.
            shown = {"name": name, "color": color, "logo": logo, "popular": popular}
            if popular:
                shown["active"] = True
            bank, created = _seed(Bank, {"code": code}, shown, {"active": True})
            if (created or not bank.bank_code) and bank.bank_code != bank_code:
                bank.bank_code = bank_code
                bank.save(update_fields=["bank_code"])
                restored += 1
            bk += 1
        if restored:
            self.stdout.write(self.style.WARNING(
                f"Set a starting bank_code on {restored} bank(s) with none. Reconcile "
                f"against the payout rail before going live: manage.py wema_banks_sync"))

        self.stdout.write(self.style.SUCCESS(
            f"Seeded {d} data plans, {c} cable plans, {e} exam products, "
            f"{b} betting platforms, {bk} banks."))
