"""Read each enrolled channel again from Slack before the organization's context wiki is updated.

The wiki is readable by the whole organization, so the description written there must be the one Slack gives now:
a channel can turn private, be shared or be archived between two dreams.
"""

import uuid

from posthog.integrations import CrossTeamFilter, IntegrationManager, IntegrationRecord
from posthog.models.integration import SlackIntegration
from posthog.models.team import Team
from posthog.slack.context_channels import SlackContextChannel, SlackContextChannelState

from products.slack_app.backend.feature_flags import is_slack_app_channel_context_enabled
from products.slack_app.backend.models import SlackChannel
from products.slack_app.backend.services.channel_metadata import ChannelRefresh, refresh_channel_metadata
from products.slack_app.backend.services.slack_conversations import resolve_channel_name

# Each channel costs one `conversations.info` call per night, so a workspace's most recently read channels go first.
MAX_CHANNELS_PER_WORKSPACE = 50

_STATES = {
    ChannelRefresh.STORED: SlackContextChannelState.ACTIVE,
    ChannelRefresh.ARCHIVED: SlackContextChannelState.ARCHIVED,
}


def sync_context_channels(organization_id: uuid.UUID | str) -> tuple[SlackContextChannel, ...]:
    team_ids = tuple(Team.objects.filter(organization_id=organization_id).values_list("id", flat=True))
    if not team_ids:
        return ()
    # A workspace linked to several projects writes its pages under the oldest one, so they never move.
    workspaces: dict[str, IntegrationRecord] = {}
    for row in sorted(
        IntegrationManager.slack.oauth.list_across_teams(CrossTeamFilter(team_ids=team_ids)),
        key=lambda row: (row.team_id, row.id),
    ):
        if row.integration_id:
            workspaces.setdefault(row.integration_id, row)
    channels: list[SlackContextChannel] = []
    for slack_workspace_id, integration in workspaces.items():
        if is_slack_app_channel_context_enabled(integration):
            channels.extend(_sync_workspace(integration, slack_workspace_id))
    return tuple(channels)


def _sync_workspace(integration: IntegrationRecord, slack_workspace_id: str) -> list[SlackContextChannel]:
    slack = SlackIntegration(integration, source="slack_app_channel_context_sync")
    enrolled = SlackChannel.objects.filter(
        slack_workspace_id=slack_workspace_id, context_enrolled_at__isnull=False
    ).order_by("-description_refreshed_at", "slack_channel_id")[:MAX_CHANNELS_PER_WORKSPACE]
    channels: list[SlackContextChannel] = []
    for row in enrolled:
        refresh = refresh_channel_metadata(
            slack, slack_workspace_id=slack_workspace_id, slack_channel_id=row.slack_channel_id
        )
        if refresh == ChannelRefresh.UNAVAILABLE:
            continue
        row.refresh_from_db()
        state = _STATES.get(refresh, SlackContextChannelState.OFF)
        channels.append(
            SlackContextChannel(
                team_id=integration.team_id,
                slack_workspace_id=slack_workspace_id,
                slack_channel_id=row.slack_channel_id,
                name=(resolve_channel_name(slack, row.slack_channel_id) or "")
                if state != SlackContextChannelState.OFF
                else "",
                purpose=row.purpose,
                topic=row.topic,
                owner_handles=tuple(
                    str(group["handle"])
                    for group in row.owner_groups or []
                    if isinstance(group, dict) and group.get("handle")
                ),
                state=state,
            )
        )
    return channels
