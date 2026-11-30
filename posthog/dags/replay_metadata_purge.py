"""Remove the ClickHouse metadata rows of deleted session recordings.

Deleting a recording writes a marker row with `is_deleted = 1` to `session_replay_events`. The
marker has an empty `distinct_id` and the deletion time as its `min_first_timestamp`, so it lands
on a different shard and sort key from the recording's original rows and never merges with them.
Reads hide the recording because they group across shards on `max(is_deleted)`. A purge that
deleted only the marker rows would therefore bring the recording back into listings. This job
finds the deleted sessions through the Distributed table and deletes every row of each one, the
marker and the original rows together, on every shard.
"""

from functools import partial

from django.conf import settings

import dagster
import pydantic
from clickhouse_driver.client import Client

from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.cluster import ClickhouseCluster, LightweightDeleteMutationRunner
from posthog.clickhouse.replay_metadata_purge import REPLAY_METADATA_PURGE_WORKLIST_TABLE
from posthog.clickhouse.workload import Workload
from posthog.dags.clickhouse_cleanup import SnapshotTable
from posthog.dags.common import JobOwners, skip_if_already_running
from posthog.dags.common.common import settings_with_log_comment
from posthog.dags.common.dictionaries import Dictionary
from posthog.dags.common.staged_dictionary import (
    StagedDictionary,
    create_on_every_cluster,
    load_and_verify_on_every_cluster,
)
from posthog.dags.deletes import _mutation_reuse_floor
from posthog.dataclasses import frozen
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

    @property
    def dictionary(self) -> "WorklistDictionary":
        return WorklistDictionary(worklist=self.worklist, load_timeout=self.config.dictionary_load_timeout)


def _worklist_for(dagster_run_id: str) -> WorklistTable:
    # A Dagster run id with its dashes replaced needs no quoting where it is interpolated into SQL.
    return WorklistTable(run_id=dagster_run_id.replace("-", "_"))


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


def _snapshot_deleted_sessions(client: Client, worklist: WorklistTable, config: ReplayMetadataPurgeConfig) -> int:
    query_settings = {"max_execution_time": config.max_execution_time, "max_memory_usage": config.max_memory_usage}
    team_filter = f" AND team_id IN ({', '.join(str(int(t)) for t in config.team_ids)})" if config.team_ids else ""
    client.execute(
        f"""
        INSERT INTO {worklist.qualified_name} (run_id, team_id, session_id)
        SELECT %(run_id)s, team_id, session_id
        FROM {settings.CLICKHOUSE_DATABASE}.{SESSION_REPLAY_EVENTS_DISTRIBUTED_TABLE}
        WHERE is_deleted = 1{team_filter}
        GROUP BY team_id, session_id
        HAVING max(_timestamp) < now() - toIntervalDay(%(grace_period_days)s)
        LIMIT %(max_sessions)s
        """,
        {"run_id": worklist.run_id, "grace_period_days": config.grace_period_days, "max_sessions": config.max_sessions},
        settings=query_settings,
    )
    return worklist.distinct_key_count(client, settings=query_settings)


def _count_surviving_rows(client: Client, dictionary: WorklistDictionary) -> int:
    [[count]] = client.execute(
        f"SELECT count() FROM {settings.CLICKHOUSE_DATABASE}.{SESSION_REPLAY_EVENTS_DISTRIBUTED_TABLE} "
        "WHERE dictHas(%(dictionary)s, (team_id, session_id))",
        {"dictionary": dictionary.qualified_name},
    )
    return count


def _drop_run_assets(cluster: ClickhouseCluster, worklist: WorklistTable) -> None:
    cluster.map_all_hosts(WorklistDictionary(worklist=worklist).drop).result()
    # A replicated DROP PARTITION must run on a replica that can become leader, and only the online replicas can.
    cluster.any_host_by_role(worklist.drop_run_partition, NodeRole.DATA, Workload.ONLINE).result()


@dagster.op
def snapshot_deleted_sessions(
    context: dagster.OpExecutionContext,
    config: ReplayMetadataPurgeConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
) -> PurgeRun:
    """Write the deleted sessions past the grace period into this run's worklist partition."""
    worklist = _worklist_for(context.run_id)
    # The count runs on the host that wrote the rows, so it needs no replica sync.
    count = cluster.any_host_by_role(
        partial(_snapshot_deleted_sessions, worklist=worklist, config=config),
        NodeRole.DATA,
    ).result()
    context.add_output_metadata(
        {"sessions": dagster.MetadataValue.int(count), "dry_run": dagster.MetadataValue.bool(config.dry_run)}
    )
    return PurgeRun(worklist=worklist, config=config, session_count=count)


@dagster.op
def delete_deleted_sessions(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    run: PurgeRun,
) -> PurgeRun:
    """Delete every row of the worklist sessions on every shard, then prove that none is still readable."""
    if run.config.dry_run or run.session_count == 0:
        context.log.info(f"Not deleting {run.session_count} session(s), dry run: {run.config.dry_run}")
        return run

    # Every host loads the dictionary from its own replica of the worklist.
    cluster.map_all_hosts(run.worklist.sync_replica).result()
    dictionary = run.dictionary
    create_on_every_cluster(
        context,
        [cluster],
        dictionary,
        shards=run.config.shards,
        max_execution_time=run.config.max_execution_time,
        max_memory_usage=run.config.max_memory_usage,
    )
    load_and_verify_on_every_cluster([cluster], dictionary)

    LightweightDeleteMutationRunner(
        table=SESSION_REPLAY_EVENTS_DATA_TABLE(),
        predicate="dictHas(%(dictionary)s, (team_id, session_id))",
        parameters={"dictionary": dictionary.qualified_name},
        settings=settings_with_log_comment(context),
        reuse_since=_mutation_reuse_floor(cluster),
    ).run_on_shards(cluster)

    surviving = cluster.any_host_by_role(partial(_count_surviving_rows, dictionary=dictionary), NodeRole.DATA).result()
    if surviving:
        raise Exception(f"{surviving} row(s) of {run.session_count} purged session(s) are still readable")

    context.add_output_metadata({"sessions_purged": dagster.MetadataValue.int(run.session_count)})
    return run


@dagster.op
def drop_purge_assets(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    run: PurgeRun,
) -> None:
    _drop_run_assets(cluster, run.worklist)


@dagster.failure_hook(required_resource_keys={"cluster"})
def drop_purge_assets_on_failure(context: dagster.HookContext) -> None:
    # The dictionary holds memory on every host until it is dropped. The worklist partition has a TTL.
    _drop_run_assets(context.resources.cluster, _worklist_for(context.run_id))


@dagster.job(
    hooks={drop_purge_assets_on_failure},
    tags={
        "owner": JobOwners.TEAM_REPLAY.value,
        "dagster/max_runtime": 6 * 3600,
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
def replay_metadata_purge_schedule(context: dagster.ScheduleEvaluationContext) -> dagster.RunRequest:
    return dagster.RunRequest(
        run_config={"ops": {"snapshot_deleted_sessions": {"config": {"dry_run": False}}}},
    )
