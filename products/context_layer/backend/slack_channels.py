"""One wiki page per Slack channel that PostHog keeps notes about, written before each dream.

The server owns two parts of a channel page: its frontmatter status and its `## Slack description` section, which
it rewrites from the channel's current description. Everything else on the page belongs to dreams and people, so
a refresh never touches it. A channel that turned the notes off, turned private or was shared keeps its page, but
the page marks it historical and its description section says the description is no longer collected.
"""

import re
import uuid
from collections.abc import Sequence
from pathlib import Path

import structlog

from posthog.slack.context_channels import SlackContextChannel, SlackContextChannelState

from products.context_layer.backend import store
from products.context_layer.backend.enablement import _encode_wikilink_brackets, _split_frontmatter
from products.context_layer.backend.pages import slack_channel_page_path

logger = structlog.get_logger(__name__)

DESCRIPTION_HEADING = "## Slack description"
_NEXT_SECTION_RE = re.compile(r"^## ", re.MULTILINE)


def import_slack_channels(organization_id: uuid.UUID | str, channels: Sequence[SlackContextChannel]) -> None:
    """Write the page of each channel, as the slack_app activity read it."""
    if not channels:
        return

    def mutate(root: Path) -> None:
        for channel in channels:
            target = slack_channel_page_file(root, channel)
            existing = target.read_text(encoding="utf-8") if target.is_file() else None
            if existing is None and channel.state == SlackContextChannelState.OFF:
                continue
            content = slack_channel_page(existing, channel)
            if content != existing:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

    store.apply_changes(organization_id, message="Import Slack channel context", mutate=mutate)


def slack_channel_page_file(root: Path, channel: SlackContextChannel) -> Path:
    """The channel's page in the checkout. A page keeps its project when the workspace's linked projects change."""
    return next(
        root.glob(f"projects/*/slack-channels/{channel.slack_channel_id}.md"),
        root / slack_channel_page_path(channel.team_id, channel.slack_channel_id),
    )


def slack_channel_page(existing: str | None, channel: SlackContextChannel) -> str:
    """The channel's page with its status and description section set from `channel`."""
    status = "active" if channel.state == SlackContextChannelState.ACTIVE else "historical"
    section = f"{DESCRIPTION_HEADING}\n\n{_description_section(channel)}\n"
    if existing is None:
        name = f"#{channel.name}" if channel.name else channel.slack_channel_id
        frontmatter = [
            f"team_id: {channel.team_id}",
            f"slack_workspace_id: {channel.slack_workspace_id}",
            f"summary: Context for the {name} Slack channel.",
            f"status: {status}",
            "sources: slack-channel-description",
        ]
        title = f"# {name} (Slack channel {channel.slack_channel_id})"
        return "---\n" + "\n".join(frontmatter) + f"\n---\n\n{title}\n\n{section}"

    frontmatter, body = _split_frontmatter(existing)
    # A dream that marked the page superseded linked its replacement, so that status outranks this one.
    frontmatter = [
        f"status: {status}" if line.startswith("status:") and line.strip() != "status: superseded" else line
        for line in frontmatter
    ]
    start = body.find(DESCRIPTION_HEADING)
    if start == -1:
        body = f"{body.rstrip()}\n\n{section}"
    else:
        following = _NEXT_SECTION_RE.search(body, start + len(DESCRIPTION_HEADING))
        rest = body[following.start() :] if following else ""
        body = f"{body[:start]}{section}" + (f"\n{rest}" if rest else "")
    return "---\n" + "\n".join(frontmatter) + "\n---\n" + body.rstrip("\n") + "\n"


def _description_section(channel: SlackContextChannel) -> str:
    if channel.state == SlackContextChannelState.OFF:
        return "PostHog no longer collects this channel's description."
    lines = [
        f"- {label}: {_one_line(value)}"
        for label, value in (("Purpose", channel.purpose), ("Topic", channel.topic))
        if value.strip()
    ]
    if channel.owner_handles:
        lines.append(f"- Owner groups: {', '.join(f'@{_one_line(handle)}' for handle in channel.owner_handles)}")
    if channel.state == SlackContextChannelState.ARCHIVED:
        lines.append("- The channel is archived.")
    return "\n".join(lines) or "The channel has no description."


def _one_line(value: str) -> str:
    # Channel members write this text, so it stays on its line and cannot form a wikilink or a tag.
    text = " ".join(value.split()).replace("<", "&lt;").replace(">", "&gt;")
    return _encode_wikilink_brackets(text)[0]
