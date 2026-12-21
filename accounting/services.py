"""Write and read paths for the credits/points lots and ledger.

Credits and points share lot and ledger models/tables, so every function that
affects a balance must have a ``unit`` (POINT or STUDY_CREDIT).
Writes to the ledger run inside ``transaction.atomic()`` and lock the lots they touch.
"""

import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q, QuerySet, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounting.models import (
    PAID_GRANT_TYPES,
    UNLIMITED_REFUSED_GRANT_TYPES,
    EntryType,
    GrantType,
    LedgerEntry,
    Lot,
    StudyScope,
    Unit,
)


def _require_unit(unit) -> str:
    if unit not in Unit.values:
        raise ValueError(
            f"A valid unit is required ({', '.join(Unit.values)}), got {unit!r}."
        )
    return unit


def _join_memo(*parts: str) -> str:
    return "; ".join(part for part in parts if part)


def _post(
    lot: Lot,
    amount: int,
    entry_type: str,
    *,
    group_id: uuid.UUID,
    effective_at,
    actor=None,
    study=None,
    response=None,
    unit_cost=None,
    reverses=None,
    memo: str = "",
) -> LedgerEntry:
    """Write one ledger row against a ``lot`` and update its cached balance.

    The caller must hold a ``select_for_update`` lock on ``lot`` (or have created it in
    the current transaction) so that ``lot_balance_after`` is exact.
    """
    lot.amount_remaining += amount
    lot.save(update_fields=["amount_remaining", "modified_at"])
    return LedgerEntry.objects.create(
        lab_id=lot.lab_id,
        lot=lot,
        unit=lot.unit,
        amount=amount,
        entry_type=entry_type,
        lot_balance_after=lot.amount_remaining,
        response=response,
        study=study,
        unit_cost=unit_cost,
        group_id=group_id,
        reverses=reverses,
        effective_at=effective_at,
        created_by=actor,
        memo=memo,
    )


def grant(
    lab,
    amount: int,
    unit: str,
    grant_type: str,
    *,
    study=None,
    granted_at=None,
    expires_at=None,
    study_scope: str = StudyScope.ANY,
    points_per_credit: int | None = None,
    actor=None,
    notes: str = "",
    memo: str = "",
) -> Lot:
    """Create a lot and its grant entry, then settle any matching deficit.

    The deficit settled is the one in the same lab, unit, and study scope as the new lot.
    A study credit lot settles that lab's credit deficit.
    A study's point allowance settles that study's point deficit.
    Unassigned points never settle a study's deficit, since moving points onto a study is an explicit act.
    Settlement happens only if the new lot is spendable now.

    ``study_scope`` limits which types of study the lot may be spent on.
    ``points_per_credit`` is required for study credits and refused for points: it is the
    number of points each credit gives a study (200 for a single study, 100 for a single
    external study). There is no default, so a credit is never granted at the wrong value.

    ``notes`` goes on the lot and can be edited later.
    ``memo`` goes on every ledger row this call writes and is permanent. A settlement row
    prefixes it with what it settled.
    """
    _require_unit(unit)
    if grant_type not in GrantType.values:
        raise ValueError(f"Unknown grant type {grant_type!r}.")
    if grant_type == GrantType.DEFICIT:
        raise ValueError("Deficit lots are created by allocation, not granted.")
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise ValueError("A grant amount must be a positive integer.")
    if study_scope not in StudyScope.values:
        raise ValueError(f"Unknown study scope {study_scope!r}.")

    now = timezone.now()
    granted_at = granted_at or now
    lot = Lot(
        lab=lab,
        unit=unit,
        study=study,
        grant_type=grant_type,
        amount_granted=amount,
        amount_remaining=0,
        granted_at=granted_at,
        expires_at=expires_at,
        study_scope=study_scope,
        points_per_credit=points_per_credit,
        created_by=actor,
        notes=notes,
    )
    # Raises ValidationError for a credit with a study, a study from
    # another lab, a study allowance with no study, an expiry before the grant date,
    # external-only points on an internal study, a credit without points_per_credit, or
    # points_per_credit on a point lot.
    lot.clean()

    with transaction.atomic():
        deficit = (
            Lot.objects.select_for_update()
            .filter(
                lab=lab,
                unit=unit,
                grant_type=GrantType.DEFICIT,
                amount_remaining__lt=0,
            )
            .filter(Q(study=study) if study is not None else Q(study__isnull=True))
            .first()
        )

        lot.save()
        _post(
            lot,
            amount,
            EntryType.GRANT,
            group_id=uuid.uuid4(),
            effective_at=granted_at,
            actor=actor,
            study=study,
            memo=memo,
        )

        is_spendable_now = granted_at <= now and (
            expires_at is None or expires_at > now
        )
        if deficit is not None and is_spendable_now:
            settle = min(amount, -deficit.amount_remaining)
            group_id = uuid.uuid4()
            _post(
                lot,
                -settle,
                EntryType.CONSUME,
                group_id=group_id,
                effective_at=now,
                actor=actor,
                study=study,
                memo=_join_memo(f"Settles deficit lot {deficit.uuid}", memo),
            )
            _post(
                deficit,
                settle,
                EntryType.ADJUSTMENT,
                group_id=group_id,
                effective_at=now,
                actor=actor,
                study=study,
                memo=_join_memo(f"Settled from lot {lot.uuid}", memo),
            )

    return lot


def expire_lot(lot: Lot) -> LedgerEntry | None:
    """Expire whatever remains in a lapsed lot (D4) and stamp its ``expired_at``.

    Writes one ``EXPIRE`` row for the lot's whole remaining balance, effective now (P5), and
    stamps ``expired_at``. Works the same for points and study credits.

    The balance expired is the lot's ledger sum, not its cached ``amount_remaining``, and
    the cache is set to 0 with it. The two only differ after something wrote the lot's rows
    or cache other than through this module. Expiring the cached value would then stamp
    the lot expired while its ledger still held something, which correct_lot cannot fix
    because it refuses expired lots.

    An unlimited credit lot (P26) has nothing to expire: its balance is minus the studies
    it holds, not units it could spend. A lapsed one is stamped and no row is written, so
    this returns None for it too.

    Idempotent: returns None and writes nothing for a lot already stamped, a lot with
    nothing left in its ledger (it is not stamped either, as the nightly job never selects
    it), or a lot that has not lapsed. The lot is re-read under its lock, so a lot whose
    expiry staff extended after it was selected is left alone. ``lot`` is refreshed in
    place.
    """
    with transaction.atomic():
        lot.refresh_from_db(from_queryset=Lot.objects.select_for_update())
        now = timezone.now()
        if lot.expired_at is not None:
            return None
        if lot.expires_at is None or lot.expires_at > now:
            return None
        if lot.is_unlimited:
            lot.expired_at = now
            lot.save(update_fields=["expired_at", "modified_at"])
            return None
        held = lot_ledger_sum(lot)
        if held <= 0:
            return None
        # _post adds the amount to this and saves the result, 0.
        lot.amount_remaining = held
        entry = _post(
            lot,
            -held,
            EntryType.EXPIRE,
            group_id=uuid.uuid4(),
            effective_at=now,
            # A study allowance's rows all name its study, like its GRANT row.
            study=lot.study,
            memo=f"Lot expired at {lot.expires_at.isoformat()}",
        )
        lot.expired_at = now
        lot.save(update_fields=["expired_at", "modified_at"])
    return entry


def lot_ledger_sum(lot: Lot) -> int:
    """What ``lot`` holds according to the ledger: the sum of all its rows' amounts.

    ``amount_remaining`` caches this value. The two differ only after something wrote
    the lot's rows or its cache other than through this module (see rebuild_balances).
    """
    return lot.entries.aggregate(total=Coalesce(Sum("amount"), Value(0)))["total"]


def how_to_add_more(lot: Lot, *, same_terms: bool = True) -> str:
    """Say what to grant when a correction to ``lot`` cannot add what is missing (P20).

    A shortfall on a paid grant keeps its grant type, so that Stage 3 can link it to the
    same purchase or term as ``lot``; anything else is an ``ADJUSTMENT`` lot. ``same_terms``
    adds that the new lot should match ``lot``'s expiry, study, scope and priority, which
    makes no sense for an expired lot.
    """
    if lot.grant_type not in PAID_GRANT_TYPES:
        return "grant a new Adjustment lot"
    label = GrantType(lot.grant_type).label
    terms = " with the same terms" if same_terms else ""
    return f"grant a new {label} lot{terms}, so it can be linked to the same purchase"


def _correction_study(lot: Lot, study):
    """The study a correction to ``lot`` is written against, per correct_lot's rules.

    Defaults to the lot's own study, which is None for a lab-level lot. Raises ValueError
    for a study the lot can't be corrected against.
    """
    if study is None:
        return lot.study
    if lot.study_id is not None and study.pk != lot.study_id:
        raise ValueError(
            "This lot belongs to one study, so a correction to it can only name that study."
        )
    if study.lab_id != lot.lab_id:
        raise ValueError("The study must belong to the lot's lab.")
    return study


def _check_correction_result(lot: Lot, held: int, amount: int) -> None:
    """Raise ValueError unless correcting ``lot`` by ``amount`` leaves it in range.

    ``held`` is the lot's ledger sum. The result must be between 0 and ``amount_granted``.
    If ``held`` is already outside that range, the error says so and gives the amounts that
    would bring it back.
    """
    result = held + amount
    if not 0 <= held <= lot.amount_granted and not 0 <= result <= lot.amount_granted:
        raise ValueError(
            f"The ledger entries for this lot add up to {held}, outside the 0 to "
            f"{lot.amount_granted} it can hold. A correction must bring it back into "
            f"that range, so the amount must be from {-held} to "
            f"{lot.amount_granted - held}."
        )
    if result < 0:
        raise ValueError(
            f"This lot holds {held}, so at most {held} can be removed from it."
        )
    if result > lot.amount_granted:
        raise ValueError(
            f"This lot holds {held} of the {lot.amount_granted} granted, so at most "
            f"{lot.amount_granted - held} can be restored to it. To add more, "
            f"{how_to_add_more(lot)}."
        )


# Why correct_lot refuses an unlimited credit lot (P26), and what staff can do instead.
# The admin's correction page shows both too.
UNLIMITED_CORRECTION_REFUSAL = (
    "An unlimited credit lot cannot be corrected: its balance is minus the number of "
    "studies holding one of its credits, so a negative balance is expected, and only "
    "submitting, retracting or archiving a study moves it."
)
UNLIMITED_CORRECTION_HELP = (
    "If a submitted study should not hold a credit from this lot, have the study "
    "retracted, and resubmitted once the lab's lots are right: retracting gives the "
    "credit back, and resubmitting takes the first credit that covers the study, finite "
    "credits first. Release this reservation, on the study's entry under Accounting > "
    "Study credit assignments, also gives the credit back, but leaves the study "
    "submitted with no credit until it is retracted and resubmitted.",
    "A spent credit, on a study that has been approved, cannot be given back, but it "
    "cost the lab nothing: an unlimited lot gives a study no points.",
    "If this lot was granted by mistake or should end sooner, move its Expires at "
    "earlier on this lot's page. From then on it admits no new studies, and studies "
    "already holding its credits keep them. To replace it, for example with another "
    "scope, end it this way and then use the Lab admin's Grant unlimited study credits "
    "to selected labs action, starting the new lot no earlier than this one now ends.",
    "To give the lab credits or points that this lot does not, such as credits that "
    "come with points, grant a new Adjustment lot.",
)


def correct_lot(
    lot: Lot, amount: int, *, reason: str, actor, study=None
) -> LedgerEntry:
    """Correct a lot by hand (P20): one ``ADJUSTMENT`` row of ``amount`` against it.

    A negative ``amount`` removes points or credits from the lot, for example a grant to the
    wrong lab or an invalid referral bonus. A positive one restores what an earlier
    correction removed, up to the lot's ``amount_granted``; adding more than that is a new
    lot through grant(), of the lot's own grant type for a paid grant and ``ADJUSTMENT``
    otherwise (see how_to_add_more). ``reason`` becomes the row's memo and ``actor``, the
    staff member making the correction, its ``created_by``.

    ``study`` names the study the correction concerns and is written to the row. On a
    study-scoped lot it defaults to the lot's study and must be that study; on a lab-level
    lot (the pool, or study credits) it is optional and must belong to the lot's lab.

    The correction starts from the lot's ledger sum, not its cached ``amount_remaining``,
    and sets the cache to the result. The two only differ after something wrote the lot's
    rows or cache other than through this module. Starting from the ledger sum keeps the
    row's ``lot_balance_after`` exact either way. It is also how a lot whose ledger sum
    is outside what it can hold is repaired, which rebuild_balances refuses to do; the
    correction must then bring the sum back to between 0 and ``amount_granted``.

    Raises ValueError and writes nothing for an empty reason, a zero or non-integer amount,
    no actor, a ``DEFICIT`` lot (only grants settle a deficit, P3), an unlimited credit lot
    (its balance moves only through the credit lifecycle, P26; the error says what to do
    instead), an expired lot (restored points would be spendable past their expiry), a
    result below zero (invariant 3) or above ``amount_granted`` (which cannot be changed),
    and a study the rules above refuse.
    For a deficit or an expired lot, grant a new lot instead of correcting this one; the
    error says which grant type. ``lot`` is refreshed in place.

    The row is effective now, or at the lot's ``granted_at`` if that is later, so that a
    correction to a future-dated lot is not counted in any balance before the lot is.
    """
    if not isinstance(amount, int) or isinstance(amount, bool) or amount == 0:
        raise ValueError("A correction amount must be a non-zero whole number.")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A correction needs a reason.")
    if actor is None:
        raise ValueError("A correction must record the staff member who made it.")
    if lot.grant_type == GrantType.DEFICIT:
        raise ValueError(
            "A deficit lot cannot be corrected: only a grant settles a deficit. "
            "Grant a new Adjustment lot instead."
        )
    if lot.is_unlimited:
        raise ValueError(
            " ".join((UNLIMITED_CORRECTION_REFUSAL, *UNLIMITED_CORRECTION_HELP))
        )
    study = _correction_study(lot, study)

    with transaction.atomic():
        lot.refresh_from_db(from_queryset=Lot.objects.select_for_update())
        now = timezone.now()
        if lot.expired_at is not None or (
            lot.expires_at is not None and lot.expires_at <= now
        ):
            raise ValueError(
                "This lot has expired, so it cannot be corrected. Instead, "
                f"{how_to_add_more(lot, same_terms=False)}."
            )
        held = lot_ledger_sum(lot)
        _check_correction_result(lot, held, amount)
        # _post adds ``amount`` to this and saves the result, which is in range.
        lot.amount_remaining = held
        return _post(
            lot,
            amount,
            EntryType.ADJUSTMENT,
            group_id=uuid.uuid4(),
            effective_at=max(now, lot.granted_at),
            actor=actor,
            study=study,
            memo=reason,
        )


def lab_balance(lab, unit: str, *, at=None) -> int:
    """The lab's net balance in one unit, which is the ledger sum across all its lots.

    For points this includes every study's allowance, unassigned points, and deficits.
    For study credits it leaves out unlimited credit lots, whose negative balance counts
    the studies they admitted, not credits (P26).
    With the ``at`` arg, only rows effective at or before that moment are counted.
    """
    _require_unit(unit)
    rows = LedgerEntry.objects.filter(lab=lab, unit=unit)
    if unit == Unit.STUDY_CREDIT:
        rows = rows.exclude(lot__is_unlimited=True)
    if at is not None:
        rows = rows.filter(effective_at__lte=at)
    return rows.aggregate(total=Coalesce(Sum("amount"), Value(0)))["total"]


def lot_balances(lab, unit: str, *, at=None) -> QuerySet:
    """The lab's lots in one unit, annotated with ``balance`` from the ledger.

    Ordered by spend order. With the ``at`` arg, lots not yet granted at that moment are
    omitted and only rows effective at or before it are counted. Unlimited credit lots are
    included with their negative balance; show them by ``is_unlimited``, never as a number
    (P26).
    """
    _require_unit(unit)
    lots = Lot.objects.filter(lab=lab, unit=unit)
    tx_filter = Q()
    if at is not None:
        lots = lots.filter(granted_at__lte=at)
        tx_filter = Q(entries__effective_at__lte=at)
    return lots.annotate(
        balance=Coalesce(Sum("entries__amount", filter=tx_filter), Value(0))
    ).order_by(
        "consumption_priority",
        F("expires_at").asc(nulls_last=True),
        "granted_at",
        "id",
    )


# --- study credits (P13 to P16, P21, P26) ---


def accounting_midnight(day: date) -> datetime:
    """The start of ``day`` in ACCOUNTING_TIMEZONE (P6, P24).

    A lot granted for a start date is granted at this moment, and a lot whose last day is
    ``day`` expires at ``accounting_midnight(day + 1 day)``.
    """
    return datetime.combine(
        day, time.min, tzinfo=ZoneInfo(settings.ACCOUNTING_TIMEZONE)
    )


def accounting_day(at: datetime) -> date:
    """The date of ``at`` in ACCOUNTING_TIMEZONE."""
    return at.astimezone(ZoneInfo(settings.ACCOUNTING_TIMEZONE)).date()


def accounting_today() -> date:
    return accounting_day(timezone.now())


def last_day_before(expires_at: datetime) -> date:
    """The last day a lot expiring at ``expires_at`` can be used (P26).

    This is the date in ACCOUNTING_TIMEZONE just before ``expires_at``, so a lot that
    expires at the midnight starting 1 January shows "until 31 December".
    """
    return accounting_day(expires_at - timedelta(microseconds=1))


def unlimited_last_day(lot: Lot) -> date:
    """The last day an unlimited credit lot admits studies (P26)."""
    return last_day_before(lot.expires_at)


def format_day(day: date) -> str:
    """A date as researchers read it on the site, such as "December 31, 2026"."""
    return f"{day:%B} {day.day}, {day.year}"


def describe_unlimited_lot(lot: Lot) -> str:
    """How every display of credits shows an unlimited lot, never as a number (P26)."""
    parts = ["Unlimited"]
    if lot.study_scope != StudyScope.ANY:
        parts.append(f"({StudyScope(lot.study_scope).label.lower()})")
    parts.append(f"until {format_day(unlimited_last_day(lot))}")
    return " ".join(parts)


# The grant types an unlimited lot can be given (P26): what grant() allows, less the
# single-study license and the top-up.
UNLIMITED_GRANT_TYPES = tuple(
    choice
    for choice in GrantType
    if choice not in UNLIMITED_REFUSED_GRANT_TYPES
    and choice not in (GrantType.REFERRAL_BONUS, GrantType.STUDY_ALLOWANCE)
)


def grant_unlimited_credits(
    lab,
    grant_type: str,
    *,
    expires_at,
    granted_at=None,
    study_scope: str | None = None,
    actor=None,
    notes: str = "",
) -> Lot:
    """Grant ``lab`` an unlimited study credit lot (P26).

    The lot admits every study its scope covers from ``granted_at`` (default now) until
    ``expires_at``, which is required and must be after both. It has no amount, mints no
    points, has no GRANT row (no row may be zero) and settles no deficit. Refuses DEFICIT
    and REFERRAL_BONUS, as grant() does, and STUDY_LICENSE and TOP_UP (invariant 19).

    Takes datetimes: callers turn dates into midnights with accounting_midnight(). It does
    not refuse an overlapping unlimited lot; callers warn about one.
    """
    if grant_type not in GrantType.values:
        raise ValueError(f"Unknown grant type {grant_type!r}.")
    if grant_type not in UNLIMITED_GRANT_TYPES:
        raise ValueError(
            f"An unlimited credit lot cannot be a {GrantType(grant_type).label} grant."
        )
    study_scope = study_scope or StudyScope.ANY
    if study_scope not in StudyScope.values:
        raise ValueError(f"Unknown study scope {study_scope!r}.")
    now = timezone.now()
    granted_at = granted_at or now
    if expires_at is None:
        raise ValueError("An unlimited credit lot must have an expiry date.")
    if expires_at <= now:
        raise ValueError("An unlimited credit lot must expire in the future.")
    lot = Lot(
        lab=lab,
        unit=Unit.STUDY_CREDIT,
        grant_type=grant_type,
        is_unlimited=True,
        amount_granted=0,
        amount_remaining=0,
        points_per_credit=0,
        granted_at=granted_at,
        expires_at=expires_at,
        study_scope=study_scope,
        created_by=actor,
        notes=notes,
    )
    # Raises ValidationError for an expiry not after the grant date.
    lot.clean()
    lot.save()
    return lot


def overlapping_unlimited_lots(lab, granted_at, expires_at) -> QuerySet:
    """The lab's unlimited lots whose period overlaps [granted_at, expires_at)."""
    return Lot.objects.filter(
        lab=lab,
        unit=Unit.STUDY_CREDIT,
        is_unlimited=True,
        granted_at__lt=expires_at,
        expires_at__gt=granted_at,
    ).filter(Q(expired_at__isnull=True) | Q(expired_at__gt=granted_at))


def interim_membership_plan(
    *,
    starts_on: date,
    months: int = 12,
    points_per_month: int = 100,
    validity_days: int = 183,
    notes: str = "",
) -> dict:
    """The lots grant_interim_membership grants, as dates and amounts (P24, P7, P26).

    Month k (1 to ``months``) is granted at the start of starts_on + (k - 1) months and
    expires ``validity_days`` after that month ends. The unlimited lot runs from starts_on
    to the end of the last month.
    """
    if not isinstance(months, int) or isinstance(months, bool) or months <= 0:
        raise ValueError("A membership must last at least one month.")
    if not isinstance(validity_days, int) or validity_days < 0:
        raise ValueError("validity_days must be zero or more.")
    point_lots = []
    for k in range(1, months + 1):
        month_start = accounting_midnight(starts_on + relativedelta(months=k - 1))
        month_end = accounting_midnight(starts_on + relativedelta(months=k))
        label = f"month {k} of {months}"
        point_lots.append(
            {
                "amount": points_per_month,
                "granted_at": month_start,
                "expires_at": month_end + timedelta(days=validity_days),
                "notes": f"{notes}, {label}" if notes else label.capitalize(),
            }
        )
    return {
        "points": point_lots,
        "unlimited": {
            "granted_at": accounting_midnight(starts_on),
            "expires_at": accounting_midnight(starts_on + relativedelta(months=months)),
            "notes": notes,
        },
    }


def _scope_suffix(study_scope) -> str:
    if study_scope == StudyScope.ANY:
        return ""
    return f" ({StudyScope(study_scope).label.lower()})"


def describe_unlimited_period(granted_at, expires_at, study_scope) -> str:
    """An unlimited lot not yet granted, as describe_unlimited_lot shows a granted one."""
    return (
        f"Unlimited study credits{_scope_suffix(study_scope)}, from "
        f"{format_day(accounting_day(granted_at))} until "
        f"{format_day(last_day_before(expires_at))}"
    )


def describe_interim_membership_plan(
    plan: dict, study_scope, *, credits_only: bool
) -> list[str]:
    """One line per lot grant_interim_membership would grant, for a review or dry run."""
    lines = []
    if not credits_only:
        for month in plan["points"]:
            lines.append(
                f"{month['amount']} membership points{_scope_suffix(study_scope)}, from "
                f"{format_day(accounting_day(month['granted_at']))} until "
                f"{format_day(last_day_before(month['expires_at']))}"
            )
    unlimited = plan["unlimited"]
    lines.append(
        describe_unlimited_period(
            unlimited["granted_at"], unlimited["expires_at"], study_scope
        )
    )
    return lines


def interim_membership_refusal(lab, plan: dict, *, credits_only: bool) -> str | None:
    """Why grant_interim_membership would refuse ``lab``, or None if it would not."""
    unlimited = plan["unlimited"]
    overlap = overlapping_unlimited_lots(
        lab, unlimited["granted_at"], unlimited["expires_at"]
    ).first()
    if overlap is not None:
        return (
            f"{lab.name} already holds unlimited study credits "
            f"({describe_unlimited_lot(overlap)}) overlapping this period."
        )
    if not credits_only:
        held = Lot.objects.filter(
            lab=lab,
            unit=Unit.POINT,
            study__isnull=True,
            grant_type=GrantType.MEMBERSHIP,
            granted_at__gte=unlimited["granted_at"],
            granted_at__lt=unlimited["expires_at"],
        ).exists()
        if held:
            return (
                f"{lab.name} already holds membership points granted in this period. "
                "To grant only the unlimited study credits, use credits only."
            )
    return None


def grant_interim_membership(
    lab,
    *,
    starts_on: date,
    months: int = 12,
    points_per_month: int = 100,
    study_scope: str = StudyScope.ANY,
    validity_days: int = 183,
    notes: str = "",
    credits_only: bool = False,
    actor=None,
) -> list[Lot]:
    """Grant a membership before Stage 3: monthly points and an unlimited credit lot (P26).

    Grants ``months`` MEMBERSHIP pool lots of ``points_per_month`` points, one per calendar
    month from ``starts_on`` (P24), each expiring ``validity_days`` after its month ends
    (P7), and one unlimited MEMBERSHIP credit lot from ``starts_on`` to the end of the last
    month. Each lot's notes name its month after ``notes``. One transaction.

    The lots are the same for a paid membership and a fee-waived one, so ``notes``
    should say which, with the invoice or agreement: in Stage 3 the membership's
    fee_waived_until says which of its terms are $0 when link_interim_membership
    links these lots to them.

    Refuses a lab that already holds an unlimited lot overlapping the period. Without
    ``credits_only`` it also refuses a lab already holding MEMBERSHIP pool points granted
    within the period; with it, only the unlimited lot is granted.

    Returns the lots granted, point lots first.
    """
    plan = interim_membership_plan(
        starts_on=starts_on,
        months=months,
        points_per_month=points_per_month,
        validity_days=validity_days,
        notes=notes,
    )
    with transaction.atomic():
        # Serialise grants to one lab, so two runs cannot both pass the overlap check.
        list(
            type(lab)
            .objects.select_for_update()
            .filter(pk=lab.pk)
            .values_list("pk", flat=True)
        )
        refusal = interim_membership_refusal(lab, plan, credits_only=credits_only)
        if refusal is not None:
            raise ValueError(refusal)
        lots = []
        if not credits_only:
            for month in plan["points"]:
                lots.append(
                    grant(
                        lab,
                        month["amount"],
                        Unit.POINT,
                        GrantType.MEMBERSHIP,
                        granted_at=month["granted_at"],
                        expires_at=month["expires_at"],
                        study_scope=study_scope,
                        actor=actor,
                        notes=month["notes"],
                    )
                )
        unlimited = plan["unlimited"]
        lots.append(
            grant_unlimited_credits(
                lab,
                GrantType.MEMBERSHIP,
                granted_at=unlimited["granted_at"],
                expires_at=unlimited["expires_at"],
                study_scope=study_scope,
                actor=actor,
                notes=unlimited["notes"],
            )
        )
    return lots
