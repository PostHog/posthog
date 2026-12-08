"""Writes a source flag's replicated fields into its replicas.

The sync runs after the source's save commits, in a Celery task, one target at a time. A failure in one project
doesn't stop the others and doesn't undo the save of the source. Each attempt locks the replica row, checks again
that the acting person can write the flag in the target, and writes it through the flag serializer, so validation,
the flags cache and the activity log work as for any other edit.

The write runs inside the transaction that holds the row lock. The facade asks callers to run gated writes outside
a transaction, because a rollback removes the pending change request. Here that rollback is wanted: a target where
an approval policy covers flag changes is refused before the write, and if a policy appears in the meantime, the
gate raises, the change request rolls back with the write, and the target shows as failed.
"""

from collections.abc import Collection, Sequence

from django.db import transaction
from django.utils import timezone

import structlog
from rest_framework.exceptions import ValidationError as DRFValidationError

from posthog.exceptions import first_error_message
from posthog.exceptions_capture import capture_exception
from posthog.models import User
from posthog.models.activity_logging.activity_log import Trigger

from products.approvals.backend.exceptions import ApprovalRequired
from products.authorization.backend.facade import api as authorization
from products.feature_flags.backend.facade.enums import FeatureFlagReplicaStatus, FeatureFlagReplicatedPart
from products.feature_flags.backend.flag_copy import write_flag_to_project
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink
from products.feature_flags.backend.replication.access import (
    approval_policy_covers_flags,
    approval_policy_error,
    can_create_flags,
    can_edit_flag,
    replica_blockers,
)
from products.feature_flags.backend.replication.blockers import flag_replication_blockers
from products.feature_flags.backend.replication.conditions import replicated_definition
from products.feature_flags.backend.replication.links import REPLICATION_UNAVAILABLE_ERROR, replication_enabled
from products.feature_flags.backend.replication.replica_data import replicated_flag_data

logger = structlog.get_logger(__name__)

# pinned: activity log job type, the frontend flag activity describer reads it
REPLICATED_JOB_TYPE = "feature_flag_replicated"
RETRIES_EXHAUSTED_ERROR = "The sync failed. Use Sync now to try again."


class ReplicationError(Exception):
    """Why the sync can't write one target. The flag page shows the message on that target."""


def _check_target(row: FeatureFlagReplica, user: User | None) -> FeatureFlag | None:
    """Raise ReplicationError when the sync can't write this target. Returns the replica flag, if there is one."""
    source = row.source_flag
    target = row.target_team
    if not FeatureFlagReplicationLink.objects.unscoped().filter(team_id=row.team_id, target_team_id=target.pk).exists():
        raise ReplicationError(f"{target.name} no longer receives flags from this project.")
    if user is None or not user.is_active:
        raise ReplicationError("Nobody can sync this project. Save the flag or use Sync now to sync it as yourself.")
    if not replication_enabled(user, str(target.organization_id)):
        raise ReplicationError(REPLICATION_UNAVAILABLE_ERROR)
    blockers = flag_replication_blockers(source)
    if blockers:
        raise ReplicationError(blockers[0])
    if approval_policy_covers_flags(target):
        raise ReplicationError(approval_policy_error(target))

    replica = None
    if row.replica_flag_id is not None:
        # Locked and read again: the sync keeps the rollout of this flag, so an edit of it that commits after the
        # row was read must not be lost.
        replica = FeatureFlag.objects_including_soft_deleted.select_for_update().get(pk=row.replica_flag_id)
    if replica is not None and replica.deleted:
        raise ReplicationError(f"The flag was deleted in {target.name}.")
    if replica is None:
        if FeatureFlag.objects.filter(team=target, key=source.key).exists():
            raise ReplicationError(
                f"A flag with this key already exists in {target.name}. Remove the project, save, and add it "
                "again to take that flag over."
            )
        if not can_create_flags(team=target, user=user):
            raise ReplicationError(f"You can't create flags in {target.name}.")
        return None
    if not can_edit_flag(replica, team=target, user=user):
        raise ReplicationError(f"You can't edit this flag in {target.name}.")
    blockers = replica_blockers(replica)
    if blockers:
        raise ReplicationError(f"The flag in {target.name}: {blockers[0]}")
    return replica


def _is_current(replica: FeatureFlag, source: FeatureFlag, condition_ids: list[str], *, parts: Collection[str]) -> bool:
    # Encrypted payloads differ in ciphertext even when they match, so those replicas are always written.
    if (source.has_encrypted_payloads and FeatureFlagReplicatedPart.PAYLOADS in parts) or (
        replica.replica_of_id != source.pk
    ):
        return False

    def definition(flag: FeatureFlag, ids: list[str] | None) -> dict:
        return replicated_definition(
            key=flag.key,
            name=flag.name,
            bucketing_identifier=flag.bucketing_identifier,
            filters=flag.v1_filters(),
            parts=parts,
            condition_ids=ids,
            is_remote_configuration=flag.is_remote_configuration,
        )

    return definition(replica, replica.condition_ids) == definition(source, condition_ids)


def _write_replica(row: FeatureFlagReplica, user: User | None) -> FeatureFlag:
    replica = _check_target(row, user)
    source = row.source_flag
    data, condition_ids = replicated_flag_data(source, replica, parts=row.replicated_parts)
    if replica is not None and _is_current(replica, source, condition_ids, parts=row.replicated_parts):
        return replica
    if replica is not None:
        replica._activity_trigger = Trigger(
            job_type=REPLICATED_JOB_TYPE,
            job_id=str(row.pk),
            payload={"source_flag_id": source.pk, "source_flag_key": source.key, "source_project_id": source.team_id},
        )
    try:
        saved = write_flag_to_project(replica, data, team=row.target_team, user=user, replication_sync=True)
    except DRFValidationError as error:
        raise ReplicationError(first_error_message(error) or "The flag in that project failed validation.") from error
    except ApprovalRequired as error:
        raise ReplicationError(approval_policy_error(row.target_team)) from error
    # Not serializer fields: the replica's link to its source and its condition IDs are internal.
    FeatureFlag.objects_including_soft_deleted.filter(pk=saved.pk).update(
        replica_of=source, condition_ids=condition_ids
    )
    return saved


def sync_replica(replica_id: int) -> None:
    """Sync one target, and store the result on its row."""
    with transaction.atomic():
        # nosemgrep: idor-lookup-without-team (the sync task reads the row it was given, across projects)
        if not list(FeatureFlagReplica.objects.unscoped().select_for_update().filter(pk=replica_id).values("pk")):
            return None
        # Loaded after the lock: a locking query that waited returns the joined rows as they were before the wait,
        # so a replica that another sync just created would read as missing.
        row = (
            # nosemgrep: idor-lookup-without-team (the sync task reads the row it was given, across projects)
            FeatureFlagReplica.objects.unscoped()
            .select_related("source_flag", "target_team__organization", "acting_user")
            .filter(pk=replica_id)
            .first()
        )
        if row is None or row.status == FeatureFlagReplicaStatus.DETACHED or row.source_flag.deleted:
            return
        try:
            # A savepoint, so a failed write rolls back alone and the failure can still be stored.
            with transaction.atomic():
                saved = _write_replica(row, row.acting_user)
        except ReplicationError as error:
            row.status = FeatureFlagReplicaStatus.FAILED
            row.last_error = str(error)
            row.save(update_fields=["status", "last_error", "updated_at"])
            return
        row.replica_flag = saved
        row.status = FeatureFlagReplicaStatus.SYNCED
        row.last_error = None
        row.last_synced_version = row.source_flag.version
        row.last_synced_at = timezone.now()
        row.save(
            update_fields=[
                "replica_flag",
                "status",
                "last_error",
                "last_synced_version",
                "last_synced_at",
                "updated_at",
            ]
        )


def attached_replica_ids(source_flag_id: int) -> list[int]:
    return list(
        FeatureFlagReplica.objects.unscoped()
        .filter(source_flag_id=source_flag_id)
        .exclude(status=FeatureFlagReplicaStatus.DETACHED)
        .order_by("id")
        .values_list("id", flat=True)
    )


def sync_replicas(
    source_flag_id: int,
    *,
    acting_user_id: int | None = None,
    replica_ids: Sequence[int] | None = None,
    final_attempt: bool = False,
) -> list[int]:
    """Sync the attached targets of a source, or only ``replica_ids``. Returns the rows to retry."""
    if acting_user_id is not None:
        # The sync acts as the person who last changed the source.
        FeatureFlagReplica.objects.unscoped().filter(source_flag_id=source_flag_id).exclude(
            status=FeatureFlagReplicaStatus.DETACHED
        ).update(acting_user_id=acting_user_id)
    retry: list[int] = []
    # Outside a request, so the access checks of every target share one cache of the user's rules.
    with authorization.authorization_session():
        for replica_id in replica_ids if replica_ids is not None else attached_replica_ids(source_flag_id):
            try:
                sync_replica(replica_id)
            except Exception as error:
                capture_exception(error, {"source_flag_id": source_flag_id, "replica_id": replica_id})
                if final_attempt:
                    # nosemgrep: idor-lookup-without-team (the sync task reads the row it was given, across projects)
                    FeatureFlagReplica.objects.unscoped().filter(pk=replica_id).exclude(
                        status=FeatureFlagReplicaStatus.DETACHED
                    ).update(status=FeatureFlagReplicaStatus.FAILED, last_error=RETRIES_EXHAUSTED_ERROR)
                else:
                    retry.append(replica_id)
    return retry
