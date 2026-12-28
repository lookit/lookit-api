from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from accounting import points_gate
from accounting.management.commands._granting import lab_label


class Command(BaseCommand):
    help = (
        "Show what the accounting cutover sweep would do (decisions 2026-12-20 and "
        "2026-12-21): lab by lab, the active studies with no study credit each take one, "
        "all or none, and a lab whose credits cannot cover them all has those studies "
        "paused; then the active studies of labs with no spendable points are paused. A "
        "study with points of its own, such as the allowance its credit mints, is left "
        "running. Before the cutover, it goes by the credits and points that will be "
        "usable at the cutover. With --apply, do it and email the researchers of the studies paused: the "
        "nightly task does this on its own on the first night of the cutover, so use "
        "--apply only if that run failed or was missed."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Take the credits and pause the studies listed, emailing their researchers.",
        )

    def _list(self, by_lab):
        for lab, studies in by_lab.items():
            self.stdout.write(f"  {lab_label(lab)}")
            for study in studies:
                self.stdout.write(f"    {study.name} (study {study.pk}, {study.uuid})")

    def handle(self, *args, apply, **options):
        if apply and not points_gate.points_gate_is_on():
            # A credit taken now would be charged before the cutover, and a study paused
            # now could be started again freely until then.
            raise CommandError(
                "The accounting cutover has not passed yet, so nothing is charged and a "
                "paused study could be started again freely. Not changing anything."
            )
        if not points_gate.points_gate_is_on():
            cutover = timezone.localtime(settings.ACCOUNTING_CHARGING_STARTS_AT)
            self.stdout.write(f"At the cutover, {cutover:%Y-%m-%d %H:%M %Z}:")
        plan = points_gate.plan_cutover()
        credited, short = plan["credited"], plan["short"]
        no_points = {}
        for study in plan["no_points"]:
            no_points.setdefault(study.lab, []).append(study)
        if not (credited or short or no_points):
            self.stdout.write(
                "Every active study holds a study credit, and none belongs to a lab "
                "without points."
            )
            return
        if credited:
            self.stdout.write("Would each take a study credit:")
            self._list(credited)
        if short:
            self.stdout.write(
                "Would be paused, as their lab's study credits cannot cover them all:"
            )
            self._list(short)
        if no_points:
            self.stdout.write("Would be paused, as their lab has no points:")
            self._list(no_points)
        if not apply:
            n_credited = sum(len(s) for s in credited.values())
            n_paused = sum(len(s) for s in short.values()) + len(plan["no_points"])
            self.stdout.write(
                f"{n_credited} studies would take a credit and {n_paused} would be "
                "paused. Run with --apply to do it."
            )
            return
        result = points_gate.sweep_at_cutover()
        self.stdout.write(
            f"{result['credited']} studies took a credit. Paused "
            f"{result['paused_for_credits']} studies for want of credits and "
            f"{result['paused_for_points']} for want of points; {result['failed']} could "
            "not be swept."
        )
        if result["failed"]:
            raise CommandError("Some studies could not be swept; see the log.")
