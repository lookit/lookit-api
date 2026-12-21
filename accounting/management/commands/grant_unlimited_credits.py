from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounting import services
from accounting.management.commands._granting import (
    add_common_arguments,
    day,
    get_actor,
    get_labs,
    lab_label,
)
from accounting.models import GrantType


class Command(BaseCommand):
    help = (
        "Grant an unlimited study credit lot to each lab given (P26). It is granted at "
        "midnight at the start of --start and expires at midnight at the end of --until, "
        "in ACCOUNTING_TIMEZONE. A lab that already holds an overlapping unlimited lot is "
        "warned about and still granted. Each lab is its own transaction."
    )

    def add_arguments(self, parser):
        add_common_arguments(parser)
        parser.add_argument(
            "--grant-type",
            choices=[choice.value for choice in services.UNLIMITED_GRANT_TYPES],
            default=GrantType.MEMBERSHIP,
            help="Grant type of the lots (default MEMBERSHIP).",
        )
        parser.add_argument(
            "--start",
            type=day,
            help="First day the lots admit studies, YYYY-MM-DD (default today).",
        )
        parser.add_argument(
            "--until",
            type=day,
            required=True,
            help="Last day the lots admit studies, YYYY-MM-DD.",
        )

    def handle(self, *args, **options):
        start = options["start"] or services.accounting_today()
        until = options["until"]
        if until < start:
            raise CommandError("--until cannot be before --start.")
        labs = get_labs(options["labs"])
        actor = get_actor(options["actor"])
        granted_at = services.accounting_midnight(start)
        expires_at = services.accounting_midnight(until + timedelta(days=1))
        scope = options["scope"]
        description = (
            f"{services.describe_unlimited_period(granted_at, expires_at, scope)} "
            f"({GrantType(options['grant_type']).label})"
        )
        dry_run = options["dry_run"]

        failed = []
        for lab in labs:
            overlap = services.overlapping_unlimited_lots(
                lab, granted_at, expires_at
            ).first()
            if overlap is not None:
                warning = (
                    f"{lab_label(lab)} already holds unlimited study credits "
                    f"({services.describe_unlimited_lot(overlap)}) overlapping this "
                    "period."
                )
                if not dry_run:
                    warning += " Granting anyway."
                self.stderr.write(self.style.WARNING(warning))
            if dry_run:
                self.stdout.write(f"Would grant {lab_label(lab)}: {description}")
                continue
            try:
                with transaction.atomic():
                    lot = services.grant_unlimited_credits(
                        lab,
                        options["grant_type"],
                        granted_at=granted_at,
                        expires_at=expires_at,
                        study_scope=scope,
                        actor=actor,
                        notes=options["notes"],
                    )
            except (ValidationError, ValueError) as error:
                message = (
                    " ".join(error.messages)
                    if isinstance(error, ValidationError)
                    else str(error)
                )
                self.stderr.write(
                    self.style.ERROR(f"{lab_label(lab)}: not granted. {message}")
                )
                failed.append(lab)
                continue
            self.stdout.write(
                self.style.SUCCESS(
                    f"Granted {lab_label(lab)} lot {lot.uuid}: {description}"
                )
            )

        if failed:
            raise CommandError(
                f"{len(failed)} of {len(labs)} lab(s) were not granted: "
                + ", ".join(lab_label(lab) for lab in failed)
            )
