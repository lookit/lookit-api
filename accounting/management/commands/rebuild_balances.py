from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import F, Sum, Value, Window
from django.db.models.functions import Coalesce

from accounting import services
from accounting.invariants import SAMPLE_SIZE
from accounting.models import GrantType, LedgerEntry, Lot

ROW_MISMATCH_HELP = """\
lot_balance_after is a check value, written once on each ledger row and never read for a
balance, and ledger rows cannot be changed, so this command cannot repair it. The balances
themselves are not affected: they come from the rows' amounts.

What a person has to do:
  1. Find out how each row listed above was written with the wrong value (a writer that did
     not hold the lot's lock, or that did not go through accounting.services), and fix it.
  2. Note the row ids in the notes of each affected lot, so the mismatch is explained.
  3. Leave the rows as they are. A wrong value on a lot's latest row makes check_ledger fail
     invariant 2 until the next row on that lot is written, which carries the right value.
     Rewriting the value itself would mean disabling the ledger's immutability trigger for a
     one-off."""

OUT_OF_RANGE_HELP = """\
A lot listed as not repaired has a ledger sum outside what the lot can hold (0 to its
amount_granted, or at most 0 for a deficit lot), so the ledger rows themselves are wrong, not
just the cache. Its amount_remaining was left as it is. Find the rows that took it there
(Accounting > Ledger entries, search for the lot's UUID) and the code that wrote them, and
fix that code. Then open the lot in the admin and use Correct this lot to write a row that
brings the ledger sum back into range: a correction starts from the ledger sum, so it puts
amount_remaining right too, and the lot needs no further rebuild. Correct this lot refuses
deficit and expired lots, so one of those needs a one-off fix by a developer. check_ledger
reports these lots too."""


class Command(BaseCommand):
    help = (
        "Recompute every lot's cached amount_remaining from the ledger and repair any "
        "that differ, and check every ledger row's lot_balance_after against the running "
        "ledger sum. A wrong lot_balance_after is reported but cannot be repaired, since "
        "ledger rows are immutable. With --dry-run, only report: nothing is written. "
        "Exits non-zero if anything is still wrong when it finishes."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report drift without writing anything.",
        )

    def handle(self, *args, dry_run=False, **options):
        if dry_run:
            if connection.in_atomic_block:
                # Already inside someone else's transaction (e.g. a test).
                cache_drift, row_mismatches = self._find_drift()
            else:
                with transaction.atomic():
                    # One consistent snapshot, and a guarantee from Postgres that nothing
                    # here can write. Must be the first statement in the transaction.
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                        )
                    cache_drift, row_mismatches = self._find_drift()
            repaired, out_of_range = [], []
            unrepaired = cache_drift
            for lot in cache_drift:
                self._report_lot(
                    lot, f"would set amount_remaining to {lot.ledger_sum}."
                )
        else:
            cache_drift, _ = self._find_drift(rows=False)
            repaired, out_of_range = self._repair(cache_drift)
            # Checked after repairing, so the rows are compared with the final ledger.
            _, row_mismatches = self._find_drift(lots=False)
            unrepaired = out_of_range

        self._report_rows(row_mismatches)
        if out_of_range:
            self.stderr.write(self.style.WARNING(OUT_OF_RANGE_HELP))
        if row_mismatches:
            self.stderr.write(self.style.WARNING(ROW_MISMATCH_HELP))

        summary = self._summary(dry_run, cache_drift, repaired, row_mismatches)
        if unrepaired or row_mismatches:
            raise CommandError(summary)
        self.stdout.write(self.style.SUCCESS(summary))

    def _find_drift(self, *, lots=True, rows=True):
        """Lots whose amount_remaining is not their ledger sum, and the rows whose
        lot_balance_after is not the lot's running sum up to and including that row."""
        cache_drift = []
        if lots:
            cache_drift = list(
                Lot.objects.annotate(
                    ledger_sum=Coalesce(Sum("entries__amount"), Value(0))
                )
                .exclude(amount_remaining=F("ledger_sum"))
                .order_by("pk")
            )
        row_mismatches = []
        if rows:
            # A lot's rows are written one at a time under its lock, so id order is the
            # order in which its balance changed.
            row_mismatches = list(
                LedgerEntry.objects.annotate(
                    running_sum=Window(
                        Sum("amount"),
                        partition_by=[F("lot_id")],
                        order_by=F("id").asc(),
                    )
                )
                .exclude(lot_balance_after=F("running_sum"))
                .order_by("lot_id", "id")
                .values("id", "lot_id", "lot_balance_after", "running_sum")
            )
        return cache_drift, row_mismatches

    def _repair(self, cache_drift):
        repaired, out_of_range = [], []
        for drifted in cache_drift:
            with transaction.atomic():
                # Lock and recompute, so a write that landed since the scan is included.
                lot = Lot.objects.select_for_update().get(pk=drifted.pk)
                ledger_sum = services.lot_ledger_sum(lot)
                lot.ledger_sum = ledger_sum
                if lot.amount_remaining == ledger_sum:
                    continue
                # The lot's check constraints: a deficit lot is granted 0 and may go below
                # it, as may an unlimited credit lot, whose balance is minus the studies it
                # holds (P26); any other lot stays between 0 and amount_granted.
                below_zero = (
                    ledger_sum < 0
                    and lot.grant_type != GrantType.DEFICIT
                    and not lot.is_unlimited
                )
                if ledger_sum > lot.amount_granted or below_zero:
                    out_of_range.append(lot)
                    self._report_lot(
                        lot,
                        "NOT repaired: the ledger sum is outside what the lot can hold "
                        f"(amount_granted is {lot.amount_granted}).",
                    )
                    continue
                self._report_lot(lot, f"set amount_remaining to {ledger_sum}.")
                lot.amount_remaining = ledger_sum
                lot.save(update_fields=["amount_remaining", "modified_at"])
                repaired.append(lot)
        return repaired, out_of_range

    def _report_lot(self, lot, outcome):
        self.stdout.write(
            f"Lot {lot.pk} ({lot.uuid}): amount_remaining is {lot.amount_remaining}, "
            f"ledger sum is {lot.ledger_sum}; {outcome}"
        )

    def _report_rows(self, row_mismatches):
        if not row_mismatches:
            return
        self.stderr.write(
            self.style.ERROR(
                f"{len(row_mismatches)} ledger row(s) whose lot_balance_after differs "
                "from the running ledger sum (cannot be repaired):"
            )
        )
        for row in row_mismatches[:SAMPLE_SIZE]:
            self.stderr.write(
                f"  Row {row['id']} on lot {row['lot_id']}: lot_balance_after is "
                f"{row['lot_balance_after']}, running ledger sum is {row['running_sum']}"
            )
        if len(row_mismatches) > SAMPLE_SIZE:
            self.stderr.write(f"  ...and {len(row_mismatches) - SAMPLE_SIZE} more.")

    @staticmethod
    def _summary(dry_run, cache_drift, repaired, row_mismatches):
        rows = f"{len(row_mismatches)} ledger row(s) with a wrong lot_balance_after"
        if dry_run:
            return (
                "Dry run, nothing written: "
                f"{len(cache_drift)} lot(s) with a drifted amount_remaining; {rows}."
            )
        lots = f"repaired {len(repaired)} lot(s)"
        if unrepaired := len(cache_drift) - len(repaired):
            lots += f", could not repair {unrepaired}"
        return f"Rebuilt balances: {lots}; {rows}."
