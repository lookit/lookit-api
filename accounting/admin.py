from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone

from accounting import services
from accounting.models import GrantType, LedgerEntry, Lot


def grant_lot_to_lab(lot, lab, actor):
    """Grant a lot to ``lab`` with the details on an unsaved ``lot`` from an admin form.

    The lot's own lab is ignored, so one form can be granted to several labs.
    """
    created = services.grant(
        lab,
        lot.amount_granted,
        lot.unit,
        lot.grant_type,
        study=lot.study,
        granted_at=lot.granted_at,
        expires_at=lot.expires_at,
        study_scope=lot.study_scope,
        points_per_credit=lot.points_per_credit,
        actor=actor,
        notes=lot.notes,
    )
    if lot.consumption_priority != created.consumption_priority:
        created.consumption_priority = lot.consumption_priority
        created.save(update_fields=["consumption_priority", "modified_at"])
    return created


@admin.register(Lot)
class LotAdmin(admin.ModelAdmin):
    list_display = (
        "uuid",
        "lab",
        "unit",
        "study",
        "grant_type",
        "study_scope",
        "amount_granted",
        "amount_remaining",
        "granted_at",
        "expires_at",
        "expired_at",
    )
    # Only studies and labs that have lots are listed, not every row in the database.
    list_filter = (
        "unit",
        "grant_type",
        "study_scope",
        ("study", admin.RelatedOnlyFieldListFilter),
        ("lab", admin.RelatedOnlyFieldListFilter),
    )
    search_fields = ("uuid", "lab__name", "study__name", "notes")
    raw_id_fields = ("lab", "study")
    date_hierarchy = "granted_at"
    list_select_related = ("lab", "study")

    # Fields staff can set when creating a lot. The balance is never entered by hand:
    # it comes from the GRANT entry that services.grant() writes.
    add_fields = (
        "lab",
        "unit",
        "study",
        "grant_type",
        "study_scope",
        "amount_granted",
        "points_per_credit",
        "granted_at",
        "expires_at",
        "consumption_priority",
        "notes",
    )
    # Once the lot exists only these may change; everything else is fixed by the ledger.
    editable_fields = ("expires_at", "consumption_priority", "notes")

    def get_fields(self, request, obj=None):
        if obj is None:
            return self.add_fields
        return (
            "uuid",
            *self.add_fields,
            "amount_remaining",
            "expired_at",
            "created_by",
            "created_at",
            "modified_at",
        )

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        return [
            f for f in self.get_fields(request, obj) if f not in self.editable_fields
        ]

    def get_changeform_initial_data(self, request):
        return {
            "granted_at": timezone.now(),
            **super().get_changeform_initial_data(request),
        }

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        if db_field.name == "grant_type":
            # Deficit lots are created by allocation, never granted by hand.
            kwargs["choices"] = [
                c for c in db_field.get_choices() if c[0] != GrantType.DEFICIT
            ]
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if change:
            super().save_model(request, obj, form, change)
            return
        created = grant_lot_to_lab(obj, obj.lab, request.user)
        # Hand the saved lot back to the admin so it redirects to the right object.
        obj.__dict__.update(created.__dict__)

    def has_delete_permission(self, request, obj=None):
        # Every lot has ledger rows (PROTECT), and lots are the balance record.
        return False


class GrantLotsToLabsMixin:
    """Adds the "grant to selected labs" action to the Lab admin.

    The form is the Add lot form from LotAdmin, without the lab and study fields: a study
    belongs to one lab, so study allowances cannot be granted in a batch. Each selected
    lab gets its own lot, exactly as if it had been added through the Add lot form, and
    either every lab's grant is saved or none is.
    """

    batch_grant_fields = tuple(
        f for f in LotAdmin.add_fields if f not in ("lab", "study")
    )

    def has_grant_lots_permission(self, request):
        return request.user.has_perm("accounting.add_lot")

    def get_batch_grant_form(self, request):
        form_class = self.admin_site._registry[Lot].get_form(
            request, fields=self.batch_grant_fields
        )
        grant_type = form_class.base_fields["grant_type"]
        grant_type.choices = [
            c for c in grant_type.choices if c[0] != GrantType.STUDY_ALLOWANCE
        ]
        return form_class

    @admin.action(
        description="Grant points or study credits to selected labs",
        permissions=["grant_lots"],
    )
    def grant_lots(self, request, queryset):
        labs = list(queryset.order_by("name"))
        form_class = self.get_batch_grant_form(request)
        # Steps: no step shows the empty form, "review" checks it and shows a summary,
        # "confirm" grants, and "edit" goes back from the summary to the filled form.
        step = request.POST.get("_grant_step")
        step = step.lower() if step else None
        if step is None:
            form = form_class(initial={"granted_at": timezone.now()})
        else:
            form = form_class(request.POST)
        valid = step not in (None, "edit") and form.is_valid()
        if valid and step == "confirm":
            response = self._confirm_grant(request, form, labs)
            if response is not None:
                return response
        confirming = valid and step == "review"

        context = {
            **self.admin_site.each_context(request),
            "title": "Grant points or study credits to labs",
            "opts": self.model._meta,
            "labs": labs,
            "form": form,
            # Rendered with the admin's own fieldset template, like the Add lot form.
            # On the review step every field is read-only, as on a saved lot's page.
            "adminform": admin.helpers.AdminForm(
                form,
                [(None, {"fields": self.batch_grant_fields})],
                prepopulated_fields={},
                readonly_fields=self.batch_grant_fields if confirming else (),
                model_admin=self.admin_site._registry[Lot],
            ),
            "confirming": confirming,
            "media": self.media + form.media,
            "action_name": "grant_lots",
            "action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
        }
        return TemplateResponse(
            request, "admin/accounting/grant_lots_to_labs.html", context
        )

    def _confirm_grant(self, request, form, labs):
        """Grant to every lab and redirect to the new lots, or add the error to the form."""
        try:
            lots = self._grant_to_labs(form.instance, labs, request.user)
        except (ValidationError, ValueError) as error:
            form.add_error(None, error.args[0])
            return None
        self.message_user(
            request,
            f"Granted {len(lots)} lot(s), one to each selected lab.",
            messages.SUCCESS,
        )
        ids = ",".join(str(lot.pk) for lot in lots)
        return HttpResponseRedirect(
            f"{reverse('admin:accounting_lot_changelist')}?id__in={ids}"
        )

    @staticmethod
    def _grant_to_labs(lot, labs, actor):
        """Grant to every lab or none. Raises with the failing lab's name."""
        created = []
        with transaction.atomic():
            for lab in labs:
                try:
                    created.append(grant_lot_to_lab(lot, lab, actor))
                except ValidationError as error:
                    raise ValidationError(
                        f"{lab.name}: {' '.join(error.messages)} No lots were granted."
                    ) from error
                except ValueError as error:
                    raise ValueError(
                        f"{lab.name}: {error} No lots were granted."
                    ) from error
        return created


@admin.register(LedgerEntry)
class LedgerEntryAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "effective_at",
        "lab",
        "unit",
        "entry_type",
        "amount",
        "lot_balance_after",
        "lot",
        "study",
        "response_uuid",
        "group_id",
    )
    # Only labs that have ledger entries are listed, not every lab in the database.
    list_filter = (
        "unit",
        "entry_type",
        "lot__grant_type",
        ("lab", admin.RelatedOnlyFieldListFilter),
    )
    search_fields = (
        "uuid",
        "group_id",
        "lot__uuid",
        "lab__name",
        "study__name",
        "response__uuid",
        "memo",
    )
    date_hierarchy = "effective_at"
    list_select_related = ("lab", "lot", "study", "response")

    @admin.display(description="Response", ordering="response__uuid")
    def response_uuid(self, obj):
        # Response.__str__ reaches through child and user; the UUID is what staff search by.
        return obj.response.uuid if obj.response_id else None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
