"""Saves of a flag that replicates, or that a save makes replicate: which projects it replicates to, and the rules
for editing a source.

The flag serializer plans the save while it validates, so a save that breaks a rule fails before it writes anything,
on every way of changing a flag (the UI, the API, a copy over it, a scheduled change). It applies the plan after the
save.
"""

from collections.abc import Collection, Iterable, Sequence
from typing import Any

from django.db import IntegrityError, transaction

from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.models import Team, User

from products.feature_flags.backend.encrypted_flag_payloads import REDACTED_PAYLOAD_VALUE
from products.feature_flags.backend.facade.enums import FeatureFlagReplicatedPart
from products.feature_flags.backend.facade.replication_contracts import SourceSave, SourceSavePlan
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink
from products.feature_flags.backend.replication.access import (
    approval_policy_covers_flags,
    approval_policy_error,
    can_access_project,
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
from products.feature_flags.backend.replication.links import REPLICATION_UNAVAILABLE_ERROR, replication_enabled
from products.feature_flags.backend.replication.replica_data import readable_filters
from products.feature_flags.backend.replication.replicas import detach_rows

# The error code a client reads to offer the take over of an existing flag.
TAKE_OVER_REQUIRED_CODE = "replication_take_over_required"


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
        raise PermissionDenied(REPLICATION_UNAVAILABLE_ERROR)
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
    for target_id in dict.fromkeys(target_ids):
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
        # Before anything that reads the target, so a project the caller can't see doesn't reveal its name, its
        # approval policies or whether it has a flag with this key.
        if (
            save.reachable_project_ids is not None and target_id not in save.reachable_project_ids
        ) or not can_access_project(target, user):
            raise PermissionDenied(f"You can't access project {target_id}.")
        if approval_policy_covers_flags(target):
            raise ValidationError({"replicate_to": approval_policy_error(target)})
        existing = FeatureFlag.objects.filter(team=target, key=save.key).first()
        if existing is None:
            if not can_create_flags(team=target, user=user):
                raise PermissionDenied(f"You can't create flags in {target.name}.")
            added[target_id] = None
            continue
        if not can_edit_flag(existing, team=target, user=user):
            raise PermissionDenied(f"You can't edit this flag in {target.name}.")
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


def _filters_as_saved(flag: FeatureFlag, filters: dict[str, Any]) -> dict[str, Any]:
    """``filters`` of a save of an encrypted flag, with each payload in the plain text the save keeps.

    A save keeps the stored payload for a key that it sends as the redacted placeholder or as the stored ciphertext,
    so those compare as that payload and not as a change."""
    payloads = filters.get("payloads")
    if not flag.has_encrypted_payloads or not isinstance(payloads, dict):
        return filters
    stored = flag.v1_filters().get("payloads") or {}
    readable = readable_filters(flag).get("payloads") or {}
    return {
        **filters,
        "payloads": {
            key: readable[key] if key in readable and value in (REDACTED_PAYLOAD_VALUE, stored.get(key)) else value
            for key, value in payloads.items()
        },
    }


def _validate_source_edit(
    flag: FeatureFlag,
    save: SourceSave,
    *,
    user: User | None,
    attached: list[FeatureFlagReplica],
    parts: Collection[str],
    condition_ids: list[str],
) -> None:
    if save.key != flag.key:
        raise ValidationError({"key": "A flag that replicates to other projects can't be renamed."})
    parts_before = {part for row in attached for part in row.replicated_parts}
    before = replicated_definition(
        key=flag.key,
        name=flag.name,
        bucketing_identifier=flag.bucketing_identifier,
        filters=readable_filters(flag),
        parts=parts_before,
        condition_ids=flag.condition_ids,
        is_remote_configuration=flag.is_remote_configuration,
    )
    after = replicated_definition(
        key=save.key,
        name=save.name,
        bucketing_identifier=save.bucketing_identifier,
        filters=_filters_as_saved(flag, save.filters),
        parts=parts,
        condition_ids=condition_ids,
        is_remote_configuration=save.is_remote_configuration,
    )
    # The sync writes the encryption setting of the source into each replica that takes its payloads.
    encryption_changes = (
        FeatureFlagReplicatedPart.PAYLOADS in parts and save.has_encrypted_payloads != flag.has_encrypted_payloads
    )
    if before == after and not encryption_changes:
        return
    # After the check above, so a source that got a blocker elsewhere, such as an experiment, can still change its
    # own on/off and rollout.
    blockers = replication_blockers(save.filters, used_by_experiment=flag_used_by_experiment(flag))
    if blockers:
        raise ValidationError(
            {"filters": [f"{blocker} This flag replicates to other projects." for blocker in blockers]}
        )
    if user is None:
        # The sync runs as the person who changed the source, so a change with nobody behind it can't reach the
        # replicas, and no access check could allow it.
        raise PermissionDenied("Only a person can change a flag that replicates to other projects.")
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


def plan_source_save(flag: FeatureFlag | None, save: SourceSave, *, team: Team, user: User | None) -> SourceSavePlan:
    """Check a save of ``flag`` (None for a new flag) against the replication rules."""
    if flag is not None and flag.replica_of_id is not None:
        if save.replicate_to:
            raise ValidationError({"replicate_to": "A replica can't replicate to other projects."})
        # Keep the replica's IDs on its own conditions, so the next sync keeps each rollout on its condition.
        return SourceSavePlan(condition_ids=_condition_ids(flag, save))
    existing_rows = _rows(flag)
    if save.deleted:
        # The replicas of a deleted source become normal flags.
        return SourceSavePlan(removed=[row.pk for row in existing_rows])
    attached = [row for row in existing_rows if row.status != FeatureFlagReplica.Status.DETACHED]
    stored_parts = _ordered_parts(existing_rows[0].replicated_parts) if existing_rows else None
    parts = (
        _ordered_parts(save.replicated_parts)
        if save.replicated_parts is not None
        else stored_parts
        if stored_parts is not None
        else _ordered_parts(ALL_REPLICATED_PARTS)
    )

    added: dict[int, int | None] = {}
    if save.replicate_to:
        if user is None:
            raise PermissionDenied("Only a person can choose the projects a flag replicates to.")
        added = _validate_new_targets(
            flag, save, team=team, user=user, target_ids=save.replicate_to, existing_rows=existing_rows
        )
    condition_ids: list[str] | None = None
    if flag is not None and attached:
        condition_ids = _condition_ids(flag, save)
        _validate_source_edit(flag, save, user=user, attached=attached, parts=parts, condition_ids=condition_ids)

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
        condition_ids=condition_ids if condition_ids is not None else _condition_ids(flag, save),
        replicated_parts=parts if added or parts != stored_parts else None,
    )


def apply_source_save(flag: FeatureFlag, plan: SourceSavePlan, *, user: User | None) -> list[int]:
    """Store the projects a saved flag replicates to, and the parts they keep in sync. Returns the rows to sync after
    the commit: the new ones, and the attached ones that sync other parts now."""
    parts = plan.replicated_parts if plan.replicated_parts is not None else _ordered_parts(ALL_REPLICATED_PARTS)
    try:
        with transaction.atomic():
            if plan.added:
                # Removing a link locks it first, so a link removed since the save was checked is missing here,
                # and a removal that starts now waits for this save and then detaches the rows it adds.
                linked = set(
                    FeatureFlagReplicationLink.objects.unscoped()
                    .select_for_update()
                    .filter(team_id=flag.team_id, target_team_id__in=list(plan.added))
                    .order_by("pk")
                    .values_list("target_team_id", flat=True)
                )
                if linked != set(plan.added):
                    raise ValidationError(
                        {"replicate_to": "These projects changed meanwhile. Reload the flag and try again."}
                    )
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
