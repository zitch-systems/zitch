from django.contrib import admin

from .models import CardIssuance, VirtualCard


@admin.register(VirtualCard)
class VirtualCardAdmin(admin.ModelAdmin):
    list_display = ("user", "brand", "last4", "expiry", "balance", "status", "created")
    list_filter = ("status", "brand", "created")
    search_fields = ("user__phone", "user__email", "last4")
    # A balance set here matched nothing at the issuer, and a status set here
    # never reached it: a card marked frozen stayed live. Both change only
    # through cards.services and the staff freeze action, which call the issuer
    # first and write an audit record.
    readonly_fields = ("card_token", "user", "brand", "last4", "expiry", "holder",
                       "balance", "status", "created")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CardIssuance)
class CardIssuanceAdmin(admin.ModelAdmin):
    """Read-only evidence queue for ambiguous/non-terminal issuer calls."""

    list_display = ("reference", "user", "provider", "state",
                    "provider_reference", "created", "updated")
    list_filter = ("state", "provider", "created")
    search_fields = ("reference", "provider_reference", "user__phone", "user__email")
    readonly_fields = (
        "user", "idempotency_key_hash", "reference", "provider", "state",
        "provider_reference", "provider_status", "message", "card", "created", "updated",
    )
    date_hierarchy = "created"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
