from django.db import migrations

# Nightly expiry of lapsed lots (accounting spec D4, §8), in both units.
# Runs at 12:30am Eastern, shortly after midnight so lots that lapse at the end of a day are
# expired within the hour. Its order relative to the 1am tally settlement job does not matter:
# allocation ignores a lot past its expires_at whether or not its EXPIRE row has been written
# yet (P1). The time zone is set explicitly because a crontab's time zone otherwise defaults
# to CELERY_TIMEZONE, which isn't set, so it would be UTC.
# Use a unique time entry so that it can be deleted by the reverse migration
# without affecting other tasks.
TWELVE_THIRTY_AM_CRONTAB_SCHEDULE = dict(
    minute="30",
    hour="0",
    day_of_week="*",
    day_of_month="*",
    month_of_year="*",
    timezone="America/New_York",
)
EXPIRY_PERIODIC_TASK = dict(
    name="Nightly lot expiry",
    task="accounting.tasks.expire_lots",
)


def create_scheduled_job(apps, schema_editor):
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    crontab_schedule, _ = CrontabSchedule.objects.get_or_create(
        **TWELVE_THIRTY_AM_CRONTAB_SCHEDULE
    )
    PeriodicTask.objects.get_or_create(
        **EXPIRY_PERIODIC_TASK, defaults=dict(crontab=crontab_schedule)
    )


def remove_scheduled_job(apps, schema_editor):
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(**EXPIRY_PERIODIC_TASK).delete()
    # Only safe because this crontab entry is used by this task alone; deleting it cascades.
    CrontabSchedule.objects.filter(**TWELVE_THIRTY_AM_CRONTAB_SCHEDULE).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0004_lot_grant_type_help_text"),
        # The first migration whose CrontabSchedule has the timezone field (added in 0006) with
        # its current definition.
        ("django_celery_beat", "0016_alter_crontabschedule_timezone"),
    ]
    operations = [migrations.RunPython(create_scheduled_job, remove_scheduled_job)]
