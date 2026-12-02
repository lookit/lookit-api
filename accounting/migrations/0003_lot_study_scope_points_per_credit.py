"""Add a lot's study scope and, for study credits, the points each credit mints.

Every credit lot that existed before this migration was a single-study credit, which
gives a study 200 points, so existing credit lots are backfilled with 200 before the
constraint that requires a value is added. The credit deficit lot is left empty: it never
gives a study points.
"""

from django.db import migrations, models

SINGLE_STUDY_POINTS_PER_CREDIT = 200


def backfill_points_per_credit(apps, schema_editor):
    lot_model = apps.get_model("accounting", "Lot")
    lot_model.objects.filter(
        unit="STUDY_CREDIT", points_per_credit__isnull=True
    ).exclude(grant_type="DEFICIT").update(
        points_per_credit=SINGLE_STUDY_POINTS_PER_CREDIT
    )


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0002_ledger_database_guards"),
    ]

    operations = [
        migrations.AddField(
            model_name="lot",
            name="points_per_credit",
            field=models.PositiveIntegerField(
                blank=True,
                help_text="Study credits only, and required for them: the points each credit in this lot gives a study when it is approved (for example 200 for a single study, 100 for a single external study). Cannot be changed after creation.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="lot",
            name="study_scope",
            field=models.CharField(
                choices=[
                    ("ANY", "Any study"),
                    ("INTERNAL_ONLY", "Internal studies only"),
                    ("EXTERNAL_ONLY", "External studies only"),
                ],
                default="ANY",
                help_text="Which types of study this lot may be spent on. Cannot be changed after creation.",
                max_length=16,
            ),
        ),
        migrations.RunPython(backfill_points_per_credit, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="lot",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("study_scope__in", ["ANY", "INTERNAL_ONLY", "EXTERNAL_ONLY"])
                ),
                name="accounting_lot_study_scope_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="lot",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("points_per_credit__isnull", False),
                        ("unit", "STUDY_CREDIT"),
                        models.Q(("grant_type", "DEFICIT"), _negated=True),
                    ),
                    models.Q(
                        ("grant_type", "DEFICIT"),
                        ("points_per_credit__isnull", True),
                        ("unit", "STUDY_CREDIT"),
                    ),
                    models.Q(("points_per_credit__isnull", True), ("unit", "POINT")),
                    _connector="OR",
                ),
                name="accounting_lot_points_per_credit_for_credits",
            ),
        ),
    ]
