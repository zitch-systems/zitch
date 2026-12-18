from django.contrib import admin

from .models import Loan


@admin.register(Loan)
class LoanAdmin(admin.ModelAdmin):
    list_display = ("reference", "user", "principal", "interest", "tenure_days", "amount_repaid", "status", "due_date")
    list_filter = ("status", "created")
    search_fields = ("reference", "user__phone", "user__email")
    # Money, state and ownership change only through loans.services, which locks
    # the loan and the wallet and writes the ledger. Edited here, a balance or a
    # status changed with no ledger row and no audit record.
    readonly_fields = ("reference", "user", "principal", "interest", "tenure_days",
                       "amount_repaid", "status", "due_date", "created", "updated")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
