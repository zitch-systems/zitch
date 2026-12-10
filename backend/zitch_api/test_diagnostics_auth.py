"""A refused diagnostics request learns nothing about the configured token."""
import os
from unittest.mock import patch

from django.test import Client, SimpleTestCase


class WemaDiagnoseRefusalTests(SimpleTestCase):
    def test_a_wrong_token_looks_like_diagnostics_are_off(self):
        with patch.dict(os.environ, {"WEMA_DIAG_TOKEN": "x" * 37, "DIAG_TOKEN": ""}), \
                patch("utility.wema.wema_probe") as probe:
            r = Client().post("/wema-diagnose", data=b"{}", content_type="application/json",
                              HTTP_AUTHORIZATION="Bearer wrong")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(b"37", r.content)
        with patch.dict(os.environ, {"WEMA_DIAG_TOKEN": "", "DIAG_TOKEN": ""}):
            unset = Client().post("/wema-diagnose", data=b"{}", content_type="application/json")
        self.assertEqual((unset.status_code, unset.content), (r.status_code, r.content))
        probe.assert_not_called()
