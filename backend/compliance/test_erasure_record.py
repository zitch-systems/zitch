"""An erasure clears what it says it clears, and records who carried it out."""
import shutil
import tempfile
from unittest import mock

from django.contrib import admin
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import RequestFactory, TestCase, override_settings

from accounts.models import OTP, User
from compliance.models import DataSubjectRequest
from compliance.services import erase_user_data
from wallet.tests import make_user
from whatsapp import providers, reply_facts
from whatsapp.health import whatsapp_diagnostics
from whatsapp.models import AuditLog, WaMessageLog, WhatsAppLink
from zitch_api.urls import _whatsapp_outbound_failing

PHONE, EMAIL = "08088880021", "gone@zitch.test"


class ErasureRecordTests(TestCase):
    def setUp(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        self.user, _ = make_user(PHONE, EMAIL)

    def add_photo(self):
        self.user.avatar = default_storage.save(f"avatars/{self.user.pk}-ab12.jpg", ContentFile(b"photo"))
        self.user.save(update_fields=["avatar"])
        return self.user.avatar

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

    def test_one_time_codes_do_not_keep_the_phone_and_email(self):
        """Code rows are never deleted (they count the day's allowance), so this
        table kept both after the record said they were cleared."""
        for purpose in (OTP.SIGNUP, OTP.RESET):
            OTP.issue(phone=PHONE, code="123456", email=EMAIL, purpose=purpose)
        other = OTP.issue(phone="08088880022", code="123456", email="other@zitch.test")
        outcome = erase_user_data(self.user)
        self.assertEqual(list(OTP.objects.all()), [other])
        self.assertEqual(outcome["deleted"]["one_time_codes"], 2)

    def test_the_photo_is_deleted_with_its_pointer(self):
        path = self.add_photo()
        outcome = erase_user_data(self.user)
        self.assertFalse(default_storage.exists(path))
        self.assertEqual(outcome["deleted"]["profile_photo"], 1)

    def test_a_photo_that_could_not_be_deleted_is_said_so(self):
        """The account no longer points at the file, so the record must."""
        path = self.add_photo()
        with mock.patch.object(type(default_storage._wrapped), "delete", side_effect=OSError("storage down")):
            outcome = erase_user_data(self.user)
        self.assertEqual(outcome["deleted"]["profile_photo"], 0)
        self.assertIn(path, outcome["retained"]["profile_photo"])
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_the_erasure_note_is_never_sent_or_counted_as_a_reply(self):
        number = "2348088880021"
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=number, status=WhatsAppLink.ACTIVE)
        with mock.patch("whatsapp.providers.send_text") as send:
            erase_user_data(self.user)
        send.assert_not_called()
        note = WaMessageLog.objects.get()
        self.assertEqual((note.msisdn, note.direction, note.text),
                         (number, "out", "[account erased]"))
        self.assertIsNone(_whatsapp_outbound_failing())
        self.assertIsNone(whatsapp_diagnostics()["last_outbound_age_seconds"])
        with providers.measuring() as notes:
            reply_facts.note_welcome_again(number)
        self.assertNotIn("unclear", notes)
