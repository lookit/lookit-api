"""Write and read paths for the credits/points lots and ledger.

Credits and points share lot and ledger models/tables, so every function that
affects a balance must have a ``unit`` (POINT or STUDY_CREDIT).
Writes to the ledger run inside ``transaction.atomic()`` and lock the lots they touch.
"""

import uuid

from django.db import transaction
from django.db.models import F, Q, QuerySet, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounting.models import (
    PAID_GRANT_TYPES,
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
    no actor, a ``DEFICIT`` lot (only grants settle a deficit, P3), an expired lot (restored
    points would be spendable past their expiry), a result below zero (invariant 3) or
    above ``amount_granted`` (which cannot be changed), and a study the rules above refuse.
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
    With the ``at`` arg, only rows effective at or before that moment are counted.
    """
    _require_unit(unit)
    rows = LedgerEntry.objects.filter(lab=lab, unit=unit)
    if at is not None:
        rows = rows.filter(effective_at__lte=at)
    return rows.aggregate(total=Coalesce(Sum("amount"), Value(0)))["total"]


def lot_balances(lab, unit: str, *, at=None) -> QuerySet:
    """The lab's lots in one unit, annotated with ``balance`` from the ledger.

    Ordered by spend order. With the ``at`` arg, lots not yet granted at that moment are
    omitted and only rows effective at or before it are counted.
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
