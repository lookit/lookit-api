from django.db import migrations

# The sweep at the accounting cutover (decisions 2026-12-20 and 2026-12-21): on the first
# night from ACCOUNTING_CHARGING_STARTS_AT, give each lab's active studies a study credit,
# all or none, pausing them if the lab's credits cannot cover them all, then pause the active
# studies of every lab with no spendable points. The task runs nightly but does nothing
# outside the day that starts at the cutover.
# Runs at 12:05am Eastern, so that with the cutover at midnight the sweep comes five minutes
# after. It needn't finish before the 12:30am lot expiry job: it goes by each lot's expiry
# date, so it never uses a lapsed lot, whether or not that job has stamped it yet.
# The time zone is set explicitly because a crontab's time zone otherwise defaults to
# CELERY_TIMEZONE, which isn't set, so it would be UTC.
# Use a unique time entry so that it can be deleted by the reverse migration
# without affecting other tasks.
TWELVE_OH_FIVE_AM_CRONTAB_SCHEDULE = {
    "minute": "5",
    "hour": "0",
    "day_of_week": "*",
    "day_of_month": "*",
    "month_of_year": "*",
    "timezone": "America/New_York",
}
CUTOVER_PAUSE_PERIODIC_TASK = {
    "name": "Accounting cutover: take study credits, pause studies that cannot run",
    "task": "accounting.tasks.sweep_studies_at_cutover",
}


def create_scheduled_job(apps, schema_editor):
    crontab_schedule_model = apps.get_model("django_celery_beat", "CrontabSchedule")
    periodic_task_model = apps.get_model("django_celery_beat", "PeriodicTask")
    crontab_schedule, _ = crontab_schedule_model.objects.get_or_create(
        **TWELVE_OH_FIVE_AM_CRONTAB_SCHEDULE
    )
    periodic_task_model.objects.get_or_create(
        **CUTOVER_PAUSE_PERIODIC_TASK, defaults={"crontab": crontab_schedule}
    )


def remove_scheduled_job(apps, schema_editor):
    crontab_schedule_model = apps.get_model("django_celery_beat", "CrontabSchedule")
    periodic_task_model = apps.get_model("django_celery_beat", "PeriodicTask")
    periodic_task_model.objects.filter(**CUTOVER_PAUSE_PERIODIC_TASK).delete()
    # Only safe because this crontab entry is used by this task alone; deleting it cascades.
    crontab_schedule_model.objects.filter(**TWELVE_OH_FIVE_AM_CRONTAB_SCHEDULE).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0007_study_credit_assignments"),
        ("django_celery_beat", "0016_alter_crontabschedule_timezone"),
    ]
    operations = [migrations.RunPython(create_scheduled_job, remove_scheduled_job)]
