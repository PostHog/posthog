"""The linked pull requests that the customer of a ticket may see, with their status."""

import time
from typing import TypedDict

from django.core.cache import cache

from posthog.egress.limiter.policies import Priority
from posthog.integrations import IntegrationKind
from posthog.models import Team

from products.conversations.backend.models import Ticket, TicketExternalReference
from products.conversations.backend.models.constants import ExternalResourceType
from products.conversations.backend.services.external_issue_status import external_issue_statuses
from products.conversations.backend.services.external_issues import (
    ExternalIssueError,
    issue_tracker_integrations_by_reference,
    list_ticket_external_references,
)
from products.conversations.backend.tasks.customer_pull_requests import refresh_customer_pull_request_statuses

# The project setting that shares every linked pull request, in Team.conversations_settings.
SHARE_ALL_SETTING = "share_linked_pull_request_status"

# A change to the fields of _TrackerAnswer must change this prefix.
_CACHE_PREFIX = "conversations:customer_pull_request:v1"
_ANSWER_FRESH_SECONDS = 300
_ANSWER_KEPT_SECONDS = 24 * 60 * 60
# The refresh does not release the lock. The lock is therefore also the shortest time between two tracker
# reads for a ticket, which bounds the reads for a link that the tracker never answers.
_REFRESH_LOCK_SECONDS = 60


class CustomerPullRequest(TypedDict):
    """One linked pull request as the widget API gives it to the customer."""

    title: str
    status: str | None
    status_category: str | None


class _TrackerAnswer(TypedDict):
    """What the tracker last said about one link. Whether the customer may see the link is not part of it."""

    is_pull_request: bool
    label: str
    category: str
    read_at: float


def is_pull_request(reference: TicketExternalReference) -> bool:
    return (
        reference.provider == IntegrationKind.GITHUB
        and reference.external_context.get("resource_type") == ExternalResourceType.PULL_REQUEST
    )


def shares_all_pull_requests(team: Team) -> bool:
    return bool((team.conversations_settings or {}).get(SHARE_ALL_SETTING))


def set_pull_request_sharing(reference: TicketExternalReference, *, shared: bool) -> None:
    """Share one linked pull request with the customer, or stop sharing it."""
    if not is_pull_request(reference):
        raise ExternalIssueError("Only a linked pull request can be shared with the customer.")
    if reference.shared_with_customer != shared:
        reference.shared_with_customer = shared
        reference.save(update_fields=["shared_with_customer"])


def _shared_references(ticket: Ticket, *, share_all: bool) -> list[TicketExternalReference]:
    return [
        reference
        for reference in list_ticket_external_references(ticket)
        if is_pull_request(reference) and (share_all or reference.shared_with_customer)
    ]


def _answer_key(reference: TicketExternalReference) -> str:
    return f"{_CACHE_PREFIX}:answer:{reference.id}"


def _refresh_lock_key(ticket: Ticket) -> str:
    return f"{_CACHE_PREFIX}:refresh:{ticket.id}"


def customer_pull_requests(ticket: Ticket, *, share_all: bool) -> list[CustomerPullRequest]:
    """The title and status of each pull request the customer may see, oldest link first.

    A pull request is listed when the project shares all of them, or when an agent shared that one.
    The links are read from the database on every call, so a link that was unshared or unlinked is
    gone from the next answer. The link to the pull request and its identifier are left out, because
    the repository can be private.

    This never calls the tracker, because the customer's view waits on it and polls. The status is the
    last one a background refresh read, and None until the tracker has answered. A link that the
    tracker says is an issue is left out, whatever type the link was given.
    """
    references = _shared_references(ticket, share_all=share_all)
    if not references:
        return []

    answers: dict[str, _TrackerAnswer] = cache.get_many([_answer_key(reference) for reference in references])
    now = time.time()
    needs_refresh = False
    pull_requests: list[CustomerPullRequest] = []
    for reference in references:
        answer = answers.get(_answer_key(reference))
        if answer is None or now - answer["read_at"] > _ANSWER_FRESH_SECONDS:
            needs_refresh = True
        if answer is not None and not answer["is_pull_request"]:
            continue
        pull_requests.append(
            {
                "title": reference.title or "Pull request",
                "status": answer["label"] if answer else None,
                "status_category": answer["category"] if answer else None,
            }
        )

    if needs_refresh and cache.add(_refresh_lock_key(ticket), True, timeout=_REFRESH_LOCK_SECONDS):
        refresh_customer_pull_request_statuses.delay(ticket.team_id, str(ticket.id))
    return pull_requests


def refresh_customer_pull_requests(ticket: Ticket) -> None:
    """Read from the tracker what the customer of the ticket may see, and keep it for `customer_pull_requests`."""
    references = _shared_references(ticket, share_all=shares_all_pull_requests(ticket.team))
    if not references:
        return
    # The reader is the customer, who has no user in this project, so there is no person whose access
    # to the integration could be checked here. That check runs when an agent shares a pull request.
    integrations = issue_tracker_integrations_by_reference(ticket.team_id, references)
    statuses = external_issue_statuses(references, integrations, priority=Priority.BATCH)
    read_at = time.time()
    answers: dict[str, _TrackerAnswer] = {}
    for reference in references:
        status = statuses.get(str(reference.id))
        if status is not None:
            answers[_answer_key(reference)] = {
                "is_pull_request": status.resource_type == ExternalResourceType.PULL_REQUEST,
                "label": status.label,
                "category": status.category.value,
                "read_at": read_at,
            }
    if answers:
        cache.set_many(answers, timeout=_ANSWER_KEPT_SECONDS)
