"""Create, link and unlink issues in external trackers (GitHub, GitLab, Linear, Jira) on support tickets."""

import re
from collections.abc import Iterable, Mapping
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import QuerySet

import structlog

from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import EgressBudgetExhausted
from posthog.exceptions_capture import capture_exception
from posthog.integrations import (
    IntegrationKind,
    IntegrationManager,
    IntegrationNotFound,
    IntegrationRecord,
    IntegrationReference,
)
from posthog.models.integration import (
    GitHubIntegration,
    GitLabIntegration,
    InvalidExternalIssueIdentifiers,
    JiraIntegration,
    LinearIntegration,
    clean_external_issue_identifiers,
    external_issue_url,
)
from posthog.models.user import User

from products.conversations.backend.models import Ticket, TicketExternalReference
from products.conversations.backend.models.constants import ExternalResourceType

logger = structlog.get_logger(__name__)

_ISSUE_TRACKER_INTEGRATIONS = IntegrationManager.kinds(
    IntegrationKind.GITHUB, IntegrationKind.GITLAB, IntegrationKind.LINEAR, IntegrationKind.JIRA
)

# The fields each provider's create_issue requires, then the free-text field it takes (blank allowed).
_CREATE_FIELDS: dict[str, tuple[tuple[str, ...], str]] = {
    IntegrationKind.GITHUB.value: (("repository", "title"), "body"),
    IntegrationKind.GITLAB.value: (("title",), "body"),
    IntegrationKind.LINEAR.value: (("team_id", "title"), "description"),
    IntegrationKind.JIRA.value: (("project_key", "title"), "description"),
}
_MAX_TITLE_LENGTH = 500
_MAX_LINKS_PER_TICKET = 50
# GitHub puts the repository into the API path, so only a bare repository name of the integration's
# account is allowed: a slash, "..", "?" or "#" would send the request to another endpoint.
_GITHUB_REPOSITORY_RE = re.compile(r"(?!\.+$)[A-Za-z0-9._-]{1,100}")
_RATE_LIMITED = "The tracker's rate limit for this integration is used up. Try again in a few minutes."


class ExternalIssueError(Exception):
    """A request the API answers with a 400 and this message."""


def ticket_app_url(ticket: Ticket) -> str:
    return f"{settings.SITE_URL}/project/{ticket.team_id}/support/tickets/{ticket.ticket_number}"


def list_ticket_external_references(ticket: Ticket) -> QuerySet[TicketExternalReference]:
    return TicketExternalReference.objects.for_team(ticket.team_id).filter(ticket=ticket).order_by("created_at")


def get_issue_tracker_integration(team_id: int, integration_id: int) -> IntegrationRecord:
    """The team's GitHub, GitLab, Linear or Jira integration with this ID. The caller checks the user's access to it."""
    try:
        return _ISSUE_TRACKER_INTEGRATIONS.get(team_id, integration_id)
    except IntegrationNotFound:
        raise ExternalIssueError("This integration is not connected to the project, or it cannot track issues.")


def issue_tracker_integrations_by_reference(
    team_id: int, references: Iterable[TicketExternalReference]
) -> dict[str, IntegrationRecord]:
    """The integration each link was made with, keyed by the link's stored integration reference.

    A link whose integration was disconnected has no entry. The caller checks the user's access to each one.
    """
    integration_ids: set[int] = set()
    for reference in references:
        try:
            parsed = IntegrationReference.parse(reference.integration_reference or "")
        except ValueError:
            continue
        if parsed.legacy_id is not None:
            integration_ids.add(parsed.legacy_id)
    if not integration_ids:
        return {}
    integrations = _ISSUE_TRACKER_INTEGRATIONS.get_many(team_id, integration_ids)
    return {integration.reference: integration for integration in integrations.values()}


def _github(integration: IntegrationRecord) -> GitHubIntegration:
    # A person waits on these calls and chooses their input, so they run on the lane the budget can shed.
    return GitHubIntegration(integration, source="conversations", priority=Priority.NORMAL)


def _clean_github_repository(repository: str | None) -> str:
    if not repository or not _GITHUB_REPOSITORY_RE.fullmatch(repository):
        raise ExternalIssueError("Choose a repository by its name, without an owner.")
    return repository


def _display_id(kind: str, identifiers: dict[str, Any]) -> str:
    if kind == IntegrationKind.GITHUB:
        return f"{identifiers['repository']}#{identifiers['number']}"
    if kind == IntegrationKind.GITLAB:
        return f"#{identifiers['issue_id']}"
    if kind == IntegrationKind.LINEAR:
        return str(identifiers["id"])
    return str(identifiers["key"])


def _clean_title(title: str | None) -> str:
    if title is None:
        return ""
    if len(title.strip()) > _MAX_TITLE_LENGTH:
        raise ExternalIssueError(f"The issue title must be text of at most {_MAX_TITLE_LENGTH} characters.")
    return title.strip()


def _save_reference(
    *,
    ticket: Ticket,
    integration: IntegrationRecord,
    identifiers: dict[str, Any],
    title: str,
    user: User | None,
) -> tuple[TicketExternalReference, bool]:
    url = external_issue_url(integration, identifiers)
    external_id = _display_id(integration.kind, identifiers)
    if (
        not url
        or len(url) > TicketExternalReference.URL_MAX_LENGTH
        or len(external_id) > TicketExternalReference.EXTERNAL_ID_MAX_LENGTH
    ):
        raise ExternalIssueError("Could not build a link to this issue.")
    existing = list_ticket_external_references(ticket).filter(url=url).first()
    if existing is not None:
        return existing, False
    if list_ticket_external_references(ticket).count() >= _MAX_LINKS_PER_TICKET:
        raise ExternalIssueError(f"A ticket can have at most {_MAX_LINKS_PER_TICKET} linked issues.")
    try:
        with transaction.atomic():
            reference = TicketExternalReference.objects.create(
                team_id=ticket.team_id,
                ticket=ticket,
                integration_reference=integration.reference,
                provider=integration.kind,
                external_context=identifiers,
                external_id=external_id,
                url=url,
                title=title,
                created_by=user,
            )
        return reference, True
    except IntegrityError:
        # The unique (ticket, url) constraint makes a concurrent double-click return the existing link.
        return list_ticket_external_references(ticket).get(url=url), False


def link_external_issue(
    *,
    ticket: Ticket,
    integration: IntegrationRecord,
    external_context: Mapping[str, str | int],
    title: str | None,
    user: User | None,
) -> tuple[TicketExternalReference, bool]:
    """Link an issue or a GitHub pull request that already exists. Returns the link and whether it is new."""
    try:
        identifiers = clean_external_issue_identifiers(integration.kind, external_context)
    except InvalidExternalIssueIdentifiers as e:
        raise ExternalIssueError(str(e))
    # The cleaner keeps only the identifiers, so the type of a GitHub link is carried over here.
    # external_issue_url reads it to link to the pull request instead of an issue.
    if (
        integration.kind == IntegrationKind.GITHUB
        and external_context.get("resource_type") == ExternalResourceType.PULL_REQUEST
    ):
        identifiers["resource_type"] = ExternalResourceType.PULL_REQUEST.value
    return _save_reference(
        ticket=ticket, integration=integration, identifiers=identifiers, title=_clean_title(title), user=user
    )


def _validated_create_config(kind: str, config: Mapping[str, str]) -> dict[str, str]:
    required, text_field = _CREATE_FIELDS[kind]
    missing = [field for field in required if not (config.get(field) or "").strip()]
    if missing:
        raise ExternalIssueError(f"Missing required fields for {kind}: {', '.join(missing)}.")
    cleaned = {field: config[field].strip() for field in required}
    cleaned["title"] = _clean_title(cleaned["title"])
    cleaned[text_field] = config.get(text_field) or ""
    if kind == IntegrationKind.GITHUB:
        cleaned["repository"] = _clean_github_repository(cleaned["repository"])
    return cleaned


def _with_ticket_link(text: str, ticket_url: str, *, markdown: bool) -> str:
    # The body is free text the agent can clear, so the link back to the ticket is added here.
    if ticket_url in text:
        return text
    link = f"**PostHog support ticket:** {ticket_url}" if markdown else f"PostHog support ticket: {ticket_url}"
    return f"{text.rstrip()}\n\n{link}" if text.strip() else link


def _create_in_tracker(integration: IntegrationRecord, config: dict[str, str], ticket_url: str) -> dict[str, Any]:
    if integration.kind == IntegrationKind.GITHUB:
        config["body"] = _with_ticket_link(config["body"], ticket_url, markdown=True)
        return _github(integration).create_issue(config)
    if integration.kind == IntegrationKind.GITLAB:
        config["body"] = _with_ticket_link(config["body"], ticket_url, markdown=True)
        return GitLabIntegration(integration).create_issue(config)
    if integration.kind == IntegrationKind.LINEAR:
        # Linear shows the ticket as an attachment on the issue instead.
        return LinearIntegration(integration).create_issue(ticket_url, config)
    config["description"] = _with_ticket_link(config["description"], ticket_url, markdown=False)
    return JiraIntegration(integration).create_issue(config)


def create_external_issue(
    *,
    ticket: Ticket,
    integration: IntegrationRecord,
    config: Mapping[str, str],
    user: User | None,
) -> TicketExternalReference:
    """Create a new issue in the tracker and link it to the ticket."""
    provider_config = _validated_create_config(integration.kind, config)
    title = provider_config["title"]
    try:
        created = _create_in_tracker(integration, provider_config, ticket_app_url(ticket))
    except EgressBudgetExhausted:
        raise ExternalIssueError(_RATE_LIMITED)
    except Exception as e:
        capture_exception(e, {"ticket_id": str(ticket.id), "integration_kind": integration.kind})
        raise ExternalIssueError(
            "The tracker did not create the issue. Check that the integration is still connected and has access."
        )

    try:
        identifiers = clean_external_issue_identifiers(integration.kind, created)
    except InvalidExternalIssueIdentifiers as e:
        capture_exception(e, {"ticket_id": str(ticket.id), "integration_kind": integration.kind})
        raise ExternalIssueError("The tracker created the issue, but it could not be linked. Link it from the tracker.")
    reference, _ = _save_reference(
        ticket=ticket, integration=integration, identifiers=identifiers, title=title, user=user
    )
    return reference


def unlink_external_issue(*, ticket: Ticket, reference_id: str) -> TicketExternalReference | None:
    """Remove the link from the ticket. The issue in the tracker stays as it is."""
    reference = list_ticket_external_references(ticket).filter(id=reference_id).first()
    if reference is not None:
        reference.delete()
    return reference


def search_external_issues(
    *, integration: IntegrationRecord, search: str, repository: str | None
) -> list[dict[str, Any]]:
    """Issues in the tracker that match the search, for the link-existing picker. GitHub also returns pull requests."""
    try:
        if integration.kind == IntegrationKind.GITHUB:
            return _github(integration).search_issues(
                _clean_github_repository(repository), search, include_pull_requests=True
            )
        if integration.kind == IntegrationKind.GITLAB:
            return GitLabIntegration(integration).search_issues(search)
        if integration.kind == IntegrationKind.LINEAR:
            return LinearIntegration(integration).search_issues(search)
        return JiraIntegration(integration).search_issues(search)
    except ExternalIssueError:
        raise
    except EgressBudgetExhausted:
        raise ExternalIssueError(_RATE_LIMITED)
    except Exception as e:
        logger.warning("conversations_external_issue_search_failed", kind=integration.kind, error=str(e))
        raise ExternalIssueError(
            "The tracker did not answer the search. Check that the integration is still connected."
        )
