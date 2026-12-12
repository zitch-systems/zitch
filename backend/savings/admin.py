from django.contrib import admin

from .models import FixedSave


@admin.register(FixedSave)
class FixedSaveAdmin(admin.ModelAdmin):
    list_display = ("reference", "user", "principal", "interest", "duration_days", "status", "paid_out", "matures_at")
    list_filter = ("status", "paid_out", "created")
    search_fields = ("reference", "user__phone", "user__email")
    # Money and payout state change only through savings.services (lock and
    # pay_out); editing them here could mark a plan paid that was never credited.
    readonly_fields = ("reference", "status", "paid_out", "principal", "interest", "created", "updated")
