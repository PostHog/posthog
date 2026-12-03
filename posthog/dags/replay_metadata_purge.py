"""Remove the ClickHouse metadata rows of deleted session recordings.

Deleting a recording writes a marker row with `is_deleted = 1` to `session_replay_events`. The
marker has an empty `distinct_id` and the deletion time as its `min_first_timestamp`, so it lands
on a different shard and sort key from the recording's original rows and never merges with them.
Reads hide the recording because they group across shards on `max(is_deleted)`. A purge that
deleted only the marker rows would therefore bring the recording back into listings. This job
finds the deleted sessions through the Distributed table and deletes every row of each one, the
marker and the original rows together, on every shard.
"""

import re
import time
from datetime import datetime
from functools import partial

from django.conf import settings

import dagster
import pydantic
from clickhouse_driver.client import Client

from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.cluster import ClickhouseCluster, LightweightDeleteMutationRunner, MutationWaiter
from posthog.clickhouse.replay_metadata_purge import REPLAY_METADATA_PURGE_WORKLIST_TABLE
from posthog.clickhouse.workload import Workload
from posthog.cloud_utils import is_cloud
from posthog.dags.apply_deleted_mask import _apply_deleted_mask_op, _find_deleted_mask_partitions_op
from posthog.dags.clickhouse_cleanup import (
    MUTATION_POLL_SECONDS,
    MutationProgress,
    MutationStalled,
    SnapshotTable,
    read_mutation_status,
)
from posthog.dags.common import EXECUTING_RUN_STATUSES, JobOwners, describe_runs, skip_if_already_running
from posthog.dags.common.common import ACTIVE_RUN_STATUSES, settings_with_log_comment
from posthog.dags.common.dictionaries import Dictionary
from posthog.dags.common.staged_dictionary import (
    StagedDictionary,
    create_on_every_cluster,
    load_and_verify_on_every_cluster,
)
from posthog.dags.deletes import _mutation_reuse_floor
from posthog.dataclasses import frozen
from posthog.models.deletion_targets import DeletionTarget
from posthog.session_recordings.sql.session_replay_event_sql import SESSION_REPLAY_EVENTS_DATA_TABLE

SESSION_REPLAY_EVENTS_DISTRIBUTED_TABLE = "session_replay_events"


class ReplayMetadataPurgeConfig(dagster.Config):
    dry_run: bool = pydantic.Field(
        default=True,
        description="Snapshot and count the deleted sessions without deleting anything.",
    )
    grace_period_days: int = pydantic.Field(
        default=10,
        ge=1,
        le=365,
        description="Only purge sessions whose latest deletion marker is older than this many days.",
    )
    team_ids: list[int] = pydantic.Field(
        default_factory=list,
        description="Only purge sessions of these teams. Empty means every team.",
    )
    max_sessions: int = pydantic.Field(
        default=2_000_000,
        ge=1,
        description="The most sessions one run purges. A backlog drains over several runs.",
    )
    shards: int = pydantic.Field(default=16, ge=1, description="SHARDS of the worklist dictionary layout.")
    max_execution_time: int = pydantic.Field(default=1800, ge=1)
    max_memory_usage: int = pydantic.Field(default=32 * 1024**3, ge=1)
    dictionary_load_timeout: int = pydantic.Field(default=1800, ge=1)
    mutation_stall_timeout: int = pydantic.Field(
        default=1800, ge=1, description="Fail a delete whose attempts keep failing with no part done for this long."
    )
    mutation_wait_deadline: int = pydantic.Field(
        default=4 * 3600,
        ge=1,
        description="Fail a delete still running after this long. Stays below the job's runtime limit so cleanup runs.",
    )


@frozen
class WorklistTable(SnapshotTable):
    table_name = REPLAY_METADATA_PURGE_WORKLIST_TABLE
    keys = "team_id, session_id"
    dictionary_types = "team_id Int64, session_id String"


@frozen
class PurgeRun:
    worklist: WorklistTable
    config: ReplayMetadataPurgeConfig
    session_count: int
    # ClickHouse's clock when the snapshot ran. Rows ingested after it belong to a later recording that reused the
    # session id once its key expired, so the verification leaves them alone.
    snapshot_at: datetime

    @property
    def dictionary(self) -> "WorklistDictionary":
        return WorklistDictionary(worklist=self.worklist, load_timeout=self.config.dictionary_load_timeout)


# Matched by a run-queue limit of 1 in charts (argocd/dagster/deployment_settings). The purge and the mask
# rewrite then queue behind each other instead of their mutations waiting on the same table, and the purge's
# janitor never sees a sibling run's live assets.
CONCURRENCY_TAG = {"replay_metadata_purge_concurrency": "v1"}

# Bounds the time the job holds the Dagster run, which a stalled delete would otherwise hold until the
# runtime limit kills the worker before its failure cleanup can run.
MAX_RUNTIME_SECONDS = 6 * 3600

_RUN_ID = re.compile(r"[0-9a-f_]+")
_RUN_DICTIONARY = re.compile(rf"{REPLAY_METADATA_PURGE_WORKLIST_TABLE}_([0-9a-f_]+)_dictionary")


def _background_workload() -> Workload:
    # Only cloud clusters split replicas by workload. Elsewhere no host is labelled offline.
    return Workload.OFFLINE if is_cloud() else Workload.DEFAULT


def _worklist_for(dagster_run_id: str) -> WorklistTable:
    run_id = dagster_run_id.replace("-", "_")
    # The run id is interpolated into dictionary source queries and mutation commands, which take no parameters.
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError(f"unexpected Dagster run id {dagster_run_id!r}")
    return WorklistTable(run_id=run_id)


@frozen
class WorklistDictionary(Dictionary):
    worklist: WorklistTable

    @property
    def name(self) -> str:
        # The run id is part of the name, so a retried or overlapping run never reads another run's rows.
        return f"{self.worklist.table_name}_{self.worklist.run_id}_dictionary"

    @property
    def schema(self) -> str:
        return self.worklist.dictionary_types

    @property
    def primary_key(self) -> str:
        return self.worklist.keys

    @property
    def query(self) -> str:
        return f"{self.worklist.run_keys_query} GROUP BY {self.worklist.keys}"

    def staged(self) -> StagedDictionary:
        raise NotImplementedError(
            f"{self.name} is only read on the main cluster, which holds a replica of its source table"
        )


def _snapshot_deleted_sessions(
    client: Client, worklist: WorklistTable, config: ReplayMetadataPurgeConfig, log_settings: dict[str, str]
) -> tuple[int, datetime]:
    caps = {"max_execution_time": config.max_execution_time, "max_memory_usage": config.max_memory_usage}
    team_filter = f" AND team_id IN ({', '.join(str(int(t)) for t in config.team_ids)})" if config.team_ids else ""
    [[snapshot_at]] = client.execute("SELECT now()")
    client.execute(
        f"""
        INSERT INTO {worklist.qualified_name} (run_id, team_id, session_id)
        SELECT %(run_id)s, team_id, session_id
        FROM {settings.CLICKHOUSE_DATABASE}.{SESSION_REPLAY_EVENTS_DISTRIBUTED_TABLE}
        WHERE is_deleted = 1{team_filter}
        GROUP BY team_id, session_id
        HAVING max(_timestamp) < %(snapshot_at)s - toIntervalDay(%(grace_period_days)s)
        LIMIT %(max_sessions)s
        """,
        {
            "run_id": worklist.run_id,
            "snapshot_at": snapshot_at,
            "grace_period_days": config.grace_period_days,
            "max_sessions": config.max_sessions,
        },
        # LIMIT applies after every deleted session is grouped, so the grouping spills to disk rather than
        # failing on memory once the backlog outgrows max_memory_usage.
        settings={**caps, "max_bytes_before_external_group_by": config.max_memory_usage // 2, **log_settings},
    )
    return worklist.distinct_key_count(client, settings=caps), snapshot_at


def _count_dictionary(client: Client, dictionary: WorklistDictionary) -> int:
    [[count]] = client.execute(f"SELECT count() FROM {dictionary.qualified_name}")
    return count


def _count_readable_rows(
    client: Client,
    dictionary: WorklistDictionary,
    predicate: str,
    snapshot_at: datetime,
    query_settings: dict[str, str | int],
) -> int:
    [[count]] = client.execute(
        f"SELECT count() FROM {settings.CLICKHOUSE_DATABASE}.{SESSION_REPLAY_EVENTS_DISTRIBUTED_TABLE} "
        f"WHERE dictHas(%(dictionary)s, (team_id, session_id)) AND {predicate} AND _timestamp <= %(snapshot_at)s",
        {"dictionary": dictionary.qualified_name, "snapshot_at": snapshot_at},
        settings=query_settings,
    )
    return count


def _count_sessions_with_live_rows(
    client: Client, dictionary: WorklistDictionary, query_settings: dict[str, str | int]
) -> int:
    [[count]] = client.execute(
        f"SELECT uniqExact(team_id, session_id) FROM {settings.CLICKHOUSE_DATABASE}.{SESSION_REPLAY_EVENTS_DISTRIBUTED_TABLE} "
        "WHERE dictHas(%(dictionary)s, (team_id, session_id)) AND is_deleted = 0",
        {"dictionary": dictionary.qualified_name},
        settings=query_settings,
    )
    return count


def _count_restored_sessions(
    client: Client, dictionary: WorklistDictionary, query_settings: dict[str, str | int]
) -> int:
    [[count]] = client.execute(
        f"""
        SELECT count() FROM (
            SELECT team_id, session_id
            FROM {settings.CLICKHOUSE_DATABASE}.{SESSION_REPLAY_EVENTS_DISTRIBUTED_TABLE}
            WHERE dictHas(%(dictionary)s, (team_id, session_id))
            GROUP BY team_id, session_id
            HAVING max(is_deleted) = 0
        )
        """,
        {"dictionary": dictionary.qualified_name},
        settings=query_settings,
    )
    return count


def _kill_and_drop_run_assets(cluster: ClickhouseCluster, worklist: WorklistTable) -> None:
    """Kill the mutations that still read the run's dictionary, then drop the dictionary and the worklist partition.

    A mutation whose dictionary is gone fails on every part and retries forever, and every later
    mutation on the table waits behind it. Killing a delete midway is safe because of the order
    the purge deletes in, see delete_deleted_sessions.
    """
    dictionary = WorklistDictionary(worklist=worklist)

    def kill_run_mutations(client: Client) -> None:
        client.execute(
            "KILL MUTATION WHERE database = %(database)s AND table = %(table)s"
            " AND NOT is_done AND command LIKE %(pattern)s SYNC",
            {
                "database": settings.CLICKHOUSE_DATABASE,
                "table": SESSION_REPLAY_EVENTS_DATA_TABLE(),
                "pattern": f"%{dictionary.name}%",
            },
        )

    cluster.map_all_hosts(kill_run_mutations).result()
    cluster.map_all_hosts(dictionary.drop).result()
    # A replicated DROP PARTITION must run on a replica that can become leader, and only the online replicas can.
    cluster.any_host_by_role(worklist.drop_run_partition, NodeRole.DATA, Workload.ONLINE).result()


def _reap_stranded_runs(
    context: dagster.OpExecutionContext, cluster: ClickhouseCluster, current: WorklistTable
) -> None:
    """Clean up after runs that ended without their failure hook: cancelled, timed out, or a crashed worker."""

    def dictionary_names(client: Client) -> list[str]:
        rows = client.execute(
            "SELECT name FROM system.dictionaries WHERE database = %(database)s",
            {"database": settings.CLICKHOUSE_DATABASE},
        )
        return [row[0] for row in rows]

    names = {name for host_names in cluster.map_all_hosts(dictionary_names).result().values() for name in host_names}
    for name in sorted(names):
        match = _RUN_DICTIONARY.fullmatch(name)
        if match is None or match.group(1) == current.run_id:
            continue
        # Judged per run rather than by asking whether any sibling executes, so a sibling that starts after
        # this check still has its assets left alone.
        owner = context.instance.get_run_by_id(match.group(1).replace("_", "-"))
        if owner is not None and owner.status in ACTIVE_RUN_STATUSES:
            continue
        context.log.warning(f"Reaping the assets of stranded run {match.group(1)}")
        _kill_and_drop_run_assets(cluster, WorklistTable(run_id=match.group(1)))


@dagster.op
def snapshot_deleted_sessions(
    context: dagster.OpExecutionContext,
    config: ReplayMetadataPurgeConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
) -> PurgeRun:
    """Write the deleted sessions past the grace period into this run's worklist partition."""
    worklist = _worklist_for(context.run_id)
    _reap_stranded_runs(context, cluster, worklist)
    # The count runs on the host that wrote the rows, so it needs no replica sync.
    count, snapshot_at = cluster.any_host_by_role(
        partial(
            _snapshot_deleted_sessions,
            worklist=worklist,
            config=config,
            log_settings=settings_with_log_comment(context),
        ),
        NodeRole.DATA,
        _background_workload(),
    ).result()
    context.add_output_metadata(
        {"sessions": dagster.MetadataValue.int(count), "dry_run": dagster.MetadataValue.bool(config.dry_run)}
    )
    return PurgeRun(worklist=worklist, config=config, session_count=count, snapshot_at=snapshot_at)


def _wait_for_shard_mutations(
    context: dagster.OpExecutionContext,
    cluster: ClickhouseCluster,
    waiters: dict[int, MutationWaiter],
    config: ReplayMetadataPurgeConfig,
) -> None:
    """Wait for each shard's mutation on every host of that shard, and fail while cleanup can still run if it is stuck."""

    progress = MutationProgress(
        stall_timeout=config.mutation_stall_timeout, wait_deadline=config.mutation_wait_deadline
    )
    while True:
        statuses = list(
            cluster.map_all_hosts_in_shards(
                {
                    shard: partial(read_mutation_status, table=waiter.table, mutation_ids=tuple(waiter.mutation_ids))
                    for shard, waiter in waiters.items()
                }
            )
            .result()
            .values()
        )
        if statuses and all(s.done for s in statuses):
            return
        try:
            progress.observe(statuses, time.monotonic())
        except MutationStalled as stalled:
            reason = next((s.latest_fail_reason for s in statuses if s.latest_fail_reason), "")
            raise dagster.Failure(
                f"delete on {SESSION_REPLAY_EVENTS_DATA_TABLE()} looks stuck: {reason or stalled}"
            ) from stalled
        context.log.info(f"{sum(s.parts_to_do for s in statuses)} part(s) left to delete from")
        time.sleep(MUTATION_POLL_SECONDS)


def _delete_and_verify(
    context: dagster.OpExecutionContext,
    cluster: ClickhouseCluster,
    run: PurgeRun,
    dictionary: WorklistDictionary,
    rows: str,
) -> None:
    runner = LightweightDeleteMutationRunner(
        table=SESSION_REPLAY_EVENTS_DATA_TABLE(),
        # Rows ingested after the snapshot belong to a later recording that reused the session id, or to a restore.
        predicate=f"dictHas(%(dictionary)s, (team_id, session_id)) AND {rows} AND _timestamp <= %(snapshot_at)s",
        parameters={"dictionary": dictionary.qualified_name, "snapshot_at": run.snapshot_at},
        settings=settings_with_log_comment(context),
        reuse_since=_mutation_reuse_floor(cluster),
    )
    _wait_for_shard_mutations(context, cluster, runner.enqueue_on_shards(cluster), run.config)

    surviving = cluster.any_host_by_role(
        partial(
            _count_readable_rows,
            dictionary=dictionary,
            predicate=rows,
            snapshot_at=run.snapshot_at,
            query_settings=_verify_settings(context, run),
        ),
        NodeRole.DATA,
        _background_workload(),
    ).result()
    if surviving:
        raise dagster.Failure(
            f"{surviving} row(s) matching {rows} of {run.session_count} purged session(s) are still readable"
        )


def _verify_settings(context: dagster.OpExecutionContext, run: PurgeRun) -> dict[str, str | int]:
    return {"max_execution_time": run.config.max_execution_time, **settings_with_log_comment(context)}


@dagster.op
def delete_deleted_sessions(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    run: PurgeRun,
) -> PurgeRun:
    """Delete every row of the worklist sessions on every shard, then prove that none is still readable.

    The recording's own rows go first and its deletion markers last. The markers keep the
    recording hidden from listings and are how a later run finds the session again, so a run
    that fails between the two steps leaves nothing visible and nothing unfindable.
    """
    if run.config.dry_run or run.session_count == 0:
        context.log.info(f"Not deleting {run.session_count} session(s), dry run: {run.config.dry_run}")
        return run

    dictionary = run.dictionary
    try:
        # Every host loads the dictionary from its own replica of the worklist.
        cluster.map_all_hosts(run.worklist.sync_replica).result()
        create_on_every_cluster(
            context,
            [cluster],
            dictionary,
            shards=run.config.shards,
            max_execution_time=run.config.max_execution_time,
            max_memory_usage=run.config.max_memory_usage,
        )
        load_and_verify_on_every_cluster([cluster], dictionary)
        # A re-execution reads the worklist of a run whose failure hook already dropped it.
        loaded = cluster.any_host_by_role(partial(_count_dictionary, dictionary=dictionary), NodeRole.DATA).result()
        if loaded != run.session_count:
            raise dagster.Failure(
                f"{dictionary.name} holds {loaded} session(s), the snapshot wrote {run.session_count}"
            )

        # A recording restored after the snapshot has no marker left, and purging it would undo the restore.
        restored = cluster.any_host_by_role(
            partial(_count_restored_sessions, dictionary=dictionary, query_settings=_verify_settings(context, run)),
            NodeRole.DATA,
            _background_workload(),
        ).result()
        if restored:
            raise dagster.Failure(f"{restored} worklist session(s) were restored after the snapshot")

        _delete_and_verify(context, cluster, run, dictionary, rows="is_deleted = 0")
        # A block ingested after the snapshot can merge into an original row and lift its _timestamp past the
        # bound, so that row survives the delete. Deleting the markers then would show the recording again with
        # nothing left to find it by. Keeping them hides it, and a later run purges the session once the late
        # row is past the grace period.
        live = cluster.any_host_by_role(
            partial(
                _count_sessions_with_live_rows, dictionary=dictionary, query_settings=_verify_settings(context, run)
            ),
            NodeRole.DATA,
            _background_workload(),
        ).result()
        if live:
            context.log.warning(
                f"Keeping the deletion markers: {live} session(s) still have rows written after the snapshot"
            )
        else:
            _delete_and_verify(context, cluster, run, dictionary, rows="1")
    except Exception:
        _kill_and_drop_run_assets(cluster, run.worklist)
        raise

    context.add_output_metadata(
        {
            "sessions_purged": dagster.MetadataValue.int(run.session_count),
            "markers_kept_for_late_rows": dagster.MetadataValue.int(live),
        }
    )
    return run


@dagster.op
def drop_purge_assets(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    run: PurgeRun,
) -> None:
    _kill_and_drop_run_assets(cluster, run.worklist)


@dagster.failure_hook(required_resource_keys={"cluster"})
def drop_purge_assets_on_failure(context: dagster.HookContext) -> None:
    _kill_and_drop_run_assets(context.resources.cluster, _worklist_for(context.run_id))


@dagster.job(
    hooks={drop_purge_assets_on_failure},
    tags={
        "owner": JobOwners.TEAM_REPLAY.value,
        "dagster/max_runtime": MAX_RUNTIME_SECONDS,
        **CONCURRENCY_TAG,
    },
)
def replay_metadata_purge_job():
    """Delete the session_replay_events rows of recordings deleted more than a grace period ago."""
    drop_purge_assets(delete_deleted_sessions(snapshot_deleted_sessions()))


@dagster.schedule(
    job=replay_metadata_purge_job,
    cron_schedule="0 3 * * *",
    execution_timezone="UTC",
    # The job's ClickHouse user needs ALTER DELETE on sharded_session_replay_events before this can run.
    default_status=dagster.DefaultScheduleStatus.STOPPED,
)
@skip_if_already_running
def replay_metadata_purge_schedule(
    context: dagster.ScheduleEvaluationContext,
) -> dagster.RunRequest | dagster.SkipReason:
    # A purge's delete would queue behind a running rewrite of the same table and could run out of time.
    if blockers := describe_runs(
        context.instance, (apply_replay_deleted_mask_job.name,), statuses=EXECUTING_RUN_STATUSES, exclude_run_id=""
    ):
        return dagster.SkipReason(f"A mask rewrite is running: {', '.join(blockers)}")
    return dagster.RunRequest(
        run_config={"ops": {"snapshot_deleted_sessions": {"config": {"dry_run": False}}}},
    )


# Not a person-data target, so it is not in the deletion registry. It only feeds the shared mask ops.
SESSION_REPLAY_EVENTS_TARGET = DeletionTarget(
    data_table=SESSION_REPLAY_EVENTS_DATA_TABLE(), read_table=SESSION_REPLAY_EVENTS_DISTRIBUTED_TABLE
)
find_replay_deleted_mask_partitions = _find_deleted_mask_partitions_op("session_replay", SESSION_REPLAY_EVENTS_TARGET)
apply_replay_deleted_mask = _apply_deleted_mask_op("session_replay", SESSION_REPLAY_EVENTS_TARGET)


@dagster.op(out=dagster.Out(dagster.Nothing))
def ensure_no_purge_runs(context: dagster.OpExecutionContext) -> None:
    # The purge's delete mutation and this rewrite queue behind each other on the same table, so
    # running both at once only makes the purge's wait for its own mutation longer.
    blockers = describe_runs(
        context.instance,
        (replay_metadata_purge_job.name,),
        statuses=EXECUTING_RUN_STATUSES,
        exclude_run_id=context.run_id,
    )
    if blockers:
        raise dagster.Failure(f"Not rewriting while a purge runs: {', '.join(blockers)}")


@dagster.job(
    tags={
        "owner": JobOwners.TEAM_REPLAY.value,
        # A rewrite that stalls would otherwise hold the run open and skip every nightly purge behind it.
        "dagster/max_runtime": 12 * 3600,
        **CONCURRENCY_TAG,
    }
)
def apply_replay_deleted_mask_job():
    """Physically remove the session_replay_events rows that the purge's lightweight deletes masked."""
    apply_replay_deleted_mask(find_replay_deleted_mask_partitions(start_after=ensure_no_purge_runs()))


@dagster.schedule(
    job=apply_replay_deleted_mask_job,
    # The 2nd of the month at noon, after that night's purge has finished.
    cron_schedule="0 12 2 * *",
    execution_timezone="UTC",
    # The job's ClickHouse user needs ALTER DELETE on sharded_session_replay_events before this can run.
    default_status=dagster.DefaultScheduleStatus.STOPPED,
)
@skip_if_already_running
def apply_replay_deleted_mask_schedule(context: dagster.ScheduleEvaluationContext) -> dagster.RunRequest:
    return dagster.RunRequest(
        run_config={
            "ops": {
                # Masked rows still hold distinct_ids and URLs, so a month is rewritten at a far smaller
                # share of deleted rows than the events tables use.
                "find_deleted_mask_partitions_session_replay": {"config": {"min_deleted_ratio": 0.01}},
            }
        },
    )
