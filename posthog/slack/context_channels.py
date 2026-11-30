"""The Slack channels whose description goes into an organization's context wiki.

The slack_app product reads channels from Slack and the context_layer product writes the wiki. Each already
depends on the other through other products, so slack_app registers a provider here and context_layer asks this
module, and neither imports the other.

Keep this module light: the provider registers from ``AppConfig.ready()``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from enum import StrEnum

from posthog.dataclasses import frozen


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


ContextChannelProvider = Callable[[uuid.UUID | str], tuple[SlackContextChannel, ...]]

_provider: ContextChannelProvider | None = None


def register_context_channel_provider(provider: ContextChannelProvider) -> None:
    global _provider
    _provider = provider


def sync_slack_context_channels(organization_id: uuid.UUID | str) -> tuple[SlackContextChannel, ...]:
    """The organization's enrolled channels, each read again from Slack first. Empty without a provider.

    A channel that Slack could not answer for now is left out, so its wiki page keeps what it had.
    """
    return _provider(organization_id) if _provider is not None else ()
