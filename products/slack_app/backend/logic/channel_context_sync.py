"""Read each enrolled channel again from Slack before the organization's context wiki is updated.

The wiki is readable by the whole organization, so the description written there must be the one Slack gives now:
a channel can turn private, be shared or be archived between two dreams.
"""

import time
import uuid

from django.db.models import F
from django.utils import timezone

from posthog.integrations import CrossTeamFilter, IntegrationManager, IntegrationRecord
from posthog.models.integration import SlackIntegration
from posthog.models.team import Team
from posthog.slack.context_channels import SlackContextChannel, SlackContextChannelState

from products.slack_app.backend.feature_flags import is_slack_app_channel_context_enabled
from products.slack_app.backend.models import SlackChannel
from products.slack_app.backend.services.channel_metadata import ChannelRefresh, refresh_channel_metadata
from products.slack_app.backend.services.slack_conversations import resolve_channel_name

# Each channel costs one `conversations.info` call, so a night checks this many per workspace, the longest unchecked
# first, and every channel gets its turn.
MAX_CHANNELS_PER_WORKSPACE = 50
# The activity times out after five minutes. No new Slack call starts after this, so it returns what it read.
SYNC_BUDGET_SECONDS = 4 * 60

_STATES = {
    ChannelRefresh.STORED: SlackContextChannelState.ACTIVE,
    ChannelRefresh.ARCHIVED: SlackContextChannelState.ARCHIVED,
}


def sync_context_channels(organization_id: uuid.UUID | str) -> tuple[SlackContextChannel, ...]:
    team_ids = tuple(Team.objects.filter(organization_id=organization_id).values_list("id", flat=True))
    if not team_ids:
        return ()
    # The oldest linked integration that may read the channel serves its workspace. Existing pages keep their path.
    workspaces: dict[str, IntegrationRecord] = {}
    for row in sorted(
        IntegrationManager.slack.oauth.list_across_teams(CrossTeamFilter(team_ids=team_ids)),
        key=lambda row: (row.team_id, row.id),
    ):
        if row.integration_id and row.integration_id not in workspaces and is_slack_app_channel_context_enabled(row):
            workspaces[row.integration_id] = row
    deadline = time.monotonic() + SYNC_BUDGET_SECONDS
    channels: list[SlackContextChannel] = []
    for slack_workspace_id, integration in workspaces.items():
        channels.extend(_sync_workspace(integration, slack_workspace_id, deadline))
    return tuple(channels)


def _sync_workspace(
    integration: IntegrationRecord, slack_workspace_id: str, deadline: float
) -> list[SlackContextChannel]:
    enrolled = SlackChannel.objects.filter(slack_workspace_id=slack_workspace_id, context_enrolled_at__isnull=False)
    # A channel that turned the notes off needs no Slack call, so its page always learns it, whatever the budget.
    channels = [
        _context_channel(integration, row, SlackContextChannelState.OFF, name="")
        for row in enrolled.filter(context_opted_out_at__isnull=False)
    ]
    slack = SlackIntegration(integration, source="slack_app_channel_context_sync")
    to_check = enrolled.filter(context_opted_out_at__isnull=True).order_by(
        F("context_checked_at").asc(nulls_first=True), "slack_channel_id"
    )[:MAX_CHANNELS_PER_WORKSPACE]
    for row in to_check:
        if time.monotonic() >= deadline:
            break
        refresh = refresh_channel_metadata(
            slack, slack_workspace_id=slack_workspace_id, slack_channel_id=row.slack_channel_id
        )
        SlackChannel.objects.filter(id=row.id).update(context_checked_at=timezone.now())
        if refresh == ChannelRefresh.UNAVAILABLE:
            continue
        row.refresh_from_db()
        state = _STATES.get(refresh, SlackContextChannelState.OFF)
        name = (
            (resolve_channel_name(slack, row.slack_channel_id) or "") if state != SlackContextChannelState.OFF else ""
        )
        channels.append(_context_channel(integration, row, state, name=name))
    return channels


def _context_channel(
    integration: IntegrationRecord, row: SlackChannel, state: SlackContextChannelState, *, name: str
) -> SlackContextChannel:
    return SlackContextChannel(
        team_id=integration.team_id,
        slack_workspace_id=row.slack_workspace_id,
        slack_channel_id=row.slack_channel_id,
        name=name,
        purpose=row.purpose,
        topic=row.topic,
        owner_handles=row.owner_handles,
        state=state,
    )
