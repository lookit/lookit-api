from django.db import migrations, models

REJECTED = "rejected"
EXTERNAL_STUDY_TYPE_ID = 2


def compute_is_tallied(apps, schema_editor):
    """Compute is_tallied for all existing responses using the tallied_response_count criteria.

    A response is tallied if:
    - is_preview is False
    - eligibility is "Eligible" or blank/empty

    For internal studies, responses must also:
    - completed is True
    - completed_consent_frame is True
    - the most recent consent ruling is not "rejected"

    All responses start as False (the field default). This function marks passing responses True.

    This must agree with Response.compute_is_tallied, so it uses the response's own study_type
    (not the study's, which staff can change in the admin) and counts a response with no
    consent ruling as not rejected. An earlier version of this function did neither: it
    dropped every response without a ruling, because NOT (NULL = 'rejected') is NULL in SQL.
    Databases that already ran that version are corrected by 0112_recompute_is_tallied.
    """
    response_model = apps.get_model("studies", "Response")
    consent_ruling_model = apps.get_model("studies", "ConsentRuling")

    # Filter on eligibility (must be "Eligible" or an empty array for backwards compatibility)
    eligible_filter = models.Q(eligibility=[]) | models.Q(
        eligibility__contains=["Eligible"]
    )

    # Change is_tallied for external study responses to True if: non-preview, eligible
    response_model.objects.filter(
        study_type_id=EXTERNAL_STUDY_TYPE_ID,
        is_preview=False,
    ).filter(eligible_filter).update(is_tallied=True)

    # Change is_tallied internal study responses to True if: non-preview, eligible, completed, has consent, consent not rejected
    newest_ruling_subquery = models.Subquery(
        consent_ruling_model.objects.filter(response=models.OuterRef("pk"))
        .order_by("-created_at")
        .values("action")[:1]
    )
    tallied_internal_ids = list(
        response_model.objects.exclude(study_type_id=EXTERNAL_STUDY_TYPE_ID)
        .filter(is_preview=False, completed=True, completed_consent_frame=True)
        .filter(eligible_filter)
        .annotate(current_ruling=newest_ruling_subquery)
        # Not .exclude(current_ruling=REJECTED): that drops responses with no ruling, since
        # the subquery is NULL for them and NOT (NULL = 'rejected') is not true.
        .filter(
            models.Q(current_ruling__isnull=True) | ~models.Q(current_ruling=REJECTED)
        )
        .values_list("id", flat=True)
    )
    if tallied_internal_ids:
        response_model.objects.filter(id__in=tallied_internal_ids).update(
            is_tallied=True
        )


class Migration(migrations.Migration):
    dependencies = [
        ("studies", "0105_add_max_responses_to_study"),
    ]

    operations = [
        migrations.AddField(
            model_name="response",
            name="is_tallied",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(compute_is_tallied, migrations.RunPython.noop),
        migrations.AddField(
            model_name="response",
            name="is_tallied_researcher_override",
            field=models.BooleanField(blank=True, default=None, null=True),
        ),
    ]
