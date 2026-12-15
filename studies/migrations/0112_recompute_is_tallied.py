"""Recompute is_tallied for every unsettled response.

Migration 0106 backfilled is_tallied with two differences from Response.compute_is_tallied:

1. It dropped every internal-study response with no consent ruling, because
   `.exclude(current_ruling="rejected")` on a NULL subquery result is not true in SQL. Those
   responses were stored as not tallied although compute_is_tallied counts them.
2. It decided "external" from the study's type. compute_is_tallied uses the response's own
   study_type, and the two differ where staff later changed a study's type in the admin.

A response keeps its backfilled value until something saves it, so these are still wrong
wherever nothing has touched them since. 0106 itself is fixed for fresh databases; this
migration corrects databases that already ran the old version. It must run before the
nightly settlement job (studies.tasks.settle_due_responses) freezes those values.

The rules below must agree with Response.compute_is_tallied. Settled responses
(tally_settled_at set) are frozen and are not touched.

This only corrects is_tallied. It does not pause studies that now reach max_responses or email
anyone: migrations cannot run the Study state machine. A study that reaches its limit through
this correction is paused by the normal check when its next tallied response arrives. Use
scratch/tally_drift_check.py beforehand to see which studies that applies to.
"""

from django.db import migrations, models

REJECTED = "rejected"
EXTERNAL_STUDY_TYPE_ID = 2


def recompute_is_tallied(apps, schema_editor):
    response_model = apps.get_model("studies", "Response")
    consent_ruling_model = apps.get_model("studies", "ConsentRuling")

    unsettled = response_model.objects.filter(tally_settled_at__isnull=True)

    newest_ruling = models.Subquery(
        consent_ruling_model.objects.filter(response=models.OuterRef("pk"))
        .order_by("-created_at")
        .values("action")[:1]
    )
    eligible = models.Q(eligibility=[]) | models.Q(eligibility__contains=["Eligible"])
    not_rejected = models.Q(current_ruling__isnull=True) | ~models.Q(
        current_ruling=REJECTED
    )
    should_be_tallied = (
        unsettled.filter(is_preview=False)
        .filter(eligible)
        .annotate(current_ruling=newest_ruling)
        .filter(
            models.Q(study_type_id=EXTERNAL_STUDY_TYPE_ID)
            | (models.Q(completed=True, completed_consent_frame=True) & not_rejected)
        )
        .values("pk")
    )

    set_true = unsettled.filter(is_tallied=False, pk__in=should_be_tallied).update(
        is_tallied=True
    )
    set_false = (
        unsettled.filter(is_tallied=True)
        .exclude(pk__in=should_be_tallied)
        .update(is_tallied=False)
    )
    if set_true or set_false:
        print(
            f"\n  Recomputed is_tallied: {set_true} set to True, {set_false} set to False."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("studies", "0111_add_scheduled_tally_settlement"),
    ]

    operations = [
        migrations.RunPython(recompute_is_tallied, migrations.RunPython.noop),
    ]
