from datetime import datetime, time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from studies.settlement import (
    DEFAULT_BATCH_SIZE,
    due_responses,
    settle_due_responses,
    settlement_cutoff,
)


def _parse_since(value):
    parsed = parse_datetime(value)
    if parsed is None:
        date = parse_date(value)
        if date is None:
            raise CommandError(
                f"--since must be a date (YYYY-MM-DD) or datetime, got {value!r}."
            )
        parsed = datetime.combine(date, time.min)
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


class Command(BaseCommand):
    help = (
        "Settle the tallied status of every response older than "
        "ACCOUNTING_TALLY_SETTLEMENT_DAYS that was created on or after "
        "ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT (the same pass as the nightly "
        "settle_due_responses job). Safe to run repeatedly."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be settled without writing anything.",
        )
        parser.add_argument(
            "--since",
            type=str,
            help="Only settle responses created on or after this date (YYYY-MM-DD) or datetime.",
        )
        parser.add_argument(
            "--ignore-start-date",
            action="store_true",
            help=(
                "Include responses created before ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT, "
                "which never settle. Only allowed with --dry-run."
            ),
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            help=f"Responses per transaction (default {DEFAULT_BATCH_SIZE}).",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        since = _parse_since(options["since"]) if options["since"] else None
        ignore_start = options["ignore_start_date"]
        if ignore_start and not dry_run:
            raise CommandError("--ignore-start-date is only allowed with --dry-run.")
        batch_size = options["batch_size"]
        if batch_size < 1:
            raise CommandError("--batch-size must be at least 1.")

        now = timezone.now()
        self.stdout.write(
            f"Settlement window: {settings.ACCOUNTING_TALLY_SETTLEMENT_DAYS} days; "
            f"settling responses created before {settlement_cutoff(now):%Y-%m-%d %H:%M %Z}"
            + (f" and on or after {since:%Y-%m-%d %H:%M %Z}" if since else "")
            + "."
        )
        starts_at = timezone.localtime(settings.ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT)
        self.stdout.write(
            f"Settlement start date: {starts_at:%Y-%m-%d %H:%M %Z}"
            + (
                " (ignored for this dry run)."
                if ignore_start
                else "; responses created before then never settle."
            )
        )
        due = due_responses(now, since, ignore_start)
        self.stdout.write(f"Due: {due.count()} responses.")

        result = settle_due_responses(
            now=now,
            since=since,
            dry_run=dry_run,
            batch_size=batch_size,
            ignore_start=ignore_start,
        )
        verb = "Would settle" if dry_run else "Settled"
        self.stdout.write(
            self.style.SUCCESS(
                f"{verb} {result.settled} responses: {result.settled_tallied} tallied, "
                f"{result.settled_untallied} not tallied."
            )
        )
        if result.corrected:
            self.stdout.write(
                self.style.WARNING(
                    f"{result.corrected} responses had a stored is_tallied that disagreed "
                    f"with compute_is_tallied and {'would be' if dry_run else 'were'} "
                    "settled as the computed value."
                )
            )
