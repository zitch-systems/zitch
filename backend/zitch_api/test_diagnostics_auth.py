"""A refused diagnostics request learns nothing about the configured token."""
import json
import os
from unittest.mock import patch

from django.test import Client, SimpleTestCase


class WemaDiagnoseRefusalTests(SimpleTestCase):
    def test_a_wrong_token_gets_a_bare_403_without_token_lengths(self):
        with patch.dict(os.environ, {"WEMA_DIAG_TOKEN": "x" * 37, "DIAG_TOKEN": ""}), \
                patch("utility.wema.wema_probe") as probe:
            r = Client().post("/wema-diagnose", data=b"{}", content_type="application/json",
                              HTTP_AUTHORIZATION="Bearer wrong")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(json.loads(r.content), {"detail": "forbidden"})
        self.assertNotIn(b"37", r.content)
        probe.assert_not_called()
