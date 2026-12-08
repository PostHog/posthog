"""The linked pull requests that the customer of a ticket may see, with their status."""

from typing import TypedDict

from django.core.cache import cache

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

# The project setting that shares every linked pull request, in Team.conversations_settings.
SHARE_ALL_SETTING = "share_linked_pull_request_status"

# A change to the shape of the cached list must change this prefix.
_CACHE_PREFIX = "conversations:customer_pull_requests:v1"
# The customer's ticket view polls every few seconds, and each uncached read can call the tracker.
# A longer TTL than the agent's view keeps that polling off the tracker quota.
_CACHE_TTL_SECONDS = 300


class CustomerPullRequest(TypedDict):
    """One linked pull request as the widget API gives it to the customer."""

    title: str
    status: str | None
    status_category: str | None


def is_pull_request(reference: TicketExternalReference) -> bool:
    return (
        reference.provider == IntegrationKind.GITHUB
        and reference.external_context.get("resource_type") == ExternalResourceType.PULL_REQUEST
    )


def shares_all_pull_requests(team: Team) -> bool:
    return bool((team.conversations_settings or {}).get(SHARE_ALL_SETTING))


def _cache_key(ticket_id: str, share_all: bool) -> str:
    return f"{_CACHE_PREFIX}:{ticket_id}:{int(share_all)}"


def clear_customer_pull_requests(ticket: Ticket) -> None:
    """Drop the cached list after a link of the ticket is added, removed, or shared differently."""
    cache.delete_many([_cache_key(str(ticket.id), share_all) for share_all in (True, False)])


def set_pull_request_sharing(*, ticket: Ticket, reference_id: str, shared: bool) -> TicketExternalReference | None:
    """Share one linked pull request with the customer, or stop sharing it. None when the ticket has no such link."""
    reference = list_ticket_external_references(ticket).filter(id=reference_id).first()
    if reference is None:
        return None
    if not is_pull_request(reference):
        raise ExternalIssueError("Only a linked pull request can be shared with the customer.")
    if reference.shared_with_customer != shared:
        reference.shared_with_customer = shared
        reference.save(update_fields=["shared_with_customer"])
        clear_customer_pull_requests(ticket)
    return reference


def customer_pull_requests(ticket: Ticket, *, share_all: bool) -> list[CustomerPullRequest]:
    """The title and status of each pull request the customer may see, oldest link first.

    A pull request is listed when the project shares all of them, or when an agent shared that one.
    The link to the pull request and its identifier are left out, because the repository can be private.
    The status is None when the tracker did not answer.
    """
    key = _cache_key(str(ticket.id), share_all)
    cached = cache.get(key)
    if cached is not None:
        return cached

    references = [
        reference
        for reference in list_ticket_external_references(ticket)
        if is_pull_request(reference) and (share_all or reference.shared_with_customer)
    ]
    pull_requests: list[CustomerPullRequest] = []
    if references:
        # No person's access to the integration is checked here. Sharing is a decision of the support
        # team, and the customer has no user in this project.
        integrations = issue_tracker_integrations_by_reference(ticket.team_id, references)
        statuses = external_issue_statuses(references, integrations)
        for reference in references:
            status = statuses.get(str(reference.id))
            pull_requests.append(
                {
                    "title": reference.title or "Pull request",
                    "status": status.label if status else None,
                    "status_category": status.category.value if status else None,
                }
            )
    cache.set(key, pull_requests, timeout=_CACHE_TTL_SECONDS)
    return pull_requests
