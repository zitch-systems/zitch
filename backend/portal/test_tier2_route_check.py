"""The Tier 2 route check: can staff find out whether the bank's Tier 2 service is
answering, without asking a customer to stand in front of a camera again?

Tier 2 upgrades failed from 20 December 2026 because the bank's gateway answered
with a page of its own instead of passing the request on. Nothing else Zitch calls
is on that route, so the only way to know whether it was fixed was to spend a
customer's attempt on it. These tests pin the two things that make the check safe
to press: the request carries nothing the bank could act on, and it goes to exactly
the route a real upgrade goes to.
"""
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from portal.tests import make_staff
from utility import wema
from whatsapp.models import AuditLog

User = get_user_model()

WEMA_LIVE = {"BASE_URL": "https://prism.alat.ng", "CHANNEL_ID": "channel-1",
             "KEYS": {"wallet": "subkey", "upgrade": "upgrade-key"}}


def _answer(body, status=200):
    """The bank's own service answering: a real status and parseable JSON."""
    response = MagicMock()
    response.status_code = status
    response.json.return_value = body
    return response


def _gateway_page(status=504):
    """The gateway refusing with a page of its own: no JSON in it at all."""
    response = MagicMock()
    response.status_code = status
    response.json.side_effect = ValueError("no JSON")
    return response


@override_settings(WEMA=WEMA_LIVE)
class Tier2RouteProbeTests(TestCase):
    def test_it_carries_nothing_the_bank_could_act_on(self):
        """The whole reason this is safe to press: an empty request cannot upgrade
        anybody, because it names nobody."""
        with patch("utility.wema._post", return_value=_answer({"message": "x"}, 400)) as post:
            wema.tier2_route_probe()
        body = post.call_args[0][2]
        self.assertEqual(body, {"accountNumber": "", "nin": "", "bvn": "", "liveImageOfFace": ""})

    def test_it_asks_the_same_route_a_real_upgrade_asks(self):
        """A check on a different route would answer a question nobody asked."""
        with patch("utility.wema._post", return_value=_answer({}, 400)) as probe:
            wema.tier2_route_probe()
        with patch("utility.wema._post", return_value=_answer({"message": "ok"})) as real:
            wema.upgrade_tier2("0155500011", bvn="2" * 11, nin="1" * 11, live_image="b64")
        self.assertEqual(probe.call_args[0][1], real.call_args[0][1])
        self.assertEqual(probe.call_args[0][1], wema.TIER2_UPGRADE_PATH)

    def test_the_service_refusing_an_empty_request_means_the_route_works(self):
        with patch("utility.wema._post",
                   return_value=_answer({"message": "Account number is required"}, 400)):
            result = wema.tier2_route_probe()
        self.assertTrue(result["route_live"])
        self.assertEqual(result["answered_by"], "service")
        self.assertEqual(result["http_status"], 400)
        self.assertIn("Account number is required", result["bank_message"])
        self.assertIn("working again", result["verdict"])

    def test_the_gateway_page_means_it_is_still_down(self):
        """The December failure, exactly: a 504 the bank's own service never saw."""
        error = requests.HTTPError("504")
        error.response = _gateway_page(504)
        with patch("utility.wema._post", side_effect=error):
            result = wema.tier2_route_probe()
        self.assertFalse(result["route_live"])
        self.assertEqual(result["answered_by"], "gateway")
        self.assertEqual(result["http_status"], 504)
        self.assertIn("same failure customers are getting", result["verdict"])

    def test_an_auth_refusal_is_not_mistaken_for_a_working_route(self):
        """The gateway refuses an unauthenticated or unknown route in JSON of its own.
        Reading that as "the service answered" would call the route fixed while
        customers were still failing — and point at the bank instead of our key."""
        for status in (401, 403, 404):
            with self.subTest(status=status):
                error = requests.HTTPError(str(status))
                error.response = _answer({"message": "denied"}, status)
                with patch("utility.wema._post", side_effect=error):
                    result = wema.tier2_route_probe()
                self.assertFalse(result["route_live"])
                self.assertEqual(result["answered_by"], "gateway")
                self.assertIn("Account Upgrade key", result["verdict"])

    def test_no_answer_at_all_is_reported_as_such(self):
        with patch("utility.wema._post", side_effect=requests.ConnectTimeout("nothing")):
            result = wema.tier2_route_probe()
        self.assertFalse(result["route_live"])
        self.assertEqual(result["answered_by"], "nothing")
        self.assertEqual(result["error_type"], "ConnectTimeout")

    def test_an_unkeyed_deploy_sends_nothing(self):
        with override_settings(WEMA={"BASE_URL": "", "CHANNEL_ID": "", "KEYS": {}}), \
                patch("utility.wema._post") as post:
            result = wema.tier2_route_probe()
        post.assert_not_called()
        self.assertFalse(result["asked"])

    def test_it_does_not_wait_as_long_as_a_real_upgrade(self):
        """An operator is watching a page: two minutes of nothing is not an answer."""
        with patch("utility.wema._post", return_value=_answer({}, 400)) as post:
            wema.tier2_route_probe()
        self.assertEqual(post.call_args[1]["timeout"], wema.TIER2_PROBE_TIMEOUT)
        self.assertLess(wema.TIER2_PROBE_TIMEOUT[1], wema.TIER2_ANSWER_TIMEOUT[1])


@override_settings(WEMA=WEMA_LIVE)
class Tier2RouteButtonTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.staff = User.objects.create_user(username="ops-t2", password="pw-t2-1",
                                              is_staff=True, is_superuser=True)

    def test_a_page_load_never_asks_the_bank(self):
        """It is a partner's production gateway, not ours to poll."""
        self.client.force_login(self.staff)
        with patch("utility.wema.tier2_route_probe") as probe:
            res = self.client.get("/admin/diagnostics/")
        probe.assert_not_called()
        self.assertIn("Check the route", res.content.decode())

    def test_the_button_asks_and_shows_the_verdict(self):
        self.client.force_login(self.staff)
        with patch("utility.wema.tier2_route_probe",
                   return_value={"route_live": True, "verdict": "The route is working"}) as probe:
            res = self.client.post("/admin/diagnostics/", {"tier2_probe": "1"})
        probe.assert_called_once_with()
        self.assertIn("The route is working", res.content.decode())

    def test_only_a_role_that_may_change_settings_can_ask(self):
        for role, asks in (("read_only", False), ("support", False), ("finance", False)):
            with self.subTest(role=role), \
                    patch("utility.wema.tier2_route_probe", return_value={}) as probe:
                self.client.force_login(make_staff(f"t2-{role}", role=role))
                res = self.client.post("/admin/diagnostics/", {"tier2_probe": "1"})
                self.assertEqual(res.status_code, 200)
                self.assertFalse(probe.called)
                self.assertIn("can&#x27;t send a request to the bank", res.content.decode())

    def test_the_bank_is_asked_at_most_once_a_minute(self):
        """A failure makes people press a button again; the bank should not feel it."""
        self.client.force_login(self.staff)
        with patch("utility.wema.tier2_route_probe", return_value={"verdict": "x"}) as probe:
            self.client.post("/admin/diagnostics/", {"tier2_probe": "1"})
            res = self.client.post("/admin/diagnostics/", {"tier2_probe": "1"})
        self.assertEqual(probe.call_count, 1)
        self.assertIn("less than a minute ago", res.content.decode())

    def test_each_check_is_on_the_audit_log(self):
        self.client.force_login(self.staff)
        with patch("utility.wema.tier2_route_probe", return_value={"verdict": "x"}):
            self.client.post("/admin/diagnostics/", {"tier2_probe": "1"})
        row = AuditLog.objects.get(action="diagnostics.tier2_probe")
        self.assertEqual(row.actor_id, str(self.staff.pk))

    def test_a_broken_check_does_not_take_the_page_down(self):
        self.client.force_login(self.staff)
        with patch("utility.wema.tier2_route_probe", side_effect=RuntimeError("probe broke")):
            res = self.client.post("/admin/diagnostics/", {"tier2_probe": "1"})
        self.assertEqual(res.status_code, 200)
        self.assertIn("probe broke", res.content.decode())

    def test_pressing_it_never_sends_an_sms(self):
        self.client.force_login(self.staff)
        with patch("utility.wema.tier2_route_probe", return_value={"verdict": "x"}), \
                patch("utility.providers.sms_probe") as sms:
            self.client.post("/admin/diagnostics/", {"tier2_probe": "1"})
        sms.assert_not_called()

    def test_the_result_carries_no_secret(self):
        self.client.force_login(self.staff)
        with patch("utility.wema._post", return_value=_answer({"message": "no account"}, 400)):
            res = self.client.post("/admin/diagnostics/", {"tier2_probe": "1"})
        body = res.content.decode()
        self.assertNotIn("upgrade-key", body)
        self.assertNotIn("channel-1", body)
        self.assertIn("no account", body)
