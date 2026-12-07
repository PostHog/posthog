"""Ending the replication of a flag to a project."""

from collections.abc import Collection, Sequence

from django.db import transaction

from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica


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


def detach_replicas_of_sources(source_flag_ids: Collection[int]) -> None:
    """Turn every replica of these source flags into a normal flag, for example when the sources are deleted."""
    if not source_flag_ids:
        return
    detach_rows(
        list(
            FeatureFlagReplica.objects.unscoped()
            .filter(source_flag_id__in=list(source_flag_ids))
            .values_list("id", flat=True)
        )
    )
