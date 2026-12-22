"""seed_wema_plans must sell a TV bouquet only as the one bank package it really is."""
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from utility.management.commands.seed_wema_plans import _cable_bouquet
from utility.models import CablePlan
from utility.test_wema_billers import WEMA_ON


def _sync(*billers, category="Cable Tv", dry=False):
    raw = {"result": [{"name": category, "billers": list(billers)}]}
    out = StringIO()
    with patch("utility.wema.get_bills", return_value={"success": True, "raw": raw}):
        call_command("seed_wema_plans", only="cable", dry_run=dry, stdout=out)
    return out.getvalue()


def _biller(name, *packages, charge=100):
    return {"id": 7, "name": name, "charge": charge,
            "packages": [{"id": i, "name": n, "amount": a} for i, n, a in packages]}


class BouquetNameTests(SimpleTestCase):
    def test_one_bouquet_written_many_ways(self):
        for name in ("GOtv Jolli", "GoTV Jolli Bouquet", "GOtv Jolli Monthly (NGN5,800)", "GOtv-Jolli N5800",
                     "GOtv Jolli - 1 Month", "Jolli ₦5,800.00 30 days", "GOTVJOLLI Package"):
            with self.subTest(name=name):
                self.assertEqual(_cable_bouquet(name, "gotv"), ("jolli",))

    def test_different_products_stay_different(self):
        compact = _cable_bouquet("DStv Compact", "dstv")
        for name in ("DStv Compact Plus", "DStv Compact+", "DStv Compact Weekly", "DStv Compact + HDPVR",
                     "DStv Compact 3 Months", "DStv Premium", ""):
            with self.subTest(name=name):
                self.assertNotEqual(_cable_bouquet(name, "dstv"), compact)

    def test_startimes_antenna_and_dish_are_told_apart(self):
        self.assertEqual(_cable_bouquet("DTT Nova Monthly (NGN1900)", "startimes"),
                         _cable_bouquet("StarTimes Nova (Antenna)", "startimes"))
        self.assertEqual(_cable_bouquet("DTH Nova Monthly (NGN1900)", "startimes"),
                         _cable_bouquet("StarTimes Nova (Dish)", "startimes"))
        self.assertNotEqual(_cable_bouquet("DTT Nova", "startimes"), _cable_bouquet("DTH Nova", "startimes"))


@override_settings(WEMA=WEMA_ON)
class CableMatchTests(TestCase):
    def setUp(self):
        self.plan = CablePlan.objects.create(provider="1", name="GOtv Jolli", cable_plan_code="gotv-jolli",
                                             price=Decimal("5800"))

    def mapped(self, plan=None):
        plan = plan or self.plan
        plan.refresh_from_db()
        return plan.wema_code, plan.price, plan.wema_charge

    def on_sale_as(self, code):
        CablePlan.objects.filter(pk=self.plan.pk).update(wema_code=code, wema_charge=100)

    def test_renamed_biller_or_category_still_matches(self):
        for biller, category in (("GoTV", "Cable Tv"), ("GOtv Subscription", "Cable TV"), ("GOTV", "TV Subscription")):
            with self.subTest(biller=biller, category=category):
                self.on_sale_as("")
                _sync(_biller(biller, (12, "GOtv Jolli", 6000)), category=category)
                self.assertEqual(self.mapped(), ("12", Decimal("6000"), Decimal("100")))

    def test_other_categories_are_not_tv(self):
        _sync(_biller("GOtv", (12, "GOtv Jolli", 5800)), category="Events")
        self.assertEqual(self.mapped()[0], "")

    def test_the_subscription_biller_wins_over_a_second_one(self):
        _sync(_biller("GOtv Agents", (90, "GOtv Jolli", 9999)), _biller("GoTV", (12, "GOtv Jolli", 5800)))
        self.assertEqual(self.mapped()[0], "12")

    def test_two_packages_with_the_same_name_are_left_for_a_person(self):
        out = _sync(_biller("GoTV", (12, "GOtv Jolli", 5800), (13, "GOtv Jolli Monthly", 6100)))
        self.assertEqual(self.mapped()[0], "")
        self.assertIn("no single matching package", out)

    def test_the_same_package_listed_twice_is_one_package(self):
        _sync(_biller("GoTV", (12, "GOtv Jolli", 5800)), _biller("GoTV", (12, "GOtv Jolli", 5800)))
        self.assertEqual(self.mapped()[0], "12")

    def test_package_the_bank_dropped_goes_off_sale(self):
        self.on_sale_as("1629")
        out = _sync(_biller("GoTV", (50, "GOtv Supa", 11400)))
        self.assertEqual(self.mapped()[0], "")
        self.assertIn("the bank no longer lists package 1629", out)
        self.assertFalse(CablePlan.available_for_provider("1").exists())

    def test_package_still_listed_under_an_unknown_name_is_kept_and_reported(self):
        self.on_sale_as("1629")
        out = _sync(_biller("GoTV", (1629, "Family Pack", 5800)))
        self.assertEqual(self.mapped()[0], "1629")
        self.assertIn("the bank calls it 1629 [Family Pack | N5800.00 | charge 100 | GoTV]", out)

    def test_provider_missing_from_the_list_changes_nothing(self):
        """A short or failed answer must not take the provider off sale."""
        self.on_sale_as("1629")
        for billers in ((), (_biller("DSTV Subscription", (3, "DStv Padi", 4400)),), (_biller("GoTV"),)):
            with self.subTest(billers=len(billers)):
                out = _sync(*billers)
                self.assertEqual(self.mapped()[0], "1629")
                self.assertIn("the bank listed no packages for this provider", out)

    def test_dry_run_reports_the_banks_list_and_writes_nothing(self):
        self.on_sale_as("1629")
        out = _sync(_biller("GoTV", (12, "GOtv Jolli", 6000), (14, "GOtv Supa", 11400)), dry=True)
        self.assertEqual(self.mapped(), ("1629", Decimal("5800"), Decimal("100")))
        self.assertIn("GOtv Jolli -> 12 [GOtv Jolli | N6000.00 | charge 100 | GoTV] was on sale as package 1629", out)
        self.assertIn("bank  GoTV 14 [GOtv Supa | N11400.00 | charge 100 | GoTV]", out)
        self.assertIn("category Cable Tv: 1 biller(s) GoTV", out)
        self.assertIn("cable: 1 bouquet(s) mapped, 0 off sale (dry-run)", out)

    def test_startimes_is_sold_for_antenna_and_dish(self):
        call_command("seed_plans", stdout=StringIO())
        _sync(_biller("Startimes Payments", (21, "DTT Nova Monthly (NGN1900)", 1900),
                      (22, "DTH Nova Monthly (NGN1900)", 1900), (23, "DTT Nova Weekly (NGN600)", 600)))
        self.assertEqual(
            sorted(CablePlan.available_for_provider("3").values_list("name", "wema_code", "price")),
            [("StarTimes Nova (Antenna)", "21", Decimal("1900")), ("StarTimes Nova (Dish)", "22", Decimal("1900"))])

    def test_the_seeded_packages_are_the_ones_the_bank_sells(self):
        """The bank's whole TV list as reported on 22 Dec 2026."""
        CablePlan.objects.update_or_create(cable_plan_code="dstv-compact", defaults={
            "provider": "2", "name": "DStv Compact", "price": 19000, "wema_code": "1600"})
        call_command("seed_plans", stdout=StringIO())
        out = _sync(
            _biller("GoTV", (1897, "GOEASY N4000", 4000), (1896, "GOSELECT N11000", 11000),
                    (1895, "GOSPORTS N21000", 21000), (1894, "GOSTARTER N6000", 6000)),
            _biller("DSTV Box Office Wallet Topup", (1364, "Box Office Wallet Topup", 0)),
            _biller("DSTV Subscription", (1893, "DStv Premium Streaming Subscription N44,500", 44500),
                    (1888, "Great Wall Africa Bouquet N3,800", 3800), (1889, "HDPVR Access Service N6,000", 6000),
                    (1901, "Premium N44,500", 44500), (1891, "SELECTE36 N11,000", 11000),
                    (1892, "SPORTSE36 N21,000", 21000), (1890, "STARTERE36 N6,000", 6000),
                    (1900, "Stream Select N11,000", 11000), (1899, "Stream Sports N21000", 21000),
                    (1898, "Stream Starter N6,000", 6000)),
            _biller("Startimes Payments",
                    (1317, "DTH Nova Weekly (NGN700)", 700), (1318, "DTH Nova Monthly (NGN1900)", 1900),
                    (1320, "DTT Nova Weekly (NGN700)", 700), (1322, "DTT Nova Monthly (NGN1900)", 1900),
                    (1323, "DTH Basic Monthly (NGN5100)", 5100), (1324, "DTH Basic Weekly (NGN1550)", 1550),
                    (1328, "DTH Classic Weekly (NGN2300)", 2500), (1329, "DTH Classic Monthly (NGN6800)", 6800),
                    (1330, "DTH Super Weekly (NGN3000)", 3000), (1331, "DTH Super Monthly (NGN9000)", 9000),
                    (1332, "DTT Super Weekly (NGN3000)", 3000), (1333, "DTT Classic Weekly (NGN1900)", 1900),
                    (1654, "DTT Classic Monthly (NGN5500)", 5500), (1655, "DTT Super Monthly (NGN8800)", 8800),
                    (1656, "DTT Basic Weekly (NGN1250)", 1250), (1657, "DTT Basic Monthly (NGN3700)", 3700),
                    (1662, "DTH Chinese Monthly (NGN19000)", 19000),
                    (1746, "DTH Combo Classic Monthly (NGN6800)", 6800),
                    (1747, "DTH Combo Classic Weekly (NGN2300)", 2300),
                    (1748, "DTH Combo Super Monthly (NGN9000)", 9000),
                    (1749, "DTH Combo Super Weekly (NGN3000)", 3000),
                    (1750, "DTH Combo Basic Monthly (NGN4700)", 4700)))
        self.assertEqual({plan.name: (plan.wema_code, int(plan.price)) for plan in CablePlan.available()}, {
            "GOtv Easy": ("1897", 4000), "GOtv Starter": ("1894", 6000),
            "GOtv Select": ("1896", 11000), "GOtv Sports": ("1895", 21000),
            "DStv Starter": ("1890", 6000), "DStv Select": ("1891", 11000),
            "DStv Sports": ("1892", 21000), "DStv Premium": ("1901", 44500),
            "StarTimes Nova (Antenna)": ("1322", 1900), "StarTimes Nova (Dish)": ("1318", 1900),
            "StarTimes Basic (Antenna)": ("1657", 3700), "StarTimes Basic (Dish)": ("1323", 5100),
            "StarTimes Classic (Antenna)": ("1654", 5500), "StarTimes Classic (Dish)": ("1329", 6800),
            "StarTimes Super (Antenna)": ("1655", 8800), "StarTimes Super (Dish)": ("1331", 9000)})
        self.assertIn("cable: 16 bouquet(s) mapped, 1 off sale", out)

        # The next deploy retires the packages that lost their number, and only those.
        call_command("seed_plans", stdout=StringIO())
        self.assertFalse(CablePlan.objects.get(cable_plan_code="dstv-compact").active)
        self.assertEqual(CablePlan.available().count(), 16)

    def test_other_rail_bouquets_are_left_alone(self):
        other = CablePlan.objects.create(provider="1", name="GOtv Jolli", cable_plan_code="vtpass:1:gotv-jolli",
                                         price=Decimal("5800"))
        _sync(_biller("GoTV", (12, "GOtv Jolli", 6000)))
        self.assertEqual(self.mapped(other)[:2], ("", Decimal("5800")))
