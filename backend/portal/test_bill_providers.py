from unittest.mock import patch

from django.test import override_settings

from portal.tests import PortalTestCase, make_staff
from utility import providers, vtpass
from utility.models import DataPlan
from whatsapp.models import AuditLog, SystemSetting


@override_settings(VAS_PROVIDER="wema", VTPASS={"MODE": "live", "API_KEY": "k",
                                                "PUBLIC_KEY": "p", "SECRET_KEY": "s"})
class BillProviderTests(PortalTestCase):
    def setUp(self):
        super().setUp()
        make_staff("owner", superuser=True)
        self.token = self.post("login", {"identifier": "owner", "password": "op-pass-123"}).json()["token"]

    def switch(self, service, provider="vtpass", expected="wema"):
        return self.post("bill-providers", {"service": service, "provider": provider,
                                            "expected": expected}, self.token)

    @patch("utility.vtpass.ready", return_value=False)
    def test_gate_and_permissions(self, _):
        make_staff("reader")
        token = self.post("login", {"identifier": "reader", "password": "op-pass-123"}).json()["token"]
        self.assertEqual(self.post("bill-providers", {}, token).status_code, 403)
        self.assertEqual(self.switch("airtime").status_code, 409)
        self.assertEqual(self.switch("remita").status_code, 400)
        self.assertFalse(vtpass.selected("mtn-airtime"))

    @patch("utility.vtpass.ready", return_value=True)
    @patch("utility.vtpass._request")
    def test_independent_routes_and_rollback(self, api, _):
        api.return_value = {"code": 1, "contents": {"balance": 0}}
        self.assertEqual(self.switch("airtime").status_code, 409)
        api.assert_called_once_with("GET", "balance")
        api.return_value["contents"]["balance"] = 100
        self.assertEqual(self.switch("airtime").status_code, 200)
        self.assertEqual(providers.vas_provider("Airtime MTN"), "vtpass")
        self.assertTrue(vtpass.selected("glo-airtime"))
        self.assertFalse(vtpass.selected("mtn-data"))
        self.assertFalse(vtpass.selected("dstv"))
        self.assertTrue(AuditLog.objects.filter(action="bills.provider").exists())
        self.assertEqual(self.switch("airtime").status_code, 409)
        api.reset_mock()
        self.assertEqual(self.switch("airtime", "wema", "vtpass").status_code, 200)
        api.assert_not_called()
        self.assertFalse(vtpass.selected("Airtime"))

    def test_catalogues_and_service_ids(self):
        for key, sid, label in (("cable", "gotv", "Cable TV"), ("exam", "jamb-mock-pin", "Exam PIN"),
                                ("electricity", "port harcourt-electric", "Electricity Ikeja"),
                                ("data", "9mobile-data", "Data MTN")):
            SystemSetting.set("vas_provider_" + key, "vtpass")
            self.assertTrue(vtpass.selected(sid))
            self.assertTrue(vtpass.selected(label))
        self.assertFalse(vtpass.selected("Betting"))
        DataPlan.objects.create(network="1", plan_type="1", plan_code="vtpass:mtn", price=100)
        DataPlan.objects.create(network="1", plan_type="1", plan_code="bank", wema_code="m", price=100)
        self.assertEqual(DataPlan.available().get().plan_code, "vtpass:mtn")
        SystemSetting.set("vas_provider_data", "wema")
        self.assertEqual(DataPlan.available().get().plan_code, "bank")
