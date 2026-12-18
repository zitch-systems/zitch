"""Regression tests for the fifth audit round that have no better home."""
from django.contrib import admin
from django.test import RequestFactory, SimpleTestCase

from cards.models import VirtualCard
from loans.models import Loan
from savings.models import FixedSave


class ProductAdminIsReadOnlyForMoneyTests(SimpleTestCase):
    """Django admin could edit money and state on loans, savings plans and cards
    with no ledger row and no audit record: a repaid amount, a maturity date
    (moved to today, the plan was paid early with full interest), a card balance
    or a card status that never reached the issuer."""

    MONEY = {
        Loan: ("user", "principal", "interest", "tenure_days", "amount_repaid",
               "status", "due_date"),
        FixedSave: ("user", "principal", "interest", "rate", "duration_days",
                    "status", "paid_out", "matures_at"),
        VirtualCard: ("user", "card_token", "last4", "expiry", "balance", "status"),
    }

    def test_money_and_state_fields_cannot_be_edited(self):
        for model, fields in self.MONEY.items():
            readonly = set(admin.site._registry[model].readonly_fields)
            for field in fields:
                self.assertIn(field, readonly, f"{model.__name__}.{field}")

    def test_rows_cannot_be_added_or_deleted_by_hand(self):
        request = RequestFactory().get("/admin/")
        for model in self.MONEY:
            model_admin = admin.site._registry[model]
            self.assertFalse(model_admin.has_add_permission(request), model.__name__)
            self.assertFalse(model_admin.has_delete_permission(request), model.__name__)
