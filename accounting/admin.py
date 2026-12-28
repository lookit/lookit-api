from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.contrib.admin.widgets import AdminDateWidget
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone

from accounting import services
from accounting.models import (
    AssignmentStatus,
    GrantType,
    LedgerEntry,
    Lot,
    StudyCreditAssignment,
    StudyScope,
)
from studies.models import Study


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


class CorrectLotForm(forms.Form):
    """The *Correct this lot* form: the arguments to services.correct_lot (P20)."""

    amount = forms.IntegerField(
        help_text="Negative to remove points or credits from this lot, for example a "
        "grant to the wrong lab. Positive to restore what an earlier correction removed, "
        "up to the amount granted.",
    )
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3, "cols": 60}),
        help_text="Saved on the ledger entry, which cannot be changed later. Say what was "
        "wrong and who asked for the correction.",
    )
    study = forms.ModelChoiceField(
        queryset=Study.objects.none(),
        required=False,
        help_text="Optional: the study this correction concerns, if any.",
    )

    def __init__(self, *args, lot, **kwargs):
        super().__init__(*args, **kwargs)
        amount = self.fields["amount"]
        # Points beyond amount_granted are a new lot, of the paid type for a paid grant (P20).
        amount.help_text += (
            f" To give the lab more than that, {services.how_to_add_more(lot)}."
        )
        study = self.fields["study"]
        if lot.study_id is not None:
            # A study-scoped lot's corrections always name its own study.
            study.queryset = Study.objects.filter(pk=lot.study_id)
            study.initial = lot.study_id
            study.disabled = True
            study.help_text = (
                "This lot belongs to one study, so its corrections name it."
            )
        else:
            study.queryset = Study.objects.filter(lab_id=lot.lab_id).order_by("name")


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
        "is_unlimited",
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
            # Read-only, like every field not in editable_fields: only
            # grant_unlimited_credits makes an unlimited lot (P26).
            "is_unlimited",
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

    def get_urls(self):
        # Ahead of the default URLs, whose change page matches any "<object_id>/...".
        return [
            path(
                "<path:object_id>/correct/",
                # admin_view admits only active staff signed in with 2FA (P11).
                self.admin_site.admin_view(self.correct_lot_view),
                name="accounting_lot_correct",
            ),
            *super().get_urls(),
        ]

    @staticmethod
    def can_be_corrected(lot):
        """Whether services.correct_lot accepts this lot at all (it checks the rest)."""
        if (
            lot.grant_type == GrantType.DEFICIT
            or lot.is_unlimited
            or lot.expired_at is not None
        ):
            return False
        return lot.expires_at is None or lot.expires_at > timezone.now()

    def change_view(self, request, object_id, form_url="", extra_context=None):
        lot = self.get_object(request, unquote(object_id))
        extra_context = extra_context or {}
        if (
            lot is not None
            and self.has_change_permission(request, lot)
            and self.can_be_corrected(lot)
        ):
            extra_context["correct_lot_url"] = reverse(
                "admin:accounting_lot_correct", args=[lot.pk]
            )
        return super().change_view(request, object_id, form_url, extra_context)

    def correct_lot_view(self, request, object_id):
        """Write one ADJUSTMENT entry against this lot, by its staff member (P20)."""
        lot = self.get_object(request, unquote(object_id))
        if lot is None:
            return self._get_obj_does_not_exist_redirect(request, self.opts, object_id)
        if not self.has_change_permission(request, lot):
            raise PermissionDenied
        form = CorrectLotForm(request.POST or None, lot=lot)
        if request.method == "POST" and form.is_valid():
            try:
                services.correct_lot(
                    lot,
                    form.cleaned_data["amount"],
                    reason=form.cleaned_data["reason"],
                    actor=request.user,
                    study=form.cleaned_data["study"],
                )
            except (ValidationError, ValueError) as error:
                form.add_error(None, error.args[0])
            else:
                self.message_user(
                    request,
                    f"Corrected the lot: it now holds {lot.amount_remaining} of the "
                    f"{lot.amount_granted} granted.",
                    messages.SUCCESS,
                )
                return HttpResponseRedirect(
                    reverse("admin:accounting_lot_change", args=[lot.pk])
                )

        fields = tuple(form.fields)
        # What correct_lot starts from, which is not the cache if the two have drifted.
        ledger_sum = services.lot_ledger_sum(lot)
        context = {
            **self.admin_site.each_context(request),
            "title": "Correct this lot",
            "opts": self.opts,
            "original": lot,
            "ledger_sum": ledger_sum,
            "out_of_range": not 0 <= ledger_sum <= lot.amount_granted,
            "can_be_corrected": self.can_be_corrected(lot),
            "how_to_add_more": services.how_to_add_more(lot, same_terms=False),
            "unlimited_refusal": services.UNLIMITED_CORRECTION_REFUSAL,
            "unlimited_help": services.UNLIMITED_CORRECTION_HELP,
            "form": form,
            "adminform": admin.helpers.AdminForm(
                form,
                [(None, {"fields": fields})],
                prepopulated_fields={},
                model_admin=self,
            ),
            "media": self.media + form.media,
        }
        return TemplateResponse(
            request, "admin/accounting/lot/correct_lot.html", context
        )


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

    # --- unlimited study credits and memberships (P26, "Granting") ---

    @admin.action(
        description="Grant unlimited study credits to selected labs",
        permissions=["grant_lots"],
    )
    def grant_unlimited_credits(self, request, queryset):
        return self._unlimited_grant_step(
            request,
            queryset,
            form_class=GrantUnlimitedCreditsForm,
            action_name="grant_unlimited_credits",
            title="Grant unlimited study credits to labs",
            review=self._review_unlimited,
            grant=self._grant_unlimited,
        )

    @admin.action(
        description="Grant a membership to selected labs",
        permissions=["grant_lots"],
    )
    def grant_membership(self, request, queryset):
        return self._unlimited_grant_step(
            request,
            queryset,
            form_class=GrantMembershipForm,
            action_name="grant_membership",
            title="Grant a membership to labs",
            review=self._review_membership,
            grant=self._grant_membership,
        )

    def _unlimited_grant_step(
        self, request, queryset, *, form_class, action_name, title, review, grant
    ):
        """The batch grant's steps for a form that is not the Add lot form.

        ``review(form, labs)`` returns (lab rows, warnings, refusals) for the review step:
        any refusal sends the form back with the refused labs named. ``grant(form, labs,
        actor)`` grants to every lab or raises, granting nothing.
        """
        labs = list(queryset.order_by("name"))
        step = request.POST.get("_grant_step")
        step = step.lower() if step else None
        form = form_class(request.POST) if step is not None else form_class()
        valid = step not in (None, "edit") and form.is_valid()
        lab_rows, warnings = None, []
        if valid:
            lab_rows, warnings, refusals = review(form, labs)
            if refusals:
                form.add_error(
                    None,
                    "Untick these labs and review again: " + " ".join(refusals),
                )
                valid = False
        if valid and step == "confirm":
            try:
                lots = grant(form, labs, request.user)
            except (ValidationError, ValueError) as error:
                form.add_error(None, error.args[0])
                valid = False
            else:
                self.message_user(
                    request,
                    f"Granted {len(lots)} lot(s) to {len(labs)} lab(s).",
                    messages.SUCCESS,
                )
                ids = ",".join(str(lot.pk) for lot in lots)
                return HttpResponseRedirect(
                    f"{reverse('admin:accounting_lot_changelist')}?id__in={ids}"
                )
        confirming = valid and step in ("review", "confirm")

        context = {
            **self.admin_site.each_context(request),
            "title": title,
            "opts": self.model._meta,
            "labs": labs,
            "lab_rows": lab_rows if confirming else None,
            "review_warnings": warnings if confirming else [],
            "form": form,
            "adminform": admin.helpers.AdminForm(
                form,
                [(None, {"fields": tuple(form.fields)})],
                prepopulated_fields={},
            ),
            # The review step shows the form's values as text, not as inputs.
            "summary": form.summary() if confirming else None,
            "confirm_question": (
                f"Grant this to each of the {len(labs)} lab(s) below? Ledger entries "
                "and lots cannot be deleted, so a mistake is fixed by moving a lot's "
                "expiry date earlier."
            ),
            "confirming": confirming,
            "media": self.media + form.media,
            "action_name": action_name,
            "action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
        }
        return TemplateResponse(
            request, "admin/accounting/grant_lots_to_labs.html", context
        )

    @staticmethod
    def _review_unlimited(form, labs):
        kwargs = form.grant_kwargs()
        lines = [
            services.describe_unlimited_period(
                kwargs["granted_at"], kwargs["expires_at"], kwargs["study_scope"]
            )
        ]
        rows, warnings = [], []
        for lab in labs:
            overlap = services.overlapping_unlimited_lots(
                lab, kwargs["granted_at"], kwargs["expires_at"]
            ).first()
            warning = None
            if overlap is not None:
                warning = (
                    f"Already holds unlimited study credits overlapping this period: "
                    f"{services.describe_unlimited_lot(overlap)}."
                )
                warnings.append(
                    f"{lab.name} already holds unlimited study credits "
                    f"({services.describe_unlimited_lot(overlap)}) that overlap this "
                    "period. That is usually a double grant, though it can be "
                    "deliberate, such as an external-only lot followed by one for any "
                    "study. Confirming grants it anyway."
                )
            rows.append({"name": lab.name, "warning": warning, "lines": lines})
        return rows, warnings, []

    @staticmethod
    def _grant_unlimited(form, labs, actor):
        kwargs = form.grant_kwargs()
        created = []
        with transaction.atomic():
            for lab in labs:
                try:
                    created.append(
                        services.grant_unlimited_credits(lab, actor=actor, **kwargs)
                    )
                except ValidationError as error:
                    raise ValidationError(
                        f"{lab.name}: {' '.join(error.messages)} No lots were granted."
                    ) from error
                except ValueError as error:
                    raise ValueError(
                        f"{lab.name}: {error} No lots were granted."
                    ) from error
        return created

    @staticmethod
    def _review_membership(form, labs):
        kwargs = form.membership_kwargs()
        plan = services.interim_membership_plan(
            starts_on=kwargs["starts_on"],
            months=kwargs["months"],
            points_per_month=kwargs["points_per_month"],
            validity_days=kwargs["validity_days"],
            notes=kwargs["notes"],
        )
        lines = services.describe_interim_membership_plan(
            plan, kwargs["study_scope"], credits_only=kwargs["credits_only"]
        )
        rows, refusals = [], []
        for lab in labs:
            refusal = services.interim_membership_refusal(
                lab, plan, credits_only=kwargs["credits_only"]
            )
            if refusal is not None:
                refusals.append(refusal)
            rows.append({"name": lab.name, "warning": refusal, "lines": lines})
        return rows, [], refusals

    @staticmethod
    def _grant_membership(form, labs, actor):
        kwargs = form.membership_kwargs()
        created = []
        with transaction.atomic():
            for lab in labs:
                try:
                    created.extend(
                        services.grant_interim_membership(lab, actor=actor, **kwargs)
                    )
                except ValidationError as error:
                    raise ValidationError(
                        f"{lab.name}: {' '.join(error.messages)} No lots were granted."
                    ) from error
                except ValueError as error:
                    raise ValueError(
                        f"{lab.name}: {error} No lots were granted."
                    ) from error
        return created


def _date_help(text):
    return f"{text} ({settings.ACCOUNTING_TIMEZONE} time)."


class _SummaryMixin:
    def summary(self):
        """The cleaned values as (label, text) pairs, for the review step."""
        rows = []
        for name, field in self.fields.items():
            value = self.cleaned_data.get(name)
            if isinstance(field, forms.ChoiceField):
                value = dict(field.choices).get(value, value)
            elif isinstance(field, forms.DateField) and value is not None:
                value = services.format_day(value)
            elif isinstance(field, forms.BooleanField):
                value = "Yes" if value else "No"
            rows.append((field.label or name.replace("_", " ").capitalize(), value))
        return rows


class GrantUnlimitedCreditsForm(_SummaryMixin, forms.Form):
    """The *Grant unlimited study credits* form: grant_unlimited_credits's arguments."""

    grant_type = forms.ChoiceField(
        choices=[(t.value, t.label) for t in services.UNLIMITED_GRANT_TYPES],
        initial=GrantType.MEMBERSHIP,
        help_text="A membership, with its monthly points, is granted with the "
        "membership action instead.",
    )
    study_scope = forms.ChoiceField(choices=StudyScope.choices, initial=StudyScope.ANY)
    start_date = forms.DateField(
        widget=AdminDateWidget,
        help_text=_date_help("Granted at midnight at the start of this day"),
    )
    last_day = forms.DateField(
        widget=AdminDateWidget,
        help_text=_date_help(
            "The last day it admits studies: it expires at midnight at the end of it"
        ),
    )
    notes = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 3, "cols": 60})
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["start_date"].initial = services.accounting_today()

    def clean(self):
        cleaned = super().clean()
        start, last = cleaned.get("start_date"), cleaned.get("last_day")
        if start and last:
            if last < start:
                self.add_error(
                    "last_day", "The last day cannot be before the start date."
                )
            elif services.accounting_midnight(last + timedelta(days=1)) <= (
                timezone.now()
            ):
                self.add_error("last_day", "The last day has already passed.")
        return cleaned

    def grant_kwargs(self):
        data = self.cleaned_data
        return {
            "grant_type": data["grant_type"],
            "study_scope": data["study_scope"],
            "granted_at": services.accounting_midnight(data["start_date"]),
            "expires_at": services.accounting_midnight(
                data["last_day"] + timedelta(days=1)
            ),
            "notes": data["notes"],
        }


class GrantMembershipForm(_SummaryMixin, forms.Form):
    """The *Grant a membership* form: grant_interim_membership's arguments (P26).

    A membership given before Stage 3, paid or fee-waived: the lots are the same, so the
    notes are the only record of which it is until Stage 3 links them to its terms.
    """

    start_date = forms.DateField(
        widget=AdminDateWidget,
        help_text=_date_help(
            "The first month starts at midnight at the start of this day"
        ),
    )
    months = forms.IntegerField(min_value=1, initial=12)
    points_per_month = forms.IntegerField(min_value=1, initial=100)
    validity_days = forms.IntegerField(
        min_value=0,
        initial=183,
        help_text="How many days each month's points last after the month ends.",
    )
    study_scope = forms.ChoiceField(choices=StudyScope.choices, initial=StudyScope.ANY)
    credits_only = forms.BooleanField(
        required=False,
        help_text="Grant only the unlimited study credits, for a lab that already has "
        "its membership points for the period.",
    )
    notes = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3, "cols": 60}),
        help_text="Say whether the fee is waived or paid, and give the invoice or "
        "agreement: until memberships are built, the notes are the only record of it. "
        'Each point lot\'s notes add its month, such as "month 1 of 12".',
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["start_date"].initial = services.accounting_today()

    def clean(self):
        cleaned = super().clean()
        start, months = cleaned.get("start_date"), cleaned.get("months")
        if start and months:
            plan = services.interim_membership_plan(starts_on=start, months=months)
            if plan["unlimited"]["expires_at"] <= timezone.now():
                self.add_error("start_date", "This membership would already be over.")
        return cleaned

    def membership_kwargs(self):
        data = self.cleaned_data
        return {
            "starts_on": data["start_date"],
            "months": data["months"],
            "points_per_month": data["points_per_month"],
            "validity_days": data["validity_days"],
            "study_scope": data["study_scope"],
            "credits_only": data["credits_only"],
            "notes": data["notes"],
        }


class ReleaseReservationForm(forms.Form):
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3, "cols": 60}),
        help_text="Saved as the memo of the RELEASE ledger entry, which cannot be "
        "changed later. Say why the credit is stuck and who asked for it back.",
    )


@admin.register(StudyCreditAssignment)
class StudyCreditAssignmentAdmin(admin.ModelAdmin):
    """Read-only, except *Release this reservation* on a RESERVED one (P14)."""

    list_display = (
        "uuid",
        "study",
        "lab",
        "status",
        "lot",
        "points_per_credit",
        "reserved_at",
        "spent_at",
        "released_at",
    )
    list_filter = (
        "status",
        "lot__is_unlimited",
        ("lab", admin.RelatedOnlyFieldListFilter),
    )
    search_fields = ("uuid", "study__name", "study__uuid", "lab__name", "lot__uuid")
    date_hierarchy = "reserved_at"
    list_select_related = ("study", "lab", "lot")

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        # The change page is for viewing; releasing has its own page.
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_release_permission(self, request):
        return request.user.has_perm("accounting.change_studycreditassignment")

    def get_urls(self):
        return [
            path(
                "<path:object_id>/release/",
                self.admin_site.admin_view(self.release_view),
                name="accounting_studycreditassignment_release",
            ),
            *super().get_urls(),
        ]

    def change_view(self, request, object_id, form_url="", extra_context=None):
        assignment = self.get_object(request, unquote(object_id))
        extra_context = extra_context or {}
        if (
            assignment is not None
            and assignment.status == AssignmentStatus.RESERVED
            and self.has_release_permission(request)
        ):
            extra_context["release_url"] = reverse(
                "admin:accounting_studycreditassignment_release",
                args=[assignment.pk],
            )
        return super().change_view(request, object_id, form_url, extra_context)

    def release_view(self, request, object_id):
        """Give a stuck reservation's credit back, by its staff member, with a reason."""
        assignment = self.get_object(request, unquote(object_id))
        if assignment is None:
            return self._get_obj_does_not_exist_redirect(request, self.opts, object_id)
        if not self.has_release_permission(request):
            raise PermissionDenied
        change_url = reverse(
            "admin:accounting_studycreditassignment_change", args=[assignment.pk]
        )
        form = ReleaseReservationForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            try:
                services.release_stuck_reservation(
                    assignment, reason=form.cleaned_data["reason"], actor=request.user
                )
            except ValueError as error:
                form.add_error(None, error.args[0])
            else:
                self.message_user(
                    request,
                    f"Released the study credit reserved for {assignment.study.name}.",
                    messages.SUCCESS,
                )
                return HttpResponseRedirect(change_url)
        context = {
            **self.admin_site.each_context(request),
            "title": "Release this reservation",
            "opts": self.opts,
            "original": assignment,
            "is_reserved": assignment.status == AssignmentStatus.RESERVED,
            "form": form,
            "adminform": admin.helpers.AdminForm(
                form,
                [(None, {"fields": tuple(form.fields)})],
                prepopulated_fields={},
                model_admin=self,
            ),
            "media": self.media + form.media,
        }
        return TemplateResponse(
            request,
            "admin/accounting/studycreditassignment/release.html",
            context,
        )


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
