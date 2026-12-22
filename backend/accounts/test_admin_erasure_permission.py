"""Being allowed to look at customers is not being allowed to erase one."""
from django.contrib.auth.models import Permission
from django.test import Client, TestCase

from accounts.models import User
from compliance.models import DataSubjectRequest
from compliance.services import record_request
from wallet.tests import make_user


class AdminErasurePermissionTests(TestCase):
    def setUp(self):
        self.subject, _ = make_user("08088880041", "stay@zitch.test")
        self.maker = User.objects.create_superuser(username="maker", password="Op#pass123")

    def operator(self, *codenames):
        user = User.objects.create_user(username="op-" + "-".join(codenames), password="Op#pass123", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(
            content_type__app_label="accounts", codename__in=codenames))
        client = Client()
        client.force_login(user)
        return client

    def run_action(self, client, action):
        response = client.post("/admin/accounts/user/", {"action": action, "_selected_action": [self.subject.pk]})
        self.assertIn(response.status_code, (200, 302))
        self.subject.refresh_from_db()

    def test_view_permission_does_not_erase(self):
        """The second person of the two was anyone who could open the user list."""
        record_request(user=self.subject, kind=DataSubjectRequest.ERASE, actor=self.maker)
        self.run_action(self.operator("view_user"), "dsr_carry_out_erasure")
        self.assertTrue(self.subject.is_active)
        self.assertEqual(self.subject.email, "stay@zitch.test")

    def test_view_permission_does_not_ask_for_one_either(self):
        self.run_action(self.operator("view_user"), "dsr_request_erasure")
        self.assertFalse(DataSubjectRequest.objects.exists())

    def test_change_permission_still_does(self):
        record_request(user=self.subject, kind=DataSubjectRequest.ERASE, actor=self.maker)
        self.run_action(self.operator("view_user", "change_user"), "dsr_carry_out_erasure")
        self.assertFalse(self.subject.is_active)
