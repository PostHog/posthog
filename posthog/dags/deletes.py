import abc
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Min, Q, QuerySet
from django.utils import timezone

import dagster
import pydantic
from clickhouse_driver.client import Client
from dateutil.relativedelta import relativedelta
from more_itertools import chunked

from posthog.clickhouse.adhoc_events_deletion import ADHOC_EVENTS_DELETION_TABLE
from posthog.clickhouse.cluster import (
    ClickhouseCluster,
    LightweightDeleteMutationRunner,
    MutationNotFound,
    MutationWaiter,
    MutationWaiters,
    NodeRole,
    Query,
    RetryPolicy,
    Workload,
    wait_for_mutations_on_shards,
)
from posthog.clickhouse.plugin_log_entries import PLUGIN_LOG_ENTRIES_TABLE
from posthog.dags.common import EXECUTING_RUN_STATUSES, JobOwners, describe_runs
from posthog.dags.common.deletion_run_log import record_run, record_run_failed, record_run_succeeded
from posthog.dags.common.dictionaries import Dictionary
from posthog.dags.common.staged_dictionary import (
    StagedDictionary,
    create_on_every_cluster,
    load_and_verify_on_every_cluster,
)
from posthog.dags.person_overrides import squash_person_overrides
from posthog.dataclasses import frozen
from posthog.models.async_deletion import AsyncDeletion, DeletionRunJob, DeletionType
from posthog.models.deferred_uuid_deletion import (
    CLICKHOUSE_QUEUE_STORE_ID,
    ClaimRef,
    OperationIncomplete,
    acknowledge_batch,
    claim_batch,
    close_operation,
    ensure_store,
    verify_batch,
)
from posthog.models.deletion_targets import (
    COVERAGE_DOC,
    DEFAULT_DELETION_TARGETS,
    EVENTS_TARGETS,
    PERSONAL_DATA_TARGETS,
    DeletionTarget,
    TargetPlacement,
    _any_node_has,
    resolve_placements,
    shards_by_partition,
    surviving_rows_sql,
    sweep_clusters,
)
from posthog.models.events_plan_deletion import (
    CLEANUP_DAY_OF_MONTH,
    CLEANUP_HOUR,
    PlanDeletionState,
    TeamEventsPlanDeletion,
    after_pass,
    cleanup_date,
    cleanup_timezone,
    deletion_months,
    reschedule_plan_deletions,
)
from posthog.models.events_retention_config import effective_events_retention, whole_month_cutoff
from posthog.models.group.sql import GROUPS_TABLE
from posthog.models.person.sql import (
    PERSON_DISTINCT_ID2_TABLE,
    PERSON_DISTINCT_ID_OVERRIDES_TABLE,
    PERSON_STATIC_COHORT_TABLE,
    PERSONS_TABLE,
)
from posthog.models.raw_sessions.sessions_v2 import (
    SHARDED_RAW_SESSIONS_DATA_TABLE,
    TABLE_BASE_NAME as RAW_SESSIONS_TABLE_BASE_NAME,
)
from posthog.models.raw_sessions.sessions_v3 import SHARDED_RAW_SESSIONS_TABLE_V3, TABLE_BASE_NAME_V3
from posthog.models.sessions.sql import (
    SESSIONS_DATA_TABLE,
    TABLE_BASE_NAME as SESSIONS_TABLE_BASE_NAME,
)
from posthog.models.team import Team
from posthog.models.team.event_retention import retention_periods, should_delete_past_default_period, team_plan
from posthog.run_mode import run_mode

from products.error_tracking.backend.facade.api import (
    DocumentEmbeddingTable,
    document_embedding_tables,
    document_embeddings_buffer_table,
)


class DeleteConfig(dagster.Config):
    team_id: int | None = pydantic.Field(
        default=None, description="The team ID to delete events for. If not provided, all teams will be deleted :fire:"
    )
    timestamp: str = pydantic.Field(
        default=datetime.now().isoformat(),
        description="The timestamp to delete events up to in ISO format (YYYY-MM-DDTHH:MM:SS.mmmmmm+HH:MM). If not provided, current time will be used.",
    )
    cleanup: bool = pydantic.Field(
        default=True,
        description="If true, the temporary table will be dropped after the job is run.",
    )
    shards: int = pydantic.Field(
        default=16,
        description="The number of shards to be used when building the dictionary. Using larger values can speed up the "
        "creation process. See the ClickHouse documentation for more information.",
    )
    max_execution_time: int = pydantic.Field(
        default=0,
        description="The maximum amount of time to wait for the dictionary load to complete before considering the operation "
        "a failure, or 0 to wait an unlimited amount of time.",
    )
    max_memory_usage: int = pydantic.Field(
        default=0,
        description="The maximum amount of memory to use for the dictionary, or 0 to use an unlimited amount.",
    )
    dictionary_load_timeout: int = pydantic.Field(
        default=1800,
        description="The maximum number of seconds to wait for a dictionary to finish loading on a host before "
        "failing the run. A dictionary wedged in LOADING would otherwise hold the run open forever without "
        "raising any failure alert.",
    )
    verification_max_execution_time: int = pydantic.Field(
        default=300,
        description="Seconds each attempt may spend counting rows the sweep should have removed but did not. "
        "Proving none survive is a full scan of the events tables, and the count only reports, so the budget "
        "buys a cheap answer where one is available rather than a long wait for one that is not.",
    )
    uuid_queue_batch_limit: int = pydantic.Field(
        default=10_000,
        gt=0,
        description="Maximum number of distinct team and UUID groups claimed from the Postgres deferred UUID "
        "deletion queue in one run when that queue is enabled.",
    )

    @property
    def parsed_timestamp(self) -> datetime:
        return datetime.fromisoformat(self.timestamp)


class SweepTargetsConfig(dagster.Config):
    skip_targets: list[str] = pydantic.Field(
        default_factory=lambda: [
            target.data_table for target in PERSONAL_DATA_TARGETS if target not in DEFAULT_DELETION_TARGETS
        ],
        description="Deletion targets to leave out of this run, named by either their storage or "
        'their read table, e.g. ["sharded_events_json"] or ["events_json"]. A skipped target gets '
        "no dictionary, no mutation and no survivor count, and a cluster only it lives on is not "
        "addressed at all. Its rows stay readable while the requests covering them are still "
        "marked verified, so only skip a target whose rows you accept leaving in place. An "
        "unrecognised name fails the run rather than silently sweeping every target. Defaults to "
        "the targets outside DEFAULT_DELETION_TARGETS; pass [] to sweep every registered target.",
    )


class TeamProductDocumentsDeleteConfig(dagster.Config):
    team_id: int = pydantic.Field(description="Delete the embedding documents of this team.")
    product: str = pydantic.Field(
        min_length=1,
        description="Delete only the documents this product wrote, e.g. llm-analytics. Other products "
        "write to the same tables, so their documents stay.",
    )
    timeout_seconds: int = pydantic.Field(
        default=6 * 60 * 60,
        gt=0,
        description="Fail the run if the deletes have not finished in this many seconds, including the wait "
        "for other mutations on the tables to finish first.",
    )


class MonthlyCleanupConfig(dagster.Config):
    team_ids: list[int] = pydantic.Field(
        default_factory=list,
        description="Only clean up these teams. Empty means every team with a period set in settings or a pass due. "
        "A listed team with neither is ignored.",
    )
    partitions: list[int] = pydantic.Field(
        default_factory=list,
        description="Only clean up these months, as YYYYMM (e.g. [202407]). Empty means every month that is due. "
        "A plan-period pass completes only in a run that lists no months.",
    )


_TEAM_CHUNK_SIZE = 1000


class PlanDeletionConfig(dagster.Config):
    team_ids: list[int] = pydantic.Field(
        default_factory=list,
        description="Only admit, update and pass these teams. Empty means every team.",
    )


@frozen
class PlanDeletionPasses:
    run_on: date
    due_team_ids: list[int]


@frozen
class PartitionCleanup:
    partition: int
    team_ids: list[int]


@frozen
class OldEventsCleanupPlan:
    partitions: list[PartitionCleanup]
    period_months_by_team: dict[int, int] = field(default_factory=dict)
    completed_pass_team_ids: list[int] = field(default_factory=list)


@frozen
class OldSessionsCleanupPlan:
    partitions: list[PartitionCleanup]
    completed_pass_team_ids: list[int] = field(default_factory=list)


@frozen
class SessionsPlacement:
    table: str
    cluster: ClickhouseCluster


# Every sessions table partitions by toYYYYMM of a session timestamp: the first event for v1, the
# session start from the uuidv7 session id for v2 and v3. A due events month therefore names the
# same partition here. A v2 or v3 session that starts in a due month keeps no row, even when it
# continues into the next month.
SESSIONS_RETENTION_TABLES: tuple[str, ...] = (
    SESSIONS_DATA_TABLE(),
    SHARDED_RAW_SESSIONS_DATA_TABLE(),
    SHARDED_RAW_SESSIONS_TABLE_V3(),
)
SATELLITE_SESSIONS_RETENTION_TABLES: tuple[str, ...] = (
    SESSIONS_TABLE_BASE_NAME,
    RAW_SESSIONS_TABLE_BASE_NAME,
    TABLE_BASE_NAME_V3,
)


def _sessions_placements(cluster: ClickhouseCluster) -> list[SessionsPlacement]:
    placements = [
        SessionsPlacement(table=table, cluster=cluster)
        for table in SESSIONS_RETENTION_TABLES
        if _any_node_has(cluster, table)
    ]
    # Deployed cloud keeps every sessions table on the sessions satellite, under its base name.
    # Other deployments have no such cluster, which is the gate the sessions v3 migrations use.
    if run_mode().is_deployed_cloud:
        satellite = cluster.sibling(settings.CLICKHOUSE_SESSIONS_CLUSTER, NodeRole.SESSIONS)
        placements.extend(
            SessionsPlacement(table=table, cluster=satellite)
            for table in SATELLITE_SESSIONS_RETENTION_TABLES
            if _any_node_has(satellite, table)
        )
    return placements


def _run_on_every_shard(cluster: ClickhouseCluster, runner: LightweightDeleteMutationRunner) -> None:
    shard_mutations = cluster.map_one_host_per_shard(runner).result()
    cluster.map_all_hosts_in_shards(
        {host.shard_num: mutation.wait for host, mutation in shard_mutations.items() if host.shard_num is not None}
    ).result()


def _yyyymm(moment: datetime) -> int:
    return moment.year * 100 + moment.month


def _start_of_month_after(partition: int) -> datetime:
    year, month = divmod(partition, 100)
    return datetime(year, month, 1) + relativedelta(months=1)


# Reads only team_id, person_id, timestamp, uuid and the target's ingestion-time column
# (DeletionTarget.inserted_at_column). Shared with the post-sweep count so what gets verified is
# exactly what got deleted.
#
# The person and adhoc arms bound both timestamp and inserted_at by the request's own created_at:
# a request can only name rows that were already ingested when it was made, and a row cannot be
# ingested before its event happened. A row ingested after the request is outside its scope and
# takes a new request to remove; counting such rows would let a tenant that keeps ingesting
# backdated events for a pending deletion fail verification for every tenant, and inserted_at is
# stamped server-side (writable_events does not even expose the column), so the bound cannot be
# forged the way the event timestamp can. NULL inserted_at predates the column and always counts.
# The event arm stays unbounded too: it names one uuid, so nothing can keep arriving under it, and a
# bound would skip a row that was still in the ingestion pipeline when the request was made and then
# mark the request verified with that row left behind.
# The team arm stays unbounded: ingestion for a deleted team stops with its token, so late rows
# there are pipeline stragglers the next run converges on, not a sustained obligation.
_PERSON_ARM = """(dictHas(%(pending_deletes_dictionary)s, (team_id, %(person_deletion_type)s, person_id))
        AND timestamp <= dictGet(%(pending_deletes_dictionary)s, 'created_at', (team_id, %(person_deletion_type)s, person_id))
        AND ({inserted_at} IS NULL OR {inserted_at} <= dictGet(%(pending_deletes_dictionary)s, 'created_at', (team_id, %(person_deletion_type)s, person_id))))"""
_TEAM_ARM = "(dictHas(%(pending_deletes_dictionary)s, (team_id, %(team_deletion_type)s, team_id)))"
_EVENT_ARM = "(dictHas(%(pending_deletes_dictionary)s, (team_id, %(event_deletion_type)s, uuid)))"
_ADHOC_ARM = """(dictHas(%(adhoc_event_deletes_dictionary)s, (team_id, uuid))
        AND ({inserted_at} IS NULL OR {inserted_at} <= dictGet(%(adhoc_event_deletes_dictionary)s, 'created_at', (team_id, uuid))))"""


def _any_of(*arms: str) -> str:
    return "or(\n    " + ",\n    ".join(arms) + "\n)"


_DELETE_PREDICATE_TEMPLATE = _any_of(_PERSON_ARM, _TEAM_ARM, _EVENT_ARM, _ADHOC_ARM)


def _delete_predicate(target: DeletionTarget) -> str:
    return _DELETE_PREDICATE_TEMPLATE.format(inserted_at=target.inserted_at_column)


# sharded_events_json writes deletes as patch parts. The team_id sets come from the dictionaries and
# lead the sorting key, so the read skips the granules of every team with nothing to delete.
_PATCH_PART_TEAM_FILTER = """
    AND (team_id IN (SELECT DISTINCT team_id FROM dictionary(%(pending_deletes_dictionary)s) WHERE deletion_type IN (%(person_deletion_type)s, %(team_deletion_type)s, %(event_deletion_type)s))
        OR team_id IN (SELECT team_id FROM dictionary(%(adhoc_event_deletes_dictionary)s)))"""


# Embedding documents are keyed by the id of the thing they describe, and an Event deletion's key is
# that same id, so the pending dictionary answers for both. Team deletions clear the team's documents.
_DOCUMENT_DELETE_PREDICATE = """or(
    dictHas(%(pending_deletes_dictionary)s, (team_id, %(event_deletion_type)s, document_id)),
    dictHas(%(pending_deletes_dictionary)s, (team_id, %(team_deletion_type)s, team_id))
)"""

ShardMutations = dict[int, MutationWaiters]
# Shard numbers are per cluster, so a sweep spanning two of them cannot key its waiters by shard
# alone. Keyed by cluster name and the role that owns its shards rather than by handle: the handle
# is recovered with ClickhouseCluster.sibling, which is memoized, and both survive the op boundary.
# The role has to travel with the name, or sibling hands back a default-role handle with no shards
# and the waits find nothing to wait on.
ClusterShardMutations = dict[tuple[str, NodeRole], ShardMutations]


@dataclass
class Table:
    @property
    @abc.abstractmethod
    def table_name(self) -> str:
        raise NotImplementedError()

    @property
    @abc.abstractmethod
    def qualified_name(self):
        raise NotImplementedError()


@dataclass(frozen=False)
class PendingDeletesTable(Table):
    """
    Represents a table storing pending deletions.
    """

    timestamp: datetime
    team_id: int | None = None

    @property
    def timestamp_isoformat(self) -> str:
        return self.timestamp.isoformat()

    @property
    def clickhouse_timestamp(self) -> str:
        return self.timestamp.strftime("%Y%m%d_%H%M%S")

    @property
    def table_name(self) -> str:
        return f"pending_deletes_{self.clickhouse_timestamp}"

    @property
    def qualified_name(self):
        return f"{settings.CLICKHOUSE_DATABASE}.{self.table_name}"

    @property
    def zk_path(self) -> str:
        ns_uuid = uuid.uuid4()
        testing = f"testing/{ns_uuid}/" if settings.TEST else ""
        return f"/clickhouse/tables/{testing}noshard/{self.table_name}"

    @property
    def create_table_query(self) -> str:
        return f"""
            CREATE TABLE IF NOT EXISTS {self.qualified_name}
            (
                id UInt64,
                deletion_type UInt8,
                key String,
                group_type_index Nullable(String),
                created_at DateTime64(6, 'UTC'),
                delete_verified_at Nullable(DateTime),
                created_by_id Nullable(String),
                team_id Int64
            )
            ENGINE = ReplicatedReplacingMergeTree('{self.zk_path}', '{{shard}}-{{replica}}')
            ORDER BY (team_id, deletion_type, key)
            SETTINGS replicated_can_become_leader = 1
        """

    @property
    def truncate_table_query(self) -> str:
        return f"TRUNCATE TABLE {self.qualified_name}"

    @property
    def drop_table_query(self) -> str:
        return f"DROP TABLE IF EXISTS {self.qualified_name}"

    def create(self, client: Client) -> None:
        client.execute(self.create_table_query)

    def truncate(self, client: Client) -> None:
        client.execute(self.truncate_table_query)

    def drop(self, client: Client) -> None:
        client.execute(self.drop_table_query)

    def exists(self, client: Client) -> bool:
        result = client.execute(
            f"SELECT count() FROM system.tables WHERE database = %(database)s AND name = %(table_name)s",
            {"database": settings.CLICKHOUSE_DATABASE, "table_name": self.table_name},
        )
        return bool(result[0][0]) if result else False

    @property
    def populate_query(self) -> str:
        return f"""
            INSERT INTO {self.qualified_name} (
                id,
                deletion_type,
                key,
                group_type_index,
                created_at,
                delete_verified_at,
                created_by_id,
                team_id
            )
            VALUES
        """


class AdhocEventDeletesTable(Table):
    @property
    def table_name(self) -> str:
        return ADHOC_EVENTS_DELETION_TABLE

    @property
    def qualified_name(self):
        return f"{settings.CLICKHOUSE_DATABASE}.{self.table_name}"

    def optimize(self, client: Client) -> None:
        # This is a pretty small table and has a TTL of 3 months, so we can optimize it.
        client.execute(f"OPTIMIZE TABLE {self.qualified_name} FINAL")


@dataclass(frozen=False)
class DeferredUuidQueueDeletesTable(Table):
    """The run-local copy of one claimed Postgres queue batch, with its explicit cutoffs."""

    token: str

    @property
    def table_name(self) -> str:
        return f"deferred_uuid_queue_deletes_{self.token}"

    @property
    def qualified_name(self):
        return f"{settings.CLICKHOUSE_DATABASE}.{self.table_name}"

    @property
    def zk_path(self) -> str:
        testing = f"testing/{self.token}/" if settings.TEST else ""
        return f"/clickhouse/tables/{testing}noshard/{self.table_name}"

    @property
    def create_table_query(self) -> str:
        return f"""
            CREATE TABLE IF NOT EXISTS {self.qualified_name}
            (
                team_id Int64,
                uuid UUID,
                created_at DateTime64(6, 'UTC'),
                is_deleted UInt8 DEFAULT 0
            )
            ENGINE = ReplicatedReplacingMergeTree('{self.zk_path}', '{{shard}}-{{replica}}')
            ORDER BY (team_id, uuid)
            SETTINGS replicated_can_become_leader = 1
        """

    @property
    def drop_table_query(self) -> str:
        return f"DROP TABLE IF EXISTS {self.qualified_name}"

    def create(self, client: Client) -> None:
        client.execute(self.create_table_query)

    def drop(self, client: Client) -> None:
        client.execute(self.drop_table_query)

    @property
    def populate_query(self) -> str:
        return f"""
            INSERT INTO {self.qualified_name} (team_id, uuid, created_at, is_deleted)
            VALUES
        """


@frozen
class PendingDeletesDictionary(Dictionary):
    source: PendingDeletesTable

    @property
    def name(self) -> str:
        return f"{self.source.table_name}_dictionary"

    @property
    def schema(self) -> str:
        return "team_id Int64, deletion_type UInt8, key String, created_at DateTime64(6, 'UTC')"

    @property
    def primary_key(self) -> str:
        return "team_id, deletion_type, key"

    @property
    def query(self) -> str:
        return f"SELECT team_id, deletion_type, key, created_at FROM {self.source.qualified_name}"

    def staged(self) -> StagedDictionary:
        return StagedDictionary(
            key=f"{self.name}.parquet",
            columns="team_id, deletion_type, key, created_at",
            structure=self.schema,
        )


@frozen
class AdhocEventDeletesDictionary(Dictionary):
    source: Table
    queue_claim: ClaimRef | None = None

    @property
    def name(self) -> str:
        return f"{self.source.table_name}_dictionary"

    @property
    def schema(self) -> str:
        return "team_id Int64, uuid UUID, created_at DateTime64(6, 'UTC')"

    @property
    def primary_key(self) -> str:
        return "team_id, uuid"

    @property
    def query(self) -> str:
        # Grouped rather than filtered with NOT IN: the source is a ReplacingMergeTree, so a key
        # inserted twice reads as two rows until a merge collapses them. The dictionary keeps one
        # row per key whichever way, but which one it keeps follows the order the source rows
        # arrive, and that order is not stable when a host parses a staged Parquet in parallel.
        # max(is_deleted) = 0 is the same exclusion the NOT IN subquery made, on one scan.
        return (
            f"SELECT team_id, uuid, toDateTime64(max(created_at), 6, 'UTC') AS created_at "
            f"FROM {self.source.qualified_name} GROUP BY team_id, uuid HAVING max(is_deleted) = 0"
        )

    def staged(self) -> StagedDictionary:
        return StagedDictionary(
            key=f"{self.name}.parquet",
            columns="team_id, uuid, created_at",
            structure=self.schema,
        )


@dagster.op(out=dagster.Out(dagster.Nothing))
def ensure_no_concurrent_deletes_run(context: dagster.OpExecutionContext) -> None:
    """Fail this run when a deletes run, an old events cleanup run, or a squash run is executing.

    Concurrent deletes runs share their dictionary names, so each run's delete mutations read
    whichever contents the other run loaded last, and mark_deletions_verified then claims
    deletions the sweep may not have performed. The old events cleanup mutates the same events
    tables, which reject new mutations while others are unfinished, so a cleanup run and a
    deletes run must not overlap either. Any other executing run blocks, deliberately
    without an election: ranking by creation time lets a run that was queued early and started
    late outrank a run already past this guard, and two runs then proceed together. Two racing
    starts can both fail here, which is safe and visible; the run-queue limit named on the job's
    concurrency tag is what removes that annoyance, not a smarter guard.

    A squash run blocks too. The weekly chain serializes squash before deletes because both
    issue heavy mutations on the same tables, and manual_deletes_job's preflight can go stale
    between its check and the sensor launching this run, so the launched run checks again here.
    This covers direct launchpad starts as well.
    """
    # A queued run has done nothing yet. Its own guard sees this run once it starts.
    blockers = describe_runs(
        context.instance,
        (deletes_job.name, monthly_retention_events_cleanup_job.name, squash_person_overrides.name),
        statuses=EXECUTING_RUN_STATUSES,
        exclude_run_id=context.run_id,
    )
    if blockers:
        restart = (
            "start a new run through manual_deletes_job"
            if context.job_name == deletes_job.name
            else f"start a new {context.job_name} run"
        )
        raise dagster.Failure(
            description="This run yields to: " + "; ".join(blockers) + ". "
            f"Wait for them to finish or cancel them, then {restart}."
        )


@dagster.op
def resolve_sweep_targets(context: dagster.OpExecutionContext, config: SweepTargetsConfig) -> list[str]:
    """The storage tables this run sweeps, decided once and handed to every op that dispatches.

    One decision rather than one per op: a sweep that creates a dictionary for a target it never
    mutates, or counts one it never swept, reports an erasure it did not perform. Returned as table
    names because the op boundary serializes them.

    Either name identifies a target, because an operator reaching for this mid-incident has the one
    from whichever error is in front of them, and a target's storage and read tables differ.
    """
    skipped = set(config.skip_targets)
    known = {name for target in PERSONAL_DATA_TARGETS for name in (target.data_table, target.read_table)}
    if unknown := skipped - known:
        raise dagster.Failure(
            description=f"unknown skip_targets: {sorted(unknown)}. Known names: {sorted(known)}. "
            f"Refusing rather than sweeping a target that was meant to be skipped."
        )

    swept = [
        target.data_table
        for target in PERSONAL_DATA_TARGETS
        if target.data_table not in skipped and target.read_table not in skipped
    ]
    left = [target.data_table for target in PERSONAL_DATA_TARGETS if target.data_table not in swept]

    context.add_output_metadata(
        {
            "swept_tables": dagster.MetadataValue.json(swept),
            "skipped_tables": dagster.MetadataValue.json(left),
        }
    )
    if left:
        context.log.warning(
            f"Leaving rows in place on {', '.join(left)}: skipped by config, and the requests "
            f"covering those rows are still marked verified. See {COVERAGE_DOC}."
        )
    return swept


def _targets_named(data_tables: Sequence[str]) -> tuple[DeletionTarget, ...]:
    """The registered targets whose storage table is listed, in registration order."""
    wanted = set(data_tables)
    return tuple(target for target in PERSONAL_DATA_TARGETS if target.data_table in wanted)


# How long a person deletion waits for squash when nothing is wrong: squash runs weekly with a
# cutoff two days before it starts.
EXPECTED_PERSON_DELETION_DELAY = timedelta(days=9)
WATERMARK_HOLDERS_LIMIT = 20


def _as_utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _watermark_holders(cluster: ClickhouseCluster, older_than: datetime) -> list[dict[str, str | int]]:
    query = Query(
        f"""
        SELECT team_id, count() AS rows, min(_timestamp) AS oldest
        FROM {PERSON_DISTINCT_ID_OVERRIDES_TABLE}
        WHERE _timestamp < %(older_than)s
        GROUP BY team_id
        ORDER BY oldest
        LIMIT {WATERMARK_HOLDERS_LIMIT}
        """,
        {"older_than": older_than.astimezone(UTC).replace(tzinfo=None)},
    )
    return [
        {"team_id": team_id, "rows": rows, "oldest": _as_utc(oldest).isoformat()}
        for team_id, rows, oldest in cluster.any_host_by_role(query, NodeRole.DATA).result()
    ]


@dagster.op(ins={"start_after": dagster.In(dagster.Nothing)})
def get_oldest_person_override_timestamp(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
) -> datetime:
    """Get the oldest person override timestamp from the person_distinct_id_overrides table."""

    query = f"""
    SELECT min(_timestamp) FROM {PERSON_DISTINCT_ID_OVERRIDES_TABLE}
    """
    [[result]] = cluster.any_host_by_role(lambda client: client.execute(query), NodeRole.DATA).result()

    # The holders only explain the watermark to staff, so a failed lookup must not stop the deletes.
    try:
        holders = _watermark_holders(cluster, timezone.now() - EXPECTED_PERSON_DELETION_DELAY)
    except Exception as error:
        context.log.warning(f"Could not list the teams that hold the watermark back: {error}")
        holders = []
    record_run(context, DeletionRunJob.DELETES, watermark=_as_utc(result), watermark_holders=holders)
    return result


@dagster.op
def create_pending_deletions_table(
    config: DeleteConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    oldest_person_override_timestamp: datetime,
) -> PendingDeletesTable:
    """
    Create a merge tree table in ClickHouse to store pending deletes.

    Important to note: we only get pending Person deletions for requests that happened before the oldest person override timestamp. The other type of deletions are not limited by this timestamp.
    """

    table = PendingDeletesTable(
        timestamp=oldest_person_override_timestamp,
        team_id=config.team_id,
    )
    cluster.map_all_hosts(table.create).result()
    return table


@dagster.op
def load_pending_deletions(
    context: dagster.OpExecutionContext,
    create_pending_deletions_table: PendingDeletesTable,
    cluster: dagster.ResourceParam[ClickhouseCluster],
) -> PendingDeletesTable:
    """Query postgres using django ORM to get pending deletions and insert directly into ClickHouse."""

    pending_deletions = AsyncDeletion.objects.filter(
        Q(deletion_type=DeletionType.Person, created_at__lte=create_pending_deletions_table.timestamp)
        | Q(deletion_type=DeletionType.Team)
        | Q(deletion_type=DeletionType.Event),
        delete_verified_at__isnull=True,
    )
    if create_pending_deletions_table.team_id:
        pending_deletions = pending_deletions.filter(team_id=create_pending_deletions_table.team_id)
    _record_loaded_and_skipped(context, create_pending_deletions_table)

    # Process and insert in chunks
    total_rows = 0
    for chunk in chunked(pending_deletions.iterator(), n=10000):
        cluster.any_host_by_role(
            Query(
                create_pending_deletions_table.populate_query,
                [
                    {
                        "id": deletion.id,
                        "deletion_type": deletion.deletion_type,
                        "key": deletion.key,
                        "group_type_index": deletion.group_type_index,
                        "created_at": deletion.created_at,
                        "delete_verified_at": deletion.delete_verified_at,
                        "created_by_id": str(deletion.created_by_id) if deletion.created_by_id else None,
                        "team_id": deletion.team_id,
                    }
                    for deletion in chunk
                ],
            ),
            NodeRole.DATA,
        ).result()
        total_rows += len(chunk)

    context.add_output_metadata(
        {
            "total_rows": dagster.MetadataValue.int(total_rows),
            "table_name": dagster.MetadataValue.text(create_pending_deletions_table.table_name),
        }
    )
    return create_pending_deletions_table


def _record_loaded_and_skipped(context: dagster.OpExecutionContext, table: PendingDeletesTable) -> None:
    unverified = AsyncDeletion.objects.filter(delete_verified_at__isnull=True)
    if table.team_id:
        unverified = unverified.filter(team_id=table.team_id)
    loaded = unverified.filter(
        Q(deletion_type=DeletionType.Person, created_at__lte=table.timestamp)
        | Q(deletion_type__in=[DeletionType.Team, DeletionType.Event])
    )
    skipped = unverified.filter(deletion_type=DeletionType.Person, created_at__gt=table.timestamp).aggregate(
        count=Count("id"), oldest=Min("created_at")
    )
    record_run(
        context,
        DeletionRunJob.DELETES,
        limited_to_team_id=table.team_id,
        loaded_counts={
            DeletionType(row["deletion_type"]).label: row["count"]
            for row in loaded.values("deletion_type").annotate(count=Count("id")).order_by()
        },
        skipped_person_deletions=skipped["count"],
        oldest_skipped_created_at=skipped["oldest"],
    )


@dagster.op
def create_deletes_dict(
    context: dagster.OpExecutionContext,
    load_pending_deletions: PendingDeletesTable,
    swept_targets: list[str],
    config: DeleteConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
) -> PendingDeletesDictionary:
    """Create a dictionary in ClickHouse to store pending event deletions."""

    # Wait for the table to be fully replicated
    def sync_replica(client: Client):
        client.execute(f"SYSTEM SYNC REPLICA {load_pending_deletions.qualified_name} STRICT")

    cluster.map_all_hosts(sync_replica).result()

    del_dict = PendingDeletesDictionary(
        source=load_pending_deletions,
        load_timeout=config.dictionary_load_timeout,
    )

    create_on_every_cluster(
        context,
        sweep_clusters(cluster, _targets_named(swept_targets)),
        del_dict,
        shards=config.shards,
        max_execution_time=config.max_execution_time,
        max_memory_usage=config.max_memory_usage,
    )
    return del_dict


def _create_deferred_uuid_queue_dict(
    context: dagster.OpExecutionContext,
    swept_targets: list[str],
    config: DeleteConfig,
    cluster: ClickhouseCluster,
) -> AdhocEventDeletesDictionary:
    ensure_store(CLICKHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, config.uuid_queue_batch_limit)
    token = f"{CLICKHOUSE_QUEUE_STORE_ID}_{claim.batch_id}" if claim is not None else f"empty_{uuid.uuid4().hex[:12]}"
    table = DeferredUuidQueueDeletesTable(token=token)
    cluster.map_all_hosts(table.create).result()
    if claim is not None and claim.cutoffs:
        rows = [
            {
                "team_id": cutoff.team_id,
                "uuid": str(cutoff.uuid),
                "created_at": cutoff.max_cutoff,
                "is_deleted": 0,
            }
            for cutoff in claim.cutoffs
        ]
        cluster.any_host_by_role(Query(table.populate_query, rows), NodeRole.DATA).result()

        def sync_replica(client: Client) -> None:
            client.execute(f"SYSTEM SYNC REPLICA {table.qualified_name} STRICT")

        cluster.map_all_hosts(sync_replica).result()

    claim_ref = (
        ClaimRef(
            store_id=claim.store_id,
            batch_id=claim.batch_id,
            operation_id=claim.operation_id,
            team_id=claim.team_id,
        )
        if claim is not None
        else None
    )
    del_dict = AdhocEventDeletesDictionary(
        source=table,
        load_timeout=config.dictionary_load_timeout,
        queue_claim=claim_ref,
    )
    create_on_every_cluster(
        context,
        sweep_clusters(cluster, _targets_named(swept_targets)),
        del_dict,
        shards=config.shards,
        max_execution_time=config.max_execution_time,
        max_memory_usage=config.max_memory_usage,
    )

    def count_ids(client: Client) -> int:
        result = client.execute(f"SELECT count() FROM {del_dict.qualified_name}")
        return result[0][0] if result else 0

    ids_added = cluster.any_host_by_role(count_ids, NodeRole.DATA).result()
    expected_ids = len(claim.cutoffs) if claim is not None else 0
    if ids_added != expected_ids:
        raise dagster.Failure(
            description=(
                f"Deferred UUID queue dictionary loaded {ids_added} rows, expected {expected_ids}; refusing to sweep"
            )
        )
    metadata = {
        "ids_added": dagster.MetadataValue.int(ids_added),
        "dictionary_name": dagster.MetadataValue.text(del_dict.qualified_name),
    }
    if claim is not None:
        metadata["deferred_uuid_queue_batch_id"] = dagster.MetadataValue.int(claim.batch_id)
    context.add_output_metadata(metadata)
    return del_dict


@dagster.op
def create_adhoc_event_deletes_dict(
    context: dagster.OpExecutionContext,
    swept_targets: list[str],
    config: DeleteConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
) -> AdhocEventDeletesDictionary:
    """Create a dictionary in ClickHouse to store pending event deletions."""
    if getattr(settings, "DEFERRED_UUID_DELETION_QUEUE_ENABLED", False):
        return _create_deferred_uuid_queue_dict(context, swept_targets, config, cluster)

    adhoc_event_deletions = AdhocEventDeletesTable()

    # Wait for the table to be fully replicated
    def sync_replica(client: Client):
        client.execute(f"SYSTEM SYNC REPLICA {adhoc_event_deletions.qualified_name} STRICT")

    cluster.map_all_hosts(sync_replica).result()

    del_dict = AdhocEventDeletesDictionary(
        source=adhoc_event_deletions,
        load_timeout=config.dictionary_load_timeout,
    )

    create_on_every_cluster(
        context,
        sweep_clusters(cluster, _targets_named(swept_targets)),
        del_dict,
        shards=config.shards,
        max_execution_time=config.max_execution_time,
        max_memory_usage=config.max_memory_usage,
    )

    # The dictionary holds identical data on every host, so count the loaded ids on a single
    # data node (verifying replica identity is the job of load_and_verify_adhoc_event_deletes_dictionary).
    def count_ids(client: Client) -> int:
        result = client.execute(f"SELECT count() FROM {del_dict.qualified_name}")
        return result[0][0] if result else 0

    ids_added = cluster.any_host_by_role(count_ids, NodeRole.DATA).result()

    context.add_output_metadata(
        {
            "ids_added": dagster.MetadataValue.int(ids_added),
            "dictionary_name": dagster.MetadataValue.text(del_dict.qualified_name),
        }
    )

    return del_dict


@dagster.op
def load_and_verify_deletes_dictionary(
    cluster: dagster.ResourceParam[ClickhouseCluster],
    dictionary: PendingDeletesDictionary,
    swept_targets: list[str],
) -> PendingDeletesDictionary:
    """Load the dictionary on every host of every cluster the mutations run on, and verify it."""
    load_and_verify_on_every_cluster(sweep_clusters(cluster, _targets_named(swept_targets)), dictionary)
    return dictionary


@dagster.op
def load_and_verify_adhoc_event_deletes_dictionary(
    cluster: dagster.ResourceParam[ClickhouseCluster],
    dictionary: AdhocEventDeletesDictionary,
    swept_targets: list[str],
) -> AdhocEventDeletesDictionary:
    """Load the dictionary on every host of every cluster the mutations run on, and verify it."""
    load_and_verify_on_every_cluster(sweep_clusters(cluster, _targets_named(swept_targets)), dictionary)
    return dictionary


def _delete_with_patch_parts(placement: TargetPlacement, parameters: dict[str, str | int]) -> None:
    """Delete from a patch-part target one partition at a time.

    A lightweight delete whose WHERE cannot be pruned holds a block number open in every partition
    until it finishes, which stalls merges across the table. One statement per partition, sent only to
    the shards that hold it, keeps that to a single partition. Each statement has finished writing its
    patch part when it returns, so nothing is left to wait on.
    """
    for partition_id, shards in sorted(shards_by_partition(placement).items()):
        runner = LightweightDeleteMutationRunner(
            table=placement.target.data_table,
            predicate=_delete_predicate(placement.target) + _PATCH_PART_TEAM_FILTER,
            parameters=parameters,
            partition=partition_id,
            patch_parts=True,
        )
        placement.cluster.map_any_host_in_shards(dict.fromkeys(shards, runner)).result()


@dagster.op
def delete_events(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    load_and_verify_deletes_dictionary: PendingDeletesDictionary,
    load_and_verify_adhoc_event_deletes_dictionary: AdhocEventDeletesDictionary,
    swept_targets: list[str],
) -> tuple[PendingDeletesDictionary, ClusterShardMutations]:
    """Delete events from every personal-data table, on whichever cluster stores each one."""

    def count_pending_deletes(client: Client) -> int:
        result = client.execute(
            f"""
            SELECT count()
            FROM {load_and_verify_deletes_dictionary.qualified_name}
            WHERE deletion_type IN ({DeletionType.Person}, {DeletionType.Team}, {DeletionType.Event})
            """
        )
        return result[0][0] if result else 0

    def count_pending_adhoc_deletes(client: Client) -> int:
        result = client.execute(
            f"""
            SELECT count() as pending
            FROM {load_and_verify_adhoc_event_deletes_dictionary.qualified_name}
            """
        )
        return result[0][0] if result else 0

    count_result = cluster.map_hosts_by_role(count_pending_deletes, NodeRole.DATA).result()
    count_adhoc_result = cluster.map_hosts_by_role(count_pending_adhoc_deletes, NodeRole.DATA).result()

    all_zero = all(count == 0 for count in count_result.values()) and all(
        count == 0 for count in count_adhoc_result.values()
    )
    if all_zero:
        context.add_output_metadata(
            {"events_deleted": dagster.MetadataValue.int(0), "message": "No pending deletions found"}
        )
        return (load_and_verify_deletes_dictionary, {})

    context.add_output_metadata(
        {
            "events_deleted": dagster.MetadataValue.int(sum(count_result.values())),
            "adhoc_events_deleted": dagster.MetadataValue.int(sum(count_adhoc_result.values())),
        }
    )

    # Every target this run sweeps must get the delete, or rows survive on the one that missed it.
    placements = resolve_placements(cluster, _targets_named(swept_targets))
    reuse_floor = _mutation_reuse_floor(cluster)
    parameters = _delete_predicate_params(
        load_and_verify_deletes_dictionary, load_and_verify_adhoc_event_deletes_dictionary
    )

    waiters: dict[tuple[str, NodeRole], dict[int, list[MutationWaiter]]] = {}
    for placement in placements:
        key = (placement.cluster.data_cluster_name, placement.cluster.shard_role)
        by_shard = waiters.setdefault(key, {})
        if placement.target.uses_patch_parts:
            _delete_with_patch_parts(placement, parameters)
            continue
        runner = LightweightDeleteMutationRunner(
            table=placement.target.data_table,
            predicate=_delete_predicate(placement.target),
            parameters=parameters,
            reuse_since=reuse_floor,
        )
        # placement.cluster, not the job's handle: the dictionary the predicate joins was created
        # on every cluster here, but the storage table only exists on this one.
        for host, mutation in placement.cluster.map_one_host_per_shard(runner).result().items():
            if host.shard_num is not None:
                by_shard.setdefault(host.shard_num, []).append(mutation)
    waiters = {key: by_shard for key, by_shard in waiters.items() if by_shard}

    cluster_mutations: ClusterShardMutations = {
        key: {shard_num: MutationWaiters(waiters=shard_waiters) for shard_num, shard_waiters in by_shard.items()}
        for key, by_shard in waiters.items()
    }

    return (load_and_verify_deletes_dictionary, cluster_mutations)


@dagster.op
def delete_event_documents(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    load_and_verify_deletes_dictionary: PendingDeletesDictionary,
) -> tuple[PendingDeletesDictionary, ClusterShardMutations]:
    """Delete the embedding documents of the events and teams queued for deletion.

    An event queued by an `AsyncDeletion` of type `Event` may have had its text embedded into the
    per-model `document_embeddings` tables under `document_id` equal to the event uuid, and those
    rows carry the text itself, so they go with the event. A deleted team's documents go with the team.
    """

    def count_pending_deletes(client: Client) -> int:
        result = client.execute(
            f"""
            SELECT count()
            FROM {load_and_verify_deletes_dictionary.qualified_name}
            WHERE deletion_type IN ({DeletionType.Event}, {DeletionType.Team})
            """
        )
        return result[0][0] if result else 0

    pending = cluster.any_host_by_role(count_pending_deletes, NodeRole.DATA).result()
    if pending == 0:
        context.add_output_metadata({"pending_deletes": dagster.MetadataValue.int(0)})
        return (load_and_verify_deletes_dictionary, {})

    context.add_output_metadata({"pending_deletes": dagster.MetadataValue.int(pending)})

    reuse_floor = _mutation_reuse_floor(cluster)
    by_shard: dict[int, list[MutationWaiter]] = {}
    for table in _present_document_embedding_tables(cluster):
        runner = LightweightDeleteMutationRunner(
            table=table.sharded_table,
            predicate=_DOCUMENT_DELETE_PREDICATE,
            parameters=_document_delete_predicate_params(load_and_verify_deletes_dictionary),
            reuse_since=reuse_floor,
        )
        for host, mutation in cluster.map_one_host_per_shard(runner).result().items():
            if host.shard_num is not None:
                by_shard.setdefault(host.shard_num, []).append(mutation)

    cluster_mutations: ClusterShardMutations = {
        (cluster.data_cluster_name, cluster.shard_role): {
            shard_num: MutationWaiters(waiters=shard_waiters) for shard_num, shard_waiters in by_shard.items()
        }
    }
    return (load_and_verify_deletes_dictionary, cluster_mutations)


def delete_team_data(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    table_name,
    load_and_verify_deletes_dictionary: PendingDeletesDictionary,
) -> tuple[PendingDeletesDictionary, MutationWaiter | None]:
    """Delete data from the specified table for teams pending deletion."""

    def count_pending_deletes(client: Client) -> int:
        result = client.execute(
            f"""
            SELECT count()
            FROM {load_and_verify_deletes_dictionary.qualified_name}
            WHERE deletion_type IN ({DeletionType.Team})
            """
        )
        return result[0][0] if result else 0

    count_result = cluster.map_hosts_by_role(count_pending_deletes, NodeRole.DATA).result()

    all_zero = all(count == 0 for count in count_result.values())
    if all_zero:
        context.add_output_metadata(
            {
                "table_name": dagster.MetadataValue.text(table_name),
                "teams_deleted": dagster.MetadataValue.int(0),
                "message": "No pending deletions found",
            }
        )
        return (load_and_verify_deletes_dictionary, None)

    context.add_output_metadata(
        {
            "table_name": dagster.MetadataValue.text(table_name),
            "teams_deleted": dagster.MetadataValue.int(sum(count_result.values())),
        }
    )

    delete_mutation_runner = LightweightDeleteMutationRunner(
        table=table_name,
        predicate="dictHas(%(dictionary)s, (team_id, %(team_deletion_type)s, team_id))",
        parameters={
            "dictionary": load_and_verify_deletes_dictionary.qualified_name,
            "team_deletion_type": DeletionType.Team,
        },
        reuse_since=_mutation_reuse_floor(cluster),
    )

    # This mutation run on any host because it will be replicated to all shards since
    # these are replicated, non-sharded tables.
    mutation = cluster.any_host(delete_mutation_runner).result()

    return (load_and_verify_deletes_dictionary, mutation)


def delete_team_data_from(
    table: str,
) -> dagster.OpDefinition:
    @dagster.op(name=f"delete_team_data_from_{table}")
    def delete_team_data_from_op(
        context: dagster.OpExecutionContext,
        cluster: dagster.ResourceParam[ClickhouseCluster],
        load_and_verify_deletes_dictionary: PendingDeletesDictionary,
    ) -> tuple[PendingDeletesDictionary, MutationWaiter | None]:
        return delete_team_data(
            context,
            cluster,
            table,
            load_and_verify_deletes_dictionary,
        )

    return delete_team_data_from_op


@dagster.op
def wait_for_delete_mutations_in_shards(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    delete_mutations: tuple[PendingDeletesDictionary, ClusterShardMutations],
) -> PendingDeletesDictionary:
    pending_deletes_dict, cluster_mutations = delete_mutations

    for (cluster_name, shard_role), shard_mutations in cluster_mutations.items():
        # Shared with the squash, which is where the retry comes from: under replication lag a
        # mutation can be briefly invisible on a shard, and that used to fail the whole run.
        wait_for_mutations_on_shards(cluster.sibling(cluster_name, shard_role), shard_mutations)

    return pending_deletes_dict


@dagster.op
def wait_for_delete_mutations_in_all_hosts(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    delete_mutations: tuple[PendingDeletesDictionary, MutationWaiter | None],
) -> PendingDeletesDictionary:
    pending_deletes_dict, mutation = delete_mutations

    if mutation:
        cluster.map_all_hosts(mutation.wait).result()

    return pending_deletes_dict


@dataclass
class VerifiedDeletionResources:
    pending_deletions_dictionary: PendingDeletesDictionary
    adhoc_event_deletes_dictionary: AdhocEventDeletesDictionary


def _present_document_embedding_tables(cluster: ClickhouseCluster) -> list[DocumentEmbeddingTable]:
    """The embeddings tables that exist here: the Python registry can name a model whose migration has not landed.

    Present on any shard host counts, as for the registered targets: a table missing from some hosts
    makes the mutation fail loudly there, which beats skipping the deletion.
    """
    return [table for table in document_embedding_tables() if _any_node_has(cluster, table.sharded_table)]


def _document_delete_predicate_params(pending_deletes_dictionary: "PendingDeletesDictionary") -> dict[str, str | int]:
    return {
        "pending_deletes_dictionary": pending_deletes_dictionary.qualified_name,
        "event_deletion_type": DeletionType.Event,
        "team_deletion_type": DeletionType.Team,
    }


def _delete_predicate_params(
    pending_deletes_dictionary: "PendingDeletesDictionary",
    adhoc_event_deletes_dictionary: "AdhocEventDeletesDictionary",
) -> dict[str, str | int]:
    return {
        "pending_deletes_dictionary": pending_deletes_dictionary.qualified_name,
        "person_deletion_type": DeletionType.Person,
        "team_deletion_type": DeletionType.Team,
        "event_deletion_type": DeletionType.Event,
        "adhoc_event_deletes_dictionary": adhoc_event_deletes_dictionary.qualified_name,
    }


def _mutation_reuse_floor(cluster: ClickhouseCluster) -> datetime:
    """A ClickHouse clock reading to bound mutation reuse by; see MutationRunner.reuse_since.

    Read from ClickHouse rather than here so it compares against ``system.mutations.create_time``
    on the same clock. A reading slightly ahead of a host costs a duplicate mutation, which is
    idempotent; one behind would let a previous run's mutation be adopted, which is the failure
    this floor exists to stop.
    """
    rows = cluster.any_host_by_role(Query("SELECT now()"), NodeRole.DATA).result()
    return rows[0][0]


def _rows_from_any_host(cluster: ClickhouseCluster, query: Query) -> list:
    return [cluster.any_host_by_role(query, NodeRole.DATA).result()]


def _rows_per_shard(cluster: ClickhouseCluster, query: Query) -> list:
    return list(cluster.map_one_host_per_shard(query).result().values())


_SURVIVOR_COUNT_ATTEMPTS = 3


def _count_through(
    context: dagster.OpExecutionContext,
    runner: Callable[[Query], list],
    table: str,
    params: dict[str, str | int],
    max_execution_time: int,
    predicate: str,
) -> int | None:
    """Survivors on ``table``, or None when no attempt could complete.

    None is deliberately not zero: a count that errored or ran out of time says nothing about
    whether rows remain, so mark_deletions_verified logs the table as unchecked. Each attempt gets the
    full time budget, and the runner picks a host per call, so a retry also routes around a single
    slow or sick host.
    """
    query = Query(
        surviving_rows_sql(table, predicate),
        params,
        settings={"max_execution_time": str(max_execution_time)},
    )
    for attempt in range(1, _SURVIVOR_COUNT_ATTEMPTS + 1):
        try:
            return sum(int(rows[0][0]) if rows else 0 for rows in runner(query))
        except Exception as e:
            context.log.warning(
                f"Could not count what survived the sweep in {table} "
                f"(attempt {attempt}/{_SURVIVOR_COUNT_ATTEMPTS}): {e}"
            )
    return None


def _count_unswept_rows(
    context: dagster.OpExecutionContext,
    cluster: ClickhouseCluster,
    targets: Sequence[DeletionTarget],
    pending_deletes_dictionary: "PendingDeletesDictionary",
    adhoc_event_deletes_dictionary: "AdhocEventDeletesDictionary",
    max_execution_time: int,
    verification_team_id: int | None = None,
) -> dict[str, int | None]:
    """Count rows this run was supposed to remove and that are still readable, per table.

    Two counts, because neither alone is trustworthy.

    The Distributed proxy sees rows no mutation reached, including a shard this handle does not
    enumerate. But it only reads the cluster its engine names, and this repo builds the events_json
    proxy against CLICKHOUSE_CLUSTER, so on a deployment whose storage moved elsewhere the proxy
    can read an empty table and report a clean sweep.

    So a target stored on another cluster is also counted on its storage table, through the handle
    that holds it. That answers "did the mutation we dispatched actually remove these" without
    depending on how the proxy is defined. Targets on the job's own cluster skip it, since there
    the proxy already names the cluster the rows are on.

    Proving zero survivors is a full scan of the events tables, so each count is bounded rather
    than left to run for as long as it takes.
    """
    params = _delete_predicate_params(pending_deletes_dictionary, adhoc_event_deletes_dictionary)
    if verification_team_id is not None:
        params["verification_team_id"] = verification_team_id
    counts: dict[str, int | None] = {}
    for placement in resolve_placements(cluster, targets):
        predicate = _delete_predicate(placement.target)
        if verification_team_id is not None:
            predicate += " AND team_id = %(verification_team_id)s"
        counts[placement.target.read_table] = _count_through(
            context,
            partial(_rows_from_any_host, cluster),
            placement.target.read_table,
            params,
            max_execution_time,
            predicate=predicate,
        )
        if placement.cluster is not cluster:
            counts[placement.target.data_table] = _count_through(
                context,
                partial(_rows_per_shard, placement.cluster),
                placement.target.data_table,
                params,
                max_execution_time,
                predicate=predicate,
            )
    document_params = _document_delete_predicate_params(pending_deletes_dictionary)
    document_predicate = _DOCUMENT_DELETE_PREDICATE
    if verification_team_id is not None:
        document_params["verification_team_id"] = verification_team_id
        document_predicate += " AND team_id = %(verification_team_id)s"
    for table in _present_document_embedding_tables(cluster):
        counts[table.distributed_table] = _count_through(
            context,
            partial(_rows_from_any_host, cluster),
            table.distributed_table,
            document_params,
            max_execution_time,
            predicate=document_predicate,
        )
    return counts


@dagster.op
def mark_deletions_verified(
    context: dagster.OpExecutionContext,
    swept_targets: list[str],
    config: DeleteConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    pending_deletions_dictionary: PendingDeletesDictionary,
    adhoc_event_deletes_dictionary: AdhocEventDeletesDictionary,
) -> VerifiedDeletionResources:
    queue_mode = isinstance(adhoc_event_deletes_dictionary.source, DeferredUuidQueueDeletesTable)
    queue_claim = adhoc_event_deletes_dictionary.queue_claim
    unswept = _count_unswept_rows(
        context,
        cluster,
        _targets_named(swept_targets),
        pending_deletions_dictionary,
        adhoc_event_deletes_dictionary,
        config.verification_max_execution_time,
        verification_team_id=queue_claim.team_id if queue_claim is not None else None,
    )
    metadata = {"unswept_rows": dagster.MetadataValue.json(unswept)}
    if queue_mode:
        if queue_claim is not None:
            unverified = {table: count for table, count in unswept.items() if count != 0}
            if unverified:
                raise dagster.Failure(
                    description=(
                        "Deferred UUID queue batch verification failed: "
                        + ", ".join(f"{table}={count}" for table, count in unverified.items())
                    )
                )
            verify_batch(queue_claim.store_id, queue_claim.batch_id)
            ack = acknowledge_batch(queue_claim.store_id, queue_claim.batch_id)
            try:
                close_operation(queue_claim.operation_id)
            except OperationIncomplete:
                context.log.info("Deferred UUID queue operation remains open after acknowledgement")
            metadata["deferred_uuid_queue_acknowledged"] = dagster.MetadataValue.int(ack.newly_acknowledged)
            metadata["deferred_uuid_queue_batch_id"] = dagster.MetadataValue.int(queue_claim.batch_id)
    else:
        # Reported, never raised, and a non-zero count is not on its own evidence this job skipped work.
        #
        # Every mutation is waited to completion before this op runs, and the person and adhoc arms of
        # the predicate only match rows ingested at or before their request's created_at. That scope
        # closes when the mutation finishes, so a survivor those arms still match would mean ClickHouse
        # did not apply a mutation it reported as done.
        #
        # The team and event arms carry no such bound, deliberately: a row can arrive after the mutation
        # was enqueued and still match one. A count that finds those is an ordinary straggler
        # the next sweep converges on, so failing the run on it would stall the queue on live ingestion.
        #
        # An unknown count is this check's usual outcome regardless. No branch of the predicate can use
        # an index, because each keys a dictionary on team_id and a dictionary lookup is opaque to the
        # primary key, so counting survivors on events reads the whole table and exhausts every attempt
        # against the cluster's read-bytes limit rather than its time budget. Narrowing the count to the
        # teams the dictionaries name is what would make it affordable, and worth gating on.
        survivors = {table: count for table, count in unswept.items() if count}
        if survivors:
            context.log.error(
                "The sweep finished and rows it should have removed are still readable: "
                + ", ".join(f"{table}={count}" for table, count in survivors.items())
                + f". Marking these requests verified anyway. See {COVERAGE_DOC}."
            )
        uncounted = sorted(table for table, count in unswept.items() if count is None)
        if uncounted:
            context.log.error(
                "No survivor count attempt completed on: "
                + ", ".join(uncounted)
                + f". Marking these requests verified without that check. See {COVERAGE_DOC}."
            )

    now = timezone.now()
    deletion_ids = [
        id
        for (id,) in cluster.any_host_by_role(
            Query(f"SELECT id FROM {pending_deletions_dictionary.source.qualified_name}"), node_role=NodeRole.DATA
        ).result()
    ]
    for chunk in chunked(deletion_ids, n=10000):
        AsyncDeletion.objects.filter(id__in=chunk).update(delete_verified_at=now)

    if not queue_mode:
        # Mark adhoc event deletes as verified
        def mark_adhoc_event_deletes_done(client: Client) -> None:
            client.execute(f"""
                INSERT INTO {adhoc_event_deletes_dictionary.source.qualified_name} (team_id, uuid, created_at, deleted_at, is_deleted)
                SELECT team_id, uuid, created_at, now64(), 1
                FROM {adhoc_event_deletes_dictionary.qualified_name}
            """)

        cluster.any_host(mark_adhoc_event_deletes_done).result()

    context.add_output_metadata(metadata)
    return VerifiedDeletionResources(pending_deletions_dictionary, adhoc_event_deletes_dictionary)


@dagster.op
def cleanup_delete_assets(
    cluster: dagster.ResourceParam[ClickhouseCluster],
    swept_targets: list[str],
    config: DeleteConfig,
    resources: VerifiedDeletionResources,
) -> bool:
    """Clean up temporary tables and mark deletions as verified."""
    # Drop the dictionary and table using the table object
    if not config.cleanup:
        dagster.get_dagster_logger().info("Skipping cleanup as cleanup is disabled")
        return True

    # Must drop dict first. Every cluster the mutations ran on carries a copy of each dictionary;
    # only the job's own cluster carries the source table the staged object was exported from.
    for handle in sweep_clusters(cluster, _targets_named(swept_targets)):
        handle.map_all_hosts(resources.pending_deletions_dictionary.drop).result()
        handle.map_all_hosts(resources.adhoc_event_deletes_dictionary.drop).result()

    cluster.map_all_hosts(resources.pending_deletions_dictionary.source.drop).result()
    adhoc_source = resources.adhoc_event_deletes_dictionary.source
    if isinstance(adhoc_source, DeferredUuidQueueDeletesTable):
        cluster.map_all_hosts(adhoc_source.drop).result()
    elif isinstance(adhoc_source, AdhocEventDeletesTable):
        cluster.any_host_by_role(adhoc_source.optimize, NodeRole.DATA, Workload.ONLINE).result()
    else:
        raise dagster.Failure(description=f"Unknown event deletion dictionary source {adhoc_source!r}")

    return True


@dagster.op
def record_deletes_run_succeeded(context: dagster.OpExecutionContext, cleaned_up: bool) -> None:
    record_run_succeeded(context, DeletionRunJob.DELETES)


@dagster.failure_hook
def record_deletes_run_failure(context: dagster.HookContext) -> None:
    record_run_failed(context, DeletionRunJob.DELETES)


@dagster.job(
    hooks={record_deletes_run_failure},
    tags={
        "owner": JobOwners.TEAM_CLICKHOUSE.value,
        # For a run-queue limit of 1 in Dagster deployment settings, so a second run queues
        # instead of racing the guard; clickhouse_deletion_sweep_concurrency is the matched
        # example. ensure_no_concurrent_deletes_run enforces mutual exclusion regardless.
        "deletes_job_concurrency": "v1",
    },
)
def deletes_job():
    """Job that handles deletion of events."""
    # Prepare requested deletions data
    oldest_override_timestamp = get_oldest_person_override_timestamp(start_after=ensure_no_concurrent_deletes_run())
    swept_targets = resolve_sweep_targets()
    deletions_table = load_pending_deletions(create_pending_deletions_table(oldest_override_timestamp))
    pending_deletes_dictionary = load_and_verify_deletes_dictionary(
        create_deletes_dict(deletions_table, swept_targets), swept_targets
    )
    adhoc_event_deletes_dictionary = load_and_verify_adhoc_event_deletes_dictionary(
        create_adhoc_event_deletes_dict(swept_targets), swept_targets
    )

    # Delete all data requested
    delete_mutations = delete_events(pending_deletes_dictionary, adhoc_event_deletes_dictionary, swept_targets)
    pending_deletes_dictionary = wait_for_delete_mutations_in_shards(delete_mutations)
    document_mutations = delete_event_documents(pending_deletes_dictionary)
    pending_deletes_dictionary = wait_for_delete_mutations_in_shards.alias("wait_for_document_delete_mutations")(
        document_mutations
    )

    for table in [
        PERSON_DISTINCT_ID2_TABLE,
        PERSONS_TABLE,
        GROUPS_TABLE,
        # Disable cohortpeople data deletion for now, the mutations run here overload the cluster pretty badly
        # "cohortpeople",
        PERSON_STATIC_COHORT_TABLE,
        PLUGIN_LOG_ENTRIES_TABLE,
    ]:
        # NOTE: the reassignment of `pending_deletes_dictionary` below causes these ops to be run serially, since the
        # input to each step is the output of the previous step
        delete_mutations = delete_team_data_from(table)(pending_deletes_dictionary)
        pending_deletes_dictionary = wait_for_delete_mutations_in_all_hosts(delete_mutations)

    verified_deletion_resources = mark_deletions_verified(
        swept_targets, pending_deletes_dictionary, adhoc_event_deletes_dictionary
    )

    # Clean up
    record_deletes_run_succeeded(cleanup_delete_assets(swept_targets, verified_deletion_resources))


# What every sensor-launched deletes_job run carries. retry_max_attempts is raised because
# mutation waits can span hours, so a run sees more transient per-host failures than the default
# allows. manual_deletes_job exists so hand-started runs go through this config too.
DELETES_RUN_CONFIG = {"resources": {"cluster": {"config": {"retry_max_attempts": 20}}}}


@dagster.run_status_sensor(
    run_status=dagster.DagsterRunStatus.SUCCESS,
    monitored_jobs=[squash_person_overrides],
    request_job=deletes_job,
)
def run_deletes_after_squash(context):
    return dagster.RunRequest(
        run_key=None,
        run_config=DELETES_RUN_CONFIG,
    )


@dagster.op
def ensure_deletes_job_can_start(context: dagster.OpExecutionContext) -> None:
    """Fail when launching deletes_job now would collide with an active or imminent run.

    A concurrent deletes_job run is the collision the in-job guard exists for; failing here
    reports it before a run is even launched. A squash run means the weekly chain is already in
    motion and will launch deletes_job itself on success, so starting one by hand now would race
    it. An old events cleanup run would make the launched run fail its in-job guard. Another
    manual trigger means someone else already asked for a run.
    """
    # Unlike the in-job guard, queued and not-started runs count here. This check asks whether
    # launching another run would collide, not which of two started runs came first.
    blockers = describe_runs(
        context.instance,
        (deletes_job.name, monthly_retention_events_cleanup_job.name, squash_person_overrides.name, context.job_name),
        exclude_run_id=context.run_id,
    )
    if blockers:
        raise dagster.Failure(
            description="deletes_job cannot start while these runs are active: "
            + "; ".join(blockers)
            + ". Wait for them to finish, then run manual_deletes_job again."
        )


@dagster.job(tags={"owner": JobOwners.TEAM_CLICKHOUSE.value})
def manual_deletes_job():
    """Start a deletes_job run the way the weekly chain does.

    Launch this instead of deletes_job itself. It checks that no deletes_job, old events cleanup
    or squash run is in flight, and its success makes run_deletes_after_manual_trigger request a real deletes_job run
    with DELETES_RUN_CONFIG. Launching deletes_job directly skips both: the launchpad defaults
    carry none of that config, and nothing checks the weekly chain before the in-job guard fails
    the run mid-flight.
    """
    ensure_deletes_job_can_start()


@dagster.run_status_sensor(
    run_status=dagster.DagsterRunStatus.SUCCESS,
    monitored_jobs=[manual_deletes_job],
    request_job=deletes_job,
    # Enabled on registration: a stopped sensor would let manual_deletes_job succeed while
    # launching nothing, which reads as a started run that never appears.
    default_status=dagster.DefaultSensorStatus.RUNNING,
    minimum_interval_seconds=60,
)
def run_deletes_after_manual_trigger(context: dagster.RunStatusSensorContext) -> dagster.RunRequest:
    # The run_key makes each manual_deletes_job success launch at most one deletes_job run.
    return dagster.RunRequest(run_key=context.dagster_run.run_id, run_config=DELETES_RUN_CONFIG)


_TEAM_PRODUCT_DOCUMENTS_PREDICATE = "team_id = %(team_id)s AND product = %(product)s"
_MUTATION_POLL_SECONDS = 15.0
_DOCUMENT_COUNT_MAX_EXECUTION_TIME = 300


def _team_product_document_tables(cluster: ClickhouseCluster) -> list[str]:
    """The sharded tables that can hold a document: every model table, and the buffer that feeds them."""
    tables = [table.sharded_table for table in _present_document_embedding_tables(cluster)]
    buffer = document_embeddings_buffer_table()
    if _any_node_has(cluster, buffer):
        tables.append(buffer)
    return tables


def _count_documents_per_table(
    context: dagster.OpExecutionContext,
    cluster: ClickhouseCluster,
    tables: list[str],
    parameters: dict[str, str | int],
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in tables:
        count = _count_through(
            context,
            partial(_rows_per_shard, cluster),
            f"{settings.CLICKHOUSE_DATABASE}.{table}",
            parameters,
            _DOCUMENT_COUNT_MAX_EXECUTION_TIME,
            predicate=_TEAM_PRODUCT_DOCUMENTS_PREDICATE,
        )
        # A count that did not finish proves nothing either way, so it must not read as zero.
        if count is None:
            raise dagster.Failure(description=f"Could not count the documents in {table}")
        counts[table] = count
    return counts


def _wait_until(waiters: MutationWaiters, deadline: float) -> Callable[[Client], None]:
    def wait(client: Client) -> None:
        while not waiters.is_done(client):
            if time.monotonic() > deadline:
                raise dagster.Failure(
                    description=f"Mutations {[w.mutation_ids for w in waiters.waiters]} did not finish in time"
                )
            time.sleep(_MUTATION_POLL_SECONDS)

    return wait


@dagster.op
def delete_team_product_documents(
    context: dagster.OpExecutionContext,
    config: TeamProductDocumentsDeleteConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
) -> None:
    """Delete the embedding documents of one team for one product, and fail if any survive.

    The event sweep matches a document to an event only when `document_id` is the event uuid. The AI
    observability summaries use `<trace or generation id>::<job id>`, so an event deletion leaves
    them in place until the table TTL drops them. This job removes them on request.
    """
    parameters: dict[str, str | int] = {"team_id": config.team_id, "product": config.product}
    tables = _team_product_document_tables(cluster)

    # The delete and the survivor count read the same product value, so a misspelled product
    # deletes nothing and still reports zero survivors. Refuse it before deleting instead.
    found = _count_documents_per_table(context, cluster, tables, parameters)
    context.add_output_metadata({"documents_found": dagster.MetadataValue.json(found)})
    if not any(found.values()):
        products: set[str] = set()
        for table in tables:
            query = Query(
                f"SELECT DISTINCT product FROM {settings.CLICKHOUSE_DATABASE}.{table} WHERE team_id = %(team_id)s",
                parameters,
            )
            for rows in cluster.map_one_host_per_shard(query).result().values():
                products.update(row[0] for row in rows)
        raise dagster.Failure(
            description=f"Team {config.team_id} has no documents for product {config.product!r}. "
            f"Products with documents for this team: {sorted(products)}. Check the product name. "
            "If an earlier run already deleted them, there is nothing left to do."
        )

    deadline = time.monotonic() + config.timeout_seconds
    reuse_floor = _mutation_reuse_floor(cluster)
    by_shard: dict[int, list[MutationWaiter]] = {}
    for table in tables:
        runner = LightweightDeleteMutationRunner(
            table=table,
            predicate=_TEAM_PRODUCT_DOCUMENTS_PREDICATE,
            parameters=parameters,
            reuse_since=reuse_floor,
            # The runners start one after another, so each gets only what is left of the shared deadline.
            # A zero timeout means no limit, so the floor keeps an expired deadline from lifting it.
            capacity_timeout=max(1.0, deadline - time.monotonic()),
        )
        for host, mutation in cluster.map_one_host_per_shard(runner).result().items():
            if host.shard_num is not None:
                by_shard.setdefault(host.shard_num, []).append(mutation)

    # Under replication lag a mutation can be briefly invisible on a replica, as in wait_for_mutations_on_shards.
    retry_policy = RetryPolicy(max_attempts=3, delay=10.0, exceptions=(MutationNotFound,))
    cluster.map_all_hosts_in_shards(
        {
            shard_num: retry_policy(_wait_until(MutationWaiters(waiters=waiters), deadline))
            for shard_num, waiters in by_shard.items()
        }
    ).result()

    surviving = _count_documents_per_table(context, cluster, tables, parameters)
    context.add_output_metadata({"surviving_documents": dagster.MetadataValue.json(surviving)})
    if any(surviving.values()):
        raise dagster.Failure(
            description=f"Documents of team {config.team_id} for product {config.product!r} survived the delete: {surviving}"
        )


@dagster.job(tags={"owner": JobOwners.TEAM_CLICKHOUSE.value})
def delete_team_product_documents_job():
    """Delete the embedding documents of one team for one product, e.g. to complete a data deletion request."""
    delete_team_product_documents()


def _plan_teams(teams: QuerySet[Team]) -> Iterator[Team]:
    return (
        teams.order_by("organization_id", "id")
        .only("id", "organization_id", "event_retention_months")
        .iterator(chunk_size=_TEAM_CHUNK_SIZE)
    )


@dagster.op(ins={"start_after": dagster.In(dagster.Nothing)})
def update_plan_deletions(context: dagster.OpExecutionContext, config: PlanDeletionConfig) -> PlanDeletionPasses:
    """Give a pass to each team that deletes past its default period, remove the others', and find the passes due."""
    today = cleanup_date()
    teams = Team.objects.filter(id__in=config.team_ids) if config.team_ids else Team.objects.all()
    plans = [team_plan(team) for team in _plan_teams(teams) if should_delete_past_default_period(team)]
    rows = (
        TeamEventsPlanDeletion.objects.filter(team_id__in=config.team_ids)
        if config.team_ids
        else TeamEventsPlanDeletion.objects.all()
    )
    removed = sorted(set(rows.values_list("team_id", flat=True)) - {plan.team_id for plan in plans})
    for team_ids in chunked(removed, _TEAM_CHUNK_SIZE):
        TeamEventsPlanDeletion.objects.filter(team_id__in=team_ids).delete()

    states: dict[int, PlanDeletionState] = {}
    for chunk in chunked(plans, _TEAM_CHUNK_SIZE):
        with transaction.atomic():
            states.update(reschedule_plan_deletions(chunk, today))
    due_team_ids = sorted(team_id for team_id, state in states.items() if state.next_deletion_on <= today)

    context.add_output_metadata(
        {
            "deleting_teams": dagster.MetadataValue.int(len(plans)),
            "removed_passes": dagster.MetadataValue.int(len(removed)),
            "passes_due": dagster.MetadataValue.int(len(due_team_ids)),
        }
    )
    return PlanDeletionPasses(run_on=today, due_team_ids=due_team_ids)


def _still_due_pass_months(passes: PlanDeletionPasses) -> dict[int, int]:
    rows = TeamEventsPlanDeletion.objects.filter(team_id__in=passes.due_team_ids, next_deletion_on__lte=passes.run_on)
    pass_months = dict(rows.values_list("team_id", "months"))
    periods = retention_periods([team_plan(team) for team in _plan_teams(Team.objects.filter(id__in=pass_months))])
    return {team_id: max(months, periods.get(team_id, months)) for team_id, months in pass_months.items()}


def _planned_partitions(
    context: dagster.OpExecutionContext, team_months: set[tuple[int, int]], cutoff_partitions: dict[int, int]
) -> list[PartitionCleanup]:
    teams_by_partition: dict[int, list[int]] = defaultdict(list)
    for team_id, partition in sorted(team_months):
        if partition < cutoff_partitions[team_id]:
            teams_by_partition[partition].append(team_id)
    partitions = [
        PartitionCleanup(partition=partition, team_ids=team_ids)
        for partition, team_ids in sorted(teams_by_partition.items(), reverse=True)
    ]
    for item in partitions:
        context.log.info(f"{item.partition}: teams {item.team_ids}")
    context.add_output_metadata(
        {
            "teams": dagster.MetadataValue.int(len(cutoff_partitions)),
            "partitions": dagster.MetadataValue.int(len(partitions)),
        }
    )
    return partitions


def _deleted_partitions_metadata(partitions: list[PartitionCleanup]) -> dict[str, dagster.MetadataValue]:
    return {
        "partitions_processed": dagster.MetadataValue.int(len(partitions)),
        "team_ids": dagster.MetadataValue.text(
            ", ".join(str(tid) for tid in sorted({tid for item in partitions for tid in item.team_ids}))
        ),
    }


@dagster.op
def plan_old_events_cleanup(
    context: dagster.OpExecutionContext,
    config: MonthlyCleanupConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    passes: PlanDeletionPasses,
) -> OldEventsCleanupPlan:
    """Find each team's deletion period, and for each month the teams whose events in it are all past it."""
    setting_by_team = {item.team_id: item for item in effective_events_retention()}
    pass_months = _still_due_pass_months(passes)
    if config.team_ids:
        setting_by_team = {team_id: item for team_id, item in setting_by_team.items() if team_id in config.team_ids}
        pass_months = {team_id: months for team_id, months in pass_months.items() if team_id in config.team_ids}
    completed_pass_team_ids = [] if config.partitions else sorted(pass_months)
    period_months = {
        team_id: months
        for team_id in sorted(setting_by_team.keys() | pass_months.keys())
        if (months := deletion_months(team_id, setting_by_team.get(team_id), pass_months.get(team_id))) is not None
    }
    if ignored := sorted(set(config.team_ids) - set(period_months)):
        context.log.info(f"Ignoring teams with neither a period set in settings nor a pass due: {ignored}")
    if not period_months:
        context.log.info("No team has an events retention to enforce")
        return OldEventsCleanupPlan(partitions=[], completed_pass_team_ids=completed_pass_team_ids)

    now = datetime.now(UTC).replace(tzinfo=None)
    team_cutoffs: dict[int, datetime] = {}
    for team_id, months in period_months.items():
        team_cutoffs[team_id] = whole_month_cutoff(now, months)
        context.log.info(f"team {team_id}, {months} months: months before {team_cutoffs[team_id]:%Y-%m} are due")

    partition_filter = "AND toYYYYMM(timestamp) IN %(partitions)s" if config.partitions else ""
    parameters = {
        "team_ids": sorted(team_cutoffs),
        "partitions": config.partitions,
        "cutoff": max(team_cutoffs.values()),
    }
    # Each events table is read on every shard of its own cluster: a month can hold events in one
    # table or shard and none in the others.
    team_months: set[tuple[int, int]] = set()
    for placement in resolve_placements(cluster, EVENTS_TARGETS):
        query = f"""
            SELECT DISTINCT team_id, toYYYYMM(timestamp) AS partition
            FROM {placement.target.data_table}
            WHERE team_id IN %(team_ids)s
            AND timestamp < %(cutoff)s
            {partition_filter}
        """
        results = placement.cluster.map_one_host_per_shard(Query(query, parameters=parameters)).result()
        team_months.update((team_id, partition) for rows in results.values() for team_id, partition in rows)

    return OldEventsCleanupPlan(
        partitions=_planned_partitions(
            context, team_months, {team_id: _yyyymm(cutoff) for team_id, cutoff in team_cutoffs.items()}
        ),
        period_months_by_team=period_months,
        completed_pass_team_ids=completed_pass_team_ids,
    )


@dagster.op(out=dagster.Out(dagster.Nothing))
def cleanup_old_events_by_partition(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    plan: OldEventsCleanupPlan,
) -> None:
    """Delete each planned month's events for the teams the plan lists for that month."""
    if not plan.partitions:
        context.log.info("No partitions found to clean up")
        return

    total_partitions = len(plan.partitions)
    # Both events tables partition by toYYYYMM(timestamp), so the same partition list applies;
    # deleting IN PARTITION on a partition a table doesn't have is a no-op. sharded_events_json
    # clamps timestamps before 2020 into its 202001 partition, so it keeps events dated before 2020.
    #
    # Events only, deliberately: this enforces a multi-year retention floor for the teams a run
    # names, and every other personal-data table already expires sooner under its own TTL.
    placements = resolve_placements(cluster, EVENTS_TARGETS)
    reuse_floor = _mutation_reuse_floor(cluster)

    for idx, item in enumerate(plan.partitions, 1):
        context.log.info(f"Deleting {item.partition} for teams {item.team_ids} ({idx}/{total_partitions})")

        for placement in placements:
            delete_mutation_runner = LightweightDeleteMutationRunner(
                table=placement.target.data_table,
                predicate="""
                team_id IN %(team_ids)s
                AND timestamp < %(before)s
            """,
                parameters={
                    "team_ids": item.team_ids,
                    "before": _start_of_month_after(item.partition),
                },
                partition=str(item.partition),
                settings={"lightweight_deletes_sync": 0},
                reuse_since=reuse_floor,
                patch_parts=placement.target.uses_patch_parts,
            )

            # Run on one host per shard
            shard_mutations = placement.cluster.map_one_host_per_shard(delete_mutation_runner).result()

            # Wait for all mutations to complete
            _ = placement.cluster.map_all_hosts_in_shards(
                {
                    host.shard_num: mutation.wait
                    for host, mutation in shard_mutations.items()
                    if host.shard_num is not None
                }
            ).result()

        context.log.info(f"Completed deletion for partition {item.partition}")

    context.add_output_metadata(_deleted_partitions_metadata(plan.partitions))


@dagster.op(ins={"start_after": dagster.In(dagster.Nothing)})
def plan_old_sessions_cleanup(
    context: dagster.OpExecutionContext,
    config: MonthlyCleanupConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    events_plan: OldEventsCleanupPlan,
) -> OldSessionsCleanupPlan:
    """For each month, find the teams whose sessions in it are all past the period their events were cleaned up by."""
    period_months = events_plan.period_months_by_team
    completed_pass_team_ids = [] if config.partitions else events_plan.completed_pass_team_ids
    if config.team_ids:
        if ignored := sorted(set(config.team_ids) - set(period_months)):
            context.log.info(f"Ignoring teams whose events this run did not clean up: {ignored}")
        period_months = {team_id: months for team_id, months in period_months.items() if team_id in config.team_ids}
        completed_pass_team_ids = [team_id for team_id in completed_pass_team_ids if team_id in config.team_ids]
    if not period_months:
        context.log.info("No team has an events retention to enforce")
        return OldSessionsCleanupPlan(partitions=[])

    now = datetime.now(UTC).replace(tzinfo=None)
    team_cutoffs = {team_id: _yyyymm(whole_month_cutoff(now, months)) for team_id, months in period_months.items()}

    # Each sessions version partitions on a different expression of the session start, so the
    # month comes from the partition id.
    partition_filter = "AND toUInt32(_partition_id) IN %(partitions)s" if config.partitions else ""
    parameters = {
        "team_ids": sorted(team_cutoffs),
        "partitions": config.partitions,
        "cutoff_partition": max(team_cutoffs.values()),
    }
    team_months: set[tuple[int, int]] = set()
    for sessions in _sessions_placements(cluster):
        query = f"""
            SELECT DISTINCT team_id, toUInt32(_partition_id) AS partition
            FROM {sessions.table}
            WHERE team_id IN %(team_ids)s
            AND toUInt32(_partition_id) < %(cutoff_partition)s
            {partition_filter}
        """
        results = sessions.cluster.map_one_host_per_shard(Query(query, parameters=parameters)).result()
        team_months.update((team_id, partition) for rows in results.values() for team_id, partition in rows)

    return OldSessionsCleanupPlan(
        partitions=_planned_partitions(context, team_months, team_cutoffs),
        completed_pass_team_ids=completed_pass_team_ids,
    )


@dagster.op(out=dagster.Out(dagster.Nothing))
def cleanup_old_sessions_by_partition(
    context: dagster.OpExecutionContext,
    cluster: dagster.ResourceParam[ClickhouseCluster],
    plan: OldSessionsCleanupPlan,
) -> None:
    """Delete each planned month's sessions for the teams the plan lists for that month."""
    if not plan.partitions:
        context.log.info("No sessions partitions found to clean up")
        return

    total_partitions = len(plan.partitions)
    placements = _sessions_placements(cluster)
    reuse_floor = _mutation_reuse_floor(cluster)

    for idx, item in enumerate(plan.partitions, 1):
        context.log.info(f"Deleting sessions {item.partition} for teams {item.team_ids} ({idx}/{total_partitions})")
        for sessions in placements:
            delete_mutation_runner = LightweightDeleteMutationRunner(
                table=sessions.table,
                predicate="team_id IN %(team_ids)s",
                parameters={"team_ids": item.team_ids},
                partition=str(item.partition),
                settings={"lightweight_deletes_sync": 0},
                reuse_since=reuse_floor,
            )
            _run_on_every_shard(sessions.cluster, delete_mutation_runner)
        context.log.info(f"Completed sessions deletion for partition {item.partition}")

    context.add_output_metadata(_deleted_partitions_metadata(plan.partitions))


@dagster.op(ins={"start_after": dagster.In(dagster.Nothing)})
def advance_plan_deletion_passes(
    context: dagster.OpExecutionContext, passes: PlanDeletionPasses, plan: OldSessionsCleanupPlan
) -> None:
    """Move the next pass of each team whose pass this run completed three months out, once its sessions are deleted."""
    advanced = 0
    for chunk in chunked(plan.completed_pass_team_ids, _TEAM_CHUNK_SIZE):
        with transaction.atomic():
            rows = list(TeamEventsPlanDeletion.objects.select_for_update().filter(team_id__in=chunk))
            for row in rows:
                row.next_deletion_on = after_pass(row.state, passes.run_on).next_deletion_on
            TeamEventsPlanDeletion.objects.bulk_update(rows, ["next_deletion_on"])
        advanced += len(rows)
    context.add_output_metadata({"passes": dagster.MetadataValue.int(advanced)})


@dagster.job(
    tags={
        "owner": JobOwners.TEAM_CLICKHOUSE.value,
        "deletes_job_concurrency": "v1",
    }
)
def monthly_retention_events_cleanup_job():
    """Delete each team's events and sessions past its period, monthly where set in settings, else on each pass."""
    passes = update_plan_deletions(start_after=ensure_no_concurrent_deletes_run())
    events_plan = plan_old_events_cleanup(passes)
    events_deleted = cleanup_old_events_by_partition(events_plan)
    sessions_plan = plan_old_sessions_cleanup(events_plan, start_after=events_deleted)
    sessions_deleted = cleanup_old_sessions_by_partition(sessions_plan)
    advance_plan_deletion_passes(passes, sessions_plan, start_after=sessions_deleted)


@dagster.schedule(
    job=monthly_retention_events_cleanup_job,
    cron_schedule=f"0 {CLEANUP_HOUR} {CLEANUP_DAY_OF_MONTH} * *",
    execution_timezone=cleanup_timezone(),
    default_status=dagster.DefaultScheduleStatus.STOPPED,
)
def monthly_retention_events_cleanup_schedule(context: dagster.ScheduleEvaluationContext) -> dagster.RunRequest:
    return dagster.RunRequest(run_key=f"{context.scheduled_execution_time:%Y%m}")
