"""Saves of a flag that replicates, or that a save makes replicate: which projects it replicates to, and the rules
for editing a source.

The flag serializer plans the save while it validates, so a save that breaks a rule fails before it writes anything,
on every way of changing a flag (the UI, the API, a copy over it, a scheduled change). It applies the plan after the
save.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from django.db import IntegrityError, transaction

from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.exceptions import Conflict
from posthog.models import Team, User

from products.feature_flags.backend.encrypted_flag_payloads import REDACTED_PAYLOAD_VALUE
from products.feature_flags.backend.facade.enums import FeatureFlagReplicatedPart
from products.feature_flags.backend.facade.replication_contracts import SourceSave, SourceSavePlan
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink
from products.feature_flags.backend.replication.access import (
    approval_policy_covers_flags,
    approval_policy_error,
    can_create_flags,
    can_edit_flag,
    replica_blockers,
)
from products.feature_flags.backend.replication.blockers import flag_used_by_experiment, replication_blockers
from products.feature_flags.backend.replication.conditions import (
    ALL_REPLICATED_PARTS,
    AmbiguousConditionsError,
    assign_condition_ids,
    new_condition_id,
    replicated_definition,
)
from products.feature_flags.backend.replication.links import replication_enabled
from products.feature_flags.backend.replication.replicas import detach_replica, detach_rows

# The error code a client reads to offer the take over of an existing flag.
TAKE_OVER_REQUIRED_CODE = "replication_take_over_required"
# The error code of an edit to a replica's replicated fields, until the client confirms with stop_replication.
STOP_REPLICATION_REQUIRED_CODE = "replica_edit_stops_replication"


def _rows(flag: FeatureFlag | None) -> list[FeatureFlagReplica]:
    if flag is None or flag.pk is None:
        return []
    return list(
        FeatureFlagReplica.objects.unscoped()
        .filter(source_flag_id=flag.pk)
        .select_related("target_team", "replica_flag")
        .order_by("id")
    )


def check_can_sync(flag: FeatureFlag, *, user: User, reachable_project_ids: frozenset[int] | None) -> None:
    """Raise PermissionDenied unless the user can write every attached replica of ``flag``, so a sync as them
    doesn't fail the replicas that are fine now."""
    attached = [row for row in _rows(flag) if row.status != FeatureFlagReplica.Status.DETACHED]
    check_targets_writable(attached, user=user, reachable_project_ids=reachable_project_ids)


def _validate_new_targets(
    flag: FeatureFlag | None,
    save: SourceSave,
    *,
    team: Team,
    user: User,
    target_ids: Sequence[int],
    existing_rows: list[FeatureFlagReplica],
) -> dict[int, int | None]:
    if not replication_enabled(user, str(team.organization_id)):
        raise PermissionDenied("Feature flag replication isn't available for this organization yet.")
    blockers = replication_blockers(save.filters, used_by_experiment=flag is not None and flag_used_by_experiment(flag))
    if blockers:
        raise ValidationError({"replicate_to": blockers})

    links = {
        link.target_team_id: link.target_team
        for link in FeatureFlagReplicationLink.objects.unscoped()
        .filter(team_id=team.pk, target_team_id__in=target_ids)
        .select_related("target_team__organization")
    }
    current = {row.target_team_id for row in existing_rows}
    added: dict[int, int | None] = {}
    for target_id in target_ids:
        if target_id in current:
            continue
        target = links.get(target_id)
        if target is None:
            raise ValidationError(
                {
                    "replicate_to": (
                        f"Project {target_id} doesn't receive flags from this project. "
                        "Link it in the project settings first."
                    )
                }
            )
        if save.reachable_project_ids is not None and target_id not in save.reachable_project_ids:
            raise PermissionDenied(f"Your API key can't access {target.name}.")
        if approval_policy_covers_flags(target):
            raise ValidationError({"replicate_to": approval_policy_error(target)})
        existing = FeatureFlag.objects.filter(team=target, key=save.key).first()
        if existing is None:
            if not can_create_flags(team=target, user=user):
                raise PermissionDenied(f"You can't create flags in {target.name}.")
            added[target_id] = None
            continue
        if not save.take_over_existing_flags:
            raise ValidationError(
                {
                    "replicate_to": (
                        f"A flag with this key already exists in {target.name}. "
                        "Review what changes there and confirm to take it over."
                    )
                },
                code=TAKE_OVER_REQUIRED_CODE,
            )
        if not can_edit_flag(existing, team=target, user=user):
            raise PermissionDenied(f"You can't edit this flag in {target.name}.")
        if (
            existing.replica_of_id is not None
            or FeatureFlagReplica.objects.unscoped().filter(replica_flag_id=existing.pk).exists()
        ):
            raise ValidationError(
                {"replicate_to": f"The flag in {target.name} already replicates another flag. Detach it there first."}
            )
        existing_blockers = replica_blockers(existing)
        if existing_blockers:
            raise ValidationError({"replicate_to": f"The flag in {target.name}: {existing_blockers[0]}"})
        added[target_id] = existing.pk
    return added


def _ordered_parts(parts: Iterable[str]) -> list[str]:
    chosen = set(parts)
    return [part.value for part in FeatureFlagReplicatedPart if part in chosen]


def replicated_parts_of(flag: FeatureFlag) -> list[str]:
    """The parts that the replicas of ``flag`` keep in sync. Every replica of a flag has the same ones."""
    row = FeatureFlagReplica.objects.unscoped().filter(source_flag_id=flag.pk).order_by("id").first()
    return _ordered_parts(row.replicated_parts if row is not None else ALL_REPLICATED_PARTS)


def _definition(
    key: str, name: str | None, bucketing_identifier: str | None, filters: Mapping[str, Any], parts: Collection[str]
) -> dict:
    return replicated_definition(
        key=key, name=name, bucketing_identifier=bucketing_identifier, filters=filters, parts=parts
    )


def _validate_source_edit(
    flag: FeatureFlag, save: SourceSave, *, user: User, attached: list[FeatureFlagReplica], parts: Collection[str]
) -> None:
    if save.key != flag.key:
        raise ValidationError({"key": "A flag that replicates to other projects can't be renamed."})
    blockers = replication_blockers(save.filters, used_by_experiment=flag_used_by_experiment(flag))
    if blockers:
        raise ValidationError(
            {"filters": [f"{blocker} This flag replicates to other projects." for blocker in blockers]}
        )
    parts_before = {part for row in attached for part in row.replicated_parts}
    before = _definition(flag.key, flag.name, flag.bucketing_identifier, flag.v1_filters(), parts_before)
    after = _definition(save.key, save.name, save.bucketing_identifier, save.filters, parts)
    if before == after and save.is_remote_configuration == flag.is_remote_configuration:
        return
    check_targets_writable(attached, user=user, reachable_project_ids=save.reachable_project_ids)


def check_targets_writable(
    rows: list[FeatureFlagReplica], *, user: User, reachable_project_ids: frozenset[int] | None
) -> None:
    """Raise PermissionDenied unless the user and their credential can write the replica in each target."""
    for row in rows:
        target = row.target_team
        if reachable_project_ids is not None and target.pk not in reachable_project_ids:
            raise PermissionDenied(f"This flag replicates to {target.name}, and your API key can't access it.")
        allowed = (
            can_edit_flag(row.replica_flag, team=target, user=user)
            if row.replica_flag is not None
            else can_create_flags(team=target, user=user)
        )
        if not allowed:
            raise PermissionDenied(
                f"This flag replicates to {target.name}, and you can't edit it there. "
                "You can still turn it on or off and change its rollout here."
            )


def _condition_ids(flag: FeatureFlag | None, save: SourceSave) -> list[str]:
    groups = save.filters.get("groups") or []
    if flag is None or flag.condition_ids is None:
        return [new_condition_id() for _ in groups]
    try:
        return assign_condition_ids(
            groups,
            stored_groups=flag.conditions,
            stored_ids=flag.condition_ids,
            sent_ids=save.condition_ids,
        )
    except AmbiguousConditionsError as error:
        raise ValidationError({"filters": str(error)}) from error
    except ValueError as error:
        raise ValidationError({"condition_ids": str(error)}) from error


def replica_edit_message(flag: FeatureFlag) -> str:
    source = (
        FeatureFlag.objects_including_soft_deleted.filter(pk=flag.replica_of_id).select_related("team").first()
        if flag.replica_of_id is not None
        else None
    )
    origin = f"`{source.key}` in {source.team.name}" if source is not None else "another project"
    return (
        f"This flag is replicated from {origin}. If you edit it here, replication to this project stops, and later "
        "changes there won't reach it. Send stop_replication: true to edit it anyway. Turning it on or off, "
        "changing rollout percentages and editing the parts that each project keeps don't stop the replication."
    )


def _comparable_filters(filters: Mapping[str, Any], stored: Mapping[str, Any]) -> dict[str, Any]:
    """Filters in the shape a comparison with the stored ones needs. A form sends encrypted payloads back redacted,
    and an empty payloads object where the stored filters have none."""
    stored_payloads = stored.get("payloads") or {}
    payloads = {
        key: stored_payloads.get(key, value) if value == REDACTED_PAYLOAD_VALUE else value
        for key, value in (filters.get("payloads") or {}).items()
    }
    return {**filters, "payloads": payloads}


def _parts_of_replica(flag: FeatureFlag) -> list[str]:
    row = FeatureFlagReplica.objects.unscoped().filter(replica_flag_id=flag.pk).first()
    return _ordered_parts(row.replicated_parts if row is not None else ALL_REPLICATED_PARTS)


def _plan_replica_save(flag: FeatureFlag, save: SourceSave) -> SourceSavePlan:
    if save.replicate_to:
        raise ValidationError({"replicate_to": "A replica can't replicate to other projects."})
    # An edit to a part that the replica doesn't sync keeps it attached.
    parts = _parts_of_replica(flag)
    stored = flag.v1_filters()
    before = _definition(flag.key, flag.name, flag.bucketing_identifier, _comparable_filters(stored, stored), parts)
    after = _definition(
        save.key, save.name, save.bucketing_identifier, _comparable_filters(save.filters, stored), parts
    )
    if before != after and not save.deleted:
        if not save.stop_replication:
            raise Conflict(replica_edit_message(flag), code=STOP_REPLICATION_REQUIRED_CODE)
        return SourceSavePlan(detach_replica=True)
    # On/off and rollout edits keep the replica attached. Its IDs stay on its own conditions, so the next sync
    # keeps each rollout on its condition. A replica attached again has no IDs until its next sync matches them.
    if flag.condition_ids is None:
        return SourceSavePlan()
    return SourceSavePlan(condition_ids=_condition_ids(flag, save))


def plan_source_save(flag: FeatureFlag | None, save: SourceSave, *, team: Team, user: User | None) -> SourceSavePlan:
    """Check a save of ``flag`` (None for a new flag) against the replication rules."""
    if flag is not None and flag.replica_of_id is not None:
        return _plan_replica_save(flag, save)
    existing_rows = _rows(flag)
    if save.deleted:
        # The replicas of a deleted source become normal flags.
        return SourceSavePlan(removed=[row.pk for row in existing_rows])
    attached = [row for row in existing_rows if row.status != FeatureFlagReplica.Status.DETACHED]
    stored_parts = _ordered_parts(existing_rows[0].replicated_parts) if existing_rows else None
    parts = (
        _ordered_parts(save.replicated_parts)
        if save.replicated_parts is not None
        else stored_parts or _ordered_parts(ALL_REPLICATED_PARTS)
    )

    added: dict[int, int | None] = {}
    if save.replicate_to:
        if user is None:
            raise PermissionDenied("Only a person can choose the projects a flag replicates to.")
        added = _validate_new_targets(
            flag, save, team=team, user=user, target_ids=save.replicate_to, existing_rows=existing_rows
        )
    if flag is not None and attached and user is not None:
        _validate_source_edit(flag, save, user=user, attached=attached, parts=parts)

    removed = (
        [row.pk for row in existing_rows if row.target_team_id not in set(save.replicate_to)]
        if save.replicate_to is not None
        else []
    )
    if not added and all(row.pk in removed for row in existing_rows):
        return SourceSavePlan(removed=removed)
    return SourceSavePlan(
        added=added,
        removed=removed,
        condition_ids=_condition_ids(flag, save),
        replicated_parts=parts if added or parts != stored_parts else None,
    )


def apply_source_save(flag: FeatureFlag, plan: SourceSavePlan, *, user: User | None) -> list[int]:
    """Store the projects a saved flag replicates to, and the parts they keep in sync. Returns the rows to sync after
    the commit: the new ones, and the attached ones that sync other parts now."""
    if plan.detach_replica:
        detach_replica(flag.pk, user=user)
        return []
    parts = plan.replicated_parts if plan.replicated_parts is not None else _ordered_parts(ALL_REPLICATED_PARTS)
    try:
        with transaction.atomic():
            if plan.removed:
                detach_rows(plan.removed)
            changed: list[int] = []
            if plan.replicated_parts is not None:
                rows = (
                    FeatureFlagReplica.objects.unscoped().filter(source_flag_id=flag.pk).exclude(replicated_parts=parts)
                )
                changed = list(
                    rows.exclude(status=FeatureFlagReplica.Status.DETACHED).values_list("id", flat=True).order_by("id")
                )
                rows.update(replicated_parts=parts)
            new_rows = [
                FeatureFlagReplica.objects.unscoped().create(
                    team_id=flag.team_id,
                    source_flag=flag,
                    target_team_id=target_id,
                    replica_flag_id=existing_flag_id,
                    acting_user=user,
                    replicated_parts=parts,
                )
                for target_id, existing_flag_id in plan.added.items()
            ]
    except IntegrityError as error:
        # Another save added the same project at the same time.
        raise ValidationError(
            {"replicate_to": "These projects changed meanwhile. Reload the flag and try again."}
        ) from error
    return changed + [row.pk for row in new_rows]
