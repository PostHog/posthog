from collections.abc import Mapping
from typing import Any
from uuid import UUID

from django.conf import settings

import posthoganalytics
from pydantic import JsonValue

from posthog.egress.limiter.policies import Priority
from posthog.event_usage import groups
from posthog.integrations import IntegrationKind, IntegrationManager, IntegrationNotFound, IntegrationRecord
from posthog.models.github_integration_base import _is_safe_github_repo_path
from posthog.models.integration import GitHubIntegration, GitLabIntegration, JiraIntegration, LinearIntegration
from posthog.models.team import Team

from products.session_replay.backend.facade.contracts import (
    ExternalReference,
    ExternalReferenceIntegration,
    ExternalReferenceRejectedError,
)
from products.session_replay.backend.models.session_recording import SessionRecording
from products.session_replay.backend.models.session_recording_external_reference import (
    SessionRecordingExternalReference,
)

_EXTERNAL_ISSUE_INTEGRATIONS = IntegrationManager.kinds(
    IntegrationKind.LINEAR, IntegrationKind.GITHUB, IntegrationKind.GITLAB, IntegrationKind.JIRA, auth_types="any"
)
_EGRESS_SOURCE = "replay_external_references"


def _external_url(integration: IntegrationRecord, external_context: Mapping[str, str]) -> str:
    if integration.kind == IntegrationKind.LINEAR:
        url_key = LinearIntegration(integration).url_key()
        return f"https://linear.app/{url_key}/issue/{external_context['id']}"
    if integration.kind == IntegrationKind.GITHUB:
        org = GitHubIntegration(integration, source=_EGRESS_SOURCE, priority=Priority.NORMAL).organization()
        repository = external_context.get("repository", "")
        issue_number = external_context.get("id", "").lstrip("#")
        return f"https://github.com/{org}/{repository}/issues/{issue_number}"
    if integration.kind == IntegrationKind.GITLAB:
        gitlab = GitLabIntegration(integration)
        issue_id = external_context.get("issue_id", "")
        return f"{gitlab.hostname}/{gitlab.project_path}/-/issues/{issue_id}" if issue_id else ""
    if integration.kind == IntegrationKind.JIRA:
        site_url = JiraIntegration(integration).site_url()
        return f"{site_url}/browse/{external_context.get('id', '')}"
    return ""


def _metadata(integration: IntegrationRecord, external_context: Mapping[str, str]) -> dict[str, str]:
    if integration.kind == IntegrationKind.GITHUB:
        return {"repository": external_context.get("repository", "")}
    if integration.kind == IntegrationKind.JIRA:
        return {"project": external_context.get("project", "")}
    return {}


def _to_contract(
    reference_id: UUID, external_context: Mapping[str, str] | None, integration: IntegrationRecord | None
) -> ExternalReference:
    context = external_context or {}
    return ExternalReference(
        id=reference_id,
        integration=(
            ExternalReferenceIntegration(
                id=integration.id, kind=integration.kind, display_name=integration.display_name
            )
            if integration is not None
            else None
        ),
        external_url=_external_url(integration, context) if integration is not None else "",
        title=context.get("title", ""),
        issue_id=context.get("id", ""),
        metadata=_metadata(integration, context) if integration is not None else {},
    )


def list_external_references(*, team_id: int, session_id: str) -> list[ExternalReference]:
    references = SessionRecordingExternalReference.objects.filter(
        session_recording__team_id=team_id, session_recording__session_id=session_id
    ).order_by("created_at")
    integrations: dict[int, IntegrationRecord | None] = {}
    result = []
    for reference in references:
        if reference.integration_id not in integrations:
            try:
                integrations[reference.integration_id] = _EXTERNAL_ISSUE_INTEGRATIONS.get(
                    team_id, reference.integration_id
                )
            except IntegrationNotFound:
                integrations[reference.integration_id] = None
        result.append(_to_contract(reference.id, reference.external_context, integrations[reference.integration_id]))
    return result


# The fields each tracker needs before PostHog spends the integration's credential on a request.
_REQUIRED_CONFIG_FIELDS: dict[str, tuple[str, ...]] = {
    IntegrationKind.GITHUB: ("repository", "title"),
    IntegrationKind.GITLAB: ("title",),
    IntegrationKind.LINEAR: ("team_id", "title"),
    IntegrationKind.JIRA: ("project_key", "title"),
}


def _validate_config(integration: IntegrationRecord, config: Mapping[str, JsonValue]) -> None:
    required = _REQUIRED_CONFIG_FIELDS.get(integration.kind)
    if required is None:
        raise ExternalReferenceRejectedError(f"Integration kind '{integration.kind}' not supported")
    blank = [field for field in required if not isinstance(config.get(field), str) or not str(config[field]).strip()]
    if blank:
        raise ExternalReferenceRejectedError(f"Config needs text in: {', '.join(blank)}.")
    not_text = [field for field in ("description", "body") if field in config and not isinstance(config[field], str)]
    if not_text:
        raise ExternalReferenceRejectedError(f"Config fields must be text: {', '.join(not_text)}.")
    timestamp = config.get("timestamp")
    if timestamp is not None and (
        isinstance(timestamp, bool) or not isinstance(timestamp, int | float) or timestamp < 0
    ):
        raise ExternalReferenceRejectedError("Config timestamp must be a number of seconds.")
    if integration.kind == IntegrationKind.GITHUB:
        _validate_github_repository(integration, str(config["repository"]).strip())


def _validate_github_repository(integration: IntegrationRecord, repository: str) -> None:
    # The repository becomes a path on the GitHub API, called with the integration's own token.
    organization = GitHubIntegration(integration, source=_EGRESS_SOURCE, priority=Priority.NORMAL).organization()
    owner, _, name = repository.rpartition("/")
    if owner and owner.lower() != organization.lower():
        raise ExternalReferenceRejectedError(f"The repository must belong to {organization}.")
    if not _is_safe_github_repo_path(f"{organization}/{name}"):
        raise ExternalReferenceRejectedError("The repository name is not valid.")


def _recording_url(team_id: int, session_id: str, config: Mapping[str, Any]) -> str:
    recording_url = f"{settings.SITE_URL}/project/{team_id}/replay/{session_id}"
    if "timestamp" in config:
        timestamp_seconds = int(config["timestamp"])
        recording_url += f"?t={timestamp_seconds // 60}m{timestamp_seconds % 60}s"
    return recording_url


def create_external_reference(
    *, team_id: int, session_id: str, integration_id: int, config: Mapping[str, JsonValue]
) -> ExternalReference:
    try:
        integration = _EXTERNAL_ISSUE_INTEGRATIONS.get(team_id, integration_id)
    except IntegrationNotFound:
        raise ExternalReferenceRejectedError("Integration does not belong to this team.")
    _validate_config(integration, config)

    team = Team.objects.select_related("organization").get(pk=team_id)
    # Recordings are created lazily, so the first linked issue may be what creates the row.
    session_recording, _ = SessionRecording.objects.get_or_create(session_id=session_id, team=team)

    issue_config: dict[str, Any] = dict(config)
    recording_url = _recording_url(team_id, session_id, issue_config)
    title = issue_config.get("title", "")
    external_context: dict[str, str]

    if integration.kind == IntegrationKind.LINEAR:
        issue_config["description"] = f"{issue_config.get('description', '')}\n\nPostHog recording: {recording_url}"
        external_context = LinearIntegration(integration).create_issue(recording_url, issue_config)
        external_context["title"] = title
    elif integration.kind == IntegrationKind.GITHUB:
        issue_config["body"] = f"{issue_config.get('body', '')}\n\n**PostHog recording:** {recording_url}"
        response = GitHubIntegration(integration, source=_EGRESS_SOURCE, priority=Priority.CRITICAL).create_issue(
            issue_config
        )
        external_context = {
            "id": f"#{response.get('number', '')}",
            "title": title,
            "repository": response.get("repository", ""),
        }
    elif integration.kind == IntegrationKind.GITLAB:
        issue_config["body"] = f"{issue_config.get('body', '')}\n\n**PostHog recording:** {recording_url}"
        response = GitLabIntegration(integration).create_issue(issue_config)
        if not response.get("issue_id"):
            raise ExternalReferenceRejectedError("Failed to create GitLab issue")
        external_context = {
            "id": f"#{response.get('issue_id', '')}",
            "title": title,
            "issue_id": response.get("issue_id", ""),
        }
    elif integration.kind == IntegrationKind.JIRA:
        project_key = issue_config.get("project_key", "")
        issue_config["description"] = f"{issue_config.get('description', '')}\n\nPostHog recording: {recording_url}"
        response = JiraIntegration(integration).create_issue(issue_config)
        external_context = {"id": response.get("key", ""), "title": title, "project": project_key}
    else:
        raise ExternalReferenceRejectedError(f"Integration kind '{integration.kind}' not supported")

    reference = SessionRecordingExternalReference.objects.create(
        session_recording=session_recording,
        integration_id=integration.id,
        external_context=external_context,
    )

    posthoganalytics.capture(
        distinct_id=str(team.pk),
        event="session_replay_external_issue_created",
        groups=groups(team.organization, team),
        properties={"session_recording_id": session_id, "integration_kind": integration.kind},
    )

    return _to_contract(reference.id, external_context, integration)
