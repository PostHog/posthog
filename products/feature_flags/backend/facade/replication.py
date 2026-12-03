"""Feature flag replication, for views and for code outside the feature flags product."""

from collections.abc import Iterable

from posthog.models import Team, User

from products.feature_flags.backend.facade.replication_contracts import (
    ReplicaSource,
    ReplicationLink,
    ReplicationPreview,
    ReplicationTarget,
    SourceSave,
    SourceSavePlan,
)
from products.feature_flags.backend.replication import service as _service
from products.feature_flags.backend.replication.blockers import CONFIG_VERSION_BLOCKER as _CONFIG_VERSION_BLOCKER
from products.feature_flags.backend.replication.sources import TAKE_OVER_REQUIRED_CODE as _TAKE_OVER_REQUIRED_CODE

# The error code of a save that adds a project where a flag with the same key exists, until the caller confirms.
TAKE_OVER_REQUIRED_CODE: str = _TAKE_OVER_REQUIRED_CODE
CONFIG_VERSION_BLOCKER: str = _CONFIG_VERSION_BLOCKER


def replication_enabled(user: User, organization_id: str) -> bool:
    return _service.replication_enabled(user, organization_id)


def links_of_project(project_id: int) -> list[ReplicationLink]:
    """The links where the project sends or receives flags."""
    return _service.links_of_project(project_id)


def create_replication_link(source: Team, target: Team, *, user: User, was_impersonated: bool) -> ReplicationLink:
    """Let ``source`` send flags to ``target``. Raises ValidationError when the link breaks a rule."""
    return _service.create_replication_link(source, target, user=user, was_impersonated=was_impersonated)


def delete_replication_link(project_id: int, link_id: int, *, user: User | None, was_impersonated: bool) -> bool:
    """Remove a link where the project sends or receives. Its replicas become normal flags.

    Returns False when no such link exists.
    """
    return _service.delete_replication_link(project_id, link_id, user=user, was_impersonated=was_impersonated)


def remove_replication_links_of_teams(team_ids: Iterable[int], *, user: User | None, was_impersonated: bool) -> None:
    """Stop replication to and from these projects. Call it before they move to another organization."""
    _service.remove_replication_links_of_teams(team_ids, user=user, was_impersonated=was_impersonated)


def replication_targets(flag_id: int) -> list[ReplicationTarget]:
    """The projects a source flag replicates to, with the state of each replica."""
    return _service.replication_targets(flag_id)


def replication_targets_by_flag(flag_ids: Iterable[int]) -> dict[int, list[ReplicationTarget]]:
    """``replication_targets`` of several source flags, in one query. A flag with no targets has no entry."""
    return _service.replication_targets_by_flag(flag_ids)


def replica_source(source_flag_id: int) -> ReplicaSource | None:
    """The source flag of a replica, or None when it no longer exists."""
    return _service.replica_source(source_flag_id)


def replica_sources_by_id(source_flag_ids: Iterable[int]) -> dict[int, ReplicaSource]:
    """``replica_source`` of several source flags, in one query. A source that no longer exists has no entry."""
    return _service.replica_sources_by_id(source_flag_ids)


def plan_source_save(flag_id: int | None, save: SourceSave, *, team: Team, user: User | None) -> SourceSavePlan:
    """Check a flag save against the replication rules, before it writes. Raises ValidationError or PermissionDenied."""
    return _service.plan_source_save(flag_id, save, team=team, user=user)


def apply_source_save(flag_id: int, plan: SourceSavePlan, *, user: User | None) -> None:
    """Store the projects a saved flag replicates to and the parts they keep in sync, and sync the new or changed
    ones after the commit."""
    _service.apply_source_save(flag_id, plan, user=user)


def check_can_sync(team_id: int, flag_id: int, *, user: User, reachable_project_ids: frozenset[int] | None) -> None:
    """Raise PermissionDenied unless ``user`` can write every attached replica of the flag, and the request's
    credential can reach its project when ``reachable_project_ids`` limits it."""
    _service.check_can_sync(team_id, flag_id, user=user, reachable_project_ids=reachable_project_ids)


def enqueue_sync(flag_id: int, *, acting_user_id: int | None = None, replica_ids: list[int] | None = None) -> None:
    """Sync the replicas of a source once the current transaction commits."""
    _service.enqueue_sync(flag_id, acting_user_id=acting_user_id, replica_ids=replica_ids)


def replication_preview(flag_id: int, *, team_id: int, target: Team, user: User) -> ReplicationPreview:
    """What replicating the flag to a linked project writes there, next to the flag with the same key there now.

    Raises NotFound when ``target`` doesn't receive flags from the flag's project, and PermissionDenied when ``user``
    can't edit the flag there."""
    return _service.replication_preview(flag_id, team_id=team_id, target=target, user=user)


def replicate_again(flag_id: int, target: Team, *, user: User) -> list[ReplicationTarget]:
    """Attach a detached replica in ``target`` again. The next sync overwrites it with the source, and only its
    conditions identical to the source's keep their rollout. Raises NotFound or PermissionDenied."""
    return _service.replicate_again(flag_id, target, user=user)


def lock_replication_of_replica(replica_flag_id: int) -> None:
    """Lock the replication row of a replica, before the flag row, in the order the sync takes them."""
    _service.lock_replication_of_replica(replica_flag_id)


def end_replication_of_deleted_flags(flag_ids: Iterable[int]) -> None:
    """End the replication of flags that a write deleted without the model's save, such as a batched delete."""
    _service.end_replication_of_deleted_flags(flag_ids)
