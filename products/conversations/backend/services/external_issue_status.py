"""Read the current status of the tracker issues linked to support tickets."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from time import monotonic

from django.core.cache import cache

import requests
import structlog
from pydantic import TypeAdapter, ValidationError

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import EgressBudgetExhausted
from posthog.integrations import IntegrationKind, IntegrationRecord
from posthog.models.integration import GitHubIntegration, GitLabIntegration, JiraIntegration, LinearIntegration
from posthog.models.integration.github import GitHubIssueState, GitHubPullRequestState
from posthog.models.integration.gitlab import GitLabClosingMergeRequest, GitLabIntegrationError, GitLabIssueState
from posthog.models.integration.jira import JiraIssueStatus
from posthog.models.integration.linear import LinearIssueState

from products.conversations.backend.models import TicketExternalReference
from products.conversations.backend.models.constants import ExternalIssueStatusCategory, ExternalPullRequestState

logger = structlog.get_logger(__name__)

_CACHE_PREFIX = "conversations:external_issue_status:v1"
# Every open of a ticket reads the statuses, and each read spends tracker quota that other PostHog
# features share. A short TTL lets a person who reopens a ticket see the same answer without a new call.
_CACHE_TTL_SECONDS = 60
_READ_BUDGET_SECONDS = 10.0
# Shorter than the read budget, so a tracker that does not answer leaves time for the others.
_REQUEST_TIMEOUT_SECONDS = 4.0
# GitLab needs one request per issue for its merge requests, so a ticket with many links reads only the newest.
_MAX_GITLAB_MERGE_REQUEST_LOOKUPS = 5

_GITHUB_CLOSED_LABELS = {"not_planned": "Closed as not planned", "duplicate": "Closed as duplicate"}
_GITHUB_REVIEW_LABELS = {
    "approved": "Approved",
    "changes_requested": "Changes requested",
    "review_required": "Review required",
}
_LINEAR_CATEGORIES = {
    "started": ExternalIssueStatusCategory.IN_PROGRESS,
    "completed": ExternalIssueStatusCategory.DONE,
    "canceled": ExternalIssueStatusCategory.CANCELED,
    "duplicate": ExternalIssueStatusCategory.CANCELED,
}
_JIRA_CATEGORIES = {
    "indeterminate": ExternalIssueStatusCategory.IN_PROGRESS,
    "done": ExternalIssueStatusCategory.DONE,
}


@frozen
class LinkedPullRequest:
    external_id: str
    title: str
    url: str
    state: ExternalPullRequestState


@frozen
class ExternalIssueStatus:
    category: ExternalIssueStatusCategory
    # The tracker's own name for the status, such as "In review".
    label: str
    pull_requests: tuple[LinkedPullRequest, ...] = ()


@frozen
class _CacheEntry:
    # None when the tracker answered and has no such issue. Without that record, every read of a
    # ticket would ask the tracker again for a link to an issue that is gone.
    status: ExternalIssueStatus | None


# Entries are JSON text. The Django cache pickles a typed object, and .agents/security.md keeps those
# out of the cache, because a read would then build whatever object the stored bytes name.
_CACHE_ENTRY = TypeAdapter(_CacheEntry)


class _ReadBudgetSpent(Exception):
    pass


def _request_timeout(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _ReadBudgetSpent
    return min(_REQUEST_TIMEOUT_SECONDS, remaining)


def _pull_request_state(*, merged: bool, closed: bool, draft: bool) -> ExternalPullRequestState:
    if merged:
        return ExternalPullRequestState.MERGED
    if closed:
        return ExternalPullRequestState.CLOSED
    return ExternalPullRequestState.DRAFT if draft else ExternalPullRequestState.OPEN


def github_issue_status(issue: GitHubIssueState) -> ExternalIssueStatus:
    pull_requests = tuple(
        LinkedPullRequest(
            external_id=f"{pull_request.repository}#{pull_request.number}",
            title=pull_request.title,
            url=pull_request.url,
            state=_pull_request_state(
                merged=pull_request.state == "merged",
                closed=pull_request.state == "closed",
                draft=pull_request.is_draft,
            ),
        )
        for pull_request in issue.pull_requests
    )
    if issue.state == "open":
        return ExternalIssueStatus(category=ExternalIssueStatusCategory.OPEN, label="Open", pull_requests=pull_requests)
    closed_label = _GITHUB_CLOSED_LABELS.get(issue.state_reason or "")
    return ExternalIssueStatus(
        category=ExternalIssueStatusCategory.CANCELED if closed_label else ExternalIssueStatusCategory.DONE,
        label=closed_label or "Closed",
        pull_requests=pull_requests,
    )


def github_pull_request_status(pull_request: GitHubPullRequestState) -> ExternalIssueStatus:
    if pull_request.state == "merged":
        return ExternalIssueStatus(category=ExternalIssueStatusCategory.DONE, label="Merged")
    if pull_request.state == "closed":
        return ExternalIssueStatus(category=ExternalIssueStatusCategory.CANCELED, label="Closed")
    if pull_request.is_draft:
        return ExternalIssueStatus(category=ExternalIssueStatusCategory.OPEN, label="Draft")
    return ExternalIssueStatus(
        category=ExternalIssueStatusCategory.IN_PROGRESS,
        label=_GITHUB_REVIEW_LABELS.get(pull_request.review_decision or "", "Open"),
    )


def gitlab_issue_status(
    issue: GitLabIssueState, merge_requests: Sequence[GitLabClosingMergeRequest]
) -> ExternalIssueStatus:
    return ExternalIssueStatus(
        category=ExternalIssueStatusCategory.OPEN if issue.state == "opened" else ExternalIssueStatusCategory.DONE,
        label="Open" if issue.state == "opened" else "Closed",
        pull_requests=tuple(
            LinkedPullRequest(
                external_id=f"!{merge_request.iid}",
                title=merge_request.title,
                url=merge_request.web_url,
                state=_pull_request_state(
                    merged=merge_request.state == "merged",
                    closed=merge_request.state == "closed",
                    draft=merge_request.draft,
                ),
            )
            for merge_request in merge_requests
        ),
    )


def linear_issue_status(state: LinearIssueState) -> ExternalIssueStatus:
    return ExternalIssueStatus(
        category=_LINEAR_CATEGORIES.get(state.type, ExternalIssueStatusCategory.OPEN), label=state.name
    )


def jira_issue_status(status: JiraIssueStatus) -> ExternalIssueStatus:
    return ExternalIssueStatus(
        category=_JIRA_CATEGORIES.get(status.category_key, ExternalIssueStatusCategory.OPEN), label=status.name
    )


_StatusReader = Callable[
    [IntegrationRecord, Sequence[TicketExternalReference], float],
    Iterator[tuple[TicketExternalReference, ExternalIssueStatus | None]],
]


def _read_github(
    integration: IntegrationRecord, references: Sequence[TicketExternalReference], deadline: float
) -> Iterator[tuple[TicketExternalReference, ExternalIssueStatus | None]]:
    issues: list[tuple[TicketExternalReference, tuple[str, int]]] = []
    for reference in references:
        repository, number = reference.external_context.get("repository"), reference.external_context.get("number")
        # The client reads repositories of the integration's own account, so it takes a bare name.
        if isinstance(repository, str) and "/" not in repository and isinstance(number, int):
            issues.append((reference, (repository, number)))
    # A person looks at the ticket while this runs, so the read is not background work.
    github = GitHubIntegration(integration, source="conversations", priority=Priority.NORMAL)
    states = github.issue_and_pull_request_states(
        [issue for _, issue in issues], timeout=_request_timeout(deadline), deadline=deadline
    )
    for reference, issue in issues:
        state = states.get(issue)
        if isinstance(state, GitHubPullRequestState):
            yield reference, github_pull_request_status(state)
        else:
            yield reference, github_issue_status(state) if state is not None else None


def _read_gitlab(
    integration: IntegrationRecord, references: Sequence[TicketExternalReference], deadline: float
) -> Iterator[tuple[TicketExternalReference, ExternalIssueStatus | None]]:
    issues = [
        (reference, reference.external_context["issue_id"])
        for reference in references
        if isinstance(reference.external_context.get("issue_id"), int)
    ]
    gitlab = GitLabIntegration(integration)
    states = gitlab.issue_states([issue_iid for _, issue_iid in issues], timeout=_request_timeout(deadline))
    lookups_left = _MAX_GITLAB_MERGE_REQUEST_LOOKUPS
    # Newest link first, so the lookups go to the issues most likely to still be in progress.
    for reference, issue_iid in reversed(issues):
        state = states.get(issue_iid)
        if state is None:
            yield reference, None
            continue
        merge_requests: list[GitLabClosingMergeRequest] = []
        if state.merge_requests_count and lookups_left:
            lookups_left -= 1
            try:
                merge_requests = gitlab.issue_closing_merge_requests(issue_iid, timeout=_request_timeout(deadline))
            except (GitLabIntegrationError, requests.RequestException, _ReadBudgetSpent) as e:
                # A token that reads issues can lack access to merge requests. The issue status is
                # still correct, so the read continues without them and stops asking.
                logger.warning(
                    "conversations_gitlab_merge_requests_failed",
                    error_type=type(e).__name__,
                    status_code=getattr(e, "status_code", None),
                )
                lookups_left = 0
        yield reference, gitlab_issue_status(state, merge_requests)


def _read_linear(
    integration: IntegrationRecord, references: Sequence[TicketExternalReference], deadline: float
) -> Iterator[tuple[TicketExternalReference, ExternalIssueStatus | None]]:
    issues = [
        (reference, reference.external_context["id"])
        for reference in references
        if isinstance(reference.external_context.get("id"), str)
    ]
    states = LinearIntegration(integration).issue_states(
        [identifier for _, identifier in issues], timeout=_request_timeout(deadline)
    )
    for reference, identifier in issues:
        state = states.get(identifier)
        yield reference, linear_issue_status(state) if state is not None else None


def _read_jira(
    integration: IntegrationRecord, references: Sequence[TicketExternalReference], deadline: float
) -> Iterator[tuple[TicketExternalReference, ExternalIssueStatus | None]]:
    issues = [
        (reference, reference.external_context["key"])
        for reference in references
        if isinstance(reference.external_context.get("key"), str)
    ]
    statuses = JiraIntegration(integration).issue_statuses(
        [issue_key for _, issue_key in issues], timeout=_request_timeout(deadline)
    )
    for reference, issue_key in issues:
        status = statuses.get(issue_key)
        yield reference, jira_issue_status(status) if status is not None else None


_READERS: dict[str, _StatusReader] = {
    IntegrationKind.GITHUB.value: _read_github,
    IntegrationKind.GITLAB.value: _read_gitlab,
    IntegrationKind.LINEAR.value: _read_linear,
    IntegrationKind.JIRA.value: _read_jira,
}


def _cache_key(reference_id: str) -> str:
    return f"{_CACHE_PREFIX}:{reference_id}"


def _cached_entry(value: object) -> _CacheEntry | None:
    if not isinstance(value, str):
        return None
    try:
        return _CACHE_ENTRY.validate_json(value)
    except ValidationError:
        return None


def _read_from_tracker(
    integration: IntegrationRecord, references: Sequence[TicketExternalReference], deadline: float
) -> dict[str, ExternalIssueStatus | None]:
    statuses: dict[str, ExternalIssueStatus | None] = {}
    try:
        # The statuses read before a failure are kept, because the reader yields them one by one.
        for reference, status in _READERS[integration.kind](integration, references, deadline):
            statuses[str(reference.id)] = status
    except (EgressBudgetExhausted, _ReadBudgetSpent):
        pass
    except Exception as e:
        # The message of a tracker error can quote the tracker's answer, which is customer data.
        logger.warning(
            "conversations_external_issue_status_failed",
            kind=integration.kind,
            error_type=type(e).__name__,
            status_code=getattr(e, "status_code", None),
        )
    return statuses


def external_issue_statuses(
    references: Sequence[TicketExternalReference], integrations: Mapping[str, IntegrationRecord]
) -> dict[str, ExternalIssueStatus]:
    """The current status of each linked issue, keyed by the ID of the link.

    `integrations` holds the integrations the caller may read, keyed by integration reference. A link has
    no entry when its integration is not among them, when the tracker has no such issue any more, or when
    the tracker did not answer. A tracker that fails never fails the read of the other trackers.

    The trackers are read in turn and share one time budget. A tracker whose turn comes after the budget
    is spent is not asked, and its links have no entry until the next read.
    """
    readable: list[tuple[TicketExternalReference, IntegrationRecord]] = []
    for reference in references:
        integration = integrations.get(reference.integration_reference or "")
        if integration is not None and integration.kind == reference.provider and integration.kind in _READERS:
            readable.append((reference, integration))

    cached = cache.get_many([_cache_key(str(reference.id)) for reference, _ in readable])
    statuses: dict[str, ExternalIssueStatus] = {}
    missing: dict[str, list[TicketExternalReference]] = {}
    for reference, integration in readable:
        entry = _cached_entry(cached.get(_cache_key(str(reference.id))))
        if entry is None:
            missing.setdefault(integration.reference, []).append(reference)
        elif entry.status is not None:
            statuses[str(reference.id)] = entry.status

    deadline = monotonic() + _READ_BUDGET_SECONDS
    for integration_reference, group in missing.items():
        fetched = _read_from_tracker(integrations[integration_reference], group, deadline)
        if fetched:
            cache.set_many(
                {
                    _cache_key(reference_id): _CACHE_ENTRY.dump_json(_CacheEntry(status=status)).decode()
                    for reference_id, status in fetched.items()
                },
                timeout=_CACHE_TTL_SECONDS,
            )
            statuses.update({reference_id: status for reference_id, status in fetched.items() if status is not None})
    return statuses
