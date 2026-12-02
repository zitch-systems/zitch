"""2 Dec 2026: OPay name enquiries hung for 30 s and the WhatsApp send-money form
showed "Couldn't load content"; the chat said "check the number"."""
from unittest.mock import patch

import requests
from django.test import TestCase, override_settings

from utility import wema
from utility.test_wema import WEMA_LIVE


@override_settings(WEMA=WEMA_LIVE)
class NameEnquiryTimeoutTests(TestCase):
    def test_the_name_enquiry_gives_up_in_time_for_the_form(self):
        with patch.object(wema, "_get", side_effect=requests.ReadTimeout("slow")) as get:
            out = wema.resolve_account("8166938327", "100004")
        self.assertLess(get.call_args.kwargs["timeout"], 10)
        self.assertFalse(out["success"])
        self.assertTrue(out["unreachable"])

    def test_a_refusal_is_not_reported_as_unanswered(self):
        resp = type("R", (), {"status_code": 400, "headers": {},
                              "json": lambda self: {"result": None, "hasError": True,
                                                    "errorMessage": "Account Enquiry Failed."}})()
        with patch.object(wema, "_get", return_value=resp):
            out = wema.resolve_account("8166938327", "100004")
        self.assertFalse(out["success"])
        self.assertFalse(out.get("unreachable"))
