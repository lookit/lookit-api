"""The points check on activation, and the sweep at the accounting cutover.

Both start at ACCOUNTING_CHARGING_STARTS_AT, the cutover the credit gate shares (P10), as
decided on 2026-12-20 and 2026-12-21:

- From the cutover, a study can be activated only if it holds a study credit and has
  spendable points: its own, or points in its lab's pool whose scope covers it (D10, P1).
  Approval spends the credit; activation takes one only for a study approved before the
  cutover (services.check_and_take_study_credit). This module checks the points.
- At the cutover, every active study needs a credit too. Lab by lab, the active studies
  that hold none each take one, all or none: if the lab's credits cannot cover all of them,
  none takes one and they are all paused, so that the lab chooses which studies use the
  credits it has. Pausing, not rejecting: the studies have been reviewed, and activating
  one again takes its credit without another review.
- Then every active study of a lab whose pool holds no spendable points at all is paused,
  so that the lab chooses which studies use any points it adds. This pauses by lab, not by
  study, overriding P18 for now. A study with spendable points of its own, such as the
  allowance its credit has just minted, keeps running, as it doesn't need the pool.
- After the cutover, the points pause runs for a study's lab each time one of the study's
  responses becomes tallied, so a lab's studies stop at the first tallied response after its
  points run out, not only on the cutover night. Credits need no such check: a study spends
  its credit once, when it is approved, or first started if it was approved before the cutover.

This is interim. It looks only at the points spendable now, not at responses tallied but not
yet charged, so a lab can tally more responses than it has points until they are charged
at settlement. Stage 8's quota replaces it with pending cost (P18).
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet, Sum
from django.utils import timezone

from accounting import services
from accounting.models import AssignmentStatus, GrantType, Lot, StudyScope, Unit
from accounting.services import SUPPORT_CONTACT, _active_at

logger = logging.getLogger(__name__)

# How a pause for want of points shows in the admins' pause notification.
NO_POINTS_PAUSE_REASON = "lab has no points"

# How a pause at the cutover for want of study credits shows there.
NO_CREDITS_PAUSE_REASON = "lab has too few study credits"

# What a researcher whose change to a response paused the study for want of points is told.
PAUSED_FOR_POINTS_MESSAGE = (
    "Your study has been automatically paused because your lab has no points left. Any "
    "other active studies that use your lab's points have been paused too."
)


def points_gate_is_on(at=None) -> bool:
    """Whether activating a study needs points at ``at`` (default now).

    From ACCOUNTING_CHARGING_STARTS_AT, the moment the credit gate turns on too.
    """
    return (at or timezone.now()) >= settings.ACCOUNTING_CHARGING_STARTS_AT


def _spendable_lots(at) -> QuerySet:
    """Point lots spendable at ``at``: active, with a positive balance, and not a deficit (P2)."""
    return Lot.objects.filter(
        _active_at(at), unit=Unit.POINT, amount_remaining__gt=0
    ).exclude(grant_type=GrantType.DEFICIT)


def spendable_point_lots(lab, *, at=None, study=None) -> QuerySet:
    """The lab's point lots that hold points spendable at ``at`` (default now).

    Without ``study``, the lab's pool: lots of any scope that belong to no study. With
    ``study``, what it could spend: its own lots and the pool lots whose scope covers it.
    """
    lots = _spendable_lots(at or timezone.now()).filter(lab=lab)
    if study is None:
        return lots.filter(study__isnull=True)
    return lots.filter(
        Q(study=study)
        | Q(study__isnull=True, study_scope__in=StudyScope.covering(study))
    )


def spendable_points(lab, *, at=None, study=None) -> int:
    """The sum of ``spendable_point_lots``."""
    lots = spendable_point_lots(lab, at=at, study=study)
    return lots.aggregate(total=Sum("amount_remaining"))["total"] or 0


def has_spendable_points(study, *, at=None) -> bool:
    """Whether ``study`` has points it could spend at ``at`` (default now)."""
    if study.lab_id is None:
        return False
    return spendable_point_lots(study.lab, at=at, study=study).exists()


def activation_refusal(study, *, at=None) -> str | None:
    """Why ``study`` cannot be activated for want of points, or None if it can be."""
    if not points_gate_is_on(at) or has_spendable_points(study, at=at):
        return None
    study_type = "external" if study.study_type.is_external else "internal"
    return (
        f'Cannot start the study "{study.name}" ({study.id}): your lab has no points '
        f"available for {study_type} studies, and each response uses points. Please "
        f"contact {SUPPORT_CONTACT} to add points, then start the study again."
    )


def in_cutover_window(at=None) -> bool:
    """Whether ``at`` (default now) falls in the day that starts at the cutover.

    The nightly sweep runs every day, so exactly one run falls in this window.
    """
    at = at or timezone.now()
    cutover = settings.ACCOUNTING_CHARGING_STARTS_AT
    return cutover <= at < cutover + timedelta(days=1)


def studies_to_pause(*, at=None, lab=None) -> list:
    """The active studies to pause for want of points at ``at`` (default now), by lab then id.

    Every active study of a lab whose pool holds no spendable points of any scope, except a
    study with spendable points of its own. Studies with no lab are left alone. With ``lab``,
    only that lab's studies.
    """
    from studies.models import Study

    spendable = _spendable_lots(at or timezone.now())
    studies = Study.objects.filter(state="active", lab__isnull=False)
    if lab is not None:
        studies = studies.filter(lab=lab)
    return list(
        studies.exclude(lab__in=spendable.filter(study__isnull=True).values("lab"))
        .exclude(id__in=spendable.filter(study__isnull=False).values("study"))
        .select_related("lab")
        .order_by("lab_id", "id")
    )


def pause_study_without_points(study) -> bool:
    """Pause ``study`` if it is still active, telling its researchers why. Returns whether it did."""
    with transaction.atomic():
        study.refresh_from_db()
        if study.state != "active":
            return False
        study.pause(system_reason=NO_POINTS_PAUSE_REASON)
    study.notify_researchers_of_points_pause()
    return True


def pause_study_without_credit(study) -> bool:
    """Pause ``study`` if it is still active with no credit, telling its researchers why.

    Returns whether it did. A study that has taken a credit since the sweep found it, by
    being paused and started again, is left running.
    """
    with transaction.atomic():
        study.refresh_from_db()
        if study.state != "active" or services.holds_study_credit(study):
            return False
        study.pause(system_reason=NO_CREDITS_PAUSE_REASON)
    study.notify_researchers_of_credit_pause()
    return True


def _pause_each(studies, log, pause=None) -> dict:
    """Pause each study in its own transaction, with ``pause`` (default
    pause_study_without_points). One failure doesn't hold back the rest; it is logged and
    counted. Returns the counts and the ids of the studies paused."""
    pause = pause or pause_study_without_points
    paused, failed = [], 0
    for study in studies:
        try:
            if pause(study):
                paused.append(study.id)
        except Exception:
            failed += 1
            log.exception("Could not pause study %s (%s)", study.pk, study.uuid)
    return {"paused": len(paused), "failed": failed, "study_ids": paused}


def pause_labs_without_points(*, at=None, log=None) -> dict:
    """Pause every study ``studies_to_pause`` gives: the points half of the cutover sweep."""
    return _pause_each(studies_to_pause(at=at), log or logger)


def studies_needing_a_credit() -> dict:
    """The active studies that hold no live credit assignment, by lab: {lab: [studies]}.

    Labs and studies in id order. Studies with no lab are left alone, as the points pause
    leaves them.
    """
    from studies.models import Study

    studies = (
        Study.objects.filter(state="active", lab__isnull=False)
        .exclude(
            credit_assignments__status__in=(
                AssignmentStatus.RESERVED,
                AssignmentStatus.SPENT,
            )
        )
        .select_related("lab", "study_type")
        .order_by("lab_id", "id")
    )
    by_lab = {}
    for study in studies:
        by_lab.setdefault(study.lab, []).append(study)
    return by_lab


def plan_cutover(*, at=None) -> dict:
    """What the cutover sweep would do, writing nothing.

    It is worked out as of ``at``: by default the cutover while that is still to come, and
    now once it has passed. So before the cutover it counts the credits and points that
    will be usable then, such as a membership's that starts that day, and not those that
    will have expired. It can only use what has been granted and which studies are active so
    far, so run it again after either changes.

    Returns ``{"credited": {lab: [studies]}, "short": {lab: [studies]}, "no_points":
    [studies]}``: the studies that would each take a credit, those that would be paused
    because their lab's credits cannot cover them all, and those that would then be paused
    for want of points. It runs the sweep's credit step in a transaction that it rolls
    back, so its answer is the one the sweep would give, allowances minted included.
    """
    at = at or max(timezone.now(), settings.ACCOUNTING_CHARGING_STARTS_AT)
    credited, short = {}, {}
    with transaction.atomic():
        for lab, studies in studies_needing_a_credit().items():
            if services.take_study_credits(studies, at=at):
                credited[lab] = studies
            else:
                short[lab] = studies
        paused_for_credits = {s.pk for studies in short.values() for s in studies}
        no_points = [
            s for s in studies_to_pause(at=at) if s.pk not in paused_for_credits
        ]
        transaction.set_rollback(True)
    return {"credited": credited, "short": short, "no_points": no_points}


def sweep_at_cutover(*, at=None, log=None) -> dict:
    """The cutover sweep: give the active studies credits, then pause what cannot run.

    For each lab, its active studies with no credit each take one, all or none
    (services.take_study_credits). If its credits cannot cover them all, those studies are
    paused and their researchers emailed. Then every study ``studies_to_pause`` gives is
    paused for want of points. One lab's or one study's failure doesn't hold back the rest;
    it is logged and counted in ``failed``.

    Raises RuntimeError before the cutover, whatever ``at`` is, having changed nothing.

    Returns the counts: ``credited`` (studies that took a credit), ``paused_for_credits``,
    ``paused_for_points`` and ``failed``, and ``study_ids``, the ids of the studies paused.
    """
    if not points_gate_is_on():
        raise RuntimeError(
            "The accounting cutover has not passed yet, so the cutover sweep cannot run. "
            "To see what it would do, use plan_cutover or the sweep_studies_at_cutover "
            "command."
        )
    log = log or logger
    credited, failed = 0, 0
    short = []
    for lab, studies in studies_needing_a_credit().items():
        try:
            covered = services.take_study_credits(studies)
        except Exception:
            # Nothing was written for the lab. Its researchers aren't told their lab is
            # short of credits when that may not be so.
            failed += len(studies)
            log.exception("Could not take study credits for lab %s", lab.pk)
            continue
        if covered:
            credited += len(studies)
        else:
            short.extend(studies)
    for_credits = _pause_each(short, log, pause=pause_study_without_credit)
    for_points = pause_labs_without_points(at=at, log=log)
    return {
        "credited": credited,
        "paused_for_credits": for_credits["paused"],
        "paused_for_points": for_points["paused"],
        "failed": failed + for_credits["failed"] + for_points["failed"],
        "study_ids": for_credits["study_ids"] + for_points["study_ids"],
    }


def pause_lab_if_out_of_points(study) -> dict | None:
    """After one of ``study``'s responses becomes tallied: if its lab has run out of points,
    pause the lab's studies, as the cutover sweep would. Does nothing before the cutover.

    Runs inside the response's save, so it never raises: a study it cannot pause is logged
    and counted instead. ``study`` itself is paused in place, so the caller's copy is
    current. Returns the counts, or None if there was nothing to pause.
    """
    if study.lab_id is None or not points_gate_is_on():
        return None
    try:
        # A savepoint, so that a failed query can't abort the transaction the response
        # is being saved in.
        with transaction.atomic():
            studies = studies_to_pause(lab=study.lab)
    except Exception:
        logger.exception("Could not check the points of lab %s", study.lab_id)
        return None
    if not studies:
        return None
    return _pause_each([study if s.pk == study.pk else s for s in studies], logger)
