import uuid
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.utils import timezone
from django_dynamic_fixture import G

from accounting import services
from accounting.invariants import check_invariants
from accounting.models import EntryType, GrantType, LedgerEntry, Lot, Unit
from accounting.tests import make_deficit, make_lab, make_study
from accounts.models import User


class RebuildBalancesTestCase(TestCase):
    def setUp(self):
        self.lab = make_lab()
        self.study = make_study(self.lab)
        actor = G(User, is_staff=True)
        self.pool = services.grant(self.lab, 100, Unit.POINT, GrantType.TOP_UP)
        services.correct_lot(self.pool, -30, reason="Wrong lab", actor=actor)
        services.correct_lot(self.pool, 10, reason="Partly right", actor=actor)
        self.credits = services.grant(
            self.lab,
            4,
            Unit.STUDY_CREDIT,
            GrantType.COMPLIMENTARY,
            points_per_credit=200,
        )
        self.deficit = make_deficit(self.lab, Unit.POINT, 7, study=self.study)
        self.assertEqual(check_invariants(), [])

    def run_command(self, *args):
        out, err = StringIO(), StringIO()
        call_command("rebuild_balances", *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def run_failing_command(self, *args):
        out, err = StringIO(), StringIO()
        with self.assertRaises(CommandError) as raised:
            call_command("rebuild_balances", *args, stdout=out, stderr=err)
        return str(raised.exception), out.getvalue(), err.getvalue()

    def corrupt(self, lot, amount_remaining):
        Lot.objects.filter(pk=lot.pk).update(amount_remaining=amount_remaining)

    def remaining(self, lot):
        lot.refresh_from_db()
        return lot.amount_remaining

    def test_clean_ledger_reports_nothing_to_do(self):
        for args in ((), ("--dry-run",)):
            out, err = self.run_command(*args)
            self.assertIn("0 lot(s)", out)
            self.assertIn("0 ledger row(s) with a wrong lot_balance_after", out)
            self.assertEqual(err, "")
        self.assertEqual(self.remaining(self.pool), 80)

    def test_dry_run_reports_a_corrupted_cache_without_writing(self):
        self.corrupt(self.pool, 55)
        self.corrupt(self.deficit, 0)

        message, out, _ = self.run_failing_command("--dry-run")

        self.assertIn("Dry run, nothing written: 2 lot(s)", message)
        self.assertIn(
            f"Lot {self.pool.pk} ({self.pool.uuid}): amount_remaining is 55, "
            "ledger sum is 80; would set amount_remaining to 80.",
            out,
        )
        self.assertIn(f"Lot {self.deficit.pk} ", out)
        self.assertEqual(self.remaining(self.pool), 55)
        self.assertEqual(self.remaining(self.deficit), 0)

    def test_repairs_a_corrupted_cache(self):
        self.corrupt(self.pool, 55)
        self.corrupt(self.credits, 1)
        self.corrupt(self.deficit, 0)
        self.assertNotEqual(check_invariants(), [])

        out, err = self.run_command()

        self.assertIn("Rebuilt balances: repaired 3 lot(s)", out)
        self.assertIn("set amount_remaining to 80.", out)
        self.assertEqual(err, "")
        self.assertEqual(self.remaining(self.pool), 80)
        self.assertEqual(self.remaining(self.credits), 4)
        self.assertEqual(self.remaining(self.deficit), -7)
        # Only the cache changed: no ledger rows were written.
        self.assertEqual(LedgerEntry.objects.count(), 5)
        self.assertEqual(check_invariants(), [])
        # A second run finds nothing.
        out, _ = self.run_command("--dry-run")
        self.assertIn("0 lot(s)", out)

    def test_refuses_to_repair_a_lot_whose_ledger_sum_is_out_of_range(self):
        # A row that takes the ledger sum past amount_granted, written without the cache.
        LedgerEntry.objects.create(
            lab=self.lab,
            lot=self.pool,
            unit=Unit.POINT,
            amount=25,
            entry_type=EntryType.ADJUSTMENT,
            group_id=uuid.uuid4(),
            effective_at=timezone.now(),
            lot_balance_after=105,
        )

        message, out, err = self.run_failing_command()

        self.assertIn("repaired 0 lot(s), could not repair 1", message)
        self.assertIn("NOT repaired", out)
        self.assertIn("amount_granted is 100", out)
        self.assertIn("the ledger rows themselves are wrong", err)
        self.assertEqual(self.remaining(self.pool), 80)

    def test_a_correction_repairs_a_lot_whose_ledger_sum_is_out_of_range(self):
        LedgerEntry.objects.create(
            lab=self.lab,
            lot=self.pool,
            unit=Unit.POINT,
            amount=25,
            entry_type=EntryType.ADJUSTMENT,
            group_id=uuid.uuid4(),
            effective_at=timezone.now(),
            lot_balance_after=105,
        )
        self.run_failing_command()

        # As OUT_OF_RANGE_HELP says: correct the lot, and nothing is left to rebuild.
        services.correct_lot(
            self.pool, -5, reason="Bad row", actor=G(User, is_staff=True)
        )

        out, err = self.run_command()
        self.assertIn("repaired 0 lot(s)", out)
        self.assertIn("0 ledger row(s) with a wrong lot_balance_after", out)
        self.assertEqual(err, "")
        self.assertEqual(self.remaining(self.pool), 100)
        self.assertEqual(check_invariants(), [])

    def test_reports_a_wrong_lot_balance_after_it_cannot_repair(self):
        # A row written with the wrong check value, the cache kept in step.
        wrong = LedgerEntry.objects.create(
            lab=self.lab,
            lot=self.pool,
            unit=Unit.POINT,
            amount=-5,
            entry_type=EntryType.ADJUSTMENT,
            group_id=uuid.uuid4(),
            effective_at=timezone.now(),
            lot_balance_after=999,
        )
        self.corrupt(self.pool, 75)
        # A later, correct row: the wrong value is no longer the latest one, so
        # check_ledger's invariant 2 passes, but the row is still wrong.
        self.pool.refresh_from_db()
        services._post(
            self.pool,
            -5,
            EntryType.CONSUME,
            group_id=uuid.uuid4(),
            effective_at=timezone.now(),
        )

        for args in ((), ("--dry-run",)):
            message, out, err = self.run_failing_command(*args)
            self.assertIn("1 ledger row(s) with a wrong lot_balance_after", message)
            self.assertIn(
                f"Row {wrong.pk} on lot {self.pool.pk}: lot_balance_after is 999, "
                "running ledger sum is 75",
                err,
            )
            self.assertIn("cannot repair it", err)
            self.assertIn("What a person has to do", err)
        self.assertEqual(self.remaining(self.pool), 70)
        self.assertEqual(check_invariants(), [])
        wrong.refresh_from_db()
        self.assertEqual(wrong.lot_balance_after, 999)
