"""Replication operations that the facade exposes, mapped to contract types."""

import copy
from collections.abc import Iterable

from django.db import transaction

from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from posthog.models import Team, User

from products.feature_flags.backend.encrypted_flag_payloads import REDACTED_PAYLOAD_VALUE
from products.feature_flags.backend.facade.replication_contracts import (
    ReplicaSource,
    ReplicationLink,
    ReplicationLinkProject,
    ReplicationPreview,
    ReplicationPreviewFlag,
    ReplicationTarget,
    SourceSave,
    SourceSavePlan,
)
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink
from products.feature_flags.backend.replication import (
    links as _links,
    replicas as _replicas,
    sources as _sources,
)
from products.feature_flags.backend.replication.access import (
    can_access_project,
    can_edit_flag,
    replica_blockers,
    v1_filters_or_none,
)
from products.feature_flags.backend.replication.blockers import CONFIG_VERSION_BLOCKER
from products.feature_flags.backend.replication.conditions import new_condition_id
from products.feature_flags.backend.replication.replica_data import readable_filters, replicated_flag_data


def _to_contract(link: FeatureFlagReplicationLink) -> ReplicationLink:
    return ReplicationLink(
        id=link.pk,
        source_project=ReplicationLinkProject(id=link.team_id, name=link.team.name),
        target_project=ReplicationLinkProject(id=link.target_team_id, name=link.target_team.name),
        created_at=link.created_at,
    )


def replication_enabled(user: User, organization_id: str) -> bool:
    return _links.replication_enabled(user, organization_id)


def links_of_project(project_id: int) -> list[ReplicationLink]:
    """The links where the project sends or receives flags."""
    return [_to_contract(link) for link in _links.links_of_team(project_id)]


def create_replication_link(source: Team, target: Team, *, user: User, was_impersonated: bool) -> ReplicationLink:
    """Let ``source`` send flags to ``target``. Raises ValidationError when the link breaks a rule."""
    return _to_contract(_links.create_link(source, target, user=user, was_impersonated=was_impersonated))


def delete_replication_link(project_id: int, link_id: int, *, user: User | None, was_impersonated: bool) -> bool:
    """Remove a link where the project sends or receives. Its replicas become normal flags.

    Returns False when no such link exists.
    """
    link = _links.link_of_team(project_id, link_id)
    if link is None:
        return False
    return _links.delete_link(link, user=user, was_impersonated=was_impersonated)


def remove_replication_links_of_teams(team_ids: Iterable[int], *, user: User | None, was_impersonated: bool) -> None:
    """Stop replication to and from these projects. Call it before they move to another organization."""
    _links.remove_links_of_teams(team_ids, user=user, was_impersonated=was_impersonated)


def detach_replicas_of_sources(source_flag_ids: Iterable[int]) -> None:
    """Turn every replica of these source flags into a normal flag. Call it when the sources are deleted."""
    _replicas.detach_replicas_of_sources(list(source_flag_ids))


def replication_targets(flag_id: int) -> list[ReplicationTarget]:
    """The projects a source flag replicates to, with the state of each replica."""
    return replication_targets_by_flag([flag_id]).get(flag_id, [])


def replication_targets_by_flag(flag_ids: Iterable[int]) -> dict[int, list[ReplicationTarget]]:
    """``replication_targets`` of several source flags, in one query. A flag with no targets has no entry."""
    rows = (
        FeatureFlagReplica.objects.unscoped()
        .filter(source_flag_id__in=list(flag_ids))
        .order_by("id")
        .values_list(
            "source_flag_id",
            "target_team_id",
            "target_team__name",
            "status",
            "replica_flag_id",
            "last_synced_at",
            "last_error",
            "replicated_parts",
        )
    )
    targets: dict[int, list[ReplicationTarget]] = {}
    for source_flag_id, project_id, project_name, status, replica_flag_id, last_synced_at, last_error, parts in rows:
        targets.setdefault(source_flag_id, []).append(
            ReplicationTarget(
                project_id=project_id,
                project_name=project_name,
                status=status,
                replica_flag_id=replica_flag_id,
                last_synced_at=last_synced_at,
                last_error=last_error,
                replicated_parts=list(parts),
            )
        )
    return targets


def replica_source(source_flag_id: int) -> ReplicaSource | None:
    """The source flag of a replica, or None when it no longer exists."""
    return replica_sources_by_id([source_flag_id]).get(source_flag_id)


def replica_sources_by_id(source_flag_ids: Iterable[int]) -> dict[int, ReplicaSource]:
    """``replica_source`` of several source flags, in one query. A source that no longer exists has no entry."""
    sources = FeatureFlag.objects_including_soft_deleted.filter(pk__in=list(source_flag_ids)).values_list(
        "pk", "key", "team_id", "team__name"
    )
    return {
        flag_id: ReplicaSource(flag_id=flag_id, flag_key=key, project_id=team_id, project_name=team_name)
        for flag_id, key, team_id, team_name in sources
    }


def plan_source_save(flag_id: int | None, save: SourceSave, *, team: Team, user: User | None) -> SourceSavePlan:
    """Check a flag save against the replication rules, before it writes. Raises ValidationError or PermissionDenied."""
    flag = FeatureFlag.objects_including_soft_deleted.filter(pk=flag_id).first() if flag_id is not None else None
    return _sources.plan_source_save(flag, save, team=team, user=user)


def apply_source_save(flag_id: int, plan: SourceSavePlan, *, user: User | None) -> None:
    """Store the projects a saved flag replicates to and the parts they keep in sync, and sync the new or changed
    ones after the commit."""
    flag = FeatureFlag.objects_including_soft_deleted.get(pk=flag_id)
    rows = _sources.apply_source_save(flag, plan, user=user)
    if rows:
        enqueue_sync(flag_id, acting_user_id=user.pk if user is not None else None, replica_ids=rows)


def check_can_sync(team_id: int, flag_id: int, *, user: User, reachable_project_ids: frozenset[int] | None) -> None:
    """Raise PermissionDenied unless the user can write every attached replica of the flag."""
    flag = FeatureFlag.objects.get(team_id=team_id, pk=flag_id)
    _sources.check_can_sync(flag, user=user, reachable_project_ids=reachable_project_ids)


def enqueue_sync(flag_id: int, *, acting_user_id: int | None = None, replica_ids: list[int] | None = None) -> None:
    """Sync the replicas of a source once the current transaction commits."""
    # Deferred: the task module loads the flag API, which imports this facade.
    from products.feature_flags.backend.tasks import sync_feature_flag_replicas  # noqa: PLC0415

    transaction.on_commit(
        lambda: sync_feature_flag_replicas.delay(flag_id, acting_user_id=acting_user_id, replica_ids=replica_ids)
    )


def _redact_payloads(filters: dict) -> dict:
    payloads = filters.get("payloads")
    return {**filters, "payloads": dict.fromkeys(payloads, REDACTED_PAYLOAD_VALUE)} if payloads else filters


def replication_preview(
    flag_id: int, *, team_id: int, target: Team, user: User, reveal_encrypted_payloads: bool
) -> ReplicationPreview:
    """What replicating the flag to ``target`` writes there, next to the flag with the same key there now, if any."""
    flag = FeatureFlag.objects.get(pk=flag_id, team_id=team_id)
    if (
        not FeatureFlagReplicationLink.objects.unscoped()
        .filter(team_id=flag.team_id, target_team_id=target.pk)
        .exists()
    ) or not can_access_project(target, user):
        raise NotFound("That project doesn't receive flags from this project.")
    existing = FeatureFlag.objects.filter(team=target, key=flag.key).first()
    # The preview shows the flag in the target, so it needs the access that taking it over needs.
    if existing is not None and not can_edit_flag(existing, team=target, user=user):
        raise PermissionDenied(f"You can't edit this flag in {target.name}.")
    if v1_filters_or_none(flag) is None:
        raise ValidationError(CONFIG_VERSION_BLOCKER)
    source = flag
    if source.condition_ids is None:
        # The flag doesn't replicate yet: preview it with the IDs it would get.
        source = copy.copy(flag)
        source.condition_ids = [new_condition_id() for _ in flag.conditions]
    # A flag in another config format can't become a replica, so the preview writes a new one and shows the blocker.
    existing_filters = v1_filters_or_none(existing) if existing is not None else None
    if existing_filters is not None and existing is not None:
        # In plain text, as replicated_flag_data returns the replicated payloads, so equal payloads compare equal.
        existing_filters = readable_filters(existing)
    data, _ = replicated_flag_data(
        source, existing if existing_filters is not None else None, parts=_replicas.replicated_parts_of(flag)
    )
    replicated_filters = data["filters"]
    # replicated_flag_data decrypts payloads for the sync's write. The flag API shows them only to a personal API key.
    if not reveal_encrypted_payloads and (
        flag.has_encrypted_payloads or (existing is not None and existing.has_encrypted_payloads)
    ):
        replicated_filters = _redact_payloads(replicated_filters)
        existing_filters = _redact_payloads(existing_filters) if existing_filters is not None else None
    return ReplicationPreview(
        project_id=target.pk,
        existing_flag=None
        if existing is None
        else ReplicationPreviewFlag(
            id=existing.pk, name=existing.name, active=existing.active, filters=existing_filters or {}
        ),
        replicated=ReplicationPreviewFlag(name=data["name"], filters=replicated_filters),
        blockers=replica_blockers(existing) if existing is not None else [],
    )
