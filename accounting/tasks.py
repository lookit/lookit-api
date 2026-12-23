from celery.utils.log import get_task_logger
from django.db.models import Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounting import points_gate, services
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


@app.task
def sweep_studies_at_cutover():
    """Nightly: on the run that falls in the day after the accounting cutover, make every
    active study either hold a study credit or stop (decisions 2026-12-20 and 2026-12-21).

    Lab by lab, the active studies with no credit each take one, all or none; a lab whose
    credits cannot cover them all has those studies paused. Then the active studies of every
    lab with no spendable points are paused.

    Every other run does nothing, so the sweep happens once, on the first night of the
    cutover. A study a lab starts afterwards takes a credit and needs points to start (the
    checks on activation), so the sweep never needs to run again. The beat schedule is
    registered in accounting/migrations. To run it by hand, use the
    sweep_studies_at_cutover command.
    """
    if not points_gate.in_cutover_window():
        return {"skipped": True}
    return points_gate.sweep_at_cutover(log=logger)
