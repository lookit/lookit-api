import uuid
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import TestCase
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from accounting import services
from accounting.invariants import check_invariants
from accounting.models import EntryType, GrantType, LedgerEntry, Lot, Unit
from accounting.tasks import expire_lots
from accounting.tests import make_lab, make_study


def spend(lot, amount):
    """Consume ``amount`` from a lot, standing in for allocation until it exists."""
    services._post(
        lot,
        -amount,
        EntryType.CONSUME,
        group_id=uuid.uuid4(),
        effective_at=timezone.now(),
        study=lot.study,
    )
    lot.refresh_from_db()


class ExpireLotTestCase(TestCase):
    def setUp(self):
        self.lab = make_lab()
        self.now = timezone.now()

    def lapsed_lot(self, amount=10, unit=Unit.POINT, **kwargs):
        if unit == Unit.STUDY_CREDIT:
            kwargs.setdefault("points_per_credit", 200)
        return services.grant(
            self.lab,
            amount,
            unit,
            GrantType.TOP_UP if unit == Unit.POINT else GrantType.COMPLIMENTARY,
            granted_at=self.now - timedelta(days=30),
            expires_at=self.now - timedelta(days=1),
            **kwargs,
        )

    def expire_rows(self, lot):
        return LedgerEntry.objects.filter(lot=lot, entry_type=EntryType.EXPIRE)

    def test_expires_what_remains(self):
        lot = self.lapsed_lot(10)
        spend(lot, 4)

        entry = services.expire_lot(lot)

        self.assertEqual(entry.entry_type, EntryType.EXPIRE)
        self.assertEqual(entry.amount, -6)
        self.assertEqual(entry.lot_balance_after, 0)
        self.assertEqual(entry.lab, self.lab)
        self.assertEqual(entry.unit, Unit.POINT)
        self.assertIsNone(entry.created_by)
        # Written now (P5), not backdated to when the lot lapsed.
        self.assertGreaterEqual(entry.effective_at, self.now)
        self.assertEqual(lot.amount_remaining, 0)
        self.assertEqual(lot.expired_at, entry.effective_at)
        lot.refresh_from_db()
        self.assertEqual(lot.amount_remaining, 0)
        self.assertIsNotNone(lot.expired_at)
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT), 0)
        self.assertEqual(check_invariants(), [])

    def test_is_idempotent(self):
        lot = self.lapsed_lot(10)
        self.assertIsNotNone(services.expire_lot(lot))
        expired_at = lot.expired_at

        self.assertIsNone(services.expire_lot(lot))
        # A stale copy of the lot, read before it expired, writes nothing either.
        stale = Lot.objects.get(pk=lot.pk)
        stale.expired_at, stale.amount_remaining = None, 10
        self.assertIsNone(services.expire_lot(stale))

        self.assertEqual(self.expire_rows(lot).count(), 1)
        lot.refresh_from_db()
        self.assertEqual(lot.expired_at, expired_at)

    def test_expires_the_ledger_sum_when_the_cache_has_drifted(self):
        for cache in (9, 0):
            with self.subTest(cache=cache):
                lot = self.lapsed_lot(10)
                spend(lot, 4)
                Lot.objects.filter(pk=lot.pk).update(amount_remaining=cache)

                entry = services.expire_lot(lot)

                # The ledger says 6 remain, whatever the cache says.
                self.assertEqual(entry.amount, -6)
                self.assertEqual(entry.lot_balance_after, 0)
                self.assertEqual(lot.amount_remaining, 0)
                lot.refresh_from_db()
                self.assertEqual(lot.amount_remaining, 0)
                self.assertIsNotNone(lot.expired_at)
                self.assertEqual(services.lot_ledger_sum(lot), 0)
                self.assertEqual(check_invariants(), [])

    def test_spent_out_lot_writes_nothing(self):
        lot = self.lapsed_lot(10)
        spend(lot, 10)

        self.assertIsNone(services.expire_lot(lot))

        self.assertFalse(self.expire_rows(lot).exists())
        lot.refresh_from_db()
        self.assertIsNone(lot.expired_at)
        self.assertEqual(check_invariants(), [])

    def test_lot_spent_out_by_its_ledger_writes_nothing_whatever_its_cache(self):
        lot = self.lapsed_lot(10)
        spend(lot, 10)
        Lot.objects.filter(pk=lot.pk).update(amount_remaining=3)

        self.assertIsNone(services.expire_lot(lot))

        self.assertFalse(self.expire_rows(lot).exists())
        lot.refresh_from_db()
        self.assertIsNone(lot.expired_at)
        # The drifted cache is left for rebuild_balances to repair.
        self.assertEqual(lot.amount_remaining, 3)

    def test_already_stamped_lot_writes_nothing(self):
        lot = self.lapsed_lot(10)
        Lot.objects.filter(pk=lot.pk).update(expired_at=self.now)
        self.assertIsNone(services.expire_lot(lot))
        self.assertFalse(self.expire_rows(lot).exists())

    def test_lot_that_has_not_lapsed_is_left_alone(self):
        no_expiry = services.grant(self.lab, 10, Unit.POINT, GrantType.TOP_UP)
        not_yet = services.grant(
            self.lab,
            10,
            Unit.POINT,
            GrantType.TOP_UP,
            expires_at=self.now + timedelta(days=1),
        )
        for lot in (no_expiry, not_yet):
            self.assertIsNone(services.expire_lot(lot))
            self.assertFalse(self.expire_rows(lot).exists())
            self.assertIsNone(lot.expired_at)

    def test_expiry_extended_after_selection_is_left_alone(self):
        lot = self.lapsed_lot(10)
        # Staff extend the lot after the nightly job read it but before it is expired.
        Lot.objects.filter(pk=lot.pk).update(expires_at=self.now + timedelta(days=30))
        self.assertIsNone(services.expire_lot(lot))
        self.assertFalse(self.expire_rows(lot).exists())
        self.assertEqual(lot.amount_remaining, 10)

    def test_expires_study_credits_and_study_allowances(self):
        credits = self.lapsed_lot(3, Unit.STUDY_CREDIT)
        study = make_study(self.lab)
        allowance = services.grant(
            self.lab,
            50,
            Unit.POINT,
            GrantType.STUDY_ALLOWANCE,
            study=study,
            granted_at=self.now - timedelta(days=30),
            expires_at=self.now - timedelta(days=1),
        )

        credit_entry = services.expire_lot(credits)
        allowance_entry = services.expire_lot(allowance)

        self.assertEqual(credit_entry.amount, -3)
        self.assertEqual(credit_entry.unit, Unit.STUDY_CREDIT)
        self.assertEqual(allowance_entry.amount, -50)
        self.assertEqual(allowance_entry.study, study)
        self.assertIsNone(credit_entry.study)
        self.assertEqual(services.lab_balance(self.lab, Unit.STUDY_CREDIT), 0)
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT), 0)
        self.assertEqual(check_invariants(), [])

    def test_respects_granted_at(self):
        # A lot for a later period, such as next month of a fee waiver (P26).
        lot = services.grant(
            self.lab,
            10,
            Unit.POINT,
            GrantType.COMPLIMENTARY,
            granted_at=self.now + timedelta(days=31),
            expires_at=self.now + timedelta(days=62),
        )

        # Not expired before it is granted, nor while it is available.
        for days in (0, 40):
            with mock.patch(
                "django.utils.timezone.now",
                return_value=self.now + timedelta(days=days),
            ):
                self.assertEqual(expire_lots(), {"expired": 0, "failed": 0})
                self.assertIsNone(services.expire_lot(lot))
        self.assertFalse(self.expire_rows(lot).exists())

        # Expired once its expires_at has passed, never before its grant.
        with mock.patch(
            "django.utils.timezone.now", return_value=self.now + timedelta(days=63)
        ):
            self.assertEqual(expire_lots(), {"expired": 1, "failed": 0})
        entry = self.expire_rows(lot).get()
        self.assertEqual(entry.amount, -10)
        self.assertGreater(entry.effective_at, lot.granted_at)
        self.assertEqual(check_invariants(), [])


class ExpireLotsTaskTestCase(TestCase):
    def setUp(self):
        self.lab = make_lab()
        self.other_lab = make_lab()
        self.now = timezone.now()
        lapsed = dict(
            granted_at=self.now - timedelta(days=30),
            expires_at=self.now - timedelta(minutes=1),
        )
        self.lapsed_points = services.grant(
            self.lab, 10, Unit.POINT, GrantType.TOP_UP, **lapsed
        )
        self.lapsed_credits = services.grant(
            self.other_lab,
            2,
            Unit.STUDY_CREDIT,
            GrantType.COMPLIMENTARY,
            points_per_credit=100,
            **lapsed,
        )
        self.spent_out = services.grant(
            self.lab, 5, Unit.POINT, GrantType.TOP_UP, **lapsed
        )
        spend(self.spent_out, 5)
        self.current = services.grant(
            self.lab,
            7,
            Unit.POINT,
            GrantType.TOP_UP,
            expires_at=self.now + timedelta(days=1),
        )

    def test_expires_every_lapsed_lot_with_a_balance(self):
        self.assertEqual(expire_lots(), {"expired": 2, "failed": 0})

        expired = LedgerEntry.objects.filter(entry_type=EntryType.EXPIRE)
        self.assertEqual(
            sorted(expired.values_list("lot_id", "amount")),
            sorted([(self.lapsed_points.pk, -10), (self.lapsed_credits.pk, -2)]),
        )
        for lot in (self.lapsed_points, self.lapsed_credits):
            lot.refresh_from_db()
            self.assertIsNotNone(lot.expired_at)
            self.assertEqual(lot.amount_remaining, 0)
        for lot in (self.spent_out, self.current):
            lot.refresh_from_db()
            self.assertIsNone(lot.expired_at)
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT), 7)
        self.assertEqual(check_invariants(), [])

        # Running it again writes nothing.
        self.assertEqual(expire_lots(), {"expired": 0, "failed": 0})
        self.assertEqual(expired.count(), 2)

    def test_selects_lots_by_ledger_sum_not_cache(self):
        # The cache says these lots are empty and full, but their ledgers say otherwise.
        Lot.objects.filter(pk=self.lapsed_points.pk).update(amount_remaining=0)
        Lot.objects.filter(pk=self.spent_out.pk).update(amount_remaining=5)

        self.assertEqual(expire_lots(), {"expired": 2, "failed": 0})

        self.lapsed_points.refresh_from_db()
        self.assertIsNotNone(self.lapsed_points.expired_at)
        self.assertEqual(services.lot_ledger_sum(self.lapsed_points), 0)
        self.spent_out.refresh_from_db()
        self.assertIsNone(self.spent_out.expired_at)
        self.assertFalse(
            LedgerEntry.objects.filter(
                lot=self.spent_out, entry_type=EntryType.EXPIRE
            ).exists()
        )

    def test_one_failure_does_not_hold_back_the_rest(self):
        real_expire_lot = services.expire_lot

        def fail_on_points(lot):
            if lot.pk == self.lapsed_points.pk:
                raise RuntimeError("Boom")
            return real_expire_lot(lot)

        with (
            mock.patch.object(services, "expire_lot", side_effect=fail_on_points),
            self.assertLogs("accounting.tasks", level="ERROR") as logs,
        ):
            self.assertEqual(expire_lots(), {"expired": 1, "failed": 1})
        self.assertIn(str(self.lapsed_points.uuid), logs.output[0])
        self.lapsed_credits.refresh_from_db()
        self.assertIsNotNone(self.lapsed_credits.expired_at)
        self.lapsed_points.refresh_from_db()
        self.assertIsNone(self.lapsed_points.expired_at)
        self.assertEqual(self.lapsed_points.amount_remaining, 10)

        # The failed lot is picked up the next night.
        self.assertEqual(expire_lots(), {"expired": 1, "failed": 0})

    def test_is_scheduled_nightly_on_the_cleanup_queue(self):
        task = PeriodicTask.objects.get(task="accounting.tasks.expire_lots")
        self.assertTrue(task.enabled)
        self.assertEqual(task.crontab.hour, "0")
        self.assertEqual(task.crontab.day_of_week, "*")
        self.assertEqual(str(task.crontab.timezone), "America/New_York")
        # The local and production workers only consume these queues.
        self.assertEqual(
            settings.CELERY_TASK_ROUTES["accounting.tasks.expire_lots"],
            {"queue": "cleanup"},
        )
