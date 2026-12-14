"""Settlement of a response's tallied status (accounting spec P17).

A response's is_tallied may change freely for settings.ACCOUNTING_TALLY_SETTLEMENT_DAYS after
its date_created. Once that window has closed, settle_due_responses stamps
Response.tally_settled_at and the tallied status is frozen from then on: compute_is_tallied
returns the stored value, is_tallied_researcher_override can no longer be changed, and a new
ConsentRuling is recorded but no longer affects the tallied status.

A response settles as whatever compute_is_tallied says at the moment it is settled. For an
internal study response whose consent is still pending and is otherwise talliable, it will
be tallied.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from studies.models import Response

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 1000


@dataclass
class SettlementResult:
    settled: int = 0
    # Counted by effective tallied status, i.e. the researcher override if there is one.
    settled_tallied: int = 0
    settled_untallied: int = 0
    # Responses whose stored is_tallied (the system's value, which a researcher override
    # doesn't change) disagreed with compute_is_tallied at settlement and was corrected.
    # Should normally be zero; anything else means the stored value was out of date, e.g.
    # some code path changed a response's inputs without going through the tally signals.
    corrected: int = 0


def settlement_cutoff(now: datetime | None = None) -> datetime:
    """Responses created before this moment are due to settle."""
    now = now or timezone.now()
    return now - timedelta(days=settings.ACCOUNTING_TALLY_SETTLEMENT_DAYS)


# The nightly settlement job runs at this hour in settings.TIME_ZONE (the crontab created by
# migration 0111). Only used to tell researchers when a response will settle.
SETTLEMENT_RUN_HOUR = 1


def next_settlement_run(after: datetime) -> datetime:
    """The first scheduled run of the nightly settlement job strictly after `after`."""
    after = timezone.localtime(after)
    run = after.replace(hour=SETTLEMENT_RUN_HOUR, minute=0, second=0, microsecond=0)
    if run <= after:
        run = timezone.localtime(run + timedelta(days=1)).replace(
            hour=SETTLEMENT_RUN_HOUR, minute=0, second=0, microsecond=0
        )
    return run


def expected_settlement_time(
    date_created: datetime, now: datetime | None = None
) -> datetime:
    """When the nightly job is expected to settle a response created at date_created.

    That is the first scheduled run after the window closes. If that run is already in the past
    (given `now`) and the response still hasn't settled, the next run will settle it, so that is
    returned instead. This is an estimate for display only: a delayed or failed run settles the
    response later.
    """
    run = next_settlement_run(
        date_created + timedelta(days=settings.ACCOUNTING_TALLY_SETTLEMENT_DAYS)
    )
    if now is not None:
        run = max(run, next_settlement_run(now))
    return run


def due_responses(now: datetime | None = None, since: datetime | None = None):
    """Unsettled responses whose settlement window has closed."""
    qs = Response.objects.filter(
        tally_settled_at__isnull=True, date_created__lt=settlement_cutoff(now)
    )
    if since is not None:
        qs = qs.filter(date_created__gte=since)
    return qs


def settle_due_responses(
    now: datetime | None = None,
    since: datetime | None = None,
    dry_run: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> SettlementResult:
    """Stamp tally_settled_at on every response whose settlement window has closed.

    Idempotent: only responses with tally_settled_at still null are considered, so running
    it again settles nothing new. Batched by primary key, each batch in its own transaction,
    so the cutover pass over every historical response holds no long-lived locks and a
    failure part-way keeps the batches already committed.

    Each response settles as whatever compute_is_tallied says at that moment; is_tallied is
    written in the same UPDATE as the stamp. The rows are locked while that happens so that a
    concurrent ConsentRuling or Response save either lands before settlement (and is
    reflected) or after it (and is ignored, as for any settled response).

    `since` restricts the pass to responses created on or after that moment. With `dry_run`,
    nothing is written; the result reports what would have been settled.
    """
    now = now or timezone.now()
    result = SettlementResult()
    last_pk = 0

    while True:
        with transaction.atomic():
            batch_qs = (
                due_responses(now, since)
                .filter(pk__gt=last_pk)
                .order_by("pk")
                .select_related("study_type")
                .prefetch_related("consent_rulings")
            )
            if not dry_run:
                batch_qs = batch_qs.select_for_update(of=("self",))
            batch = list(batch_qs[:batch_size])
            if not batch:
                break
            last_pk = batch[-1].pk

            tallied_pks, untallied_pks = [], []
            for response in batch:
                value = response.compute_is_tallied()
                if value != response.is_tallied:
                    result.corrected += 1
                    logger.warning(
                        "Response %s settled as is_tallied=%s but stored value was %s",
                        response.pk,
                        value,
                        response.is_tallied,
                    )
                    response.is_tallied = value
                (tallied_pks if value else untallied_pks).append(response.pk)
                if response.effective_is_tallied:
                    result.settled_tallied += 1
                else:
                    result.settled_untallied += 1

            if not dry_run:
                for pks, value in ((tallied_pks, True), (untallied_pks, False)):
                    if pks:
                        Response.objects.filter(
                            pk__in=pks, tally_settled_at__isnull=True
                        ).update(is_tallied=value, tally_settled_at=now)

            result.settled += len(batch)

    logger.info(
        "%s %d responses (%d tallied, %d untallied, %d corrected)",
        "Would settle" if dry_run else "Settled",
        result.settled,
        result.settled_tallied,
        result.settled_untallied,
        result.corrected,
    )
    return result
