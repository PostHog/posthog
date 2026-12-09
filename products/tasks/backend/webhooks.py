from enum import IntEnum
from typing import Literal
from uuid import UUID

from django.db import transaction
from django.db.models import Case, IntegerField, Q, QuerySet, Value, When

import structlog

from posthog.dataclasses import frozen
from posthog.event_usage import groups
from posthog.github.installations import SCOPE_DB_ALIAS, installation_id, installation_team_ids
from posthog.github.metrics import GitHubWebhookAnalyticsEvent, observe_github_webhook_pr_event_dropped
from posthog.github.pull_request_events import PullRequestAttribution, capture_pr_event, pr_state_for_action
from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user_integration import UserIntegration

from products.signals.backend.facade.github import (
    refresh_pull_request_review_decisions,
    update_pull_request_assignments,
)
from products.tasks.backend.constants import PR_LOOP_ENABLED_STATE_KEY
from products.tasks.backend.facade.api import (
    _post_slack_update_for_pr,
    post_pr_created_thread_update,
    signal_workflow_completion,
)
from products.tasks.backend.facade.cancellation import cancel_task_run
from products.tasks.backend.metrics import observe_github_webhook_task_lookup, observe_github_webhook_task_run_lookup
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.pr_urls import (
    canonical_github_pull_request_url,
    merge_pr_output,
    normalize_verified_pull_request_urls,
    read_pr_urls,
)
from products.tasks.backend.prompts import WIZARD_HEAD_BRANCH_PREFIX
from products.tasks.backend.task_done import record_pull_request_outcome
from products.tasks.backend.task_run_sync import sync_task_pr_urls_on_commit

logger = structlog.get_logger(__name__)

TASK_RUN_SELECT_RELATED = ("task", "task__created_by", "team")

_TERMINAL_RUN_STATUSES = (TaskRun.Status.COMPLETED, TaskRun.Status.FAILED, TaskRun.Status.CANCELLED)


def _run_repository_filter(repository: str) -> Q:
    normalized = repository.strip().lower()
    return Q(state__repositories__contains=[normalized]) | Q(
        state__repositories__isnull=True,
        task__repository__iexact=normalized,
    )


class _TaskRunMatchRank(IntEnum):
    VERIFIED_PR_URL = 0
    SELF_DRIVING_HEAD_BRANCH = 1
    SIGNED_HEAD_BRANCH = 2
    WIZARD_HEAD_BRANCH = 3
    REPORTED_PR_URL = 4


_TASK_RUN_LOOKUP_LEGS = {
    _TaskRunMatchRank.VERIFIED_PR_URL: "verified_pr_url",
    _TaskRunMatchRank.SELF_DRIVING_HEAD_BRANCH: "self_driving_branch",
    _TaskRunMatchRank.SIGNED_HEAD_BRANCH: "head_branches",
    _TaskRunMatchRank.WIZARD_HEAD_BRANCH: "wizard_branch",
    _TaskRunMatchRank.REPORTED_PR_URL: "pr_url_branch",
}

_BRANCH_MATCH_RANKS = (
    _TaskRunMatchRank.SELF_DRIVING_HEAD_BRANCH,
    _TaskRunMatchRank.SIGNED_HEAD_BRANCH,
    _TaskRunMatchRank.WIZARD_HEAD_BRANCH,
)


def _indexed_candidate_matches(
    pr_url: str | None,
    branch: str | None,
    repository: str | None,
    *,
    team_ids: list[int],
) -> dict[_TaskRunMatchRank, set[UUID]]:
    indexed_candidates = TaskRun.objects.filter(team_id__in=team_ids)
    candidate_queries = []

    def add_candidates(queryset: QuerySet[TaskRun], rank: _TaskRunMatchRank) -> None:
        candidate_queries.append(
            queryset.order_by()
            .annotate(match_rank=Value(rank.value, output_field=IntegerField()))
            .values_list("id", "match_rank")
        )

    if pr_url:
        verified_url = canonical_github_pull_request_url(pr_url)
        verified_filter = Q(state__verified_pr_urls__contains=[pr_url])
        if verified_url is not None:
            verified_filter |= Q(state__verified_pr_urls__contains=[verified_url])
        add_candidates(indexed_candidates.filter(verified_filter), _TaskRunMatchRank.VERIFIED_PR_URL)

    if branch and repository:
        add_candidates(
            indexed_candidates.filter(state__self_driving_head_branch=branch),
            _TaskRunMatchRank.SELF_DRIVING_HEAD_BRANCH,
        )
        add_candidates(
            indexed_candidates.filter(
                output__head_branches__contains=[{"repository": repository.lower(), "branch": branch}]
            ),
            _TaskRunMatchRank.SIGNED_HEAD_BRANCH,
        )
        if branch.startswith(WIZARD_HEAD_BRANCH_PREFIX):
            add_candidates(
                indexed_candidates.filter(state__wizard_head_branch=branch),
                _TaskRunMatchRank.WIZARD_HEAD_BRANCH,
            )
        if pr_url:
            reported_candidates = indexed_candidates.filter(
                branch=branch,
                state__wizard_head_branch__isnull=True,
                state__self_driving_head_branch__isnull=True,
            )
            add_candidates(
                reported_candidates.filter(output__pr_url=pr_url),
                _TaskRunMatchRank.REPORTED_PR_URL,
            )
            add_candidates(
                reported_candidates.filter(output__pr_urls__contains=[pr_url]),
                _TaskRunMatchRank.REPORTED_PR_URL,
            )

    if not candidate_queries:
        return {}

    # Separate UNION arms keep each indexable predicate isolated from task joins.
    matches: dict[_TaskRunMatchRank, set[UUID]] = {}
    combined_candidates = candidate_queries[0].union(*candidate_queries[1:], all=True).order_by()
    for candidate_id, match_rank in combined_candidates:
        matches.setdefault(_TaskRunMatchRank(match_rank), set()).add(candidate_id)
    return matches


def _eligible_task_run_candidates(rank: _TaskRunMatchRank, runs: list[TaskRun]) -> list[TaskRun]:
    if rank == _TaskRunMatchRank.SELF_DRIVING_HEAD_BRANCH:
        # A successful run becomes COMPLETED after opening its PR, so only failed and cancelled runs are stale.
        return [
            run
            for run in runs
            if not run.task.deleted and run.status not in (TaskRun.Status.FAILED, TaskRun.Status.CANCELLED)
        ]
    if rank == _TaskRunMatchRank.SIGNED_HEAD_BRANCH:
        return [run for run in runs if not isinstance(run.state, dict) or "wizard_head_branch" not in run.state]
    if rank == _TaskRunMatchRank.WIZARD_HEAD_BRANCH:
        # Reopened wizard branches must not fire events on dead runs. Bound PRs use the verified URL rank above.
        return [run for run in runs if not run.task.deleted and run.status not in _TERMINAL_RUN_STATUSES]
    return runs


def _reports_pull_request(run: TaskRun, pr_urls: set[str]) -> bool:
    return any(url in pr_urls or canonical_github_pull_request_url(url) in pr_urls for url in read_pr_urls(run.output))


def _select_task_run_candidate(
    runs: dict[UUID, TaskRun],
    matches: dict[_TaskRunMatchRank, set[UUID]],
    pr_url: str | None,
    *,
    task_id: UUID | None,
) -> tuple[TaskRun | None, str]:
    pr_urls = {url for url in (pr_url, canonical_github_pull_request_url(pr_url) if pr_url else None) if url}
    eligible_by_rank = {
        rank: _eligible_task_run_candidates(rank, [runs[run_id] for run_id in matches.get(rank, ()) if run_id in runs])
        for rank in _TaskRunMatchRank
    }
    # Checked before the task filter: when a run of another task reports the PR, a branch match of
    # the filtered task alone does not show that this task opened the PR.
    any_run_reports_pr = any(_reports_pull_request(run, pr_urls) for run in runs.values())
    owner_runs = [
        run
        for rank in (_TaskRunMatchRank.SELF_DRIVING_HEAD_BRANCH, _TaskRunMatchRank.WIZARD_HEAD_BRANCH)
        for run in eligible_by_rank[rank]
    ]
    # The server assigns self-driving and wizard branches, but any member can write the pushed
    # branches and the reported PR of a run, also in the owner's own task. So only another owner
    # run that reports the PR can outrank an owner run.
    any_owner_run_reports_pr = any(_reports_pull_request(run, pr_urls) for run in owner_runs)
    owner_task_ids = {run.task_id for run in owner_runs}
    # Any member can also write the pushed branches and the reported PR of their own run, and the
    # server records no push that proves them. So a claim from another task against a branch owner
    # that does not report the PR matches nothing, because the verified link that a match grants
    # also authorizes PR edits.
    contested_owner = (
        bool(owner_task_ids)
        and not eligible_by_rank[_TaskRunMatchRank.VERIFIED_PR_URL]
        and not any_owner_run_reports_pr
        and any(
            run.task_id not in owner_task_ids and _reports_pull_request(run, pr_urls)
            for run in eligible_by_rank[_TaskRunMatchRank.SIGNED_HEAD_BRANCH]
        )
    )
    if contested_owner:
        logger.info(
            "github_webhook_task_run_lookup_ambiguous",
            pr_url=pr_url,
            run_ids=[str(run_id) for run_id in runs],
        )
        return None, "ambiguous_head_branch"
    if task_id is not None:
        runs = {run_id: run for run_id, run in runs.items() if run.task_id == task_id}
    skipped_ambiguous_branch = False
    for rank in _TaskRunMatchRank:
        ranked_runs = [runs[run_id] for run_id in matches.get(rank, ()) if run_id in runs]
        eligible_runs = _eligible_task_run_candidates(rank, ranked_runs)
        if not eligible_runs:
            continue
        if rank == _TaskRunMatchRank.SIGNED_HEAD_BRANCH and owner_runs:
            # A pushed branch is member-writable, so it never outranks a server-assigned owner.
            continue
        outranked = False
        if rank in _BRANCH_MATCH_RANKS:
            reporting_runs = [run for run in eligible_runs if _reports_pull_request(run, pr_urls)]
            if reporting_runs:
                eligible_runs = reporting_runs
            else:
                outranked = (
                    any_run_reports_pr if rank == _TaskRunMatchRank.SIGNED_HEAD_BRANCH else any_owner_run_reports_pr
                )
        if rank in (_TaskRunMatchRank.SIGNED_HEAD_BRANCH, _TaskRunMatchRank.REPORTED_PR_URL) and (
            len({run.task_id for run in eligible_runs}) > 1
        ):
            # Any task can push a fix to another task's PR branch and report that PR, so neither
            # a push nor a report from one of several tasks shows which task opened the PR. The
            # weaker ranks below rest on claims that are just as member-writable, so they cannot
            # settle it either. A wrong match links the PR to that task's reports, and a missed
            # match does not.
            logger.info(
                "github_webhook_task_run_lookup_ambiguous",
                pr_url=pr_url,
                run_ids=[str(run.id) for run in eligible_runs],
            )
            return None, "ambiguous_head_branch"
        if outranked:
            # A branch match does not show which run opened the PR when a stronger claim reports it.
            logger.info(
                "github_webhook_task_run_lookup_ambiguous",
                pr_url=pr_url,
                run_ids=[str(run.id) for run in eligible_runs],
            )
            skipped_ambiguous_branch = True
            continue
        if rank == _TaskRunMatchRank.VERIFIED_PR_URL:
            task_run = max(
                eligible_runs,
                key=lambda run: (run.status not in _TERMINAL_RUN_STATUSES, run.created_at),
            )
        elif rank == _TaskRunMatchRank.WIZARD_HEAD_BRANCH:
            task_run = max(eligible_runs, key=lambda run: run.created_at)
        else:
            task_run = max(eligible_runs, key=lambda run: (run.created_at, run.id))
        return task_run, _TASK_RUN_LOOKUP_LEGS[rank]
    return None, "ambiguous_head_branch" if skipped_ambiguous_branch else "none"


def find_task_run(
    pr_url: str | None = None,
    branch: str | None = None,
    repository: str | None = None,
    *,
    team_ids: list[int],
) -> TaskRun | None:
    """Find the TaskRun a GitHub webhook belongs to, among the runs of ``team_ids``.

    An empty ``team_ids`` matches nothing, so a delivery whose installation no team links to is
    not attributed to any run. Without the ``team_id`` filter, the legs below scan the whole table.

    A checkout branch alone does not prove PR ownership: a discussion can inspect a shared
    branch without authoring a change. Legacy branch matches also require the exact reported PR URL.
    Among runs that pushed to the PR branch, the runs that report the PR win. When the remaining
    runs come from more than one task, nothing matches.
    """
    repository = repository.strip() if repository else None

    observe_github_webhook_task_run_lookup(scoped=bool(team_ids))
    if not team_ids:
        logger.info("github_webhook_task_run_lookup_unscoped", pr_url=pr_url, branch=branch, repository=repository)
        return None

    match = find_task_by_pull_request(pr_url, branch, repository, team_ids=team_ids)
    task_id = match.task_id if match is not None else None
    matches = _indexed_candidate_matches(pr_url, branch, repository, team_ids=team_ids)
    task_run, leg = _find_task_run_by_run_state(matches, pr_url, repository, team_ids=team_ids, task_id=task_id)
    if task_run is None and match is not None and match.by_verified_pr_url:
        task_run, leg = _live_or_newest_run(match.task_id, team_ids=team_ids), "task_columns"
    by_task_columns = task_run is not None and match is not None
    if task_run is None and match is not None:
        task_run, leg = _find_task_run_by_run_state(matches, pr_url, repository, team_ids=team_ids, task_id=None)
    observe_github_webhook_task_lookup(leg=leg, by_task_columns=by_task_columns)
    return task_run


@frozen
class TaskPullRequestMatch:
    task_id: UUID
    by_verified_pr_url: bool


def find_task_by_pull_request(
    pr_url: str | None, branch: str | None, repository: str | None, *, team_ids: list[int]
) -> TaskPullRequestMatch | None:
    tasks = Task.objects.filter(team_id__in=team_ids, deleted=False).exclude(
        origin_product=Task.OriginProduct.REVIEW_HOG
    )
    if pr_url:
        canonical_url = canonical_github_pull_request_url(pr_url)
        urls = list(dict.fromkeys([pr_url, *([canonical_url] if canonical_url else [])]))
        task_id = (
            tasks.filter(pr_urls__overlap=urls).order_by("-created_at", "-id").values_list("id", flat=True).first()
        )
        if task_id is not None:
            return TaskPullRequestMatch(task_id=task_id, by_verified_pr_url=True)
    if branch and repository:
        normalized = repository.lower()
        task_id = (
            tasks.filter(Q(repositories__contains=[normalized]) | Q(repository__iexact=normalized))
            .filter(head_branch=branch)
            .order_by("-created_at", "-id")
            .values_list("id", flat=True)
            .first()
        )
        if task_id is not None:
            return TaskPullRequestMatch(task_id=task_id, by_verified_pr_url=False)
    return None


def _live_first(runs: QuerySet[TaskRun]) -> QuerySet[TaskRun]:
    return runs.annotate(
        terminal_rank=Case(
            When(status__in=_TERMINAL_RUN_STATUSES, then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        )
    ).order_by("terminal_rank", "-created_at")


def _live_or_newest_run(task_id: UUID, *, team_ids: list[int]) -> TaskRun | None:
    runs = TaskRun.objects.filter(task_id=task_id, team_id__in=team_ids)
    return _live_first(runs).select_related(*TASK_RUN_SELECT_RELATED).first()


def _find_task_run_by_run_state(
    matches: dict[_TaskRunMatchRank, set[UUID]],
    pr_url: str | None,
    repository: str | None,
    *,
    team_ids: list[int],
    task_id: UUID | None,
) -> tuple[TaskRun | None, str]:
    if not matches:
        return None, "none"

    candidates = TaskRun.objects.filter(team_id__in=team_ids)
    # ReviewHog runs check out the PR head branch to review it, but they never author a PR, so no
    # leg below may return one. The exclusion belongs here rather than on each leg: a stale
    # ``verified_pr_urls`` claim, left on a ReviewHog run by an earlier wrong branch match, would
    # otherwise keep every later event for that PR on the reviewing run. Dropping the claim falls
    # through to the legs below, which resolve the run that authored the PR.
    candidates = candidates.exclude(task__origin_product=Task.OriginProduct.REVIEW_HOG)

    if repository:
        candidates = candidates.filter(_run_repository_filter(repository))
    candidate_ids = {candidate_id for candidate_ids in matches.values() for candidate_id in candidate_ids}
    runs = {run.id: run for run in candidates.filter(id__in=candidate_ids).select_related(*TASK_RUN_SELECT_RELATED)}
    return _select_task_run_candidate(runs, matches, pr_url, task_id=task_id)


def _capture_task_pr_event(payload: dict, task_run: TaskRun | None, event: GitHubWebhookAnalyticsEvent) -> None:
    try:
        attribution = None
        if task_run is not None:
            attribution = PullRequestAttribution(
                source="task",
                team_id=task_run.team_id,
                distinct_id=(
                    str(task_run.task.created_by.distinct_id)
                    if task_run.task.created_by_id and task_run.task.created_by
                    else str(task_run.team.uuid)
                ),
                groups=groups(team=task_run.team),
                properties=task_run.analytics_properties(),
                include_content=True,
                send_feature_flags=True,
            )
    except Exception as error:
        observe_github_webhook_pr_event_dropped(analytics_event=event, reason="capture_exception")
        logger.warning("github_pr_webhook_capture_failed", analytics_event=event, error=str(error))
        return
    capture_pr_event(payload, attribution, event)


def handle_pull_request_event(payload: dict) -> None:
    """Process a verified pull_request webhook event.

    Registered as the ``tasks_pr_backstop`` ingress consumer.
    """
    action = payload.get("action")
    pull_request = payload.get("pull_request", {})
    pr_url = pull_request.get("html_url")
    merged = pull_request.get("merged", False)

    if not pr_url:
        logger.warning("github_pr_webhook_no_pr_url", action=action)
        return

    refresh_review_decision = action in {
        "opened",
        "reopened",
        "ready_for_review",
        "converted_to_draft",
        "synchronize",
        "review_requested",
        "review_request_removed",
    }

    pr_state = pr_state_for_action(action, pull_request)
    analytics_event: GitHubWebhookAnalyticsEvent | None = None
    if action == "opened":
        event_action = "created"
        analytics_event = "pr_created"
    elif action == "closed":
        if merged:
            event_action = "merged"
            analytics_event = "pr_merged"
        else:
            event_action = "closed"
            analytics_event = "pr_closed"
    elif pr_state is not None:
        # A state-only transition (reopened, ready_for_review, converted_to_draft):
        # worth recording on the matched run so the pr: list filters stay honest,
        # not worth an analytics event.
        event_action = action or ""
    else:
        if refresh_review_decision:
            refresh_pull_request_review_decisions(payload)
        logger.debug("github_pr_webhook_ignored_action", action=action, pr_url=pr_url)
        return

    branch = pull_request.get("head", {}).get("ref")
    repository_full_name = (payload.get("repository") or {}).get("full_name")
    scoped_team_ids = _task_run_scope_team_ids(payload)
    task_run = find_task_run(pr_url=pr_url, branch=branch, repository=repository_full_name, team_ids=scoped_team_ids)
    claimed_pr_urls = (
        read_pr_urls(task_run.output if isinstance(task_run.output, dict) else {}) if task_run is not None else []
    )

    logger.info(
        "github_pr_webhook_processed",
        action=action,
        event_action=event_action,
        pr_url=pr_url,
        pr_source="task" if task_run else "external",
        task_id=str(task_run.task_id) if task_run else None,
        run_id=str(task_run.id) if task_run else None,
    )

    # Backstop the agent-side PR detector: when we matched the run (by branch+repo)
    # but its output carries no PR URL yet, persist it so the inbox-notification
    # gate, CI follow-up loop, and later webhook lookups can resolve the PR.
    # Only trust the match when the PR originates from a branch in the installed
    # repo itself — never a fork. For fork PRs, head.ref is attacker-controlled
    # while repository.full_name stays the base repo, so a branch+repo match could
    # otherwise bind an unrelated PR to the run.
    head_repo_full_name = ((pull_request.get("head") or {}).get("repo") or {}).get("full_name")
    is_internal_branch = (
        head_repo_full_name is not None
        and repository_full_name is not None
        and head_repo_full_name.strip().lower() == repository_full_name.strip().lower()
    )
    if task_run is not None and is_internal_branch:
        _record_run_pr_url(task_run, pr_url)
        if action == "opened":
            transaction.on_commit(lambda: _post_slack_update_for_pr(task_run, pr_url=pr_url, report_threads_only=True))

    # After the backstop on purpose: a just-backfilled pr_url means the run now
    # claims this PR. Gated on the run's *primary* PR — output.pr_state describes
    # the PR the task APIs surface as output.pr_url, so a same-branch webhook for
    # a secondary or unrelated PR must not restate it.
    if (
        task_run is not None
        and pr_state is not None
        and isinstance(task_run.output, dict)
        and task_run.output.get("pr_url") == pr_url
    ):
        _record_run_pr_state(task_run, pr_state)

    update_pull_request_assignments(payload, pr_state)
    if refresh_review_decision:
        refresh_pull_request_review_decisions(payload)

    if analytics_event is not None:
        _capture_task_pr_event(payload, task_run, analytics_event)

    if action == "closed" and merged:
        # Only trust the merge for the run that actually claims this PR URL. The pr_url backstop
        # above already covers branch-matched internal PRs, so requiring equality here keeps a
        # same-branch webhook for a different PR from marking this run's PR as merged.
        if task_run and isinstance(task_run.output, dict) and task_run.output.get("pr_url") == pr_url:
            _record_run_pr_merged(task_run)

    if action == "closed" and not merged:
        # Same trust rule as the merge branch: only the run that claims this PR URL.
        if task_run and pr_url in claimed_pr_urls:
            _cancel_wizard_run_on_close(task_run)

    if action == "closed" and task_run and pr_url in claimed_pr_urls:
        from products.tasks.backend.push_dispatcher import (
            notify_task_pull_request_outcome,  # noqa: PLC0415 — keep push imports off the webhook import path
        )

        transaction.on_commit(
            lambda: notify_task_pull_request_outcome(
                task_id=str(task_run.task_id),
                run_id=str(task_run.id),
                team_id=task_run.team_id,
                pr_url=pr_url,
                merged=merged,
            ),
            robust=True,
        )
        _notify_slack_thread_on_close(task_run, pr_url, merged=merged)

    if task_run is not None and action in ("closed", "reopened"):
        task_id = task_run.task_id
        outcome: Literal["merged", "closed", "open"] = (
            ("merged" if merged else "closed") if action == "closed" else "open"
        )
        transaction.on_commit(
            lambda: record_pull_request_outcome(task_id, pr_url, state=outcome),
            robust=True,
        )


def handle_pull_request_review_event(payload: dict) -> None:
    """Process a verified pull_request_review webhook event.

    Registered as the ``tasks_pr_review`` ingress consumer. Captures a
    ``pr_reviewed`` analytics event for human review submissions (approved,
    changes_requested, commented), attributed to the reviewer when their GitHub
    login resolves to an org member.
    """
    action = payload.get("action")
    if action not in {"submitted", "dismissed"}:
        return

    review = payload.get("review") or {}
    reviewer = review.get("user") or {}
    pull_request = payload.get("pull_request") or {}
    pr_url = pull_request.get("html_url")
    if not pr_url:
        logger.warning("github_pr_review_webhook_no_pr_url")
        return

    refresh_pull_request_review_decisions(payload)

    if action != "submitted":
        return

    # StampHog, ReviewHog, and CI apps review every self-driving PR, so without this
    # filter the event stream is mostly bots and the human review signal drowns.
    if (reviewer.get("type") or "").lower() == "bot":
        logger.debug("github_pr_review_webhook_bot_review_skipped", pr_url=pr_url)
        return

    branch = (pull_request.get("head") or {}).get("ref")
    repository_full_name = (payload.get("repository") or {}).get("full_name")
    task_run = find_task_run(
        pr_url=pr_url, branch=branch, repository=repository_full_name, team_ids=_task_run_scope_team_ids(payload)
    )

    _capture_task_pr_event(payload, task_run, "pr_reviewed")

    logger.info(
        "github_pr_review_webhook_processed",
        pr_url=pr_url,
        review_state=review.get("state"),
        pr_source="task" if task_run else "external",
        run_id=str(task_run.id) if task_run else None,
    )


def _record_run_pr_url(task_run: TaskRun, pr_url: str) -> None:
    """Persist ``output.pr_url`` for a webhook-matched run when it isn't set yet.

    The agent server normally records the PR URL when it observes the agent open
    the PR. When that detection misses, a branch+repo webhook match is the
    backstop — without this the run is recognized for analytics but its
    ``output.pr_url`` stays empty, so inbox notifications, the CI follow-up loop,
    and later webhook lookups never resolve the PR.
    """
    recorded = _append_run_pr_url(task_run, pr_url)
    if not recorded and pr_url not in read_pr_urls(task_run.output):
        return
    post_pr_created_thread_update(task_run, pr_url)
    if not recorded:
        return
    from products.tasks.backend.facade.api import (  # noqa: PLC0415 — keep the heavy facade module off the webhook import path
        _refresh_self_driving_quota_for_pr,
    )

    _refresh_self_driving_quota_for_pr(task_run, None)
    # Publish-only (no append_log): the S3 run log has a live writer — the agent is streaming
    # log batches at exactly this moment — and append_log's read-modify-write would race it.
    # Tolerant: a stream hiccup must not fail the webhook; clients recover on refetch.
    try:
        events = [task_run.build_progress_event("pr", "completed", "Opened pull request", "setup", detail=pr_url)]
        if (task_run.state or {}).get(PR_LOOP_ENABLED_STATE_KEY):
            events.append(task_run.build_progress_event("ci", "in_progress", "Keeping CI green", "setup"))
        for event in events:
            task_run.publish_stream_event(event)
        task_run.publish_stream_state_event()
    except Exception:
        logger.warning("github_pr_webhook_pr_events_failed", run_id=str(task_run.id), exc_info=True)


def _append_run_pr_url(task_run: TaskRun, pr_url: str) -> bool:
    try:
        with transaction.atomic():
            locked = TaskRun.objects.select_for_update().get(id=task_run.id)
            state = locked.state if isinstance(locked.state, dict) else {}
            existing_verified = state.get("verified_pr_urls")
            verified_pr_urls = normalize_verified_pull_request_urls(
                [*(existing_verified if isinstance(existing_verified, list) else []), pr_url]
            )
            locked.state = {**state, "verified_pr_urls": verified_pr_urls}
            if verified_pr_urls != existing_verified:
                sync_task_pr_urls_on_commit(locked.task_id)
            if pr_url in read_pr_urls(locked.output):
                if verified_pr_urls != existing_verified:
                    # Restart report linking when its earlier attempt ran before verification.
                    locked.save(update_fields=["state", "output", "updated_at"])
                task_run.state = locked.state
                task_run.output = locked.output
                return False
            locked.output = merge_pr_output(locked.output, {"pr_urls": [pr_url]})
            locked.save(update_fields=["state", "output", "updated_at"])
        task_run.state = locked.state
        task_run.output = locked.output
        return True
    except Exception:
        logger.warning("github_pr_webhook_record_pr_url_failed", run_id=str(task_run.id), exc_info=True)
        return False


def _record_run_pr_state(task_run: TaskRun, pr_state: str) -> None:
    """Persist ``output.pr_state`` on a state-changing PR webhook.

    Overwrites (a PR moves open → draft → merged), unlike the write-once
    ``_record_run_output_field``. Tolerant: a failure here must not fail the
    webhook (GitHub retries 5xx, and the event is already handled).
    """
    try:
        task_run.output = TaskRun.update_output_atomic(task_run.id, updates={"pr_state": pr_state})
    except Exception:
        logger.warning("github_pr_webhook_record_pr_state_failed", run_id=str(task_run.id), exc_info=True)


def _record_run_pr_merged(task_run: TaskRun) -> None:
    """Persist ``output.pr_merged`` when the run's PR is merged.

    Surfaces that gate on merge state (e.g. the pre-ingestion sample-data placeholder pointing at
    the wizard's setup PR) read it off the run's ``output``, which is the only PR state the task
    APIs expose.
    """
    if not _record_run_output_field(task_run, "pr_merged", True, "github_pr_webhook_record_pr_merged_failed"):
        # A snapshot can record the merge before the webhook performs wizard lifecycle actions.
        pr_url = (task_run.output or {}).get("pr_url")
        if pr_url and (task_run.state or {}).get("reconciled_pr_merge_url") == pr_url:
            with transaction.atomic():
                locked = TaskRun.objects.select_for_update().get(id=task_run.id, team_id=task_run.team_id)
                if (locked.state or {}).get("reconciled_pr_merge_url") != pr_url:
                    return
                locked.state = {key: value for key, value in locked.state.items() if key != "reconciled_pr_merge_url"}
                locked.save(update_fields=["state", "updated_at"])
                _complete_wizard_run_on_merge(locked)
        return
    # Publish-only (no append_log), same rationale and failure tolerance as _record_run_pr_url.
    try:
        pr_url = task_run.output.get("pr_url") if isinstance(task_run.output, dict) else None
        task_run.publish_stream_event(
            task_run.build_progress_event("pr", "completed", "Pull request merged", "setup", detail=pr_url)
        )
        task_run.publish_stream_state_event()
    except Exception:
        logger.warning("github_pr_webhook_pr_merged_events_failed", run_id=str(task_run.id), exc_info=True)
    _complete_wizard_run_on_merge(task_run)


def _complete_wizard_run_on_merge(task_run: TaskRun) -> None:
    """Wind down a wizard cloud run's Temporal workflow once its PR merges.

    A wizard run's only deliverable is its setup PR; once that merges, nothing is left for the
    sandbox to do, yet without this signal the workflow idles until the sandbox TTL expires and
    the onboarding UI reports the run as running for hours. Best-effort: the webhook must stay
    2xx even if Temporal is unreachable or the workflow already finished.
    """
    state = task_run.state if isinstance(task_run.state, dict) else {}
    if "wizard_config" not in state:
        return
    if task_run.environment != TaskRun.Environment.CLOUD:
        return
    if task_run.status in _TERMINAL_RUN_STATUSES:
        return

    def _signal() -> None:
        try:
            signal_workflow_completion(task_run.id, TaskRun.Status.COMPLETED, None)
        except Exception:
            logger.warning("github_pr_webhook_wizard_completion_signal_failed", run_id=str(task_run.id), exc_info=True)

    # The pr_merged write has committed by the time the caller's atomic block exits; on_commit
    # keeps the signal after that commit even if this path ever runs inside an outer transaction.
    transaction.on_commit(_signal)


def _cancel_wizard_run_on_close(task_run: TaskRun) -> None:
    """Cancel a wizard cloud run when its setup PR is closed without merging.

    Closing the setup PR is the user's clearest "I don't want this" signal, yet without this
    hook the workflow keeps the sandbox running until its TTL expires and the onboarding UI
    reports the run as in flight for hours. Scoped to wizard runs: closing a regular task
    run's PR is a normal review action owned by the CI follow-up loop. Best-effort: the
    webhook must stay 2xx even if Temporal is unreachable or the run just finished.
    """
    state = task_run.state if isinstance(task_run.state, dict) else {}
    if "wizard_config" not in state:
        return
    if task_run.environment != TaskRun.Environment.CLOUD:
        return
    if task_run.status in _TERMINAL_RUN_STATUSES:
        return

    def _cancel() -> None:
        try:
            cancel_task_run(
                task_run.id,
                task_run.task_id,
                task_run.team_id,
                reason="Setup pull request was closed",
                source="pr_closed",
            )
        except Exception:
            logger.warning("github_pr_webhook_wizard_cancel_failed", run_id=str(task_run.id), exc_info=True)

    # cancel_task_run does a synchronous Temporal round-trip; on_commit keeps it out of any
    # open transaction and after the webhook's own writes have committed.
    transaction.on_commit(_cancel)


def _notify_slack_thread_on_close(task_run: TaskRun, pr_url: str, *, merged: bool) -> None:
    """Queue the merged or closed card for the Slack thread that announced ``pr_url``.

    The cheap check here keeps the queue free of closes that no thread announced. The task
    repeats it under a row lock. Best-effort: the webhook must stay 2xx if the broker is down.
    """
    if task_run.task.slack_notified_pr_url != pr_url:
        return

    def _enqueue() -> None:
        try:
            from products.tasks.backend.tasks.tasks import (  # noqa: PLC0415 — keeps the Celery task module off the webhook import path
                notify_slack_thread_pr_closed,
            )

            notify_slack_thread_pr_closed.delay(str(task_run.id), pr_url, merged=merged)
        except Exception:
            logger.warning("github_pr_webhook_slack_pr_closed_enqueue_failed", run_id=str(task_run.id), exc_info=True)

    transaction.on_commit(_enqueue)


def _record_run_output_field(task_run: TaskRun, key: str, value: str | bool, failure_log_event: str) -> bool:
    """Idempotently merge ``{key: value}`` into a run's ``output`` JSON under a row lock.

    Returns True only when this call performed the write, so callers can fire follow-on
    side effects exactly once. Tolerant: a failure here must not fail the webhook (GitHub
    retries 5xx, and the event is already handled).
    """
    if isinstance(task_run.output, dict) and task_run.output.get(key):
        return False
    try:
        with transaction.atomic():
            locked = TaskRun.objects.select_for_update().get(id=task_run.id)
            output = locked.output if isinstance(locked.output, dict) else {}
            if output.get(key):
                return False
            locked.output = {**output, key: value}
            locked.save(update_fields=["output", "updated_at"])
        # Keep the in-memory instance consistent for the rest of this request.
        task_run.output = locked.output
        return True
    except Exception:
        logger.warning(failure_log_event, run_id=str(task_run.id), exc_info=True)
        return False


def _task_run_scope_team_ids(payload: dict) -> list[int]:
    """Teams to scope the TaskRun lookup to. Empty means no run can match the delivery.

    An installation reaches a team two ways. Team-level ``Integration`` rows are the obvious
    one. The other is a personal install: a task picks a ``UserIntegration`` through
    ``Task.github_user_integration``, which is deliberately unindexed, so the run cannot be
    reached from the integration side at all. Those tasks live in a team of the installing
    user's organization, so widening the scope to those teams keeps the run findable while
    every leg still runs as ``team_id IN (...)`` on the FK index.

    Accepted edge: a user who has since left the organization no longer widens the scope, so
    a delivery for a run they created that way stops matching. Anything with no installation
    id, or an installation nothing is linked to, matches no run.
    """
    external_id = installation_id(payload)
    if external_id is None:
        return []

    team_ids = set(installation_team_ids(payload))

    # Left lazy on purpose: Django inlines these as subqueries, so the whole widening is one
    # indexed round-trip rather than three.
    user_ids = (
        UserIntegration.objects.using(SCOPE_DB_ALIAS)
        .filter(kind="github", integration_id=external_id)
        .values_list("user_id", flat=True)
    )
    org_ids = (
        OrganizationMembership.objects.using(SCOPE_DB_ALIAS)
        .filter(user_id__in=user_ids)
        .values_list("organization_id", flat=True)
    )
    team_ids.update(Team.objects.using(SCOPE_DB_ALIAS).filter(organization_id__in=org_ids).values_list("id", flat=True))

    return sorted(team_ids)
