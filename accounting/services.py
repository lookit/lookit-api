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
from django.db.models import Case, F, IntegerField, Q, QuerySet, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounting.models import (
    PAID_GRANT_TYPES,
    UNLIMITED_REFUSED_GRANT_TYPES,
    AssignmentStatus,
    EntryType,
    GrantType,
    LedgerEntry,
    Lot,
    StudyCreditAssignment,
    StudyScope,
    Unit,
)

# Where the submission gate's refusal sends a researcher for study credits.
SUPPORT_CONTACT = "CHS staff at support@childrenhelpingscience.org"


class InsufficientStudyCredits(RuntimeError):
    """The lab has no study credit to admit a study for submission or approval (P13, P14).

    A RuntimeError, so a failed submit, resubmit or approve surfaces to the user the same
    way as the other ``before``-hook failures on Study (check_if_built and the rest).
    """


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


def _active_at(at) -> Q:
    """Lots that are spendable at ``at`` as far as dates go (P1)."""
    return (
        Q(granted_at__lte=at)
        & (Q(expires_at__isnull=True) | Q(expires_at__gt=at))
        & (Q(expired_at__isnull=True) | Q(expired_at__gt=at))
    )


def _scope_rank() -> Case:
    """0 for a lot scoped to ``study``'s own type, 1 for an ``ANY`` lot (P1, P13)."""
    return Case(
        When(study_scope=StudyScope.ANY, then=Value(1)),
        default=Value(0),
        output_field=IntegerField(),
    )


def _credit_lots(lab, *, at, study=None, unlimited: bool) -> QuerySet:
    """The lab's active credit lots of one tier, in the gate's order (P1, P13).

    Finite lots exclude the credit deficit lot. With ``study``, only lots whose scope
    covers it, the study's own type first.
    """
    lots = Lot.objects.filter(
        _active_at(at), lab=lab, unit=Unit.STUDY_CREDIT, is_unlimited=unlimited
    ).exclude(grant_type=GrantType.DEFICIT)
    order = [
        "consumption_priority",
        F("expires_at").asc(nulls_last=True),
        "granted_at",
        "id",
    ]
    if study is not None:
        lots = lots.filter(study_scope__in=StudyScope.covering(study))
        lots = lots.annotate(scope_rank=_scope_rank())
        order.insert(0, "scope_rank")
    return lots.order_by(*order)


def unlimited_credit_lots(lab, *, at=None, study=None) -> QuerySet:
    """The lab's active unlimited credit lots at ``at`` (default now) (P26).

    Active means granted_at <= at < expires_at and not yet stamped as expired; the
    balance does not matter. With ``study``, only those whose scope covers it, the study's
    own type first.
    """
    at = at or timezone.now()
    return _credit_lots(lab, at=at, study=study, unlimited=True)


def lab_credit_balance(lab, *, at=None, study=None) -> int:
    """The lab's spendable finite study credits at ``at`` (default now).

    With ``study``, only credits whose scope covers it (P21). Unlimited lots and the
    credit deficit lot are not counted (P26, P2).
    """
    at = at or timezone.now()
    lots = _credit_lots(lab, at=at, study=study, unlimited=False).annotate(
        balance=Coalesce(
            Sum("entries__amount", filter=Q(entries__effective_at__lte=at)), Value(0)
        )
    )
    return sum(lot.balance for lot in lots if lot.balance > 0)


# The grant types that let a lab use CHS, and how the lab page names each one. When a lab
# holds more than one, the first listed here is shown.
LICENSE_DESCRIPTIONS = {
    GrantType.MEMBERSHIP: "a membership",
    GrantType.STUDY_LICENSE: "a single-study license",
    GrantType.PROMOTIONAL: "a promotional license",
    GrantType.COMPLIMENTARY: "a complimentary license",
}


def current_license_lot(lab, *, at=None) -> Lot | None:
    """The study credit lot that says how ``lab`` is using CHS at ``at`` (default now).

    Only active lots of the LICENSE_DESCRIPTIONS grant types count. The first type listed
    there wins, then the lot that lasts longest. A lot whose credits are all used still
    counts until it expires, since the lab's studies are running on it, but one that
    corrections removed entirely (such as a grant to the wrong lab) does not.
    """
    at = at or timezone.now()
    type_rank = Case(
        *(
            When(grant_type=grant_type, then=Value(rank))
            for rank, grant_type in enumerate(LICENSE_DESCRIPTIONS)
        ),
        output_field=IntegerField(),
    )
    return (
        Lot.objects.filter(
            _active_at(at),
            lab=lab,
            unit=Unit.STUDY_CREDIT,
            grant_type__in=LICENSE_DESCRIPTIONS,
        )
        .annotate(
            corrections=Coalesce(
                Sum(
                    "entries__amount",
                    filter=Q(entries__entry_type=EntryType.ADJUSTMENT),
                ),
                Value(0),
            ),
            type_rank=type_rank,
        )
        .filter(Q(is_unlimited=True) | Q(amount_granted__gt=-F("corrections")))
        .order_by("type_rank", F("expires_at").desc(nulls_first=True), "id")
        .first()
    )


def describe_license(lot: Lot) -> str:
    """A current_license_lot as the lab page shows it: "a membership until May 1, 2027"."""
    description = LICENSE_DESCRIPTIONS[GrantType(lot.grant_type)]
    if lot.expires_at is None:
        return description
    return f"{description} until {format_day(last_day_before(lot.expires_at))}"


def _study_type_name(study) -> str:
    return "external" if study.study_type.is_external else "internal"


def _insufficient_credits_message(
    study, *, at, unlimited_refused: bool, action: str = "submit"
) -> str:
    """The refusal for a study the lab cannot admit (P13).

    ``action`` is "submit" or "start", which the lab's researchers read, or "approve", which
    an admin reads. The last two are for a study that holds no credit by then, because it
    was submitted or approved before the cutover.
    """
    lab = study.lab
    kind = _study_type_name(study)
    usable = lab_credit_balance(lab, at=at, study=study)
    approving = action == "approve"
    needs = {
        "approve": " it needs a study credit, and",
        "start": " it needs a study credit to start, and",
    }.get(action, "")
    your = "the" if approving else "your"
    sentences = [
        f'Cannot {action} the study "{study.name}" ({study.id}):{needs} {your} lab\'s '
        f"study credit balance for {kind} studies is {usable}."
    ]
    if unlimited_refused:
        sentences.append(
            "This study was admitted with your lab's unlimited study credits, which "
            "no longer cover it, so it cannot be submitted again until your lab has "
            f"unlimited study credits for {kind} studies again. To submit it with a "
            "single study credit instead, retract it first."
        )
    total = lab_credit_balance(lab, at=at)
    if usable <= 0 < total:
        sentences.append(
            f"{your.capitalize()} lab has {total} study "
            f"credit{'s' if total != 1 else ''}, but none "
            f"that can be used for {kind} studies."
        )
    other_unlimited = unlimited_credit_lots(lab, at=at).exclude(
        study_scope__in=StudyScope.covering(study)
    )
    if other_unlimited.exists():
        sentences.append(
            f"{your.capitalize()} lab's unlimited study credits do not cover {kind} "
            "studies."
        )
    ended = (
        Lot.objects.filter(
            lab=lab,
            unit=Unit.STUDY_CREDIT,
            is_unlimited=True,
            study_scope__in=StudyScope.covering(study),
        )
        .filter(Q(expires_at__lte=at) | Q(expired_at__lte=at))
        .order_by("-expires_at")
        .first()
    )
    if (
        ended is not None
        and not unlimited_credit_lots(lab, at=at, study=study).exists()
    ):
        sentences.append(
            f"{your.capitalize()} lab's unlimited study credits ran until "
            f"{format_day(unlimited_last_day(ended))} and have ended."
        )
    if approving:
        sentences.append(
            "Grant the lab a study credit on the admin site, then approve the study again."
        )
    else:
        sentences.append(f"Please contact {SUPPORT_CONTACT} for study credits.")
    return " ".join(sentences)


def _expired_reservation_message(study, lot: Lot, *, action: str) -> str:
    """The refusal to spend a reserved credit that has expired since (P14)."""
    return (
        f'Cannot {action} the study "{study.name}" ({study.id}): the study credit '
        f"reserved for it could be used until {format_day(last_day_before(lot.expires_at))} "
        "and has expired. Release it on its study credit assignment page on the admin "
        f"site, make sure the lab has another study credit, then {action} the study again."
    )


def _lock_study(study):
    """Lock ``study``'s row, so two submissions of one study reserve one credit (P14)."""
    # values_list, so no Study is built: Study.__init__ sets up its state machine.
    list(
        type(study)
        .objects.select_for_update()
        .filter(pk=study.pk)
        .values_list("pk", flat=True)
    )


def _live_assignment(study, *, lock: bool = False) -> StudyCreditAssignment | None:
    assignments = StudyCreditAssignment.objects.filter(study=study).exclude(
        status=AssignmentStatus.RELEASED
    )
    if lock:
        # Lock the assignment alone: the lot join is an outer join, which Postgres
        # cannot lock.
        assignments = assignments.select_for_update(of=("self",))
    return assignments.select_related("lot").first()


def credit_gate_is_on(at=None) -> bool:
    """Whether the study-credit submission gate applies at ``at`` (default now) (P13).

    The gate turns itself on at ACCOUNTING_CHARGING_STARTS_AT, the accounting cutover
    (P10), when charging starts too. There is no separate switch.
    """
    return (at or timezone.now()) >= settings.ACCOUNTING_CHARGING_STARTS_AT


def holds_study_credit(study, *, spent: bool = False) -> bool:
    """Whether ``study`` holds a RESERVED or SPENT credit assignment, or with ``spent``,
    a SPENT one."""
    held = [AssignmentStatus.SPENT]
    if not spent:
        held.append(AssignmentStatus.RESERVED)
    return StudyCreditAssignment.objects.filter(study=study, status__in=held).exists()


# The states a study is in when it gives back an unapproved credit (P14).
RELEASING_STATES = ("retracted", "archived")


def _reserve(
    study, *, actor=None, action: str = "submit", at=None
) -> StudyCreditAssignment:
    """The gate itself, whether or not it is on yet (P13, P14).

    ``action`` is "approve" or "start" when a study that holds no credit takes one as it is
    approved or started: it names the action in the refusal and in the CONSUME row's memo.

    ``at`` (default now) is the time to act as of: the lots usable then are the ones it
    chooses from. Only the preview of the cutover sweep, which is rolled back, passes one.
    """
    with transaction.atomic():
        _lock_study(study)
        now = at or timezone.now()
        existing = _live_assignment(study, lock=True)
        if existing is not None:
            if not existing.lot.is_unlimited:
                return existing
            if unlimited_credit_lots(study.lab, at=now, study=study).exists():
                return existing
            raise InsufficientStudyCredits(
                _insufficient_credits_message(study, at=now, unlimited_refused=True)
            )

        # Lock every candidate before choosing, so a concurrent reservation that empties
        # one is seen. No LIMIT: Postgres re-checks a locked row's filter only without one.
        finite = list(
            _credit_lots(study.lab, at=now, study=study, unlimited=False)
            .select_for_update(of=("self",))
            .filter(amount_remaining__gt=0)
        )
        if finite:
            lot = finite[0]
        else:
            lot = (
                _credit_lots(study.lab, at=now, study=study, unlimited=True)
                .select_for_update(of=("self",))
                .first()
            )
        if lot is None:
            raise InsufficientStudyCredits(
                _insufficient_credits_message(
                    study, at=now, unlimited_refused=False, action=action
                )
            )

        entry = _post(
            lot,
            -1,
            EntryType.CONSUME,
            group_id=uuid.uuid4(),
            effective_at=now,
            actor=actor,
            study=study,
            memo=f"Reserved for study {study.uuid}"
            + {"approve": " as it was approved", "start": " as it started"}.get(
                action, ""
            ),
        )
        return StudyCreditAssignment.objects.create(
            study=study,
            lab_id=study.lab_id,
            lot=lot,
            status=AssignmentStatus.RESERVED,
            points_per_credit=lot.points_per_credit,
            reserve_entry=entry,
            reserved_at=now,
            reserved_by=actor,
        )


def check_and_reserve_study_credit(
    study, *, actor=None
) -> StudyCreditAssignment | None:
    """Admit ``study`` for submission, reserving one study credit (P13, P14).

    Idempotent: returns the study's existing RESERVED or SPENT assignment, reserving
    nothing more. One admitted by an unlimited lot is returned only while the lab holds an
    active unlimited lot covering the study; otherwise this raises and leaves it as it is.

    With no live assignment, it reserves a finite credit of the study's own type, else a
    finite ANY credit, else one unit of an unlimited lot (own type, then ANY), writing a
    CONSUME of -1 and snapshotting the lot's points_per_credit. Raises
    InsufficientStudyCredits if the lab has none of these.

    Returns None, reserving and raising nothing, before the gate turns on at
    ACCOUNTING_CHARGING_STARTS_AT (§10).
    """
    if not credit_gate_is_on():
        return None
    return _reserve(study, actor=actor)


def _spend(study, *, actor=None, action: str = "approve", at=None) -> Lot | None:
    """Spend the study's live credit (P14, P15).

    This doesn't check whether the gate is on: its callers must. ``action`` and ``at`` are
    as in ``_reserve``: ``action`` names the action in the allowance's memo.
    """
    verb = "starting" if action == "start" else "approving"
    with transaction.atomic():
        _lock_study(study)
        assignment = _live_assignment(study, lock=True)
        if assignment is None:
            return None
        if assignment.status == AssignmentStatus.SPENT:
            return assignment.allowance
        now = at or timezone.now()
        allowance = None
        if assignment.points_per_credit:
            credit_lot = assignment.lot
            if credit_lot.expires_at is not None and credit_lot.expires_at <= now:
                # The allowance would inherit an expiry that has passed, leaving the study
                # with no points to spend.
                raise InsufficientStudyCredits(
                    _expired_reservation_message(study, credit_lot, action=action)
                )
            allowance = grant(
                study.lab,
                assignment.points_per_credit,
                Unit.POINT,
                GrantType.STUDY_ALLOWANCE,
                study=study,
                granted_at=now,
                expires_at=credit_lot.expires_at,
                study_scope=credit_lot.study_scope,
                actor=actor,
                notes=f"Allowance from study credit lot {credit_lot.uuid}",
                memo=f"Minted by {verb} study {study.uuid}",
            )
        assignment.status = AssignmentStatus.SPENT
        assignment.spent_at = now
        assignment.allowance = allowance
        assignment.save(update_fields=["status", "spent_at", "allowance"])
        return allowance


def _take(study, *, actor=None, action: str, at=None) -> StudyCreditAssignment:
    """Make sure ``study`` holds a SPENT credit.

    Reserves one first if the study holds none, in P13's order. ``action`` and ``at`` are
    as in ``_reserve``. This doesn't check whether the gate is on: its callers must.
    """
    with transaction.atomic():
        _lock_study(study)
        assignment = _live_assignment(study, lock=True)
        if assignment is None:
            assignment = _reserve(study, actor=actor, action=action, at=at)
        if assignment.status == AssignmentStatus.RESERVED:
            _spend(study, actor=actor, action=action, at=at)
            assignment.refresh_from_db()
        return assignment


def spend_study_credit(study, *, actor=None) -> Lot | None:
    """Spend the study's credit on approval, returning its allowance (P14, P15).

    Moves the assignment to SPENT and mints the study's allowance: a POINT
    STUDY_ALLOWANCE lot of the snapshotted points_per_credit, inheriting the credit lot's
    expires_at and study_scope. Writes no row against the credit lot, whose balance moved at
    reservation. Idempotent: returns the existing allowance if already spent.

    A study with no live assignment, because it was submitted before the cutover, reserves
    a credit now, in P13's order, and spends it. Raises InsufficientStudyCredits if the lab
    has none that covers the study, and if the reserved credit is worth points but has
    expired, so the study is not approved.

    Returns None, minting nothing, for a zero-point credit (every unlimited lot's included),
    and before the gate is on.
    """
    if not credit_gate_is_on():
        return None
    return _take(study, actor=actor, action="approve").allowance


def check_and_take_study_credit(study, *, actor=None) -> StudyCreditAssignment | None:
    """Make sure ``study`` holds a spent study credit as it is activated (decisions
    2026-12-21).

    Approval spends a study's credit, so this is for the studies approved before the
    cutover, which need a credit to run from then on. Such a study takes a credit in P13's
    order and spends it at once, minting its allowance (P15), since it has been approved
    already. Raises InsufficientStudyCredits if the lab has no credit that covers it.

    A study whose credit is spent takes nothing more, however often it is paused and
    started, even one admitted by unlimited credits that have since ended: the studies an
    unlimited lot admitted keep running (P26). Only resubmission re-checks an unlimited
    admission (P13). A RESERVED credit is spent: the study was approved while the gate was
    off, because the cutover was postponed after it was submitted.

    Runs in the activate transition's ``before`` phase, inside its savepoint, so a later
    refusal (no points) undoes everything this wrote. Returns None before the gate turns on
    at ACCOUNTING_CHARGING_STARTS_AT.
    """
    if not credit_gate_is_on():
        return None
    return _take(study, actor=actor, action="start")


def take_study_credits(studies, *, actor=None, at=None) -> bool:
    """Give each of ``studies`` a credit, all or none: the cutover sweep (2026-12-21).

    For the active studies of one lab. Each study that holds no live assignment takes and
    spends one, as ``check_and_take_study_credit`` does on activation. If any study cannot
    get one, nothing is written and this returns False, so the lab chooses which of its
    studies use the credits it has.

    The studies that no active unlimited lot covers go first. Each study takes a finite
    credit before an unlimited one (P13), so otherwise a study that an unlimited lot could
    admit might use up the finite ANY credit that a study of the other type needed. With
    that order, this succeeds whenever some way of giving every study a credit exists.

    This doesn't check whether the gate is on, so that points_gate.plan_cutover can preview
    the sweep before the cutover, rolling back what this writes. points_gate.sweep_at_cutover
    checks. ``at`` (default now) is for that preview too: it gives the studies the credits
    that will be usable at the cutover, which may not be the ones usable now.
    """
    now = at or timezone.now()
    studies = sorted(
        studies,
        key=lambda s: unlimited_credit_lots(s.lab, at=now, study=s).exists(),
    )
    try:
        with transaction.atomic():
            for study in studies:
                _take(study, actor=actor, action="start", at=at)
    except InsufficientStudyCredits:
        return False
    return True


def _release(
    study, *, actor=None, memo: str = "", only_in_states=None
) -> LedgerEntry | None:
    """Release ``study``'s RESERVED credit, whatever the gate setting (P14, P4)."""
    with transaction.atomic():
        _lock_study(study)
        if (
            only_in_states is not None
            and not type(study)
            .objects.filter(pk=study.pk, state__in=only_in_states)
            .exists()
        ):
            return None
        assignment = (
            StudyCreditAssignment.objects.select_for_update()
            .filter(study=study, status=AssignmentStatus.RESERVED)
            .first()
        )
        if assignment is None:
            return None
        lot = Lot.objects.select_for_update().get(pk=assignment.lot_id)
        now = timezone.now()
        group_id = uuid.uuid4()
        entry = _post(
            lot,
            1,
            EntryType.RELEASE,
            group_id=group_id,
            effective_at=now,
            actor=actor,
            study=study,
            memo=_join_memo(f"Released from study {study.uuid}", memo),
        )
        lapsed = lot.expired_at is not None or (
            lot.expires_at is not None and lot.expires_at <= now
        )
        if lapsed and not lot.is_unlimited:
            _post(
                lot,
                -1,
                EntryType.EXPIRE,
                group_id=group_id,
                effective_at=now,
                actor=actor,
                study=study,
                memo="Released to a lot that has expired",
            )
        assignment.status = AssignmentStatus.RELEASED
        assignment.release_entry = entry
        assignment.released_at = now
        assignment.released_by = actor
        assignment.save(
            update_fields=["status", "release_entry", "released_at", "released_by"]
        )
        return entry


def release_study_credit_if_unapproved(study, *, actor=None) -> LedgerEntry | None:
    """Return the study's credit when it is retracted or archived before approval (P14).

    Writes a RELEASE of +1 against the credit lot and moves the assignment to RELEASED.
    If the lot has expired, an EXPIRE of -1 follows in the same group (P4), except on an
    unlimited lot (P26). Does nothing for a SPENT or RELEASED assignment, for a study with
    none, and before the gate is on.

    It also does nothing unless the study, read under its row lock, is still retracted or
    archived. The workflow calls this after the retraction commits, and a resubmission that
    lands in between has reused the credit and must keep it.
    """
    if not credit_gate_is_on():
        return None
    return _release(study, actor=actor, only_in_states=RELEASING_STATES)


def release_stuck_reservation(assignment, *, reason: str, actor) -> LedgerEntry | None:
    """Staff release of a RESERVED credit, with the reason as the RELEASE row's memo.

    Works whether or not the gate is on, so staff can unpick a reservation made while it
    was on, if ACCOUNTING_CHARGING_STARTS_AT has since moved later. Never runs on a timer
    (P14).
    """
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A reason is required to release a study credit.")
    if actor is None:
        raise ValueError("Releasing a study credit by hand needs the staff member.")
    if assignment.status != AssignmentStatus.RESERVED:
        raise ValueError(
            f"Only a reserved study credit can be released; this one is "
            f"{AssignmentStatus(assignment.status).label.lower()}."
        )
    return _release(assignment.study, actor=actor, memo=reason)


def assign_points_to_study(
    lot: Lot, study, amount: int, *, actor=None
) -> list[LedgerEntry]:
    """Move ``amount`` pool points from ``lot`` onto ``study`` (P15, D10).

    Writes a TRANSFER pair in one group: -amount on the pool lot and +amount on a new
    STUDY_ALLOWANCE lot for the study, which inherits the source lot's expiry and scope.
    Refuses a lot that is not a spendable pool POINT lot of the study's lab, a scope that
    does not cover the study (P21), and an amount that is not a positive integer no larger
    than what the lot holds.
    """
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise ValueError("The amount to assign must be a positive integer.")
    with transaction.atomic():
        lot.refresh_from_db(from_queryset=Lot.objects.select_for_update())
        now = timezone.now()
        if lot.unit != Unit.POINT or lot.study_id is not None:
            raise ValueError(
                "Only unassigned points (a lab's pool lot) can be assigned."
            )
        if lot.grant_type == GrantType.DEFICIT:
            raise ValueError("A deficit lot holds no points to assign.")
        if lot.lab_id != study.lab_id:
            raise ValueError("The study must belong to the lot's lab.")
        if lot.study_scope not in StudyScope.covering(study):
            raise ValueError(
                f"These points are for {StudyScope(lot.study_scope).label.lower()}, "
                f"so they cannot be assigned to an {_study_type_name(study)} study."
            )
        if not Lot.objects.filter(_active_at(now), pk=lot.pk).exists():
            raise ValueError("Only points that are spendable now can be assigned.")
        if amount > lot.amount_remaining:
            raise ValueError(
                f"This lot holds {lot.amount_remaining} points, so at most "
                f"{lot.amount_remaining} can be assigned."
            )
        target = Lot(
            lab_id=lot.lab_id,
            unit=Unit.POINT,
            study=study,
            grant_type=GrantType.STUDY_ALLOWANCE,
            amount_granted=amount,
            amount_remaining=0,
            granted_at=now,
            expires_at=lot.expires_at,
            study_scope=lot.study_scope,
            created_by=actor,
            notes=f"Assigned from lot {lot.uuid}",
        )
        target.clean()
        target.save()
        group_id = uuid.uuid4()
        memo = f"Assigned {amount} points from lot {lot.uuid} to study {study.uuid}"
        return [
            _post(
                lot,
                -amount,
                EntryType.TRANSFER,
                group_id=group_id,
                effective_at=now,
                actor=actor,
                study=study,
                memo=memo,
            ),
            _post(
                target,
                amount,
                EntryType.TRANSFER,
                group_id=group_id,
                effective_at=now,
                actor=actor,
                study=study,
                memo=memo,
            ),
        ]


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


def scope_suffix(study_scope) -> str:
    """What to add to the name of some points or credits to say which types of study they
    can be used for, such as " (external studies only)". Empty if they have no limit."""
    if study_scope == StudyScope.ANY:
        return ""
    return f" ({StudyScope(study_scope).label.lower()})"


def describe_unlimited_period(granted_at, expires_at, study_scope) -> str:
    """An unlimited lot not yet granted, as describe_unlimited_lot shows a granted one."""
    return (
        f"Unlimited study credits{scope_suffix(study_scope)}, from "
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
                f"{month['amount']} membership points{scope_suffix(study_scope)}, from "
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
