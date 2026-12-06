from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction

from .models import (
    FundingIntent,
    ReversalEvidence,
    ReversalEvidenceObservation,
    ReversalEvidenceResolution,
    Transaction,
    TransactionAlertDelivery,
    Wallet,
)
from .services import attach_existing_bank_account, is_demo_account


class _ReadOnlyMoneyAdmin(admin.ModelAdmin):
    """Keep forensic access; financial writes belong to checked services."""

    def get_readonly_fields(self, request, obj=None):
        # Include future financial fields automatically. Hiding a save button
        # alone does not protect against a hand-crafted change-form POST.
        return tuple(dict.fromkeys([
            *super().get_readonly_fields(request, obj),
            *(field.name for field in self.model._meta.fields),
            *(field.name for field in self.model._meta.many_to_many),
        ]))

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        raise PermissionDenied("Financial records cannot be edited in Django admin.")

    def delete_model(self, request, obj):
        raise PermissionDenied("Financial records cannot be deleted in Django admin.")

    def delete_queryset(self, request, queryset):
        raise PermissionDenied("Financial records cannot be deleted in Django admin.")


@admin.register(Wallet)
class WalletAdmin(_ReadOnlyMoneyAdmin):
    list_display = ("user", "balance", "account_number", "bank_name", "updated")
    search_fields = ("user__phone", "user__email", "account_number")
    actions = ["clear_demo_account", "reconnect_bank_account"]

    def has_recover_permission(self, request):
        # Recovery is a separate named capability from generic form editing.
        # Reuse the existing explicit wallet-change grant without a migration.
        return bool(request.user.is_active and request.user.is_staff
                    and request.user.has_perm("wallet.change_wallet"))

    @admin.action(permissions=["recover"], description="Reconnect the bank account the rail already holds")
    def reconnect_bank_account(self, request, queryset):
        """Attach the NUBAN the bank holds for a wallet that has none.

        The in-app path does this automatically when creation is refused, but it
        needs the customer to get through the setup screen. This is the same
        recovery for an operator: after clearing a test-mode account, or when a
        provisioning callback was never received, the wallet has no account number
        and every payout is refused for having no source to debit.

        Skips a wallet that already has one — replacing a live NUBAN would strand
        deposits already sent to it.
        """
        for wallet in queryset:
            attached, detail = attach_existing_bank_account(wallet.user)
            level = messages.SUCCESS if attached and attached.account_number else messages.WARNING
            self.message_user(request, f"{wallet.user}: {detail}", level)

    @admin.action(permissions=["recover"], description="Clear a test-mode funding account so a real one can be issued")
    def clear_demo_account(self, request, queryset):
        """Blank a NUBAN the MOCK rail invented, so the user can be re-provisioned.

        provision_wema_account refuses to replace an existing NUBAN — rightly, since
        overwriting a real one strands money already sent to it. But that also traps
        a wallet stamped with a test-mode number: it can never receive a live NUBAN,
        and every payout it attempts is rejected by the rail. Clearing is safe for
        exactly these, and only these: the number never existed at the bank, so no
        deposit can be in flight to it.

        The balance is untouched — it is our ledger, not the bank's.
        """
        cleared = skipped = 0
        with transaction.atomic():
            # Re-read under the wallet lock: a cached demo row must not erase a
            # real account attached by a callback after the operator selected it.
            for wallet in queryset.select_for_update():
                if not is_demo_account(wallet):
                    skipped += 1
                    continue
                wallet.account_number = ""
                wallet.account_name = ""
                wallet.bank_name = ""
                wallet.account_reference = ""
                wallet.bank_accounts = []
                wallet.save(update_fields=["account_number", "account_name", "bank_name",
                                           "account_reference", "bank_accounts", "updated"])
                cleared += 1
        if cleared:
            self.message_user(
                request,
                f"Cleared {cleared} test-mode funding account(s). Those users can now be "
                f"issued a real NUBAN by redoing account setup; balances are unchanged.",
                messages.SUCCESS)
        if skipped:
            self.message_user(
                request,
                f"Left {skipped} wallet(s) alone — their account number was issued by the "
                f"real bank, and clearing it would strand deposits sent to it.",
                messages.WARNING)


@admin.register(Transaction)
class TransactionAdmin(_ReadOnlyMoneyAdmin):
    list_display = ("reference", "user", "service", "direction", "amount",
                    "transaction_status", "failure_reason", "created")
    list_filter = ("direction", "transaction_status", "created")
    search_fields = ("reference", "user__phone", "user__email", "service")
    # A transaction is an append-only banking ledger row. PostgreSQL enforces
    # this below Django, so exposing ordinary admin edit/delete controls only
    # produces integrity errors (and, previously, a 500 response).
    readonly_fields = (
        "user", "service", "amount", "currency", "direction",
        "reference", "idempotency_key", "created", "transaction_status", "meta",
    )

    def has_delete_permission(self, request, obj=None):
        """Ledger rows are reversed with a compensating entry, never deleted."""
        return False

    @admin.display(description="Why it failed")
    def failure_reason(self, obj):
        """The provider's own reason for a failed debit, from meta["failure"].

        On the list page because that is where someone looks when transfers start
        failing, and on a deploy without shell or log access it is otherwise
        unreachable — every failed row looks alike.
        """
        return (obj.meta or {}).get("failure") or "—"


@admin.register(TransactionAlertDelivery)
class TransactionAlertDeliveryAdmin(_ReadOnlyMoneyAdmin):
    """Delivery evidence and stuck work, without message/contact payloads."""

    list_display = ("id", "ledger_reference", "channel", "reversal", "state", "attempts",
                    "error_code", "next_attempt_at", "updated")
    list_filter = ("state", "channel", "reversal")
    search_fields = ("transaction__reference",)
    readonly_fields = [field.name for field in TransactionAlertDelivery._meta.fields]

    @admin.display(description="Reference")
    def ledger_reference(self, obj):
        if obj.transaction_id is None:
            # A customer notice (wallet.notices), not a ledger movement.
            return f"notice {obj.notice_id}: {obj.notice.kind}" if obj.notice_id else "-"
        return obj.transaction.reference


@admin.register(ReversalEvidence)
class ReversalEvidenceAdmin(_ReadOnlyMoneyAdmin):
    list_display = (
        "id", "state", "initial_reason", "reason", "provider_reference", "amount", "user",
        "payout", "version", "first_seen", "last_seen",
    )
    list_filter = ("state", "initial_reason", "reason", "provider", "first_seen")
    search_fields = (
        "provider_reference", "ledger_reference", "payout__reference",
        "associated_payouts__reference",
        "user__phone", "user__email",
    )
    readonly_fields = [field.name for field in ReversalEvidence._meta.fields] + [
        "associated_payouts",
    ]


@admin.register(ReversalEvidenceObservation)
class ReversalEvidenceObservationAdmin(_ReadOnlyMoneyAdmin):
    list_display = ("evidence", "amount", "sightings", "first_seen", "last_seen")
    search_fields = ("evidence__provider_reference", "evidence__payout__reference")
    readonly_fields = [field.name for field in ReversalEvidenceObservation._meta.fields]


@admin.register(ReversalEvidenceResolution)
class ReversalEvidenceResolutionAdmin(_ReadOnlyMoneyAdmin):
    list_display = (
        "evidence", "payout", "disposition", "confirmed_amount", "actor", "approval_id",
        "movement_amount", "movement_direction", "created",
    )
    list_filter = ("disposition", "movement_direction", "created")
    search_fields = (
        "evidence__provider_reference", "payout__reference", "evidence__payout__reference",
        "reason", "approval_id",
    )
    readonly_fields = [field.name for field in ReversalEvidenceResolution._meta.fields]


@admin.register(FundingIntent)
class FundingIntentAdmin(_ReadOnlyMoneyAdmin):
    list_display = ("reference", "user", "amount", "status", "credited", "created")
    list_filter = ("status", "credited", "created")
    search_fields = ("reference", "user__phone", "user__email")
    readonly_fields = ("reference", "created", "updated")
