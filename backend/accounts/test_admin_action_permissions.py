"""An action in Django admin that names no permission is offered to anyone who can
open the list, "Can view" included. One such action syncs the bank codes that every
transfer is addressed with."""
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase

from transfers.admin import BankAdmin
from transfers.models import Bank
from wallet.tests import make_user

#: These two look up the operator's role for each request they decide.
CHECKS_THE_ROLE_ITSELF = {"approve_selected", "reject_selected"}


class AdminActionPermissionTests(TestCase):
    def test_every_action_names_the_permission_it_needs(self):
        for model, model_admin in admin.site._registry.items():
            for function, name, _ in model_admin._get_base_actions():
                if name not in CHECKS_THE_ROLE_ITSELF:
                    self.assertTrue(getattr(function, "allowed_permissions", None),
                                    f"{model.__name__}: {name} names no permission")

    def test_viewing_banks_does_not_offer_the_code_sync(self):
        operator, _ = make_user("08030000011", "viewer@zitch.test")
        operator.is_staff = True
        operator.save(update_fields=["is_staff"])
        operator.user_permissions.add(Permission.objects.get(codename="view_bank"))
        request = RequestFactory().get("/admin/transfers/bank/")
        request.user = type(operator).objects.get(pk=operator.pk)
        bank_admin = BankAdmin(Bank, admin.site)
        self.assertNotIn("sync_bank_codes", bank_admin.get_actions(request))
        operator.user_permissions.add(Permission.objects.get(codename="change_bank"))
        request.user = type(operator).objects.get(pk=operator.pk)
        self.assertIn("sync_bank_codes", bank_admin.get_actions(request))
