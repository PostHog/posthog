"""URLs for issues created in an external tracker through an Integration."""

import re
from typing import Any

from posthog.egress.limiter.policies import Priority
from posthog.integrations import IntegrationRecord

from . import model
from .github import GitHubIntegration
from .gitlab import GitLabIntegration
from .jira import JiraIntegration
from .linear import LinearIntegration

SUPPORTED_EXTERNAL_ISSUE_PROVIDERS = frozenset(
    {
        model.Integration.IntegrationKind.LINEAR,
        model.Integration.IntegrationKind.GITHUB,
        model.Integration.IntegrationKind.GITLAB,
        model.Integration.IntegrationKind.JIRA,
    }
)

# The keys external_issue_url reads per provider, with the identifier type each expects.
# Linking an issue that already exists stores only these, so a link never carries arbitrary client data.
EXTERNAL_ISSUE_IDENTIFIER_FIELDS: dict[str, dict[str, type]] = {
    model.Integration.IntegrationKind.GITHUB.value: {"repository": str, "number": int},
    model.Integration.IntegrationKind.GITLAB.value: {"issue_id": int},
    model.Integration.IntegrationKind.LINEAR.value: {"id": str},
    model.Integration.IntegrationKind.JIRA.value: {"key": str},
}


class InvalidExternalIssueIdentifiers(ValueError):
    pass


def is_supported_external_issue_provider(kind: str) -> bool:
    return kind in SUPPORTED_EXTERNAL_ISSUE_PROVIDERS


def external_issue_url(integration: IntegrationRecord, external_context: dict[str, Any] | None) -> str:
    """Link to an external issue from the identifier its integration client stored.

    Returns an empty string when the context does not carry the provider's identifier, so a
    half-written reference renders as "no link" rather than a URL that goes nowhere.
    """
    context = external_context or {}

    if integration.kind == model.Integration.IntegrationKind.LINEAR:
        issue_id = context.get("id")
        if not issue_id:
            return ""
        url_key = LinearIntegration(integration).url_key()
        return f"https://linear.app/{url_key}/issue/{issue_id}"

    if integration.kind == model.Integration.IntegrationKind.GITHUB:
        repository = context.get("repository")
        number = context.get("number")
        if not repository or not number:
            return ""
        repository_path = (
            str(repository)
            if "/" in str(repository)
            else f"{GitHubIntegration(integration, source='external_issues', priority=Priority.CRITICAL).organization()}/{repository}"
        )
        resource_path = "pull" if context.get("resource_type") == "pull_request" else "issues"
        return f"https://github.com/{repository_path}/{resource_path}/{number}"

    if integration.kind == model.Integration.IntegrationKind.GITLAB:
        issue_id = context.get("issue_id")
        if not issue_id:
            return ""
        gitlab = GitLabIntegration(integration)
        return f"{gitlab.hostname}/{gitlab.project_path}/issues/{issue_id}"

    if integration.kind == model.Integration.IntegrationKind.JIRA:
        issue_key = context.get("key")
        if not issue_key:
            return ""
        return f"{JiraIntegration(integration).site_url()}/browse/{issue_key}"

    return ""


def clean_external_issue_identifiers(kind: str, external_context: Any) -> dict[str, Any]:
    """The provider identifiers from a client-supplied context, checked so they are safe to put in a URL.

    Raises InvalidExternalIssueIdentifiers when the provider is not supported or an identifier is
    missing or malformed.
    """
    if not isinstance(external_context, dict):
        raise InvalidExternalIssueIdentifiers("External context must be an object.")

    required_fields = EXTERNAL_ISSUE_IDENTIFIER_FIELDS.get(kind)
    if required_fields is None:
        raise InvalidExternalIssueIdentifiers("Provider not supported")

    error = InvalidExternalIssueIdentifiers(
        f"Missing required external context fields for {kind}: {', '.join(required_fields)}."
    )

    cleaned: dict[str, Any] = {}
    for field, expected_type in required_fields.items():
        value = external_context.get(field)
        # external_issue_url interpolates these into URLs, so enforce the identifier
        # type each provider expects (digit strings are accepted for numeric identifiers),
        # and restrict strings to URL-path-safe characters so a crafted value (e.g. a
        # "repository" of "../../settings") cannot redirect the stored link.
        if isinstance(value, str):
            value = value.strip()
        if expected_type is int:
            # Explicit ASCII-digit check: str.isdigit() accepts values int() rejects (e.g. "²"),
            # and the length bound avoids Python's large-int conversion limit.
            if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
                value = int(value)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise error
        elif not isinstance(value, str) or not re.fullmatch(r"(?!\.+$)[A-Za-z0-9._-]+", value):
            # The lookahead rejects all-dot values ("." / ".."), which are URL path
            # segments with traversal semantics.
            raise error
        cleaned[field] = value
    return cleaned
