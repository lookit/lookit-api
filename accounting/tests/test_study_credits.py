"""Study credits and the submission gate, credits only (Stage 3b: P13 to P16, P21, P26).

Studies move through their real workflow (``study.submit(user=...)`` and so on), so these
tests cover the hooks in studies/workflow.py as well as the services behind them. Retract
and archive release a credit once the transition commits, so those run inside
captureOnCommitCallbacks(execute=True), which runs the callbacks as a commit would.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.messages import constants as message_levels
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_dynamic_fixture import G
from guardian.shortcuts import assign_perm
from parameterized import parameterized

from accounting import services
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
from accounting.tasks import expire_lots
from accounting.tests import (
    CUTOVER_LONG_AGO,
    CUTOVER_TO_COME,
    drop_constraint,
    make_lab,
    make_study,
)
from accounts.models import User
from accounts.tests.test_accounts import Force2FAClient
from studies.models import Study, StudyLog
from studies.permissions import StudyPermission


def grant_credits(
    lab, amount=1, *, points_per_credit=200, study_scope=StudyScope.ANY, **kwargs
):
    kwargs.setdefault("grant_type", GrantType.COMPLIMENTARY)
    return services.grant(
        lab,
        amount,
        Unit.STUDY_CREDIT,
        points_per_credit=points_per_credit,
        study_scope=study_scope,
        **kwargs,
    )


def grant_unlimited(lab, *, study_scope=StudyScope.ANY, granted_at=None, days=30):
    return services.grant_unlimited_credits(
        lab,
        GrantType.MEMBERSHIP,
        granted_at=granted_at,
        expires_at=timezone.now() + timedelta(days=days),
        study_scope=study_scope,
    )


def lapse(lot):
    """Move a lot's expiry into the past, as if its period had run out."""
    Lot.objects.filter(pk=lot.pk).update(
        granted_at=timezone.now() - timedelta(days=10),
        expires_at=timezone.now() - timedelta(seconds=1),
    )
    lot.refresh_from_db()


@override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_LONG_AGO)
class StudyCreditTestCase(TestCase):
    """The gate on, notification emails stubbed out, one lab, a researcher and staff."""

    def setUp(self):
        send_mail = patch("studies.models.send_mail")
        send_mail.start()
        self.addCleanup(send_mail.stop)
        self.lab = make_lab()
        self.researcher = G(User, is_active=True, is_researcher=True)
        self.staff = G(User, is_active=True, is_staff=True)

    def make_study(self, *, external=False):
        return make_study(self.lab, external=external, comments_extra={})

    def submit(self, study):
        study.submit(user=self.researcher)

    def resubmit(self, study):
        study.resubmit(user=self.researcher)

    def reject(self, study):
        study.reject(user=self.staff)

    def committed(self, study, trigger, user):
        """Run a transition that releases the study's credit after commit."""
        with self.captureOnCommitCallbacks(execute=True):
            getattr(study, trigger)(user=user)

    def approve(self, study):
        study.approve(user=self.staff)

    def retract(self, study):
        self.committed(study, "retract", self.researcher)

    def archive(self, study):
        self.committed(study, "archive", self.researcher)

    def assignment(self, study):
        return StudyCreditAssignment.objects.get(study=study)

    def entries(self, lot):
        return list(
            LedgerEntry.objects.filter(lot=lot)
            .order_by("id")
            .values_list("entry_type", "amount")
        )

    def allowances(self, study):
        return Lot.objects.filter(study=study, grant_type=GrantType.STUDY_ALLOWANCE)

    def assertNoViolations(self):
        self.assertEqual([str(v) for v in check_invariants()], [])

    def assertStateIs(self, study, state):
        self.assertEqual(study.state, state)
        self.assertEqual(Study.objects.get(pk=study.pk).state, state)


class SubmissionGateTestCase(StudyCreditTestCase):
    def test_lab_with_no_credits_cannot_submit(self):
        study = self.make_study()
        with self.assertRaises(services.InsufficientStudyCredits) as raised:
            self.submit(study)
        self.assertEqual(
            str(raised.exception),
            f'Cannot submit the study "{study.name}" ({study.id}): your lab\'s study '
            "credit balance for internal studies is 0. Please contact "
            f"{services.SUPPORT_CONTACT} for study credits.",
        )
        self.assertStateIs(study, "created")
        self.assertFalse(StudyCreditAssignment.objects.exists())

    def test_one_credit_admits_one_study_but_not_a_second(self):
        lot = grant_credits(self.lab)
        first, second = self.make_study(), self.make_study()

        self.submit(first)
        self.assertStateIs(first, "submitted")
        with self.assertRaisesMessage(
            services.InsufficientStudyCredits,
            "your lab's study credit balance for internal studies is 0.",
        ):
            self.submit(second)
        self.assertStateIs(second, "created")

        lot.refresh_from_db()
        self.assertEqual(lot.amount_remaining, 0)
        self.assertEqual(
            self.entries(lot), [(EntryType.GRANT, 1), (EntryType.CONSUME, -1)]
        )
        assignment = self.assignment(first)
        self.assertEqual(assignment.status, AssignmentStatus.RESERVED)
        self.assertEqual(assignment.lot, lot)
        self.assertEqual(assignment.lab, self.lab)
        self.assertEqual(assignment.points_per_credit, 200)
        self.assertEqual(assignment.reserved_by, self.researcher)
        self.assertIsNotNone(assignment.reserved_at)
        consume = assignment.reserve_entry
        self.assertEqual((consume.entry_type, consume.amount), (EntryType.CONSUME, -1))
        self.assertEqual(consume.study, first)
        self.assertEqual(consume.memo, f"Reserved for study {first.uuid}")
        self.assertFalse(StudyCreditAssignment.objects.filter(study=second).exists())
        self.assertNoViolations()

    def test_message_names_the_balance(self):
        grant_credits(self.lab, 3)
        study = self.make_study()
        for _ in range(3):
            self.submit(self.make_study())
        with self.assertRaisesMessage(
            services.InsufficientStudyCredits,
            f'Cannot submit the study "{study.name}" ({study.id}): your lab\'s study '
            "credit balance for internal studies is 0.",
        ):
            self.submit(study)

    def test_reserve_is_idempotent(self):
        lot = grant_credits(self.lab, 2)
        study = self.make_study()
        self.submit(study)
        again = services.check_and_reserve_study_credit(study, actor=self.researcher)
        self.assertEqual(again, self.assignment(study))
        lot.refresh_from_db()
        self.assertEqual(lot.amount_remaining, 1)
        self.assertEqual(
            LedgerEntry.objects.filter(entry_type=EntryType.CONSUME).count(), 1
        )

    def test_submit_retract_resubmit_consumes_one_credit(self):
        lot = grant_credits(self.lab, 2)
        study = self.make_study()
        self.submit(study)
        self.retract(study)
        self.resubmit(study)

        lot.refresh_from_db()
        self.assertEqual(lot.amount_remaining, 1)
        self.assertEqual(services.lab_credit_balance(self.lab), 1)
        self.assertEqual(
            self.entries(lot),
            [
                (EntryType.GRANT, 2),
                (EntryType.CONSUME, -1),
                (EntryType.RELEASE, 1),
                (EntryType.CONSUME, -1),
            ],
        )
        self.assertEqual(
            list(
                StudyCreditAssignment.objects.filter(study=study)
                .order_by("id")
                .values_list("status", flat=True)
            ),
            [AssignmentStatus.RELEASED, AssignmentStatus.RESERVED],
        )
        self.assertNoViolations()

    def test_reject_then_resubmit_costs_nothing_further(self):
        lot = grant_credits(self.lab)
        study = self.make_study()
        self.submit(study)
        assignment = self.assignment(study)
        self.reject(study)
        # The lab has no credits left; the study keeps the one it already holds.
        self.resubmit(study)

        self.assertStateIs(study, "submitted")
        self.assertEqual(self.assignment(study), assignment)
        self.assertEqual(self.assignment(study).status, AssignmentStatus.RESERVED)
        self.assertEqual(
            self.entries(lot), [(EntryType.GRANT, 1), (EntryType.CONSUME, -1)]
        )
        self.assertNoViolations()

    def test_a_lapsed_credit_admits_nothing(self):
        lot = grant_credits(self.lab)
        lapse(lot)
        with self.assertRaises(services.InsufficientStudyCredits):
            self.submit(self.make_study())

    def test_a_credit_deficit_lot_admits_nothing(self):
        # A finite credit lot with nothing left, and the credit deficit lot.
        lot = grant_credits(self.lab)
        self.submit(self.make_study())
        lot.refresh_from_db()
        self.assertEqual(lot.amount_remaining, 0)
        with self.assertRaises(services.InsufficientStudyCredits):
            self.submit(self.make_study())


class SubmissionAtomicityTestCase(StudyCreditTestCase):
    """A reservation commits only with its transition, and no submission lacks one.

    Every study transition runs in one savepoint (studies.models.AtomicEvent), so a failure
    anywhere after the reservation rolls the reservation back with everything else. And
    Study._finalize_state_change refuses to save a study as submitted without a live
    credit assignment, however it got there.
    """

    def setUp(self):
        super().setUp()
        self.lot = grant_credits(self.lab)
        self.study = self.make_study()

    def assertNothingReserved(self):
        self.assertStateIs(self.study, "created")
        self.assertFalse(StudyCreditAssignment.objects.exists())
        self.assertFalse(
            LedgerEntry.objects.filter(entry_type=EntryType.CONSUME).exists()
        )
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.amount_remaining, 1)
        self.assertFalse(
            StudyLog.objects.filter(study=self.study, action="submitted").exists()
        )

    def test_a_failure_after_the_reservation_undoes_it(self):
        # notify_administrators_of_submission is an ``after`` hook: by the time it runs,
        # the ``before`` hook has written the CONSUME row and the assignment.
        with patch.object(
            Study,
            "notify_administrators_of_submission",
            side_effect=RuntimeError("Mail server down"),
        ):
            with self.assertRaisesMessage(RuntimeError, "Mail server down"):
                self.submit(self.study)
        self.assertNothingReserved()

        # The credit is still there for the next attempt, which reserves exactly one.
        self.submit(self.study)
        self.assertEqual(self.assignment(self.study).status, AssignmentStatus.RESERVED)
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.amount_remaining, 0)
        self.assertNoViolations()

    def test_a_failure_after_the_study_is_saved_undoes_the_reservation(self):
        # _log_action runs last, after _finalize_state_change has saved the study.
        with patch.object(
            Study, "_log_action", side_effect=RuntimeError("Log write failed")
        ):
            with self.assertRaisesMessage(RuntimeError, "Log write failed"):
                self.submit(self.study)
        self.assertNothingReserved()

    def test_a_failed_submission_through_the_view_commits_no_reservation(self):
        # The view catches the error and the request still commits (ATOMIC_REQUESTS).
        client = Force2FAClient()
        self.lab.researchers.add(self.researcher)
        self.study.admin_group.user_set.add(self.researcher)
        assign_perm(
            StudyPermission.CHANGE_STUDY_STATUS.prefixed_codename,
            self.researcher,
            self.study,
        )
        client.force_login(self.researcher)
        with patch.object(
            Study,
            "notify_administrators_of_submission",
            side_effect=RuntimeError("Mail server down"),
        ):
            response = client.post(
                reverse("exp:change-study-status", kwargs={"pk": self.study.pk}),
                {"trigger": "submit"},
                follow=True,
            )
        errors = [
            str(m)
            for m in response.context["messages"]
            if m.level == message_levels.ERROR
        ]
        self.assertEqual(errors, ["TRANSITION ERROR: Mail server down"])
        self.study.refresh_from_db()
        self.assertNothingReserved()

    def test_a_submission_cannot_succeed_without_a_reservation(self):
        # As if a transition into "submitted" had been added without the gate's hook.
        with patch.object(Study, "check_and_reserve_study_credit"):
            with self.assertRaisesMessage(
                RuntimeError,
                f'Cannot submit the study "{self.study.name}" ({self.study.id}): it '
                "holds no study credit.",
            ):
                self.submit(self.study)
        self.assertNothingReserved()

    def test_the_automatic_to_submitted_transition_needs_a_credit_too(self):
        no_credit_lab_study = make_study(make_lab(), comments_extra={})
        with self.assertRaisesMessage(RuntimeError, "it holds no study credit"):
            no_credit_lab_study.to_submitted(user=self.researcher)
        self.assertStateIs(no_credit_lab_study, "created")

    def test_a_failed_approval_spends_nothing(self):
        self.submit(self.study)
        with patch.object(
            Study,
            "notify_submitter_of_approval",
            side_effect=RuntimeError("Mail server down"),
        ):
            with self.assertRaisesMessage(RuntimeError, "Mail server down"):
                self.approve(self.study)
        self.assertStateIs(self.study, "submitted")
        self.assertEqual(self.assignment(self.study).status, AssignmentStatus.RESERVED)
        self.assertFalse(self.allowances(self.study).exists())

    def test_a_failed_spend_stops_the_approval(self):
        self.submit(self.study)
        with (
            patch(
                "accounting.services.grant", side_effect=RuntimeError("Grant failed")
            ),
            patch.object(Study, "notify_submitter_of_approval") as notify,
        ):
            with self.assertRaisesMessage(RuntimeError, "Grant failed"):
                self.approve(self.study)
        notify.assert_not_called()
        self.assertStateIs(self.study, "submitted")
        self.assertEqual(self.assignment(self.study).status, AssignmentStatus.RESERVED)
        # The credit is still reserved, so approving again spends it.
        self.approve(self.study)
        self.assertEqual(self.assignment(self.study).status, AssignmentStatus.SPENT)
        self.assertNoViolations()

    def test_an_approval_cannot_succeed_without_spending(self):
        # As if a transition into "approved" had been added without the spend hook: a
        # credit that is only reserved is not enough.
        self.submit(self.study)
        message = (
            f'the study "{self.study.name}" ({self.study.id}): it holds no spent study '
            "credit."
        )
        with patch.object(Study, "spend_study_credit"):
            with self.assertRaisesMessage(RuntimeError, f"Cannot approve {message}"):
                self.approve(self.study)
        with self.assertRaisesMessage(RuntimeError, f"Cannot to_approved {message}"):
            self.study.to_approved(user=self.staff)
        self.assertStateIs(self.study, "submitted")
        self.assertEqual(self.assignment(self.study).status, AssignmentStatus.RESERVED)

    def test_a_failed_retraction_releases_nothing(self):
        self.submit(self.study)
        with patch.object(
            Study,
            "notify_administrators_of_retraction",
            side_effect=RuntimeError("Mail server down"),
        ):
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                with self.assertRaises(RuntimeError):
                    self.study.retract(user=self.researcher)
        self.assertEqual(callbacks, [])
        self.assertStateIs(self.study, "submitted")
        self.assertEqual(self.assignment(self.study).status, AssignmentStatus.RESERVED)
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.amount_remaining, 0)

    def test_a_refusal_through_the_view_is_a_message_not_an_error_page(self):
        client = Force2FAClient()
        study = make_study(make_lab(), comments_extra={})
        study.admin_group.user_set.add(self.researcher)
        assign_perm(
            StudyPermission.CHANGE_STUDY_STATUS.prefixed_codename,
            self.researcher,
            study,
        )
        client.force_login(self.researcher)
        response = client.post(
            reverse("exp:change-study-status", kwargs={"pk": study.pk}),
            {"trigger": "submit"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        errors = [
            str(m)
            for m in response.context["messages"]
            if m.level == message_levels.ERROR
        ]
        self.assertEqual(len(errors), 1)
        self.assertIn("TRANSITION ERROR: Cannot submit the study", errors[0])
        self.assertIn("study credit balance for internal studies is 0.", errors[0])
        self.assertStateIs(study, "created")


class ApprovalTestCase(StudyCreditTestCase):
    def test_approve_mints_exactly_one_allowance(self):
        credit_lot = grant_credits(
            self.lab, expires_at=timezone.now() + timedelta(days=365)
        )
        study = self.make_study()
        self.submit(study)
        self.approve(study)

        assignment = self.assignment(study)
        self.assertEqual(assignment.status, AssignmentStatus.SPENT)
        self.assertIsNotNone(assignment.spent_at)
        allowance = assignment.allowance
        self.assertEqual(list(self.allowances(study)), [allowance])
        self.assertEqual(allowance.unit, Unit.POINT)
        self.assertEqual(allowance.lab, self.lab)
        self.assertEqual(allowance.amount_granted, 200)
        self.assertEqual(allowance.amount_remaining, 200)
        self.assertEqual(allowance.expires_at, credit_lot.expires_at)
        self.assertEqual(allowance.study_scope, credit_lot.study_scope)
        self.assertEqual(allowance.created_by, self.staff)
        self.assertEqual(
            allowance.notes, f"Allowance from study credit lot {credit_lot.uuid}"
        )
        self.assertEqual(
            allowance.entries.get().memo, f"Minted by approving study {study.uuid}"
        )
        # Spending writes nothing against the credit lot: it moved at reservation.
        self.assertEqual(
            self.entries(credit_lot), [(EntryType.GRANT, 1), (EntryType.CONSUME, -1)]
        )
        self.assertNoViolations()

    def test_approving_twice_mints_one_allowance(self):
        grant_credits(self.lab)
        study = self.make_study()
        self.submit(study)
        self.approve(study)
        allowance = self.assignment(study).allowance

        # Spending again is a no-op that returns the same allowance.
        self.assertEqual(
            services.spend_study_credit(study, actor=self.staff), allowance
        )
        # And so is a second approval after the study is rejected and resubmitted.
        self.reject(study)
        self.resubmit(study)
        self.approve(study)

        self.assertEqual(list(self.allowances(study)), [allowance])
        self.assertEqual(self.assignment(study).allowance, allowance)
        self.assertEqual(
            LedgerEntry.objects.filter(entry_type=EntryType.CONSUME).count(), 1
        )
        self.assertNoViolations()

    @parameterized.expand(
        [
            ("internal", False, 200),
            ("external", True, 100),
        ]
    )
    def test_single_study_license_mints_its_points_per_credit(
        self, _name, external, points
    ):
        grant_credits(
            self.lab,
            points_per_credit=points,
            grant_type=GrantType.STUDY_LICENSE,
            study_scope=(
                StudyScope.EXTERNAL_ONLY if external else StudyScope.INTERNAL_ONLY
            ),
        )
        study = self.make_study(external=external)
        self.submit(study)
        self.approve(study)
        self.assertEqual(self.assignment(study).points_per_credit, points)
        self.assertEqual(self.assignment(study).allowance.amount_granted, points)
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT), points)
        self.assertNoViolations()

    def test_points_per_credit_is_snapshotted_at_reservation(self):
        credit_lot = grant_credits(self.lab, 2)
        study = self.make_study()
        self.submit(study)
        # Whatever happens to the lot's rate after reservation, the study keeps its own.
        Lot.objects.filter(pk=credit_lot.pk).update(points_per_credit=50)
        self.approve(study)
        self.assertEqual(self.assignment(study).points_per_credit, 200)
        self.assertEqual(self.assignment(study).allowance.amount_granted, 200)

        later = self.make_study()
        self.submit(later)
        self.approve(later)
        self.assertEqual(self.assignment(later).allowance.amount_granted, 50)

    def test_a_zero_point_credit_admits_a_study_and_mints_nothing(self):
        grant_credits(self.lab, points_per_credit=0)
        study = self.make_study()
        self.submit(study)
        self.assertEqual(self.assignment(study).points_per_credit, 0)

        self.approve(study)
        assignment = self.assignment(study)
        self.assertEqual(assignment.status, AssignmentStatus.SPENT)
        self.assertIsNone(assignment.allowance)
        self.assertFalse(self.allowances(study).exists())
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT), 0)
        self.assertNoViolations()

    def submitted_before_the_cutover(self):
        """A study under review that holds no credit, since the gate was not on yet."""
        study = self.make_study()
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME):
            self.submit(study)
        self.assertFalse(StudyCreditAssignment.objects.filter(study=study).exists())
        return study

    def test_approving_a_study_submitted_before_the_cutover_takes_a_credit(self):
        study = self.submitted_before_the_cutover()
        lot = grant_credits(self.lab)
        self.approve(study)

        self.assertStateIs(study, "approved")
        assignment = self.assignment(study)
        self.assertEqual(assignment.status, AssignmentStatus.SPENT)
        self.assertEqual(assignment.lot, lot)
        self.assertEqual(assignment.reserved_by, self.staff)
        self.assertEqual(
            assignment.reserve_entry.memo,
            f"Reserved for study {study.uuid} as it was approved",
        )
        self.assertEqual(list(self.allowances(study)), [assignment.allowance])
        self.assertEqual(assignment.allowance.amount_granted, 200)
        self.assertEqual(
            self.entries(lot), [(EntryType.GRANT, 1), (EntryType.CONSUME, -1)]
        )
        self.assertNoViolations()

    def test_approving_a_study_submitted_before_the_cutover_can_use_unlimited_credits(
        self,
    ):
        study = self.submitted_before_the_cutover()
        unlimited = grant_unlimited(self.lab)
        self.approve(study)
        assignment = self.assignment(study)
        self.assertEqual(assignment.status, AssignmentStatus.SPENT)
        self.assertEqual(assignment.lot, unlimited)
        self.assertIsNone(assignment.allowance)
        self.assertNoViolations()

    def test_a_lab_with_no_credit_cannot_have_a_study_approved(self):
        study = self.submitted_before_the_cutover()
        with patch.object(Study, "notify_submitter_of_approval") as notify:
            with self.assertRaises(services.InsufficientStudyCredits) as raised:
                self.approve(study)
        self.assertEqual(
            str(raised.exception),
            f'Cannot approve the study "{study.name}" ({study.id}): it needs a study '
            "credit, and the lab's study credit balance for internal studies is 0. Grant "
            "the lab a study credit on the admin site, then approve the study again.",
        )
        notify.assert_not_called()
        self.assertStateIs(study, "submitted")
        self.assertFalse(StudyCreditAssignment.objects.exists())

        grant_credits(self.lab)
        self.approve(study)
        self.assertStateIs(study, "approved")

    def test_the_approval_refusal_speaks_of_the_lab_to_the_admin(self):
        grant_credits(self.lab, 2, study_scope=StudyScope.EXTERNAL_ONLY)
        grant_unlimited(self.lab, study_scope=StudyScope.EXTERNAL_ONLY)
        lapse(grant_unlimited(self.lab, study_scope=StudyScope.INTERNAL_ONLY))
        study = self.submitted_before_the_cutover()
        with self.assertRaises(services.InsufficientStudyCredits) as raised:
            self.approve(study)
        message = str(raised.exception)
        self.assertIn("The lab has 2 study credits, but none that can be", message)
        self.assertIn("The lab's unlimited study credits do not cover", message)
        self.assertIn("The lab's unlimited study credits ran until", message)
        self.assertNotIn("our lab", message)

    def test_a_reserved_credit_that_has_expired_stops_the_approval(self):
        # Its allowance would inherit an expiry that has passed. What should happen
        # instead is still to be decided, so staff are told how to replace the credit.
        lot = grant_credits(self.lab, expires_at=timezone.now() + timedelta(days=30))
        study = self.make_study()
        self.submit(study)
        lapse(lot)
        with self.assertRaises(services.InsufficientStudyCredits) as raised:
            self.approve(study)
        message = str(raised.exception)
        last_day = services.format_day(services.last_day_before(lot.expires_at))
        self.assertIn(f"could be used until {last_day} and has expired.", message)
        self.assertIn("Release it on its study credit assignment page", message)
        self.assertStateIs(study, "submitted")
        self.assertEqual(self.assignment(study).status, AssignmentStatus.RESERVED)

        # Following the message works.
        services.release_stuck_reservation(
            self.assignment(study), reason="It expired", actor=self.staff
        )
        replacement = grant_credits(self.lab)
        self.approve(study)
        self.assertStateIs(study, "approved")
        spent = StudyCreditAssignment.objects.get(
            study=study, status=AssignmentStatus.SPENT
        )
        self.assertEqual(spent.lot, replacement)
        self.assertEqual(spent.allowance.amount_granted, 200)
        self.assertNoViolations()

    def test_a_zero_point_credit_can_be_spent_after_it_expires(self):
        # It mints no allowance, so its expiry leaves nothing unspendable.
        lot = grant_credits(
            self.lab, points_per_credit=0, expires_at=timezone.now() + timedelta(days=3)
        )
        study = self.make_study()
        self.submit(study)
        lapse(lot)
        self.approve(study)
        self.assertEqual(self.assignment(study).status, AssignmentStatus.SPENT)
        self.assertFalse(self.allowances(study).exists())


class ReleaseTestCase(StudyCreditTestCase):
    def setUp(self):
        super().setUp()
        self.lot = grant_credits(self.lab)
        self.study = self.make_study()
        self.submit(self.study)

    def assertReleased(self, actor, *, still_under_review=False):
        assignment = self.assignment(self.study)
        self.assertEqual(assignment.status, AssignmentStatus.RELEASED)
        self.assertIsNotNone(assignment.released_at)
        self.assertEqual(assignment.released_by, actor)
        release = assignment.release_entry
        self.assertEqual((release.entry_type, release.amount), (EntryType.RELEASE, 1))
        self.assertEqual(release.study, self.study)
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.amount_remaining, 1)
        if still_under_review:
            # Under review with no credit: the audit reports it, as the release page warns.
            self.assertEqual(
                [(v.invariant, v.sample) for v in check_invariants()],
                [(10, [self.study.pk])],
            )
        else:
            self.assertNoViolations()

    def test_retract_releases_the_credit(self):
        self.retract(self.study)
        self.assertReleased(self.researcher)
        self.assertEqual(
            self.assignment(self.study).release_entry.memo,
            f"Released from study {self.study.uuid}",
        )

    def test_archive_before_approval_releases_the_credit(self):
        self.archive(self.study)
        self.assertReleased(self.researcher)

    def test_archive_after_rejection_releases_the_credit(self):
        self.reject(self.study)
        self.archive(self.study)
        self.assertReleased(self.researcher)

    def test_archive_after_approval_does_not_release_the_credit(self):
        self.approve(self.study)
        allowance = self.assignment(self.study).allowance
        self.archive(self.study)

        assignment = self.assignment(self.study)
        self.assertEqual(assignment.status, AssignmentStatus.SPENT)
        self.assertEqual(assignment.allowance, allowance)
        self.assertFalse(
            LedgerEntry.objects.filter(entry_type=EntryType.RELEASE).exists()
        )
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.amount_remaining, 0)
        self.assertNoViolations()

    def test_a_released_credit_admits_another_study(self):
        self.retract(self.study)
        other = self.make_study()
        self.submit(other)
        self.assertEqual(self.assignment(other).lot, self.lot)

    def test_release_to_an_expired_lot_expires_the_credit_again(self):
        lapse(self.lot)
        self.retract(self.study)

        assignment = self.assignment(self.study)
        self.assertEqual(assignment.status, AssignmentStatus.RELEASED)
        release, expire = LedgerEntry.objects.filter(lot=self.lot).order_by("id")[2:]
        self.assertEqual((release.entry_type, release.amount), (EntryType.RELEASE, 1))
        self.assertEqual((expire.entry_type, expire.amount), (EntryType.EXPIRE, -1))
        self.assertEqual(release.group_id, expire.group_id)
        self.assertEqual(expire.memo, "Released to a lot that has expired")
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.amount_remaining, 0)

    def test_a_resubmission_before_the_release_runs_keeps_the_credit(self):
        # The release runs after the retraction commits. If the study is resubmitted in
        # between, it has reused the credit, and the late release must leave it alone.
        with self.captureOnCommitCallbacks() as callbacks:
            self.study.retract(user=self.researcher)
        self.resubmit(self.study)
        for callback in callbacks:
            callback()
        self.assertEqual(self.assignment(self.study).status, AssignmentStatus.RESERVED)
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.amount_remaining, 0)
        self.assertNoViolations()

    def test_staff_can_release_a_stuck_reservation_with_a_reason(self):
        assignment = self.assignment(self.study)
        with self.assertRaisesMessage(ValueError, "A reason is required"):
            services.release_stuck_reservation(assignment, reason=" ", actor=self.staff)
        with self.assertRaisesMessage(ValueError, "needs the staff member"):
            services.release_stuck_reservation(assignment, reason="Stuck", actor=None)

        # It works before the cutover too (if the date moved later after the credit was
        # reserved), so a reservation can always be unpicked.
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME):
            services.release_stuck_reservation(
                assignment, reason="Lab withdrew the study", actor=self.staff
            )
        self.assertReleased(self.staff, still_under_review=True)
        self.assertEqual(
            self.assignment(self.study).release_entry.memo,
            f"Released from study {self.study.uuid}; Lab withdrew the study",
        )

    def test_a_spent_credit_cannot_be_released_by_hand(self):
        self.approve(self.study)
        with self.assertRaisesMessage(
            ValueError,
            "Only a reserved study credit can be released; this one is spent.",
        ):
            services.release_stuck_reservation(
                self.assignment(self.study), reason="Oops", actor=self.staff
            )


class GateOffTestCase(StudyCreditTestCase):
    """Before the cutover, no part of the credit lifecycle runs (§10)."""

    def test_the_gate_turns_itself_on_at_the_cutover(self):
        cutover = timezone.now()
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=cutover):
            self.assertFalse(
                services.credit_gate_is_on(at=cutover - timedelta(microseconds=1))
            )
            self.assertTrue(services.credit_gate_is_on(at=cutover))
            self.assertTrue(services.credit_gate_is_on())

        before, after = self.make_study(), self.make_study()
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=timezone.now() + timedelta(hours=1)
        ):
            self.submit(before)
        self.assertStateIs(before, "submitted")
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=timezone.now() - timedelta(hours=1)
        ):
            with self.assertRaises(services.InsufficientStudyCredits):
                self.submit(after)
        self.assertStateIs(after, "created")
        self.assertFalse(StudyCreditAssignment.objects.exists())

    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_nothing_reserves_without_credits(self):
        study = self.make_study()
        self.submit(study)
        self.retract(study)
        self.resubmit(study)
        self.reject(study)
        self.resubmit(study)
        self.approve(study)
        self.archive(study)
        other = self.make_study()
        other.to_submitted(user=self.researcher)

        self.assertStateIs(study, "archived")
        self.assertStateIs(other, "submitted")
        self.assertFalse(StudyCreditAssignment.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())
        self.assertNoViolations()

    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_nothing_reserves_or_spends_a_lab_s_credits(self):
        lot = grant_credits(self.lab)
        unlimited = grant_unlimited(self.lab)
        study = self.make_study()
        self.submit(study)
        self.approve(study)
        self.assertFalse(StudyCreditAssignment.objects.exists())
        self.assertFalse(self.allowances(study).exists())
        self.assertEqual(self.entries(lot), [(EntryType.GRANT, 1)])
        self.assertEqual(self.entries(unlimited), [])

    def test_a_credit_reserved_while_on_is_neither_spent_nor_released_while_off(self):
        # As if ACCOUNTING_CHARGING_STARTS_AT moved later after these were reserved.
        lot = grant_credits(self.lab, 2)
        to_approve, to_retract = self.make_study(), self.make_study()
        self.submit(to_approve)
        self.submit(to_retract)
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME):
            self.approve(to_approve)
            self.retract(to_retract)
            self.resubmit(to_retract)
        self.assertEqual(self.assignment(to_approve).status, AssignmentStatus.RESERVED)
        self.assertEqual(self.assignment(to_retract).status, AssignmentStatus.RESERVED)
        self.assertFalse(Lot.objects.filter(grant_type=GrantType.STUDY_ALLOWANCE))
        self.assertEqual(
            self.entries(lot),
            [(EntryType.GRANT, 2), (EntryType.CONSUME, -1), (EntryType.CONSUME, -1)],
        )

    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_the_services_do_nothing(self):
        study = self.make_study()
        self.assertIsNone(services.check_and_reserve_study_credit(study))
        self.assertIsNone(services.spend_study_credit(study))
        self.assertIsNone(services.release_study_credit_if_unapproved(study))


class StudyScopeTestCase(StudyCreditTestCase):
    def test_an_internal_study_cannot_use_external_only_credits(self):
        grant_credits(self.lab, study_scope=StudyScope.EXTERNAL_ONLY)
        study = self.make_study()
        with self.assertRaises(services.InsufficientStudyCredits) as raised:
            self.submit(study)
        message = str(raised.exception)
        self.assertIn("study credit balance for internal studies is 0.", message)
        self.assertIn(
            "Your lab has 1 study credit, but none that can be used for internal "
            "studies.",
            message,
        )

    def test_an_external_study_cannot_use_internal_only_credits(self):
        grant_credits(self.lab, 2, study_scope=StudyScope.INTERNAL_ONLY)
        study = self.make_study(external=True)
        with self.assertRaises(services.InsufficientStudyCredits) as raised:
            self.submit(study)
        message = str(raised.exception)
        self.assertIn("study credit balance for external studies is 0.", message)
        self.assertIn(
            "Your lab has 2 study credits, but none that can be used for external "
            "studies.",
            message,
        )

    @parameterized.expand(
        [
            ("internal", False, StudyScope.INTERNAL_ONLY),
            ("external", True, StudyScope.EXTERNAL_ONLY),
        ]
    )
    def test_a_credit_of_the_study_s_own_type_is_used_before_an_any_credit(
        self, _name, external, own_scope
    ):
        now = timezone.now()
        # The ANY lot expires first, so expiry order alone would pick it.
        any_lot = grant_credits(self.lab, expires_at=now + timedelta(days=10))
        own_lot = grant_credits(
            self.lab, study_scope=own_scope, expires_at=now + timedelta(days=100)
        )
        first = self.make_study(external=external)
        second = self.make_study(external=external)
        self.submit(first)
        self.submit(second)
        self.assertEqual(self.assignment(first).lot, own_lot)
        self.assertEqual(self.assignment(second).lot, any_lot)

    def test_the_allowance_inherits_the_credit_s_scope(self):
        grant_credits(self.lab, study_scope=StudyScope.INTERNAL_ONLY)
        study = self.make_study()
        self.submit(study)
        self.approve(study)
        self.assertEqual(
            self.assignment(study).allowance.study_scope, StudyScope.INTERNAL_ONLY
        )
        self.assertNoViolations()

    def test_assign_points_to_study_refuses_points_that_do_not_cover_it(self):
        points = services.grant(
            self.lab,
            300,
            Unit.POINT,
            GrantType.TOP_UP,
            study_scope=StudyScope.EXTERNAL_ONLY,
        )
        study = self.make_study()
        with self.assertRaisesMessage(
            ValueError,
            "These points are for external studies only, so they cannot be assigned to "
            "an internal study.",
        ):
            services.assign_points_to_study(points, study, 100, actor=self.staff)
        self.assertFalse(self.allowances(study).exists())

    def test_assign_points_to_study_writes_a_transfer_pair(self):
        points = services.grant(
            self.lab, 300, Unit.POINT, GrantType.TOP_UP, study_scope=StudyScope.ANY
        )
        study = self.make_study(external=True)
        source, target = services.assign_points_to_study(
            points, study, 120, actor=self.staff
        )
        self.assertEqual(source.group_id, target.group_id)
        self.assertEqual(
            (source.entry_type, source.amount, source.lot),
            (EntryType.TRANSFER, -120, points),
        )
        self.assertEqual((target.entry_type, target.amount), (EntryType.TRANSFER, 120))
        allowance = target.lot
        self.assertEqual(allowance.study, study)
        self.assertEqual(allowance.grant_type, GrantType.STUDY_ALLOWANCE)
        self.assertEqual(allowance.amount_remaining, 120)
        self.assertEqual(allowance.study_scope, StudyScope.ANY)
        points.refresh_from_db()
        self.assertEqual(points.amount_remaining, 180)
        self.assertEqual(services.lab_balance(self.lab, Unit.POINT), 300)
        self.assertNoViolations()

    def test_check_ledger_reports_an_assignment_whose_lot_does_not_cover_the_study(
        self,
    ):
        lot = grant_credits(self.lab)
        study = self.make_study()
        self.submit(study)
        Lot.objects.filter(pk=lot.pk).update(study_scope=StudyScope.EXTERNAL_ONLY)
        violations = check_invariants()
        self.assertEqual(
            [(v.invariant, v.sample) for v in violations],
            [(17, [self.assignment(study).pk])],
        )


class UnlimitedCreditLotTestCase(StudyCreditTestCase):
    def test_an_unlimited_any_lot_admits_any_number_of_studies_of_either_type(self):
        lot = grant_unlimited(self.lab)
        studies = [self.make_study() for _ in range(3)] + [
            self.make_study(external=True) for _ in range(2)
        ]
        for study in studies:
            self.submit(study)
            self.assertEqual(self.assignment(study).lot, lot)
            self.assertEqual(self.assignment(study).points_per_credit, 0)
        lot.refresh_from_db()
        self.assertEqual(lot.amount_remaining, -5)
        self.assertEqual(self.entries(lot), [(EntryType.CONSUME, -1)] * 5)
        self.assertNoViolations()

        # Approving mints nothing; the approved study still holds its unit.
        self.approve(studies[0])
        self.assertEqual(self.assignment(studies[0]).status, AssignmentStatus.SPENT)
        self.assertIsNone(self.assignment(studies[0]).allowance)
        self.assertFalse(Lot.objects.filter(grant_type=GrantType.STUDY_ALLOWANCE))

        # Retracting gives the unit back.
        self.retract(studies[1])
        lot.refresh_from_db()
        self.assertEqual(lot.amount_remaining, -4)
        self.assertEqual(self.entries(lot)[-1], (EntryType.RELEASE, 1))
        self.assertNoViolations()

    def test_a_finite_credit_is_used_before_an_unlimited_lot(self):
        unlimited = grant_unlimited(self.lab)
        finite = grant_credits(self.lab)
        first, second = self.make_study(), self.make_study()
        self.submit(first)
        self.submit(second)
        self.assertEqual(self.assignment(first).lot, finite)
        self.assertEqual(self.assignment(second).lot, unlimited)

    def test_an_external_only_unlimited_lot_is_used_before_an_any_one(self):
        any_lot = grant_unlimited(self.lab, days=10)
        external_lot = grant_unlimited(
            self.lab, study_scope=StudyScope.EXTERNAL_ONLY, days=100
        )
        external, internal = self.make_study(external=True), self.make_study()
        self.submit(external)
        self.submit(internal)
        self.assertEqual(self.assignment(external).lot, external_lot)
        self.assertEqual(self.assignment(internal).lot, any_lot)

    def test_an_external_only_unlimited_lot_does_not_admit_an_internal_study(self):
        grant_unlimited(self.lab, study_scope=StudyScope.EXTERNAL_ONLY)
        study = self.make_study()
        with self.assertRaises(services.InsufficientStudyCredits) as raised:
            self.submit(study)
        self.assertIn(
            "Your lab's unlimited study credits do not cover internal studies.",
            str(raised.exception),
        )

    def test_it_admits_nothing_before_it_is_granted(self):
        grant_unlimited(self.lab, granted_at=timezone.now() + timedelta(days=1))
        with self.assertRaises(services.InsufficientStudyCredits):
            self.submit(self.make_study())

    def test_it_admits_nothing_after_it_expires(self):
        lot = grant_unlimited(self.lab)
        lapse(lot)
        with self.assertRaises(services.InsufficientStudyCredits) as raised:
            self.submit(self.make_study())
        self.assertIn(
            "Your lab's unlimited study credits ran until "
            f"{services.format_day(services.unlimited_last_day(lot))} and have ended.",
            str(raised.exception),
        )

    def test_expiring_it_writes_nothing_and_stamps_it(self):
        lot = grant_unlimited(self.lab)
        study = self.make_study()
        self.submit(study)
        lapse(lot)

        expire_lots()
        lot.refresh_from_db()
        self.assertIsNotNone(lot.expired_at)
        self.assertEqual(self.entries(lot), [(EntryType.CONSUME, -1)])
        self.assertIsNone(services.expire_lot(lot))

        # A release after expiry writes a RELEASE and no EXPIRE.
        self.retract(study)
        self.assertEqual(
            self.entries(lot), [(EntryType.CONSUME, -1), (EntryType.RELEASE, 1)]
        )
        self.assertNoViolations()

    def test_a_study_it_admitted_is_refused_on_resubmission_once_it_has_ended(self):
        lot = grant_unlimited(self.lab)
        study = self.make_study()
        self.submit(study)
        self.approve(study)
        lapse(lot)
        services.expire_lot(lot)
        # Rejecting an approved study (a recission) keeps its spent credit.
        self.reject(study)
        assignment = self.assignment(study)

        with self.assertRaises(services.InsufficientStudyCredits) as raised:
            self.resubmit(study)
        self.assertIn(
            "This study was admitted with your lab's unlimited study credits, which no "
            "longer cover it",
            str(raised.exception),
        )
        self.assertStateIs(study, "rejected")
        unchanged = self.assignment(study)
        self.assertEqual(
            (unchanged.pk, unchanged.status, unchanged.lot_id),
            (assignment.pk, AssignmentStatus.SPENT, lot.pk),
        )

        grant_unlimited(self.lab)
        self.resubmit(study)
        self.assertStateIs(study, "submitted")
        self.assertEqual(self.assignment(study).pk, assignment.pk)
        self.assertEqual(
            LedgerEntry.objects.filter(entry_type=EntryType.CONSUME).count(), 1
        )
        self.assertNoViolations()

    def test_balances_leave_it_out(self):
        unlimited = grant_unlimited(self.lab)
        for _ in range(5):
            self.submit(self.make_study())
        grant_credits(self.lab, 2)
        unlimited.refresh_from_db()
        self.assertEqual(unlimited.amount_remaining, -5)
        self.assertEqual(services.lab_balance(self.lab, Unit.STUDY_CREDIT), 2)
        self.assertEqual(services.lab_credit_balance(self.lab), 2)

    def test_the_lab_page_shows_it_as_unlimited(self):
        unlimited = grant_unlimited(self.lab)
        for _ in range(5):
            self.submit(self.make_study())
        grant_credits(self.lab, 2)
        scheduled = services.grant_unlimited_credits(
            self.lab,
            GrantType.MEMBERSHIP,
            granted_at=timezone.now() + timedelta(days=40),
            expires_at=timezone.now() + timedelta(days=80),
        )
        superuser = G(User, is_active=True, is_researcher=True, is_superuser=True)
        client = Force2FAClient()
        client.force_login(superuser)

        page = client.get(reverse("exp:lab-detail", kwargs={"pk": self.lab.pk}))
        balances = page.context["ledger_balances"]
        self.assertEqual(balances["study_credits"], 2)
        self.assertEqual(balances["study_credits_by_points"], [(200, "", 2)])
        self.assertEqual(
            balances["study_credits_unlimited"],
            [services.describe_unlimited_lot(unlimited)],
        )
        self.assertEqual(
            balances["scheduled"],
            [
                {
                    "lot": scheduled,
                    "unlimited": services.describe_unlimited_lot(scheduled),
                    "can_see_study": False,
                }
            ],
        )
        content = page.content.decode()
        self.assertIn(
            f'<th scope="row" class="fw-normal ps-4">'
            f"{services.describe_unlimited_lot(unlimited)}</th>",
            content,
        )
        self.assertIn('<td class="text-end">Unlimited</td>', content)
        self.assertIn("(not counting unlimited)", content)
        # The unlimited lot's negative balance is never shown as a number.
        self.assertNotRegex(content, r">\s*-\d+\s*<")

    def test_the_check_constraint_refuses_a_wrong_shape(self):
        now = timezone.now()
        valid = {
            "lab": self.lab,
            "unit": Unit.STUDY_CREDIT,
            "grant_type": GrantType.MEMBERSHIP,
            "is_unlimited": True,
            "amount_granted": 0,
            "amount_remaining": 0,
            "points_per_credit": 0,
            "granted_at": now,
            "expires_at": now + timedelta(days=30),
        }
        Lot.objects.create(**valid)
        for change in (
            {"unit": Unit.POINT, "points_per_credit": None},
            {"amount_granted": 5},
            {"points_per_credit": 200},
            {"expires_at": None},
            {"grant_type": GrantType.DEFICIT},
            {"grant_type": GrantType.STUDY_LICENSE},
            {"grant_type": GrantType.TOP_UP},
        ):
            with self.subTest(change=change):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Lot.objects.create(**{**valid, **change})

    @parameterized.expand(
        [
            (GrantType.DEFICIT,),
            (GrantType.STUDY_LICENSE,),
            (GrantType.TOP_UP,),
            (GrantType.REFERRAL_BONUS,),
            (GrantType.STUDY_ALLOWANCE,),
        ]
    )
    def test_grant_unlimited_credits_refuses_grant_type(self, grant_type):
        with self.assertRaises(ValueError):
            services.grant_unlimited_credits(
                self.lab,
                grant_type,
                expires_at=timezone.now() + timedelta(days=30),
            )
        self.assertFalse(Lot.objects.exists())

    def test_is_unlimited_cannot_be_changed(self):
        lot = grant_credits(self.lab)
        lot.is_unlimited = True
        with self.assertRaisesMessage(ValueError, "Cannot change"):
            lot.save()

    def test_correct_lot_refuses_it(self):
        lot = grant_unlimited(self.lab)
        self.submit(self.make_study())
        with self.assertRaises(ValueError) as refused:
            services.correct_lot(lot, 1, reason="Give one back", actor=self.staff)
        message = str(refused.exception)
        self.assertTrue(
            message.startswith("An unlimited credit lot cannot be corrected"), message
        )
        for what_to_do in (
            "have the study retracted",
            "Release this reservation",
            "A spent credit",
            "move its Expires at earlier",
            "Grant unlimited study credits to selected labs",
            "grant a new Adjustment lot",
        ):
            self.assertIn(what_to_do, message)
        self.assertFalse(lot.entries.filter(entry_type=EntryType.ADJUSTMENT).exists())

    def test_check_ledger_reports_a_balance_that_does_not_match_its_studies(self):
        lot = grant_unlimited(self.lab)
        self.submit(self.make_study())
        lot.refresh_from_db()
        # A CONSUME for a study that holds no assignment: the right shape of row, but
        # the lot now counts two studies and holds one.
        stray = self.make_study()
        services._post(
            lot,
            -1,
            EntryType.CONSUME,
            group_id=uuid.uuid4(),
            effective_at=timezone.now(),
            study=stray,
        )
        self.assertEqual(
            [(v.invariant, v.sample) for v in check_invariants()], [(19, [lot.pk])]
        )

    def test_check_ledger_reports_a_row_that_is_not_a_reservation_or_release(self):
        lot = grant_unlimited(self.lab)
        study = self.make_study()
        self.submit(study)
        drop_constraint("accounting_lot", "accounting_lot_unlimited_shape")
        lot.refresh_from_db()
        entry = services._post(
            lot,
            -1,
            EntryType.ADJUSTMENT,
            group_id=uuid.uuid4(),
            effective_at=timezone.now(),
            study=study,
        )
        Lot.objects.filter(pk=lot.pk).update(points_per_credit=5)
        found = {}
        for violation in check_invariants():
            found.setdefault(violation.invariant, []).extend(violation.sample)
        self.assertEqual(found, {19: [lot.pk, entry.pk, lot.pk]})
