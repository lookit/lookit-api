from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from accounting.invariants import (
    STATES_HOLDING_A_CREDIT,
    run_checks,
    study_credit_checks,
)
from accounting.models import AssignmentStatus, StudyCreditAssignment

DEFAULT_DAYS = 30
APPROVED_STATES = ("approved", "active", "paused", "deactivated")


class Command(BaseCommand):
    help = (
        "Check study credits: invariants 10 and 11, that every credit assignment has a "
        "credit lot, and that no reserved credit was left behind by an approval, "
        "retraction or archive. Also lists studies that have held a reserved credit "
        "with no state change for --days days, which is a report, not a failure. "
        "Read-only and safe to run against production. Exits non-zero on any violation."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=DEFAULT_DAYS,
            help="Report reserved credits whose study has not changed state for this "
            f"many days (default {DEFAULT_DAYS}).",
        )

    def handle(self, *args, days, **options):
        if days < 0:
            raise CommandError("--days cannot be negative.")
        if connection.in_atomic_block:
            violations, stale = self._audit(days)
        else:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                    )
                violations, stale = self._audit(days)

        if stale:
            self.stdout.write(
                f"{len(stale)} study(ies) have held a reserved credit with no state "
                f"change for {days} day(s) or more:"
            )
            for assignment in stale:
                changed = assignment.study.status_change_date or assignment.reserved_at
                self.stdout.write(
                    f"  study {assignment.study_id} ({assignment.study.name}), "
                    f"lab {assignment.lab_id} ({assignment.lab.name}): "
                    f"{assignment.study.state} since {changed:%Y-%m-%d}, "
                    f"assignment {assignment.uuid}"
                )

        if not violations:
            self.stdout.write(
                self.style.SUCCESS("Study credits OK: no invariant violations.")
            )
            return

        for violation in violations:
            self.stderr.write(self.style.ERROR(str(violation)))
        raise CommandError(
            f"Study credit audit failed: {len(violations)} violation(s)."
        )

    def _audit(self, days):
        reserved = StudyCreditAssignment.objects.filter(
            status=AssignmentStatus.RESERVED
        )
        checks = [
            *study_credit_checks(),
            (
                "spend",
                "reserved credit(s) on an approved study (the spend after approval did "
                "not happen)",
                reserved.filter(study__state__in=APPROVED_STATES),
                "id",
            ),
            (
                "release",
                "reserved credit(s) on a study that is not under review or running (the "
                "release did not happen)",
                reserved.exclude(study__state__in=STATES_HOLDING_A_CREDIT),
                "id",
            ),
        ]
        cutoff = timezone.now() - timedelta(days=days)
        stale = list(
            reserved.filter(reserved_at__lt=cutoff)
            .filter(
                Q(study__status_change_date__lt=cutoff)
                | Q(study__status_change_date__isnull=True)
            )
            .select_related("study", "lab")
            .order_by("reserved_at")
        )
        return run_checks(checks), stale
