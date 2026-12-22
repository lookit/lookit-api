"""Arguments shared by the commands that grant unlimited study credits."""

from datetime import date

from django.core.exceptions import ValidationError
from django.core.management.base import CommandError

from accounting.models import StudyScope
from accounts.models import User
from studies.models import Lab


def day(value: str) -> date:
    """An argparse type for a YYYY-MM-DD date."""
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise CommandError(f"{value!r} is not a date in YYYY-MM-DD form.") from error


def add_common_arguments(
    parser, *, notes_required=False, notes_help="Notes saved on every lot."
):
    """--lab, --scope, --notes, --actor and --dry-run, with --notes required if asked."""
    parser.add_argument(
        "--lab",
        type=int,
        action="append",
        required=True,
        dest="labs",
        help="Primary key of a lab to grant to. Repeat for several labs.",
    )
    parser.add_argument(
        "--scope",
        choices=StudyScope.values,
        default=StudyScope.ANY,
        help="Which studies the lots cover (default ANY).",
    )
    parser.add_argument("--notes", required=notes_required, default="", help=notes_help)
    parser.add_argument(
        "--actor",
        help="Email of the staff member granting, recorded as the lots' creator.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be granted to each lab, and grant nothing.",
    )


def get_labs(pks) -> list:
    labs = {lab.pk: lab for lab in Lab.objects.filter(pk__in=pks)}
    missing = [str(pk) for pk in pks if pk not in labs]
    if missing:
        raise CommandError(f"No lab with primary key {', '.join(missing)}.")
    # Each lab once, in the order given.
    return [labs[pk] for pk in dict.fromkeys(pks)]


def get_actor(email):
    if not email:
        return None
    try:
        actor = User.objects.get(username__iexact=email)
    except User.DoesNotExist as error:
        raise CommandError(f"No user with the email {email}.") from error
    if not actor.is_staff:
        raise CommandError(f"{email} is not a staff member.")
    return actor


def lab_label(lab) -> str:
    return f"{lab.name} (lab {lab.pk})"


def error_text(error) -> str:
    """The error as a sentence: str() of a ValidationError is a list of its messages."""
    if isinstance(error, ValidationError):
        return " ".join(error.messages)
    return str(error)
