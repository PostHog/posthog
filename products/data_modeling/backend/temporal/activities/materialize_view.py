import re
import time
import uuid
import random
import typing
import asyncio
import datetime as dt
import contextlib
import collections
import dataclasses
from collections.abc import Iterator

from django.conf import settings
from django.db import transaction
from django.utils import timezone

import aiohttp
import pyarrow as pa
import deltalake
import pyarrow.compute as pc
import pyarrow.parquet as pq
from opentelemetry import trace
from pyarrow.lib import concat_batches
from structlog.contextvars import bind_contextvars
from structlog.types import FilteringBoundLogger
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.schema import HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings, LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import ExposedHogQLError, ParsingError, ServerConfigurationQueryError, TransientQueryError
from posthog.hogql.functions.prompt_jev import PromptJevFinder
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_ast_for_printing, print_prepared_ast
from posthog.hogql.query import HogQLQueryExecutor
from posthog.hogql.resolver import ResolverFactory
from posthog.hogql.type_system import parse_clickhouse_type
from posthog.hogql.utils import alias_output_columns

from posthog.clickhouse.client.execute import ClickHouseExternalTable, KillSwitchLevel, resolve_kill_switch_level
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries, tags_context
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models import Team
from posthog.settings import HOGQL_INCREASED_MAX_EXECUTION_TIME
from posthog.settings.base_variables import TEST
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.clickhouse import (
    ClickHouseError,
    ClickHouseMemoryLimitExceededError,
    ClickHouseQueryPlanningError,
    ClickHouseQueryTimeoutError,
    ClickHouseTooManyBytesError,
    ClickHouseTooManyRowsOrBytesError,
    ClickHouseTooManySimultaneousQueriesError,
    get_client as get_clickhouse_client,
)
from posthog.temporal.common.db_errors import is_transient_db_error
from posthog.temporal.common.errors import NonReportableError
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.temporal.common.logger import get_logger

from products.data_modeling.backend.facade.api import (
    DESCRIBE_QUERY_SETTINGS,
    THERE_IS_NO_COLUMN_ERROR_CODE,
    DescribedColumn,
    IncrementalFilterError,
    WritePlan,
    clear_incremental_state,
    describe_ast_settings,
    deserialize_watermark,
    duplicate_output_columns,
    duplicate_output_columns_message,
    get_incremental_state,
    narrow_to_incremental_window,
    parse_model_query,
    print_describe_variant,
    record_incremental_history,
    rename_described_columns,
    resolve_write_plan,
    set_incremental_state,
    wrap_with_incremental_guard,
)
from products.data_modeling.backend.facade.contracts import (
    IncrementalConfig,
    IncrementalKeyValue,
    IncrementalState,
    SnapshotDisabledError,
    SnapshotRunConflictError,
)
from products.data_modeling.backend.facade.modeling import bounded_resolver_factory_for_view
from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery, Node, NodeType
from products.data_modeling.backend.facade.system_tables import DATA_MODELING_ALLOWED_SYSTEM_TABLES
from products.data_modeling.backend.logic.incremental import (
    clear_window_span,
    finish_first_build,
    finish_sink_catch_up,
    finish_windows,
    forget_progress_by,
    save_window_span,
    start_first_build,
    start_sink_catch_up,
)
from products.data_modeling.backend.logic.incremental_eligibility import key_filter_reaches_source
from products.data_modeling.backend.logic.incremental_filter import ungrouped_key_rows
from products.data_modeling.backend.logic.incremental_windows import (
    FAST_WINDOW,
    WindowSpan,
    advance,
    fits_in_one_window,
    initial_span,
    integer_span,
    precedes,
    restored_span,
    search_lower_bound,
    skip_empty_ranges,
    span_value,
    temporal_span_for,
    windowed_materialization_enabled,
)
from products.data_modeling.backend.logic.snapshot import (
    SnapshotConfig,
    SnapshotRun,
    begin_snapshot_run,
    finish_snapshot_run,
    parse_snapshot_config,
    record_history_table,
    renew_snapshot_lock,
    snapshot_materialization_enabled,
)
from products.data_modeling.backend.temporal.activities.incremental_write import (
    DuplicateUniqueKeyError,
    IncrementalWriteError,
    SchemaDriftError,
    UniqueKeyCapError,
    UniqueKeyTracker,
    assert_schema_matches,
    max_of,
    table_exists,
    upsert_batch,
    upsert_stats_fields,
)
from products.data_modeling.backend.temporal.activities.snapshot_write import (
    SnapshotContractError,
    SnapshotEmptyResultError,
    assert_snapshot_contract,
    create_history,
    current_schema,
    write_history,
)
from products.data_modeling.backend.temporal.activities.utils import (
    bind_data_modeling_log_context,
    built_through_error,
    strip_hostname_from_error,
)
from products.data_quality.backend.facade import api as data_quality_facade
from products.data_quality.backend.facade.contracts import QUALITY_AUDIT_SKIP, QualityAuditMode
from products.data_warehouse.backend.facade.api import delta_proxy_storage_options, ensure_bucket_exists, get_s3_client
from products.endpoints.backend.facade.temporal import prepare_executable_query
from products.warehouse_sources.backend.facade.hooks import saved_query_binding
from products.warehouse_sources.backend.facade.pipelines import CDPProducer
from products.warehouse_sources.backend.facade.temporal import AccountPropertyRowSink, PersonPropertyRowSink

from . import arrow_batch_transforms

LOGGER = get_logger(__name__)
tracer = trace.get_tracer(__name__)

MB_100_IN_BYTES = 100 * 1000 * 1000


def _print_untouched(
    prepared_query: ast.SelectQuery | ast.SelectSetQuery, context: HogQLContext, settings: HogQLGlobalSettings
) -> str:
    return print_prepared_ast(prepared_query, context=context, dialect="clickhouse", settings=settings, stack=[])


def _plan_prompt_jev(
    query_node: ast.SelectQuery | ast.SelectSetQuery,
    team: Team,
    context: HogQLContext,
    resolver_factory: ResolverFactory,
) -> ast.SelectQuery | ast.SelectSetQuery:
    """Run the model's jev calls up front, so the query that materializes reads their results
    from external tables registered on ``context``. The printer refuses a jev call it meets.

    Planning types the query before any model call, so it resolves the view tree too and needs
    the same cycle, depth and deadline bounds the printing pass gets."""
    planned, tables = HogQLQueryExecutor(
        query=query_node,
        team=team,
        context=context,
        modifiers=context.modifiers,
        limit_context=LimitContext.SAVED_QUERY,
        resolver_factory=resolver_factory,
    ).plan_prompt_jev()
    for table in tables:
        table.register(context)
    return planned


@tracer.start_as_current_span("materialize_view.describe")
async def _describe_columns(
    printed: str,
    query_parameters: dict[str, typing.Any],
    query_settings: dict[str, str],
    external_tables: list[ClickHouseExternalTable],
    retry_with_untouched_query: bool,
    query_id: str,
) -> list[DescribedColumn]:
    """A select list is ordered and may repeat a name, so the probe returns a list, not a mapping.
    `_reject_duplicate_output_columns` is what turns a repeat into a readable error."""
    try:
        async with _clickhouse_query_semaphore, get_clickhouse_client() as client:
            async with client.apost_query(
                query=f"DESCRIBE TABLE ({printed}) FORMAT TabSeparatedRaw",
                query_parameters=query_parameters,
                query_id=query_id,
                settings=query_settings,
                external_tables=external_tables,
            ) as ch_response:
                table_describe_response = await ch_response.content.read()
    except ClickHouseError as error:
        if error.code != THERE_IS_NO_COLUMN_ERROR_CODE or not retry_with_untouched_query:
            raise
        raise ClickHouseQueryPlanningError(str(error), query=error.query, query_id=error.query_id) from error
    columns: list[DescribedColumn] = []
    for line in table_describe_response.decode("utf-8").splitlines():
        column_name, ch_type = line.strip().split("\t")
        columns.append(DescribedColumn(name=column_name, ch_type=ch_type))
    return columns


def _reject_duplicate_output_columns(columns: list[DescribedColumn]) -> None:
    duplicates = duplicate_output_columns(column.name for column in columns)
    if duplicates:
        raise DuplicateOutputColumnError(duplicates)


CLICKHOUSE_MAX_BLOCK_SIZE_ROWS = 50 * 1000
DELTA_TABLE_RETENTION_HOURS = 24

# An upstream Delta table's log can be mid-rewrite, so the default backoff exhausts every attempt
# before the rewrite lands.
DELTA_KERNEL_ERROR_MARKER = "DELTA_KERNEL_ERROR"
DELTA_KERNEL_ERROR_RETRY_DELAY = dt.timedelta(minutes=2)

# A saturated cluster refuses every model a spike reaches at once, so a refused query waits minutes,
# with jitter so the refused models do not return together. Most timeouts hit one query on its own
# and pass on a quick retry, so a timeout starts from seconds. Both delays grow with the number of
# refusals and timeouts this worker saw recently, so during a spike the retries stop landing in it.
# A connection that ClickHouse does not accept is a refusal too, so it takes the refusal delay. A
# connection that drops during the query is usually a one-off, so it takes the timeout delay.
TOO_MANY_SIMULTANEOUS_QUERIES_RETRY_BASE_DELAY = dt.timedelta(minutes=2)
QUERY_TIMEOUT_RETRY_BASE_DELAY = dt.timedelta(seconds=20)
RETRY_PRESSURE_WINDOW = dt.timedelta(minutes=5)
RETRY_PRESSURE_ERRORS_PER_STEP = 5
RETRY_PRESSURE_MAX = 12
MAX_ADAPTIVE_RETRY_DELAY = dt.timedelta(minutes=10)
CLICKHOUSE_TYPE_QUOTED_PART = re.compile(r"'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`")
CLICKHOUSE_TUPLE_FIELD_NAME = re.compile(r"(?<=[(,])\s*[A-Za-z_]\w*\s+(?=[A-Za-z_])")


class _RecentCapacityErrors:
    def __init__(self, window: dt.timedelta) -> None:
        self._window_seconds = window.total_seconds()
        self._seen_at: collections.deque[float] = collections.deque()

    def record(self, now: float) -> int:
        """Record one error and return how many came before it inside the window."""
        while self._seen_at and self._seen_at[0] <= now - self._window_seconds:
            self._seen_at.popleft()
        earlier = len(self._seen_at)
        self._seen_at.append(now)
        return earlier

    def clear(self) -> None:
        self._seen_at.clear()


_recent_capacity_errors = _RecentCapacityErrors(RETRY_PRESSURE_WINDOW)


def _adaptive_retry_delay(base: dt.timedelta, attempt: int, recent_errors: int) -> dt.timedelta:
    pressure = min(1 + recent_errors / RETRY_PRESSURE_ERRORS_PER_STEP, RETRY_PRESSURE_MAX)
    delay = min(base * (2 ** (max(attempt, 1) - 1)) * pressure, MAX_ADAPTIVE_RETRY_DELAY)
    return delay * random.uniform(0.5, 1.0)


def _adaptive_retry_base_delay(error: Exception) -> dt.timedelta | None:
    # ClientConnectorError subclasses ClientOSError, so it must match first.
    if isinstance(error, ClickHouseTooManySimultaneousQueriesError | aiohttp.ClientConnectorError):
        return TOO_MANY_SIMULTANEOUS_QUERIES_RETRY_BASE_DELAY
    if isinstance(error, ClickHouseQueryTimeoutError | aiohttp.ClientOSError | aiohttp.ServerDisconnectedError):
        return QUERY_TIMEOUT_RETRY_BASE_DELAY
    return None


KILL_SWITCH_MAX_THREADS: dict[KillSwitchLevel, int] = {KillSwitchLevel.LIGHT: 16, KillSwitchLevel.FULL: 8}

# Above this many files, the per-run compaction is worth its full-table rewrite. Below it, skipping
# keeps an incremental run's cost proportional to the rows it changed, and spares a full refresh a
# second pass over files that are already about one batch each.
COMPACT_FILE_THRESHOLD = 200
FULL_REFRESH_WRITER_PROPERTIES = deltalake.WriterProperties(compression="ZSTD", compression_level=4)

# how often the producer/consumer wake from a blocking queue op to re-check the
# stop flag
QUEUE_POLL_SECONDS = 1.0

# Limits concurrent ClickHouse queries per worker. Each worker pod runs a single
# process with a single event loop — all async activities share it, so this
# module-level semaphore gates every activity on the same worker.
_clickhouse_query_semaphore = asyncio.Semaphore(settings.DATA_MODELING_MAX_CONCURRENT_CLICKHOUSE_QUERIES)


class EmptyHogQLResponseColumnsError(Exception):
    def __init__(self):
        super().__init__("After running a HogQL query, no columns were returned")


class RustPanicError(Exception):
    """A panic inside a Rust extension that the write path calls, such as delta-rs or deltalite.

    pyo3 raises a panic as PanicException, which derives from BaseException. The activity's
    failure handling catches Exception, so a panic skips the failed-attempt log and the discard of
    staged CDP rows. This error replaces the panic and keeps its message, because the failure
    classification in utils.py matches on that message.
    """


def _is_rust_panic(error: BaseException) -> bool:
    # pyo3 creates PanicException at runtime, so no module exports it for an isinstance check.
    error_type = type(error)
    return error_type.__module__ == "pyo3_runtime" and error_type.__name__ == "PanicException"


@contextlib.contextmanager
def _rust_panics_as_errors() -> Iterator[None]:
    try:
        yield
    except BaseException as error:
        if _is_rust_panic(error):
            raise RustPanicError(str(error)) from error
        raise


class DuplicateOutputColumnError(NonReportableError):
    """Both consumers of the probe address a column by name: the type wrapper rebuilds the select
    list from it, and the arrow transform looks it up on the batch. Neither can say which of two
    same-named columns is meant, so the repeat is refused rather than resolved arbitrarily."""

    def __init__(self, duplicates: list[str]) -> None:
        super().__init__(duplicate_output_columns_message(duplicates))
        self.duplicates = duplicates


class HogQLModelQueryError(NonReportableError):
    pass


@contextlib.contextmanager
def _hogql_errors_as_customer_errors() -> Iterator[None]:
    try:
        yield
    except (TransientQueryError, ServerConfigurationQueryError):
        raise
    except ExposedHogQLError as error:
        raise HogQLModelQueryError(str(error)) from error


def _is_s3_permission_denied(error: BaseException) -> bool:
    """True for an S3 access-denied error on our own bucket, from either client this pipeline uses.

    `s3fs`/aiobotocore (used by `CDPProducer._list_files_to_produce`) maps an AccessDenied response
    onto the builtin `PermissionError`. pyarrow's `S3FileSystem` (used by `stage_chunk`'s parquet
    write) doesn't set an errno for it, so the same AWS error surfaces as a plain `OSError` with the
    AWS error code embedded in the message instead.
    """
    if isinstance(error, PermissionError):
        return True
    return isinstance(error, OSError) and "ACCESS_DENIED" in str(error)


class _CDPRowSink:
    """Stages the rows a run wrote so CDP destinations and workflows subscribed to the view can act
    on them.

    Best effort by design: the materialization is the product and the trigger is not, so a staging
    failure never fails the run. A partial stage is worse than none, though — a subscriber would get
    some of the run's rows and silently miss the rest — so the first failure discards everything
    staged and the run produces nothing.
    """

    def __init__(self, producer: CDPProducer, logger: FilteringBoundLogger) -> None:
        self._producer = producer
        self._logger = logger
        self._chunk = 0
        self.enabled = False

    async def prepare(self) -> None:
        """Resolve the gate once, then clear anything a previous attempt of this activity staged."""
        try:
            self.enabled = await self._producer.should_run()
            if self.enabled:
                await self._producer.clear()
        except Exception as e:
            await self._logger.awarning(f"Could not prepare CDP row staging; skipping it for this run: {e}")
            if not is_transient_db_error(e):
                capture_exception(e)
            self.enabled = False

    async def stage(self, batch: pa.RecordBatch) -> None:
        if not self.enabled or batch.num_rows == 0:
            return

        try:
            await self._producer.stage_chunk(self._chunk, batch)
            self._chunk += 1
        except Exception as e:
            # A missing write grant on the cdp_producer/ prefix is the same anticipated
            # provisioning gap `_list_files_to_produce` already tolerates quietly for reads (see its
            # `except PermissionError` branch) — not a bug worth paging on.
            if not _is_s3_permission_denied(e) and not isinstance(e, NonReportableError):
                capture_exception(e)
            await self._logger.awarning(f"Failed to stage rows for CDP; discarding this run's staged rows: {e}")
            self.enabled = False
            await self.discard()

    async def discard(self) -> None:
        try:
            await self._producer.clear()
        except Exception as e:
            capture_exception(e)
            await self._logger.awarning(f"Failed to clear staged CDP rows: {e}")


class InvalidNodeTypeException(Exception):
    """Exception raised when attempting to materialize an invalid node type."""

    pass


@dataclasses.dataclass
class MaterializeViewInputs:
    team_id: int
    dag_id: str
    node_id: str
    job_id: str

    @property
    def properties_to_log(self) -> dict[str, typing.Any]:
        return {
            "team_id": self.team_id,
            "dag_id": self.dag_id,
            "node_id": self.node_id,
            "job_id": self.job_id,
        }


@dataclasses.dataclass(frozen=True)
class MaterializeViewResult:
    node_id: str
    node_name: str
    row_count: int
    table_uri: str
    file_uris: list[str]
    saved_query_id: str
    quality_audit: QualityAuditMode = QUALITY_AUDIT_SKIP
    # Whether this run upserted a window rather than rebuilding. Defaulted so old workflow
    # histories decode without it.
    incremental: bool = False
    # Whether this run recorded a snapshot of the rows into the model's history. Only labels metrics.
    snapshot: bool = False
    # Whether this run staged row projections for a person/group-target warehouse property, which is
    # what the workflow gates the person-property child on. Defaulted to the skip value so an old
    # history decodes without it and never fires that child during replay.
    person_property_sync_enabled: bool = False
    # Whether every row in a full rebuild reached person-property staging. Defaulted to False so
    # old workflow histories cannot infer that removals are safe.
    person_property_complete_table_read: bool = False
    # Defaulted so workflow histories recorded before account staging do not start new children on replay.
    account_property_sync_enabled: bool = False
    delta_version: int | None = None
    # Whether this run staged rows for a warehouse-view CDP trigger, so the workflow knows to start
    # the producer job. Defaulted so old workflow histories decode without it.
    should_trigger_cdp_producer: bool = False
    file_sizes: dict[str, int] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class LiveFiles:
    uris: list[str]
    sizes_by_relative_path: dict[str, int]


def _logged_file_sizes(delta_table: deltalake.DeltaTable) -> dict[str, int]:
    try:
        sizes = delta_table._table.get_add_file_sizes()
    except Exception:
        return {}
    return {path: size for path, size in sizes.items() if isinstance(size, int)}


def live_files(delta_table: deltalake.DeltaTable) -> LiveFiles:
    return LiveFiles(uris=delta_table.file_uris(), sizes_by_relative_path=_logged_file_sizes(delta_table))


@frozen
class _FullMaterializationResult:
    row_count: int
    files: LiveFiles
    person_property_complete_table_read: bool


def _build_model_table_uri(team_id: int, saved_query_id_hex: str, storage_name: str) -> str:
    return f"{settings.BUCKET_URL}/team_{team_id}_model_{saved_query_id_hex}/modeling/{storage_name}"


def get_aws_storage_options() -> dict[str, str]:
    if settings.USE_LOCAL_SETUP:
        ensure_bucket_exists(
            settings.BUCKET_URL,
            settings.DATAWAREHOUSE_LOCAL_ACCESS_KEY,
            settings.DATAWAREHOUSE_LOCAL_ACCESS_SECRET,
            settings.OBJECT_STORAGE_ENDPOINT,
        )

    if settings.USE_LOCAL_SETUP or TEST:
        return {
            "aws_access_key_id": settings.DATAWAREHOUSE_LOCAL_ACCESS_KEY,
            "aws_secret_access_key": settings.DATAWAREHOUSE_LOCAL_ACCESS_SECRET,
            "region_name": settings.DATAWAREHOUSE_LOCAL_BUCKET_REGION,
            "AWS_DEFAULT_REGION": settings.DATAWAREHOUSE_LOCAL_BUCKET_REGION,
            "AWS_S3_ALLOW_UNSAFE_RENAME": "true",
            "endpoint_url": settings.OBJECT_STORAGE_ENDPOINT,
            "AWS_ALLOW_HTTP": "true",
        }

    return {
        **delta_proxy_storage_options(),
        "AWS_S3_ALLOW_UNSAFE_RENAME": "true",
    }


def _key_columns(plan: WritePlan) -> frozenset[str]:
    if plan.config is None:
        return frozenset()
    return frozenset((plan.config.incremental_key, *plan.config.unique_key))


async def _write_empty_parquet_for_zero_rows(table_uri: str, schema: pa.Schema, logger: FilteringBoundLogger) -> str:
    """Write a single empty parquet file under ``table_uri`` so a zero-row materialization
    is still queryable.
    """
    buf = pa.BufferOutputStream()
    # write_table() on an empty table emits a 0-row row group, which ClickHouse rejects,
    # so write only the schema with no row groups.
    with pq.ParquetWriter(buf, schema):
        pass
    parquet_bytes = buf.getvalue().to_pybytes()
    file_uri = f"{table_uri}/empty_{uuid.uuid4().hex}.parquet"
    s3 = get_s3_client()

    def _upload() -> None:
        with s3.open(file_uri, "wb") as f:
            f.write(parquet_bytes)

    await asyncio.to_thread(_upload)
    await logger.ainfo(f"Wrote empty parquet for zero-row materialization: uri={file_uri} bytes={len(parquet_bytes)}")
    return file_uri


# A batch of a model's result, with the ClickHouse column names and types it was read as.
_BatchWithTypes = tuple[pa.RecordBatch, list[tuple[str, str]]]


def _materialization_database(team: Team, modifiers: HogQLQueryModifiers) -> Database:
    # Userless materialization context; bypass warehouse HogQL access control so the model query
    # can resolve its source tables/views.
    return Database.create_for(
        team=team,
        modifiers=modifiers,
        bypass_warehouse_access_control=True,
        allowed_system_tables=DATA_MODELING_ALLOWED_SYSTEM_TABLES,
    )


@contextlib.contextmanager
def _span_kept_out_of_context(name: str) -> Iterator[trace.Span]:
    span = tracer.start_span(name)
    try:
        yield span
    except Exception as error:
        span.record_exception(error)
        span.set_status(trace.Status(trace.StatusCode.ERROR, f"{type(error).__name__}: {error}"))
        raise
    finally:
        span.end()


async def hogql_table(
    query: "str | ast.SelectQuery | ast.SelectSetQuery",
    team: Team,
    logger: FilteringBoundLogger,
    view_name: str | None = None,
    window: "IncrementalWindow | None" = None,
    progress: "_AttemptProgress | None" = None,
    on_query_start: typing.Callable[[], None] | None = None,
) -> typing.AsyncGenerator[_BatchWithTypes]:
    with _hogql_errors_as_customer_errors():
        async for batch_with_types in _hogql_table_batches(
            query, team, logger, view_name, window, progress, on_query_start
        ):
            yield batch_with_types


async def _hogql_table_batches(
    query: "str | ast.SelectQuery | ast.SelectSetQuery",
    team: Team,
    logger: FilteringBoundLogger,
    view_name: str | None = None,
    window: "IncrementalWindow | None" = None,
    progress: "_AttemptProgress | None" = None,
    on_query_start: typing.Callable[[], None] | None = None,
) -> typing.AsyncGenerator[_BatchWithTypes]:
    """Execute a HogQL query and yield batches of results.

    With a ``window``, the query is narrowed to rows at or after its lower bound before anything
    else happens. Its guard goes on after DESCRIBE, once the columns carry the names ClickHouse
    gives them, and before the arrow type-conversion wrapper below re-wraps the node, so the
    guard's column reference still resolves against the user's own output.

    A query passed as a syntax tree runs as given. ``on_query_start`` is called once the read holds a
    ClickHouse slot, so a deadline it starts does not count the wait for that slot.
    """
    if not isinstance(query, str):
        query_node = query
    elif window is not None:
        query_node = narrow_to_incremental_window(
            parse_select(query),
            incremental_key=window.incremental_key,
            since=window.since,
            until=window.until,
            include_null_keys=window.include_null_keys,
        )
    else:
        query_node = parse_model_query(query)
    if query_node is None:
        raise ParsingError(f"Failed to parse query node from query, parse_select() returned None: query={query}")

    settings = HogQLGlobalSettings()
    settings.max_execution_time = HOGQL_INCREASED_MAX_EXECUTION_TIME
    ast_settings = describe_ast_settings(settings)
    kill_switch_level = await database_sync_to_async_pool(resolve_kill_switch_level)(team.pk)
    if kill_switch_level in KILL_SWITCH_MAX_THREADS:
        settings.max_threads = KILL_SWITCH_MAX_THREADS[kill_switch_level]

    modifiers = await database_sync_to_async_pool(create_default_modifiers_for_team)(team)
    context = HogQLContext(
        team=team,
        enable_select_queries=True,
        limit_top_select=False,
        modifiers=modifiers,
    )
    context.database = await database_sync_to_async_pool(_materialization_database)(team, context.modifiers)

    if PromptJevFinder.contains(query_node):
        # A factory of its own: the deadline is wall clock, and the jev calls between the two
        # passes would otherwise spend the printing pass's budget.
        query_node = await database_sync_to_async_pool(_plan_prompt_jev)(
            query_node, team, context, bounded_resolver_factory_for_view(view_name)
        )

    factory = bounded_resolver_factory_for_view(view_name)
    with tracer.start_as_current_span("materialize_view.prepare_describe_query"):
        prepared_hogql_query = await database_sync_to_async_pool(prepare_ast_for_printing)(
            query_node,
            context=context,
            dialect="clickhouse",
            settings=settings,
            stack=[],
            resolver_factory=factory,
        )
    if prepared_hogql_query is None:
        raise EmptyHogQLResponseColumnsError()

    probe = await database_sync_to_async_pool(print_describe_variant)(prepared_hogql_query, context, settings)

    to_utc: tuple[str, tuple[ast.Constant, ...]] = ("toTimeZone", (ast.Constant(value="UTC"),))
    arrow_type_conversion: dict[str, tuple[str, tuple[ast.Constant, ...]]] = {
        "Nullable(Nothing)": ("toNullableString", ()),
        "FIXED_SIZE_BINARY": ("toString", ()),
        "JSON": ("toString", ()),
        "UUID": ("toString", ()),
        "ENUM": ("toString", ()),
        "IPv4": ("toString", ()),
        "IPv6": ("toString", ()),
        "Variant": ("toNullableString", ()),
        "Dynamic": ("toNullableString", ()),
    }

    def _conversion_target(ch_type: str) -> str:
        # Arrays are converted per element, so only the element's own type name can select a conversion.
        # Matching the whole string would also hit names nested deeper, e.g. the `uuid` field of
        # `Array(Tuple(uuid String))`, and wrongly stringify structures Arrow already supports.
        if not ch_type.lower().startswith("array("):
            return CLICKHOUSE_TUPLE_FIELD_NAME.sub("", CLICKHOUSE_TYPE_QUOTED_PART.sub("", ch_type))
        element = ch_type[len("array(") : -1].strip()
        while element.lower().startswith(("nullable(", "lowcardinality(")):
            element = element[element.index("(") + 1 : -1].strip()
        return element.split("(", 1)[0]

    def _conversion_call(ch_type: str) -> tuple[str, tuple[ast.Constant, ...]] | None:
        target = _conversion_target(ch_type)
        # toTimeZone accepts only a DateTime, so a DateTime inside a Tuple or Map must not select it.
        # The Arrow transform converts those by their element types instead.
        parsed = parse_clickhouse_type(ch_type)
        if parsed.family == "array" and parsed.item_type is not None:
            parsed = parsed.item_type
        if parsed.family == "datetime":
            return to_utc
        return next(
            (call for uat, call in arrow_type_conversion.items() if uat.lower() in target.lower()),
            None,
        )

    try:
        described_columns = rename_described_columns(
            await _describe_columns(
                probe.sql,
                context.values,
                {**DESCRIBE_QUERY_SETTINGS, **ast_settings},
                list(context.external_tables.values()),
                retry_with_untouched_query=True,
                query_id=await _start_query(progress, logger, "describing the query"),
            ),
            probe,
        )
    except ClickHouseQueryPlanningError as error:
        # ClickHouse cannot plan some shapes once GLOBAL is gone, such as an IN subquery inside an
        # aggregate function. The untouched query is the one that runs, so it always describes.
        await logger.awarning(
            "DESCRIBE with local subqueries failed, retrying with the untouched query", error=str(error)
        )
        untouched = await database_sync_to_async_pool(_print_untouched)(prepared_hogql_query, context, settings)
        described_columns = await _describe_columns(
            untouched,
            context.values,
            ast_settings,
            list(context.external_tables.values()),
            retry_with_untouched_query=False,
            query_id=await _start_query(progress, logger, "describing the query"),
        )

    _reject_duplicate_output_columns(described_columns)

    query_typings: list[tuple[str, str, tuple[str, tuple[ast.Constant, ...]] | None]] = []
    for column in described_columns:
        query_typings.append((column.name, column.ch_type, _conversion_call(column.ch_type)))

    has_type_to_convert = any(call_tuple is not None for _, _, call_tuple in query_typings)
    # The guard and the type wrapper both re-select the output by name through HogQL, which keeps one
    # column per name. ClickHouse keeps a bare column's qualifier when another column takes its plain
    # name, so it can name columns `a.event` and `event` where HogQL names both `event`. Each item
    # carries its described name as its alias, so every column reaches the re-select.
    if window is not None or has_type_to_convert:
        alias_output_columns(query_node, [column.name for column in described_columns])
    if window is not None:
        query_node = wrap_with_incremental_guard(
            query_node,
            incremental_key=window.incremental_key,
            since=window.since,
            until=window.until,
            include_null_keys=window.include_null_keys,
        )
    if has_type_to_convert:
        await logger.adebug("Query has fields that need converting")
        # ClickHouse keeps a bare column's qualifier when another column takes its plain name, so it
        # can name columns `a.event` and `event` where HogQL names both `event`. The wrapper reads the
        # columns by their described names, so each item carries that name as its alias.
        alias_output_columns(query_node, [column.name for column in described_columns])
        select_fields: list[ast.Expr] = []
        for column_name, ch_type, call_tuple in query_typings:
            if call_tuple is not None:
                if ch_type.lower().startswith("array("):
                    await logger.adebug(
                        f"Converting {column_name} of type {ch_type} using arrayMap with {call_tuple[0]}(..)"
                    )
                    element_conversion = ast.Lambda(
                        args=["x"],
                        expr=ast.Call(name=call_tuple[0], args=[ast.Field(chain=["x"]), *call_tuple[1]]),
                    )
                    select_fields.append(
                        ast.Alias(
                            expr=ast.Call(name="arrayMap", args=[element_conversion, ast.Field(chain=[column_name])]),
                            alias=column_name,
                        )
                    )
                else:
                    await logger.adebug(
                        f"Converting {column_name} of type {ch_type} to be wrapped with {call_tuple[0]}(..)"
                    )
                    select_fields.append(
                        ast.Alias(
                            expr=ast.Call(name=call_tuple[0], args=[ast.Field(chain=[column_name]), *call_tuple[1]]),
                            alias=column_name,
                        )
                    )
            else:
                select_fields.append(ast.Field(chain=[column_name]))
        query_node = ast.SelectQuery(select=select_fields, select_from=ast.JoinExpr(table=query_node))

    context.output_format = "ArrowStream"
    settings.preferred_block_size_bytes = MB_100_IN_BYTES

    # each prepare pass owns its deadline clock, so the DESCRIBE round trip above is not charged
    # to view resolution
    with tracer.start_as_current_span("materialize_view.prepare_arrow_query"):
        arrow_prepared_hogql_query = await database_sync_to_async_pool(prepare_ast_for_printing)(
            query_node,
            context=context,
            dialect="clickhouse",
            stack=[],
            settings=settings,
            resolver_factory=bounded_resolver_factory_for_view(view_name),
        )

    if arrow_prepared_hogql_query is None:
        raise EmptyHogQLResponseColumnsError()

    arrow_printed = await database_sync_to_async_pool(print_prepared_ast)(
        arrow_prepared_hogql_query, context=context, dialect="clickhouse", stack=[], settings=settings
    )

    # The query goes in a field rather than the message: only the message is copied into the
    # log_entries row users can read, and the compiled query is the saved query's own SQL.
    await logger.adebug("Running clickhouse query", query=arrow_printed)
    query_id = await _start_query(progress, logger, "reading from ClickHouse")

    async with (
        _clickhouse_query_semaphore,
        get_clickhouse_client(max_block_size=CLICKHOUSE_MAX_BLOCK_SIZE_ROWS) as client,
    ):
        if on_query_start is not None:
            on_query_start()
        batches = []
        batches_size = 0
        yielded_results = False
        arrow_schema: pa.Schema | None = None
        ch_typings_pairs = [(column_name, column_type) for column_name, column_type, _ in query_typings]

        def capture_arrow_schema(schema: pa.Schema) -> None:
            nonlocal arrow_schema
            arrow_schema = schema

        with tags_context(**context.read_tags()), _span_kept_out_of_context("materialize_view.clickhouse_stream"):
            async for batch in client.astream_query_as_arrow(
                arrow_printed,
                query_parameters=context.values,
                on_schema=capture_arrow_schema,
                external_tables=list(context.external_tables.values()),
                query_id=query_id,
            ):
                batches_size = batches_size + batch.nbytes
                batches.append(batch)

                if batches_size >= MB_100_IN_BYTES:
                    await logger.adebug(
                        f"Yielding {len(batches)} batches for total size of {batches_size / 1000 / 1000}MB"
                    )
                    yield (concat_batches(batches), ch_typings_pairs)
                    yielded_results = True
                    batches_size = 0
                    batches = []

        if len(batches) > 0:
            await logger.adebug(f"Yielding {len(batches)} batches for total size of {batches_size / 1000 / 1000}MB")
            yield (concat_batches(batches), ch_typings_pairs)
            yielded_results = True

        if not yielded_results:
            # zero-row result. yield a single empty batch carrying the query's schema so
            # downstream can still write a delta table (and an empty queryable parquet)
            # instead of leaving the model with no DataWarehouseTable at all.
            await logger.adebug(
                "Query returned zero batches; yielding empty batch with schema for queryable empty table"
            )
            if arrow_schema is None:
                raise EmptyHogQLResponseColumnsError()
            empty_batch = pa.RecordBatch.from_arrays(
                [pa.array([], type=field.type) for field in arrow_schema], schema=arrow_schema
            )
            yield (empty_batch, ch_typings_pairs)


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class IncrementalWindow:
    incremental_key: str
    since: IncrementalKeyValue | None
    until: IncrementalKeyValue | None = None
    include_null_keys: bool = False


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class MatviewInputObjects:
    team: Team
    node: Node
    saved_query: DataWarehouseSavedQuery
    job: DataModelingJob


@database_sync_to_async_pool
def _get_matview_input_objects(
    inputs: MaterializeViewInputs,
) -> MatviewInputObjects:
    team = Team.objects.get(id=inputs.team_id)
    node = Node.objects.prefetch_related("saved_query").get(
        id=inputs.node_id, team_id=inputs.team_id, dag_id=inputs.dag_id
    )
    if node.type == NodeType.TABLE:
        raise InvalidNodeTypeException(f"Cannot materialize a TABLE node: {node.name}")
    if node.saved_query is None:
        raise InvalidNodeTypeException(f"Node {node.name} has no saved_query")
    # we explicitly get the saved query to avoid sync_to_async issues later for things like folder_path
    saved_query = (
        DataWarehouseSavedQuery.objects.select_related("team", "table")
        .exclude(deleted=True)
        .get(id=node.saved_query.id, team_id=inputs.team_id)
    )
    if saved_query.origin == DataWarehouseSavedQuery.Origin.ENDPOINT:
        prepare_executable_query(saved_query)

    job = DataModelingJob.objects.get(id=inputs.job_id, team_id=inputs.team_id)
    return MatviewInputObjects(team=team, node=node, saved_query=saved_query, job=job)


async def _build_person_property_sink(
    objects: MatviewInputObjects, job_id: str, logger: FilteringBoundLogger, *, incremental: bool
) -> PersonPropertyRowSink | None:
    """A sink for this view, or None when no warehouse property reads it.

    The gate is one query behind ``should_run()``, so a view nobody maps pays that and nothing else.
    A failure to resolve it must not fail the materialization, which is the run that matters.
    """
    sink = PersonPropertyRowSink(
        team_id=objects.team.pk,
        binding=saved_query_binding(objects.saved_query.id),
        job_id=job_id,
        logger=logger,
        is_incremental=incremental,
    )
    try:
        return sink if await sink.should_run() else None
    except Exception as e:
        await logger.awarning(f"Could not resolve person-property staging for this view: {e}")
        if not is_transient_db_error(e):
            capture_exception(e)
        return None


async def _account_property_sync_enabled(
    objects: MatviewInputObjects, job_id: str, logger: FilteringBoundLogger
) -> bool:
    sink = AccountPropertyRowSink(
        team_id=objects.team.pk,
        binding=saved_query_binding(objects.saved_query.id),
        job_id=job_id,
        logger=logger,
    )
    try:
        return await sink.should_run()
    except Exception as error:
        await logger.awarning(f"Could not resolve account-property staging for this view: {error}")
        if not is_transient_db_error(error):
            capture_exception(error)
        return False


async def _clear_person_property_staging(sink: PersonPropertyRowSink, logger: FilteringBoundLogger) -> bool:
    """Clear stale staged rows at run start. Never raises, for the same reason staging doesn't."""
    try:
        await sink.clear()
    except Exception as e:
        await logger.awarning(f"Could not clear stale person-property staging: {e}")
        if not isinstance(e, NonReportableError):
            capture_exception(e)
        return False
    return True


async def _stage_person_property_batch(
    sink: PersonPropertyRowSink | None, batch_index: int, batch: pa.RecordBatch, *, fatal: bool
) -> bool:
    """Stage one written batch's projected columns, if a warehouse property reads this view.

    Staged from the transformed batch, so the values a person property gets are the ones the Delta
    table gets.

    ``fatal`` follows the write path. A full rebuild re-stages every row on its next run, so there a
    staging failure only costs that run's updates and is swallowed (``fatal=False``). An incremental
    run stages only its own window and then advances the watermark past it, so a swallowed failure
    would move the watermark past rows that never reached staging, which no later incremental run
    re-stages until they change again. The incremental path therefore raises (``fatal=True``) to fail
    the run before the watermark is recorded — matching the import pipeline's sink contract — so
    Temporal retries the whole window.
    """
    if sink is None:
        return False
    try:
        await sink.stage_chunk(batch_index, pa.Table.from_batches([batch]))
    except Exception as e:
        await sink.logger.awarning(f"Failed to stage person-property batch {batch_index}: {e}")
        if fatal:
            raise
        if not isinstance(e, NonReportableError):
            capture_exception(e)
        return False
    return True


FAILED_UPDATE_REASON_PREFIX = "incremental update failed: "


def _failed_update_reason(error: Exception) -> str:
    """Why a rebuild is happening, short enough for ``DataModelingJob.full_refresh_reason``."""
    limit = DataModelingJob._meta.get_field("full_refresh_reason").max_length
    assert limit is not None
    return f"{FAILED_UPDATE_REASON_PREFIX}{error}"[:limit]


@database_sync_to_async_pool
def _drop_watermark_and_say_why(saved_query: DataWarehouseSavedQuery, job: DataModelingJob, reason: str) -> None:
    """Clear the watermark and record the reason together, so a retry cannot find one without it."""
    with transaction.atomic():
        clear_incremental_state(saved_query)
        job.full_refresh_reason = reason
        job.save()


def _rebuild_run_mode(snapshot: "_SnapshotRunContext | None") -> str:
    return DataModelingJob.RunMode.SNAPSHOT if snapshot is not None else DataModelingJob.RunMode.FULL_REFRESH


def _reason_to_record(job: DataModelingJob, plan: WritePlan) -> str | None:
    """The reason this run rebuilt, keeping the one a failed attempt of the same job wrote."""
    if plan.incremental:
        return None

    recorded = job.full_refresh_reason
    if recorded is not None and recorded.startswith(FAILED_UPDATE_REASON_PREFIX):
        return recorded
    # A failed rebuild clears the watermark, so its retry plans "first run". The reason the
    # earlier attempt recorded is the real one.
    if recorded is not None and plan.reason == "first run":
        return recorded

    return plan.reason


@dataclasses.dataclass(frozen=False, slots=True)
class _AttemptProgress:
    """The attempt's current step, held in memory so that the line logged when the attempt ends
    can say where it stopped. A timeout reaches the activity as a cancellation inside whatever
    it was awaiting, so nothing else records the step."""

    job_id: str
    attempt: int
    step: str = "preparing"
    step_started_at: float = dataclasses.field(default_factory=time.monotonic)
    batches: int = 0
    rows: int = 0
    queries: int = 0
    query_id: str | None = None
    batch_seconds: dict[str, float] = dataclasses.field(default_factory=dict)
    window: str | None = None
    window_started_at: float = 0.0
    window_rows_at_start: int = 0
    window_seconds: dict[str, float] = dataclasses.field(default_factory=dict)

    def enter(self, step: str) -> None:
        now = time.monotonic()
        elapsed = now - self.step_started_at
        self.batch_seconds[self.step] = self.batch_seconds.get(self.step, 0.0) + elapsed
        if self.window is not None:
            self.window_seconds[self.step] = self.window_seconds.get(self.step, 0.0) + elapsed
        self.step = step
        self.step_started_at = now

    def start_window(self, window: str) -> None:
        self.enter(self.step)
        self.window = window
        self.window_started_at = time.monotonic()
        self.window_rows_at_start = self.rows
        self.window_seconds = {}

    def finish_window(self) -> str:
        self.enter(self.step)
        steps = ", ".join(f"{step} {seconds:.1f}s" for step, seconds in self.window_seconds.items())
        query = f", query_id={self.query_id}" if self.query_id else ""
        message = (
            f"Finished window {self.window}: {self.rows - self.window_rows_at_start:,} rows "
            f"in {time.monotonic() - self.window_started_at:.1f}s ({steps}){query}"
        )
        self.window = None
        return message

    def next_query_id(self) -> str:
        self.queries += 1
        self.query_id = f"{self.job_id}-a{self.attempt}-{self.queries}"
        return self.query_id

    def finish_batch(self, rows: int) -> str:
        self.enter(self.step)
        self.batches += 1
        self.rows += rows
        steps = ", ".join(f"{step} {seconds:.1f}s" for step, seconds in self.batch_seconds.items())
        self.batch_seconds = {}
        return f"Wrote batch {self.batches}: {rows:,} rows, {self.rows:,} in total ({steps})"

    def where_it_stopped(self) -> str:
        in_step = time.monotonic() - self.step_started_at
        batch_word = "batch" if self.batches == 1 else "batches"
        query = f", query_id={self.query_id}" if self.query_id else ""
        window = f" in the window {self.window}" if self.window else ""
        return (
            f"while {self.step}{window} ({in_step:.0f}s in that step), "
            f"after {self.batches} {batch_word} and {self.rows:,} rows{query}"
        )


def _batch_span(name: str, batch: pa.RecordBatch) -> contextlib.AbstractContextManager[trace.Span]:
    return tracer.start_as_current_span(name, attributes={"rows": batch.num_rows, "bytes": batch.nbytes})


async def _start_query(progress: _AttemptProgress | None, logger: FilteringBoundLogger, step: str) -> str:
    if progress is None:
        return str(uuid.uuid4())
    progress.enter(step)
    query_id = progress.next_query_id()
    await logger.ainfo(f"Started ClickHouse query {query_id} ({step})")
    return query_id


async def _open_delta_table(table_uri: str, storage_options: dict[str, str]) -> deltalake.DeltaTable:
    return await asyncio.to_thread(deltalake.DeltaTable, table_uri, storage_options=storage_options)


async def _materialize_fully(
    objects: MatviewInputObjects,
    plan: WritePlan,
    hogql_query: str,
    table_uri: str,
    storage_options: dict[str, str],
    logger: FilteringBoundLogger,
    cdp_sink: "_CDPRowSink",
    person_property_sink: PersonPropertyRowSink | None = None,
    person_property_staging_cleared: bool = False,
    *,
    progress: _AttemptProgress,
    snapshot: "_SnapshotRunContext | None" = None,
) -> _FullMaterializationResult:
    """Rebuild the whole table from the query. The only path that creates a Delta table, and the
    fallback for every case the incremental path cannot serve."""
    # The rebuild rewrites the table in place, so a failure after the delete leaves a partial table.
    # The stored watermark and fingerprint still describe the last complete table, and the next
    # plan would upsert onto the partial one. Clear them before the delete so that the next run
    # rebuilds again. The end of a successful rebuild stores them again.
    await database_sync_to_async_pool(clear_incremental_state)(objects.saved_query)

    # delete existing table first to avoid schema conflicts
    s3 = get_s3_client()
    try:
        # non-blocking delete returns control to the event loop so heartbeats continue
        await asyncio.to_thread(s3.delete, table_uri, recursive=True)
        await logger.adebug(f"Table recursively deleted: uri={table_uri}")
    except FileNotFoundError:
        await logger.adebug(f"Skipping deletion because table not found: uri={table_uri}")

    row_count = 0
    delta_table: deltalake.DeltaTable | None = None
    # cache the schema of the first batch so we can synthesize an empty parquet for
    # zero-row results without going through delta-rs (whose Schema is arro3, not
    # pyarrow).
    pa_schema: pa.Schema | None = None
    watermark: typing.Any = None
    # The declared unique key is enforced while seeding too: a table born with null or duplicate
    # keys would break every later upsert's contract, silently.
    snapshot_key = snapshot.config.unique_key if snapshot is not None else None
    unique_key = snapshot_key or (plan.config.unique_key if plan.config is not None else None)
    tracker = UniqueKeyTracker(unique_key) if unique_key else None
    person_property_complete_table_read = person_property_sink is not None and person_property_staging_cleared

    # write each batch as its own delta commit, imitating the data_imports pipeline
    # (DeltaWriter.write): the first batch overwrites — creating the
    # table from the exact arrow schema, which pins column case like `personId` — and
    # later batches append with schema_mode="merge". this keeps peak memory at ~one
    # batch (hogql_table yields ~100MB combined batches) and, because each write is a
    # brief to_thread released between batches, never pins a worker thread for the whole
    # read — which is what starved the shared executor that heartbeats/db/logging use.
    batch_index = 0
    key_columns = _key_columns(plan)
    progress.enter("reading from ClickHouse")
    try:
        async for batch, ch_types in hogql_table(hogql_query, objects.team, logger, progress=progress):
            progress.enter("converting the batch")
            batch = _converted_batch(batch, ch_types, key_columns)
            if snapshot is not None:
                assert_snapshot_contract(batch, snapshot.config.unique_key)
                await snapshot.lock.renew_if_due()
            if tracker is not None:
                await asyncio.to_thread(tracker.check, batch)
            progress.enter("staging person properties")
            staged = await _stage_person_property_batch(person_property_sink, batch_index, batch, fatal=False)
            person_property_complete_table_read = person_property_complete_table_read and staged
            batch_index += 1
            progress.enter("writing to Delta")
            with _batch_span("materialize_view.write_batch", batch):
                if delta_table is None:
                    pa_schema = batch.schema
                    await asyncio.to_thread(
                        deltalake.write_deltalake,
                        table_or_uri=table_uri,
                        data=batch,
                        mode="overwrite",
                        schema_mode="overwrite",
                        storage_options=storage_options,
                        writer_properties=FULL_REFRESH_WRITER_PROPERTIES,
                    )
                    delta_table = await _open_delta_table(table_uri, storage_options)
                else:
                    await asyncio.to_thread(
                        deltalake.write_deltalake,
                        table_or_uri=delta_table,
                        data=batch,
                        mode="append",
                        schema_mode="merge",
                        storage_options=storage_options,
                        writer_properties=FULL_REFRESH_WRITER_PROPERTIES,
                    )
            # Staged only once the batch is committed: a run that announces rows it then fails to write
            # cannot take the announcement back.
            progress.enter("staging CDP rows")
            await cdp_sink.stage(batch)
            if plan.config is not None and plan.config.incremental_key in batch.schema.names:
                watermark = max_of(batch, plan.config.incremental_key, watermark)
            row_count = row_count + batch.num_rows
            objects.job.rows_materialized = row_count
            progress.enter("saving the job")
            await database_sync_to_async_pool(objects.job.save)()
            await logger.ainfo(progress.finish_batch(batch.num_rows))
            progress.enter("reading from ClickHouse")
    finally:
        if tracker is not None:
            tracker.close()

    await logger.ainfo(f"Finished writing to delta table. row_count={row_count}")
    files = LiveFiles(uris=[], sizes_by_relative_path={})
    if delta_table is not None:
        await _compact_when_fragmented(delta_table, logger, progress)
        progress.enter("vacuuming the Delta table")
        await _vacuum(delta_table, logger)
        files = live_files(delta_table)
        if not files.uris and row_count == 0 and pa_schema is not None:
            # delta-rs writes no parquet for an empty batch. emit one so the
            # queryable folder has a file with a schema attached that's queryable
            progress.enter("writing an empty parquet file")
            empty_parquet_uri = await _write_empty_parquet_for_zero_rows(table_uri, pa_schema, logger)
            files = LiveFiles(uris=[empty_parquet_uri], sizes_by_relative_path={})

    # Recording the watermark here is what lets the *next* run go incremental. A rebuild that
    # can't produce one (no config, or the key missing from the output) simply leaves the query
    # on the full-refresh path.
    if plan.config is not None and plan.fingerprint is not None and watermark is not None:
        progress.enter("saving the watermark")
        await database_sync_to_async_pool(set_incremental_state)(
            objects.saved_query,
            watermark=watermark,
            fingerprint=plan.fingerprint,
            mode="full_refresh",
            table_uri=table_uri,
        )
    return _FullMaterializationResult(
        row_count=row_count,
        files=files,
        person_property_complete_table_read=person_property_complete_table_read,
    )


async def _materialize_incrementally(
    objects: MatviewInputObjects,
    plan: WritePlan,
    hogql_query: str,
    table_uri: str,
    storage_options: dict[str, str],
    logger: FilteringBoundLogger,
    cdp_sink: "_CDPRowSink",
    person_property_sink: PersonPropertyRowSink | None = None,
    *,
    progress: _AttemptProgress,
) -> tuple[int, LiveFiles]:
    """Upsert only the rows at or after the watermark into the existing table.

    The watermark is saved after the last upsert but before the queryable publish. That is only
    safe because ``prepare_s3_files_for_querying`` re-copies the whole table's ``file_uris()`` on
    every run: if the publish dies, the next run's publish still picks up these rows. Changing the
    publish to copy incrementally would break that, so the two decisions are linked.
    """
    config = plan.config
    assert config is not None  # resolve_write_plan only sets incremental with a config

    delta_table = await _open_delta_table(table_uri, storage_options)
    # Wrapped in pa.schema() because delta-rs hands back an arro3 schema, whose DataType does not
    # compare equal to pyarrow's. arro3 exposes the Arrow PyCapsule interface, which pa.schema()
    # consumes at runtime even though its stubs don't advertise it.
    target_schema = pa.schema(typing.cast(typing.Any, delta_table.schema().to_arrow()))
    window = IncrementalWindow(incremental_key=config.incremental_key, since=plan.since)

    row_count = 0
    watermark: typing.Any = None
    tracker = UniqueKeyTracker(config.unique_key)
    # Staged per attempt, never cleared: a retry resumes past the watermark the failed attempt
    # already saved, so its staged rows are that window's only record (see PersonPropertyRowSink).
    batch_index = 0
    key_columns = _key_columns(plan)

    progress.enter("reading from ClickHouse")
    try:
        async for batch, ch_types in hogql_table(hogql_query, objects.team, logger, window=window, progress=progress):
            progress.enter("converting the batch")
            batch = _converted_batch(batch, ch_types, key_columns)

            if batch.num_rows == 0:
                # A quiet window is normal. Nothing to upsert, and no watermark to advance.
                progress.enter("reading from ClickHouse")
                continue

            assert_schema_matches(batch, target_schema)
            # Checked before the upsert so a duplicate split across batches fails the run instead
            # of the later batch silently replacing the earlier one.
            await asyncio.to_thread(tracker.check, batch)
            progress.enter("staging person properties")
            await _stage_person_property_batch(person_property_sink, batch_index, batch, fatal=True)
            batch_index += 1

            progress.enter("upserting into Delta")
            with _batch_span("materialize_view.upsert_batch", batch):
                stats = await asyncio.to_thread(
                    upsert_batch,
                    table_uri,
                    storage_options,
                    batch,
                    config.unique_key,
                    commit_metadata={"posthog_job_id": str(objects.job.id)},
                )
            progress.enter("staging CDP rows")
            await cdp_sink.stage(batch)

            watermark = max_of(batch, config.incremental_key, watermark)
            row_count = row_count + batch.num_rows
            objects.job.rows_materialized = row_count
            progress.enter("saving the job")
            await database_sync_to_async_pool(objects.job.save)()
            await logger.ainfo(progress.finish_batch(batch.num_rows), **upsert_stats_fields(stats))
            progress.enter("reading from ClickHouse")
    except DuplicateUniqueKeyError:
        # The watermark stays, because a rebuild would fail on the same repeat. The rows already
        # upserted from earlier batches are safe to keep: the next run re-reads them from the
        # same watermark and upserts them again.
        raise
    except (IncrementalWriteError, IncrementalFilterError) as err:
        # Every other one of these means the table and the query have diverged in a way an upsert can't
        # reconcile. Dropping the watermark makes the retry rebuild instead of writing rows that
        # would be wrong, so the failure costs a full refresh rather than silent corruption.
        await _drop_watermark_and_say_why(objects.saved_query, objects.job, _failed_update_reason(err))
        if isinstance(err, SchemaDriftError):
            await logger.awarning(f"Rebuilding after schema drift: {err}")
        raise
    finally:
        tracker.close()

    if watermark is not None:
        progress.enter("saving the watermark")
        await database_sync_to_async_pool(set_incremental_state)(
            objects.saved_query,
            watermark=watermark,
            fingerprint=plan.fingerprint,
            mode="incremental",
            table_uri=table_uri,
        )

    # Reopened because deltalite commits through its own handle, leaving this one pinned to the
    # snapshot from before the upserts. Maintaining or listing files off the stale handle would
    # publish the pre-run file set and lose everything this run wrote.
    progress.enter("reopening the Delta table")
    delta_table = await _open_delta_table(table_uri, storage_options)

    await _compact_when_fragmented(delta_table, logger, progress)
    progress.enter("vacuuming the Delta table")
    await _vacuum(delta_table, logger)

    # Re-listed after maintenance: compaction rewrites files, so the pre-compaction list would
    # name parquet the publish can no longer copy.
    return row_count, live_files(delta_table)


async def _compact_when_fragmented(
    delta_table: deltalake.DeltaTable, logger: FilteringBoundLogger, progress: _AttemptProgress
) -> None:
    file_count = len(delta_table.file_uris())
    if file_count <= COMPACT_FILE_THRESHOLD:
        return
    await logger.ainfo(f"Compacting delta table ({file_count} files)")
    progress.enter("compacting the Delta table")
    await _compact(delta_table)


@tracer.start_as_current_span("materialize_view.compact")
async def _compact(delta_table: deltalake.DeltaTable) -> None:
    await asyncio.to_thread(delta_table.optimize.compact)


@tracer.start_as_current_span("materialize_view.vacuum")
async def _vacuum(delta_table: deltalake.DeltaTable, logger: FilteringBoundLogger) -> None:
    """Full vacuum, not the delta-rs 1.x default of lite.

    A killed upsert leaves parquet that was never committed, so it carries no tombstone, and lite
    vacuum only reclaims tombstoned files. Those orphans would otherwise accumulate forever and
    inflate every later publish copy and folder-size read.

    The vacuum commits to the delta log, so it can lose a commit race with a concurrent writer. The
    run's data and watermark are already committed when this runs, and the next run vacuums again,
    so a conflict here only logs a warning. It must not fail the run and make Temporal redo all the
    work.
    """
    await logger.ainfo("Vacuuming delta table")
    try:
        await asyncio.to_thread(
            delta_table.vacuum,
            retention_hours=DELTA_TABLE_RETENTION_HOURS,
            enforce_retention_duration=False,
            dry_run=False,
            full=True,
        )
    except deltalake.exceptions.CommitFailedError as e:
        await logger.awarning(f"Skipped the delta table vacuum because of a commit conflict: {e}")


KEY_RANGE_ALIAS = "__ph_key_range"
HAS_ROWS_ALIAS = "__ph_has_rows"
# A window's reads get the ClickHouse limit plus this margin, so a stream that stops sending
# without an error still ends and the window is retried at half its span.
WINDOW_DEADLINE_MARGIN = dt.timedelta(minutes=5)
FIRST_BUILD_RESUMED_REASON = "first build resumed"
SINK_STAGING_BATCH_ROWS = 100_000
FIRST_BUILD_UNFINISHED_REASON = "first build unfinished and windowed materialization is off"
# HogQL prints a date bound as toDate(), which ClickHouse clamps to 1970-01-01, so a window cannot
# bound a Date32 or DateTime64 key earlier than that. Such data builds in one query.
UNIX_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)

# ClickHouse stopped a window because it asked for too much, which a narrower window asks less of.
_WINDOW_TOO_BIG_ERRORS = (
    ClickHouseQueryTimeoutError,
    ClickHouseMemoryLimitExceededError,
    ClickHouseTooManyBytesError,
    ClickHouseTooManyRowsOrBytesError,
)


class WindowCannotShrinkError(NonReportableError):
    """A window at the smallest span still timed out or produced too many keys. A retry runs the same
    window again, so the run fails without one and keeps the windows it already saved."""


@frozen
class _KeyRange:
    minimum: IncrementalKeyValue | None
    maximum: IncrementalKeyValue | None


@frozen
class _WindowPlan:
    start: IncrementalKeyValue
    end: IncrementalKeyValue
    span: WindowSpan
    first_build: bool
    resumed_first_build: bool
    backfill_until: int | None = None
    backfill_span: int | None = None
    window_span: int | None = None

    @property
    def rebuilds(self) -> bool:
        return self.first_build or self.resumed_first_build


@dataclasses.dataclass(frozen=False, slots=True)
class _WrittenRows:
    row_count: int = 0
    watermark: IncrementalKeyValue | None = None
    # The schema of the batch that created the table, for an empty parquet when no rows came back.
    schema: pa.Schema | None = None


def _window_deadline_seconds() -> float:
    return HOGQL_INCREASED_MAX_EXECUTION_TIME + WINDOW_DEADLINE_MARGIN.total_seconds()


_Read = typing.TypeVar("_Read")


class _ReadDeadline:
    """Bounds a query's reads from the moment it holds a ClickHouse slot. Writes run between reads
    and outside the deadline, so a timeout never cancels a write that runs in a thread."""

    def __init__(self) -> None:
        self._when: float | None = None
        self._scope: asyncio.Timeout | None = None

    def start(self) -> None:
        self._when = asyncio.get_running_loop().time() + _window_deadline_seconds()
        if self._scope is not None:
            self._scope.reschedule(self._when)

    async def read(self, batches: typing.AsyncGenerator[_Read]) -> typing.AsyncGenerator[_Read]:
        async with contextlib.aclosing(batches):
            while True:
                async with asyncio.timeout_at(self._when) as scope:
                    self._scope = scope
                    try:
                        batch = await anext(batches)
                    except StopAsyncIteration:
                        return
                    finally:
                        self._scope = None
                yield batch


async def _first_batch(
    query: ast.SelectQuery | ast.SelectSetQuery,
    team: Team,
    logger: FilteringBoundLogger,
    progress: _AttemptProgress | None = None,
) -> pa.RecordBatch | None:
    """The first non-empty batch. The stream closes on return, so the probe gives its ClickHouse slot
    back at once instead of when the garbage collector finds it."""
    deadline = _ReadDeadline()
    async with contextlib.aclosing(
        deadline.read(hogql_table(query, team, logger, progress=progress, on_query_start=deadline.start))
    ) as stream:
        async for batch, ch_types in stream:
            if batch.num_rows:
                # ClickHouse sends a DateTime as uint32 seconds. Unconverted, a datetime key would
                # plan integer windows.
                return arrow_batch_transforms._transform_date_and_datetimes(batch, ch_types)
    return None


async def _probe_key_range(
    hogql_query: str,
    team: Team,
    logger: FilteringBoundLogger,
    incremental_key: str,
    progress: _AttemptProgress | None = None,
) -> _KeyRange:
    key = ast.Field(chain=[KEY_RANGE_ALIAS, incremental_key])
    probe = ast.SelectQuery(
        select=[
            ast.Alias(alias="key_min", expr=ast.Call(name="min", args=[key])),
            ast.Alias(alias="key_max", expr=ast.Call(name="max", args=[key])),
        ],
        select_from=ast.JoinExpr(
            table=ungrouped_key_rows(hogql_query, incremental_key=incremental_key), alias=KEY_RANGE_ALIAS
        ),
    )
    batch = await _first_batch(probe, team, logger, progress)
    if batch is None:
        return _KeyRange(minimum=None, maximum=None)
    return _KeyRange(minimum=batch.column("key_min")[0].as_py(), maximum=batch.column("key_max")[0].as_py())


async def _sample_key(
    hogql_query: str,
    team: Team,
    logger: FilteringBoundLogger,
    incremental_key: str,
    progress: _AttemptProgress | None = None,
) -> IncrementalKeyValue | None:
    key = ast.Field(chain=[KEY_RANGE_ALIAS, incremental_key])
    sample = ast.SelectQuery(
        select=[ast.Alias(alias="key_sample", expr=key)],
        select_from=ast.JoinExpr(
            table=ungrouped_key_rows(hogql_query, incremental_key=incremental_key), alias=KEY_RANGE_ALIAS
        ),
        where=ast.Call(name="isNotNull", args=[key]),
        limit=ast.Constant(value=1),
    )
    batch = await _first_batch(sample, team, logger, progress)
    return None if batch is None else batch.column("key_sample")[0].as_py()


async def _has_rows(
    hogql_query: str,
    team: Team,
    logger: FilteringBoundLogger,
    incremental_key: str,
    *,
    since: IncrementalKeyValue | None = None,
    until: IncrementalKeyValue | None = None,
    progress: _AttemptProgress | None = None,
) -> bool:
    bounded = ungrouped_key_rows(hogql_query, incremental_key=incremental_key, since=since, until=until)
    existence = ast.SelectQuery(
        select=[ast.Alias(alias="hit", expr=ast.Constant(value=1))],
        select_from=ast.JoinExpr(table=bounded, alias=HAS_ROWS_ALIAS),
        limit=ast.Constant(value=1),
    )
    return await _first_batch(existence, team, logger, progress) is not None


def _shaped_like(key: IncrementalKeyValue, instant: dt.datetime) -> dt.datetime | dt.date:
    if isinstance(key, dt.datetime):
        return instant if key.tzinfo is not None else instant.replace(tzinfo=None)
    return instant.date()


def _key_filter_reaches_source(team: Team, view_name: str, hogql_query: str, incremental_key: str) -> bool:
    try:
        return key_filter_reaches_source(
            hogql_query,
            incremental_key,
            # The database the run reads, so an upstream materialized view stays a table here too.
            database=_materialization_database(team, create_default_modifiers_for_team(team)),
            resolver_factory=bounded_resolver_factory_for_view(view_name),
        )
    except Exception as error:
        capture_exception(error)
        return False


async def _plan_windows(
    objects: MatviewInputObjects,
    plan: WritePlan,
    hogql_query: str,
    logger: FilteringBoundLogger,
    *,
    cdp_sink: "_CDPRowSink",
    person_property_sink: PersonPropertyRowSink | None,
    progress: _AttemptProgress,
) -> _WindowPlan | None:
    """Windows for this run, or None to run one query as before."""
    config = plan.config
    if config is None:
        return None
    if not await database_sync_to_async_pool(windowed_materialization_enabled)(objects.team):
        return None
    progress.enter("planning windows")
    state = get_incremental_state(objects.saved_query)
    windows = await _windows_for_run(objects, plan, config, state, hogql_query, logger, progress)
    if windows is None and state.window_span is not None:
        # A size an earlier run halved to is for a build that needs windows. A run that needs none ends it.
        await database_sync_to_async_pool(clear_window_span)(objects.saved_query)
    return windows


async def _windows_for_run(
    objects: MatviewInputObjects,
    plan: WritePlan,
    config: IncrementalConfig,
    state: IncrementalState,
    hogql_query: str,
    logger: FilteringBoundLogger,
    progress: _AttemptProgress,
) -> _WindowPlan | None:
    # The check resolves the whole query, so an update that fits in one window skips it.
    catch_up = _catch_up_windows(plan.since, state) if plan.incremental else None
    if plan.incremental and catch_up is None:
        return None
    if not await database_sync_to_async_pool(_key_filter_reaches_source)(
        objects.team, objects.saved_query.name, hogql_query, config.incremental_key
    ):
        await logger.ainfo("Building in one query: a filter on the incremental key cannot reach the source table")
        return None
    if catch_up is not None:
        return catch_up
    try:
        return await _first_build_windows(objects, hogql_query, config, state.window_span, logger, progress)
    except Exception as error:
        # A probe that cannot run, for a query shape this planning does not support, must not stop a
        # build that one query serves. That query reports the query's own error if there is one.
        await logger.awarning(
            f"Building in one query: the windows could not be planned: {strip_hostname_from_error(str(error))}"
        )
        return None


def _catch_up_windows(since: IncrementalKeyValue, state: IncrementalState) -> _WindowPlan | None:
    span: WindowSpan | None
    end: IncrementalKeyValue
    if state.first_build_in_progress:
        # The saved watermark is where the unfinished build stopped. The lookback is for an update to a
        # finished table, and subtracting it here would repeat windows each attempt.
        saved = deserialize_watermark(state.watermark, state.watermark_type)
        since = since if saved is None else saved
    if state.first_build_in_progress and state.backfill_until is not None and state.backfill_span is not None:
        span, end = integer_span(state.backfill_span), state.backfill_until
    else:
        span = temporal_span_for(since)
        if span is None:
            return None
        assert isinstance(since, dt.date)
        end = _shaped_like(since, timezone.now())
    span = restored_span(span, state.window_span)
    try:
        fits = fits_in_one_window(since, end, span)
    except TypeError:
        return None
    if fits and not state.first_build_in_progress and state.sink_pending_since is None:
        return None
    return _WindowPlan(
        start=since,
        end=end,
        span=span,
        first_build=False,
        resumed_first_build=state.first_build_in_progress,
        window_span=state.window_span,
    )


async def _first_build_windows(
    objects: MatviewInputObjects,
    hogql_query: str,
    config: IncrementalConfig,
    saved_span: int | None,
    logger: FilteringBoundLogger,
    progress: _AttemptProgress,
) -> _WindowPlan | None:
    key = config.incremental_key
    sample = await _sample_key(hogql_query, objects.team, logger, key, progress=progress)
    if sample is None:
        return None
    span = temporal_span_for(sample)
    if span is not None:
        assert isinstance(sample, dt.date)
        return await _first_temporal_build_windows(
            objects, hogql_query, key, sample, restored_span(span, saved_span), saved_span, logger, progress
        )
    if isinstance(sample, bool) or not isinstance(sample, int):
        return None
    return await _first_integer_build_windows(objects, hogql_query, key, saved_span, logger, progress)


async def _first_temporal_build_windows(
    objects: MatviewInputObjects,
    hogql_query: str,
    key: str,
    sample: dt.date,
    span: WindowSpan,
    saved_span: int | None,
    logger: FilteringBoundLogger,
    progress: _AttemptProgress,
) -> _WindowPlan | None:
    async def has_rows_below(bound: IncrementalKeyValue) -> bool:
        return await _has_rows(hogql_query, objects.team, logger, key, until=bound, progress=progress)

    end = _shaped_like(sample, timezone.now())
    epoch = _shaped_like(sample, UNIX_EPOCH)
    start = await search_lower_bound(has_rows_below, end)
    if start is None:
        start = (await _probe_key_range(hogql_query, objects.team, logger, key, progress=progress)).minimum
        if start is not None and precedes(start, epoch):
            return None
    elif precedes(start, epoch):
        # The doubling search steps past the epoch whatever the data holds, so it says only that nothing
        # is below its last bound. A key before the epoch is read as a placeholder, which windows cannot
        # cover, but with none below the epoch the data starts after it.
        start = None if await has_rows_below(epoch) else epoch
    if start is None or fits_in_one_window(start, end, span):
        return None
    return _WindowPlan(
        start=start, end=end, span=span, first_build=True, resumed_first_build=False, window_span=saved_span
    )


async def _first_integer_build_windows(
    objects: MatviewInputObjects,
    hogql_query: str,
    key: str,
    saved_span: int | None,
    logger: FilteringBoundLogger,
    progress: _AttemptProgress,
) -> _WindowPlan | None:
    key_range = await _probe_key_range(hogql_query, objects.team, logger, key, progress=progress)
    key_min, key_max = key_range.minimum, key_range.maximum
    if not isinstance(key_min, int) or not isinstance(key_max, int):
        return None
    # The observed maximum is inclusive and window ends are exclusive.
    end = key_max + 1
    initial = initial_span(key_min, end)
    if initial is None or not isinstance(initial.size, int):
        return None
    span = restored_span(initial, saved_span)
    if fits_in_one_window(key_min, end, span):
        return None
    return _WindowPlan(
        start=key_min,
        end=end,
        span=span,
        first_build=True,
        resumed_first_build=False,
        backfill_until=end,
        backfill_span=initial.size,
        window_span=saved_span,
    )


async def _target_schema(table_uri: str, storage_options: dict[str, str]) -> pa.Schema:
    delta_table = await _open_delta_table(table_uri, storage_options)
    # See _materialize_incrementally for why the arro3 schema is rewrapped.
    return pa.schema(typing.cast(typing.Any, delta_table.schema().to_arrow()))


def _converted_batch(
    batch: pa.RecordBatch, ch_types: list[tuple[str, str]], key_columns: frozenset[str]
) -> pa.RecordBatch:
    batch = arrow_batch_transforms._transform_unsupported_decimals(batch)
    batch = arrow_batch_transforms._replace_invalid_utf8(batch, key_columns=key_columns)
    batch = arrow_batch_transforms._transform_date_and_datetimes(batch, ch_types)
    batch = arrow_batch_transforms._transform_unsigned_integers(batch)
    return arrow_batch_transforms._force_nullable(batch)


async def _write_window(
    objects: MatviewInputObjects,
    config: IncrementalConfig,
    batches: typing.AsyncIterator[_BatchWithTypes],
    table_uri: str,
    storage_options: dict[str, str],
    logger: FilteringBoundLogger,
    written: _WrittenRows,
    *,
    target_schema: pa.Schema | None,
    key_columns: frozenset[str],
    progress: _AttemptProgress,
    build_tracker: UniqueKeyTracker | None,
    snapshot: "_SnapshotRunContext | None" = None,
) -> None:
    """Write one window. Without a ``target_schema`` the window seeds the table: its first batch
    creates the table and the rest append. Otherwise every batch is upserted.

    A first build passes the tracker that holds every key it wrote, so a key repeated in a later
    window fails the run as it does in one query. An update checks only its own window: a key it
    repeats from an earlier run or window replaces that row."""
    seeding = target_schema is None
    tracker = build_tracker if build_tracker is not None else UniqueKeyTracker(config.unique_key)
    try:
        async for batch, ch_types in batches:
            progress.enter("converting the batch")
            batch = _converted_batch(batch, ch_types, key_columns)
            creates_table = seeding and written.schema is None
            if batch.num_rows == 0 and not creates_table:
                progress.enter("reading from ClickHouse")
                continue
            if target_schema is not None:
                assert_schema_matches(batch, target_schema)
            if snapshot is not None:
                assert_snapshot_contract(batch, snapshot.config.unique_key)
                await snapshot.lock.renew_if_due()
            await asyncio.to_thread(tracker.check, batch)

            stats_fields: dict[str, int | float | str | bool] = {}
            if seeding:
                progress.enter("writing to Delta")
                with _batch_span("materialize_view.write_batch", batch):
                    if creates_table:
                        await asyncio.to_thread(
                            deltalake.write_deltalake,
                            table_or_uri=table_uri,
                            data=batch,
                            mode="overwrite",
                            schema_mode="overwrite",
                            storage_options=storage_options,
                        )
                        written.schema = batch.schema
                    else:
                        await asyncio.to_thread(
                            deltalake.write_deltalake,
                            table_or_uri=table_uri,
                            data=batch,
                            mode="append",
                            schema_mode="merge",
                            storage_options=storage_options,
                        )
            else:
                progress.enter("upserting into Delta")
                with _batch_span("materialize_view.upsert_batch", batch):
                    stats = await asyncio.to_thread(
                        upsert_batch,
                        table_uri,
                        storage_options,
                        batch,
                        config.unique_key,
                        commit_metadata={"posthog_job_id": str(objects.job.id)},
                    )
                stats_fields = upsert_stats_fields(stats)

            if config.incremental_key in batch.schema.names:
                written.watermark = max_of(batch, config.incremental_key, written.watermark)
            written.row_count += batch.num_rows
            objects.job.rows_materialized = written.row_count
            progress.enter("saving the job")
            await database_sync_to_async_pool(objects.job.save)()
            await logger.ainfo(progress.finish_batch(batch.num_rows), **stats_fields)
            progress.enter("reading from ClickHouse")
    finally:
        if build_tracker is None:
            tracker.close()


def _built_through_by(saved_query: DataWarehouseSavedQuery, job_id: str) -> IncrementalKeyValue | None:
    """The saved key, when ``job_id`` is the job that moved it there."""
    state = get_incremental_state(saved_query)
    if state.progress_job_id != job_id:
        return None
    return deserialize_watermark(state.watermark, state.watermark_type)


def _no_retry_fixes(error: Exception) -> bool:
    # Imported here because the workflow module imports this one.
    from products.data_modeling.backend.temporal.workflows.materialize_view import NON_RETRYABLE_ERRORS

    return type(error).__name__ in NON_RETRYABLE_ERRORS


def _keys_repeat_only_within_a_window(config: IncrementalConfig) -> bool:
    """True when the unique key holds the incremental key.

    Windows cover separate ranges of the incremental key, and both the source filter and the guard
    on the output column keep every row inside its window, so two rows in different windows always
    differ in their unique key."""
    return config.incremental_key in config.unique_key


def _seed_unique_keys(
    tracker: UniqueKeyTracker,
    table_uri: str,
    storage_options: dict[str, str],
    config: IncrementalConfig,
    below: IncrementalKeyValue,
    *,
    include_null_keys: bool,
) -> None:
    """Load the unique keys a build already wrote below ``below`` into ``tracker``.

    Rows at or above ``below`` are read again by the window that starts there, so they are left out
    or each would count as its own repeat. The rows stream with only their key columns."""
    dataset = deltalake.DeltaTable(table_uri, storage_options=storage_options).to_pyarrow_dataset()
    key = pc.field(config.incremental_key)
    written_below = key < below
    if include_null_keys:
        written_below = written_below | key.is_null()
    for batch in dataset.to_batches(columns=list(config.unique_key), filter=written_below):
        tracker.check(batch)


async def _materialize_in_windows(
    objects: MatviewInputObjects,
    plan: WritePlan,
    windows: _WindowPlan,
    hogql_query: str,
    table_uri: str,
    storage_options: dict[str, str],
    logger: FilteringBoundLogger,
    cdp_sink: "_CDPRowSink",
    person_property_sink: PersonPropertyRowSink | None,
    person_property_staging_cleared: bool,
    *,
    progress: _AttemptProgress,
    snapshot: "_SnapshotRunContext | None" = None,
) -> _FullMaterializationResult:
    """Read and write the key range one bounded window at a time.

    The largest key written is saved after every window, so a failed attempt, or a later job, resumes
    from it. The window end is never saved: a grouped key (a week, a month) can still gain rows below
    it. A window that times out or produces too many keys is retried at half its span."""
    config = plan.config
    assert config is not None  # _plan_windows only plans windows with a config
    key = config.incremental_key
    mode = "full_refresh" if windows.rebuilds else "incremental"
    key_columns = _key_columns(plan)
    written = _WrittenRows()
    span = windows.span
    start = windows.start
    seeding = windows.first_build

    if windows.first_build:
        progress.enter("starting the first build")
        # Cleared before the delete for the reason _materialize_fully gives.
        await database_sync_to_async_pool(clear_incremental_state)(objects.saved_query)
        await database_sync_to_async_pool(start_first_build)(
            objects.saved_query,
            backfill_until=windows.backfill_until,
            backfill_span=windows.backfill_span,
            window_span=windows.window_span,
        )
        s3 = get_s3_client()
        try:
            await asyncio.to_thread(s3.delete, table_uri, recursive=True)
        except FileNotFoundError:
            pass
    stages_rows = cdp_sink.enabled or person_property_sink is not None
    if stages_rows and not windows.rebuilds:
        await database_sync_to_async_pool(start_sink_catch_up)(objects.saved_query, windows.start)
    target_schema = None if seeding else await _target_schema(table_uri, storage_options)
    # A window that only re-reads the rows at the saved key saves the same key again, which is not
    # progress, so a job counts as moving the build only when the saved key changes.
    # The saved key only ever moves forward. An update starts below it for the lookback, and a window
    # that ends there must not save a key below it.
    saved_state = get_incremental_state(objects.saved_query)
    written.watermark = deserialize_watermark(saved_state.watermark, saved_state.watermark_type)

    async def has_rows_between(since: IncrementalKeyValue, until: IncrementalKeyValue) -> bool:
        try:
            return await _has_rows(hogql_query, objects.team, logger, key, since=since, until=until, progress=progress)
        except (ClickHouseQueryTimeoutError, TimeoutError) as error:
            await logger.awarning(
                f"Could not confirm the range from {since} to {until} is empty: {strip_hostname_from_error(str(error))}"
            )
            return True

    async def keys_written_below(below: IncrementalKeyValue) -> UniqueKeyTracker:
        tracker = UniqueKeyTracker(config.unique_key)
        try:
            progress.enter("reading the keys already written")
            # Rows with no key are only ever written by the first window of a build, so they are
            # already in the table unless that window is the one starting now.
            await asyncio.to_thread(
                _seed_unique_keys,
                tracker,
                table_uri,
                storage_options,
                config,
                below,
                include_null_keys=not seeding,
            )
        except BaseException:
            tracker.close()
            raise
        return tracker

    # A first build checks every key it writes, across all windows, as a build in one query does,
    # unless no key can repeat across windows. Then each window checks its own keys.
    build_tracker: UniqueKeyTracker | None = None
    if not _keys_repeat_only_within_a_window(config):
        if windows.resumed_first_build:
            build_tracker = await keys_written_below(start)
        elif windows.first_build:
            build_tracker = UniqueKeyTracker(config.unique_key)

    # A size restored from an earlier attempt was halved there, so the first window keeps it too.
    just_halved = windows.window_span is not None
    try:
        while True:
            until = None if fits_in_one_window(start, windows.end, span) else advance(start, span.size)
            label = f"from {start} to {until if until is not None else 'now'}"
            progress.start_window(label)
            await logger.ainfo(f"Started window {label}")
            before = dataclasses.replace(written)
            started_at = time.monotonic()
            window = IncrementalWindow(incremental_key=key, since=start, until=until, include_null_keys=seeding)
            if build_tracker is not None:
                build_tracker.begin_window()
            deadline = _ReadDeadline()
            reads = hogql_table(
                hogql_query, objects.team, logger, window=window, progress=progress, on_query_start=deadline.start
            )
            try:
                async with contextlib.aclosing(deadline.read(reads)) as batches:
                    await _write_window(
                        objects,
                        config,
                        batches,
                        table_uri,
                        storage_options,
                        logger,
                        written,
                        target_schema=target_schema,
                        key_columns=key_columns,
                        progress=progress,
                        build_tracker=build_tracker,
                        snapshot=snapshot,
                    )
            except (UniqueKeyCapError, TimeoutError, *_WINDOW_TOO_BIG_ERRORS) as error:
                if isinstance(error, UniqueKeyCapError) and build_tracker is not None:
                    # The check spans the whole build, so a smaller window holds no fewer keys.
                    raise
                smaller = span.halved()
                if smaller is None:
                    raise WindowCannotShrinkError(
                        f"The window from {start} did not finish even at its smallest size ({span.size}), so the "
                        f"next run will stop here too. Add a filter on {key} or simplify the query."
                    ) from error
                await logger.awarning(
                    f"Retrying the window {label} with a span of {smaller.size}: {strip_hostname_from_error(str(error))}"
                )
                span = smaller
                just_halved = True
                await database_sync_to_async_pool(save_window_span)(objects.saved_query, span_value(smaller.size))
                # Rows a failed window streamed are read again by its retry, so they must not move the
                # saved watermark past rows the retry has not written yet, nor sit in the key check.
                written = before
                if build_tracker is not None:
                    build_tracker.rollback_window()
                continue

            if build_tracker is not None:
                build_tracker.commit_window()

            if written.watermark is not None:
                progress.enter("saving the watermark")
                await database_sync_to_async_pool(set_incremental_state)(
                    objects.saved_query,
                    watermark=written.watermark,
                    fingerprint=plan.fingerprint,
                    mode=mode,
                    table_uri=table_uri,
                    progress_job_id=str(objects.job.id),
                )
            await logger.ainfo(progress.finish_window())
            if seeding:
                target_schema = await _target_schema(table_uri, storage_options)
                seeding = False
            if until is None:
                break
            window_seconds = time.monotonic() - started_at
            start = until
            if written.row_count == before.row_count:
                start = await skip_empty_ranges(has_rows_between, until, span.size, windows.end)
            # The window after a halve keeps the smaller span, so the next window is not straight
            # back at the size that just timed out.
            if window_seconds < FAST_WINDOW.total_seconds() and not just_halved:
                span = span.grown()
            just_halved = False
    except (DuplicateUniqueKeyError, UniqueKeyCapError):
        # See _materialize_incrementally: a rebuild would fail on the same keys.
        raise
    except (IncrementalWriteError, IncrementalFilterError) as err:
        await _drop_watermark_and_say_why(objects.saved_query, objects.job, _failed_update_reason(err))
        if isinstance(err, SchemaDriftError):
            await logger.awarning(f"Rebuilding after schema drift: {err}")
        raise
    finally:
        if build_tracker is not None:
            build_tracker.close()

    progress.enter("finishing the windows")
    await database_sync_to_async_pool(finish_windows)(objects.saved_query)

    progress.enter("reopening the Delta table")
    delta_table = await _open_delta_table(table_uri, storage_options)
    if windows.rebuilds or len(delta_table.file_uris()) > COMPACT_FILE_THRESHOLD:
        progress.enter("compacting the Delta table")
        await _compact(delta_table)
    progress.enter("vacuuming the Delta table")
    await _vacuum(delta_table, logger)
    files = live_files(delta_table)
    if not files.uris and written.row_count == 0 and written.schema is not None:
        progress.enter("writing an empty parquet file")
        empty_parquet_uri = await _write_empty_parquet_for_zero_rows(table_uri, written.schema, logger)
        files = LiveFiles(uris=[empty_parquet_uri], sizes_by_relative_path={})

    row_count = written.row_count
    if windows.resumed_first_build:
        # The windows this attempt wrote are only the end of the table, and the table is published
        # with the count this returns.
        progress.enter("counting the rows")
        row_count = await asyncio.to_thread(lambda: delta_table.to_pyarrow_dataset().count_rows())
        objects.job.rows_materialized = row_count
        await database_sync_to_async_pool(objects.job.save)()
    # Staged before the state is cleared. A failure while staging leaves the state set, so the next
    # attempt or run stages the same rows again.
    person_property_complete_table_read = False
    if windows.rebuilds:
        person_property_complete_table_read = await _stage_table_for_sinks(
            delta_table,
            cdp_sink,
            person_property_sink,
            person_property_staging_cleared,
            progress=progress,
        )
        await database_sync_to_async_pool(finish_first_build)(objects.saved_query)
    else:
        pending_since = get_incremental_state(objects.saved_query).sink_pending_since
        if pending_since is not None:
            await _stage_table_for_sinks(
                delta_table,
                cdp_sink,
                person_property_sink,
                False,
                since=(key, pending_since),
                progress=progress,
            )
            await database_sync_to_async_pool(finish_sink_catch_up)(objects.saved_query)
    return _FullMaterializationResult(
        row_count=row_count,
        files=files,
        person_property_complete_table_read=person_property_complete_table_read,
    )


async def _stage_table_for_sinks(
    delta_table: deltalake.DeltaTable,
    cdp_sink: "_CDPRowSink",
    person_property_sink: PersonPropertyRowSink | None,
    person_property_staging_cleared: bool,
    *,
    since: tuple[str, IncrementalKeyValue] | None = None,
    progress: _AttemptProgress,
) -> bool:
    """Stage the rows of the finished table for CDP and person properties, and say whether every
    row reached person-property staging. With ``since``, stage only the rows whose key is at or
    after it.

    A windowed build stages from the table and not from each window. Windows overlap when a build
    resumes from its watermark, and a window that is retried reads its rows again, so rows staged per
    window would reach a subscriber more than once. The table holds each row once, which is what a
    run in one query stages. Each attempt clears the staging it starts with, so a retry stages the
    same rows again from the start.
    """
    if not cdp_sink.enabled and person_property_sink is None:
        return False
    progress.enter("staging rows for other products")
    complete = person_property_sink is not None and person_property_staging_cleared and since is None
    row_filter = None if since is None else pc.field(since[0]) >= since[1]
    batches = iter(
        await asyncio.to_thread(
            lambda: delta_table.to_pyarrow_dataset().to_batches(filter=row_filter, batch_size=SINK_STAGING_BATCH_ROWS)
        )
    )
    batch_index = 0
    while (batch := await asyncio.to_thread(next, batches, None)) is not None:
        if batch.num_rows == 0:
            continue
        staged = await _stage_person_property_batch(person_property_sink, batch_index, batch, fatal=False)
        complete = complete and staged
        batch_index += 1
        await cdp_sink.stage(batch)
    return complete


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class ClearCDPStagingInputs:
    team_id: int
    saved_query_id: str
    job_id: str

    @property
    def properties_to_log(self) -> dict[str, typing.Any]:
        return {
            "team_id": self.team_id,
            "saved_query_id": self.saved_query_id,
            "job_id": self.job_id,
        }


@activity.defn
async def clear_cdp_staging_activity(inputs: ClearCDPStagingInputs) -> None:
    """Drop the rows a run staged for CDP but never published.

    The staging prefix is keyed on the job, so the next run's own clear never reaches this one's.
    A run that ends without producing has to clean up after itself or the objects stay forever.
    """
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind()

    producer = CDPProducer.for_view(
        team_id=inputs.team_id,
        saved_query_id=inputs.saved_query_id,
        job_id=inputs.job_id,
        logger=logger,
    )
    await producer.clear()


def _watermark_table_uri(objects: MatviewInputObjects) -> str:
    """The table location that the saved watermark describes."""
    recorded = get_incremental_state(objects.saved_query).table_uri
    if recorded is not None:
        return recorded
    # Progress saved without a location belongs to the path that followed the model's name.
    return _build_model_table_uri(objects.team.pk, objects.saved_query.id.hex, objects.saved_query.normalized_name)


@activity.defn
async def materialize_view_activity(inputs: MaterializeViewInputs) -> MaterializeViewResult:
    """Materialize a view by executing its query and writing to delta lake."""
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind()

    tag_queries(team_id=inputs.team_id, product=Product.WAREHOUSE, feature=Feature.DATA_MODELING)

    objects = await _get_matview_input_objects(inputs)
    bind_data_modeling_log_context(inputs.team_id, objects.saved_query.id)
    tag_queries(materialized_saved_query_id=str(objects.saved_query.id))
    activity_span = trace.get_current_span()
    activity_span.set_attributes({"team_id": inputs.team_id, "saved_query_id": str(objects.saved_query.id)})
    await logger.ainfo(f"Starting materialization for node {objects.node.name}")
    progress = _AttemptProgress(job_id=inputs.job_id, attempt=activity.info().attempt)

    table_uri = _build_model_table_uri(objects.team.pk, objects.saved_query.id.hex, objects.saved_query.storage_name)
    await logger.adebug(f"Delta table URI = {table_uri}")

    storage_options = get_aws_storage_options()
    plan = await database_sync_to_async_pool(resolve_write_plan)(inputs.team_id, objects.saved_query.id)
    if plan.incremental and _watermark_table_uri(objects) != table_uri:
        # The watermark describes rows in another table. An update from it would skip rows here.
        plan = dataclasses.replace(plan, incremental=False, reason="table location changed")
    if plan.incremental and not await asyncio.to_thread(table_exists, table_uri, storage_options):
        # deltalite can only open a table, never create one, so a missing table has to rebuild.
        plan = dataclasses.replace(plan, incremental=False, reason="table missing")
    snapshot = await _start_snapshot_run(objects, logger)
    if snapshot is not None:
        # A snapshot reads the whole query on every run and compares it with the recorded history.
        plan = dataclasses.replace(plan, incremental=False, config=None, fingerprint=None, reason="snapshot run")
    await logger.ainfo(f"Materializing node {objects.node.name}: {plan.reason}")

    # Record this before writing any rows. A failed first seed still belongs in mode history.
    if plan.config is not None:
        await database_sync_to_async_pool(record_incremental_history)(objects.saved_query)

    # Recorded on the job so the runs UI can tell a rebuild's row count (the whole table) apart
    # from an incremental run's (only the rows synced in its window).
    objects.job.run_mode = DataModelingJob.RunMode.INCREMENTAL if plan.incremental else _rebuild_run_mode(snapshot)
    activity_span.set_attribute("incremental", plan.incremental)
    objects.job.full_refresh_reason = None if snapshot is not None else _reason_to_record(objects.job, plan)
    await database_sync_to_async_pool(objects.job.save)()

    person_property_sink = await _build_person_property_sink(
        objects, inputs.job_id, logger, incremental=plan.incremental
    )
    person_property_staging_cleared = False
    if person_property_sink is not None:
        # Cleared once at run start, like the import pipeline's sinks. The sink itself decides what to
        # drop: a rebuild re-reads every row so a dead attempt's files are safe to remove, while an
        # incremental retry resumes past its saved watermark and must keep them. Either way this is
        # what sweeps long-abandoned sibling job prefixes.
        person_property_staging_cleared = await _clear_person_property_staging(person_property_sink, logger)

    cdp_sink = _CDPRowSink(
        CDPProducer.for_view(
            team_id=inputs.team_id,
            saved_query_id=str(objects.saved_query.id),
            job_id=str(objects.job.id),
            logger=logger,
        ),
        logger,
    )
    await cdp_sink.prepare()

    # Staged rows are only safe to leave in place once MaterializeViewResult is actually returned:
    # that is the one signal the workflow's own cleanup keys off. Anything that leaves this block
    # early - a write failure, a cancellation mid-write, or a cancellation during the logging,
    # heartbeat teardown, or quality-audit lookup that follow it - must discard what was staged
    # itself, because the workflow will never see a result to clean up after. CancelledError is a
    # BaseException, not an Exception, so it has to be named explicitly to be caught here at all.
    # cdp_sink.discard() only clears a non-empty prefix, so catching it at both this level and the
    # inner write-loop level below is safe to double up on.
    published = False
    try:
        async with Heartbeater(), _releasing_snapshot_lock(objects, snapshot):
            hogql_query = typing.cast(dict, objects.saved_query.query)["query"]

            try:
                person_property_complete_table_read = False
                windows: _WindowPlan | None = None
                with _rust_panics_as_errors():
                    window_plan = (
                        plan
                        if snapshot is None
                        else await _snapshot_window_plan(objects, snapshot, plan, progress=progress)
                    )
                    windows = await _plan_windows(
                        objects,
                        window_plan,
                        hogql_query,
                        logger,
                        cdp_sink=cdp_sink,
                        person_property_sink=person_property_sink,
                        progress=progress,
                    )
                    if windows is None and plan.incremental:
                        unfinished = get_incremental_state(objects.saved_query).first_build_in_progress
                        if unfinished:
                            plan = dataclasses.replace(
                                plan, incremental=False, reason=FIRST_BUILD_UNFINISHED_REASON, since=None
                            )
                            objects.job.run_mode = DataModelingJob.RunMode.FULL_REFRESH
                            objects.job.full_refresh_reason = FIRST_BUILD_UNFINISHED_REASON
                            await database_sync_to_async_pool(objects.job.save)()
                    if windows is not None and windows.resumed_first_build:
                        objects.job.run_mode = _rebuild_run_mode(snapshot)
                        objects.job.full_refresh_reason = FIRST_BUILD_RESUMED_REASON
                        await database_sync_to_async_pool(objects.job.save)()
                    if windows is not None:
                        try:
                            windowed = await _materialize_in_windows(
                                objects,
                                window_plan,
                                windows,
                                hogql_query,
                                table_uri,
                                storage_options,
                                logger,
                                cdp_sink,
                                person_property_sink,
                                person_property_staging_cleared,
                                progress=progress,
                                snapshot=snapshot,
                            )
                        except Exception as error:
                            if not _no_retry_fixes(error):
                                raise
                            # The next run stops at the same error, so the windows this job wrote do not
                            # make it partly done, and its failure counts toward suspension. The error
                            # still says how far the build got.
                            through = _built_through_by(objects.saved_query, str(objects.job.id))
                            await database_sync_to_async_pool(forget_progress_by)(
                                objects.saved_query, str(objects.job.id)
                            )
                            if through is not None and isinstance(
                                error, DuplicateUniqueKeyError | WindowCannotShrinkError
                            ):
                                raise type(error)(built_through_error(through, str(error))) from error
                            raise
                        row_count = windowed.row_count
                        files = windowed.files
                        person_property_complete_table_read = windowed.person_property_complete_table_read
                    elif plan.incremental:
                        row_count, files = await _materialize_incrementally(
                            objects,
                            plan,
                            hogql_query,
                            table_uri,
                            storage_options,
                            logger,
                            cdp_sink,
                            person_property_sink,
                            progress=progress,
                        )
                    else:
                        full_materialization = await _materialize_fully(
                            objects,
                            plan,
                            hogql_query,
                            table_uri,
                            storage_options,
                            logger,
                            cdp_sink,
                            person_property_sink,
                            person_property_staging_cleared,
                            progress=progress,
                            snapshot=snapshot,
                        )
                        row_count = full_materialization.row_count
                        files = full_materialization.files
                        person_property_complete_table_read = full_materialization.person_property_complete_table_read
                    if snapshot is not None:
                        await _write_snapshot_history(objects, snapshot, table_uri, storage_options, logger, progress)
            except (Exception, asyncio.CancelledError):
                # A retry stages from scratch and a terminal failure produces nothing, so whatever
                # this attempt wrote is only ever waste.
                await cdp_sink.discard()
                raise

            activity_span.set_attribute("rows_materialized", row_count)
            await logger.ainfo(f"Materialized node {objects.node.name} with {row_count} rows")
        progress.enter("checking the data-quality audit mode")
        quality_audit = await database_sync_to_async_pool(data_quality_facade.quality_audit_mode)(
            inputs.team_id, str(objects.saved_query.id)
        )
        progress.enter("checking account-property sync")
        account_property_sync_enabled = await _account_property_sync_enabled(objects, inputs.job_id, logger)
        delta_version: int | None = None
        if account_property_sync_enabled:
            try:
                progress.enter("reading the Delta version")
                with _rust_panics_as_errors():
                    delta_table = await _open_delta_table(table_uri, storage_options)
                    delta_version = delta_table.version()
            except Exception as error:
                await logger.awarning(f"Could not resolve account-property Delta snapshot: {error}")
                capture_exception(error)
                account_property_sync_enabled = False
        result = MaterializeViewResult(
            node_id=objects.node.id,
            node_name=objects.node.name,
            row_count=row_count,
            table_uri=table_uri,
            file_uris=files.uris,
            file_sizes=files.sizes_by_relative_path,
            saved_query_id=str(objects.saved_query.id),
            quality_audit=quality_audit,
            incremental=plan.incremental and not (windows is not None and windows.rebuilds),
            snapshot=snapshot is not None,
            person_property_sync_enabled=person_property_sink is not None,
            person_property_complete_table_read=person_property_complete_table_read,
            account_property_sync_enabled=account_property_sync_enabled,
            delta_version=delta_version,
            should_trigger_cdp_producer=cdp_sink.enabled,
        )
        published = True
        return result
    except (ClickHouseError, aiohttp.ClientOSError, aiohttp.ServerDisconnectedError) as error:
        if not published:
            await cdp_sink.discard()
        await _log_failed_attempt(logger, error, progress)
        if DELTA_KERNEL_ERROR_MARKER in str(error):
            raise ApplicationError(
                str(error), type=type(error).__name__, next_retry_delay=DELTA_KERNEL_ERROR_RETRY_DELAY
            ) from error
        base_delay = _adaptive_retry_base_delay(error)
        if base_delay is not None:
            recent_errors = _recent_capacity_errors.record(time.monotonic())
            raise ApplicationError(
                str(error),
                type=type(error).__name__,
                next_retry_delay=_adaptive_retry_delay(base_delay, activity.info().attempt, recent_errors),
            ) from error
        raise
    except (Exception, asyncio.CancelledError) as error:
        if not published:
            await cdp_sink.discard()
        await _log_failed_attempt(logger, error, progress)
        raise


# Often enough that a run renews many times within SNAPSHOT_LOCK_TTL, rarely enough to cost nothing.
SNAPSHOT_LOCK_RENEW_EVERY = 60.0


class _SnapshotLock:
    """Keeps the run's hold on its model while it reads and writes, and stops the run once another
    job holds it."""

    def __init__(self, saved_query_id: uuid.UUID, job_id: str) -> None:
        self._saved_query_id = saved_query_id
        self._job_id = job_id
        self._renewed_at = time.monotonic()

    async def renew(self) -> None:
        await database_sync_to_async_pool(renew_snapshot_lock)(self._saved_query_id, self._job_id)
        self._renewed_at = time.monotonic()

    async def renew_if_due(self) -> None:
        if time.monotonic() - self._renewed_at >= SNAPSHOT_LOCK_RENEW_EVERY:
            await self.renew()


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class _SnapshotRunContext:
    config: SnapshotConfig
    run: SnapshotRun
    lock: _SnapshotLock


async def _start_snapshot_run(objects: MatviewInputObjects, logger: FilteringBoundLogger) -> _SnapshotRunContext | None:
    """Checked again here, not only when the settings are saved, so turning the flag off stops runs."""
    raw = objects.saved_query.snapshot_config
    if not raw:
        return None
    config = parse_snapshot_config(raw)
    if config is None:
        raise SnapshotContractError(
            "The model's snapshot settings are invalid. Save them again with a strategy and a unique key."
        )
    if not await database_sync_to_async_pool(snapshot_materialization_enabled)(objects.team.pk):
        raise SnapshotDisabledError("Snapshot models are not turned on for this project. The run stopped.")
    run = await database_sync_to_async_pool(begin_snapshot_run)(objects.saved_query.id, str(objects.job.id))
    await logger.ainfo(f"Snapshot run {run.sequence} started at {run.started_at.isoformat()}")
    return _SnapshotRunContext(config=config, run=run, lock=_SnapshotLock(objects.saved_query.id, run.job_id))


@contextlib.asynccontextmanager
async def _releasing_snapshot_lock(
    objects: MatviewInputObjects, snapshot: _SnapshotRunContext | None
) -> typing.AsyncIterator[None]:
    try:
        yield
    finally:
        if snapshot is not None:
            await database_sync_to_async_pool(finish_snapshot_run)(objects.saved_query.id, snapshot.run.job_id)


async def _snapshot_window_plan(
    objects: MatviewInputObjects, snapshot: _SnapshotRunContext, plan: WritePlan, *, progress: _AttemptProgress
) -> WritePlan:
    """The plan a snapshot's read is split into windows by: windows over the first unique-key column.

    Every run reads the whole query, so a run starts a new read from the first key. Only a retried
    attempt of the same run resumes, from the largest key its earlier attempts wrote. A read a
    different run left unfinished is never resumed, since it holds that run's rows."""
    config = IncrementalConfig(incremental_key=snapshot.config.unique_key[0], unique_key=snapshot.config.unique_key)
    progress.enter("reading the snapshot's read progress")
    state = await database_sync_to_async_pool(get_incremental_state)(objects.saved_query)
    since = deserialize_watermark(state.watermark, state.watermark_type)
    if state.first_build_in_progress and state.progress_job_id == snapshot.run.job_id and since is not None:
        return dataclasses.replace(plan, incremental=True, since=since, config=config)
    return dataclasses.replace(plan, incremental=False, since=None, config=config)


async def _write_snapshot_history(
    objects: MatviewInputObjects,
    snapshot: _SnapshotRunContext,
    table_uri: str,
    storage_options: dict[str, str],
    logger: FilteringBoundLogger,
    progress: _AttemptProgress,
) -> None:
    # Counted from the table, not from this attempt's reads: an attempt that resumed a windowed read
    # may read nothing itself while the table holds the rows of the earlier attempts.
    progress.enter("counting the rows read")
    rows = await asyncio.to_thread(
        lambda: deltalake.DeltaTable(table_uri, storage_options=storage_options).to_pyarrow_dataset().count_rows()
    )
    if rows == 0:
        raise SnapshotEmptyResultError(
            "The query returned no rows. A snapshot run would mark every recorded row as removed, so it stopped "
            "without changing the history."
        )
    history_table_uri = snapshot.run.history_table_uri
    if history_table_uri is None:
        # Only a model with no recorded history table starts one. A recorded table that can't be read
        # fails the run in write_history instead. The path carries the run that started it, so a history
        # started after a confirmed reset never lands in the table the reset left behind.
        history_table_uri = _build_model_table_uri(
            objects.team.pk,
            objects.saved_query.id.hex,
            f"{objects.saved_query.storage_name}_history_{snapshot.run.sequence}",
        )
        progress.enter("creating the history table")
        schema = await asyncio.to_thread(current_schema, table_uri, storage_options)
        await asyncio.to_thread(create_history, history_table_uri, schema, storage_options)
        recorded = await database_sync_to_async_pool(record_history_table)(
            objects.saved_query.id, snapshot.run.job_id, history_table_uri
        )
        if not recorded:
            raise SnapshotRunConflictError("Another run of this model took over its history. This run stopped.")
    progress.enter("writing the history")
    loop = asyncio.get_running_loop()

    def keep_lock() -> None:
        # write_history runs in a worker thread, and the renewal belongs on the event loop's DB pool.
        asyncio.run_coroutine_threadsafe(snapshot.lock.renew(), loop).result()

    with _rust_panics_as_errors():
        stats = await asyncio.to_thread(
            write_history,
            table_uri,
            history_table_uri,
            snapshot.config.unique_key,
            snapshot.run,
            storage_options,
            commit_metadata={"posthog_job_id": snapshot.run.job_id},
            keep_lock=keep_lock,
        )
    await logger.ainfo(
        f"Snapshot run {snapshot.run.sequence}: {stats.added} added, {stats.changed} changed, "
        f"{stats.removed} removed, {stats.unchanged} unchanged, in {stats.buckets} key bucket(s)"
    )


async def _log_failed_attempt(logger: FilteringBoundLogger, error: BaseException, progress: _AttemptProgress) -> None:
    """The run's log otherwise records only the final failure, so a retried attempt leaves no trace there."""
    attempt = activity.info().attempt
    where = progress.where_it_stopped()
    if isinstance(error, asyncio.CancelledError):
        await logger.awarning(f"Attempt {attempt} stopped {where}: cancelled by a timeout or by the workflow")
        return
    reason = strip_hostname_from_error(str(error)) or type(error).__name__
    await logger.aerror(f"Attempt {attempt} failed {where}: {reason}")
