from celery.utils.log import get_task_logger
from django.utils import timezone

from accounting import services
from accounting.models import Lot
from project.celery import app

logger = get_task_logger(__name__)


@app.task
def expire_lots():
    """Nightly: expire every lapsed lot that still holds a positive balance (D4, §8).

    Covers points and study credits alike. Each lot is expired in its own transaction, so
    one failure does not hold back the rest; it is logged and that lot is retried the next
    night. Its time relative to the nightly settlement job does not matter (§8). The beat
    schedule is registered in accounting/migrations.
    """
    lapsed = Lot.objects.filter(
        expires_at__lte=timezone.now(),
        expired_at__isnull=True,
        amount_remaining__gt=0,
    ).order_by("pk")
    expired = failed = 0
    for lot in lapsed.iterator():
        try:
            entry = services.expire_lot(lot)
        except Exception:
            failed += 1
            logger.exception("Could not expire lot %s (%s)", lot.pk, lot.uuid)
            continue
        if entry is not None:
            expired += 1
    return {"expired": expired, "failed": failed}
