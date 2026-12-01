"""Installation snapshots, the repositories a team can add to stamphog, and binding rows to them.

A snapshot holds only repositories a member proved access to with their own GitHub token. Every
write locks the installation row, because a sync and a webhook for the same installation can run at
once and each one rewrites the whole list.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import cast

from django.db import router, transaction
from django.db.models import Field, QuerySet

from ..models import StamphogInstallation, StamphogRepoConfig


def reset_unverified_review_policy(config: StamphogRepoConfig) -> list[str]:
    """Put a placeholder's review policy back at the model defaults. Returns the fields it changed.

    A placeholder (blank installation) was configured by someone who never proved GitHub access.
    A mode or label they picked would otherwise go live the moment the row binds to a real
    installation and turns on: all mode reviews every pull request, and a label nobody uses
    reviews nothing. Reviewer routing does not wait for the row to turn on, so a routing mode
    picked there would request reviewers as soon as the row binds. The clean-review switch widens
    when reviews run, the same way a mode does. A Slack channel picked for Broadcast requests would start
    to get pull requests as soon as a manager turns the row on, although nobody with GitHub access chose it.
    """
    fields = [
        "review_mode",
        "trigger_label",
        "routing_mode",
        "routing_fork_labels",
        "review_on_clean_external_review",
        "broadcast_enabled",
        "broadcast_slack_channel_id",
        "broadcast_slack_channel_name",
    ]
    # A Broadcast opt-out only narrows who sees the repository's pull requests, so it survives. The default
    # would hand the repository to the project channel.
    if config.broadcast_enabled is False:
        fields.remove("broadcast_enabled")
    # Read the defaults off the model so the reset cannot drift from what a fresh row gets.
    for name in fields:
        setattr(config, name, cast(Field, StamphogRepoConfig._meta.get_field(name)).get_default())
    return fields


def _write_db() -> str:
    return router.db_for_write(StamphogInstallation)


def record_installation_sync(
    team_id: int, installation_id: str, repositories: Iterable[str], *, connected_by_user_id: int
) -> None:
    """Merge a member's listed repositories into the team's snapshot, and make them its connector.

    The merge is a union, so a sync by a member who sees fewer repositories does not hide the ones
    a teammate listed. Repositories leave the snapshot only through the removal webhooks.
    """
    write_db = _write_db()
    with transaction.atomic(using=write_db):
        installation, _ = (
            StamphogInstallation.objects.for_team(team_id)
            .using(write_db)
            .select_for_update()
            # for_team() scopes a read but not row creation, so team_id is explicit here.
            .get_or_create(team_id=team_id, provider="github", installation_id=installation_id)
        )
        installation.repositories = sorted(set(installation.repositories) | set(repositories))
        installation.connected_by_user_id = connected_by_user_id
        installation.save(update_fields=["repositories", "connected_by_user_id", "updated_at"])


def remove_from_installation_snapshot(team_id: int, installation_id: str, repositories: Iterable[str]) -> None:
    removed = set(repositories)
    if not removed:
        return
    write_db = _write_db()
    with transaction.atomic(using=write_db):
        installation = (
            StamphogInstallation.objects.for_team(team_id)
            .using(write_db)
            .select_for_update()
            .filter(provider="github", installation_id=installation_id)
            .first()
        )
        if installation is None:
            return
        installation.repositories = sorted(set(installation.repositories) - removed)
        installation.save(update_fields=["repositories", "updated_at"])


def delete_installation(team_id: int, installation_id: str) -> None:
    StamphogInstallation.objects.for_team(team_id).using(_write_db()).filter(
        provider="github", installation_id=installation_id
    ).delete()


def reviewable_repo_configs(configs: QuerySet[StamphogRepoConfig], repository: str) -> QuerySet[StamphogRepoConfig]:
    """The enabled configs for ``repository`` that were bound through the verified sync flow.

    Writer-pinned like every read that gates run creation (reader-lag invariant). Matched
    case-insensitively because callers pass repository names in whatever casing they hold, while
    configs keep GitHub's casing.
    """
    return (
        configs.using(router.db_for_write(StamphogRepoConfig))
        .filter(provider="github", repository__iexact=repository, enabled=True, connected_by_user_id__isnull=False)
        .exclude(installation_id="")
    )


def reviewable_repo_config(team_id: int, repository: str) -> StamphogRepoConfig | None:
    """The team's reviewable config for ``repository``."""
    return (
        reviewable_repo_configs(StamphogRepoConfig.objects.for_team(team_id), repository)
        .order_by("created_at", "id")
        .first()
    )
