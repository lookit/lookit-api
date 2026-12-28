"""Settlement of a response's tallied status (accounting spec P17).

A response's is_tallied may change freely for settings.ACCOUNTING_TALLY_SETTLEMENT_DAYS after
its date_created. Once that window has closed, settle_due_responses stamps
Response.tally_settled_at and the tallied status is frozen from then on: compute_is_tallied
returns the stored value, is_tallied_researcher_override can no longer be changed, and a new
ConsentRuling is recorded but no longer affects the tallied status.

Only responses created on or after settings.ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT settle.
Earlier responses never do, so their tallied status can always be changed.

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


def can_settle(date_created: datetime) -> bool:
    """Whether a response created at date_created will ever settle."""
    return date_created >= settings.ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT


def settlement_has_started(now: datetime | None = None) -> bool:
    """Whether responses being created now will settle."""
    return can_settle(now or timezone.now())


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
    response later. Only meaningful for a response that can_settle.
    """
    run = next_settlement_run(
        date_created + timedelta(days=settings.ACCOUNTING_TALLY_SETTLEMENT_DAYS)
    )
    if now is not None:
        run = max(run, next_settlement_run(now))
    return run


def due_responses(
    now: datetime | None = None,
    since: datetime | None = None,
    ignore_start: bool = False,
):
    """Unsettled responses whose settlement window has closed.

    Excludes responses created before settlement started, which never settle, unless
    `ignore_start` (for dry runs only).
    """
    qs = Response.objects.filter(
        tally_settled_at__isnull=True, date_created__lt=settlement_cutoff(now)
    )
    if not ignore_start:
        qs = qs.filter(date_created__gte=settings.ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT)
    if since is not None:
        qs = qs.filter(date_created__gte=since)
    return qs


def _next_batch(due, after_pk: int, batch_size: int, lock: bool) -> list[Response]:
    """The next `batch_size` responses in `due`, by primary key, after `after_pk`.

    With `lock`, the rows stay locked until the caller's transaction ends.
    """
    batch = (
        due.filter(pk__gt=after_pk)
        .order_by("pk")
        .select_related("study_type")
        .prefetch_related("consent_rulings")
    )
    if lock:
        batch = batch.select_for_update(of=("self",))
    return list(batch[:batch_size])


def _compute_settled_value(response: Response, result: SettlementResult) -> bool:
    """The is_tallied value that `response` settles with, counted in `result`.

    Also sets it on the instance (without saving), so that effective_is_tallied reflects it.
    """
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
    result.settled += 1
    if response.effective_is_tallied:
        result.settled_tallied += 1
    else:
        result.settled_untallied += 1
    return value


def _stamp_settled(pks_by_value: dict[bool, list[int]], now: datetime) -> None:
    """Write is_tallied and tally_settled_at together, in one UPDATE per is_tallied value."""
    for value, pks in pks_by_value.items():
        if pks:
            Response.objects.filter(pk__in=pks, tally_settled_at__isnull=True).update(
                is_tallied=value, tally_settled_at=now
            )


def settle_due_responses(
    now: datetime | None = None,
    since: datetime | None = None,
    dry_run: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    ignore_start: bool = False,
) -> SettlementResult:
    """Stamp tally_settled_at on every response whose settlement window has closed.

    Idempotent: only responses with tally_settled_at still null are considered, so running
    it again settles nothing new. Batched by primary key, each batch in its own transaction,
    so a large pass holds no long-lived locks and a failure part-way keeps the batches already
    committed.

    Each response settles as whatever compute_is_tallied says at that moment; is_tallied is
    written in the same UPDATE as the stamp. The rows are locked while that happens so that a
    concurrent ConsentRuling or Response save either lands before settlement (and is
    reflected) or after it (and is ignored, as for any settled response).

    `since` restricts the pass to responses created on or after that moment. With `dry_run`,
    nothing is written; the result reports what would have been settled. `ignore_start` includes
    responses created before settlement started, to try the job out on existing responses; it's
    only allowed with `dry_run`, because those responses must never settle.
    """
    if ignore_start and not dry_run:
        raise ValueError("ignore_start is only allowed with dry_run.")
    now = now or timezone.now()
    result = SettlementResult()
    due = due_responses(now, since, ignore_start)
    last_pk = 0

    while True:
        with transaction.atomic():
            batch = _next_batch(due, last_pk, batch_size, lock=not dry_run)
            if not batch:
                break
            last_pk = batch[-1].pk

            pks_by_value = {True: [], False: []}
            for response in batch:
                value = _compute_settled_value(response, result)
                pks_by_value[value].append(response.pk)

            if not dry_run:
                _stamp_settled(pks_by_value, now)

    logger.info(
        "%s %d responses (%d tallied, %d untallied, %d corrected)",
        "Would settle" if dry_run else "Settled",
        result.settled,
        result.settled_tallied,
        result.settled_untallied,
        result.corrected,
    )
    return result
