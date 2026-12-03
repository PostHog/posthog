"""Create, link and unlink issues in external trackers (GitHub, GitLab, Linear, Jira) on support tickets."""

from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import QuerySet

import structlog

from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.integrations import IntegrationKind, IntegrationManager, IntegrationNotFound, IntegrationRecord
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


class ExternalIssueError(Exception):
    """A request the API answers with a 400 and this message."""


def ticket_app_url(ticket: Ticket) -> str:
    return f"{settings.SITE_URL}/project/{ticket.team_id}/support/tickets/{ticket.ticket_number}"


def list_ticket_external_references(ticket: Ticket) -> QuerySet[TicketExternalReference]:
    return TicketExternalReference.objects.for_team(ticket.team_id).filter(ticket=ticket).order_by("created_at")


def _get_integration(team_id: int, integration_id: int) -> IntegrationRecord:
    try:
        return _ISSUE_TRACKER_INTEGRATIONS.get(team_id, integration_id)
    except IntegrationNotFound:
        raise ExternalIssueError("This integration is not connected to the project, or it cannot track issues.")


def _display_id(kind: str, identifiers: dict[str, Any]) -> str:
    if kind == IntegrationKind.GITHUB:
        return f"{identifiers['repository']}#{identifiers['number']}"
    if kind == IntegrationKind.GITLAB:
        return f"#{identifiers['issue_id']}"
    if kind == IntegrationKind.LINEAR:
        return str(identifiers["id"])
    return str(identifiers["key"])


def _clean_title(title: Any) -> str:
    if title is None:
        return ""
    if not isinstance(title, str) or len(title.strip()) > _MAX_TITLE_LENGTH:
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
    if not url:
        raise ExternalIssueError("Could not build a link to this issue.")
    try:
        with transaction.atomic():
            reference = TicketExternalReference.objects.create(
                team_id=ticket.team_id,
                ticket=ticket,
                integration_id=integration.id,
                provider=integration.kind,
                external_context=identifiers,
                external_id=_display_id(integration.kind, identifiers),
                url=url,
                title=title,
                created_by=user,
            )
        return reference, True
    except IntegrityError:
        # The unique (ticket, url) constraint makes a retry or double-click return the existing link.
        existing = list_ticket_external_references(ticket).get(url=url)
        return existing, False


def link_external_issue(
    *,
    ticket: Ticket,
    integration_id: int,
    external_context: Any,
    title: Any,
    user: User | None,
) -> tuple[TicketExternalReference, bool]:
    """Link an issue that already exists in the tracker. Returns the link and whether it is new."""
    integration = _get_integration(ticket.team_id, integration_id)
    try:
        identifiers = clean_external_issue_identifiers(integration.kind, external_context)
    except InvalidExternalIssueIdentifiers as e:
        raise ExternalIssueError(str(e))
    return _save_reference(
        ticket=ticket, integration=integration, identifiers=identifiers, title=_clean_title(title), user=user
    )


def _validated_create_config(kind: str, config: dict[str, Any]) -> dict[str, str]:
    required, text_field = _CREATE_FIELDS[kind]
    missing = [field for field in required if not isinstance(config.get(field), str) or not config[field].strip()]
    if missing:
        raise ExternalIssueError(f"Missing required fields for {kind}: {', '.join(missing)}.")
    text = config.get(text_field) or ""
    if not isinstance(text, str):
        raise ExternalIssueError(f"The {text_field} must be text.")
    cleaned = {field: config[field].strip() for field in required}
    cleaned["title"] = _clean_title(cleaned["title"])
    cleaned[text_field] = text
    return cleaned


def _with_ticket_link(text: str, ticket_url: str, *, markdown: bool) -> str:
    # The body is free text the agent can clear, so the link back to the ticket is added here.
    if ticket_url in text:
        return text
    link = f"**PostHog support ticket:** {ticket_url}" if markdown else f"PostHog support ticket: {ticket_url}"
    return f"{text.rstrip()}\n\n{link}" if text.strip() else link


def create_external_issue(
    *,
    ticket: Ticket,
    integration_id: int,
    config: dict[str, Any],
    user: User | None,
) -> TicketExternalReference:
    """Create a new issue in the tracker and link it to the ticket."""
    integration = _get_integration(ticket.team_id, integration_id)
    provider_config = _validated_create_config(integration.kind, config)
    title = provider_config["title"]
    ticket_url = ticket_app_url(ticket)

    try:
        if integration.kind == IntegrationKind.GITHUB:
            provider_config["body"] = _with_ticket_link(provider_config["body"], ticket_url, markdown=True)
            created = GitHubIntegration(integration, source="conversations", priority=Priority.CRITICAL).create_issue(
                provider_config
            )
        elif integration.kind == IntegrationKind.GITLAB:
            provider_config["body"] = _with_ticket_link(provider_config["body"], ticket_url, markdown=True)
            created = GitLabIntegration(integration).create_issue(provider_config)
        elif integration.kind == IntegrationKind.LINEAR:
            # Linear shows the ticket as an attachment on the issue instead.
            created = LinearIntegration(integration).create_issue(ticket_url, provider_config)
        else:
            provider_config["description"] = _with_ticket_link(
                provider_config["description"], ticket_url, markdown=False
            )
            created = JiraIntegration(integration).create_issue(provider_config)
    except Exception as e:
        capture_exception(e, {"ticket_id": str(ticket.id), "integration_kind": integration.kind})
        raise ExternalIssueError(
            "The tracker did not create the issue. Check that the integration is still connected and has access."
        )

    identifiers = clean_external_issue_identifiers(integration.kind, created)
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
    *, team_id: int, integration_id: int, search: str, repository: str | None
) -> list[dict[str, Any]]:
    """Issues in the tracker that match the search, for the link-existing picker."""
    integration = _get_integration(team_id, integration_id)
    try:
        if integration.kind == IntegrationKind.GITHUB:
            if not repository:
                raise ExternalIssueError("Choose a repository to search its GitHub issues.")
            # A bare name only: an owner-qualified path could search another account's repository.
            if "/" in repository:
                raise ExternalIssueError("Pass the repository name without an owner.")
            return GitHubIntegration(integration, source="conversations", priority=Priority.CRITICAL).search_issues(
                repository, search
            )
        if integration.kind == IntegrationKind.GITLAB:
            return GitLabIntegration(integration).search_issues(search)
        if integration.kind == IntegrationKind.LINEAR:
            return LinearIntegration(integration).search_issues(search)
        return JiraIntegration(integration).search_issues(search)
    except ExternalIssueError:
        raise
    except Exception as e:
        logger.warning("conversations_external_issue_search_failed", kind=integration.kind, error=str(e))
        raise ExternalIssueError(
            "The tracker did not answer the search. Check that the integration is still connected."
        )
