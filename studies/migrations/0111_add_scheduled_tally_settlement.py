from django.db import migrations

# Nightly settlement of tallied status (accounting spec P17, §8).
# 1am is earlier than every other nightly job. It must stay earlier than the accounting
# audit_response_charges job when that is added, so the audit never re-syncs a response
# that is about to settle.
# Use a unique time entry so that it can be deleted by the reverse migration
# without affecting other tasks.
ONE_AM_CRONTAB_SCHEDULE = dict(
    minute="0", hour="1", day_of_week="*", day_of_month="*", month_of_year="*"
)
SETTLEMENT_PERIODIC_TASK = dict(
    name="Nightly tally settlement",
    task="studies.tasks.settle_due_responses",
)


def create_scheduled_job(apps, schema_editor):
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    one_am_crontab_schedule, _ = CrontabSchedule.objects.get_or_create(
        **ONE_AM_CRONTAB_SCHEDULE
    )
    PeriodicTask.objects.get_or_create(
        **SETTLEMENT_PERIODIC_TASK, defaults=dict(crontab=one_am_crontab_schedule)
    )


def remove_scheduled_job(apps, schema_editor):
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(**SETTLEMENT_PERIODIC_TASK).delete()
    # Only safe because this crontab entry is used by this task alone; deleting it cascades.
    CrontabSchedule.objects.filter(**ONE_AM_CRONTAB_SCHEDULE).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("studies", "0110_response_tally_settled_at"),
        ("django_celery_beat", "0001_initial"),
    ]
    operations = [migrations.RunPython(create_scheduled_job, remove_scheduled_job)]
