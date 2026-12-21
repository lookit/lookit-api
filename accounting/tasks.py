from celery.utils.log import get_task_logger
from django.db.models import Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounting import services
from accounting.models import Lot
from project.celery import app

logger = get_task_logger(__name__)


@app.task
def expire_lots():
    """Nightly: expire every lapsed lot that still holds a positive balance (D4, §8).

    A lapsed unlimited credit lot is selected too, whatever its balance, so that it is
    stamped as expired; expire_lot writes no row for it (P26).

    Covers points and study credits alike. Each lot is expired in its own transaction, so
    one failure does not hold back the rest; it is logged and that lot is retried the next
    night. Its time relative to the nightly settlement job does not matter (§8). The beat
    schedule is registered in accounting/migrations.
    """
    # By ledger sum, as expire_lot expires, so a lot whose cached amount_remaining has
    # drifted to 0 or below is still expired.
    lapsed = (
        Lot.objects.filter(expires_at__lte=timezone.now(), expired_at__isnull=True)
        .annotate(ledger_sum=Coalesce(Sum("entries__amount"), Value(0)))
        .filter(Q(ledger_sum__gt=0) | Q(is_unlimited=True))
        .order_by("pk")
    )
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
