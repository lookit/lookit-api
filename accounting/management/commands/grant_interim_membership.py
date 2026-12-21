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


class Command(BaseCommand):
    help = (
        "Grant a membership, paid or fee-waived, to each lab given (P26): a membership "
        "points lot for each month from --start, and one unlimited study credit lot "
        "for the whole period. "
        "A lab that already holds an overlapping unlimited lot, or (without "
        "--credits-only) membership points granted in the period, is refused, reported "
        "and skipped. Each lab is its own transaction."
    )

    def add_arguments(self, parser):
        add_common_arguments(
            parser,
            notes_required=True,
            notes_help="Saved on every lot: whether the fee is waived or paid, and the "
            "invoice or agreement. Until memberships are built, the notes are the only "
            "record of it. Each point lot's notes add its month.",
        )
        parser.add_argument(
            "--start",
            type=day,
            required=True,
            help="The day the first month starts, YYYY-MM-DD.",
        )
        parser.add_argument("--months", type=int, default=12)
        parser.add_argument("--points-per-month", type=int, default=100)
        parser.add_argument(
            "--validity-days",
            type=int,
            default=183,
            help="How many days each month's points last after the month ends "
            "(default 183).",
        )
        parser.add_argument(
            "--credits-only",
            action="store_true",
            help="Grant only the unlimited study credit lot.",
        )

    def handle(self, *args, **options):
        labs = get_labs(options["labs"])
        actor = get_actor(options["actor"])
        if not options["notes"].strip():
            raise CommandError(
                "--notes cannot be blank: say whether the fee is waived or paid."
            )
        if options["points_per_month"] <= 0:
            raise CommandError("--points-per-month must be more than zero.")
        membership = {
            "starts_on": options["start"],
            "months": options["months"],
            "points_per_month": options["points_per_month"],
            "validity_days": options["validity_days"],
            "notes": options["notes"].strip(),
        }
        try:
            plan = services.interim_membership_plan(**membership)
        except ValueError as error:
            raise CommandError(str(error)) from error
        scope = options["scope"]
        credits_only = options["credits_only"]
        lines = services.describe_interim_membership_plan(
            plan, scope, credits_only=credits_only
        )

        skipped = []
        for lab in labs:
            refusal = services.interim_membership_refusal(
                lab, plan, credits_only=credits_only
            )
            if refusal is not None:
                self.stderr.write(self.style.ERROR(f"Skipped: {refusal}"))
                skipped.append(lab)
                continue
            if options["dry_run"]:
                self.stdout.write(f"Would grant {lab_label(lab)} {len(lines)} lot(s):")
                for line in lines:
                    self.stdout.write(f"  {line}")
                continue
            try:
                with transaction.atomic():
                    lots = services.grant_interim_membership(
                        lab,
                        study_scope=scope,
                        credits_only=credits_only,
                        actor=actor,
                        **membership,
                    )
            except (ValidationError, ValueError) as error:
                message = (
                    " ".join(error.messages)
                    if isinstance(error, ValidationError)
                    else str(error)
                )
                self.stderr.write(
                    self.style.ERROR(f"Skipped {lab_label(lab)}: {message}")
                )
                skipped.append(lab)
                continue
            self.stdout.write(
                self.style.SUCCESS(f"Granted {lab_label(lab)} {len(lots)} lot(s).")
            )

        if skipped:
            raise CommandError(
                f"{len(skipped)} of {len(labs)} lab(s) were skipped: "
                + ", ".join(lab_label(lab) for lab in skipped)
            )
