from django.db import migrations

# Nightly settlement of tallied status (accounting spec P17, §8).
# Runs at 1am Eastern. When the accounting audit_response_charges job is added, it must be
# scheduled after this job each night, so the audit never re-syncs a response that is about
# to settle. The other nightly jobs don't depend on this one, so their times don't matter here.
# The time zone must be set explicitly: a crontab's time zone defaults to CELERY_TIMEZONE, which
# isn't set, so it would otherwise be UTC (1am UTC is 8 or 9pm Eastern). It must match
# settings.TIME_ZONE and studies.settlement.SETTLEMENT_RUN_HOUR, which are used to tell
# researchers when a response will settle.
# Use a unique time entry so that it can be deleted by the reverse migration
# without affecting other tasks.
ONE_AM_CRONTAB_SCHEDULE = {
    "minute": "0",
    "hour": "1",
    "day_of_week": "*",
    "day_of_month": "*",
    "month_of_year": "*",
    "timezone": "America/New_York",
}
SETTLEMENT_PERIODIC_TASK = {
    "name": "Nightly tally settlement",
    "task": "studies.tasks.settle_due_responses",
}


def create_scheduled_job(apps, schema_editor):
    crontab_schedule_model = apps.get_model("django_celery_beat", "CrontabSchedule")
    periodic_task_model = apps.get_model("django_celery_beat", "PeriodicTask")
    one_am_crontab_schedule, _ = crontab_schedule_model.objects.get_or_create(
        **ONE_AM_CRONTAB_SCHEDULE
    )
    periodic_task_model.objects.get_or_create(
        **SETTLEMENT_PERIODIC_TASK, defaults={"crontab": one_am_crontab_schedule}
    )


def remove_scheduled_job(apps, schema_editor):
    crontab_schedule_model = apps.get_model("django_celery_beat", "CrontabSchedule")
    periodic_task_model = apps.get_model("django_celery_beat", "PeriodicTask")
    periodic_task_model.objects.filter(**SETTLEMENT_PERIODIC_TASK).delete()
    # Only safe because this crontab entry is used by this task alone; deleting it cascades.
    crontab_schedule_model.objects.filter(**ONE_AM_CRONTAB_SCHEDULE).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("studies", "0110_response_tally_settled_at"),
        # The first migration whose CrontabSchedule has the timezone field (added in 0006) with
        # its current definition.
        ("django_celery_beat", "0016_alter_crontabschedule_timezone"),
    ]
    operations = [migrations.RunPython(create_scheduled_job, remove_scheduled_job)]
