"""Points and study-credit accounting: lots and ledger models.

Two units share one set of tables, so every aggregate over
these models must filter on ``unit``.
"""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

# Foreign key targets, named as strings so that this module doesn't import studies.models.
LAB_MODEL = "studies.Lab"
STUDY_MODEL = "studies.Study"


class Unit(models.TextChoices):
    POINT = "POINT", "Point"
    STUDY_CREDIT = "STUDY_CREDIT", "Study credit"


class GrantType(models.TextChoices):
    """These are the allowable types of 'grants' (lots of one or more points/credits).

    This is used to track the different sources of points/credits and handle them
    differently when necessary. For instance, they may have different expiration dates, or
    if the grant type is 'study allowance', then the points must be linked to a specific study.
    The 'deficit' type is created on demand when a lab overdraws (it cannot actually be
    'granted' by an admin).

    The paid types are 'membership', 'single-study license' (the study credits a lab buys
    without a membership) and 'top-up' (extra points bought on top of a membership or a
    single-study license). A license is always study credits and a top-up is always points.
    """

    MEMBERSHIP = "MEMBERSHIP", "Membership"
    STUDY_LICENSE = "STUDY_LICENSE", "Single-study license"
    TOP_UP = "TOP_UP", "Top-up"
    REFERRAL_BONUS = "REFERRAL_BONUS", "Referral bonus"
    PROMOTIONAL = "PROMOTIONAL", "Promotional"
    COMPLIMENTARY = "COMPLIMENTARY", "Complimentary"
    ADJUSTMENT = "ADJUSTMENT", "Adjustment"
    STUDY_ALLOWANCE = "STUDY_ALLOWANCE", "Study allowance"
    DEFICIT = "DEFICIT", "Deficit"


# The grant types a lab pays for (P9). Stage 3 links every lot of these types to its purchase
# or membership term, and a shortfall on one is granted with the same type (P20).
PAID_GRANT_TYPES = frozenset(
    {GrantType.MEMBERSHIP, GrantType.STUDY_LICENSE, GrantType.TOP_UP}
)

# The grant types an unlimited credit lot can never have (P26, invariant 19): a deficit is
# never granted, a single-study license is for one study, and a top-up is always points.
UNLIMITED_REFUSED_GRANT_TYPES = frozenset(
    {GrantType.DEFICIT, GrantType.STUDY_LICENSE, GrantType.TOP_UP}
)


class StudyScope(models.TextChoices):
    """Which types of study a lot may be spent on.

    This is separate from the unit (what the lot holds) and the grant type (how the lab
    came to hold it). Study type is fixed once a study is created, so a lot's scope can
    only be broken by planting it on the wrong study, which Lot.clean() and check_ledger
    (invariant 17) catch.
    """

    ANY = "ANY", "Any study"
    INTERNAL_ONLY = "INTERNAL_ONLY", "Internal studies only"
    EXTERNAL_ONLY = "EXTERNAL_ONLY", "External studies only"

    @classmethod
    def covering(cls, study) -> list[str]:
        """The scopes whose lots may be spent on ``study``, narrowest first."""
        if study.study_type.is_external:
            return [cls.EXTERNAL_ONLY, cls.ANY]
        return [cls.INTERNAL_ONLY, cls.ANY]


class EntryType(models.TextChoices):
    """Reason for a change to a point/credit balance in the ledger.

    Grant = Awarded (positive).
    Consume = Used (negative).
    Release = Value that was consumed goes back into the lot (positive).
    Expire = No longer usable due to expiration (negative).
    Adjustment = Corrections/changes that aren't a grant, charge, release, expiry or transfer.
      These can move in either direction, e.g. grant pays off deficit = positive;
      fixing a charge after response has settled = either.
    Transfer = Moves points from unassigned to a specific study.
      Operates in pairs (shared group_id), amount in both directions that add up to 0.
    """

    GRANT = "GRANT", "Grant"
    CONSUME = "CONSUME", "Consume"
    RELEASE = "RELEASE", "Release"
    EXPIRE = "EXPIRE", "Expire"
    ADJUSTMENT = "ADJUSTMENT", "Adjustment"
    TRANSFER = "TRANSFER", "Transfer"


class LedgerImmutableError(Exception):
    """Raised on any attempt to modify or delete a LedgerEntry."""


class Lot(models.Model):
    """A lot is one grant to one lab in one unit.

    ``amount_remaining`` is a cache of the ledger sum for this lot and the row that is
    locked when spending. Only accounting.services should write it.
    """

    # Fields that are fixed at creation. A lot's identity and unit never change.
    # Moving points onto a study is recorded as a TRANSFER to a new lot, not an edit to the lot.
    IMMUTABLE_FIELDS = (
        "lab_id",
        "unit",
        "study_id",
        "grant_type",
        "amount_granted",
        "granted_at",
        "study_scope",
        "points_per_credit",
        "is_unlimited",
    )

    uuid = models.UUIDField(default=uuid.uuid4, unique=True)
    lab = models.ForeignKey(LAB_MODEL, on_delete=models.PROTECT, related_name="lots")
    unit = models.CharField(max_length=16, choices=Unit.choices)
    study = models.ForeignKey(
        STUDY_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="lots",
        help_text="The study this allowance belongs to. This is always empty for study credits, "
        "and empty for points that are not applied to a specific study.",
    )
    grant_type = models.CharField(
        max_length=32,
        choices=GrantType.choices,
        help_text="Anything the lab paid for must be Membership, Single-study license "
        "(study credits bought without a membership) or Top-up (extra points bought on "
        "top of either): paid grants will be linked to their purchase by grant type, and "
        "the grant type cannot be changed after creation.",
    )
    amount_granted = models.PositiveIntegerField(
        help_text="Cannot be changed after creation."
    )
    amount_remaining = models.IntegerField(
        help_text="Cached balance for this lot based on the ledger sum."
    )
    granted_at = models.DateTimeField(help_text="When the lot becomes spendable.")
    expires_at = models.DateTimeField(
        null=True, blank=True, help_text="Leave empty for a lot that never expires."
    )
    expired_at = models.DateTimeField(null=True, blank=True)
    consumption_priority = models.IntegerField(
        default=0,
        help_text="Lower priority is spent first. When lots have the same consumption priority value, the lot with the soonest expiry will be spent first.",
    )
    study_scope = models.CharField(
        max_length=16,
        choices=StudyScope.choices,
        default=StudyScope.ANY,
        help_text="Which types of study this lot may be spent on. Cannot be changed after "
        "creation.",
    )
    points_per_credit = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Study credits only, and required for them: the points each credit in "
        "this lot gives a study when it is approved (200 for a single internal study "
        "license, 100 for a single external study license). Cannot be changed after "
        "creation.",
    )
    is_unlimited = models.BooleanField(
        default=False,
        help_text="Study credits only: an unlimited credit lot, which admits any number of "
        "studies its scope covers until it expires. It holds no amount and mints no "
        "points. Cannot be changed after creation.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    modified_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=("lab", "unit", "expires_at")),
            models.Index(fields=("study", "unit")),
            models.Index(fields=("lab", "grant_type")),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(unit__in=Unit.values),
                name="accounting_lot_unit_valid",
            ),
            models.CheckConstraint(
                condition=Q(amount_remaining__lte=models.F("amount_granted")),
                name="accounting_lot_remaining_lte_granted",
            ),
            models.CheckConstraint(
                condition=Q(expires_at__isnull=True)
                | Q(expires_at__gt=models.F("granted_at")),
                name="accounting_lot_expires_after_granted",
            ),
            # An unlimited credit lot's balance is minus the studies it holds (P26), so it
            # is the only lot other than a deficit allowed below zero (invariant 3).
            models.CheckConstraint(
                condition=Q(grant_type=GrantType.DEFICIT)
                | Q(is_unlimited=True)
                | Q(amount_remaining__gte=0),
                name="accounting_lot_non_deficit_not_negative",
            ),
            # Invariant 19: an unlimited lot is study credits, holds no amount, mints no
            # points, always expires, and is never a deficit, a license or a top-up.
            models.CheckConstraint(
                condition=Q(is_unlimited=False)
                | (
                    Q(
                        unit=Unit.STUDY_CREDIT,
                        amount_granted=0,
                        points_per_credit=0,
                        expires_at__isnull=False,
                    )
                    & ~Q(grant_type__in=sorted(UNLIMITED_REFUSED_GRANT_TYPES))
                ),
                name="accounting_lot_unlimited_shape",
            ),
            models.CheckConstraint(
                condition=~Q(unit=Unit.STUDY_CREDIT) | Q(study__isnull=True),
                name="accounting_lot_credit_has_no_study",
            ),
            models.CheckConstraint(
                condition=Q(study_scope__in=StudyScope.values),
                name="accounting_lot_study_scope_valid",
            ),
            # A credit lot says how many points each credit mints; a point lot never does.
            # The credit deficit lot has none: it records credits used before they were
            # paid for and never mints an allowance.
            models.CheckConstraint(
                condition=(
                    Q(unit=Unit.STUDY_CREDIT, points_per_credit__isnull=False)
                    & ~Q(grant_type=GrantType.DEFICIT)
                )
                | Q(
                    unit=Unit.STUDY_CREDIT,
                    grant_type=GrantType.DEFICIT,
                    points_per_credit__isnull=True,
                )
                | Q(unit=Unit.POINT, points_per_credit__isnull=True),
                name="accounting_lot_points_per_credit_for_credits",
            ),
            models.UniqueConstraint(
                fields=("lab", "unit"),
                condition=Q(grant_type=GrantType.DEFICIT, study__isnull=True),
                name="accounting_lot_one_lab_deficit_per_unit",
            ),
            models.UniqueConstraint(
                fields=("study",),
                condition=Q(grant_type=GrantType.DEFICIT, study__isnull=False),
                name="accounting_lot_one_study_deficit",
            ),
            # Target of the composite foreign key from LedgerEntry(lot_id, lab_id, unit)
            # This is used to check that a ledger entry's unit and lab matches its lot's
            # unit and lab (see migration 0002).
            models.UniqueConstraint(
                fields=("id", "lab", "unit"),
                name="accounting_lot_id_lab_unit_uniq",
            ),
        ]

    def __str__(self):
        scope = f" for study {self.study_id}" if self.study_id else ""
        amount = "unlimited" if self.is_unlimited else self.amount_granted
        return (
            f"{self.get_grant_type_display()} {amount} "
            f"{self.get_unit_display().lower()}(s){scope} ({self.uuid})"
        )

    def clean(self):
        errors = {
            **self._amount_errors(),
            **self._grant_type_errors(),
            **self._study_errors(),
            **self._points_per_credit_errors(),
            **self._date_errors(),
            **self._unlimited_errors(),
        }
        if errors:
            raise ValidationError(errors)

    def _amount_errors(self):
        if (
            self.grant_type != GrantType.DEFICIT
            and not self.is_unlimited
            and self.amount_granted is not None
            and self.amount_granted <= 0
        ):
            return {"amount_granted": "A grant must be for at least one unit."}
        return {}

    def _unlimited_errors(self):
        # Invariant 19, which the accounting_lot_unlimited_shape constraint also enforces.
        if not self.is_unlimited:
            return {}
        errors = {}
        if self.unit != Unit.STUDY_CREDIT:
            errors["unit"] = "An unlimited lot must be study credits."
        if self.amount_granted:
            errors["amount_granted"] = (
                "An unlimited lot holds no amount: it admits any number of studies until "
                "it expires."
            )
        if self.points_per_credit:
            errors["points_per_credit"] = (
                "An unlimited lot mints no points, so its points per credit must be 0."
            )
        if self.expires_at is None:
            errors["expires_at"] = "An unlimited lot must have an expiry date."
        if self.grant_type in UNLIMITED_REFUSED_GRANT_TYPES:
            errors["grant_type"] = (
                "An unlimited lot cannot be a deficit, a single-study license or a top-up."
            )
        return errors

    def _grant_type_errors(self):
        # A license is credits and a top-up is points (P9). Checked for new lots only, so
        # a lot granted before this rule existed can still be edited.
        if not self._state.adding or not self.unit:
            return {}
        if (
            self.grant_type == GrantType.STUDY_LICENSE
            and self.unit != Unit.STUDY_CREDIT
        ):
            message = (
                "A single-study license is study credits. Extra points bought on top "
                "of a license are a Top-up."
            )
        elif self.grant_type == GrantType.TOP_UP and self.unit != Unit.POINT:
            message = (
                "A top-up is points. Study credits bought without a membership are a "
                "Single-study license."
            )
        else:
            return {}
        return {"grant_type": message}

    def _study_errors(self):
        # Later checks on the same field replace earlier ones, so the last is shown.
        errors = {}
        if self.unit == Unit.STUDY_CREDIT and self.study_id is not None:
            errors["study"] = (
                "Study credits are held by the lab and cannot belong to a specific study."
            )
        if self.grant_type == GrantType.STUDY_ALLOWANCE and self.study_id is None:
            errors["study"] = "A study allowance must belong to a specific study."
        if (
            self.study_id is not None
            and self.study_scope in StudyScope.values
            and self.study_scope not in StudyScope.covering(self.study)
        ):
            errors["study_scope"] = (
                f"{self.get_study_scope_display()} cannot belong to "
                f"{'an external' if self.study.study_type.is_external else 'an internal'} study."
            )
        if (
            self.study_id is not None
            and self.lab_id is not None
            and self.study.lab_id != self.lab_id
        ):
            errors["study"] = "The specified study belongs to a different lab."
        return errors

    def _points_per_credit_errors(self):
        if self.unit == Unit.POINT and self.points_per_credit is not None:
            return {
                "points_per_credit": "Points per credit only applies to study credits."
            }
        if (
            self.unit == Unit.STUDY_CREDIT
            and self.grant_type != GrantType.DEFICIT
            and self.points_per_credit is None
        ):
            return {
                "points_per_credit": "Enter how many points each credit gives a study."
            }
        return {}

    def _date_errors(self):
        if (
            self.expires_at is not None
            and self.granted_at is not None
            and self.expires_at <= self.granted_at
        ):
            return {"expires_at": "Expiry must be after the grant date."}
        return {}

    def save(self, *args, **kwargs):
        if not self._state.adding and self.pk is not None:
            original = (
                type(self)
                .objects.filter(pk=self.pk)
                .values(*self.IMMUTABLE_FIELDS)
                .first()
            )
            if original is not None:
                changed = [
                    f for f in self.IMMUTABLE_FIELDS if getattr(self, f) != original[f]
                ]
                if changed:
                    raise ValueError(
                        f"Cannot change {', '.join(changed)} on an existing lot."
                    )
        super().save(*args, **kwargs)


class LedgerEntry(models.Model):
    """A ledger entry records one signed movement against one lot.

    This is append only. Rows must be written through accounting.services,
    which sets ``unit``, ``lab`` and ``lot_balance_after`` from the locked lot.
    """

    uuid = models.UUIDField(default=uuid.uuid4, unique=True)
    lab = models.ForeignKey(
        LAB_MODEL, on_delete=models.PROTECT, related_name="ledger_entries"
    )
    lot = models.ForeignKey(Lot, on_delete=models.PROTECT, related_name="entries")
    unit = models.CharField(max_length=16, choices=Unit.choices)
    amount = models.IntegerField()
    entry_type = models.CharField(max_length=16, choices=EntryType.choices)
    lot_balance_after = models.IntegerField()
    response = models.ForeignKey(
        "studies.Response",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="ledger_entries",
    )
    study = models.ForeignKey(
        STUDY_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    unit_cost = models.IntegerField(null=True, blank=True)
    group_id = models.UUIDField(db_index=True)
    reverses = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reversed_by",
    )
    effective_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    memo = models.TextField(blank=True)

    class Meta:
        verbose_name_plural = "ledger entries"
        indexes = [
            models.Index(fields=("lab", "unit", "effective_at")),
            models.Index(fields=("lot", "id")),
            models.Index(fields=("response",)),
            models.Index(fields=("study", "effective_at")),
            models.Index(fields=("entry_type", "effective_at")),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(unit__in=Unit.values),
                name="accounting_ledgerentry_unit_valid",
            ),
            models.CheckConstraint(
                condition=~Q(amount=0),
                name="accounting_ledgerentry_amount_nonzero",
            ),
            models.CheckConstraint(
                condition=~Q(entry_type__in=[EntryType.CONSUME, EntryType.EXPIRE])
                | Q(amount__lt=0),
                name="accounting_ledgerentry_debit_negative",
            ),
            models.CheckConstraint(
                condition=~Q(entry_type__in=[EntryType.GRANT, EntryType.RELEASE])
                | Q(amount__gt=0),
                name="accounting_ledgerentry_credit_positive",
            ),
        ]

    def __str__(self):
        return f"{self.entry_type} {self.amount:+d} {self.unit} on lot {self.lot_id}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise LedgerImmutableError(
                "Ledger rows cannot be modified. Write a correcting entry instead."
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise LedgerImmutableError(
            "Ledger rows cannot be deleted. Write a correcting entry instead."
        )


class AssignmentStatus(models.TextChoices):
    """Where a study's credit is in its lifecycle (P14): reserved, then spent or released."""

    RESERVED = "RESERVED", "Reserved"
    SPENT = "SPENT", "Spent"
    RELEASED = "RELEASED", "Released"


class StudyCreditAssignment(models.Model):
    """One study's study credit, and where that study is in its lifecycle (P14).

    Submitting a study reserves a credit for it, approving it spends that credit and
    retracting it (or archiving it before approval) releases it. The ledger records that
    the credit moved; this record says which study it moved for. It is the only mutable
    record in the app, but its money-shaped fields are snapshots, written once.

    Until memberships exist (Stage 3), every assignment is paid by a credit, so ``lot`` is
    always set.
    """

    Status = AssignmentStatus

    uuid = models.UUIDField(default=uuid.uuid4, unique=True)
    study = models.ForeignKey(
        STUDY_MODEL, on_delete=models.PROTECT, related_name="credit_assignments"
    )
    lab = models.ForeignKey(
        LAB_MODEL,
        on_delete=models.PROTECT,
        related_name="credit_assignments",
        help_text="The study's lab when the credit was reserved.",
    )
    lot = models.ForeignKey(
        Lot,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="credit_assignments",
        help_text="The study credit lot the credit came from, finite or unlimited.",
    )
    status = models.CharField(max_length=16, choices=Status.choices)
    points_per_credit = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="The credit lot's points per credit when the credit was reserved: what "
        "the study's allowance will be when it is approved.",
    )
    reserve_entry = models.ForeignKey(
        LedgerEntry,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        help_text="The CONSUME row that reserved the credit.",
    )
    release_entry = models.ForeignKey(
        LedgerEntry,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        help_text="The RELEASE row that returned the credit, once released.",
    )
    allowance = models.ForeignKey(
        Lot,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        help_text="The study allowance minted when the study was approved. A zero-point "
        "credit mints none.",
    )
    reserved_at = models.DateTimeField(null=True, blank=True)
    spent_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    reserved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    released_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        indexes = [
            models.Index(fields=("lot", "status")),
            models.Index(fields=("status", "reserved_at")),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=AssignmentStatus.values),
                name="accounting_assignment_status_valid",
            ),
            # Invariant 10: at most one live assignment per study.
            models.UniqueConstraint(
                fields=("study",),
                condition=~Q(status=AssignmentStatus.RELEASED),
                name="accounting_assignment_one_live_per_study",
            ),
            # Temporary, until Stage 3 adds the membership FK and replaces this with
            # invariant 18's "exactly one of lot and membership".
            models.CheckConstraint(
                condition=Q(lot__isnull=False),
                name="accounting_assignment_lot_set",
            ),
            # A credit assignment snapshots points_per_credit and links its CONSUME row.
            models.CheckConstraint(
                condition=Q(
                    lot__isnull=False,
                    points_per_credit__isnull=False,
                    reserve_entry__isnull=False,
                )
                | Q(
                    lot__isnull=True,
                    points_per_credit__isnull=True,
                    reserve_entry__isnull=True,
                ),
                name="accounting_assignment_credit_fields",
            ),
            # SPENT has spent_at and, for a credit with points to mint, its allowance (P15).
            models.CheckConstraint(
                condition=~Q(status=AssignmentStatus.SPENT)
                | (
                    Q(spent_at__isnull=False)
                    & (
                        Q(lot__isnull=True)
                        | Q(points_per_credit=0)
                        | Q(allowance__isnull=False)
                    )
                ),
                name="accounting_assignment_spent_fields",
            ),
            # Only a spent assignment has an allowance, and a zero-point credit never has one.
            models.CheckConstraint(
                condition=Q(allowance__isnull=True)
                | (Q(status=AssignmentStatus.SPENT) & ~Q(points_per_credit=0)),
                name="accounting_assignment_allowance_when_spent",
            ),
            # RELEASED has released_at and, for a credit, its RELEASE row.
            models.CheckConstraint(
                condition=~Q(status=AssignmentStatus.RELEASED)
                | (
                    Q(released_at__isnull=False)
                    & (Q(lot__isnull=True) | Q(release_entry__isnull=False))
                ),
                name="accounting_assignment_released_fields",
            ),
            models.CheckConstraint(
                condition=Q(release_entry__isnull=True)
                | Q(status=AssignmentStatus.RELEASED),
                name="accounting_assignment_release_entry_when_released",
            ),
        ]

    def __str__(self):
        return f"{self.get_status_display()} credit for study {self.study_id} ({self.uuid})"
