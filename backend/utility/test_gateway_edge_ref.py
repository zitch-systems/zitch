"""The gateway failure line carries the bank's edge trace id.

From 20 December 2026 every Tier 2 upgrade came back as an HTML page from the
bank's gateway after exactly 120 seconds, with no ``apim-request-id`` on it, so
``request_id=-`` was all the log could say and the bank had nothing to search.
Those responses do carry ``x-azure-ref``, the Azure Front Door trace id, which
the bank CAN search. It is not a well-formed APIM request id, so the existing
``request_id`` field cannot hold it; it goes in its own field.
"""
from django.test import SimpleTestCase

from utility import wema


class _Response:
    def __init__(self, headers=None, content=b"", status_code=504):
        self.headers = headers or {}
        self.content = content
        self.status_code = status_code


class _Error(Exception):
    pass


class EdgeReferenceTests(SimpleTestCase):
    def evidence(self, headers, **kwargs):
        response = _Response(headers, **kwargs)
        return wema._refusal_evidence(_Error("boom"), response)

    def test_edge_reference_is_logged(self):
        """The one id the bank can trace reaches the log."""
        ref = "20261231T135005Z-17cdd8797fcsb64vhC1FRA88cw0000001z100000000068x9"
        self.assertIn(f"edge_ref={ref}", self.evidence({"x-azure-ref": ref}))

    def test_missing_edge_reference_reads_as_a_dash(self):
        self.assertIn("edge_ref=-", self.evidence({"Content-Type": "text/html"}))

    def test_edge_reference_is_bounded_and_single_token(self):
        """A header is attacker-reachable in principle: no spaces, no newlines,
        and short enough that it cannot push the rest of the line out."""
        line = self.evidence({"x-azure-ref": "a b\nc" + "z" * 400})
        edge = [f for f in line.split() if f.startswith("edge_ref=")]
        self.assertEqual(len(edge), 1, line)
        self.assertLessEqual(len(edge[0]), 140)
        self.assertNotIn("\n", line)

    def test_request_id_still_reported_separately(self):
        """edge_ref does not stand in for a real APIM request id."""
        line = self.evidence({"apim-request-id": "123e4567-e89b-12d3-a456-426614174000",
                              "x-azure-ref": "20261231T135005Z-abc"})
        self.assertIn("request_id=123e4567-e89b-12d3-a456-426614174000", line)
        self.assertIn("edge_ref=20261231T135005Z-abc", line)

    def test_no_response_still_logs(self):
        """A request that never got an answer has no headers to read."""
        self.assertNotIn("edge_ref", wema._refusal_evidence(_Error("boom"), None))
