"""seed_wema_plans must map a data plan only to the one bank bundle it really is."""
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from utility.models import DataPlan

CMD = "utility.management.commands.seed_wema_plans"


def _sync(rows_by_net, *options):
    def plans(network=""):
        key = {"mtn": "1", "glo": "2", "airtel": "3", "9mobile": "4"}.get(network.lower(), network)
        rows = rows_by_net.get(key)
        return {"success": True, "plans": rows} if rows is not None else {"success": False}
    out = StringIO()
    with patch(f"{CMD}.wema.wema_live", return_value=True), \
            patch(f"{CMD}.wema.get_data_plans", side_effect=plans), \
            patch(f"{CMD}._NET", {"1": "1", "2": "2", "3": "3", "4": "4"}):
        call_command("seed_wema_plans", "--only", "data", *options, stdout=out)
    return out.getvalue()


class DataMatchTests(TestCase):
    def setUp(self):
        self.plan = DataPlan.objects.create(network="1", plan_type="1", plan_code="mtn-1500",
                                            name="1.5GB", validity="30 days", price=Decimal("1000"))

    def code(self):
        self.plan.refresh_from_db()
        return self.plan.wema_code

    def test_single_price_match_is_mapped(self):
        _sync({"1": [{"code": "A", "name": "MTN 1.5GB 30 days", "amount": "1000"}]})
        self.assertEqual(self.code(), "A")

    def test_same_price_bundles_are_told_apart_by_name(self):
        _sync({"1": [{"code": "D", "name": "MTN 1GB 1 day", "amount": "1000"},
                     {"code": "M", "name": "MTN 1.5GB 30 days", "amount": "1000"}]})
        self.assertEqual(self.code(), "M")

    def test_ambiguous_match_is_left_unmapped(self):
        _sync({"1": [{"code": "D", "name": "Daily bundle", "amount": "1000"},
                     {"code": "W", "name": "Weekly bundle", "amount": "1000"}]})
        self.assertEqual(self.code(), "")

    def test_name_match_at_a_different_price_is_not_used(self):
        _sync({"1": [{"code": "X", "name": "1.5GB", "amount": "1200"}]})
        self.assertEqual(self.code(), "")

    def test_stale_code_is_cleared_and_plan_goes_off_sale(self):
        DataPlan.objects.filter(pk=self.plan.pk).update(wema_code="OLD")
        _sync({"1": [{"code": "Y", "name": "Other", "amount": "500"}]})
        self.assertEqual(self.code(), "")
        self.assertFalse(DataPlan.available().filter(pk=self.plan.pk).exists())

    def test_network_whose_catalogue_failed_is_untouched(self):
        DataPlan.objects.filter(pk=self.plan.pk).update(wema_code="KEEP")
        _sync({})
        self.assertEqual(self.code(), "KEEP")

    def test_lone_package_at_our_price_must_also_be_our_size(self):
        """The only package at our price used to be taken whatever it held."""
        for name in ("MTN 1GB 30 days", "MTN 15GB 30 days", "MTN 11.5GB 30 days", "MTN 1.5MB 30 days",
                     "Monthly bundle", "1.5GB + 500MB 30 days"):
            with self.subTest(name=name):
                _sync({"1": [{"code": "117", "name": name, "amount": "1000"}]})
                self.assertEqual(self.code(), "")

    def test_package_must_last_as_long_as_we_say(self):
        for validity, code in (("30 days", "A"), ("30", "A"), ("1 Month", "A"), ("Monthly", "A"),
                               ("7 days", ""), ("Weekly", ""), ("7", ""), ("", ""), ("See website", "")):
            with self.subTest(validity=validity):
                DataPlan.objects.filter(pk=self.plan.pk).update(wema_code="")
                _sync({"1": [{"code": "A", "name": "MTN 1.5 GB", "amount": 1000, "validity": validity}]})
                self.assertEqual(self.code(), code)

    def test_size_and_validity_may_be_in_the_description(self):
        _sync({"1": [{"code": "A", "name": "MTN Xtra", "amount": 1000,
                      "description": "1500MB for 30 days"}]})
        self.assertEqual(self.code(), "A")

    def test_two_identical_packages_are_left_for_a_person(self):
        _sync({"1": [{"code": "A", "name": "1.5GB 30 days", "amount": 1000},
                     {"code": "B", "name": "1.5GB night 30 days", "amount": 1000}]})
        self.assertEqual(self.code(), "")

    def test_report_names_the_bank_package_and_writes_nothing_when_dry(self):
        out = _sync({"1": [{"code": "A", "name": "MTN 1.5GB", "amount": 1000, "validity": "30 days"}]},
                    "--dry-run")
        self.assertIn("-> A [MTN 1.5GB | 30 days | N1000.00]", out)
        self.assertIn("data: 1 plan(s) mapped, 0 off sale (dry-run)", out)
        self.assertEqual(self.code(), "")

    def test_plan_that_was_never_mapped_is_reported_with_the_closest_packages(self):
        """It used to be left out, so four plans off sale read as "0 unmapped"."""
        out = _sync({"1": [{"code": "P", "name": "1GB", "amount": 1000, "validity": "7 days"},
                           {"code": "S", "name": "1.5GB", "amount": 1200, "validity": "30 days"},
                           {"code": "Z", "name": "40GB", "amount": 9000, "validity": "30 days"}]})
        self.assertIn("P [1GB | 7 days | N1000.00]; S [1.5GB | 30 days | N1200.00]", out)
        self.assertNotIn("Z [", out)
        self.assertIn("data: 0 plan(s) mapped, 1 off sale", out)

    def test_empty_catalogue_does_not_take_plans_off_sale(self):
        DataPlan.objects.filter(pk=self.plan.pk).update(wema_code="KEEP")
        self.assertIn("did not load", _sync({"1": []}))
        self.assertEqual(self.code(), "KEEP")

    def test_other_rail_plans_are_left_alone(self):
        other = DataPlan.objects.create(network="1", plan_type="1", plan_code="vtpass:mtn-data:x",
                                        name="1.5GB", validity="30 days", price=Decimal("1000"))
        _sync({"1": [{"code": "A", "name": "1.5GB 30 days", "amount": 1000}]})
        other.refresh_from_db()
        self.assertEqual((self.code(), other.wema_code), ("A", ""))
