"""The contract of the Temporal activity that reads an organization's enrolled Slack channels.

The slack_app product runs the activity, and the context_layer dream workflow calls it by name before each dream.
A direct import either way would close a product cycle through the tasks product.
"""

from enum import StrEnum

from posthog.dataclasses import frozen

SYNC_SLACK_CONTEXT_CHANNELS_ACTIVITY = "sync-slack-context-channels"


@frozen
class SyncSlackContextChannelsInput:
    organization_id: str


class SlackContextChannelState(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"
    # Turned off by the channel, turned private or shared, or no longer readable by the app.
    OFF = "off"


@frozen
class SlackContextChannel:
    """A Slack channel enrolled in context collection, as Slack described it just now."""

    team_id: int
    slack_workspace_id: str
    slack_channel_id: str
    # Empty for a channel in the off state, which PostHog does not read.
    name: str
    purpose: str
    topic: str
    owner_handles: tuple[str, ...]
    state: SlackContextChannelState
