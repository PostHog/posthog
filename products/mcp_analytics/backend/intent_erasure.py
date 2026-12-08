"""Project-wide erasure of derived MCP intent data.

The coordinator owns the write barrier, the durable erasure record and reopening. Physical drain and
purge live in providers owned by the layers that write the data; each registers itself with
``register_provider`` when its layer loads. Every provider is required: while one is not registered,
erasure stays pending and the project stays frozen.
"""

from collections.abc import Callable
from typing import Literal
from uuid import UUID, uuid5

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from posthog.clickhouse.cluster import ClickhouseCluster, Query, get_cluster
from posthog.clickhouse.workload import Workload
from posthog.models.deletion_targets import DeletionTarget, placement_for
from posthog.models.scoping import team_scope
from posthog.models.team.team import Team

from products.mcp_analytics.backend.facade.clickhouse_schema import (
    MCP_INTENT_ASSIGNMENTS_DATA_TABLE,
    MCP_INTENT_ASSIGNMENTS_DISTRIBUTED_TABLE,
)
from products.mcp_analytics.backend.facade.contracts import (
    IntentErasure,
    IntentErasurePending,
    IntentInvalidationConflict,
)
from products.mcp_analytics.backend.intent_topics.invalidation import _freeze, _locked_barrier
from products.mcp_analytics.backend.models import (
    MCPIntentClusteringRun,
    MCPIntentClusterSnapshot,
    MCPIntentEmbeddingCache,
    MCPIntentErasure,
    MCPIntentTopic,
    MCPSession,
)

ASSIGNMENTS = DeletionTarget(
    data_table=MCP_INTENT_ASSIGNMENTS_DATA_TABLE,
    read_table=MCP_INTENT_ASSIGNMENTS_DISTRIBUTED_TABLE,
    optional=True,
)

# Erasure decisions read rows that this module or a failed earlier attempt just wrote, such as
# verify_sources. A read replica can lag behind those writes, so every read here uses the writer.
_WRITER_DB = "default"

ProviderKind = Literal["writers_drained", "storage_purge", "rollups_purge"]
Provider = Callable[..., None]

# Each kind is owned by the layer that writes the data it covers.
_PROVIDERS: dict[ProviderKind, Provider] = {}


def _erasure_cluster() -> ClickhouseCluster:
    # Host discovery reads clusterAllReplicas. A profile that skips unavailable shards would drop an
    # unreachable replica from the cluster, and the survivor check would then pass without reading it.
    return get_cluster(client_settings={"skip_unavailable_shards": "0"})


def register_provider(kind: ProviderKind, provider: Provider) -> None:
    _PROVIDERS[kind] = provider


def _handle(operation: MCPIntentErasure) -> IntentErasure:
    return IntentErasure(
        project_id=operation.team_id,
        invalidation_id=operation.pk,
        source_team_ids=tuple(operation.source_team_ids),
        verify_sources=operation.verify_sources,
        completed=operation.completed_at is not None,
    )


def _run_purge(kind: ProviderKind, *, erasure: IntentErasure, cluster: ClickhouseCluster) -> None:
    # has_state reads only the stores this layer owns, not the embeddings or caches a provider owns, so an
    # empty probe cannot excuse a missing provider.
    provider = _PROVIDERS.get(kind)
    if provider is None:
        raise IntentErasurePending(f"The {kind} provider cannot purge in this layer")
    provider(erasure=erasure, cluster=cluster)


def _assert_writers_drained(*, erasure: IntentErasure, cluster: ClickhouseCluster) -> None:
    # Legacy writers read source intents and write copies later without consulting the barrier, so empty
    # stores prove nothing about them. Drain proof is required even when no derived data exists yet.
    provider = _PROVIDERS.get("writers_drained")
    if provider is None:
        raise IntentErasurePending("Intent writer drain cannot be proved in this layer")
    provider(erasure=erasure, cluster=cluster)


def _pg_state_exists(team_id: int) -> bool:
    with team_scope(team_id, canonical=True):
        return (
            MCPIntentClusteringRun.objects.using(_WRITER_DB).filter(team_id=team_id).exists()
            or MCPIntentTopic.objects.using(_WRITER_DB).filter(team_id=team_id).exists()
            # Sessions exist for ordinary MCP traffic; only the copied intent text is derived data.
            or MCPSession.objects.using(_WRITER_DB)
            .filter(team_id=team_id)
            .exclude(intent__isnull=True)
            .exclude(intent="")
            .exists()
            or MCPIntentClusterSnapshot.objects.using(_WRITER_DB)
            .filter(team_id=team_id)
            .exclude(clusters={}, error_message="")
            .exists()
            or MCPIntentEmbeddingCache.objects.using(_WRITER_DB).filter(team_id=team_id).exists()
        )


def _replica_rows_exist(target: DeletionTarget, *, cluster: ClickhouseCluster, where: str, params: dict) -> bool:
    placement = placement_for(cluster, target)
    if placement is None:
        return False
    query = Query(
        f"SELECT 1 FROM {settings.CLICKHOUSE_DATABASE}.{target.data_table} WHERE {where} LIMIT 1",
        params,
        # A scan that stops at a read or time limit returns no rows. Throwing keeps the erasure pending instead.
        settings={"read_overflow_mode": "throw", "timeout_overflow_mode": "throw"},
    )
    # The cluster workload selector filters hosts; proof must include online and offline replicas.
    results = placement.cluster.map_hosts_by_role(
        query, placement.cluster.shard_role, workload=Workload.DEFAULT
    ).result()
    if not results:
        raise IntentErasurePending(f"No replica could verify {target.data_table}")
    return any(results.values())


def has_state(*, erasure: IntentErasure, cluster: ClickhouseCluster) -> bool:
    """Read-only probe for derived intent data in the stores this layer owns. Never a drain proof.

    Document embeddings belong to the pipeline layer, whose storage provider purges and verifies them.
    """
    if any(_pg_state_exists(team_id) for team_id in erasure.source_team_ids):
        return True
    return _replica_rows_exist(
        ASSIGNMENTS, cluster=cluster, where="team_id IN %(team_ids)s", params={"team_ids": erasure.source_team_ids}
    )


def prepare(
    *,
    source_team_id: int,
    invalidation_id: UUID,
    scope_fingerprint: str,
    operation_kind: Literal["request", "deletes_job"],
) -> IntentErasure:
    # Retries match on the fingerprint, so an empty one would let two different deletions share a token.
    if not scope_fingerprint:
        raise ValueError("scope_fingerprint must identify the source deletion scope")
    cluster = _erasure_cluster()
    source = Team.objects.using(_WRITER_DB).select_related("parent_team").filter(pk=source_team_id).first()
    if source is None:
        # An erasure that this token opened on the project may already cover this deleted environment.
        # Resume it from the project, so the retry purges and reopens the whole stored scope.
        for operation in (
            MCPIntentErasure.objects.unscoped().using(_WRITER_DB).filter(source_team_ids__contains=[source_team_id])
        ):
            if (
                operation.pk == uuid5(invalidation_id, str(operation.team_id))
                and Team.objects.using(_WRITER_DB).filter(pk=operation.team_id).exists()
            ):
                return prepare(
                    source_team_id=operation.team_id,
                    invalidation_id=invalidation_id,
                    scope_fingerprint=scope_fingerprint,
                    operation_kind=operation_kind,
                )
        # The team row is gone, so no barrier can be taken; the writers provider alone must prove it.
        erasure = IntentErasure(
            project_id=source_team_id, invalidation_id=invalidation_id, source_team_ids=(source_team_id,)
        )
        _assert_writers_drained(erasure=erasure, cluster=cluster)
        return erasure
    project = source.parent_team or source
    invalidation_id = uuid5(invalidation_id, str(project.pk))
    with _locked_barrier(project) as barrier:
        if barrier.invalidation_id is not None and barrier.invalidation_id != invalidation_id:
            raise IntentInvalidationConflict("Another intent erasure owns this project")

        operation, _ = MCPIntentErasure.objects.get_or_create(
            pk=invalidation_id,
            team_id=project.pk,
            defaults={
                # The requested environment can be deleted after it was resolved above. Keep it in the scope,
                # so its surviving copies are still purged and verified.
                "source_team_ids": sorted(
                    {
                        source.pk,
                        *Team.objects.using(_WRITER_DB)
                        .filter(Q(pk=project.pk) | Q(parent_team_id=project.pk))
                        .values_list("pk", flat=True),
                    }
                ),
                "operation_kind": operation_kind,
                "scope_fingerprint": scope_fingerprint,
            },
        )
        if operation.operation_kind != operation_kind:
            raise IntentInvalidationConflict("This token belongs to a different deletion operation")
        if operation.scope_fingerprint != scope_fingerprint:
            raise IntentInvalidationConflict("The deletion scope changed; retry the original operation")
        if operation.completed_at is not None:
            return _handle(operation)
        if barrier.invalidation_id is None:
            _freeze(barrier, invalidation_id)
        erasure = _handle(operation)

    # The freeze is committed before any remote proof or source mutation, including on failure.
    try:
        _assert_writers_drained(erasure=erasure, cluster=cluster)
    except IntentErasurePending:
        _require_source_verification(project, erasure)
        raise
    # This layer cannot prove that provider-owned stores, such as the digest cache, are empty, so the caller
    # must always verify source deletion before completing.
    _require_source_verification(project, erasure)
    with _locked_barrier(project) as barrier:
        if barrier.invalidation_id != erasure.invalidation_id:
            raise IntentInvalidationConflict("The erasure no longer owns the project's write barrier")
        MCPIntentErasure.objects.filter(pk=erasure.invalidation_id, team_id=project.pk).update(
            prepared_at=timezone.now()
        )
        return _handle(MCPIntentErasure.objects.using(_WRITER_DB).get(pk=erasure.invalidation_id, team_id=project.pk))


def _require_source_verification(project: Team, erasure: IntentErasure) -> None:
    with _locked_barrier(project):
        MCPIntentErasure.objects.filter(
            pk=erasure.invalidation_id, team_id=project.pk, completed_at__isnull=True
        ).update(verify_sources=True)


def _purge_and_verify(*, erasure: IntentErasure, cluster: ClickhouseCluster) -> None:
    _assert_writers_drained(erasure=erasure, cluster=cluster)
    # The drain provider can miss an admitted writer. Its registration is deleted below, so check it first.
    if (
        MCPIntentClusteringRun.objects.unscoped()
        .using(_WRITER_DB)
        .filter(
            team_id__in=erasure.source_team_ids, writer_registered_at__isnull=False, writer_completed_at__isnull=True
        )
        .exists()
    ):
        raise IntentErasurePending("A registered intent writer has not finished")
    _run_purge("storage_purge", erasure=erasure, cluster=cluster)
    _run_purge("rollups_purge", erasure=erasure, cluster=cluster)
    for team_id in erasure.source_team_ids:
        with team_scope(team_id, canonical=True):
            MCPIntentTopic.objects.filter(team_id=team_id).delete()
            MCPIntentClusteringRun.objects.filter(team_id=team_id).delete()
    # Trust the providers only after an independent read finds nothing left.
    if has_state(erasure=erasure, cluster=cluster):
        raise IntentErasurePending("Derived intent copies survived the purge")


def complete(*, erasure: IntentErasure) -> None:
    cluster = _erasure_cluster()
    project = Team.objects.using(_WRITER_DB).filter(pk=erasure.project_id).first()
    if project is None:
        # No barrier row survives the team, but its ClickHouse copies do. Purge and verify them all the same.
        # The erasure record was deleted with the team, so the handle's scope cannot be checked against it.
        # Refuse a scope that names a live team, so a stale or malformed handle cannot purge another project.
        if Team.objects.using(_WRITER_DB).filter(pk__in=erasure.source_team_ids).exists():
            raise IntentInvalidationConflict("The erasure scope names a team that still exists")
        _purge_and_verify(erasure=erasure, cluster=cluster)
        return
    failure: Exception | None = None
    with _locked_barrier(project) as barrier:
        operation = MCPIntentErasure.objects.using(_WRITER_DB).get(pk=erasure.invalidation_id, team_id=project.pk)
        if operation.completed_at is not None:
            return
        if barrier.invalidation_id != erasure.invalidation_id or operation.prepared_at is None:
            raise IntentInvalidationConflict("The erasure has not prepared this project's write barrier")
        if tuple(operation.source_team_ids) != erasure.source_team_ids:
            raise IntentInvalidationConflict("The erasure scope does not match its stored project scope")
        if operation.verify_sources and not erasure.verify_sources:
            raise IntentInvalidationConflict("Prepare this erasure again and verify source deletion before completing")

        # Serialize retries through the purge, so none can delete data after another reopens admission.
        # The freeze was committed by prepare; a remote failure rolls back to that frozen state.
        try:
            with transaction.atomic():
                _purge_and_verify(erasure=erasure, cluster=cluster)
                MCPIntentErasure.objects.filter(pk=erasure.invalidation_id, team_id=project.pk).update(
                    completed_at=timezone.now()
                )
                # Reopen without resetting `generation`: stale readers must still see the change.
                barrier.invalidation_id = None
                barrier.frozen_at = None
                barrier.save(update_fields=["invalidation_id", "frozen_at"])
        except Exception as exc:
            # Keep the lock through rollback and latch persistence, so another completion cannot slip between them.
            MCPIntentErasure.objects.filter(pk=erasure.invalidation_id, team_id=project.pk).update(verify_sources=True)
            failure = exc
    if failure is not None:
        raise failure
