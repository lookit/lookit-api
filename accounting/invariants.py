"""Read-only checks of the ledger invariants.

Each check is a single aggregate query.
"""

from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db.models import (
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounting.models import (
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
from studies.models import Study, StudyLog, StudyType

# How many offending rows to list per invariant; the count is always exact.
SAMPLE_SIZE = 20


# The checks that are not numbered invariants in §4 of the spec are named instead.
EXPIRY = "expiry"
# Stage 3b: every assignment is paid by a credit until Stage 3 adds memberships, which
# replace this with invariant 18's "exactly one of lot and membership".
LOT_SET = "lot-set"

LIVE_STATUSES = (AssignmentStatus.RESERVED, AssignmentStatus.SPENT)

# The states in which a study submitted since the cutover holds a live assignment (invariant
# 10). A retracted study has released it. An archived one has too unless it was approved
# first, so archived studies are left out rather than guessed at.
STATES_HOLDING_A_CREDIT = (
    "submitted",
    "rejected",
    "approved",
    "active",
    "paused",
    "deactivated",
)


@dataclass
class Violation:
    invariant: int | str
    description: str
    count: int
    sample: list = field(default_factory=list)

    @property
    def label(self):
        if isinstance(self.invariant, int):
            return f"Invariant {self.invariant}"
        return f"{self.invariant.capitalize()} check"

    def __str__(self):
        ids = ", ".join(str(s) for s in self.sample)
        more = f" (first {len(self.sample)}: {ids})" if self.sample else ""
        return f"{self.label}: {self.count} {self.description}{more}"


def _violation(invariant, description, queryset, sample_field):
    count = queryset.count()
    if not count:
        return None
    sample = list(
        queryset.order_by(sample_field).values_list(sample_field, flat=True)[
            :SAMPLE_SIZE
        ]
    )
    return Violation(invariant, description, count, sample)


def _lots_with_ledger_sum():
    return Lot.objects.annotate(ledger_sum=Coalesce(Sum("entries__amount"), Value(0)))


def _not_covering_study(scope_field: str, study_field: str) -> Q:
    """Rows whose ``scope_field`` scope does not cover ``study_field``'s type (P21)."""
    return Q(
        **{scope_field: StudyScope.EXTERNAL_ONLY, f"{study_field}__isnull": False}
    ) & ~Q(**{f"{study_field}__study_type_id": StudyType.EXTERNAL_ID}) | Q(
        **{
            scope_field: StudyScope.INTERNAL_ONLY,
            f"{study_field}__study_type_id": StudyType.EXTERNAL_ID,
        }
    )


def studies_missing_a_credit():
    """Studies submitted since the cutover that hold no live assignment (invariant 10).

    The cutover is ACCOUNTING_CHARGING_STARTS_AT, when charging starts and the credit gate
    turns itself on. A study counts as submitted after it when its latest submission is at
    or after it; one last submitted before it is exempt, since it never went through the
    gate. Before the cutover, no study qualifies.
    """
    starts_at = settings.ACCOUNTING_CHARGING_STARTS_AT
    last_submitted = Subquery(
        StudyLog.objects.filter(study=OuterRef("pk"), action="submitted")
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    live = StudyCreditAssignment.objects.filter(
        study=OuterRef("pk"), status__in=LIVE_STATUSES
    )
    return (
        Study.objects.filter(state__in=STATES_HOLDING_A_CREDIT)
        .annotate(last_submitted=last_submitted)
        .filter(last_submitted__gte=starts_at)
        .exclude(Exists(live))
    )


def studies_approved_without_spending_a_credit():
    """Studies approved since the cutover that hold no SPENT credit (invariant 10).

    Approval spends the study's credit, and nothing gives back a spent one, so this holds in
    every state, archived included.

    A study last approved before the cutover is not checked here: it takes its credit in the
    cutover sweep if it is active then, or else the next time it starts, so until then it can
    rightly hold none. active_studies_missing_a_credit covers it while it is active.
    """
    last_approved = Subquery(
        StudyLog.objects.filter(study=OuterRef("pk"), action="approved")
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    spent = StudyCreditAssignment.objects.filter(
        study=OuterRef("pk"), status=AssignmentStatus.SPENT
    )
    return (
        Study.objects.annotate(last_approved=last_approved)
        .filter(last_approved__gte=settings.ACCOUNTING_CHARGING_STARTS_AT)
        .exclude(Exists(spent))
    )


def active_studies_missing_a_credit():
    """Active studies that hold no live assignment once the cutover sweep has run
    (invariant 10, decision 2026-12-21).

    From the cutover every study needs a credit to run, however long ago it was submitted:
    the sweep on the cutover's first night gives each active study one or pauses it, and
    activation takes one for a study approved before the cutover. Before the end of that
    first day, no study qualifies. Studies with no lab are counted too, though the sweep
    leaves them alone, since nothing pays for them.
    """
    if timezone.now() < settings.ACCOUNTING_CHARGING_STARTS_AT + timedelta(days=1):
        return Study.objects.none()
    live = StudyCreditAssignment.objects.filter(
        study=OuterRef("pk"), status__in=LIVE_STATUSES
    )
    return Study.objects.filter(state="active").exclude(Exists(live))


def study_credit_checks():
    """The study-credit checks shared by check_ledger and audit_study_credits."""
    minted_allowances = Subquery(
        Lot.objects.filter(
            study=OuterRef("study"),
            grant_type=GrantType.STUDY_ALLOWANCE,
            entries__entry_type=EntryType.GRANT,
        )
        .values("study")
        .annotate(n=Count("pk", distinct=True))
        .values("n"),
        output_field=IntegerField(),
    )
    return [
        (
            10,
            "study(ies) with more than one live credit assignment",
            Study.objects.annotate(
                live=Count(
                    "credit_assignments",
                    filter=Q(credit_assignments__status__in=LIVE_STATUSES),
                )
            ).filter(live__gt=1),
            "id",
        ),
        (
            10,
            "study(ies) submitted since the cutover with no live credit assignment",
            studies_missing_a_credit(),
            "id",
        ),
        (
            10,
            "study(ies) approved since the cutover with no spent credit assignment",
            studies_approved_without_spending_a_credit(),
            "id",
        ),
        (
            10,
            "active study(ies) with no live credit assignment since the cutover sweep",
            active_studies_missing_a_credit(),
            "id",
        ),
        (
            11,
            "spent credit assignment(s) whose study allowance is missing, duplicated or "
            "the wrong size",
            StudyCreditAssignment.objects.filter(
                lot__isnull=False,
                status=AssignmentStatus.SPENT,
                points_per_credit__gt=0,
            )
            .annotate(minted=Coalesce(minted_allowances, Value(0)))
            .filter(
                Q(allowance__isnull=True)
                | ~Q(allowance__study=F("study"))
                | ~Q(allowance__grant_type=GrantType.STUDY_ALLOWANCE)
                | ~Q(allowance__amount_granted=F("points_per_credit"))
                | ~Q(minted=1)
            ),
            "id",
        ),
        (
            11,
            "zero-point spent credit assignment(s) with an allowance",
            StudyCreditAssignment.objects.filter(
                status=AssignmentStatus.SPENT,
                points_per_credit=0,
                allowance__isnull=False,
            ),
            "id",
        ),
        (
            LOT_SET,
            "credit assignment(s) with no credit lot",
            StudyCreditAssignment.objects.filter(lot__isnull=True),
            "id",
        ),
    ]


def check_invariants() -> list[Violation]:
    latest_balance = Subquery(
        LedgerEntry.objects.filter(lot=OuterRef("pk"))
        .order_by("-id")
        .values("lot_balance_after")[:1]
    )
    checks = [
        (
            1,
            "lot(s) whose amount_remaining differs from the ledger sum",
            _lots_with_ledger_sum().exclude(amount_remaining=F("ledger_sum")),
            "id",
        ),
        (
            2,
            "lot(s) whose ledger sum differs from the lot_balance_after of the latest row",
            _lots_with_ledger_sum()
            .annotate(latest_balance=latest_balance)
            .filter(latest_balance__isnull=False)
            .exclude(ledger_sum=F("latest_balance")),
            "id",
        ),
        (
            # Only an unlimited lot that has admitted no study has no rows (P26).
            2,
            "lot(s) with no ledger rows that are not an empty unlimited credit lot",
            Lot.objects.filter(entries__isnull=True).exclude(
                is_unlimited=True, amount_remaining=0
            ),
            "id",
        ),
        (
            3,
            "non-deficit lot(s) with a negative balance",
            Lot.objects.exclude(grant_type=GrantType.DEFICIT)
            .exclude(is_unlimited=True)
            .filter(amount_remaining__lt=0),
            "id",
        ),
        (
            5,
            "ledger row(s) with a zero amount",
            LedgerEntry.objects.filter(amount=0),
            "id",
        ),
        (
            6,
            "ledger row(s) whose sign contradicts the entry type",
            LedgerEntry.objects.filter(
                Q(
                    entry_type__in=[EntryType.CONSUME, EntryType.EXPIRE],
                    amount__gte=0,
                )
                | Q(entry_type__in=[EntryType.GRANT, EntryType.RELEASE], amount__lte=0)
            ),
            "id",
        ),
        (
            7,
            "ledger row(s) whose unit differs from their lot's unit",
            LedgerEntry.objects.exclude(unit=F("lot__unit")),
            "id",
        ),
        (
            8,
            "study-credit lot(s) assigned to a study",
            Lot.objects.filter(unit=Unit.STUDY_CREDIT, study__isnull=False),
            "id",
        ),
        (
            8,
            "study-allowance lot(s) not assigned to a study",
            Lot.objects.filter(
                grant_type=GrantType.STUDY_ALLOWANCE, study__isnull=True
            ),
            "id",
        ),
        (
            17,
            "lot(s) whose study scope does not cover their study's type",
            Lot.objects.filter(_not_covering_study("study_scope", "study")),
            "id",
        ),
        (
            17,
            "credit assignment(s) whose credit lot's scope does not cover the study",
            StudyCreditAssignment.objects.filter(
                _not_covering_study("lot__study_scope", "study")
            ),
            "id",
        ),
        (
            14,
            "ledger row(s) whose lab differs from their lot's lab",
            LedgerEntry.objects.exclude(lab=F("lot__lab")),
            "id",
        ),
        (
            # expire_lot writes the EXPIRE row and stamps expired_at in one transaction, so
            # an expired lot never has anything left to spend (D4).
            EXPIRY,
            "expired lot(s) that still hold a positive balance",
            Lot.objects.filter(expired_at__isnull=False, amount_remaining__gt=0),
            "id",
        ),
        (
            16,
            "transfer group(s) that mix entry types, labs or units, or do not sum to zero",
            LedgerEntry.objects.filter(
                group_id__in=LedgerEntry.objects.filter(
                    entry_type=EntryType.TRANSFER
                ).values("group_id")
            )
            .values("group_id")
            .annotate(
                total=Sum("amount"),
                labs=Count("lab", distinct=True),
                units=Count("unit", distinct=True),
                others=Count("id", filter=~Q(entry_type=EntryType.TRANSFER)),
            )
            .filter(Q(labs__gt=1) | Q(units__gt=1) | Q(others__gt=0) | ~Q(total=0)),
            "group_id",
        ),
        (
            19,
            "unlimited credit lot(s) of the wrong shape",
            Lot.objects.filter(is_unlimited=True).exclude(
                Q(
                    unit=Unit.STUDY_CREDIT,
                    amount_granted=0,
                    points_per_credit=0,
                    expires_at__isnull=False,
                )
                & ~Q(grant_type__in=sorted(UNLIMITED_REFUSED_GRANT_TYPES))
            ),
            "id",
        ),
        (
            19,
            "ledger row(s) on an unlimited credit lot other than a CONSUME of -1 or a "
            "RELEASE of +1 for a study",
            LedgerEntry.objects.filter(lot__is_unlimited=True).exclude(
                Q(entry_type=EntryType.CONSUME, amount=-1, study__isnull=False)
                | Q(entry_type=EntryType.RELEASE, amount=1, study__isnull=False)
            ),
            "id",
        ),
        (
            19,
            "unlimited credit lot(s) whose balance is not minus their live assignments",
            Lot.objects.filter(is_unlimited=True)
            .annotate(
                live=Count(
                    "credit_assignments",
                    filter=Q(credit_assignments__status__in=LIVE_STATUSES),
                )
            )
            .exclude(amount_remaining=-F("live")),
            "id",
        ),
        *study_credit_checks(),
    ]
    return run_checks(checks)


def run_checks(checks) -> list[Violation]:
    """Each (invariant, description, queryset, sample field) check that finds rows."""
    violations = []
    for invariant, description, queryset, sample_field in checks:
        violation = _violation(invariant, description, queryset, sample_field)
        if violation:
            violations.append(violation)
    return violations
