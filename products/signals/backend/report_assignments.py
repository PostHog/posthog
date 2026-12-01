"""Claim and pull request lifecycle for signal reports."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, TypedDict

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import structlog

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.github.attribution import bounded_github_identity_lookup
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity
from posthog.models.github_integration_base import GitHubIntegrationBase, GitHubIntegrationError
from posthog.models.integration import GitHubIntegration
from posthog.models.user import User

from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.artefact_schemas import Dismissal, TaskRunArtefact, WorkClaim, WorkRelease
from products.signals.backend.claim_display_name import claim_display_name
from products.signals.backend.claim_takeover_notification import notify_claim_taken_over
from products.signals.backend.models import (
    InvalidStatusTransition,
    SignalReport,
    SignalReportArtefact,
    SignalReportAssignment,
)
from products.signals.backend.pull_request_merger import PullRequestMerger
from products.signals.backend.pull_requests import (
    PullRequestStateSource,
    apply_report_completion,
    import_report_pull_requests,
    link_pull_request,
    update_pull_request_state,
)
from products.signals.backend.report_claims import (
    ReportClaim,
    actor_can_release_claim,
    actor_owns_claim,
    actor_works_under_claim,
    claim_from_artefact,
    get_active_claim,
    is_claim_of_person,
    is_claim_of_task_creator,
    responsible_user,
)
from products.signals.backend.report_monitoring_attempts import complete_implementation
from products.signals.backend.transition_credit import TransitionCredit
from products.tasks.backend.facade import api as tasks_facade

if TYPE_CHECKING:
    from products.signals.backend.implementation_pr import ImplementationPr

logger = structlog.get_logger(__name__)

# The parser accepts any integer and any owner/repo length, but the columns are a positive bigint
# and a bounded varchar — so a hand-crafted URL only fails once the row reaches Postgres.
MAX_PR_NUMBER = 2**63 - 1
MAX_REPOSITORY_LENGTH = SignalReportAssignment._meta.get_field("repository").max_length or 200

CLAIMABLE_REPORT_STATUSES = frozenset(
    {
        SignalReport.Status.READY,
        SignalReport.Status.PENDING_INPUT,
        SignalReport.Status.POTENTIAL,
        SignalReport.Status.CANDIDATE,
        SignalReport.Status.IN_PROGRESS,
        SignalReport.Status.FAILED,
    }
)


class ReportClaimConflict(Exception):
    pass


class InvalidPullRequestUrl(Exception):
    pass


class AssigneeSnapshot(TypedDict):
    kind: str | None
    user_id: int | None
    task_id: str | None
    agent: str | None
    claimed_at: str | None


class PullRequestSnapshot(TypedDict):
    url: str
    repository: str | None
    number: int | None
    state: str | None
    merged: bool


class AssignmentSnapshot(TypedDict):
    assignee: AssigneeSnapshot | None
    implementation_pr: PullRequestSnapshot | None


@frozen
class PullRequestDetails:
    url: str
    repository: str
    number: int
    state: str
    merged: bool
    merged_at: datetime | None = None
    merged_by: PullRequestMerger | None = None


def assignment_snapshot(
    report: SignalReport, assignment: ReportClaim | None, *, include_pull_request: bool = True
) -> AssignmentSnapshot:
    assignee: AssigneeSnapshot | None = None
    if assignment is not None:
        assignee = AssigneeSnapshot(
            kind=assignment.actor_kind,
            user_id=assignment.actor_user_id,
            task_id=str(assignment.actor_task_id) if assignment.actor_task_id else None,
            agent=assignment.actor_agent,
            claimed_at=assignment.claimed_at.isoformat(),
        )
    from products.signals.backend.implementation_pr import fetch_implementation_pr_state_for_reports

    implementation_pr: PullRequestSnapshot | None = None
    pr = (
        fetch_implementation_pr_state_for_reports([str(report.id)], team_id=report.team_id).get(str(report.id))
        if include_pull_request
        else None
    )
    if pr is not None:
        parsed = GitHubIntegration.parse_pull_request_url(pr.url)
        implementation_pr = {
            "url": pr.url,
            "repository": parsed.repository if parsed else None,
            "number": parsed.number if parsed else None,
            "state": pr.state,
            "merged": pr.merged,
        }
    return {"assignee": assignee, "implementation_pr": implementation_pr}


def create_claim(report: SignalReport, actor: ArtefactAttribution, *, task_id: str | None = None) -> ReportClaim:
    claim = SignalReportArtefact.add_log(
        team_id=report.team_id,
        report_id=str(report.id),
        content=WorkClaim(display_name=claim_display_name(report, actor)),
        attribution=actor,
    )
    task_id = actor.task_id or task_id
    if task_id:
        _associate_task_with_claim(report, task_id, claim)
    return claim_from_artefact(claim)


def _associate_task_with_claim(report: SignalReport, task_id: str, claim: SignalReportArtefact) -> None:
    associations = SignalReportArtefact.objects.filter(
        team_id=report.team_id,
        report_id=report.id,
        type="task_run",
        task_id=task_id,
    )
    if associations.filter(claim__isnull=True).update(claim=claim) or associations.filter(claim=claim).exists():
        return
    # A rerun under a new claim needs its own association, so the run's PR links to the current claim and not
    # to one an earlier run released.
    SignalReportArtefact.add_log(
        team_id=report.team_id,
        report_id=str(report.id),
        content=TaskRunArtefact(task_id=task_id, product="tasks", type="agent_run"),
        attribution=ArtefactAttribution.from_task(task_id),
        claim_id=str(claim.id),
    )


def assignment_actor(assignment: SignalReportAssignment) -> ArtefactAttribution:
    if assignment.actor_kind == "task" and assignment.actor_task_id:
        if tasks_facade.task_exists(str(assignment.actor_task_id), assignment.team_id):
            return ArtefactAttribution.from_task(str(assignment.actor_task_id))
        return ArtefactAttribution.system()
    if assignment.actor_kind == "agent" and assignment.actor_user_id and assignment.actor_agent:
        return ArtefactAttribution.from_agent(assignment.actor_user_id, assignment.actor_agent)
    if assignment.actor_kind == "user" and assignment.actor_user_id:
        return ArtefactAttribution.from_user(assignment.actor_user_id)
    return ArtefactAttribution.system()


def release_claim(claim: ReportClaim, actor: ArtefactAttribution, *, takeover: bool = False) -> None:
    if not SignalReportArtefact.objects.filter(team_id=claim.team_id, id=claim.claim_id).exists():
        import_report_pull_requests(SignalReport.objects.get(team_id=claim.team_id, id=claim.report_id))
    SignalReportArtefact.add_log(
        team_id=claim.team_id,
        report_id=str(claim.report_id),
        content=WorkRelease(reason="taken_over" if takeover else "released"),
        attribution=actor,
        claim_id=str(claim.claim_id),
    )


def claim_report_for_task(*, team_id: int, report_id: str, task_id: str, for_task_creator: bool = False) -> ReportClaim:
    """Claim the report for the work of a task, unless the task already works under the active claim.

    With `for_task_creator`, a new claim goes to the person who started the task, because that
    person chose to do the work, and readers hide task claims. A task without a creator keeps a
    task claim.
    """
    with transaction.atomic():
        report = SignalReport.objects.select_for_update().get(id=report_id, team_id=team_id)
        import_report_pull_requests(report)
        claim = get_active_claim(team_id=team_id, report_id=report_id)
        actor = ArtefactAttribution.from_task(task_id)
        if claim is not None and is_claim_of_task_creator(claim, task_id):
            # The person who claimed the report started this task, so the task works under their
            # claim. Replacing it would remove the person from the report while they still own the work.
            claim_artefact = SignalReportArtefact.objects.filter(team_id=team_id, id=claim.claim_id).first()
            if claim_artefact is not None:
                _associate_task_with_claim(report, task_id, claim_artefact)
            return claim
        if claim is not None and not actor_owns_claim(claim, actor):
            raise ReportClaimConflict("This report already has an active claim.")
        if claim is not None:
            return claim
        creator_id = tasks_facade.get_task_creator_ids([task_id], [team_id]).get(task_id) if for_task_creator else None
        if creator_id is None:
            return create_claim(report, actor)
        return create_claim(report, ArtefactAttribution.from_user(creator_id), task_id=task_id)


def hand_off_task_claims(*, team_id: int, task_id: str, previous_user_id: int) -> None:
    """Move the report claims a task works under from its previous owner to the person who owns it now.

    The task's runs work under its creator's claim, so a claim left with the previous owner would refuse
    every later run of the task. Call after the handoff commits: each report is locked here, and holding
    the task's lock at the same time would invert the lock order a rerun takes.
    """
    report_ids = (
        SignalReportArtefact.objects.filter(team_id=team_id, type="task_run", task_id=task_id, claim__isnull=False)
        .values_list("report_id", flat=True)
        .distinct()
    )
    # A later handoff can commit before this runs, so the claim goes to whoever owns the task now.
    current_owner_id = tasks_facade.get_task_creator_ids([task_id], [team_id]).get(task_id)
    if current_owner_id is None or current_owner_id == previous_user_id:
        return
    target = ArtefactAttribution.from_user(current_owner_id)
    for report_id in list(report_ids):
        with transaction.atomic():
            report = SignalReport.objects.select_for_update().filter(id=report_id, team_id=team_id).first()
            claim = get_active_claim(team_id=team_id, report_id=str(report_id)) if report is not None else None
            if report is None or claim is None or not is_claim_of_person(claim, previous_user_id):
                continue
            tasks_under_claim = {
                str(other)
                for other in SignalReportArtefact.objects.filter(
                    team_id=team_id, type="task_run", claim_id=claim.claim_id
                ).values_list("task_id", flat=True)
            }
            # Another task of the previous owner, such as a replacement implementation, works under the same
            # claim and still needs it.
            if tasks_under_claim != {task_id}:
                continue
            release_claim(claim, target, takeover=True)
            create_claim(report, target, task_id=task_id)


def _pull_request_details(team_id: int, pr_url: str, *, raise_on_error: bool = False) -> PullRequestDetails:
    parsed = GitHubIntegrationBase.parse_pull_request_url(pr_url)
    if parsed is None:
        raise InvalidPullRequestUrl("pr_url must be a GitHub pull request URL.")
    if not 0 < parsed.number <= MAX_PR_NUMBER:
        raise InvalidPullRequestUrl("pr_url must end in a positive pull request number.")
    repository = parsed.repository.lower()
    if len(repository) > MAX_REPOSITORY_LENGTH:
        raise InvalidPullRequestUrl("pr_url repository name is too long.")

    details = PullRequestDetails(
        url=pr_url,
        repository=repository,
        number=parsed.number,
        state=SignalReportAssignment.PrState.UNKNOWN,
        merged=False,
    )
    try:
        github = GitHubIntegration.first_for_team_repository(
            team_id, parsed.repository, source="signals_reviewers", priority=Priority.NORMAL
        )
    except Exception:
        logger.exception(
            "signals.assignment.integration_lookup_failed",
            team_id=team_id,
            repository=parsed.repository,
        )
        if raise_on_error:
            raise
        return details
    if github is None:
        return details

    try:
        status = github.get_pull_request(parsed.repository, parsed.number)
    except Exception:
        logger.exception(
            "signals.assignment.pr_fetch_failed",
            team_id=team_id,
            repository=parsed.repository,
            pr_number=parsed.number,
        )
        if raise_on_error:
            raise
        return details
    if not status.get("success"):
        logger.warning(
            "signals.assignment.pr_fetch_failed",
            team_id=team_id,
            repository=parsed.repository,
            pr_number=parsed.number,
            error=status.get("error"),
        )
        if raise_on_error and status.get("status_code") != 404:
            raise GitHubIntegrationError("Unable to verify pull request state", status_code=status.get("status_code"))
        return details

    merged = bool(status.get("merged"))
    if merged:
        pr_state = SignalReportAssignment.PrState.MERGED
    elif status.get("state") == "closed":
        pr_state = SignalReportAssignment.PrState.CLOSED
    elif status.get("draft"):
        pr_state = SignalReportAssignment.PrState.DRAFT
    elif status.get("state") == "open":
        pr_state = SignalReportAssignment.PrState.OPEN
    else:
        pr_state = SignalReportAssignment.PrState.UNKNOWN
    raw_merged_at = status.get("merged_at")
    try:
        merged_at = parse_datetime(raw_merged_at) if isinstance(raw_merged_at, str) else None
    except ValueError:
        merged_at = None
    return PullRequestDetails(
        url=status.get("url") or pr_url,
        repository=details.repository,
        number=details.number,
        state=pr_state,
        merged=merged,
        merged_at=merged_at if merged_at is not None and timezone.is_aware(merged_at) else None,
        merged_by=PullRequestMerger.from_github(status.get("merged_by")) if merged else None,
    )


def sync_task_pull_request_to_assignments(
    *,
    team_id: int,
    task_id: str,
    pr_url: str,
    pr_state: str | None = None,
    pr_merged: bool = False,
) -> int:
    """Copy a task-run PR onto reports still owned by that task, or without an explicit PR."""
    parsed = GitHubIntegrationBase.parse_pull_request_url(pr_url)
    if parsed is None or not 0 < parsed.number <= MAX_PR_NUMBER:
        return 0
    repository = parsed.repository.lower()
    if len(repository) > MAX_REPOSITORY_LENGTH:
        return 0

    state = pr_state if pr_state in SignalReportAssignment.PrState.values else SignalReportAssignment.PrState.UNKNOWN
    merged = pr_merged or state == SignalReportAssignment.PrState.MERGED
    if merged:
        state = SignalReportAssignment.PrState.MERGED

    report_ids = SignalReport.pr_target_report_ids_for_tasks(team_id, [task_id])
    if not report_ids:
        return 0

    actor = ArtefactAttribution.from_task(task_id)
    with transaction.atomic():
        reports = list(
            SignalReport.objects.select_for_update(no_key=True)
            .filter(team_id=team_id, id__in=report_ids)
            .order_by("id")
        )
        for report in reports:
            import_report_pull_requests(report, notify_reviewers=True)
            historical = (
                SignalReportArtefact.objects.filter(
                    team_id=team_id,
                    report_id=report.id,
                    type="work_claim",
                    task_id=task_id,
                )
                .order_by("-created_at", "-id")
                .first()
            )
            # A task that works under its creator's claim holds no claim of its own, so its PR
            # goes to the claim that its run artefact is attached to.
            claim_id = (
                historical.id
                if historical
                else SignalReportArtefact.objects.filter(
                    team_id=team_id, report_id=report.id, type="task_run", task_id=task_id, claim__isnull=False
                )
                .order_by("-created_at", "-id")
                .values_list("claim_id", flat=True)
                .first()
            )
            link_pull_request(
                report=report,
                details=PullRequestDetails(
                    url=pr_url, repository=repository, number=parsed.number, state=state, merged=merged
                ),
                actor=actor,
                claim_id=str(claim_id) if claim_id else None,
                state_source=PullRequestStateSource.TASK_OUTPUT,
            )
        return len(reports)


MergerLookups = dict[frozenset[PullRequestMerger], User | None]


def _merger_user(team_id: int, prs: Sequence[ImplementationPr], lookups: MergerLookups | None = None) -> User | None:
    """The active org member whose linked GitHub account merged one of the pull requests.

    `lookups` holds the answers already found for the team. A caller that completes several reports
    for one pull request passes the same one for all of them, so the lookup runs once.
    """
    from products.signals.backend.pr_owner_assignments import (  # noqa: PLC0415 - its reviewer resolver reaches the signals facade, which imports this module
        github_identity_source,
    )
    from products.signals.backend.report_generation.resolve_reviewers import (  # noqa: PLC0415 - same cycle
        resolve_org_github_login_to_users,
    )

    mergers = frozenset(pr.merged_by for pr in prs if pr.merged and pr.merged_by is not None)
    if not mergers:
        return None
    if lookups is not None and mergers in lookups:
        return lookups[mergers]
    user: User | None = None
    try:
        # This runs under the report row lock, and on a webhook delivery that GitHub never retries.
        with bounded_github_identity_lookup():
            members = resolve_org_github_login_to_users(team_id, [merger.login for merger in mergers])
            for merger in sorted(mergers, key=lambda merger: merger.login.lower()):
                login = merger.login.lower()
                member = members.get(login)
                if member is None or not member.is_active:
                    continue
                identity = github_identity_source(member, login)
                # Another GitHub account can register a login that a member gave up, so the member's
                # linked account must carry the merger's id. A link with no id proves nothing.
                if identity is None or identity[1] != merger.github_id:
                    continue
                user = member
                break
    except Exception:
        logger.warning("signals.assignment.pr_merger_lookup_failed", team_id=team_id, exc_info=True)
    if lookups is not None:
        lookups[mergers] = user
    return user


def _pr_work_credit(
    report: SignalReport, prs: Sequence[ImplementationPr], merger_lookups: MergerLookups | None = None
) -> TransitionCredit | None:
    """The person behind the pull request work.

    A person who took the work on comes first: the holder of a person's claim, then who attached a PR.
    The person who merged it comes next. The creator of a task comes last, because an auto-started
    task runs as a suggested reviewer who may never have acted on the report.
    """
    claim = get_active_claim(team_id=report.team_id, report_id=report.id)
    if claim is not None and claim.actor_user is not None:
        return TransitionCredit(user=claim.actor_user, source="claim")
    for pr in prs:
        if pr.attached_by_user is not None:
            return TransitionCredit(user=pr.attached_by_user, source="pr_attacher")
    if (merger := _merger_user(report.team_id, prs, merger_lookups)) is not None:
        return TransitionCredit(user=merger, source="pr_merger")
    if claim is not None and (claim_task_creator := responsible_user(claim)) is not None:
        return TransitionCredit(user=claim_task_creator, source="task_creator")
    creators = tasks_facade.get_task_creator_ids([pr.task_id for pr in prs if pr.task_id], [report.team_id])
    for pr in prs:
        if pr.task_id and (creator_id := creators.get(pr.task_id)) is not None:
            creator = User.objects.filter(id=creator_id).first()
            return TransitionCredit(user=creator, source="task_creator") if creator is not None else None
    return None


def _apply_pr_report_state(
    report: SignalReport,
    pr_state: str | None,
    *,
    merged_at: datetime | None = None,
    prs: Sequence[ImplementationPr] = (),
    merger_lookups: MergerLookups | None = None,
) -> None:
    target = None
    if pr_state == SignalReportAssignment.PrState.MERGED:
        target = SignalReport.Status.RESOLVED
    elif pr_state == SignalReportAssignment.PrState.CLOSED:
        target = SignalReport.Status.SUPPRESSED
    if target is None or report.effective_status == target:
        return
    # Resolving a report closes its own pull request, and GitHub reports that close as an unmerged
    # close. Suppressing on it would undo the resolution moments after the person made it.
    if target == SignalReport.Status.SUPPRESSED and report.status in {
        SignalReport.Status.RESOLVED,
        SignalReport.Status.CLOSED,
        SignalReport.Status.MONITORING,
    }:
        return
    # The transition stays a system one. The owner is credited only in the status-change analytics.
    credit = _pr_work_credit(report, prs, merger_lookups)
    try:
        if target == SignalReport.Status.RESOLVED:
            complete_implementation(
                team_id=report.team_id,
                report_id=report.id,
                monitoring_started_at=merged_at,
                attribution=ArtefactAttribution.system(),
                credit=credit,
                from_pr_merge=True,
            )
            report.refresh_from_db()
            return
        updated_fields = report.transition_to(target)
    except (InvalidStatusTransition, ValueError, TypeError):
        logger.info(
            "signals.assignment.pr_state_transition_skipped",
            report_id=str(report.id),
            report_status=report.status,
            pr_state=pr_state,
        )
        return
    # GitHub already reports this pull request as closed or merged. Without this marker the
    # dismissal receiver queues a redundant close for every report that shares the pull request.
    report._status_from_pr_state = True  # type: ignore[attr-defined]
    report._transition_credit = credit  # type: ignore[attr-defined]
    with transaction.atomic():
        report.save(update_fields=updated_fields)
        if target == SignalReport.Status.SUPPRESSED:
            SignalReportArtefact.append_dismissal(
                team_id=report.team_id,
                report_id=str(report.id),
                content=Dismissal(state="suppressed"),
                attribution=ArtefactAttribution.system(),
            )


def _held_by_another_person(claim: ReportClaim, user: User) -> bool:
    # Task claims are left out: auto-start runs tasks as a suggested reviewer who never took the work on.
    return claim.actor_kind in ("user", "agent") and claim.actor_user_id not in (None, user.id)


def _claim_holder(claim: ReportClaim) -> ArtefactAttribution:
    if claim.actor_kind == "agent" and claim.actor_user_id is not None:
        return ArtefactAttribution.from_agent(claim.actor_user_id, claim.actor_agent or "")
    if claim.actor_user_id is not None:
        return ArtefactAttribution.from_user(claim.actor_user_id)
    return ArtefactAttribution.system()


def _all_pull_requests_attached(report: SignalReport, details: list[PullRequestDetails]) -> bool:
    existing_prs = set(
        SignalReportArtefact.objects.filter(
            team_id=report.team_id, report_id=report.id, pull_request__isnull=False
        ).values_list("pull_request__repository", "pull_request__number")
    )
    return all((pr.repository, pr.number) in existing_prs for pr in details)


def _repeats_attach_under_ended_claim(
    report: SignalReport, claim_id: str, actor: ArtefactAttribution, details: list[PullRequestDetails]
) -> bool:
    """Whether the call only repeats pull requests already attached under a claim that has ended.

    Dismissing releases the claim, so an agent that retries its attach after the dismissal still names the old claim.
    """
    if not details or report.effective_status in CLAIMABLE_REPORT_STATUSES:
        return False
    claim = SignalReportArtefact.objects.filter(
        team_id=report.team_id, report_id=report.id, id=claim_id, type="work_claim"
    ).first()
    if claim is None or not actor_works_under_claim(claim_from_artefact(claim), actor):
        return False
    return _all_pull_requests_attached(report, details)


def claim_report(
    *,
    report: SignalReport,
    actor: ArtefactAttribution,
    user: User,
    was_impersonated: bool,
    pr_url: str | None = None,
    release: bool = False,
    pull_requests: list[str] | None = None,
    claim_id: str | None = None,
    takeover: bool = False,
    takeover_claim_id: str | None = None,
    on_new_claim: Callable[..., None] | None = None,
) -> ReportClaim | None:
    """Claim, release, or attach a PR to one report and return the current assignment.

    `on_new_claim` runs after commit, only when this call started a claim, with `takeover` set when
    it replaced someone else's claim.
    """
    if release and (pr_url or pull_requests or takeover):
        raise ReportClaimConflict("Release cannot be combined with pull requests or takeover.")
    urls = list(dict.fromkeys(([pr_url] if pr_url else []) + (pull_requests or [])))
    details = sorted(
        (_pull_request_details(report.team_id, url) for url in urls), key=lambda pr: (pr.repository, pr.number)
    )

    with transaction.atomic():
        locked_report = SignalReport.objects.select_for_update(no_key=True).get(id=report.id, team_id=report.team_id)
        import_report_pull_requests(locked_report, notify_reviewers=True)
        assignment = get_active_claim(team_id=report.team_id, report_id=report.id)
        # Only the pull requests in this call change the implementation PR, so a claim without any skips reading
        # it, which a bulk claim would otherwise do twice per report. A task actor's claim also links the task's
        # runs to the report, so it keeps the full read.
        include_pull_request = bool(details) or actor.task_id is not None
        before = assignment_snapshot(locked_report, assignment, include_pull_request=include_pull_request)
        if claim_id and (assignment is None or str(assignment.claim_id) != claim_id):
            # Dismissing a report already ends its claim, so the release an agent sends when it walks away
            # has nothing left to do.
            if release and assignment is None:
                return None
            if not release and _repeats_attach_under_ended_claim(locked_report, claim_id, actor, details):
                return None
            raise ReportClaimConflict("This claim is no longer active.")
        if (
            claim_id
            and assignment is not None
            and not release
            and not actor_works_under_claim(assignment, actor, user_id=user.id)
        ):
            raise ReportClaimConflict("This claim belongs to another actor.")

        if release:
            if assignment is None:
                return None
            if assignment.actor_kind and not actor_can_release_claim(assignment, actor, user_id=user.id):
                raise ReportClaimConflict("Only the current assignee can release this report.")
            release_claim(assignment, actor)
            assignment = None
        else:
            report_status = locked_report.effective_status
            if report_status not in CLAIMABLE_REPORT_STATUSES:
                if (
                    not takeover
                    and assignment is not None
                    and actor_works_under_claim(assignment, actor, user_id=user.id)
                    and _all_pull_requests_attached(locked_report, details)
                ):
                    return assignment
                raise ReportClaimConflict(f"Reports with status '{report_status}' cannot be claimed.")
            took_over = False
            # Another actor of the claim holder resumes their claim, unless it asks to take it over, as when a
            # person turns their agent's claim into their own.
            if assignment is not None and (
                not actor_works_under_claim(assignment, actor, user_id=user.id)
                or (takeover and not actor_owns_claim(assignment, actor))
            ):
                if takeover_claim_id and str(assignment.claim_id) != takeover_claim_id:
                    raise ReportClaimConflict("The report's claim changed. Reload the report and try again.")
                if not takeover:
                    raise ReportClaimConflict(
                        "This report already has an active claim. Use takeover=true to take ownership."
                    )
                if _held_by_another_person(assignment, user):
                    # takeover_claim_id shows the caller read who holds the claim, so an agent cannot take a
                    # teammate's work with a bare takeover=true.
                    if not takeover_claim_id:
                        holder = claim_display_name(locked_report, _claim_holder(assignment))
                        raise ReportClaimConflict(
                            f"{holder} is working on this report. Check with your user before you take it over, "
                            f"then send takeover=true with takeover_claim_id={assignment.claim_id}."
                        )
                    transaction.on_commit(
                        partial(notify_claim_taken_over, report=locked_report, previous=assignment, actor=actor)
                    )
                release_claim(assignment, actor, takeover=True)
                assignment = None
                took_over = True
            if assignment is None:
                assignment = create_claim(locked_report, actor)
                if on_new_claim is not None:
                    transaction.on_commit(partial(on_new_claim, takeover=took_over))
            elif actor.task_id:
                claim_artefact = SignalReportArtefact.objects.filter(
                    team_id=report.team_id, id=assignment.claim_id
                ).first()
                if claim_artefact is not None:
                    _associate_task_with_claim(locked_report, actor.task_id, claim_artefact)

        for pr_details in details:
            link_pull_request(
                report=locked_report,
                details=pr_details,
                actor=actor,
                claim_id=str(assignment.claim_id) if assignment else None,
            )
        if details:
            apply_report_completion(locked_report)
        if actor.task_id:
            # Function-local: the tasks module imports this one.
            from products.signals.backend.tasks import link_report_tracker_issues  # noqa: PLC0415

            for pr_details in details:
                # Dispatch after commit so a rolled-back attach never edits a pull request body.
                transaction.on_commit(
                    partial(
                        link_report_tracker_issues.delay,
                        team_id=report.team_id,
                        task_id=actor.task_id,
                        pr_url=pr_details.url,
                    )
                )

        after = assignment_snapshot(locked_report, assignment, include_pull_request=include_pull_request)
        if before == after:
            return assignment

        changes: list[Change] = []
        if before["assignee"] != after["assignee"]:
            changes.append(
                Change(
                    type="SignalReport",
                    action="changed",
                    field="assignee",
                    before=before["assignee"],
                    after=after["assignee"],
                )
            )
        if before["implementation_pr"] != after["implementation_pr"]:
            changes.append(
                Change(
                    type="SignalReport",
                    action="changed",
                    field="implementation_pr",
                    before=before["implementation_pr"],
                    after=after["implementation_pr"],
                )
            )
        log_activity(
            organization_id=None,
            team_id=locked_report.team_id,
            user=user,
            was_impersonated=was_impersonated,
            item_id=locked_report.id,
            scope="SignalReport",
            activity="assignment_changed",
            detail=Detail(name=locked_report.title, changes=changes),
        )
        return assignment


def update_assignments_for_pull_request(
    *,
    team_ids: list[int],
    repository: str,
    pr_number: int,
    pr_state: str,
    merged_at: datetime | None = None,
    merged_by: PullRequestMerger | None = None,
) -> int:
    from products.signals.backend.implementation_pr import (
        fetch_implementation_prs_for_reports,
        report_ids_for_implementation_pr,
    )
    from products.signals.backend.pull_requests import import_report_pull_requests

    updated = 0
    for team_id in sorted(set(team_ids)):
        report_ids = report_ids_for_implementation_pr(team_id=team_id, repository=repository, pr_number=pr_number)
        with transaction.atomic():
            reports = (
                SignalReport.objects.select_for_update(no_key=True)
                .filter(team_id=team_id, id__in=report_ids)
                .order_by("id")
            )
            for report in reports:
                import_report_pull_requests(report, notify_reviewers=True)
                for pr in fetch_implementation_prs_for_reports([str(report.id)], team_id=report.team_id).get(
                    str(report.id), []
                ):
                    parsed = GitHubIntegrationBase.parse_pull_request_url(pr.url)
                    if (
                        parsed
                        and parsed.repository.lower() == repository.lower()
                        and parsed.number == pr_number
                        and pr.task_id
                    ):
                        link_pull_request(
                            report=report,
                            details=PullRequestDetails(
                                url=pr.url,
                                repository=repository.lower(),
                                number=pr_number,
                                state=pr_state,
                                merged=pr_state == "merged",
                                merged_at=merged_at,
                                merged_by=merged_by,
                            ),
                            actor=ArtefactAttribution.from_task(pr.task_id),
                            claim_id=pr.claim_id,
                        )
            updated += update_pull_request_state(
                team_id=team_id,
                repository=repository,
                number=pr_number,
                state=pr_state,
                merged_at=merged_at,
                merged_by=merged_by,
            )
    return updated
