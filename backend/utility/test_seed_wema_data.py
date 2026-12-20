"""seed_wema_plans must map a data plan only to the one bank bundle it really is."""
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from utility.models import DataPlan

CMD = "utility.management.commands.seed_wema_plans"


def _sync(rows_by_net):
    def plans(network=""):
        key = {"mtn": "1", "glo": "2", "airtel": "3", "9mobile": "4"}.get(network.lower(), network)
        rows = rows_by_net.get(key)
        return {"success": True, "plans": rows} if rows is not None else {"success": False}
    out = StringIO()
    with patch(f"{CMD}.wema.wema_live", return_value=True), \
            patch(f"{CMD}.wema.get_data_plans", side_effect=plans), \
            patch(f"{CMD}._NET", {"1": "1", "2": "2", "3": "3", "4": "4"}):
        call_command("seed_wema_plans", "--only", "data", stdout=out)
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
