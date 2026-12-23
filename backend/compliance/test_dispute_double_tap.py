"""Two taps on "Report a problem" are one dispute, even when they arrive together."""
import json

from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase

from compliance.models import Dispute
from wallet.services import debit
from wallet.tests import make_user
from whatsapp.models import AuditLog


class DisputeDoubleTapTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.token = make_user("08088880031", "tap@zitch.test", balance="5000")
        self.reference = debit(self.user, 1000, "Transfer to BOLA").reference
        self.client = Client(raise_request_exception=False)

    def post(self, path, **body):
        response = self.client.post(path, data=json.dumps({"access_token": self.token, **body}),
                                    content_type="application/json")
        return response.status_code, (response.json() if response.status_code != 500 else {})

    def open(self):
        return self.post("/api/disputes/open/", reference=self.reference, reason="not_received")

    def test_the_tap_that_loses_the_race_gets_the_same_dispute(self):
        """Both taps found no open dispute. The database lets one in, and the other
        answered 500 for a dispute that had been logged."""
        first_tap = []

        def other_tap_lands_after_the_look_up(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if not first_tap and sql.startswith("SELECT") and '"compliance_dispute"' in sql:
                first_tap.append(True)
                first_tap.append(Dispute.objects.create(
                    user=self.user, reference=self.reference, reason=Dispute.NOT_RECEIVED))
            return result

        with connection.execute_wrapper(other_tap_lands_after_the_look_up):
            status, body = self.open()
        self.assertEqual(status, 200)
        self.assertEqual(body["dispute_id"], first_tap[1].pk)
        self.assertEqual(Dispute.objects.count(), 1)

    def test_a_withdrawal_is_audited_as_the_customers_own(self):
        _, body = self.open()
        self.assertEqual(self.post("/api/disputes/withdraw/", dispute_id=body["dispute_id"])[0], 200)
        row = AuditLog.objects.get(action="dispute.withdrawn")
        self.assertEqual((row.actor_type, row.actor_id), ("user", str(self.user.pk)))
