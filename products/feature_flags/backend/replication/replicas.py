"""Ending the replication of a flag to a project."""

from collections.abc import Iterable, Sequence

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from rest_framework.exceptions import ValidationError

from posthog.models import User
from posthog.models.activity_logging.activity_log import Detail, Trigger, log_activity

from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink

# pinned: activity log job type, the frontend flag activity describer reads it
REPLICATION_STOPPED_JOB_TYPE = "feature_flag_replication_stopped"


def detach_rows(row_ids: Sequence[int]) -> None:
    """Remove projects from a flag's replication. Their replicas become normal flags, and nothing is deleted."""
    with transaction.atomic():
        # The lock waits for a sync that is creating a replica for one of these rows, so its new replica flag is
        # detached too and isn't left marked as a replica with no row.
        # nosemgrep: idor-lookup-without-team (row ids come from the replication rows of one flag, never from a request)
        rows = list(FeatureFlagReplica.objects.unscoped().filter(pk__in=row_ids).order_by("pk").select_for_update())
        replica_flag_ids = [row.replica_flag_id for row in rows if row.replica_flag_id is not None]
        FeatureFlag.objects_including_soft_deleted.filter(pk__in=replica_flag_ids).update(
            replica_of=None, condition_ids=None
        )
        FeatureFlagReplica.objects.unscoped().filter(pk__in=row_ids).delete()  # nosemgrep: idor-lookup-without-team
        remaining_sources = set(
            FeatureFlagReplica.objects.unscoped()
            .filter(source_flag_id__in={row.source_flag_id for row in rows})
            .values_list("source_flag_id", flat=True)
        )
        # A source left without targets stops replicating, so it no longer needs condition IDs.
        FeatureFlag.objects_including_soft_deleted.filter(
            pk__in={row.source_flag_id for row in rows} - remaining_sources
        ).update(condition_ids=None)


def detach_replica(replica_flag_id: int, *, user: User | None, was_impersonated: bool = False) -> None:
    """Mark the replication to this replica detached, after an edit in its project, and log it on both flags.

    The replica row stays, so the source shows who detached it and when, and can replicate to it again.
    """
    row = (
        FeatureFlagReplica.objects.unscoped()
        .select_related("source_flag__team", "target_team", "replica_flag")
        .filter(replica_flag_id=replica_flag_id)
        .exclude(status=FeatureFlagReplica.Status.DETACHED)
        .first()
    )
    if row is None:
        return
    row.status = FeatureFlagReplica.Status.DETACHED
    row.detached_by = user
    row.detached_at = timezone.now()
    row.save(update_fields=["status", "detached_by", "detached_at", "updated_at"])
    source = row.source_flag
    trigger = Trigger(
        job_type=REPLICATION_STOPPED_JOB_TYPE,
        job_id=str(row.pk),
        payload={
            "source_flag_id": source.pk,
            "source_flag_key": source.key,
            "source_project_id": source.team_id,
            "source_project_name": source.team.name,
            "replica_flag_id": replica_flag_id,
            "replica_project_id": row.target_team_id,
            "replica_project_name": row.target_team.name,
        },
    )
    for flag_id, team in ((source.pk, source.team), (replica_flag_id, row.target_team)):
        log_activity(
            organization_id=team.organization_id,
            team_id=team.pk,
            user=user,
            was_impersonated=was_impersonated,
            item_id=flag_id,
            scope="FeatureFlag",
            activity="updated",
            detail=Detail(name=source.key, changes=[], trigger=trigger),
            # The trigger says what happened, so the entry has no field changes and must still be saved.
            force_save=True,
        )


def reattach_replica(source_flag_id: int, target_team_id: int, *, user: User) -> int | None:
    """Start replicating again to a detached replica. Returns the row to sync, or None when there is none.

    The next sync overwrites the replica with the source, and only its conditions identical to the source's keep
    their rollout.
    """
    row = (
        FeatureFlagReplica.objects.unscoped()
        .select_related("replica_flag")
        .filter(source_flag_id=source_flag_id, target_team_id=target_team_id, status=FeatureFlagReplica.Status.DETACHED)
        .first()
    )
    if row is None:
        return None
    if (
        not FeatureFlagReplicationLink.objects.unscoped()
        .filter(team_id=row.team_id, target_team_id=target_team_id)
        .exists()
    ):
        raise ValidationError("That project no longer receives flags from this project.")
    if row.replica_flag is None or row.replica_flag.deleted:
        raise ValidationError("The flag in that project was deleted.")
    row.status = FeatureFlagReplica.Status.PENDING
    row.acting_user = user
    row.detached_by = None
    row.detached_at = None
    row.save(update_fields=["status", "acting_user", "detached_by", "detached_at", "updated_at"])
    if row.replica_flag_id is not None:
        # No condition IDs, so the sync matches the replica's conditions to the source's by their content.
        FeatureFlag.objects_including_soft_deleted.filter(pk=row.replica_flag_id).update(
            replica_of_id=source_flag_id, condition_ids=None
        )
    return row.pk


def lock_replication_of_replica(replica_flag_id: int) -> None:
    """Lock the replication row of a replica for the current transaction."""
    list(FeatureFlagReplica.objects.unscoped().select_for_update().filter(replica_flag_id=replica_flag_id).values("id"))


def end_replication_of_deleted_flags(flag_ids: Iterable[int]) -> None:
    """End the replication of deleted flags. The replicas of a deleted source and the other copies of a deleted
    replica become normal flags. Every path that deletes a flag calls it, including the batched delete, which skips
    model signals."""
    flag_ids = list(flag_ids)
    if not flag_ids:
        return
    detach_rows(
        list(
            FeatureFlagReplica.objects.unscoped()
            .filter(Q(source_flag_id__in=flag_ids) | Q(replica_flag_id__in=flag_ids))
            .values_list("id", flat=True)
        )
    )
