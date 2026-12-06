"""Admin surfaces for the compliance records.

Editable, unlike AuditLog and WebhookEvent: a case has to be worked and a dispute has to
be answered, and until the portal SPA grows screens this is where that happens. What is
read-only is the EVIDENCE — the detection facts, the deadline and who the subject is —
because a case whose evidence can be edited before it is dismissed proves nothing.
"""
from django import forms
from django.contrib import admin

from .models import AmlCase, DataSubjectRequest, Dispute

_CLOSED = (Dispute.UPHELD, Dispute.DECLINED, Dispute.WITHDRAWN)


@admin.register(AmlCase)
class AmlCaseAdmin(admin.ModelAdmin):
    list_display = ("detected", "trigger", "user", "status", "due", "overdue",
                    "nfiu_reference")
    list_filter = ("status", "trigger")
    search_fields = ("user__username", "user__email", "nfiu_reference", "narrative")
    readonly_fields = ("user", "trigger", "evidence", "detected", "due", "dedupe_key",
                       "closed", "closed_by")

    @admin.display(boolean=True, description="Overdue")
    def overdue(self, obj):
        return obj.overdue

    def has_add_permission(self, request):
        # Cases are opened by the scanner or by `open_case`, which stamps the detection
        # time the 30-day deadline is derived from. A hand-made row would carry a
        # deadline of whenever someone happened to create it.
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DataSubjectRequest)
class DataSubjectRequestAdmin(admin.ModelAdmin):
    list_display = ("received", "kind", "subject_label", "status", "due", "completed")
    list_filter = ("kind", "status")
    search_fields = ("subject_label", "note")
    readonly_fields = ("user", "subject_label", "kind", "requested_by", "outcome",
                       "received", "due", "completed", "status")

    def has_add_permission(self, request):
        # Handled by `manage.py data_subject_request`, which does the work and records
        # the outcome. A row created here would claim a request was handled without
        # anything having happened.
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class DisputeForm(forms.ModelForm):
    class Meta:
        model = Dispute
        fields = "__all__"

    def clean(self):
        data = super().clean()
        if ("status" in self.changed_data and data.get("status") in _CLOSED
                and not str(data.get("resolution") or "").strip()):
            self.add_error("resolution", "Say how the case was resolved: the customer is sent this.")
        return data


@admin.register(Dispute)
class DisputeAdmin(admin.ModelAdmin):
    form = DisputeForm
    list_display = ("created", "user", "reference", "reason", "status", "due", "resolved")
    list_filter = ("status", "reason")
    search_fields = ("reference", "user__username", "user__email", "detail")
    readonly_fields = ("user", "reference", "reason", "detail", "created", "due",
                       "resolved", "resolved_by")

    def has_add_permission(self, request):
        return False   # raised by the customer, against their own transaction

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        """Closing a dispute here goes through `resolve_dispute`, like every
        other close: it stamps the time and decider, writes the audit entry and
        tells the customer. Saving the status alone did none of that."""
        from .services import resolve_dispute

        closing = change and "status" in form.changed_data and obj.status in _CLOSED
        if not closing:
            return super().save_model(request, obj, form, change)
        status = obj.status
        obj.status = form.initial.get("status", obj.status)
        super().save_model(request, obj, form, change)   # any other edited fields
        resolve_dispute(obj, status=status, actor=request.user, resolution=obj.resolution)
