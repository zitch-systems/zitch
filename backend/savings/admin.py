from django.contrib import admin

from .models import FixedSave


@admin.register(FixedSave)
class FixedSaveAdmin(admin.ModelAdmin):
    list_display = ("reference", "user", "principal", "interest", "duration_days", "status", "paid_out", "matures_at")
    list_filter = ("status", "paid_out", "created")
    search_fields = ("reference", "user__phone", "user__email")
    # Money and payout state change only through savings.services (lock and
    # pay_out); editing them here could mark a plan paid that was never credited.
    # The maturity date and rate are money too: moved to today, a plan was paid
    # out early with its full interest by the next sweep.
    readonly_fields = ("reference", "user", "status", "paid_out", "principal", "interest",
                       "rate", "duration_days", "matures_at", "created", "updated")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
