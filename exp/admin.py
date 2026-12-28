from django.contrib import admin
from guardian.admin import GuardedModelAdmin

from accounting.admin import GrantLotsToLabsMixin
from studies.models import (
    ConsentRuling,
    Feedback,
    JSPsychPlugin,
    Lab,
    Response,
    Study,
    StudyLog,
    StudyType,
    Video,
)


@admin.register(Study)
class StudyAdmin(GuardedModelAdmin):
    list_display = ("uuid", "name", "state", "public", "creator", "built")
    list_filter = ("state", "lab")
    search_fields = ["name"]
    raw_id_fields = (
        "creator",
        "lab",
        "preview_group",
        "design_group",
        "analysis_group",
        "submission_processor_group",
        "researcher_group",
        "manager_group",
        "admin_group",
    )

    def get_readonly_fields(self, request, obj=None):
        # The study type is fixed once a study exists, as on the researcher-facing edit form
        # (StudyEditForm). Changing it in the admin left existing responses with a different
        # type than their study, which broke tally calculations.
        readonly = super().get_readonly_fields(request, obj)
        if obj is not None:
            readonly = (*readonly, "study_type")
        return readonly


@admin.register(Lab)
class LabAdmin(GrantLotsToLabsMixin, GuardedModelAdmin):
    actions = ["grant_lots", "grant_unlimited_credits", "grant_membership"]
    list_display = ("uuid", "name", "institution", "principal_investigator_name")
    search_fields = ["name", "institution", "principal_investigator_name"]
    raw_id_fields = ("guest_group", "readonly_group", "member_group", "admin_group")
    list_filter = ("approved_to_test",)
    filter_horizontal = ("researchers", "requested_researchers")


@admin.register(Response)
class ResponseAdmin(GuardedModelAdmin):
    list_display = (
        "date_created",
        "uuid",
        "study",
        "child",
        "completed",
        "completed_consent_frame",
        "withdrawn",
        "is_preview",
        "eligibility",
        "is_tallied",
        "is_tallied_researcher_override",
        "effective_tallied_status",
        "tally_settled_at",
    )
    raw_id_fields = ("child", "demographic_snapshot")
    # The tallied status is never edited by hand here: is_tallied is computed by the system,
    # the override belongs to researchers (set on their responses page), and tally_settled_at
    # is stamped only by the settlement job (studies.settlement).
    readonly_fields = (
        "is_tallied",
        "is_tallied_researcher_override",
        "effective_tallied_status",
        "tally_settled_at",
    )
    empty_value_display = "None"
    list_filter = ("study",)
    date_hierarchy = "date_created"
    # IDs are matched exactly ("=") so searches can use the indexes on this large table.
    # Django skips an exact-match field when the search term isn't a valid value for it
    # (e.g. a study name isn't a valid ID or UUID).
    search_fields = ("=id", "=uuid", "=child__uuid", "=study__uuid", "study__name")

    @admin.display(description="Effective is tallied", boolean=True)
    def effective_tallied_status(self, obj):
        """The status used for counts: the researcher override if set, else is_tallied."""
        return obj.effective_is_tallied


@admin.register(Feedback)
class FeedbackAdmin(GuardedModelAdmin):
    list_display = ("uuid", "researcher", "response", "comment")
    search_fields = (
        "uuid",
        "researcher__given_name",
        "researcher__family_name",
        "response__uuid",
        "comment",
    )
    raw_id_fields = ("researcher", "response")


@admin.register(StudyLog)
class StudyLogAdmin(GuardedModelAdmin):
    list_filter = ("study",)
    raw_id_fields = ("study", "user")


@admin.register(StudyType)
class StudyTypeAdmin(GuardedModelAdmin):
    pass


@admin.register(Video)
class VideoAdmin(GuardedModelAdmin):
    list_display = (
        "uuid",
        "created_at",
        "study",
        "response",
        "full_name",
        "is_consent_footage",
    )
    list_filter = ("study",)
    # Use raw_id_fields to avoid a large number of queries to display every possible
    # option for response & study in the update form, which was making it impossible
    # to use on staging/production. (
    raw_id_fields = ("response", "study")
    date_hierarchy = "created_at"
    search_fields = ["uuid", "full_name"]


@admin.register(JSPsychPlugin)
class JSPsychPluginAdmin(GuardedModelAdmin):
    list_display = ("name", "category", "url", "integrity")
    list_filter = ("category",)
    search_fields = ["name", "url"]


@admin.register(ConsentRuling)
class ConsentRulingAdmin(GuardedModelAdmin):
    list_display = ("uuid", "created_at", "action", "arbiter")
    list_filter = ("response__study", "arbiter")
    date_hierarchy = "created_at"
    raw_id_fields = ("arbiter", "response")
