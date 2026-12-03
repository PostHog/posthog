"""Read the channel settings that each organization sets on the web, stored on ``SlackChannelSettings``.

A Slack workspace can connect to projects in several organizations, and each organization keeps its own row.
The settings apply only while the ``slack-app-web-settings`` flag is on for the organization of the project in
question. Rows are read first, so the flag is checked only for a channel that has a setting.

- Project: a row's default project wins over the personal and workspace defaults, for an author who can open it.
- Repository, question mode and task instructions: the row of the organization that owns the routed project.
- Question mode: ``ask`` and ``never`` make the author's mode stricter. ``auto`` applies only to an author who
  never picked a mode, and it replaces the workspace default for them. An author's own pick always wins.
"""

from posthog.dataclasses import frozen

from products.slack_app.backend.feature_flags import is_slack_app_web_settings_enabled
from products.slack_app.backend.models import SlackChannelSettings, UntaggedFollowupMode
from products.slack_app.backend.services.integration_references import read_integration_id
from products.slack_app.backend.services.slack_settings import (
    own_untagged_question_mode,
    resolve_untagged_question_mode,
)
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration

STRICTNESS = {UntaggedFollowupMode.AUTO: 0, UntaggedFollowupMode.ASK: 1, UntaggedFollowupMode.NEVER: 2}


def channel_default_integration_ids(slack_workspace_id: str, slack_channel_id: str | None) -> list[int]:
    """The default projects that organizations set for this channel, oldest setting first."""
    if not slack_workspace_id or not slack_channel_id:
        return []
    references = (
        SlackChannelSettings.objects.filter(
            slack_workspace_id=slack_workspace_id,
            slack_channel_id=slack_channel_id,
            default_integration_id__isnull=False,
        )
        .order_by("created_at")
        .values_list("default_integration_id", flat=True)
    )
    return [integration_id for integration_id in map(read_integration_id, references) if integration_id is not None]


@frozen
class _OrganizationChannelRow:
    default_repository: str | None = None
    untagged_question_mode: str | None = None
    task_instructions: str | None = None


def _organization_row(integration: WorkspaceIntegration, slack_channel_id: str | None) -> _OrganizationChannelRow:
    if not slack_channel_id:
        return _OrganizationChannelRow()
    row = (
        SlackChannelSettings.objects.filter(
            slack_workspace_id=integration.integration_id or "",
            slack_channel_id=slack_channel_id,
            organization_id=integration.team.organization_id,
        )
        .values("default_repository", "untagged_question_mode", "task_instructions")
        .first()
    )
    return _OrganizationChannelRow(**row) if row is not None else _OrganizationChannelRow()


def channel_default_repository(integration: WorkspaceIntegration, slack_channel_id: str | None) -> str | None:
    repository = _organization_row(integration, slack_channel_id).default_repository
    if repository is None or not is_slack_app_web_settings_enabled(integration):
        return None
    return repository


def channel_task_instructions(integration: WorkspaceIntegration, slack_channel_id: str | None) -> str | None:
    instructions = _organization_row(integration, slack_channel_id).task_instructions
    if not instructions or not is_slack_app_web_settings_enabled(integration):
        return None
    return instructions


def resolve_channel_untagged_question_mode(
    integration: WorkspaceIntegration, slack_user_id: str | None, slack_channel_id: str | None
) -> UntaggedFollowupMode:
    """The author's mode, changed by the channel's mode for the organization of ``integration``.

    A channel's ``ask`` or ``never`` makes the author's mode stricter. A channel's ``auto`` answers without the
    private offer only for an author who never picked a mode, so it never overrides a person's own choice. For that
    author it also replaces the workspace default, because the channel setting is the more specific one.
    """
    slack_workspace_id = integration.integration_id or ""
    personal = resolve_untagged_question_mode(slack_workspace_id, slack_user_id)
    if not slack_user_id:
        return personal
    own = own_untagged_question_mode(slack_workspace_id, slack_user_id)
    if own == UntaggedFollowupMode.NEVER:
        return own
    stored = _organization_row(integration, slack_channel_id).untagged_question_mode
    if stored not in UntaggedFollowupMode.values or not is_slack_app_web_settings_enabled(integration):
        return personal
    channel = UntaggedFollowupMode(stored)
    if channel == UntaggedFollowupMode.AUTO:
        return own if own is not None else channel
    return channel if STRICTNESS[channel] > STRICTNESS[personal] else personal


def may_answer_untagged_question(
    slack_workspace_id: str, slack_user_id: str | None, slack_channel_id: str | None
) -> bool:
    """A check that runs before the routed project is known, so it reads no feature flag.

    False only when no channel setting can answer: the author's mode is ``never`` and either the author picked it,
    or no organization set this channel to ``auto``. ``resolve_channel_untagged_question_mode`` decides later.
    """
    if resolve_untagged_question_mode(slack_workspace_id, slack_user_id) != UntaggedFollowupMode.NEVER:
        return True
    if not slack_channel_id or own_untagged_question_mode(slack_workspace_id, slack_user_id) is not None:
        return False
    return SlackChannelSettings.objects.filter(
        slack_workspace_id=slack_workspace_id,
        slack_channel_id=slack_channel_id,
        untagged_question_mode=UntaggedFollowupMode.AUTO,
    ).exists()
