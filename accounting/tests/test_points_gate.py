"""The credit and points checks on activation, the cutover sweep that gives every active
study a credit or pauses it, and the pause of a lab's studies when it has no points, at the
cutover and whenever a response becomes tallied (decisions of 2026-12-20 and 2026-12-21,
ahead of Stage 8's quota).

Studies are activated and paused through their real workflow, so these tests cover the
hooks in studies/workflow.py as well as accounting.points_gate and accounting.services
behind them.
"""

import json
import logging
from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_celery_beat.models import PeriodicTask
from django_dynamic_fixture import G
from guardian.shortcuts import assign_perm

from accounting import points_gate, services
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
from accounting.tasks import sweep_studies_at_cutover
from accounting.tests import (
    CUTOVER_LONG_AGO,
    CUTOVER_TO_COME,
    make_deficit,
    make_lab,
    make_study,
)
from accounts.models import Child, User
from accounts.tests.test_accounts import Force2FAClient
from studies.helpers import ResponseEligibility
from studies.models import ConsentRuling, Response, Study, StudyLog, StudyType
from studies.permissions import StudyPermission


def grant_points(lab, amount=100, *, study_scope=StudyScope.ANY, **kwargs):
    kwargs.setdefault("grant_type", GrantType.COMPLIMENTARY)
    return services.grant(lab, amount, Unit.POINT, study_scope=study_scope, **kwargs)


def grant_allowance(study, amount=50):
    return services.grant(
        study.lab, amount, Unit.POINT, GrantType.STUDY_ALLOWANCE, study=study
    )


def grant_credits(
    lab, amount=1, *, points_per_credit=0, study_scope=StudyScope.ANY, **kwargs
):
    """Study credits, by default worth no points, so that they mint no allowance and a
    test of the points check sees only the points it grants."""
    kwargs.setdefault("grant_type", GrantType.COMPLIMENTARY)
    return services.grant(
        lab,
        amount,
        Unit.STUDY_CREDIT,
        points_per_credit=points_per_credit,
        study_scope=study_scope,
        **kwargs,
    )


def grant_unlimited(lab, *, study_scope=StudyScope.ANY):
    return services.grant_unlimited_credits(
        lab,
        GrantType.MEMBERSHIP,
        expires_at=timezone.now() + timedelta(days=30),
        study_scope=study_scope,
    )


def live_assignment(study):
    return StudyCreditAssignment.objects.exclude(status=AssignmentStatus.RELEASED).get(
        study=study
    )


def balance(lot):
    lot.refresh_from_db()
    return lot.amount_remaining


def lapse(lot):
    """Move a lot's expiry into the past, as if its period had run out."""
    Lot.objects.filter(pk=lot.pk).update(
        granted_at=timezone.now() - timedelta(days=10),
        expires_at=timezone.now() - timedelta(seconds=1),
    )


def respond(study, **kwargs):
    """A new response to ``study``, eligible and complete, so tallied as it is saved."""
    child = G(
        Child,
        user=G(User, is_active=True),
        birthday=date.today() - timedelta(days=365),
    )
    fields = {
        "study": study,
        "child": child,
        "study_type": study.study_type,
        "is_preview": False,
        "completed": True,
        "completed_consent_frame": True,
        "eligibility": [ResponseEligibility.ELIGIBLE],
        "sequence": [],
        "exp_data": {},
        "is_tallied": False,
        "is_tallied_researcher_override": None,
        "tally_settled_at": None,
    }
    return G(Response, **{**fields, **kwargs})


@override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_LONG_AGO)
class PointsGateTestCase(TestCase):
    """The cutover passed, notification emails stubbed out, one lab and a researcher."""

    def setUp(self):
        send_mail = patch("studies.models.send_mail")
        self.send_mail = send_mail.start()
        self.addCleanup(send_mail.stop)
        self.lab = make_lab()
        self.researcher = G(User, is_active=True, is_researcher=True)

    def make_study(self, *, lab=None, external=False, state="approved"):
        return make_study(
            lab or self.lab,
            external=external,
            state=state,
            built=True,
            comments_extra={},
            # Any child is eligible, so that the responses of ``respond`` are tallied.
            min_age_years=0,
            min_age_months=0,
            min_age_days=0,
            max_age_years=18,
            max_age_months=0,
            max_age_days=0,
            criteria_expression="",
        )

    def activate(self, study):
        study.activate(user=self.researcher)

    def assertStateIs(self, study, state):
        self.assertEqual(Study.objects.get(pk=study.pk).state, state)

    def emails(self, template):
        return [
            call
            for call in self.send_mail.delay.call_args_list
            if call.args[0] == template
        ]


class ActivationTestCase(PointsGateTestCase):
    """The points check. The lab has study credits worth no points, so that each study
    can take one and the points check decides; ActivationCreditTestCase tests the credit."""

    def setUp(self):
        super().setUp()
        grant_credits(self.lab, 20)

    def assertRefused(self, study):
        with self.assertRaises(RuntimeError) as raised:
            self.activate(study)
        self.assertStateIs(study, study.state)
        return str(raised.exception)

    def test_a_lab_with_no_points_cannot_activate_a_study(self):
        study = self.make_study()
        message = self.assertRefused(study)
        self.assertEqual(
            message,
            f'Cannot start the study "{study.name}" ({study.id}): your lab has no points '
            "available for internal studies, and each response uses points. Please "
            f"contact {services.SUPPORT_CONTACT} to add points, then start the study "
            "again.",
        )
        self.assertStateIs(study, "approved")

    def test_nor_restart_a_paused_one(self):
        study = self.make_study(state="paused")
        self.assertRefused(study)
        self.assertStateIs(study, "paused")

    def test_the_message_names_the_study_type(self):
        study = self.make_study(external=True)
        self.assertIn("available for external studies", self.assertRefused(study))

    def test_points_in_the_lab_pool_let_a_study_start(self):
        grant_points(self.lab)
        study = self.make_study()
        self.activate(study)
        self.assertStateIs(study, "active")

    def test_points_of_another_scope_do_not(self):
        grant_points(self.lab, study_scope=StudyScope.EXTERNAL_ONLY)
        internal, external = self.make_study(), self.make_study(external=True)
        self.assertRefused(internal)
        self.activate(external)
        self.assertStateIs(external, "active")

    def test_a_study_with_points_of_its_own_can_start_with_an_empty_pool(self):
        study = self.make_study(state="paused")
        grant_allowance(study)
        self.activate(study)
        self.assertStateIs(study, "active")

    def test_another_studys_points_do_not_count(self):
        other = self.make_study()
        grant_allowance(other)
        self.assertRefused(self.make_study())

    def test_another_labs_points_do_not_count(self):
        grant_points(make_lab())
        self.assertRefused(self.make_study())

    def test_a_study_credit_worth_no_points_is_not_enough(self):
        study = self.make_study()
        self.assertIn("your lab has no points", self.assertRefused(study))

    def test_points_that_are_not_spendable_do_not_count(self):
        expired = grant_points(self.lab)
        lapse(expired)
        grant_points(self.lab, granted_at=timezone.now() + timedelta(days=1))
        make_deficit(self.lab, Unit.POINT, 10)
        self.assertRefused(self.make_study())

    def test_a_pool_lot_with_nothing_left_does_not_count(self):
        lot = grant_points(self.lab)
        Lot.objects.filter(pk=lot.pk).update(amount_remaining=0)
        self.assertFalse(points_gate.has_spendable_points(self.make_study()))

    def test_the_other_checks_still_run(self):
        grant_points(self.lab)
        study = make_study(self.lab, state="approved", built=False, comments_extra={})
        with self.assertRaisesMessage(RuntimeError, "has not been built"):
            self.activate(study)

    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_before_the_cutover_a_study_starts_without_points(self):
        study = self.make_study()
        self.activate(study)
        self.assertStateIs(study, "active")

    def test_the_check_turns_itself_on_at_the_cutover(self):
        study = self.make_study()
        cutover = settings.ACCOUNTING_CHARGING_STARTS_AT
        self.assertIsNone(
            points_gate.activation_refusal(study, at=cutover - timedelta(seconds=1))
        )
        self.assertIsNotNone(points_gate.activation_refusal(study, at=cutover))


class ActivationCreditTestCase(PointsGateTestCase):
    """From the cutover, a study takes a study credit as it starts if it holds none
    (decision 2026-12-21). The lab has points, so the points check passes."""

    def setUp(self):
        super().setUp()
        grant_points(self.lab)

    def assertRefused(self, study):
        state = study.state
        with self.assertRaises(services.InsufficientStudyCredits) as raised:
            self.activate(study)
        self.assertStateIs(study, state)
        self.assertFalse(StudyCreditAssignment.objects.filter(study=study).exists())
        return str(raised.exception)

    def test_a_study_approved_before_the_cutover_takes_a_credit_as_it_starts(self):
        lot = grant_credits(self.lab, 2, points_per_credit=200)
        study = self.make_study()
        self.activate(study)
        self.assertStateIs(study, "active")
        assignment = live_assignment(study)
        self.assertEqual(assignment.status, AssignmentStatus.SPENT)
        self.assertEqual(assignment.lot, lot)
        self.assertEqual(assignment.reserved_by, self.researcher)
        self.assertEqual(
            assignment.reserve_entry.memo,
            f"Reserved for study {study.uuid} as it started",
        )
        self.assertEqual(balance(lot), 1)
        # Spent at once, as approval would have: the allowance is the study's own points.
        allowance = assignment.allowance
        self.assertEqual(
            (allowance.study, allowance.amount_granted, allowance.grant_type),
            (study, 200, GrantType.STUDY_ALLOWANCE),
        )
        self.assertEqual(
            allowance.entries.get(entry_type=EntryType.GRANT).memo,
            f"Minted by starting study {study.uuid}",
        )

    def test_so_does_a_paused_study_with_none(self):
        lot = grant_credits(self.lab)
        study = self.make_study(state="paused")
        self.activate(study)
        self.assertStateIs(study, "active")
        self.assertEqual(live_assignment(study).lot, lot)

    def test_a_study_that_holds_a_credit_takes_no_other(self):
        lot = grant_credits(self.lab, 2)
        study = self.make_study()
        self.activate(study)
        study.pause(user=self.researcher)
        self.activate(study)
        self.assertEqual(StudyCreditAssignment.objects.filter(study=study).count(), 1)
        self.assertEqual(balance(lot), 1)

    def test_a_study_spends_its_credit_on_approval_and_none_as_it_starts(self):
        lot = grant_credits(self.lab, 2, points_per_credit=200)
        study = self.make_study(state="created")
        study.submit(user=self.researcher)
        self.assertEqual(live_assignment(study).status, AssignmentStatus.RESERVED)
        study.approve(user=G(User, is_active=True, is_staff=True))
        spent = live_assignment(study)
        self.assertEqual(spent.status, AssignmentStatus.SPENT)
        self.assertEqual(spent.allowance.amount_granted, 200)
        self.activate(study)
        study.pause(user=self.researcher)
        self.activate(study)
        self.assertEqual(live_assignment(study), spent)
        self.assertEqual(live_assignment(study).spent_at, spent.spent_at)
        self.assertEqual(balance(lot), 1)

    def test_a_reserved_credit_is_spent_as_the_study_starts(self):
        """A study approved while the gate was off, because the cutover was postponed after
        it was submitted, still holds the credit it reserved. Starting it spends that one.
        """
        lot = grant_credits(self.lab, points_per_credit=200)
        study = self.make_study()
        reserved = services.check_and_reserve_study_credit(study)
        self.activate(study)
        assignment = live_assignment(study)
        self.assertEqual(assignment.pk, reserved.pk)
        self.assertEqual(assignment.status, AssignmentStatus.SPENT)
        self.assertEqual(assignment.allowance.amount_granted, 200)
        self.assertEqual(balance(lot), 0)

    def test_a_lab_with_no_credit_cannot_start_a_study(self):
        study = self.make_study()
        message = self.assertRefused(study)
        self.assertEqual(
            message,
            f'Cannot start the study "{study.name}" ({study.id}): it needs a study '
            "credit to start, and your lab's study credit balance for internal studies "
            f"is 0. Please contact {services.SUPPORT_CONTACT} for study credits.",
        )

    def test_nor_restart_a_paused_one(self):
        self.assertRefused(self.make_study(state="paused"))

    def test_credits_of_another_scope_do_not_count(self):
        lot = grant_credits(self.lab, study_scope=StudyScope.EXTERNAL_ONLY)
        message = self.assertRefused(self.make_study())
        self.assertIn("none that can be used for internal studies", message)
        external = self.make_study(external=True)
        self.activate(external)
        self.assertEqual(live_assignment(external).lot, lot)

    def test_an_unlimited_lot_admits_a_study_as_it_starts(self):
        lot = grant_unlimited(self.lab)
        study = self.make_study()
        self.activate(study)
        assignment = live_assignment(study)
        self.assertEqual(
            (assignment.lot, assignment.status, assignment.allowance),
            (lot, AssignmentStatus.SPENT, None),
        )

    def test_a_finite_credit_is_used_before_an_unlimited_lot(self):
        grant_unlimited(self.lab)
        finite = grant_credits(self.lab)
        study = self.make_study()
        self.activate(study)
        self.assertEqual(live_assignment(study).lot, finite)

    def test_the_credit_is_given_back_if_the_points_check_refuses(self):
        lab = make_lab()
        lot = grant_credits(lab)
        study = self.make_study(lab=lab)
        with self.assertRaisesMessage(RuntimeError, "your lab has no points"):
            self.activate(study)
        self.assertStateIs(study, "approved")
        self.assertFalse(StudyCreditAssignment.objects.filter(study=study).exists())
        self.assertFalse(LedgerEntry.objects.filter(study=study).exists())
        self.assertEqual(balance(lot), 1)

    def test_nor_is_one_taken_if_an_earlier_check_refuses(self):
        lot = grant_credits(self.lab)
        study = make_study(self.lab, state="approved", built=False, comments_extra={})
        with self.assertRaisesMessage(RuntimeError, "has not been built"):
            self.activate(study)
        self.assertEqual(balance(lot), 1)

    def test_the_allowance_a_credit_mints_lets_a_study_start_with_an_empty_pool(self):
        lab = make_lab()
        grant_credits(lab, points_per_credit=200)
        study = self.make_study(lab=lab)
        self.activate(study)
        self.assertStateIs(study, "active")

    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_before_the_cutover_no_credit_is_needed_or_taken(self):
        lot = grant_credits(self.lab)
        study = self.make_study()
        self.activate(study)
        self.assertStateIs(study, "active")
        self.assertFalse(StudyCreditAssignment.objects.filter(study=study).exists())
        self.assertEqual(balance(lot), 1)

    def test_no_way_into_active_skips_the_credit(self):
        """The backstop in _finalize_state_change, for a transition without the hook."""
        study = self.make_study()
        with self.assertRaisesMessage(RuntimeError, "it holds no spent study credit"):
            study.to_active(user=self.researcher)
        self.assertStateIs(study, "approved")
        # A credit that is only reserved is not enough either.
        grant_credits(self.lab)
        services.check_and_reserve_study_credit(study)
        with self.assertRaisesMessage(RuntimeError, "it holds no spent study credit"):
            study.to_active(user=self.researcher)
        self.assertStateIs(study, "approved")


class ActivationViewTestCase(PointsGateTestCase):
    """A researcher starting a study from its page sees why it can't start."""

    def setUp(self):
        super().setUp()
        self.lab.approved_to_test = True
        self.lab.save()
        self.lab.researchers.add(self.researcher)
        self.study = G(
            Study,
            lab=self.lab,
            creator=self.researcher,
            study_type=StudyType.get_external(),
            state="approved",
            built=True,
            comments_extra={},
        )
        self.study.admin_group.user_set.add(self.researcher)
        assign_perm(
            StudyPermission.CHANGE_STUDY_STATUS.prefixed_codename,
            self.researcher,
            self.study,
        )
        self.client = Force2FAClient()
        self.client.force_login(self.researcher)

    def post_activate(self):
        url = reverse("exp:change-study-status", kwargs={"pk": self.study.pk})
        return self.client.post(url, {"trigger": "activate"}, follow=True)

    def assertToldOnce(self, response, text):
        self.assertStateIs(self.study, "approved")
        errors = [str(m) for m in response.context["messages"]]
        self.assertEqual(len(errors), 1)
        self.assertIn("TRANSITION ERROR", errors[0])
        self.assertIn(text, errors[0])
        self.assertIn(services.SUPPORT_CONTACT, errors[0])

    def test_the_researcher_is_told_to_get_a_credit(self):
        grant_points(self.lab)
        self.assertToldOnce(self.post_activate(), "it needs a study credit to start")

    def test_the_researcher_is_told_to_get_points(self):
        grant_credits(self.lab)
        self.assertToldOnce(self.post_activate(), "your lab has no points")

    def test_with_a_credit_and_points_the_study_starts(self):
        grant_credits(self.lab)
        grant_points(self.lab)
        self.post_activate()
        self.assertStateIs(self.study, "active")


class CutoverSweepTestCase(PointsGateTestCase):
    def test_pauses_every_active_study_of_a_lab_with_no_points(self):
        first = self.make_study(state="active")
        second = self.make_study(state="active", external=True)
        self.assertEqual(
            points_gate.pause_labs_without_points(),
            {"paused": 2, "failed": 0, "study_ids": [first.id, second.id]},
        )
        self.assertStateIs(first, "paused")
        self.assertStateIs(second, "paused")
        log = StudyLog.objects.filter(study=first, action="paused").get()
        self.assertIsNone(log.user)

    def test_leaves_every_study_of_a_lab_with_points_of_any_scope(self):
        """By lab, not by study: a lab with any points decides which studies use them."""
        grant_points(self.lab, study_scope=StudyScope.EXTERNAL_ONLY)
        internal = self.make_study(state="active")
        self.assertEqual(points_gate.studies_to_pause(), [])
        points_gate.pause_labs_without_points()
        self.assertStateIs(internal, "active")

    def test_leaves_a_study_with_points_of_its_own(self):
        own = self.make_study(state="active")
        grant_allowance(own)
        other = self.make_study(state="active")
        self.assertEqual(points_gate.studies_to_pause(), [other])

    def test_counts_only_spendable_points(self):
        lapse(grant_points(self.lab))
        make_deficit(self.lab, Unit.POINT, 10)
        study = self.make_study(state="active")
        self.assertEqual(points_gate.studies_to_pause(), [study])

    def test_leaves_studies_that_are_not_active_and_studies_with_no_lab(self):
        for state in ("created", "submitted", "approved", "paused", "deactivated"):
            self.make_study(state=state)
        G(
            Study,
            lab=None,
            study_type=StudyType.get_external(),
            state="active",
            comments_extra={},
        )
        self.assertEqual(points_gate.studies_to_pause(), [])

    def test_lists_by_lab(self):
        other_lab = make_lab()
        b = self.make_study(lab=other_lab, state="active")
        a = self.make_study(state="active")
        c = self.make_study(lab=other_lab, state="active")
        expected = sorted([a, b, c], key=lambda s: (s.lab_id, s.id))
        self.assertEqual(points_gate.studies_to_pause(), expected)

    def test_tells_researchers_and_admins_why(self):
        study = self.make_study(state="active")
        points_gate.pause_labs_without_points()

        [researchers] = self.emails("notify_researchers_of_points_pause")
        self.assertEqual(
            researchers.args[1], f"{study.name}: Study paused - your lab has no points"
        )
        self.assertEqual(researchers.kwargs["lab_name"], self.lab.name)
        self.assertEqual(
            researchers.kwargs["support_contact"], services.SUPPORT_CONTACT
        )
        [admins] = self.emails("notify_admins_of_study_action")
        self.assertEqual(admins.kwargs["researcher_name"], "System (lab has no points)")
        self.assertEqual(admins.kwargs["action"], "paused")

    def test_a_max_responses_pause_still_says_so(self):
        study = self.make_study(state="active")
        study.pause()
        [admins] = self.emails("notify_admins_of_study_action")
        self.assertEqual(
            admins.kwargs["researcher_name"], "System (max responses reached)"
        )

    def test_skips_a_study_paused_meanwhile(self):
        study = self.make_study(state="active")
        Study.objects.filter(pk=study.pk).update(state="paused")
        self.assertFalse(points_gate.pause_study_without_points(study))
        self.assertEqual(self.emails("notify_researchers_of_points_pause"), [])

    def test_one_failure_does_not_stop_the_rest(self):
        first = self.make_study(state="active")
        second = self.make_study(state="active")
        real = points_gate.pause_study_without_points

        def fail_first(study):
            if study.pk == first.pk:
                raise RuntimeError("boom")
            return real(study)

        with (
            patch.object(
                points_gate, "pause_study_without_points", side_effect=fail_first
            ),
            self.assertLogs("accounting.tasks", "ERROR") as logs,
        ):
            result = points_gate.pause_labs_without_points(
                log=logging.getLogger("accounting.tasks")
            )
        self.assertEqual(result, {"paused": 1, "failed": 1, "study_ids": [second.id]})
        self.assertIn(str(first.uuid), logs.output[0])
        self.assertStateIs(first, "active")


class CutoverCreditSweepTestCase(PointsGateTestCase):
    """The sweep's credit step: lab by lab, every active study takes a credit, or none does
    and they are all paused (decision 2026-12-21). Its points step is
    CutoverSweepTestCase's pause_labs_without_points."""

    def sweep(self, **kwargs):
        return points_gate.sweep_at_cutover(**kwargs)

    def test_a_lab_whose_credits_cover_its_active_studies_spends_one_on_each(self):
        lot = grant_credits(self.lab, 3, points_per_credit=200)
        internal = self.make_study(state="active")
        external = self.make_study(state="active", external=True)
        self.assertEqual(
            self.sweep(),
            {
                "credited": 2,
                "paused_for_credits": 0,
                "paused_for_points": 0,
                "failed": 0,
                "study_ids": [],
            },
        )
        for study in (internal, external):
            self.assertStateIs(study, "active")
            assignment = live_assignment(study)
            self.assertEqual(assignment.status, AssignmentStatus.SPENT)
            self.assertIsNone(assignment.reserved_by)
            self.assertEqual(assignment.allowance.amount_granted, 200)
        self.assertEqual(balance(lot), 1)
        self.assertEqual(self.send_mail.delay.call_count, 0)

    def test_a_lab_short_of_credits_has_them_all_paused_and_spends_none(self):
        grant_points(self.lab)
        lot = grant_credits(self.lab)
        first = self.make_study(state="active")
        second = self.make_study(state="active")
        result = self.sweep()
        self.assertEqual(
            (result["credited"], result["paused_for_credits"], result["study_ids"]),
            (0, 2, [first.id, second.id]),
        )
        self.assertStateIs(first, "paused")
        self.assertStateIs(second, "paused")
        self.assertFalse(StudyCreditAssignment.objects.exists())
        self.assertEqual(balance(lot), 1)

    def test_tells_researchers_and_admins_why(self):
        study = self.make_study(state="active")
        self.sweep()
        [researchers] = self.emails("notify_researchers_of_credit_pause")
        self.assertEqual(
            researchers.args[1],
            f"{study.name}: Study paused - your lab needs study credits",
        )
        self.assertEqual(researchers.kwargs["lab_name"], self.lab.name)
        self.assertEqual(
            researchers.kwargs["support_contact"], services.SUPPORT_CONTACT
        )
        [admins] = self.emails("notify_admins_of_study_action")
        self.assertEqual(
            admins.kwargs["researcher_name"], "System (lab has too few study credits)"
        )
        # Paused for want of credits, it isn't paused again for want of points.
        self.assertEqual(self.emails("notify_researchers_of_points_pause"), [])

    def test_a_paused_study_can_then_start_with_a_credit(self):
        grant_points(self.lab)
        study = self.make_study(state="active")
        self.make_study(state="active")
        self.sweep()
        lot = grant_credits(self.lab)
        study.refresh_from_db()
        self.activate(study)
        self.assertStateIs(study, "active")
        self.assertEqual(live_assignment(study).lot, lot)

    def test_one_lab_short_of_credits_does_not_hold_back_another(self):
        grant_points(self.lab)
        grant_credits(self.lab)
        covered = self.make_study(state="active")
        short = self.make_study(lab=make_lab(), state="active")
        self.sweep()
        self.assertStateIs(covered, "active")
        self.assertStateIs(short, "paused")

    def test_credits_go_where_they_cover_every_study(self):
        """An internal study that an unlimited lot covers leaves the lab's one finite ANY
        credit to the external study, which nothing else covers."""
        grant_unlimited(self.lab, study_scope=StudyScope.INTERNAL_ONLY)
        finite = grant_credits(self.lab)
        internal = self.make_study(state="active")
        external = self.make_study(state="active", external=True)
        self.assertEqual(self.sweep()["credited"], 2)
        self.assertEqual(live_assignment(external).lot, finite)
        self.assertTrue(live_assignment(internal).lot.is_unlimited)

    def test_each_study_takes_a_credit_its_scope_allows(self):
        grant_credits(self.lab, study_scope=StudyScope.EXTERNAL_ONLY)
        grant_credits(self.lab, study_scope=StudyScope.INTERNAL_ONLY)
        external = self.make_study(state="active", external=True)
        self.make_study(state="active", external=True)
        self.sweep()
        self.assertStateIs(external, "paused")
        self.assertFalse(StudyCreditAssignment.objects.exists())

    def test_studies_that_hold_a_credit_keep_it_and_keep_running(self):
        grant_points(self.lab)
        grant_credits(self.lab)
        holding = self.make_study(state="active")
        services._take(holding, action="start")
        lacking = self.make_study(state="active")
        self.assertEqual(self.sweep()["paused_for_credits"], 1)
        self.assertStateIs(holding, "active")
        self.assertStateIs(lacking, "paused")
        self.assertEqual(StudyCreditAssignment.objects.filter(study=holding).count(), 1)

    def test_studies_that_are_not_active_take_no_credit(self):
        lot = grant_credits(self.lab, 10)
        for state in ("created", "submitted", "approved", "paused", "deactivated"):
            self.make_study(state=state)
        self.assertEqual(self.sweep()["credited"], 0)
        self.assertEqual(balance(lot), 10)

    def test_then_pauses_the_studies_of_a_lab_without_points(self):
        grant_credits(self.lab)
        study = self.make_study(state="active")
        result = self.sweep()
        self.assertEqual(
            (result["credited"], result["paused_for_points"], result["study_ids"]),
            (1, 1, [study.id]),
        )
        self.assertStateIs(study, "paused")
        self.assertEqual(len(self.emails("notify_researchers_of_points_pause")), 1)

    def test_the_allowance_a_credit_mints_keeps_a_study_running_without_pool_points(
        self,
    ):
        grant_credits(self.lab, points_per_credit=200)
        study = self.make_study(state="active")
        self.assertEqual(self.sweep()["paused_for_points"], 0)
        self.assertStateIs(study, "active")

    def test_a_lab_whose_credits_cannot_be_taken_is_left_and_counted(self):
        grant_points(self.lab)
        study = self.make_study(state="active")
        with (
            patch.object(
                services, "take_study_credits", side_effect=DatabaseError("boom")
            ),
            self.assertLogs("accounting.points_gate", "ERROR") as logs,
        ):
            result = self.sweep()
        self.assertEqual((result["failed"], result["paused_for_credits"]), (1, 0))
        self.assertIn(f"lab {self.lab.pk}", logs.output[0])
        self.assertStateIs(study, "active")
        self.assertEqual(self.send_mail.delay.call_count, 0)

    def test_skips_a_study_that_has_taken_a_credit_meanwhile(self):
        study = self.make_study(state="active")
        grant_credits(self.lab)
        services._take(study, action="start")
        self.assertFalse(points_gate.pause_study_without_credit(study))
        self.assertStateIs(study, "active")

    def test_the_plan_is_what_the_sweep_does_and_writes_nothing(self):
        covered_lab, short_lab, pointless_lab = make_lab(), make_lab(), make_lab()
        grant_credits(covered_lab, points_per_credit=200)
        grant_credits(short_lab)
        lot = grant_credits(pointless_lab)
        covered = self.make_study(lab=covered_lab, state="active")
        short = [self.make_study(lab=short_lab, state="active") for _ in range(2)]
        pointless = self.make_study(lab=pointless_lab, state="active")
        rows = LedgerEntry.objects.count()

        plan = points_gate.plan_cutover()
        self.assertEqual(
            plan,
            {
                "credited": {covered_lab: [covered], pointless_lab: [pointless]},
                "short": {short_lab: short},
                "no_points": [pointless],
            },
        )
        self.assertEqual(LedgerEntry.objects.count(), rows)
        self.assertFalse(StudyCreditAssignment.objects.exists())
        self.assertEqual(balance(lot), 1)
        for study in (covered, pointless, *short):
            self.assertStateIs(study, "active")

        result = self.sweep()
        self.assertEqual(
            (
                result["credited"],
                result["paused_for_credits"],
                result["paused_for_points"],
            ),
            (2, 2, 1),
        )

    def test_before_the_cutover_the_plan_is_what_the_sweep_will_do_then(self):
        """It counts the lots usable at the cutover, not the ones usable today."""
        first_day = services.accounting_day(timezone.now()) + timedelta(days=10)
        cutover = services.accounting_midnight(first_day)
        member, buyer, lapsing, early = (make_lab() for _ in range(4))
        # Both start at the cutover: a membership, and a credit worth points.
        services.grant_interim_membership(member, starts_on=first_day, notes="Waived")
        grant_credits(buyer, points_per_credit=200, granted_at=cutover)
        # Usable today, but expired by the cutover.
        grant_credits(lapsing, expires_at=cutover - timedelta(days=1))
        grant_points(early, expires_at=cutover - timedelta(days=1))
        grant_credits(early)
        studies = {
            lab: self.make_study(lab=lab, state="active")
            for lab in (member, buyer, lapsing, early)
        }
        rows = LedgerEntry.objects.count()

        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=cutover):
            plan = points_gate.plan_cutover()
            self.assertEqual(
                plan,
                {
                    "credited": {lab: [studies[lab]] for lab in (member, buyer, early)},
                    "short": {lapsing: [studies[lapsing]]},
                    "no_points": [studies[early]],
                },
            )
            self.assertEqual(LedgerEntry.objects.count(), rows)
            self.assertFalse(StudyCreditAssignment.objects.exists())

            with patch("django.utils.timezone.now", return_value=cutover):
                result = self.sweep()
        self.assertEqual(
            result,
            {
                "credited": 3,
                "paused_for_credits": 1,
                "paused_for_points": 1,
                "failed": 0,
                "study_ids": [studies[lapsing].id, studies[early].id],
            },
        )

    def test_refuses_to_run_before_the_cutover(self):
        """However it is called: the task and the command check the date themselves too."""
        lab, short_lab = make_lab(), make_lab()
        lot = grant_credits(lab)
        studies = [
            self.make_study(lab=lab, state="active"),
            self.make_study(lab=short_lab, state="active"),
        ]
        cutover = timezone.now() + timedelta(hours=1)
        with override_settings(ACCOUNTING_CHARGING_STARTS_AT=cutover):
            for at in (None, cutover):
                with self.assertRaisesMessage(RuntimeError, "has not passed yet"):
                    self.sweep(at=at)
        self.assertFalse(StudyCreditAssignment.objects.exists())
        self.assertEqual(balance(lot), 1)
        for study in studies:
            self.assertStateIs(study, "active")


class CutoverTaskTestCase(PointsGateTestCase):
    def test_sweeps_on_the_day_that_starts_at_the_cutover(self):
        study = self.make_study(state="active")
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=timezone.now() - timedelta(minutes=5)
        ):
            self.assertEqual(
                sweep_studies_at_cutover(),
                {
                    "credited": 0,
                    "paused_for_credits": 1,
                    "paused_for_points": 0,
                    "failed": 0,
                    "study_ids": [study.id],
                },
            )
        self.assertStateIs(study, "paused")

    def test_does_nothing_on_any_other_day(self):
        study = self.make_study(state="active")
        for cutover in (
            CUTOVER_LONG_AGO,
            CUTOVER_TO_COME,
            timezone.now() - timedelta(days=1, seconds=1),
            timezone.now() + timedelta(seconds=1),
        ):
            with override_settings(ACCOUNTING_CHARGING_STARTS_AT=cutover):
                self.assertEqual(sweep_studies_at_cutover(), {"skipped": True})
        self.assertStateIs(study, "active")

    def test_is_scheduled_nightly_after_midnight_on_the_cleanup_queue(self):
        task = PeriodicTask.objects.get(
            task="accounting.tasks.sweep_studies_at_cutover"
        )
        self.assertTrue(task.enabled)
        self.assertEqual((task.crontab.hour, task.crontab.minute), ("0", "5"))
        self.assertEqual(task.crontab.day_of_week, "*")
        self.assertEqual(str(task.crontab.timezone), "America/New_York")
        self.assertEqual(
            settings.CELERY_TASK_ROUTES["accounting.tasks.sweep_studies_at_cutover"],
            {"queue": "cleanup"},
        )


class SweepStudiesAtCutoverCommandTestCase(PointsGateTestCase):
    def call(self, *args):
        out = StringIO()
        call_command("sweep_studies_at_cutover", *args, stdout=out)
        return out.getvalue()

    def test_lists_what_it_would_do_and_changes_nothing(self):
        short = self.make_study(state="active")
        other_lab = make_lab()
        grant_credits(other_lab)
        pointless = self.make_study(lab=other_lab, state="active")
        out = self.call()
        self.assertEqual(
            out.splitlines(),
            [
                "Would each take a study credit:",
                f"  {other_lab.name} (lab {other_lab.pk})",
                f"    {pointless.name} (study {pointless.pk}, {pointless.uuid})",
                "Would be paused, as their lab's study credits cannot cover them all:",
                f"  {self.lab.name} (lab {self.lab.pk})",
                f"    {short.name} (study {short.pk}, {short.uuid})",
                "Would be paused, as their lab has no points:",
                f"  {other_lab.name} (lab {other_lab.pk})",
                f"    {pointless.name} (study {pointless.pk}, {pointless.uuid})",
                "1 studies would take a credit and 2 would be paused. Run with --apply "
                "to do it.",
            ],
        )
        self.assertStateIs(short, "active")
        self.assertStateIs(pointless, "active")
        self.assertFalse(StudyCreditAssignment.objects.exists())

    def test_apply_does_it(self):
        grant_points(self.lab)
        grant_credits(self.lab)
        credited = self.make_study(state="active")
        short = self.make_study(lab=make_lab(), state="active")
        out = self.call("--apply")
        self.assertIn(
            "1 studies took a credit. Paused 1 studies for want of credits and 0 for "
            "want of points; 0 could not be swept.",
            out,
        )
        self.assertStateIs(credited, "active")
        self.assertStateIs(short, "paused")

    def test_says_when_there_is_nothing_to_do(self):
        grant_points(self.lab)
        grant_credits(self.lab)
        self.activate(self.make_study())
        self.assertIn(
            "Every active study holds a study credit, and none belongs to a lab "
            "without points.",
            self.call(),
        )

    def test_reports_failure(self):
        self.make_study(state="active")
        result = {
            "credited": 0,
            "paused_for_credits": 0,
            "paused_for_points": 0,
            "failed": 1,
            "study_ids": [],
        }
        with (
            patch.object(points_gate, "sweep_at_cutover", return_value=result),
            self.assertRaisesMessage(CommandError, "could not be swept"),
        ):
            self.call("--apply")

    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_refuses_to_apply_before_the_cutover(self):
        study = self.make_study(state="active")
        with self.assertRaisesMessage(CommandError, "has not passed yet"):
            self.call("--apply")
        self.assertStateIs(study, "active")

    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_previews_before_the_cutover(self):
        study = self.make_study(state="active")
        out = self.call()
        self.assertEqual(out.splitlines()[0], "At the cutover, 2100-01-01 00:00 EST:")
        self.assertIn(f"{study.name} (study {study.pk}", out)


class TallyPauseTestCase(PointsGateTestCase):
    """After the cutover, a response that becomes tallied pauses its lab's studies if the
    lab has run out of points, as the cutover sweep does."""

    def rule(self, response, action):
        G(ConsentRuling, response=response, action=action, arbiter=self.researcher)

    def assertTallied(self, response, tallied=True):
        self.assertEqual(Response.objects.get(pk=response.pk).is_tallied, tallied)

    def test_a_tallied_response_pauses_the_labs_studies(self):
        study = self.make_study(state="active")
        other = self.make_study(state="active", external=True)
        elsewhere = self.make_study(lab=make_lab(), state="active")
        response = respond(study)
        self.assertTallied(response)
        self.assertStateIs(study, "paused")
        self.assertStateIs(other, "paused")
        self.assertStateIs(elsewhere, "active")
        self.assertEqual(len(self.emails("notify_researchers_of_points_pause")), 2)
        log = StudyLog.objects.filter(study=study, action="paused").get()
        self.assertIsNone(log.user)
        self.assertEqual(
            {
                e.kwargs["researcher_name"]
                for e in self.emails("notify_admins_of_study_action")
            },
            {"System (lab has no points)"},
        )

    def test_the_responding_study_is_paused_in_place(self):
        study = self.make_study(state="active")
        response = respond(study)
        self.assertEqual(response.study.state, "paused")

    def test_a_tallied_response_of_an_external_study_does_too(self):
        study = self.make_study(state="active", external=True)
        respond(study, completed=False, completed_consent_frame=False)
        self.assertStateIs(study, "paused")

    def test_a_lab_with_points_keeps_running(self):
        grant_points(self.lab)
        study = self.make_study(state="active")
        respond(study)
        self.assertStateIs(study, "active")
        self.assertEqual(self.emails("notify_researchers_of_points_pause"), [])

    def test_points_of_either_scope_keep_the_lab_running(self):
        # As in the sweep: the pause is for a lab with no points at all.
        grant_points(self.lab, study_scope=StudyScope.EXTERNAL_ONLY)
        study = self.make_study(state="active")
        respond(study)
        self.assertStateIs(study, "active")

    def test_a_study_with_points_of_its_own_keeps_running(self):
        own = self.make_study(state="active")
        grant_allowance(own)
        pooled = self.make_study(state="active")
        respond(own)
        self.assertStateIs(own, "active")
        self.assertStateIs(pooled, "paused")

    def test_an_untallied_response_pauses_nothing(self):
        study = self.make_study(state="active")
        response = respond(study, is_preview=True)
        self.assertTallied(response, False)
        self.assertStateIs(study, "active")

    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_before_the_cutover_nothing_is_paused(self):
        study = self.make_study(state="active")
        respond(study)
        self.assertStateIs(study, "active")
        self.assertEqual(self.emails("notify_researchers_of_points_pause"), [])

    def test_a_response_is_checked_when_it_becomes_tallied(self):
        study = self.make_study(state="active")
        response = respond(study, completed=False)
        self.assertTallied(response, False)
        self.assertStateIs(study, "active")
        response.completed = True
        response.save()
        self.assertTallied(response)
        self.assertStateIs(study, "paused")

    def test_accepting_consent_that_tallies_a_response_pauses(self):
        lot = grant_points(self.lab)
        study = self.make_study(state="active")
        response = respond(study)
        self.rule(response, "rejected")
        self.assertTallied(response, False)
        lapse(lot)
        self.assertStateIs(study, "active")
        self.rule(response, "accepted")
        self.assertTallied(response)
        self.assertStateIs(study, "paused")

    def test_a_response_that_stops_being_tallied_pauses_nothing(self):
        lot = grant_points(self.lab)
        study = self.make_study(state="active")
        response = respond(study)
        lapse(lot)
        self.rule(response, "rejected")
        self.assertTallied(response, False)
        self.assertStateIs(study, "active")

    def test_a_response_the_researcher_does_not_count_pauses_nothing(self):
        study = self.make_study(state="active")
        respond(study, is_tallied_researcher_override=False)
        self.assertStateIs(study, "active")

    def test_a_study_at_its_response_limit_is_paused_for_that(self):
        study = self.make_study(state="active")
        Study.objects.filter(pk=study.pk).update(max_responses=1)
        study.refresh_from_db()
        other = self.make_study(state="active")
        respond(study)
        self.assertStateIs(study, "paused")
        self.assertStateIs(other, "paused")
        [limit] = self.emails("notify_researchers_of_max_responses_pause")
        self.assertEqual(limit.kwargs["study_id"], study.id)
        [points] = self.emails("notify_researchers_of_points_pause")
        self.assertEqual(points.kwargs["study_id"], other.id)

    def test_the_response_is_saved_when_the_check_fails(self):
        study = self.make_study(state="active")
        with (
            patch.object(
                points_gate, "studies_to_pause", side_effect=DatabaseError("boom")
            ),
            self.assertLogs("accounting.points_gate", "ERROR") as logs,
        ):
            response = respond(study)
        self.assertTallied(response)
        self.assertStateIs(study, "active")
        self.assertIn(f"lab {self.lab.pk}", logs.output[0])

    def test_a_study_that_cannot_be_paused_does_not_stop_the_response(self):
        study = self.make_study(state="active")
        with (
            patch.object(
                Study,
                "notify_administrators_of_pause",
                side_effect=RuntimeError("boom"),
            ),
            self.assertLogs("accounting.points_gate", "ERROR") as logs,
        ):
            response = respond(study)
        self.assertTallied(response)
        self.assertStateIs(study, "active")
        self.assertIn(str(study.uuid), logs.output[0])


class TallyPauseViewTestCase(PointsGateTestCase):
    """A researcher whose change to a response pauses the study is told why."""

    def setUp(self):
        super().setUp()
        self.study = self.make_study(state="active")
        self.study.admin_group.user_set.add(self.researcher)
        self.client = Force2FAClient()
        self.client.force_login(self.researcher)

    def set_tallied(self, response, value):
        url = reverse(
            "exp:study-responses-researcher-update", kwargs={"pk": self.study.pk}
        )
        data = {"responseId": response.id, "field": "is_tallied", "value": value}
        reply = self.client.post(url, json.dumps(data), content_type="application/json")
        self.assertEqual(reply.status_code, 200)
        return reply.json()

    def test_counting_a_response_pauses_the_study(self):
        response = respond(self.study, completed=False)
        reply = self.set_tallied(response, True)
        self.assertStateIs(self.study, "paused")
        self.assertEqual(reply["message"], points_gate.PAUSED_FOR_POINTS_MESSAGE)

    def test_not_counting_one_pauses_nothing(self):
        lot = grant_points(self.lab)
        response = respond(self.study)
        lapse(lot)
        reply = self.set_tallied(response, False)
        self.assertStateIs(self.study, "active")
        self.assertNotIn("message", reply)

    def test_accepting_consent_pauses_the_study(self):
        lot = grant_points(self.lab)
        response = respond(self.study)
        G(ConsentRuling, response=response, action="rejected", arbiter=self.researcher)
        lapse(lot)
        url = reverse(
            "exp:study-responses-consent-manager", kwargs={"pk": self.study.pk}
        )
        data = {"comments": json.dumps({}), "accepted": str(response.uuid)}
        reply = self.client.post(url, data, follow=True)
        self.assertStateIs(self.study, "paused")
        self.assertIn(
            points_gate.PAUSED_FOR_POINTS_MESSAGE,
            [str(m) for m in reply.context["messages"]],
        )
