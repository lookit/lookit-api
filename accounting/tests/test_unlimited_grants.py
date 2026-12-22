"""Granting unlimited study credits and memberships: the services, the commands and the
admin actions (Stage 3b: P26, "Granting"), and the study credit assignment admin (P14).
"""

from datetime import date, timedelta
from http import HTTPStatus
from io import StringIO
from unittest import mock
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.admin.sites import site
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_dynamic_fixture import G

from accounting import services
from accounting.admin import GrantLotsToLabsMixin, LotAdmin
from accounting.invariants import check_invariants
from accounting.models import (
    AssignmentStatus,
    EntryType,
    GrantType,
    LedgerEntry,
    Lot,
    StudyCreditAssignment,
    StudyScope,
    Unit,
)
from accounting.tests import CUTOVER_LONG_AGO, make_lab, make_study
from accounts.models import GoogleAuthenticatorTOTP, User
from accounts.tests.test_accounts import Force2FAClient
from studies.models import Lab


def local(at):
    return at.astimezone(ZoneInfo(settings.ACCOUNTING_TIMEZONE))


def midnight(day):
    return services.accounting_midnight(day)


def plus_months(day, months):
    return day + relativedelta(months=months)


class InterimMembershipPlanTestCase(TestCase):
    def test_each_month_starts_where_the_last_ended(self):
        plan = services.interim_membership_plan(
            starts_on=date(2027, 1, 31), months=3, validity_days=10
        )
        self.assertEqual(
            [local(m["granted_at"]).date() for m in plan["points"]],
            [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)],
        )
        # Each month's points last validity_days after the month ends.
        self.assertEqual(
            [local(m["expires_at"]).date() for m in plan["points"]],
            [date(2027, 3, 10), date(2027, 4, 10), date(2027, 5, 10)],
        )
        self.assertEqual([m["amount"] for m in plan["points"]], [100, 100, 100])
        self.assertEqual(
            [m["notes"] for m in plan["points"]],
            ["Month 1 of 3", "Month 2 of 3", "Month 3 of 3"],
        )
        self.assertEqual(plan["unlimited"]["granted_at"], midnight(date(2027, 1, 31)))
        self.assertEqual(plan["unlimited"]["expires_at"], midnight(date(2027, 4, 30)))

    def test_every_date_is_a_midnight_in_the_accounting_timezone(self):
        plan = services.interim_membership_plan(starts_on=date(2027, 3, 1))
        moments = [plan["unlimited"]["granted_at"], plan["unlimited"]["expires_at"]]
        for month in plan["points"]:
            moments += [month["granted_at"], month["expires_at"]]
        # March to March crosses both daylight saving changes.
        self.assertEqual(
            {local(moment).time().isoformat() for moment in moments}, {"00:00:00"}
        )

    def test_notes_name_the_month(self):
        plan = services.interim_membership_plan(
            starts_on=date(2027, 1, 1), months=2, notes="Interim membership"
        )
        self.assertEqual(
            [m["notes"] for m in plan["points"]],
            ["Interim membership, month 1 of 2", "Interim membership, month 2 of 2"],
        )
        self.assertEqual(plan["unlimited"]["notes"], "Interim membership")

    def test_refuses_no_months(self):
        with self.assertRaisesMessage(ValueError, "at least one month"):
            services.interim_membership_plan(starts_on=date(2027, 1, 1), months=0)


@override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_LONG_AGO)
class GrantInterimMembershipTestCase(TestCase):
    def setUp(self):
        self.lab = make_lab()
        self.staff = G(User, is_active=True, is_staff=True)
        self.today = services.accounting_today()

    def grant(self, **kwargs):
        kwargs.setdefault("starts_on", self.today)
        return services.grant_interim_membership(self.lab, actor=self.staff, **kwargs)

    def test_grants_twelve_months_of_points_and_an_unlimited_credit_lot(self):
        lots = self.grant()
        self.assertEqual(len(lots), 13)
        points, unlimited = lots[:12], lots[12]
        for k, lot in enumerate(points):
            with self.subTest(month=k + 1):
                self.assertEqual(lot.unit, Unit.POINT)
                self.assertEqual(lot.grant_type, GrantType.MEMBERSHIP)
                self.assertIsNone(lot.study)
                self.assertEqual(lot.amount_granted, 100)
                self.assertEqual(lot.granted_at, midnight(plus_months(self.today, k)))
                self.assertEqual(
                    lot.expires_at,
                    midnight(plus_months(self.today, k + 1)) + timedelta(days=183),
                )
                self.assertEqual(lot.notes, f"Month {k + 1} of 12")
                self.assertEqual(lot.created_by, self.staff)
                self.assertEqual(lot.entries.get().entry_type, EntryType.GRANT)
        self.assertTrue(unlimited.is_unlimited)
        self.assertEqual(unlimited.grant_type, GrantType.MEMBERSHIP)
        self.assertEqual(unlimited.study_scope, StudyScope.ANY)
        self.assertEqual(unlimited.granted_at, midnight(self.today))
        self.assertEqual(unlimited.expires_at, midnight(plus_months(self.today, 12)))
        self.assertEqual(unlimited.created_by, self.staff)
        self.assertFalse(unlimited.entries.exists())
        self.assertEqual([str(v) for v in check_invariants()], [])

    def test_only_the_current_month_is_spendable_or_assignable(self):
        lots = self.grant()
        now = timezone.now()
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT, at=now), 100)
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT), 1200)
        self.assertEqual(services.lab_credit_balance(self.lab), 0)

        study = make_study(self.lab)
        with self.assertRaisesMessage(
            ValueError, "Only points that are spendable now can be assigned."
        ):
            services.assign_points_to_study(lots[1], study, 50, actor=self.staff)
        services.assign_points_to_study(lots[0], study, 50, actor=self.staff)

        # The unlimited lot admits the lab's studies from today.
        assignment = services.check_and_reserve_study_credit(study, actor=self.staff)
        self.assertEqual(assignment.lot, lots[12])

    def test_scope_applies_to_every_lot(self):
        lots = self.grant(study_scope=StudyScope.EXTERNAL_ONLY, months=2)
        self.assertEqual({lot.study_scope for lot in lots}, {StudyScope.EXTERNAL_ONLY})

    def test_a_second_membership_for_the_period_is_refused(self):
        lots = self.grant()
        with self.assertRaisesMessage(
            ValueError,
            f"{self.lab.name} already holds unlimited study credits "
            f"({services.describe_unlimited_lot(lots[12])}) overlapping this period.",
        ):
            self.grant(starts_on=self.today + timedelta(days=40))
        self.assertEqual(Lot.objects.count(), 13)

    def test_a_lab_with_membership_points_in_the_period_is_refused(self):
        services.grant(
            self.lab,
            100,
            Unit.POINT,
            GrantType.MEMBERSHIP,
            expires_at=timezone.now() + timedelta(days=200),
        )
        with self.assertRaisesMessage(
            ValueError,
            f"{self.lab.name} already holds membership points granted in this period. "
            "To grant only the unlimited study credits, use credits only.",
        ):
            self.grant()
        self.assertEqual(Lot.objects.count(), 1)

        lots = self.grant(credits_only=True)
        self.assertEqual(len(lots), 1)
        self.assertTrue(lots[0].is_unlimited)
        self.assertEqual(Lot.objects.count(), 2)

    def test_a_lapsed_unlimited_lot_does_not_block_the_next_membership(self):
        old = services.grant_unlimited_credits(
            self.lab,
            GrantType.MEMBERSHIP,
            expires_at=timezone.now() + timedelta(days=5),
        )
        Lot.objects.filter(pk=old.pk).update(
            granted_at=timezone.now() - timedelta(days=30),
            expires_at=midnight(self.today),
        )
        self.assertEqual(len(self.grant()), 13)


class GrantUnlimitedCreditsServiceTestCase(TestCase):
    def setUp(self):
        self.lab = make_lab()

    def test_grants_a_lot_with_no_amount_and_no_rows(self):
        staff = G(User, is_active=True, is_staff=True)
        expires_at = timezone.now() + timedelta(days=90)
        lot = services.grant_unlimited_credits(
            self.lab,
            GrantType.PROMOTIONAL,
            expires_at=expires_at,
            study_scope=StudyScope.EXTERNAL_ONLY,
            actor=staff,
            notes="Conference offer",
        )
        self.assertTrue(lot.is_unlimited)
        self.assertEqual(
            (lot.unit, lot.amount_granted, lot.amount_remaining, lot.points_per_credit),
            (Unit.STUDY_CREDIT, 0, 0, 0),
        )
        self.assertEqual(lot.expires_at, expires_at)
        self.assertEqual(lot.study_scope, StudyScope.EXTERNAL_ONLY)
        self.assertEqual(lot.created_by, staff)
        self.assertEqual(lot.notes, "Conference offer")
        self.assertFalse(LedgerEntry.objects.exists())
        self.assertEqual([str(v) for v in check_invariants()], [])

    def test_refuses_a_lot_that_would_never_admit_a_study(self):
        now = timezone.now()
        cases = [
            ({"expires_at": None}, "must have an expiry date"),
            ({"expires_at": now - timedelta(seconds=1)}, "must expire in the future"),
            (
                {"expires_at": now + timedelta(days=1), "grant_type": "NOT_A_TYPE"},
                "Unknown grant type",
            ),
            (
                {"expires_at": now + timedelta(days=1), "grant_type": GrantType.TOP_UP},
                "An unlimited credit lot cannot be a Top-up grant.",
            ),
        ]
        for kwargs, message in cases:
            with self.subTest(message=message):
                kwargs = {"grant_type": GrantType.MEMBERSHIP, **kwargs}
                with self.assertRaisesMessage(ValueError, message):
                    services.grant_unlimited_credits(self.lab, **kwargs)
        self.assertFalse(Lot.objects.exists())

    def test_overlapping_unlimited_lots(self):
        now = timezone.now()
        lot = services.grant_unlimited_credits(
            self.lab, GrantType.MEMBERSHIP, expires_at=now + timedelta(days=30)
        )
        overlaps = services.overlapping_unlimited_lots
        self.assertEqual(
            list(
                overlaps(self.lab, now + timedelta(days=29), now + timedelta(days=60))
            ),
            [lot],
        )
        self.assertEqual(
            list(
                overlaps(self.lab, now + timedelta(days=30), now + timedelta(days=60))
            ),
            [],
        )
        self.assertEqual(list(overlaps(make_lab(), now, now + timedelta(days=60))), [])


class CommandTestCase(TestCase):
    def setUp(self):
        self.labs = [make_lab(name=f"Lab {i}") for i in range(2)]
        self.staff = User.objects.create_user("granter@example.com", "pw")
        self.staff.is_staff = True
        self.staff.save()
        self.today = services.accounting_today()

    def run_command(self, name, *args):
        out, err = StringIO(), StringIO()
        call_command(name, *args, stdout=out, stderr=err, no_color=True)
        return out.getvalue(), err.getvalue()

    def lab_args(self, labs=None):
        args = []
        for lab in labs or self.labs:
            args += ["--lab", str(lab.pk)]
        return args

    def label(self, lab):
        return f"{lab.name} (lab {lab.pk})"


class GrantUnlimitedCreditsCommandTestCase(CommandTestCase):
    def setUp(self):
        super().setUp()
        self.until = self.today + timedelta(days=60)
        self.period = [
            "--start",
            self.today.isoformat(),
            "--until",
            self.until.isoformat(),
        ]
        self.description = (
            services.describe_unlimited_period(
                midnight(self.today),
                midnight(self.until + timedelta(days=1)),
                StudyScope.ANY,
            )
            + " (Membership)"
        )

    def test_dry_run_grants_nothing(self):
        out, err = self.run_command(
            "grant_unlimited_credits", *self.lab_args(), *self.period, "--dry-run"
        )
        self.assertEqual(
            out.splitlines(),
            [f"Would grant {self.label(lab)}: {self.description}" for lab in self.labs],
        )
        self.assertEqual(err, "")
        self.assertFalse(Lot.objects.exists())

    def test_grants_each_lab_from_midnight_to_midnight(self):
        out, _ = self.run_command(
            "grant_unlimited_credits",
            *self.lab_args(),
            *self.period,
            "--scope",
            StudyScope.EXTERNAL_ONLY,
            "--grant-type",
            GrantType.COMPLIMENTARY,
            "--notes",
            "Pilot",
            "--actor",
            "GRANTER@example.com",
        )
        lots = list(Lot.objects.order_by("lab__name"))
        self.assertEqual([lot.lab for lot in lots], self.labs)
        for lot in lots:
            self.assertTrue(lot.is_unlimited)
            self.assertEqual(lot.grant_type, GrantType.COMPLIMENTARY)
            self.assertEqual(lot.study_scope, StudyScope.EXTERNAL_ONLY)
            self.assertEqual(lot.granted_at, midnight(self.today))
            self.assertEqual(lot.expires_at, midnight(self.until + timedelta(days=1)))
            self.assertEqual(services.unlimited_last_day(lot), self.until)
            self.assertEqual(lot.notes, "Pilot")
            self.assertEqual(lot.created_by, self.staff)
            self.assertIn(f"Granted {self.label(lot.lab)} lot {lot.uuid}: ", out)

    def test_an_overlap_is_warned_about_and_granted(self):
        existing = services.grant_unlimited_credits(
            self.labs[0],
            GrantType.MEMBERSHIP,
            expires_at=timezone.now() + timedelta(days=10),
        )
        _, err = self.run_command(
            "grant_unlimited_credits", *self.lab_args(), *self.period
        )
        self.assertEqual(
            err.strip(),
            f"{self.label(self.labs[0])} already holds unlimited study credits "
            f"({services.describe_unlimited_lot(existing)}) overlapping this period. "
            "Granting anyway.",
        )
        self.assertEqual(Lot.objects.count(), 3)

    def test_until_before_start_is_refused(self):
        with self.assertRaisesMessage(
            CommandError, "--until cannot be before --start."
        ):
            self.run_command(
                "grant_unlimited_credits",
                *self.lab_args(),
                "--start",
                self.today.isoformat(),
                "--until",
                (self.today - timedelta(days=1)).isoformat(),
            )
        self.assertFalse(Lot.objects.exists())

    def test_a_period_already_over_is_refused_for_every_lab(self):
        yesterday = (self.today - timedelta(days=1)).isoformat()
        with self.assertRaisesMessage(CommandError, "2 of 2 lab(s) were not granted"):
            self.run_command(
                "grant_unlimited_credits",
                *self.lab_args(),
                "--start",
                yesterday,
                "--until",
                yesterday,
            )
        self.assertFalse(Lot.objects.exists())

    def test_a_failure_for_one_lab_still_grants_the_others(self):
        real = services.grant_unlimited_credits

        def fail_on_first_lab(lab, *args, **kwargs):
            if lab == self.labs[0]:
                raise ValueError("Boom.")
            return real(lab, *args, **kwargs)

        err = StringIO()
        with mock.patch.object(
            services, "grant_unlimited_credits", side_effect=fail_on_first_lab
        ):
            with self.assertRaisesMessage(
                CommandError,
                f"1 of 2 lab(s) were not granted: {self.label(self.labs[0])}",
            ):
                call_command(
                    "grant_unlimited_credits",
                    *self.lab_args(),
                    *self.period,
                    stdout=StringIO(),
                    stderr=err,
                    no_color=True,
                )
        self.assertIn(f"{self.label(self.labs[0])}: not granted. Boom.", err.getvalue())
        self.assertEqual([lot.lab for lot in Lot.objects.all()], [self.labs[1]])

    def test_refuses_an_unknown_lab_or_actor(self):
        with self.assertRaisesMessage(CommandError, "No lab with primary key 999999."):
            self.run_command("grant_unlimited_credits", "--lab", "999999", *self.period)
        researcher = User.objects.create_user("researcher@example.com", "pw")
        with self.assertRaisesMessage(
            CommandError, f"{researcher.username} is not a staff member."
        ):
            self.run_command(
                "grant_unlimited_credits",
                *self.lab_args(),
                *self.period,
                "--actor",
                researcher.username,
            )
        with self.assertRaisesMessage(CommandError, "No user with the email"):
            self.run_command(
                "grant_unlimited_credits",
                *self.lab_args(),
                *self.period,
                "--actor",
                "nobody@example.com",
            )
        self.assertFalse(Lot.objects.exists())

    def test_refuses_a_grant_type_an_unlimited_lot_cannot_have(self):
        for grant_type in (
            GrantType.STUDY_LICENSE,
            GrantType.TOP_UP,
            GrantType.DEFICIT,
        ):
            with self.subTest(grant_type=grant_type):
                with self.assertRaises(CommandError):
                    self.run_command(
                        "grant_unlimited_credits",
                        *self.lab_args(),
                        *self.period,
                        "--grant-type",
                        grant_type,
                    )
        self.assertFalse(Lot.objects.exists())


class GrantInterimMembershipCommandTestCase(CommandTestCase):
    def test_dry_run_lists_every_lot_and_grants_nothing(self):
        out, _ = self.run_command(
            "grant_interim_membership",
            *self.lab_args(self.labs[:1]),
            "--start",
            self.today.isoformat(),
            "--notes",
            "Fee waiver",
            "--dry-run",
        )
        plan = services.interim_membership_plan(starts_on=self.today)
        lines = services.describe_interim_membership_plan(
            plan, StudyScope.ANY, credits_only=False
        )
        self.assertEqual(len(lines), 13)
        self.assertEqual(
            out.splitlines(),
            [f"Would grant {self.label(self.labs[0])} 13 lot(s):"]
            + [f"  {line}" for line in lines],
        )
        self.assertFalse(Lot.objects.exists())

    def test_grants_each_lab_and_skips_one_already_a_member(self):
        services.grant_interim_membership(self.labs[0], starts_on=self.today)
        err = StringIO()
        with self.assertRaisesMessage(
            CommandError, f"1 of 2 lab(s) were skipped: {self.label(self.labs[0])}"
        ):
            call_command(
                "grant_interim_membership",
                *self.lab_args(),
                "--start",
                self.today.isoformat(),
                "--notes",
                "Paid, invoice 1234",
                "--actor",
                self.staff.username,
                stdout=StringIO(),
                stderr=err,
                no_color=True,
            )
        self.assertIn(
            f"Skipped: {self.labs[0].name} already holds unlimited study credits",
            err.getvalue(),
        )
        granted = Lot.objects.filter(lab=self.labs[1])
        self.assertEqual(granted.count(), 13)
        self.assertEqual({lot.created_by for lot in granted}, {self.staff})
        self.assertEqual(
            granted.get(granted_at=midnight(self.today), unit=Unit.POINT).notes,
            "Paid, invoice 1234, month 1 of 12",
        )
        self.assertEqual(granted.get(is_unlimited=True).notes, "Paid, invoice 1234")

    def test_credits_only_and_custom_months(self):
        out, _ = self.run_command(
            "grant_interim_membership",
            *self.lab_args(self.labs[:1]),
            "--start",
            self.today.isoformat(),
            "--months",
            "6",
            "--credits-only",
            "--notes",
            "Fee waiver",
        )
        lot = Lot.objects.get()
        self.assertTrue(lot.is_unlimited)
        self.assertEqual(lot.expires_at, midnight(plus_months(self.today, 6)))
        self.assertIn(f"Granted {self.label(self.labs[0])} 1 lot(s).", out)

    def test_notes_are_required(self):
        start = ["--start", self.today.isoformat()]
        with self.assertRaisesMessage(
            CommandError, "the following arguments are required: --notes"
        ):
            self.run_command("grant_interim_membership", *self.lab_args(), *start)
        with self.assertRaisesMessage(
            CommandError,
            "--notes cannot be blank: say whether the fee is waived or paid.",
        ):
            self.run_command(
                "grant_interim_membership", *self.lab_args(), *start, "--notes", "  "
            )
        self.assertFalse(Lot.objects.exists())

    def test_refuses_bad_amounts(self):
        start = ["--start", self.today.isoformat(), "--notes", "Fee waiver"]
        with self.assertRaisesMessage(CommandError, "--points-per-month must be more"):
            self.run_command(
                "grant_interim_membership",
                *self.lab_args(),
                *start,
                "--points-per-month",
                "0",
            )
        with self.assertRaisesMessage(CommandError, "at least one month"):
            self.run_command(
                "grant_interim_membership", *self.lab_args(), *start, "--months", "0"
            )
        self.assertFalse(Lot.objects.exists())


class AdminTestCase(TestCase):
    def setUp(self):
        self.client = Force2FAClient()
        self.admin_user = User.objects.create_superuser("unlimited-admin", "pw")
        GoogleAuthenticatorTOTP.objects.create(user=self.admin_user, activated=True)
        self.client.force_login(self.admin_user)
        self.labs = [make_lab(name=f"Lab {i}") for i in range(2)]
        self.url = reverse("admin:studies_lab_changelist")
        self.today = services.accounting_today()

    def errors(self, response):
        return str(response.context["form"].errors)


class GrantUnlimitedCreditsActionTestCase(AdminTestCase):
    def post(self, step=None, **overrides):
        data = {
            "action": "grant_unlimited_credits",
            "_selected_action": [lab.pk for lab in self.labs],
        }
        if step is not None:
            data.update(
                {
                    "_grant_step": step,
                    "grant_type": GrantType.MEMBERSHIP,
                    "study_scope": StudyScope.ANY,
                    "start_date": self.today.isoformat(),
                    "last_day": (self.today + timedelta(days=30)).isoformat(),
                    "notes": "Pilot",
                }
            )
            data.update(overrides)
        return self.client.post(self.url, data)

    def test_form_offers_only_grant_types_an_unlimited_lot_can_have(self):
        response = self.post()
        self.assertEqual(response.status_code, HTTPStatus.OK)
        choices = dict(response.context["form"].fields["grant_type"].choices)
        self.assertEqual(
            set(choices),
            {
                GrantType.MEMBERSHIP,
                GrantType.PROMOTIONAL,
                GrantType.COMPLIMENTARY,
                GrantType.ADJUSTMENT,
            },
        )
        self.assertEqual(response.context["labs"], self.labs)

    def test_review_saves_nothing(self):
        response = self.post("review")
        self.assertTrue(response.context["confirming"])
        description = services.describe_unlimited_period(
            midnight(self.today),
            midnight(self.today + timedelta(days=31)),
            StudyScope.ANY,
        )
        self.assertEqual(
            [row["lines"] for row in response.context["lab_rows"]],
            [[description], [description]],
        )
        self.assertContains(response, description)
        self.assertFalse(Lot.objects.exists())

    def test_review_ties_each_label_to_its_value(self):
        response = self.post("review")
        summary = response.context["summary"]
        self.assertTrue(summary)
        for number, (label, value) in enumerate(summary, start=1):
            with self.subTest(label=label):
                self.assertContains(
                    response,
                    f'<label for="summary-{number}">{label}:</label>',
                    html=True,
                )
                self.assertContains(
                    response,
                    f'<output id="summary-{number}">{value or "-"}</output>',
                    html=True,
                )

    def test_review_warns_about_an_overlap(self):
        existing = services.grant_unlimited_credits(
            self.labs[1],
            GrantType.MEMBERSHIP,
            expires_at=timezone.now() + timedelta(days=5),
        )
        response = self.post("review")
        self.assertTrue(response.context["confirming"])
        [warning] = response.context["review_warnings"]
        self.assertIn(
            f"Lab 1 already holds unlimited study credits "
            f"({services.describe_unlimited_lot(existing)}) that overlap this period.",
            warning,
        )
        # A warning does not stop the grant.
        self.post("confirm")
        self.assertEqual(Lot.objects.filter(lab=self.labs[1]).count(), 2)

    def test_confirm_grants_one_lot_per_lab(self):
        response = self.post("confirm", study_scope=StudyScope.INTERNAL_ONLY)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        lots = list(Lot.objects.order_by("lab__name"))
        self.assertEqual([lot.lab for lot in lots], self.labs)
        for lot in lots:
            self.assertTrue(lot.is_unlimited)
            self.assertEqual(lot.study_scope, StudyScope.INTERNAL_ONLY)
            self.assertEqual(lot.granted_at, midnight(self.today))
            self.assertEqual(lot.expires_at, midnight(self.today + timedelta(days=31)))
            self.assertEqual(lot.notes, "Pilot")
            self.assertEqual(lot.created_by, self.admin_user)
        ids = ",".join(str(lot.pk) for lot in lots)
        self.assertIn(f"id__in={ids}", response["Location"])
        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)],
            ["Granted 2 lot(s) to 2 lab(s)."],
        )

    def test_dates_are_checked(self):
        response = self.post(
            "confirm", last_day=(self.today - timedelta(days=1)).isoformat()
        )
        self.assertIn(
            "The last day cannot be before the start date.", self.errors(response)
        )
        yesterday = (self.today - timedelta(days=1)).isoformat()
        response = self.post("confirm", start_date=yesterday, last_day=yesterday)
        self.assertIn("The last day has already passed.", self.errors(response))
        self.assertFalse(Lot.objects.exists())

    def test_a_failure_for_one_lab_grants_nothing(self):
        real = services.grant_unlimited_credits

        def fail_on_last_lab(lab, *args, **kwargs):
            if lab == self.labs[-1]:
                raise ValueError("Boom.")
            return real(lab, *args, **kwargs)

        with mock.patch.object(
            services, "grant_unlimited_credits", side_effect=fail_on_last_lab
        ):
            response = self.post("confirm")
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn(
            "Lab 1: Boom. No lots were granted.",
            str(response.context["form"].non_field_errors()),
        )
        self.assertFalse(Lot.objects.exists())

    def test_actions_need_the_add_lot_permission(self):
        staff = User.objects.create_user("staff", "pw")
        staff.is_staff = True
        staff.save()
        staff.user_permissions.add(Permission.objects.get(codename="view_lab"))
        GoogleAuthenticatorTOTP.objects.create(user=staff, activated=True)
        self.client = Force2FAClient()
        self.client.force_login(staff)
        response = self.client.get(self.url)
        actions = site._registry[Lab].get_actions(response.wsgi_request)
        self.assertNotIn("grant_unlimited_credits", actions)
        self.assertNotIn("grant_membership", actions)
        self.post("confirm")
        self.assertFalse(Lot.objects.exists())

    def test_the_lot_forms_cannot_make_an_unlimited_lot(self):
        self.assertNotIn("is_unlimited", LotAdmin.add_fields)
        self.assertNotIn("is_unlimited", GrantLotsToLabsMixin.batch_grant_fields)
        self.client.post(
            reverse("admin:accounting_lot_add"),
            {
                "lab": self.labs[0].pk,
                "unit": Unit.STUDY_CREDIT,
                "study": "",
                "grant_type": GrantType.COMPLIMENTARY,
                "study_scope": StudyScope.ANY,
                "amount_granted": 1,
                "points_per_credit": 0,
                "is_unlimited": "on",
                "granted_at_0": self.today.isoformat(),
                "granted_at_1": "00:00:00",
                "expires_at_0": (self.today + timedelta(days=30)).isoformat(),
                "expires_at_1": "00:00:00",
                "consumption_priority": 0,
                "notes": "",
            },
        )
        lot = Lot.objects.get()
        self.assertFalse(lot.is_unlimited)
        self.assertEqual(lot.amount_remaining, 1)

    def test_an_unlimited_lot_s_change_page_offers_no_correction(self):
        lot = services.grant_unlimited_credits(
            self.labs[0],
            GrantType.MEMBERSHIP,
            expires_at=timezone.now() + timedelta(days=5),
        )
        response = self.client.get(
            reverse("admin:accounting_lot_change", args=[lot.pk])
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertNotIn("correct_lot_url", response.context)
        response = self.client.get(
            reverse("admin:accounting_lot_changelist") + "?is_unlimited__exact=1"
        )
        self.assertEqual(list(response.context["cl"].queryset), [lot])

    def test_an_unlimited_lot_s_correction_page_says_what_to_do_instead(self):
        lot = services.grant_unlimited_credits(
            self.labs[0],
            GrantType.MEMBERSHIP,
            expires_at=timezone.now() + timedelta(days=5),
        )
        url = reverse("admin:accounting_lot_correct", args=[lot.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertContains(response, "An unlimited credit lot cannot be corrected")
        for step in services.UNLIMITED_CORRECTION_HELP:
            self.assertContains(response, f"<li>{step}</li>", html=True)
        self.assertNotContains(response, "because it is a deficit or it has expired")

        response = self.client.post(url, {"amount": 1, "reason": "Give one back"})
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn(
            "Release this reservation",
            str(response.context["form"].non_field_errors()),
        )
        self.assertFalse(lot.entries.filter(entry_type=EntryType.ADJUSTMENT).exists())


class GrantMembershipActionTestCase(AdminTestCase):
    def post(self, step=None, **overrides):
        data = {
            "action": "grant_membership",
            "_selected_action": [lab.pk for lab in self.labs],
        }
        if step is not None:
            data.update(
                {
                    "_grant_step": step,
                    "start_date": self.today.isoformat(),
                    "months": 12,
                    "points_per_month": 100,
                    "validity_days": 183,
                    "study_scope": StudyScope.ANY,
                    "notes": "Interim membership",
                }
            )
            data.update(overrides)
        return self.client.post(self.url, data)

    def test_the_action_is_offered_as_granting_a_membership(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Grant a membership to selected labs")
        self.assertNotContains(response, "fee waiver")

    def test_review_lists_thirteen_lots_per_lab_and_saves_nothing(self):
        response = self.post("review")
        self.assertTrue(response.context["confirming"])
        rows = response.context["lab_rows"]
        self.assertEqual([len(row["lines"]) for row in rows], [13, 13])
        self.assertEqual(
            rows[0]["lines"][-1],
            services.describe_unlimited_period(
                midnight(self.today),
                midnight(plus_months(self.today, 12)),
                StudyScope.ANY,
            ),
        )
        self.assertFalse(Lot.objects.exists())

    def test_confirm_grants_every_lab_its_membership(self):
        response = self.post("confirm")
        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        for lab in self.labs:
            lots = Lot.objects.filter(lab=lab)
            self.assertEqual(lots.count(), 13)
            self.assertEqual(lots.filter(is_unlimited=True).count(), 1)
            self.assertEqual({lot.created_by for lot in lots}, {self.admin_user})
            self.assertEqual(
                lots.get(granted_at=midnight(self.today), unit=Unit.POINT).notes,
                "Interim membership, month 1 of 12",
            )
        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)],
            ["Granted 26 lot(s) to 2 lab(s)."],
        )

    def test_a_lab_already_a_member_must_be_unticked(self):
        services.grant_interim_membership(self.labs[1], starts_on=self.today)
        response = self.post("review")
        self.assertFalse(response.context["confirming"])
        errors = str(response.context["form"].non_field_errors())
        self.assertIn("Untick these labs and review again:", errors)
        self.assertIn("Lab 1 already holds unlimited study credits", errors)
        self.post("confirm")
        self.assertFalse(Lot.objects.filter(lab=self.labs[0]).exists())

    def test_credits_only(self):
        self.post("confirm", credits_only="on")
        self.assertEqual(Lot.objects.count(), 2)
        self.assertTrue(all(lot.is_unlimited for lot in Lot.objects.all()))

    def test_a_membership_already_over_is_refused(self):
        response = self.post(
            "confirm", start_date=(self.today - timedelta(days=400)).isoformat()
        )
        self.assertIn("This membership would already be over.", self.errors(response))
        self.assertFalse(Lot.objects.exists())

    def test_notes_are_required(self):
        for notes in ("", "   "):
            with self.subTest(notes=notes):
                response = self.post("review", notes=notes)
                self.assertFalse(response.context["confirming"])
                self.assertIn("notes", response.context["form"].errors)
                response = self.post("confirm", notes=notes)
                self.assertIn("notes", response.context["form"].errors)
        self.assertFalse(Lot.objects.exists())


@override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_LONG_AGO)
class StudyCreditAssignmentAdminTestCase(AdminTestCase):
    def setUp(self):
        super().setUp()
        services.grant(
            self.labs[0],
            1,
            Unit.STUDY_CREDIT,
            GrantType.COMPLIMENTARY,
            points_per_credit=200,
        )
        self.study = make_study(self.labs[0])
        self.assignment = services.check_and_reserve_study_credit(self.study)
        self.change_url = reverse(
            "admin:accounting_studycreditassignment_change", args=[self.assignment.pk]
        )
        self.release_url = reverse(
            "admin:accounting_studycreditassignment_release", args=[self.assignment.pk]
        )

    def test_is_read_only(self):
        request = self.client.get(self.change_url).wsgi_request
        model_admin = site._registry[StudyCreditAssignment]
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request, self.assignment))
        self.assertFalse(model_admin.has_delete_permission(request, self.assignment))
        response = self.client.get(
            reverse("admin:accounting_studycreditassignment_changelist")
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)

    def test_a_reserved_credit_links_to_its_release(self):
        response = self.client.get(self.change_url)
        self.assertContains(response, f'href="{self.release_url}"')
        self.assertContains(response, "Release this reservation")

    def test_release_needs_a_reason(self):
        response = self.client.post(self.release_url, {"reason": ""})
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("reason", response.context["form"].errors)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.status, AssignmentStatus.RESERVED)

    def test_release_gives_the_credit_back_as_the_staff_member(self):
        response = self.client.post(self.release_url, {"reason": "Lab withdrew it"})
        self.assertRedirects(response, self.change_url, fetch_redirect_response=False)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.status, AssignmentStatus.RELEASED)
        self.assertEqual(self.assignment.released_by, self.admin_user)
        self.assertEqual(
            self.assignment.release_entry.memo,
            f"Released from study {self.study.uuid}; Lab withdrew it",
        )
        self.assertEqual(services.lab_credit_balance(self.labs[0]), 1)
        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)],
            [f"Released the study credit reserved for {self.study.name}."],
        )
        # Released, so no link, and a second release is refused.
        self.assertNotContains(
            self.client.get(self.change_url), "Release this reservation"
        )
        response = self.client.post(self.release_url, {"reason": "Again"})
        self.assertIn(
            "Only a reserved study credit can be released; this one is released.",
            str(response.context["form"].non_field_errors()),
        )

    def test_release_needs_the_change_permission(self):
        staff = User.objects.create_user("viewer", "pw")
        staff.is_staff = True
        staff.save()
        staff.user_permissions.add(
            Permission.objects.get(codename="view_studycreditassignment")
        )
        GoogleAuthenticatorTOTP.objects.create(user=staff, activated=True)
        self.client = Force2FAClient()
        self.client.force_login(staff)
        response = self.client.get(self.change_url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertNotContains(response, "Release this reservation")
        response = self.client.post(self.release_url, {"reason": "Stuck"})
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.status, AssignmentStatus.RESERVED)
