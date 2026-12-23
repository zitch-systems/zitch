"""The data plans we sell are the bank's own packages, described truthfully."""
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from utility.data_bundles import days, period, read_package, short_list, sizes
from utility.models import DataPlan

CMD = "utility.management.commands.seed_wema_plans"


def _row(code, name, amount, validity="", description=""):
    return {"code": str(code), "name": name, "amount": amount, "validity": validity, "description": description}


# Packages as the bank's list really words them (deploy report, 22 Dec 2026).
MTN = [
    _row(107, "3.2GB - N1000 - 2days", 1000.0, "2Days"),
    _row(117, "1.5GB+1GB YT Night+100MB YT Music - N1000 - 7days", 1000.0, "7Days"),
    _row(161, "2GB+2mins+2GB Night Streaming + 200MB YTMusic - N1500 - 30days", 1500.0, "30Days"),
    _row(163, "3.5GB+5mins+2GB Night Streaming + 200MB YTMusic - N2500 - N30days", 2500.0, "30Days"),
    _row(168, "1.8GB + 6mins + 5SMS & move to XtraValue N1500 - 30days", 1500.0, "30Days"),
    _row(211, "1GB - N1000 -30 Days", 1000.0, "30 Days"),
    _row(218, "MTN 3GB 30Days #2000", 2000.0, "30Days"),
]


def _sync(rows_by_net, *options):
    def plans(network=""):
        rows = rows_by_net.get({"mtn": "1", "glo": "2", "airtel": "3", "9mobile": "4"}[network])
        return {"success": True, "plans": rows} if rows is not None else {"success": False}
    out = StringIO()
    with patch(f"{CMD}.wema.wema_live", return_value=True), \
            patch(f"{CMD}.wema.get_data_plans", side_effect=plans):
        call_command("seed_wema_plans", "--only", "data", *options, stdout=out)
    return out.getvalue()


class ReadPackageTests(SimpleTestCase):
    def read(self, *args, network="MTN"):
        return read_package(_row(*args), network)

    def test_the_banks_wording_becomes_a_plain_name(self):
        for row, name, validity in (
            (MTN[0], "3.2GB", "2 days"),
            (MTN[1], "1.5GB + 1GB YT Night + 100MB YT Music", "7 days"),
            (MTN[2], "2GB + 2mins + 2GB Night Streaming + 200MB YTMusic", "30 days"),
            (MTN[3], "3.5GB + 5mins + 2GB Night Streaming + 200MB YTMusic", "30 days"),
            (MTN[5], "1GB", "30 days"),
            (MTN[6], "3GB", "30 days"),
            (_row(199, "3.5GB - N1000 - 1day", 1000, "1Day"), "3.5GB", "1 day"),
            (_row(58, "6.15GB(3.15GB + 3GBNight) N2000 - 30days", 2000, "30 Days"), "6.15GB (3.15GB + 3GB Night)", "30 days"),
            (_row(76, "10GB + 2GB YT Night + 200MB (YT, IG & Tiktok) - N4000 -30day", 4000, "30 Days"),
             "10GB + 2GB YT Night + 200MB (YT, IG & Tiktok)", "30 days"),
            (_row(41, "11.4GB - N5000 -30Days", 5000, "30 Days"), "11.4GB", "30 days"),
            (_row(9, "Binge 1.5gb - N500 - 24hrs", 500, "24 hrs"), "1.5GB (Binge)", "1 day"),
            (_row(181, "150GB + 2GB daily upon exhausting main bundle - N30000 - 30days", 30000, "30 Days"),
             "150GB + 2GB a day upon exhausting main bundle", "30 days"),
            (_row(183, "260GB + 2GB daily upon exhausting main bundle", 45000, "30DAYS",
                  "MTN - 260GB + 2GB daily upon exhausting main bundle - NGN 45000"),
             "260GB + 2GB a day upon exhausting main bundle", "30 days"),
            (_row(175, "200GB + 5GB YT/MSTeams/Zoom - 37500 - 30days", 37500, "30 Days"), "200GB + 5GB YT/MSTeams/Zoom", "30 days"),
            (_row(37, "3.4GB (Special) - 1500 - 7days", 1500, "7 Days"), "3.4GB (Special)", "7 days"),
            (_row(38, "5.2GB- 2500 - 30days", 2500, "30 Days"), "5.2GB", "30 days"),
            (_row(98, "500MB - N500 - 7Days", 500, "7 Days", "AIRTEL - 500MB 7 days NGN 500"), "500MB", "7 days"),
            (_row(3, "1GB Daily - 24,000", 24000, "1 Day"), "1GB", "1 day"),
        ):
            with self.subTest(name=row["name"]):
                plan, why = read_package(row, "MTN")
                self.assertEqual((why, plan and (plan["name"], plan["validity"])), ("", (name, validity)))
                self.assertEqual((plan["price"], plan["wema_code"]), (Decimal(str(row["amount"])), row["code"]))

    def test_what_cannot_be_described_truthfully_is_not_sold(self):
        for row, why in (
            (MTN[4], "changes the customer's tariff"),
            (_row(1, "5GB Night - N500 - 30days", 500, "30 Days"), "only for certain apps or times"),
            (_row(2, "WhatsApp 1GB - N300 - 30days", 300, "30 Days"), "only for certain apps or times"),
            (_row(3, "Unlimited - N10000 - 30days", 10000, "30 Days"), "size is not clear"),
            (_row(4, "1GB or 2GB - N500 - 7days", 500, "7 Days"), "size is not clear"),
            (_row(5, "1GB - N500 - 7days", 500, "30 Days"), "its name gives another validity"),
            (_row(6, "1GB - N500 - 7days", 800, "7 Days"), "its name gives another price"),
            (_row(147, "445MB(420MB + 25MB Night) N200 - 2days", 200, "2 Days", "GLO - 445MB (420MB + 25MB Night) NGN 100"),
             "its description gives another price"),
            (_row(69, "2GB + 200MB (IG) - N750 - 2days", 750, "2 Days", "2GB + 200MB (IG) - 30 days"),
             "its description gives another validity"),
            (_row(156, "30GB (27GB + 3GB Night) Campus BoosterNGN 5000", 5000, "30 Days"), "only for campuses or routers"),
            (_row(182, "120GB + 5GB YT/MS Teams/Zoom (Broadband) - 24000 - 30days", 24000, "30 Days"),
             "only for campuses or routers"),
            (_row(7, "1GB - N500", 500), "validity is not clear"),
            (_row(8, "1GB - 7days", None, "7 Days"), "no price"),
            (_row(8, "1GB - 7days", 0, "7 Days"), "no usable price"),
            (_row("", "1GB - 7days", 500, "7 Days"), "no package number"),
            (_row("MTN-1", "1GB - 7days", 500, "7 Days"), "no package number"),
        ):
            with self.subTest(name=row["name"], why=why):
                self.assertEqual(read_package(row, "MTN"), (None, why))

    def test_a_long_name_says_there_is_more_rather_than_being_cut_mid_word(self):
        plan, _ = self.read(1, "10GB + 2GB YouTube Night + 1GB Instagram and TikTok + 500MB WhatsApp - N5000 - 30days", 5000, "30")
        self.assertEqual(plan["name"], "10GB + 2GB YouTube Night + 1GB Instagram and TikTok + more")
        self.assertLessEqual(len(plan["name"]), 60)

    def test_sizes_and_days_are_amounts_not_text(self):
        self.assertEqual(sizes("1.5GB"), [1500])
        self.assertEqual(sizes("3GBNight"), [3000])
        self.assertEqual((days("1 Month"), days("Weekly"), days("24 hrs"), days("36 hours")), ({30}, {7}, {1}, set()))
        self.assertEqual([period(v) for v in ("2 days", "7 days", "14 days", "30 days", "365 days", "")],
                         ["daily", "weekly", "weekly", "monthly", "longer", ""])


class ImportTests(TestCase):
    def setUp(self):
        self.old = DataPlan.objects.create(network="1", plan_type="1", plan_code="mtn-sme-1500",
                                           name="1.5GB", validity="30 days", price=1000, wema_code="117")

    def on_sale(self, network="1"):
        return set(DataPlan.available(network=network).values_list("wema_code", flat=True))

    def test_the_banks_packages_replace_our_sample_plans(self):
        out = _sync({"1": MTN})
        self.assertEqual(self.on_sale(), {"107", "117", "161", "163", "211", "218"})
        self.old.refresh_from_db()
        self.assertEqual(self.old.wema_code, "")
        plan = DataPlan.objects.get(plan_code="wema:1:117")
        self.assertEqual((plan.size, plan.extras, plan.validity, plan.price),
                         ("1.5GB", "plus 1GB YT Night + 100MB YT Music", "7 days", Decimal("1000")))
        self.assertIn("1.5GB + 1GB YT Night + 100MB YT Music | 7 days | N1000.00 <- 117 [1.5GB+1GB YT Night", out)
        self.assertIn("not offered, changes the customer's tariff: 168 [", out)
        self.assertIn("data: 6 bank plan(s) on sale, 1 not offered", out)

    def test_what_a_size_is_made_of_is_not_shown_as_a_bonus(self):
        _sync({"2": [_row(58, "6.15GB(3.15GB + 3GBNight) N2000 - 30days", 2000, "30 Days")]})
        plan = DataPlan.objects.get(plan_code="wema:2:58")
        self.assertEqual((plan.size, plan.extras), ("6.15GB", "3.15GB + 3GB Night"))

    def test_the_report_carries_the_banks_description(self):
        row = {**MTN[5], "description": "Works from 12am to 5am"}
        self.assertIn("[1GB - N1000 -30 Days | Works from 12am to 5am]", _sync({"1": [row]}, "--dry-run"))

    def test_dry_run_reports_and_writes_nothing(self):
        out = _sync({"1": MTN}, "--dry-run")
        self.assertIn("data: 6 bank plan(s) on sale, 1 not offered (dry-run)", out)
        self.assertEqual((DataPlan.objects.count(), self.on_sale()), (1, {"117"}))

    def test_next_import_reprices_and_retires_but_respects_the_operators_switch(self):
        _sync({"1": MTN})
        DataPlan.objects.filter(plan_code="wema:1:107").update(active=False)
        _sync({"1": [MTN[0], _row(211, "1GB - N1200 - 30 Days", 1200, "30 Days")]})
        self.assertEqual(self.on_sale(), {"211"})
        self.assertEqual(DataPlan.objects.get(plan_code="wema:1:211").price, Decimal("1200"))
        self.assertFalse(DataPlan.objects.get(plan_code="wema:1:107").active)

    def test_an_answer_without_the_list_changes_nothing(self):
        for answer in ({}, {"1": []}, {"1": [_row(1, "Something else", 500)]}):
            with self.subTest(answer=answer):
                self.assertIn("unchanged", _sync(answer))
                self.assertEqual(self.on_sale(), {"117"})

    def test_other_networks_and_the_other_provider_are_left_alone(self):
        DataPlan.objects.create(network="2", plan_type="1", plan_code="glo", name="1GB",
                                validity="30 days", price=500, wema_code="50")
        other = DataPlan.objects.create(network="1", plan_type="1", plan_code="vtpass:1:x", name="1GB",
                                        validity="30 days", price=500, wema_code="keep")
        _sync({"1": MTN})
        other.refresh_from_db()
        self.assertEqual((self.on_sale("2"), other.wema_code), ({"50"}, "keep"))

    def test_the_same_offer_twice_is_listed_once(self):
        out = _sync({"1": [MTN[5], _row(300, "MTN 1GB 30 days N1000", 1000, "30 days"), MTN[5]]})
        self.assertEqual(self.on_sale(), {"211"})
        self.assertIn("not offered, same as 211: 300", out)
        self.assertIn("not offered, package number is repeated: 211", out)

    def test_the_admin_preview_shows_the_total_of_a_long_list(self):
        from django.contrib import admin
        page = admin.site._registry[DataPlan]
        rows = [_row(n, f"{n}GB - N500 - 7days", 500, "7 Days") for n in range(1, 60)]
        with patch(f"{CMD}.wema.wema_live", return_value=True), \
                patch(f"{CMD}.wema.get_data_plans", return_value={"success": True, "plans": rows}), \
                patch.object(page, "message_user") as shown:
            page.preview_wema_codes(None, None)
        text = shown.call_args.args[1]
        self.assertTrue(text.startswith("DRY RUN — nothing written. data: 236 bank plan(s) on sale, 0 not offered"), text[:120])
        self.assertTrue(text.endswith("and 197 more"), text[-40:])

    def test_purchase_sends_the_banks_number_and_price(self):
        from utility.providers import _wema_vas_route
        _sync({"1": MTN})
        self.assertEqual(_wema_vas_route("mtn-data", {"variation_code": "wema:1:218"}),
                         {"type": "data", "code": "218", "amount": Decimal("2000")})

    def test_the_app_gets_every_plan_with_its_parts_and_no_empty_plan_types(self):
        _sync({"1": MTN})
        body = self.client.post("/api/utility/get_data_plans/", {"datanetwork": "1", "selectedPlanType": "3"},
                                content_type="application/json").json()
        self.assertFalse(body["has_plan_types"])
        self.assertEqual([p["period"] for p in body["data_plans"]], ["monthly"] * 4 + ["weekly", "daily"])
        self.assertEqual({k: body["data_plans"][4][k] for k in ("size", "extras", "name")},
                         {"size": "1.5GB", "extras": "plus 1GB YT Night + 100MB YT Music",
                          "name": "1.5GB + 1GB YT Night + 100MB YT Music"})


class ShortListTests(SimpleTestCase):
    def test_a_long_list_is_cut_to_a_useful_mix(self):
        plans = [DataPlan(pk=i * 10 + n, name=f"{n + 1}GB", validity=f"{d} days", price=500 * (n + 1), wema_code="1")
                 for i, d in enumerate((1, 7, 30, 365)) for n in range(9)]
        plans.append(DataPlan(pk=99, name="4GB", validity="30 days", price=500, wema_code="1"))
        got = [(p.size, p.validity) for p in short_list(plans, 8)]
        self.assertEqual(got, [("4GB", "30 days"), ("2GB", "30 days"), ("3GB", "30 days"), ("4GB", "30 days"),
                               ("1GB", "7 days"), ("2GB", "7 days"), ("1GB", "1 days"), ("2GB", "1 days")])
        self.assertEqual(len(short_list(plans, 20)), 20)

    def test_a_short_list_is_shown_whole_and_empty_groups_are_filled(self):
        weekly = [DataPlan(pk=n, name=f"{n + 1}GB", validity="7 days", price=500 * (n + 1)) for n in range(12)]
        self.assertEqual(len(short_list(weekly, 8)), 8)
        self.assertEqual(short_list(weekly[:3], 8), weekly[:3])
