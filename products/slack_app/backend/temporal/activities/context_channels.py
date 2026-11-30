from asgiref.sync import sync_to_async
from temporalio import activity

from posthog.slack.context_channels import (
    SYNC_SLACK_CONTEXT_CHANNELS_ACTIVITY,
    SlackContextChannel,
    SyncSlackContextChannelsInput,
)

from products.slack_app.backend.logic.channel_context_sync import sync_context_channels


@activity.defn(name=SYNC_SLACK_CONTEXT_CHANNELS_ACTIVITY)
async def sync_slack_context_channels_activity(input: SyncSlackContextChannelsInput) -> list[SlackContextChannel]:
    """The organization's enrolled channels, each read again from Slack, for the context layer's dream workflow."""
    return list(await sync_to_async(sync_context_channels, thread_sensitive=False)(input.organization_id))
