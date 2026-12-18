"""Tests for settlement of tallied status (accounting spec P17)."""

from datetime import date, datetime, timedelta
from io import StringIO
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from accounts.models import Child, User
from studies.helpers import ResponseEligibility
from studies.models import (
    ACCEPTED,
    PENDING,
    REJECTED,
    ConsentRuling,
    Lab,
    Response,
    Study,
    StudyType,
)
from studies.queries import get_unsettled_pending_consent_tallied
from studies.settlement import (
    SETTLEMENT_RUN_HOUR,
    can_settle,
    expected_settlement_time,
    settle_due_responses,
    settlement_has_started,
)
from studies.tasks import settle_due_responses as settle_due_responses_task

ET = ZoneInfo("America/New_York")
# A settlement start date early enough for every response in these tests to settle
LONG_AGO = datetime(2020, 1, 1, tzinfo=ET)


@override_settings(
    ACCOUNTING_TALLY_SETTLEMENT_DAYS=14,
    ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT=LONG_AGO,
)
class TallySettlementTestCase(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(
            name="Settlement Lab", institution="Test", contact_email="s@lab.com"
        )
        self.internal_study = Study.objects.create(
            name="Internal Study",
            lab=self.lab,
            study_type=StudyType.get_ember_frame_player(),
        )
        self.external_study = Study.objects.create(
            name="External Study",
            lab=self.lab,
            study_type=StudyType.get_external(),
        )
        self.researcher = User.objects.create(
            username="researcher@example.com", is_active=True, is_researcher=True
        )
        self.parent = User.objects.create(username="parent@example.com", is_active=True)
        self.child = Child.objects.create(
            user=self.parent, birthday=date.today() - timedelta(days=365)
        )
        self.now = timezone.now()

    def _make_response(self, study=None, age_days=0, **fields):
        """A complete, eligible response created `age_days` ago (tallied while pending)."""
        study = study or self.internal_study
        fields = {
            "completed": True,
            "completed_consent_frame": True,
            "is_preview": False,
            **fields,
        }
        r = Response.objects.create(
            study=study, child=self.child, study_type=study.study_type, **fields
        )
        r.eligibility = [ResponseEligibility.ELIGIBLE]
        r.save()
        if age_days:
            Response.objects.filter(pk=r.pk).update(
                date_created=self.now - timedelta(days=age_days)
            )
        r.refresh_from_db()
        return r

    def _rule(self, response, action):
        return ConsentRuling.objects.create(
            response=response, action=action, arbiter=self.researcher
        )

    def _settle(self, **kwargs):
        return settle_due_responses(now=self.now, **kwargs)

    # --- inside the window ---

    def test_response_inside_window_flips_freely_in_both_directions(self):
        r = self._make_response(age_days=13)
        self.assertTrue(r.is_tallied)  # pending consent counts as tallied

        self._rule(r, REJECTED)
        r.refresh_from_db()
        self.assertFalse(r.is_tallied)

        self._rule(r, ACCEPTED)
        r.refresh_from_db()
        self.assertTrue(r.is_tallied)

        r.is_tallied_researcher_override = False
        r.save()
        r.is_tallied_researcher_override = True
        r.save()
        r.refresh_from_db()
        self.assertTrue(r.is_tallied_researcher_override)

        self._settle()
        r.refresh_from_db()
        self.assertIsNone(r.tally_settled_at)

    def test_window_boundary(self):
        just_inside = self._make_response()
        Response.objects.filter(pk=just_inside.pk).update(
            date_created=self.now - timedelta(days=14) + timedelta(seconds=1)
        )
        just_outside = self._make_response()
        Response.objects.filter(pk=just_outside.pk).update(
            date_created=self.now - timedelta(days=14) - timedelta(seconds=1)
        )

        result = self._settle()

        self.assertEqual(result.settled, 1)
        just_inside.refresh_from_db()
        just_outside.refresh_from_db()
        self.assertIsNone(just_inside.tally_settled_at)
        self.assertEqual(just_outside.tally_settled_at, self.now)

    # --- what a response settles as ---

    def test_settles_as_whatever_compute_is_tallied_said(self):
        accepted = self._make_response(age_days=15)
        self._rule(accepted, ACCEPTED)
        rejected = self._make_response(age_days=15)
        self._rule(rejected, REJECTED)
        incomplete = self._make_response(age_days=15)
        incomplete.completed = False
        incomplete.save()
        external = self._make_response(study=self.external_study, age_days=15)

        result = self._settle()

        self.assertEqual(result.settled, 4)
        self.assertEqual(result.settled_tallied, 2)
        self.assertEqual(result.settled_untallied, 2)
        for r, expected in (
            (accepted, True),
            (rejected, False),
            (incomplete, False),
            (external, True),
        ):
            r.refresh_from_db()
            self.assertEqual(r.tally_settled_at, self.now)
            self.assertEqual(r.is_tallied, expected)

    def test_internal_response_with_pending_consent_settles_as_tallied(self):
        """The business rule: a lab is charged for sessions it never got round to reviewing."""
        r = self._make_response(age_days=15)
        self.assertTrue(r.pending_consent_judgement)

        self._settle()

        r.refresh_from_db()
        self.assertIsNotNone(r.tally_settled_at)
        self.assertTrue(r.is_tallied)
        self.assertTrue(r.effective_is_tallied)

    def test_drifted_stored_value_settles_as_computed_value(self):
        r = self._make_response(age_days=15)
        # Simulate drift: some path changed is_tallied without going through the signals.
        Response.objects.filter(pk=r.pk).update(is_tallied=False)

        result = self._settle()

        r.refresh_from_db()
        self.assertTrue(r.is_tallied)
        self.assertEqual(result.corrected, 1)

    def test_researcher_override_is_kept_at_settlement(self):
        r = self._make_response(age_days=15)
        r.is_tallied_researcher_override = False
        r.save()

        self._settle()

        r.refresh_from_db()
        self.assertTrue(r.is_tallied)
        self.assertFalse(r.is_tallied_researcher_override)
        self.assertFalse(r.effective_is_tallied)

    def test_totals_use_effective_tallied_status(self):
        """An override changes which total a response counts in, but isn't a correction."""
        overridden_untallied = self._make_response(age_days=15)
        overridden_untallied.is_tallied_researcher_override = False
        overridden_untallied.save()
        for _ in range(2):
            overridden_tallied = self._make_response(age_days=15, completed=False)
            overridden_tallied.is_tallied_researcher_override = True
            overridden_tallied.save()

        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                result = settle_due_responses(dry_run=dry_run)
                self.assertEqual(result.settled_tallied, 2)
                self.assertEqual(result.settled_untallied, 1)
                self.assertEqual(result.corrected, 0)

        # The system's value is still what gets frozen
        overridden_untallied.refresh_from_db()
        overridden_tallied.refresh_from_db()
        self.assertTrue(overridden_untallied.is_tallied)
        self.assertFalse(overridden_tallied.is_tallied)

    # --- after settlement ---

    def test_consent_ruling_after_settlement_is_recorded_but_changes_nothing(self):
        r = self._make_response(age_days=15)
        self._settle()

        ruling = self._rule(r, REJECTED)

        self.assertTrue(ConsentRuling.objects.filter(pk=ruling.pk).exists())
        r.refresh_from_db()
        self.assertEqual(r.most_recent_ruling, REJECTED)
        self.assertTrue(r.compute_is_tallied())
        self.assertTrue(r.is_tallied)

    def test_consent_ruling_on_stale_instance_after_settlement_changes_nothing(self):
        r = self._make_response(age_days=15)
        stale = Response.objects.get(pk=r.pk)  # loaded before settlement
        self._settle()

        ConsentRuling.objects.create(
            response=stale, action=REJECTED, arbiter=self.researcher
        )

        r.refresh_from_db()
        self.assertTrue(r.is_tallied)

    def test_accepting_after_settlement_does_not_tally_a_rejected_response(self):
        r = self._make_response(age_days=15)
        self._rule(r, REJECTED)
        self._settle()

        self._rule(r, ACCEPTED)

        r.refresh_from_db()
        self.assertFalse(r.is_tallied)

    def test_response_save_after_settlement_does_not_recompute(self):
        r = self._make_response(age_days=15)
        self._settle()

        r.refresh_from_db()
        r.eligibility = [ResponseEligibility.INELIGIBLE_OLD]
        r.save()

        r.refresh_from_db()
        self.assertTrue(r.is_tallied)
        self.assertEqual(r.tally_settled_at, self.now)

    def test_stale_instance_save_does_not_unsettle(self):
        r = self._make_response(age_days=15)
        stale = Response.objects.get(pk=r.pk)
        self._settle()

        stale.researcher_star = True
        stale.save()

        r.refresh_from_db()
        self.assertTrue(r.researcher_star)
        self.assertEqual(r.tally_settled_at, self.now)
        self.assertTrue(r.is_tallied)

    def test_override_on_settled_response_raises(self):
        r = self._make_response(age_days=15)
        self._settle()
        r.refresh_from_db()

        for value in (False, True):
            r.is_tallied_researcher_override = value
            with self.assertRaises(ValidationError) as cm:
                r.save()
            self.assertIn("is_tallied_researcher_override", cm.exception.message_dict)
            with self.assertRaises(ValidationError):
                r.full_clean()

        self.assertIsNone(Response.objects.get(pk=r.pk).is_tallied_researcher_override)

    def test_override_on_stale_instance_of_settled_response_raises(self):
        r = self._make_response(age_days=15)
        stale = Response.objects.get(pk=r.pk)
        self._settle()

        stale.is_tallied_researcher_override = False
        with self.assertRaises(ValidationError):
            stale.save()

    def test_clearing_existing_override_on_settled_response_raises(self):
        r = self._make_response(age_days=15)
        r.is_tallied_researcher_override = False
        r.save()
        self._settle()
        r.refresh_from_db()

        r.is_tallied_researcher_override = None
        with self.assertRaises(ValidationError):
            r.save()

    def test_save_with_unchanged_override_on_settled_response_is_allowed(self):
        r = self._make_response(age_days=15)
        r.is_tallied_researcher_override = True
        r.save()
        self._settle()
        r.refresh_from_db()

        r.researcher_session_status = "session_complete"
        r.save()

        r.refresh_from_db()
        self.assertEqual(r.researcher_session_status, "session_complete")

    def test_changing_setting_afterwards_does_not_unsettle(self):
        r = self._make_response(age_days=15)
        self._settle()
        r.refresh_from_db()
        stamped = r.tally_settled_at

        with override_settings(ACCOUNTING_TALLY_SETTLEMENT_DAYS=30):
            result = settle_due_responses(now=self.now + timedelta(days=1))
            self.assertEqual(result.settled, 0)
            r.refresh_from_db()
            self.assertEqual(r.tally_settled_at, stamped)
            self._rule(r, REJECTED)
            r.refresh_from_db()
            self.assertTrue(r.is_tallied)
            r.is_tallied_researcher_override = False
            with self.assertRaises(ValidationError):
                r.save()

    def test_shortening_setting_settles_more_responses(self):
        r = self._make_response(age_days=10)
        with override_settings(ACCOUNTING_TALLY_SETTLEMENT_DAYS=7):
            self._settle()
        r.refresh_from_db()
        self.assertIsNotNone(r.tally_settled_at)

    # --- the job ---

    def test_job_is_idempotent(self):
        responses = [self._make_response(age_days=15) for _ in range(3)]
        first = self._settle()
        second = settle_due_responses(now=self.now + timedelta(hours=1))

        self.assertEqual(first.settled, 3)
        self.assertEqual(second.settled, 0)
        for r in responses:
            r.refresh_from_db()
            self.assertEqual(r.tally_settled_at, self.now)

    def test_job_is_batched(self):
        responses = [self._make_response(age_days=15) for _ in range(5)]
        self._make_response(age_days=1)

        with self.assertNumQueries(
            # per batch: savepoint, select, prefetch, update, release
            3 * 5
            # final empty batch: savepoint, select, release
            + 3
        ):
            result = self._settle(batch_size=2)

        self.assertEqual(result.settled, 5)
        for r in responses:
            r.refresh_from_db()
            self.assertIsNotNone(r.tally_settled_at)

    def test_dry_run_writes_nothing(self):
        r = self._make_response(age_days=15)
        result = self._settle(dry_run=True)
        self.assertEqual(result.settled, 1)
        r.refresh_from_db()
        self.assertIsNone(r.tally_settled_at)

    def test_since_limits_the_pass(self):
        old = self._make_response(age_days=40)
        recent = self._make_response(age_days=20)

        result = self._settle(since=self.now - timedelta(days=30))

        self.assertEqual(result.settled, 1)
        old.refresh_from_db()
        recent.refresh_from_db()
        self.assertIsNone(old.tally_settled_at)
        self.assertIsNotNone(recent.tally_settled_at)

    def test_celery_task_settles_due_responses(self):
        r = self._make_response(age_days=15)
        summary = settle_due_responses_task()
        self.assertEqual(summary["settled"], 1)
        r.refresh_from_db()
        self.assertIsNotNone(r.tally_settled_at)

    def test_nightly_beat_schedule_is_registered(self):
        task = PeriodicTask.objects.get(task="studies.tasks.settle_due_responses")
        self.assertTrue(task.enabled)
        self.assertEqual(task.crontab.minute, "0")
        # The run time shown to researchers (studies.settlement.next_settlement_run) assumes
        # the job runs at SETTLEMENT_RUN_HOUR in TIME_ZONE, not the crontab default of UTC.
        self.assertEqual(task.crontab.hour, str(SETTLEMENT_RUN_HOUR))
        self.assertEqual(str(task.crontab.timezone), settings.TIME_ZONE)

    # --- the start date ---

    def _make_response_at(self, date_created):
        r = self._make_response()
        Response.objects.filter(pk=r.pk).update(date_created=date_created)
        r.refresh_from_db()
        return r

    def test_only_responses_created_since_the_start_date_settle(self):
        start = datetime(2027, 1, 1, tzinfo=ET)
        before = self._make_response_at(start - timedelta(seconds=1))
        at_start = self._make_response_at(start)
        after = self._make_response_at(start + timedelta(days=1))

        with override_settings(ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT=start):
            self.assertFalse(can_settle(before.date_created))
            self.assertTrue(can_settle(at_start.date_created))
            result = settle_due_responses(now=start + timedelta(days=365))

        self.assertEqual(result.settled, 2)
        for r, settles in ((before, False), (at_start, True), (after, True)):
            r.refresh_from_db()
            self.assertEqual(r.is_tally_settled, settles)

        # The earlier response's tallied status can still be changed, both ways
        self._rule(before, REJECTED)
        before.refresh_from_db()
        self.assertFalse(before.is_tallied)
        before.is_tallied_researcher_override = True
        before.save()
        before.refresh_from_db()
        self.assertTrue(before.effective_is_tallied)

    def test_first_settlement_is_the_night_the_first_window_closes(self):
        start = datetime(2027, 1, 1, tzinfo=ET)
        self._make_response_at(start - timedelta(days=100))
        first = self._make_response_at(start)
        with override_settings(ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT=start):
            self.assertEqual(
                settle_due_responses(now=datetime(2027, 1, 14, 1, tzinfo=ET)).settled, 0
            )
            run = datetime(2027, 1, 15, 1, tzinfo=ET)
            self.assertEqual(expected_settlement_time(start), run)
            self.assertEqual(settle_due_responses(now=run).settled, 1)
        first.refresh_from_db()
        self.assertEqual(first.tally_settled_at, run)

    def test_settlement_has_started(self):
        start = datetime(2027, 1, 1, tzinfo=ET)
        with override_settings(ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT=start):
            self.assertFalse(settlement_has_started(start - timedelta(seconds=1)))
            self.assertTrue(settlement_has_started(start))

    def test_celery_task_settles_nothing_before_the_start_date(self):
        r = self._make_response(age_days=100)
        with override_settings(
            ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT=self.now + timedelta(days=1)
        ):
            self.assertEqual(settle_due_responses_task()["settled"], 0)
        r.refresh_from_db()
        self.assertIsNone(r.tally_settled_at)

    def test_start_date_can_only_be_ignored_in_a_dry_run(self):
        r = self._make_response(age_days=100)
        with override_settings(
            ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT=self.now + timedelta(days=1)
        ):
            self.assertEqual(self._settle(dry_run=True).settled, 0)
            self.assertEqual(self._settle(dry_run=True, ignore_start=True).settled, 1)
            with self.assertRaises(ValueError):
                self._settle(ignore_start=True)

            out = StringIO()
            call_command(
                "settle_responses", "--dry-run", "--ignore-start-date", stdout=out
            )
            self.assertIn("Due: 1 responses.", out.getvalue())
            self.assertIn("ignored for this dry run", out.getvalue())
            self.assertIn("Would settle 1 responses", out.getvalue())
            with self.assertRaises(CommandError):
                call_command("settle_responses", "--ignore-start-date")

            out = StringIO()
            call_command("settle_responses", stdout=out)
            self.assertIn("Settled 0 responses", out.getvalue())
        r.refresh_from_db()
        self.assertIsNone(r.tally_settled_at)

    # --- the management command ---

    def test_command_dry_run(self):
        r = self._make_response(age_days=15)
        out = StringIO()
        call_command("settle_responses", "--dry-run", stdout=out)
        self.assertIn("Would settle 1 responses", out.getvalue())
        r.refresh_from_db()
        self.assertIsNone(r.tally_settled_at)

    def test_command_settles_with_since(self):
        old = self._make_response(age_days=40)
        recent = self._make_response(age_days=20)
        since = (timezone.now() - timedelta(days=30)).date().isoformat()
        out = StringIO()
        call_command("settle_responses", "--since", since, stdout=out)
        self.assertIn("Settled 1 responses", out.getvalue())
        old.refresh_from_db()
        recent.refresh_from_db()
        self.assertIsNone(old.tally_settled_at)
        self.assertIsNotNone(recent.tally_settled_at)

    # Responses the Individual Responses page warns about

    def test_counts_only_unsettled_tallied_responses_awaiting_consent(self):
        self._make_response(age_days=10)
        self._make_response(age_days=2)
        oldest_pending = self._make_response(age_days=11)
        self._rule(oldest_pending, PENDING)  # an explicit pending ruling counts too
        self._rule(self._make_response(age_days=12), ACCEPTED)
        self._rule(self._make_response(age_days=12), REJECTED)
        self._make_response(age_days=12, is_preview=True)
        self._make_response(age_days=12, completed=False)  # pending but not tallied
        self._make_response(age_days=30)  # pending, but settled below
        self._settle()

        result = get_unsettled_pending_consent_tallied(self.internal_study)
        self.assertEqual(result["count"], 3)
        self.assertEqual(result["earliest_date_created"], oldest_pending.date_created)

        # Responses from before settlement started never settle, so they aren't counted
        with override_settings(
            ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT=self.now - timedelta(days=5)
        ):
            result = get_unsettled_pending_consent_tallied(self.internal_study)
        self.assertEqual(result["count"], 1)


@override_settings(ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT=LONG_AGO)
class ExpectedSettlementTimeTestCase(TestCase):
    """When researchers are told a response will settle: the first 1am (ET) run after the window."""

    ET = ET

    def _expected(self, created_local):
        return timezone.localtime(
            expected_settlement_time(created_local.replace(tzinfo=self.ET))
        )

    @override_settings(ACCOUNTING_TALLY_SETTLEMENT_DAYS=14)
    def test_afternoon_response_settles_the_night_after_its_window_closes(self):
        self.assertEqual(
            self._expected(datetime(2026, 6, 1, 15, 0)),
            datetime(2026, 6, 16, 1, 0, tzinfo=self.ET),
        )

    @override_settings(ACCOUNTING_TALLY_SETTLEMENT_DAYS=14)
    def test_response_just_after_midnight_settles_the_same_night_its_window_closes(
        self,
    ):
        self.assertEqual(
            self._expected(datetime(2026, 6, 1, 0, 30)),
            datetime(2026, 6, 15, 1, 0, tzinfo=self.ET),
        )

    @override_settings(ACCOUNTING_TALLY_SETTLEMENT_DAYS=14)
    def test_window_closing_exactly_at_run_time_waits_for_the_next_run(self):
        # due_responses requires date_created < cutoff, so the 1am run that coincides with the
        # end of the window doesn't settle it
        self.assertEqual(
            self._expected(datetime(2026, 6, 1, 1, 0)),
            datetime(2026, 6, 16, 1, 0, tzinfo=self.ET),
        )

    @override_settings(ACCOUNTING_TALLY_SETTLEMENT_DAYS=14)
    def test_run_time_stays_at_1am_local_across_a_clock_change(self):
        # US clocks go forward on 2026-03-08
        self.assertEqual(
            self._expected(datetime(2026, 3, 1, 15, 0)),
            datetime(2026, 3, 16, 1, 0, tzinfo=self.ET),
        )

    @override_settings(ACCOUNTING_TALLY_SETTLEMENT_DAYS=14)
    def test_overdue_response_is_expected_at_the_next_run(self):
        # Window closed long ago but the response hasn't settled (e.g. settle_responses was
        # run with --since): the next nightly run settles it.
        created = datetime(2026, 1, 1, 15, 0, tzinfo=self.ET)
        for now, next_run in (
            (datetime(2026, 6, 1, 15, 0), datetime(2026, 6, 2, 1, 0)),
            (datetime(2026, 6, 1, 0, 30), datetime(2026, 6, 1, 1, 0)),
            (datetime(2026, 6, 1, 1, 0), datetime(2026, 6, 2, 1, 0)),
        ):
            with self.subTest(now=now):
                self.assertEqual(
                    timezone.localtime(
                        expected_settlement_time(created, now.replace(tzinfo=self.ET))
                    ),
                    next_run.replace(tzinfo=self.ET),
                )

    @override_settings(ACCOUNTING_TALLY_SETTLEMENT_DAYS=14)
    def test_now_does_not_change_a_settlement_still_to_come(self):
        created = datetime(2026, 6, 1, 15, 0, tzinfo=self.ET)
        self.assertEqual(
            expected_settlement_time(created, datetime(2026, 6, 3, tzinfo=self.ET)),
            expected_settlement_time(created),
        )

    @override_settings(ACCOUNTING_TALLY_SETTLEMENT_DAYS=14)
    def test_expected_time_matches_when_the_job_settles_it(self):
        lab = Lab.objects.create(
            name="Lab", institution="Test", contact_email="l@lab.com"
        )
        study = Study.objects.create(
            name="Study", lab=lab, study_type=StudyType.get_ember_frame_player()
        )
        parent = User.objects.create(username="p@example.com", is_active=True)
        child = Child.objects.create(user=parent, birthday=date(2025, 1, 1))
        response = Response.objects.create(
            study=study, child=child, study_type=study.study_type
        )
        Response.objects.filter(pk=response.pk).update(
            date_created=datetime(2026, 6, 1, 15, 0, tzinfo=self.ET)
        )
        response.refresh_from_db()
        run = expected_settlement_time(response.date_created)
        settle_due_responses(now=run - timedelta(days=1))
        response.refresh_from_db()
        self.assertIsNone(response.tally_settled_at)
        settle_due_responses(now=run)
        response.refresh_from_db()
        self.assertEqual(response.tally_settled_at, run)
