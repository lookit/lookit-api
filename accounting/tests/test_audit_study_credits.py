"""The study credit invariants (10, 11, 16, 19's neighbours 2 and 3) and the
audit_study_credits command (Stage 3b, §12).

Most of the broken states cannot be reached through the services or the schema, so these
tests plant them: queryset updates bypass the model guards, and drop_constraint lifts a
schema constraint for the rest of the test transaction.
"""

import uuid
from collections import defaultdict
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from django_dynamic_fixture import G

from accounting import services
from accounting.invariants import check_invariants
from accounting.models import (
    AssignmentStatus,
    EntryType,
    GrantType,
    LedgerEntry,
    Lot,
    StudyCreditAssignment,
    Unit,
)
from accounting.tests import (
    CUTOVER_LONG_AGO,
    CUTOVER_TO_COME,
    drop_constraint,
    make_lab,
    make_study,
)
from accounts.models import User
from studies.models import Study, StudyLog

ASSIGNMENTS = "accounting_studycreditassignment"


@override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_LONG_AGO)
class StudyCreditAuditTestCase(TestCase):
    def setUp(self):
        patcher = mock.patch("studies.models.send_mail")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lab = make_lab()
        self.staff = G(User, is_active=True, is_staff=True)
        self.credit_lot = services.grant(
            self.lab,
            5,
            Unit.STUDY_CREDIT,
            GrantType.COMPLIMENTARY,
            points_per_credit=200,
        )

    def make_study(self, **kwargs):
        return make_study(self.lab, comments_extra={}, **kwargs)

    def submitted_study(self):
        study = self.make_study()
        study.submit(user=study.creator)
        return study

    def approved_study(self):
        study = self.submitted_study()
        study.approve(user=self.staff)
        return study

    def study_approved_without_spending(self):
        """An approved study whose credit is only reserved, which approval refuses."""
        study = self.submitted_study()
        with (
            mock.patch.object(Study, "spend_study_credit"),
            mock.patch.object(Study, "require_study_credit"),
        ):
            study.approve(user=self.staff)
        self.assertEqual(Study.objects.get(pk=study.pk).state, "approved")
        self.assertEqual(
            StudyCreditAssignment.objects.get(study=study).status,
            AssignmentStatus.RESERVED,
        )
        return study

    def violations(self):
        found = defaultdict(list)
        for violation in check_invariants():
            found[violation.invariant] += violation.sample
        return dict(found)

    def audit(self, *args):
        out, err = StringIO(), StringIO()
        call_command(
            "audit_study_credits", *args, stdout=out, stderr=err, no_color=True
        )
        return out.getvalue(), err.getvalue()

    def assertAuditFails(self, count, *args):
        err = StringIO()
        with self.assertRaisesMessage(
            CommandError, f"Study credit audit failed: {count} violation(s)."
        ):
            call_command(
                "audit_study_credits",
                *args,
                stdout=StringIO(),
                stderr=err,
                no_color=True,
            )
        return err.getvalue()


class StudyCreditInvariantTestCase(StudyCreditAuditTestCase):
    def test_a_normal_lifecycle_breaks_no_invariant(self):
        approved = self.approved_study()
        self.submitted_study()
        retracted = self.submitted_study()
        with self.captureOnCommitCallbacks(execute=True):
            retracted.retract(user=retracted.creator)
        unlimited = services.grant_unlimited_credits(
            make_lab(),
            GrantType.MEMBERSHIP,
            expires_at=timezone.now() + timedelta(days=30),
        )
        unlimited_study = make_study(unlimited.lab, comments_extra={})
        unlimited_study.submit(user=unlimited_study.creator)
        unlimited_study.approve(user=self.staff)
        self.assertEqual(self.violations(), {})
        self.assertEqual(
            StudyCreditAssignment.objects.get(study=approved).status,
            AssignmentStatus.SPENT,
        )
        out, _ = self.audit()
        self.assertEqual(out.strip(), "Study credits OK: no invariant violations.")

    def test_invariant_10_two_live_assignments_for_one_study(self):
        study = self.submitted_study()
        # A conditional unique constraint is a partial unique index in Postgres.
        with connection.cursor() as cursor:
            cursor.execute('DROP INDEX "accounting_assignment_one_live_per_study"')
        live = StudyCreditAssignment.objects.get(study=study)
        StudyCreditAssignment.objects.create(
            study=study,
            lab=self.lab,
            lot=self.credit_lot,
            status=AssignmentStatus.RESERVED,
            points_per_credit=200,
            reserve_entry=live.reserve_entry,
            reserved_at=timezone.now(),
        )
        self.assertEqual(self.violations(), {10: [study.pk]})

    def test_invariant_10_a_submitted_study_with_no_credit(self):
        study = self.submitted_study()
        assignment = StudyCreditAssignment.objects.get(study=study)
        # Clean up the ledger side, as a release would, but leave the study submitted.
        services._release(study, actor=self.staff, memo="Planted")
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.RELEASED)

        # Submitted after the cutover, it should hold a credit.
        self.assertEqual(self.violations(), {10: [study.pk]})
        submitted_at = StudyLog.objects.get(study=study, action="submitted").created_at
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=submitted_at):
            self.assertEqual(self.violations(), {10: [study.pk]})
        # A study last submitted before the cutover is exempt.
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=submitted_at + timedelta(seconds=1)
        ):
            self.assertEqual(self.violations(), {})
        # And before the cutover, nothing is missing.
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME):
            self.assertEqual(self.violations(), {})

    def test_invariant_10_a_study_submitted_before_the_cutover_is_exempt(self):
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME):
            study = self.submitted_study()
        self.assertFalse(StudyCreditAssignment.objects.exists())
        submitted_at = StudyLog.objects.get(study=study, action="submitted").created_at
        # The cutover then passes, so the gate is on, but the study never went through it.
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=submitted_at + timedelta(microseconds=1)
        ):
            self.assertEqual(self.violations(), {})
        # Moving the cutover back before its submission makes it due a credit.
        self.assertEqual(self.violations(), {10: [study.pk]})

    def test_invariant_10_a_resubmitted_pre_cutover_study_needs_a_credit(self):
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME):
            study = self.approved_study()
        approved_at = StudyLog.objects.get(study=study, action="approved").created_at
        cutover = approved_at + timedelta(microseconds=1)
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=cutover):
            self.assertEqual(self.violations(), {})
            # Rejected after the cutover (an edit does this), it goes back through the gate.
            study.reject(user=self.staff)
            study.resubmit(user=study.creator)
            resubmitted_at = (
                StudyLog.objects.filter(study=study, action="submitted")
                .latest("created_at")
                .created_at
            )
            self.assertGreaterEqual(resubmitted_at, cutover)
            self.assertEqual(
                StudyCreditAssignment.objects.get(study=study).status,
                AssignmentStatus.RESERVED,
            )
            self.assertEqual(self.violations(), {})

    def test_invariant_10_an_approval_that_spent_no_credit(self):
        study = self.study_approved_without_spending()
        self.assertEqual(self.violations(), {10: [study.pk]})
        approved_at = StudyLog.objects.get(study=study, action="approved").created_at
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=approved_at):
            self.assertEqual(self.violations(), {10: [study.pk]})
        # A study approved before the cutover is exempt.
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=approved_at + timedelta(microseconds=1)
        ):
            self.assertEqual(self.violations(), {})

        # Archiving it releases the credit, which its approval should have spent.
        with self.captureOnCommitCallbacks(execute=True):
            study.archive(user=study.creator)
        self.assertEqual(
            StudyCreditAssignment.objects.get(study=study).status,
            AssignmentStatus.RELEASED,
        )
        self.assertEqual(self.violations(), {10: [study.pk]})

    def test_invariant_10_a_pre_cutover_submission_approved_after_it(self):
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME):
            study = self.submitted_study()
        submitted_at = StudyLog.objects.get(study=study, action="submitted").created_at
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=submitted_at + timedelta(microseconds=1)
        ):
            study.approve(user=self.staff)
            self.assertEqual(self.violations(), {})
            # Had it been approved with no credit at all, that would show.
            StudyCreditAssignment.objects.filter(study=study).delete()
            self.assertEqual(self.violations(), {10: [study.pk]})

    def test_invariant_10_an_active_study_with_no_credit_after_the_cutover_sweep(self):
        """From the day after the cutover, when the sweep has run, every active study holds
        a credit (decision 2026-12-21), whenever it was submitted."""
        study = self.make_study(state="active")
        self.assertEqual(self.violations(), {10: [study.pk]})
        # On the cutover's first day the sweep may not have run yet.
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=timezone.now() - timedelta(hours=23)
        ):
            self.assertEqual(self.violations(), {})
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME):
            self.assertEqual(self.violations(), {})
        services._take(study, action="start")
        self.assertEqual(self.violations(), {})
        # A paused study needs none: it takes one as it starts again.
        self.make_study(state="paused")
        self.assertEqual(self.violations(), {})

    def test_invariant_11_a_spent_credit_with_no_allowance(self):
        study = self.approved_study()
        assignment = StudyCreditAssignment.objects.get(study=study)
        drop_constraint(ASSIGNMENTS, "accounting_assignment_spent_fields")
        StudyCreditAssignment.objects.filter(pk=assignment.pk).update(allowance=None)
        self.assertEqual(self.violations(), {11: [assignment.pk]})

    def test_invariant_11_an_allowance_of_the_wrong_size(self):
        study = self.approved_study()
        assignment = StudyCreditAssignment.objects.get(study=study)
        StudyCreditAssignment.objects.filter(pk=assignment.pk).update(
            points_per_credit=100
        )
        self.assertEqual(self.violations(), {11: [assignment.pk]})

    def test_invariant_11_a_second_allowance_for_the_study(self):
        study = self.approved_study()
        assignment = StudyCreditAssignment.objects.get(study=study)
        services.grant(
            self.lab, 200, Unit.POINT, GrantType.STUDY_ALLOWANCE, study=study
        )
        self.assertEqual(self.violations(), {11: [assignment.pk]})

    def test_invariant_11_an_allowance_for_another_study(self):
        study = self.approved_study()
        other = self.approved_study()
        assignment = StudyCreditAssignment.objects.get(study=study)
        StudyCreditAssignment.objects.filter(pk=assignment.pk).update(
            allowance=StudyCreditAssignment.objects.get(study=other).allowance
        )
        self.assertEqual(self.violations(), {11: [assignment.pk]})

    def test_invariant_11_a_zero_point_credit_with_an_allowance(self):
        zero_lab = make_lab()
        services.grant(
            zero_lab,
            1,
            Unit.STUDY_CREDIT,
            GrantType.COMPLIMENTARY,
            points_per_credit=0,
        )
        study = make_study(zero_lab, comments_extra={})
        study.submit(user=study.creator)
        study.approve(user=self.staff)
        assignment = StudyCreditAssignment.objects.get(study=study)
        self.assertIsNone(assignment.allowance)
        self.assertEqual(self.violations(), {})

        stray = services.grant(
            zero_lab, 100, Unit.POINT, GrantType.STUDY_ALLOWANCE, study=study
        )
        drop_constraint(ASSIGNMENTS, "accounting_assignment_allowance_when_spent")
        StudyCreditAssignment.objects.filter(pk=assignment.pk).update(allowance=stray)
        self.assertEqual(self.violations(), {11: [assignment.pk]})

    def test_invariant_16_a_transfer_group_that_does_not_balance(self):
        study = self.approved_study()
        allowance = StudyCreditAssignment.objects.get(study=study).allowance
        point_lot = services.grant(self.lab, 100, Unit.POINT, GrantType.TOP_UP)
        source, target = services.assign_points_to_study(
            point_lot, study, 40, actor=self.staff
        )
        self.assertEqual(source.group_id, target.group_id)
        self.assertEqual(self.violations(), {})

        # A third row in the group that is not a transfer.
        services._post(
            allowance,
            -1,
            EntryType.CONSUME,
            group_id=source.group_id,
            effective_at=timezone.now(),
            study=study,
        )
        self.assertEqual(self.violations(), {16: [source.group_id]})

    def test_invariant_16_a_transfer_across_labs(self):
        other_lab = make_lab()
        other_lot = services.grant(other_lab, 100, Unit.POINT, GrantType.TOP_UP)
        study = self.make_study()
        allowance = services.grant(
            self.lab, 100, Unit.POINT, GrantType.STUDY_ALLOWANCE, study=study
        )
        now = timezone.now()
        # Make room in the allowance for the points to come back to.
        services._post(
            allowance,
            -10,
            EntryType.CONSUME,
            group_id=uuid.uuid4(),
            effective_at=now,
            study=study,
        )
        group = uuid.uuid4()
        services._post(
            other_lot, -10, EntryType.TRANSFER, group_id=group, effective_at=now
        )
        services._post(
            allowance,
            10,
            EntryType.TRANSFER,
            group_id=group,
            effective_at=now,
            study=study,
        )
        self.assertEqual(self.violations(), {16: [group]})

    def test_unlimited_lots_pass_invariants_2_and_3(self):
        lot = services.grant_unlimited_credits(
            make_lab(),
            GrantType.MEMBERSHIP,
            expires_at=timezone.now() + timedelta(days=30),
        )
        # No rows yet: not a violation of invariant 2 for an unlimited lot.
        self.assertEqual(self.violations(), {})
        studies = [make_study(lot.lab, comments_extra={}) for _ in range(3)]
        for study in studies:
            study.submit(user=study.creator)
        lot.refresh_from_db()
        self.assertEqual(lot.amount_remaining, -3)
        self.assertEqual(
            set(
                StudyCreditAssignment.objects.filter(study__in=studies).values_list(
                    "lot", flat=True
                )
            ),
            {lot.pk},
        )
        # A negative balance is fine on an unlimited lot (invariant 3)...
        self.assertEqual(self.violations(), {})
        # ...but not on a finite one.
        drop_constraint("accounting_lot", "accounting_lot_non_deficit_not_negative")
        Lot.objects.filter(pk=self.credit_lot.pk).update(amount_remaining=-1)
        self.assertEqual(self.violations().get(3), [self.credit_lot.pk])


class AuditStudyCreditsCommandTestCase(StudyCreditAuditTestCase):
    def test_a_clean_ledger_passes(self):
        self.approved_study()
        self.submitted_study()
        out, err = self.audit()
        self.assertEqual(out.strip(), "Study credits OK: no invariant violations.")
        self.assertEqual(err, "")

    def test_reports_an_approval_that_spent_no_credit(self):
        study = self.study_approved_without_spending()
        err = self.assertAuditFails(1)
        self.assertIn(
            "Invariant 10: 1 study(ies) approved since the cutover with no spent credit "
            f"assignment (first 1: {study.pk})",
            err,
        )

    def test_reports_a_release_that_did_not_happen(self):
        study = self.submitted_study()
        with self.captureOnCommitCallbacks(execute=False):
            study.retract(user=study.creator)
        assignment = StudyCreditAssignment.objects.get(study=study)
        self.assertEqual(assignment.status, AssignmentStatus.RESERVED)
        err = self.assertAuditFails(1)
        self.assertIn(
            f"Release check: 1 reserved credit(s) on a study that is not under review "
            f"or running (the release did not happen) (first 1: {assignment.pk})",
            err,
        )
        # Releasing it by hand clears the audit.
        services.release_stuck_reservation(
            assignment, actor=self.staff, reason="Missed"
        )
        out, _ = self.audit()
        self.assertEqual(out.strip(), "Study credits OK: no invariant violations.")

    def test_reports_the_invariants_it_shares_with_check_ledger(self):
        study = self.approved_study()
        assignment = StudyCreditAssignment.objects.get(study=study)
        StudyCreditAssignment.objects.filter(pk=assignment.pk).update(
            points_per_credit=1
        )
        err = self.assertAuditFails(1)
        self.assertIn("Invariant 11: 1 spent credit assignment(s)", err)

    def test_lists_stale_reservations_without_failing(self):
        stale = self.submitted_study()
        self.submitted_study()
        long_ago = timezone.now() - timedelta(days=45)
        StudyCreditAssignment.objects.filter(study=stale).update(reserved_at=long_ago)
        Study.objects.filter(pk=stale.pk).update(status_change_date=long_ago)
        assignment = StudyCreditAssignment.objects.get(study=stale)

        out, _ = self.audit()
        self.assertEqual(
            out.splitlines(),
            [
                "1 study(ies) have held a reserved credit with no state change for 30 "
                "day(s) or more:",
                f"  study {stale.pk} ({stale.name}), lab {self.lab.pk} ({self.lab.name}): "
                f"submitted since {long_ago:%Y-%m-%d}, assignment {assignment.uuid}",
                "Study credits OK: no invariant violations.",
            ],
        )
        out, _ = self.audit("--days", "60")
        self.assertEqual(out.strip(), "Study credits OK: no invariant violations.")

    def test_refuses_negative_days(self):
        with self.assertRaisesMessage(CommandError, "--days cannot be negative."):
            self.audit("--days", "-1")

    def test_is_read_only(self):
        study = self.submitted_study()
        with self.captureOnCommitCallbacks(execute=False):
            study.retract(user=study.creator)
        counts = (
            LedgerEntry.objects.count(),
            Lot.objects.count(),
            list(StudyCreditAssignment.objects.values_list("status", flat=True)),
        )
        self.assertAuditFails(1)
        self.assertEqual(
            counts,
            (
                LedgerEntry.objects.count(),
                Lot.objects.count(),
                list(StudyCreditAssignment.objects.values_list("status", flat=True)),
            ),
        )
