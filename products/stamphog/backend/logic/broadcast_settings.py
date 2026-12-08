"""The Slack channel that a repository's Broadcast requests go to.

A project names one channel for all its repositories (``StamphogProjectSettings``). A repo config follows
it while its ``broadcast_enabled`` is null, uses its own channel when it is true, and stays out of
Broadcast when it is false. Every read here decides a Slack post, so callers pass the writer
(reader-lag invariant).
"""

from __future__ import annotations

from django.db import router, transaction
from django.db.models import Q

from posthog.dataclasses import frozen

from ..facade.contracts import BroadcastChannelRequiredError
from ..models import StamphogProjectSettings, StamphogRepoConfig


@frozen
class BroadcastChannel:
    channel_id: str
    channel_name: str


def project_settings(team_id: int, *, using: str | None = None) -> StamphogProjectSettings:
    """The project's row, or an unsaved one with the defaults when nobody saved any.

    A read that decides a Slack post passes the writer as ``using``.
    """
    row = StamphogProjectSettings.objects.for_team(team_id).using(using).first()
    return row if row is not None else StamphogProjectSettings(team_id=team_id)


def save_project_settings(
    team_id: int,
    *,
    broadcast_enabled: bool | None,
    broadcast_slack_channel_id: str | None,
    broadcast_slack_channel_name: str | None,
) -> StamphogProjectSettings:
    """Change the given fields of the project's settings, creating the row on the first save. None keeps a value.

    Raises ``BroadcastChannelRequiredError`` when the saved row would turn Broadcast on with no channel.
    """
    changes = {
        "broadcast_enabled": broadcast_enabled,
        "broadcast_slack_channel_id": broadcast_slack_channel_id,
        "broadcast_slack_channel_name": broadcast_slack_channel_name,
    }
    write_db = router.db_for_write(StamphogProjectSettings)
    with transaction.atomic(using=write_db):
        row, _ = (
            StamphogProjectSettings.objects.for_team(team_id)
            .using(write_db)
            .select_for_update()
            .get_or_create(team_id=team_id)
        )
        for name, value in changes.items():
            if value is not None:
                setattr(row, name, value)
        # Checked on the locked row, because the serializer judged a snapshot that a concurrent save can change.
        if row.broadcast_enabled and not row.broadcast_slack_channel_id:
            raise BroadcastChannelRequiredError()
        row.save()
    return row


def broadcast_channel(repo_config: StamphogRepoConfig, *, using: str) -> BroadcastChannel | None:
    """Where the repository's Broadcast requests go, or None when it has no Broadcast."""
    if repo_config.broadcast_enabled is False:
        return None
    if repo_config.broadcast_enabled:
        if not repo_config.broadcast_slack_channel_id:
            return None
        return BroadcastChannel(
            channel_id=repo_config.broadcast_slack_channel_id,
            channel_name=repo_config.broadcast_slack_channel_name,
        )
    settings = project_settings(repo_config.team_id, using=using)
    if not settings.broadcast_enabled or not settings.broadcast_slack_channel_id:
        return None
    return BroadcastChannel(
        channel_id=settings.broadcast_slack_channel_id,
        channel_name=settings.broadcast_slack_channel_name,
    )


def broadcasting_to(channel_id: str, *, prefix: str = "") -> Q:
    """A filter for the repo configs whose Broadcast requests go to ``channel_id``, the same rule as above.

    ``prefix`` reaches the repo config through a relation, such as ``"pull_request__repo_config__"``. The
    project subquery runs inside the caller's query, so it reads the database the caller pinned.
    """
    projects = StamphogProjectSettings.objects.unscoped().filter(
        broadcast_enabled=True, broadcast_slack_channel_id=channel_id
    )
    own_channel = Q(**{f"{prefix}broadcast_enabled": True, f"{prefix}broadcast_slack_channel_id": channel_id})
    project_channel = Q(
        **{f"{prefix}broadcast_enabled__isnull": True, f"{prefix}team_id__in": projects.values("team_id")}
    )
    return own_channel | project_channel
