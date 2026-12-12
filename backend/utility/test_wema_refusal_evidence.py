"""The unreachable log line carries what the bank needs to trace a refused call."""
import json

import requests
from django.test import SimpleTestCase

from utility import wema

GATEWAY_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def _response(status, body=b"", headers=None,
              url="https://prism.alat.ng/wallet/api/Account/transhistoryV2/0123456789?x=1"):
    resp = requests.Response()
    resp.status_code = status
    resp._content = body
    resp.headers.update(headers or {})
    resp.url = url
    resp.request = requests.Request("GET", url).prepare()
    return resp


def _log_line(exc):
    with SimpleTestCase().assertLogs("zitch", level="WARNING") as captured:
        result = wema._unreachable(exc)
    assert result["success"] is False
    return "\n".join(captured.output)


class RefusalEvidenceTests(SimpleTestCase):
    def test_json_502_logs_route_request_id_and_masked_gateway_message(self):
        body = json.dumps({"statusCode": 502,
                           "message": "Backend unavailable for 0123456789"}).encode()
        resp = _response(502, body, {"apim-request-id": GATEWAY_ID,
                                     "Content-Type": "application/json",
                                     "Server": "Microsoft-IIS/10.0"})
        with self.assertRaises(requests.HTTPError) as raised:
            wema._raise_if_ambiguous(resp)
        line = _log_line(raised.exception)
        self.assertIn("http_status=502", line)
        self.assertIn("host=prism.alat.ng", line)
        self.assertIn("route=/wallet/api/Account/transhistoryV2", line)
        self.assertIn(f"request_id={GATEWAY_ID}", line)
        self.assertIn("server=Microsoft-IIS/10.0", line)
        self.assertIn("content_type=application/json", line)
        self.assertIn("gateway_message='Backend unavailable for #'", line)
        # Neither the account segment of the path nor the query is logged.
        self.assertNotIn("0123456789", line)
        self.assertNotIn("x=1", line)

    def test_html_502_without_request_id_says_so(self):
        resp = _response(502, b"<html>Bad Gateway</html>", {"Content-Type": "text/html"})
        line = _log_line(requests.HTTPError("x", response=resp))
        self.assertIn("request_id=-", line)
        self.assertIn("bytes=24", line)
        self.assertNotIn("gateway_message", line)
        self.assertNotIn("Bad Gateway", line)

    def test_header_values_cannot_forge_a_log_line(self):
        resp = _response(503, b"{}", {"Server": "edge\nINFO forged settled"})
        line = _log_line(requests.HTTPError("x", response=resp))
        self.assertNotIn("\nINFO forged", line)

    def test_connection_error_logs_route_only(self):
        exc = requests.ConnectionError("refused")
        exc.request = requests.Request(
            "POST", "https://prism.alat.ng/airtime/api/PurchaseAirtime").prepare()
        line = _log_line(exc)
        self.assertIn("http_status=None", line)
        self.assertIn("route=/airtime/api/PurchaseAirtime", line)
        self.assertNotIn("request_id", line)

    def test_no_request_at_all_still_logs(self):
        line = _log_line(requests.Timeout("slow"))
        self.assertIn("error_type=Timeout", line)
        self.assertIn("host=-", line)


class ProductMountTests(SimpleTestCase):
    """12 Dec 2026: the mount used one of the four route segments, so a refused
    statement read and a refused balance read logged the same route."""

    def test_statement_and_balance_reads_log_different_routes(self):
        for url, route, hidden in (
            ("https://prism.alat.ng/ws-acct-mgt/api/AccountMaintenance/CustomerAccount/transhistoryV2",
             "route=/ws-acct-mgt/api/AccountMaintenance/CustomerAccount/transhistoryV2 ", None),
            ("https://prism.alat.ng/ws-acct-mgt/api/AccountMaintenance/CustomerAccount/"
             "GetAccountV2/accountNumber/0123456789",
             "route=/ws-acct-mgt/api/AccountMaintenance/CustomerAccount/GetAccountV2 ", "0123456789"),
        ):
            resp = _response(502, b"<html>502</html>", {"Content-Type": "text/html"}, url=url)
            line = _log_line(requests.HTTPError("x", response=resp))
            self.assertIn(route, line)
            if hidden:
                self.assertNotIn(hidden, line)

    def test_a_card_token_after_the_mount_is_still_not_logged(self):
        url = ("https://prism.alat.ng/card-management/api/Partner/partnerCard/"
               "virtual-card-details/tokenwithoutdigits")
        line = _log_line(requests.HTTPError("x", response=_response(502, b"", url=url)))
        self.assertIn("route=/card-management/api/Partner/partnerCard/virtual-card-details ", line)
        self.assertNotIn("tokenwithoutdigits", line)
