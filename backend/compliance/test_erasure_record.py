"""An erasure clears what it says it clears, and records who carried it out."""
from unittest import mock

from django.contrib import admin
from django.test import RequestFactory, TestCase

from accounts.models import User
from compliance.models import DataSubjectRequest
from wallet.tests import make_user
from whatsapp.models import AuditLog

PHONE, EMAIL = "08088880021", "gone@zitch.test"


class ErasureRecordTests(TestCase):
    def setUp(self):
        self.user, _ = make_user(PHONE, EMAIL)

    def test_the_audit_row_names_the_operator_who_carried_it_out(self):
        """The erasure cannot be undone and takes two people. The second one was
        only ever named in a log line."""
        first, second = (User.objects.create_superuser(username=name, password="Op#pass123")
                         for name in ("op-a", "op-b"))
        model_admin = admin.site._registry[User]
        with mock.patch.object(model_admin, "message_user"):
            for action, operator in ((model_admin.dsr_request_erasure, first),
                                     (model_admin.dsr_carry_out_erasure, second)):
                request = RequestFactory().post("/admin/")
                request.user = operator
                action(request, User.objects.filter(pk=self.user.pk))
        self.assertEqual(DataSubjectRequest.objects.get().status, DataSubjectRequest.COMPLETED)
        self.assertEqual(AuditLog.objects.get(action="dsr.erased").actor_id, str(second.pk))
