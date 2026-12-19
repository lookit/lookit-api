import uuid
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from django_dynamic_fixture import G
from parameterized import parameterized

from accounting import services
from accounting.invariants import check_invariants
from accounting.models import EntryType, GrantType, LedgerEntry, Lot, Unit
from accounting.tests import make_deficit, make_lab, make_study
from accounts.models import User


class CorrectLotTestCase(TestCase):
    """correct_lot, the manual correction of one lot (P20), without a response."""

    def setUp(self):
        self.lab = make_lab()
        self.study = make_study(self.lab)
        self.other_study = make_study(self.lab)
        self.actor = G(User, is_staff=True)
        self.pool = services.grant(self.lab, 100, Unit.POINT, GrantType.REFERRAL_BONUS)
        self.allowance = services.grant(
            self.lab, 50, Unit.POINT, GrantType.STUDY_ALLOWANCE, study=self.study
        )

    def adjustments(self):
        return LedgerEntry.objects.filter(entry_type=EntryType.ADJUSTMENT)

    def test_removes_points_with_reason_and_actor_on_the_row(self):
        before = timezone.now()
        entry = services.correct_lot(
            self.pool, -30, reason="  Granted to the wrong lab  ", actor=self.actor
        )

        self.assertEqual(entry.entry_type, EntryType.ADJUSTMENT)
        self.assertEqual(entry.amount, -30)
        self.assertEqual(entry.lot, self.pool)
        self.assertEqual(entry.lab, self.lab)
        self.assertEqual(entry.unit, Unit.POINT)
        self.assertEqual(entry.memo, "Granted to the wrong lab")
        self.assertEqual(entry.created_by, self.actor)
        self.assertIsNone(entry.study)
        self.assertIsNone(entry.response)
        self.assertEqual(entry.lot_balance_after, 70)
        self.assertGreaterEqual(entry.effective_at, before)
        self.assertEqual(self.pool.amount_remaining, 70)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_remaining, 70)
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT), 120)
        self.assertEqual(check_invariants(), [])

    def test_restores_up_to_amount_granted(self):
        services.correct_lot(
            self.pool, -30, reason="Invalid referral", actor=self.actor
        )
        entry = services.correct_lot(
            self.pool, 30, reason="Referral was valid after all", actor=self.actor
        )
        self.assertEqual(entry.amount, 30)
        self.assertEqual(entry.lot_balance_after, 100)
        self.assertEqual(self.pool.amount_remaining, 100)
        self.assertEqual(check_invariants(), [])

    def test_corrects_study_credits(self):
        credits = services.grant(
            self.lab,
            3,
            Unit.STUDY_CREDIT,
            GrantType.COMPLIMENTARY,
            points_per_credit=200,
        )
        entry = services.correct_lot(
            credits, -3, reason="Wrong lab", actor=self.actor, study=self.study
        )
        self.assertEqual(entry.unit, Unit.STUDY_CREDIT)
        self.assertEqual(entry.study, self.study)
        self.assertEqual(services.lab_balance(self.lab, Unit.STUDY_CREDIT), 0)
        self.assertEqual(check_invariants(), [])

    def test_works_from_the_locked_balance_not_a_stale_copy(self):
        stale = Lot.objects.get(pk=self.pool.pk)
        services.correct_lot(self.pool, -60, reason="First", actor=self.actor)
        # The stale copy still says 100, but only 40 are left.
        with self.assertRaisesRegex(ValueError, "at most 40 can be removed"):
            services.correct_lot(stale, -50, reason="Second", actor=self.actor)
        entry = services.correct_lot(stale, -40, reason="Second", actor=self.actor)
        self.assertEqual(entry.lot_balance_after, 0)
        self.assertEqual(check_invariants(), [])

    def write_row_outside_services(self, lot, amount):
        """A row that bypasses services, so the lot's cache does not count it."""
        LedgerEntry.objects.create(
            lab=lot.lab,
            lot=lot,
            unit=lot.unit,
            amount=amount,
            entry_type=EntryType.ADJUSTMENT,
            group_id=uuid.uuid4(),
            effective_at=timezone.now(),
            lot_balance_after=services.lot_ledger_sum(lot) + amount,
        )

    def test_starts_from_the_ledger_sum_when_the_cache_has_drifted(self):
        Lot.objects.filter(pk=self.pool.pk).update(amount_remaining=55)
        # The cache says 55, but the ledger says 100, so 80 can be removed.
        entry = services.correct_lot(self.pool, -80, reason="Typo", actor=self.actor)
        self.assertEqual(entry.lot_balance_after, 20)
        self.assertEqual(self.pool.amount_remaining, 20)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_remaining, 20)
        self.assertEqual(check_invariants(), [])

    def test_brings_a_ledger_sum_above_amount_granted_back_into_range(self):
        self.write_row_outside_services(self.pool, 25)
        self.assertNotEqual(check_invariants(), [])
        for amount in (-10, 5, -126):
            with self.assertRaisesRegex(
                ValueError,
                "add up to 125, outside the 0 to 100 it can hold.* from -125 to -25",
            ):
                services.correct_lot(
                    self.pool, amount, reason="Bad row", actor=self.actor
                )
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_remaining, 100)

        entry = services.correct_lot(self.pool, -25, reason="Bad row", actor=self.actor)
        self.assertEqual(entry.lot_balance_after, 100)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_remaining, 100)
        self.assertEqual(check_invariants(), [])

    def test_brings_a_ledger_sum_below_zero_back_into_range(self):
        self.write_row_outside_services(self.pool, -120)
        for amount in (10, 121, -1):
            with self.assertRaisesRegex(
                ValueError, "add up to -20, outside the 0 to 100.* from 20 to 120"
            ):
                services.correct_lot(
                    self.pool, amount, reason="Double charge", actor=self.actor
                )

        entry = services.correct_lot(
            self.pool, 20, reason="Double charge", actor=self.actor
        )
        self.assertEqual(entry.lot_balance_after, 0)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_remaining, 0)
        self.assertEqual(check_invariants(), [])

    def test_correction_to_a_future_lot_is_not_counted_before_it(self):
        now = timezone.now()
        future = services.grant(
            self.lab,
            300,
            Unit.POINT,
            GrantType.COMPLIMENTARY,
            granted_at=now + timedelta(days=31),
        )
        entry = services.correct_lot(
            future, -100, reason="Fee waiver was 200", actor=self.actor
        )
        self.assertEqual(entry.effective_at, future.granted_at)
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT, at=now), 150)
        self.assertEqual(
            services.lab_balance(self.lab, Unit.POINT, at=future.granted_at), 350
        )
        self.assertEqual(check_invariants(), [])

    # Study rules
    def test_study_defaults_to_a_study_scoped_lots_study(self):
        entry = services.correct_lot(
            self.allowance, -10, reason="Over-assigned", actor=self.actor
        )
        self.assertEqual(entry.study, self.study)
        entry = services.correct_lot(
            self.allowance,
            -10,
            reason="Over-assigned",
            actor=self.actor,
            study=self.study,
        )
        self.assertEqual(entry.study, self.study)

    def test_a_lab_level_lot_may_name_a_study_of_its_lab(self):
        entry = services.correct_lot(
            self.pool,
            -10,
            reason="Bonus for this study",
            actor=self.actor,
            study=self.study,
        )
        self.assertEqual(entry.study, self.study)

    def test_refuses_another_study_on_a_study_scoped_lot(self):
        with self.assertRaisesRegex(ValueError, "only name that study"):
            services.correct_lot(
                self.allowance,
                -10,
                reason="Wrong study",
                actor=self.actor,
                study=self.other_study,
            )
        self.assertFalse(self.adjustments().exists())

    def test_refuses_a_study_from_another_lab(self):
        foreign_study = make_study(make_lab())
        with self.assertRaisesRegex(ValueError, "must belong to the lot's lab"):
            services.correct_lot(
                self.pool,
                -10,
                reason="Wrong lab",
                actor=self.actor,
                study=foreign_study,
            )
        self.assertFalse(self.adjustments().exists())

    # Refusals: each writes nothing and leaves the balance alone.
    @parameterized.expand(
        [
            ("zero", 0, "Typo", "non-zero whole number"),
            ("fraction", 1.5, "Typo", "non-zero whole number"),
            ("bool", True, "Typo", "non-zero whole number"),
            ("empty_reason", -1, "", "needs a reason"),
            ("blank_reason", -1, "   ", "needs a reason"),
            ("none_reason", -1, None, "needs a reason"),
            ("below_zero", -101, "Too much", "at most 100 can be removed"),
            ("above_granted", 1, "Too much", "at most 0 can be restored"),
        ]
    )
    def test_refuses(self, _name, amount, reason, message):
        with self.assertRaisesRegex(ValueError, message):
            services.correct_lot(self.pool, amount, reason=reason, actor=self.actor)
        self.assertFalse(self.adjustments().exists())
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_remaining, 100)

    @parameterized.expand(
        [
            ("membership", GrantType.MEMBERSHIP, Unit.POINT, None, "Membership"),
            (
                "license",
                GrantType.STUDY_LICENSE,
                Unit.STUDY_CREDIT,
                200,
                "Single-study license",
            ),
            ("top_up", GrantType.TOP_UP, Unit.POINT, None, "Top-up"),
        ]
    )
    def test_a_paid_grants_shortfall_is_a_lot_of_its_own_type(
        self, _name, grant_type, unit, points_per_credit, label
    ):
        # So that Stage 3 can link it to the same purchase (P20).
        lot = services.grant(
            self.lab, 1, unit, grant_type, points_per_credit=points_per_credit
        )
        with self.assertRaisesRegex(
            ValueError,
            f"To add more, grant a new {label} lot with the same terms, so it can be "
            "linked to the same purchase.",
        ):
            services.correct_lot(lot, 1, reason="Granted too small", actor=self.actor)
        self.assertFalse(self.adjustments().exists())

    def test_any_other_shortfall_is_an_adjustment_lot(self):
        with self.assertRaisesRegex(
            ValueError, r"To add more, grant a new Adjustment lot\.$"
        ):
            services.correct_lot(self.pool, 1, reason="Too small", actor=self.actor)

    def test_refuses_without_an_actor(self):
        with self.assertRaisesRegex(ValueError, "staff member"):
            services.correct_lot(self.pool, -1, reason="Typo", actor=None)
        self.assertFalse(self.adjustments().exists())

    def test_refuses_a_deficit_lot(self):
        deficit = make_deficit(self.lab, Unit.POINT, 5)
        for amount in (5, -1):
            with self.assertRaisesRegex(ValueError, "deficit lot cannot be corrected"):
                services.correct_lot(
                    deficit, amount, reason="Forgive", actor=self.actor
                )
        self.assertFalse(self.adjustments().exists())

    def test_refuses_an_expired_lot(self):
        now = timezone.now()
        lapsed = services.grant(
            self.lab,
            10,
            Unit.POINT,
            GrantType.TOP_UP,
            granted_at=now - timedelta(days=30),
            expires_at=now - timedelta(days=1),
        )
        # Lapsed but not yet expired by the nightly job.
        with self.assertRaisesRegex(
            ValueError,
            "has expired, so it cannot be corrected. Instead, grant a new Top-up lot, "
            "so it can be linked",
        ):
            services.correct_lot(lapsed, -5, reason="Wrong lab", actor=self.actor)

        services.expire_lot(lapsed)
        for amount in (5, -1):
            with self.assertRaisesRegex(ValueError, "has expired"):
                services.correct_lot(lapsed, amount, reason="Restore", actor=self.actor)
        self.assertFalse(self.adjustments().exists())
        self.assertEqual(check_invariants(), [])
