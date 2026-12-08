"""The replicas of a flag: which parts they keep in sync, queueing their sync, and ending the replication to a
project."""

from collections.abc import Collection, Sequence

from django.db import transaction

from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica
from products.feature_flags.backend.replication.conditions import ALL_REPLICATED_PARTS, ordered_parts


def replicated_parts_of(flag: FeatureFlag) -> list[str]:
    """The parts that the replicas of ``flag`` keep in sync. Every replica of a flag has the same ones."""
    row = FeatureFlagReplica.objects.unscoped().filter(source_flag_id=flag.pk).order_by("id").first()
    return ordered_parts(row.replicated_parts if row is not None else ALL_REPLICATED_PARTS)


def enqueue_sync(flag_id: int, *, acting_user_id: int | None = None, replica_ids: list[int] | None = None) -> None:
    """Sync the replicas of a source once the current transaction commits."""
    from products.feature_flags.backend.tasks import (
        sync_feature_flag_replicas,  # noqa: PLC0415 — the task module loads the flag API, which imports this module
    )

    transaction.on_commit(
        lambda: sync_feature_flag_replicas.delay(flag_id, acting_user_id=acting_user_id, replica_ids=replica_ids)
    )


def _lock_flags(flag_ids: Collection[int]) -> None:
    list(
        FeatureFlag.objects_including_soft_deleted.filter(pk__in=list(flag_ids))
        .order_by("pk")
        .select_for_update()
        .values_list("pk", flat=True)
    )


def release_sources_without_targets(source_flag_ids: Collection[int]) -> None:
    """Clear the condition IDs of the sources that have no target left, so they stop replicating."""
    if not source_flag_ids:
        return
    with transaction.atomic():
        # Under the lock, so a save that adds a target to one of them meanwhile keeps its condition IDs.
        _lock_flags(source_flag_ids)
        remaining = set(
            FeatureFlagReplica.objects.unscoped()
            .filter(source_flag_id__in=list(source_flag_ids))
            .values_list("source_flag_id", flat=True)
        )
        FeatureFlag.objects_including_soft_deleted.filter(pk__in=set(source_flag_ids) - remaining).update(
            condition_ids=None
        )


def detach_rows(row_ids: Sequence[int], *, release_sources: bool = True) -> list[int]:
    """Remove projects from a flag's replication. Their replicas become normal flags, and nothing is deleted.

    Returns the source flags of the rows. With ``release_sources`` False, the caller must call
    ``release_sources_without_targets`` on them after its transaction commits."""
    with transaction.atomic():
        source_ids = sorted(
            # nosemgrep: idor-lookup-without-team (row ids come from the replication rows of one flag, never from a request)
            set(FeatureFlagReplica.objects.unscoped().filter(pk__in=row_ids).values_list("source_flag_id", flat=True))
        )
        if release_sources:
            # A save of a source locks the source flag and then its rows, so this locks them in the same order.
            _lock_flags(source_ids)
        # The lock waits for a sync that is creating a replica for one of these rows, so its new replica flag is
        # detached too and isn't left marked as a replica with no row.
        # nosemgrep: idor-lookup-without-team (row ids come from the replication rows of one flag, never from a request)
        rows = list(FeatureFlagReplica.objects.unscoped().filter(pk__in=row_ids).order_by("pk").select_for_update())
        replica_flag_ids = [row.replica_flag_id for row in rows if row.replica_flag_id is not None]
        FeatureFlag.objects_including_soft_deleted.filter(pk__in=replica_flag_ids).update(
            replica_of=None, condition_ids=None
        )
        FeatureFlagReplica.objects.unscoped().filter(pk__in=row_ids).delete()  # nosemgrep: idor-lookup-without-team
        if release_sources:
            release_sources_without_targets(source_ids)
    return source_ids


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
