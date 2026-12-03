import sys
import math
import uuid
import socket
import typing
import asyncio
import weakref
import datetime as dt
import functools
import contextvars
import collections.abc
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

from django.conf import settings

import aioboto3
from aiobotocore.config import AioConfig
from aiobotocore.httpsession import AIOHTTPSession as BaseAIOHTTPSession
from aiobotocore.session import get_session as get_botocore_session
from botocore.exceptions import NoCredentialsError
from opentelemetry import trace
from temporalio import activity

from posthog.clickhouse import query_tagging
from posthog.clickhouse.query_tagging import Product
from posthog.clickhouse.workload import Workload
from posthog.credentials import AWSKeyPair
from posthog.dataclasses import frozen

from products.batch_exports.backend.events_table import (
    batch_exports_read_new_events_table,
    exports_feature_flag_called_events,
)
from products.batch_exports.backend.temporal.utils import make_retryable_with_exponential_backoff

if typing.TYPE_CHECKING:
    from types_aiobotocore_s3.client import S3Client
    from types_aiobotocore_s3.type_defs import ObjectIdentifierTypeDef

from structlog.contextvars import bind_contextvars

from posthog.sync import database_sync_to_async
from posthog.temporal.common.clickhouse import (
    ClickHouseCheckQueryStatusError,
    ClickHouseClient,
    ClickHouseClientTimeoutError,
    ClickHouseError,
    ClickHouseMemoryLimitExceededError,
    ClickHouseQueryNotFound,
    ClickHouseQueryStatus,
    ClickHouseQueryTimeoutError,
    ClickHouseTooManyBytesError,
    ClickHouseUnknownTableError,
)
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.temporal.common.logger import get_write_only_logger

from products.batch_exports.backend.custom_events_schema import recompile_stored_schema
from products.batch_exports.backend.hogql_source import UnsupportedHogQLQueryError
from products.batch_exports.backend.models.batch_export import BatchExport
from products.batch_exports.backend.service import (
    BackfillDetails,
    BatchExportEventsCustomModel,
    BatchExportField,
    BatchExportModelInput,
    BatchExportSchema,
    afetch_last_run_records_completed,
    migrate_batch_export_model,
)
from products.batch_exports.backend.temporal.batch_exports import default_fields, with_inserted_at_field
from products.batch_exports.backend.temporal.clickhouse import get_batch_exports_client
from products.batch_exports.backend.temporal.errors import MissingRequiredInputsError
from products.batch_exports.backend.temporal.filters import InvalidFilterError, compose_filters_clause
from products.batch_exports.backend.temporal.metrics import log_query_duration
from products.batch_exports.backend.temporal.pipeline.query_ranges import (
    is_5_min_batch_export,
    use_distributed_events_recent_table,
    wait_for_delta_past_data_interval_end,
)
from products.batch_exports.backend.temporal.pipeline.types import BatchExportError
from products.batch_exports.backend.temporal.record_batch_model import (
    HogQLQueryRecordBatchModel,
    RecordBatchModel,
    resolve_batch_exports_model,
)
from products.batch_exports.backend.temporal.sql.common import get_s3_function_call
from products.batch_exports.backend.temporal.sql.events import (
    EXPORT_TO_S3_FROM_DISTRIBUTED_EVENTS_RECENT,
    EXPORT_TO_S3_FROM_EVENTS,
    EXPORT_TO_S3_FROM_EVENTS_BACKFILL,
    EXPORT_TO_S3_FROM_EVENTS_RECENT,
    EXPORT_TO_S3_FROM_EVENTS_WORKFLOWS,
    build_select_list,
    native_events_export_query,
    native_recent_events_export_query,
)
from products.batch_exports.backend.temporal.sql.persons import (
    EXPORT_TO_S3_FROM_PERSONS,
    EXPORT_TO_S3_FROM_PERSONS_BACKFILL,
)
from products.batch_exports.backend.temporal.utils import set_status_to_running_task

LOGGER = get_write_only_logger()
TRACER = trace.get_tracer(__name__)


class DataIntervalInFutureError(Exception):
    def __init__(self, bound: typing.Literal["data_interval_start", "data_interval_end"], value: dt.datetime) -> None:
        super().__init__(f"The provided '{bound}' ({value.isoformat()}) is in the future. Choose a date in the past.")


class HogQLQueryResourceLimitExceededError(Exception):
    """A user's HogQL batch export query exceeded a per-query ClickHouse resource limit.

    Raised in place of the ClickHouse error so the staging activity treats it as non-retryable
    (see `NON_RETRYABLE_ERRORS`): re-running the query unchanged would fail again.

    Only raised for the `hogql` model. The fixed models keep their ClickHouse errors and stay
    retryable, since their queries are ours and any failures are our responsibility to address.
    """


class HogQLTableNotSupportedError(Exception):
    """A user tried to select a table with HogQL that batch exports does not support."""


class CustomSchemaWithoutQueryError(Exception):
    """A custom schema stored without its HogQL query, so a run on the native events table cannot recompile it.

    Older saves by a user with restricted properties stored the schema without its query. Its stored fields read the
    legacy String `properties`, so they cannot run on the native table either. Saving the export again stores the
    query and the restrictions it needs.
    """

    def __init__(self) -> None:
        super().__init__(
            "This export can't read the new events table because its fields were saved without their query. "
            "Save the export again to fix this, or contact support."
        )


# Staging failures the user has to resolve; retrying them ourselves would achieve nothing.
# The activity returns these as an `InternalStageResult.error` instead of raising, which fails the
# run without failing the activity. This mirrors how the destination activities treat their own
# non-retryable errors (see `handle_non_retryable_errors`), and prevents us being alerted on user errors.
NON_RETRYABLE_ERRORS: tuple[type[Exception], ...] = (
    DataIntervalInFutureError,
    HogQLQueryResourceLimitExceededError,
    CustomSchemaWithoutQueryError,
    HogQLTableNotSupportedError,
    InvalidFilterError,
    UnsupportedHogQLQueryError,
)


def _raise_on_hogql_resource_limit_error(exc: ClickHouseError, model_name: str) -> None:
    """Re-raise a per-query resource limit breach as an error the workflow will not retry.

    Returns for anything else, leaving the caller to re-raise the original and stay retryable.

    The message we raise replaces the ClickHouse error rather than adding to it: the real one may
    contain internal details that we should not expose to the user, plus we want to ensure we return
    a user-friendly error.

    Raises:
        HogQLQueryResourceLimitExceededError: If a `hogql` export's query exceeded a per-query limit.
    """
    if model_name != BatchExport.Model.HOGQL:
        return

    if isinstance(exc, ClickHouseQueryTimeoutError):
        limit_message = (
            "The batch export query took too long to run. Simplifying it, or exporting a shorter date range may help."
        )
    elif isinstance(exc, ClickHouseTooManyBytesError):
        limit_message = (
            "The batch export query read too much data. Selecting fewer columns, or exporting a shorter date "
            "range may help."
        )
    # The memory class also covers the shared ClickHouse user's budget and the whole server's, neither of which
    # is this query's fault. Therefore, we only consider query memory limit errors as non-retryable.
    # Since we're matching based on strings, this is rather fragile. We have an automated test in
    # products/batch_exports/backend/tests/temporal/pipeline/test_internal_stage.py which runs
    # against a real ClickHouse server in order to help catch any regressions.
    elif isinstance(exc, ClickHouseMemoryLimitExceededError) and "query memory limit exceeded" in str(exc).lower():
        limit_message = (
            "The batch export query needed too much memory to run. Aggregating over fewer rows, or exporting a "
            "shorter date range may help."
        )
    else:
        return

    LOGGER.warning("HogQL query exceeded a per-query resource limit", error=str(exc))
    raise HogQLQueryResourceLimitExceededError(limit_message) from exc


def _is_local_dev_or_test() -> bool:
    return settings.DEBUG or settings.TEST


def _uses_object_storage_endpoint() -> bool:
    return _is_local_dev_or_test() or not settings.CLOUD_DEPLOYMENT


def _get_s3_endpoint_url() -> str:
    """Get the S3 endpoint URL for the Temporal worker.

    When running the stack locally, the local object storage runs in Docker but the Temporal workers run outside, so we need to pass in
    localhost URL rather than the hostname of the container.
    """
    if _is_local_dev_or_test():
        return "http://localhost:19000"
    return settings.BATCH_EXPORT_OBJECT_STORAGE_ENDPOINT


def _get_s3_credentials() -> AWSKeyPair | None:
    """Get the S3 credentials for the internal staging bucket, or None to authenticate keylessly.

    Keyless S3 auth (IAM role) returns None. A partially configured environment counts as keyless
    rather than yielding half a key pair.
    """
    if not _uses_object_storage_endpoint():
        return None
    access_key_id = settings.OBJECT_STORAGE_ACCESS_KEY_ID
    secret_access_key = settings.OBJECT_STORAGE_SECRET_ACCESS_KEY
    if access_key_id is None or secret_access_key is None:
        if (access_key_id is None) != (secret_access_key is None):
            LOGGER.warning(
                "Only one of OBJECT_STORAGE_ACCESS_KEY_ID and OBJECT_STORAGE_SECRET_ACCESS_KEY is set, "
                "falling back to keyless S3 auth"
            )
        return None
    return AWSKeyPair.unsafe_from_strings(access_key_id, secret_access_key)


def socket_factory(addr_info):
    """Socket factory for ``aiohttp.TCPConnector``."""
    family, type_, proto, _, _ = addr_info
    sock = socket.socket(family=family, type=type_, proto=proto)
    # Enable keepalive in the socket
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, True)

    if sys.platform == "linux":
        # Start sending keepalive probes after 30s
        # Ensure that any idle timeouts allow at least 30s
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
        # Send keepalive probes every 10s
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
        # Give up after 5 failed probes
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 5)

    return sock


class AIOHTTPSession(BaseAIOHTTPSession):
    """Session class used to include ``socket_factory``.

    This is required because aiobotocore will not allow passing ``socket_factory`` as
    a ``connector_args``.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # This exists, but mypy is unable to check it.
        self._connector_args["socket_factory"] = socket_factory  # type: ignore[attr-defined]


@frozen
class _InternalStageS3Config:
    endpoint_url: str
    region: str | None
    credentials: AWSKeyPair | None

    @classmethod
    def from_settings(cls) -> "_InternalStageS3Config":
        return cls(
            endpoint_url=_get_s3_endpoint_url(),
            region=settings.BATCH_EXPORT_OBJECT_STORAGE_REGION,
            credentials=_get_s3_credentials(),
        )


@asynccontextmanager
async def _create_s3_client(config: _InternalStageS3Config) -> collections.abc.AsyncIterator["S3Client"]:
    botocore_session = get_botocore_session()
    session = aioboto3.Session(botocore_session=botocore_session)
    async with session.client(
        "s3",
        aws_access_key_id=config.credentials.access_key_id if config.credentials else None,
        aws_secret_access_key=config.credentials.secret_access_key if config.credentials else None,
        endpoint_url=config.endpoint_url,
        region_name=config.region,
        # aiobotocore defaults keepalive_timeout to 12 seconds, which can be low for
        # slower batch exports.
        config=AioConfig(
            connect_timeout=60,
            read_timeout=300,
            # All activities on the worker share this client. A limit of 0 removes the pool limit,
            # so one activity that holds connections open cannot block the requests of other activities.
            # The producer limits the concurrent reads of each activity.
            max_pool_connections=0,
            connector_args={"keepalive_timeout": 30},
            http_session_cls=AIOHTTPSession,
            # connect directly to our internal stage without any egress proxy
            proxies={},
        ),
    ) as s3_client:
        # Without keys, the client resolves credentials once from the provider chain. A provider such
        # as the instance metadata service returns no credentials when it is briefly unavailable, and
        # the client then fails every request. Raise here so the shared client is not kept without
        # credentials. The check runs after the client exists because the session builds STS-based
        # providers with the region of its last client.
        if config.credentials is None and await botocore_session.get_credentials() is None:
            raise NoCredentialsError()
        yield s3_client


class _InternalStageS3Clients:
    def __init__(self) -> None:
        self._clients: dict[_InternalStageS3Config, asyncio.Future[S3Client]] = {}
        self._holders: set[asyncio.Task[None]] = set()

    async def get(self, config: _InternalStageS3Config) -> "S3Client":
        client = self._clients.get(config)
        if client is None:
            client = asyncio.get_running_loop().create_future()
            self._clients[config] = client
            # An empty context stops the holder from keeping the first activity's context (logger
            # bindings, the Temporal activity context) alive for the life of the worker.
            holder = asyncio.create_task(self._hold(config, client), context=contextvars.Context())
            self._holders.add(holder)
            holder.add_done_callback(functools.partial(self._release, config, client), context=contextvars.Context())
        # Without the shield, a cancelled caller cancels the shared future for every other caller.
        return await asyncio.shield(client)

    async def _hold(self, config: _InternalStageS3Config, client: "asyncio.Future[S3Client]") -> None:
        async with _create_s3_client(config) as s3_client:
            client.set_result(s3_client)
            try:
                # The event loop cancels this task when it shuts down. The cancellation exits the
                # context manager, which closes the client and its connections.
                await asyncio.get_running_loop().create_future()
            finally:
                # Forget the client before it starts to close, so no caller borrows a closing client.
                self._forget(config, client)

    def _release(
        self, config: _InternalStageS3Config, client: "asyncio.Future[S3Client]", holder: asyncio.Task[None]
    ) -> None:
        self._holders.discard(holder)
        self._forget(config, client)
        if holder.cancelled():
            client.cancel()
            return
        error = holder.exception()
        if error is None:
            return
        if client.done():
            LOGGER.error("Failed to close the internal stage S3 client", exc_info=error)
        else:
            client.set_exception(error)

    def _forget(self, config: _InternalStageS3Config, client: "asyncio.Future[S3Client]") -> None:
        if self._clients.get(config) is client:
            del self._clients[config]


# The client's HTTP session keeps a strong reference to its loop, so a loop that closes without
# cancelling the holder stays reachable through its own value. _evict_closed_event_loops removes it.
_CLIENTS_BY_LOOP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _InternalStageS3Clients] = (
    weakref.WeakKeyDictionary()
)


def _evict_closed_event_loops() -> None:
    for closed_loop in [loop for loop in _CLIENTS_BY_LOOP if loop.is_closed()]:
        del _CLIENTS_BY_LOOP[closed_loop]


@asynccontextmanager
async def get_s3_client() -> collections.abc.AsyncIterator["S3Client"]:
    """Borrow the internal stage S3 client of the running event loop.

    The client stays open after the context exits, so callers must close each response body they open.
    """
    loop = asyncio.get_running_loop()
    _evict_closed_event_loops()
    clients = _CLIENTS_BY_LOOP.get(loop)
    if clients is None:
        clients = _CLIENTS_BY_LOOP[loop] = _InternalStageS3Clients()
    yield await clients.get(_InternalStageS3Config.from_settings())


async def _delete_all_from_bucket_with_prefix(bucket_name: str, key_prefix: str):
    """Delete all objects in bucket_name under key_prefix."""
    async with get_s3_client() as s3_client:
        response = await s3_client.list_objects_v2(Bucket=bucket_name, Prefix=key_prefix)
        if "Contents" in response:
            objects_to_delete: list[ObjectIdentifierTypeDef] = [
                {"Key": obj["Key"]} for obj in response["Contents"] if "Key" in obj
            ]
            if objects_to_delete:
                await s3_client.delete_objects(Bucket=bucket_name, Delete={"Objects": objects_to_delete})


@dataclass
class S3StagingFolder:
    folder: str
    url: str


@frozen
class InternalStageResult:
    """Result of staging a batch export run's data in the internal S3 area."""

    stage_folder: str
    # Total rows written to the stage (from ClickHouse's query summary), or None if unknown.
    records_total: int | None = None
    # Set when staging failed with one of `NON_RETRYABLE_ERRORS`, in which case nothing was staged.
    error: BatchExportError | None = None


@frozen
class BatchExportInsertIntoInternalStageInputs:
    """Base dataclass for batch export insert inputs containing common fields."""

    team_id: int
    batch_export_id: str
    data_interval_start: str | None
    data_interval_end: str | None
    exclude_events: list[str] | None = None
    include_events: list[str] | None = None
    run_id: str | None = None
    backfill_details: BackfillDetails | None = None
    batch_export_model: BatchExportModelInput | None = None
    is_workflows: bool = False
    on_demand: bool = False
    destination_default_fields: list[BatchExportField] | None = None
    use_new_events_schema: bool = False

    @property
    def properties_to_log(self) -> dict[str, typing.Any]:
        """Return a dictionary of properties that we want to log if an error is raised."""
        return {
            "team_id": self.team_id,
            "batch_export_id": self.batch_export_id,
            "data_interval_start": self.data_interval_start,
            "data_interval_end": self.data_interval_end,
            "exclude_events": self.exclude_events,
            "include_events": self.include_events,
            "run_id": self.run_id,
            "backfill_details": self.backfill_details,
            "batch_export_model": self.batch_export_model,
            "destination_default_fields": self.destination_default_fields,
        }


@activity.defn
async def insert_into_internal_stage_activity(
    inputs: BatchExportInsertIntoInternalStageInputs,
) -> InternalStageResult:
    """Write record batches to our own internal S3 staging area."""
    bind_contextvars(
        team_id=inputs.team_id,
        batch_export_id=inputs.batch_export_id,
        data_interval_start=inputs.data_interval_start,
        data_interval_end=inputs.data_interval_end,
    )
    logger = LOGGER.bind()

    logger.info("Staging data for batch export")

    async with (
        Heartbeater(),
        set_status_to_running_task(run_id=inputs.run_id),
    ):
        data_interval_start = (
            dt.datetime.fromisoformat(inputs.data_interval_start) if inputs.data_interval_start is not None else None
        )
        data_interval_end = (
            dt.datetime.fromisoformat(inputs.data_interval_end) if inputs.data_interval_end is not None else None
        )
        full_range = (data_interval_start, data_interval_end)

        if data_interval_end is None and not inputs.on_demand:
            raise MissingRequiredInputsError("Scheduled batch exports require data_interval_end")

        staging_run_id = None
        if inputs.on_demand and (data_interval_start is None or data_interval_end is None):
            if inputs.run_id is None:
                raise MissingRequiredInputsError("On-demand batch exports with missing interval bounds require run_id")
            staging_run_id = inputs.run_id

        attempt_number = activity.info().attempt
        s3_staging_folder = get_s3_staging_folder(
            batch_export_id=inputs.batch_export_id,
            data_interval_start=inputs.data_interval_start,
            data_interval_end=inputs.data_interval_end,
            attempt_number=attempt_number,
            run_id=staging_run_id,
        )

        num_partitions = await compute_num_partitions(
            batch_export_id=inputs.batch_export_id,
            data_interval_start=data_interval_start,
            data_interval_end=data_interval_end,
            on_demand=inputs.on_demand,
        )
        logger.info("Computed staging partitions", num_partitions=num_partitions)

        try:
            model = migrate_batch_export_model(inputs.batch_export_model)
            (
                _,
                record_batch_model,
                model_name,
                fields,
                filters,
                extra_query_parameters,
            ) = await database_sync_to_async(resolve_batch_exports_model)(
                inputs.team_id,
                model,
                inputs.batch_export_id,
                is_backfill=inputs.backfill_details is not None,
            )
            records_total = await _stage_query_results(
                inputs,
                record_batch_model=record_batch_model,
                model_name=model_name,
                fields=fields,
                custom_schema=model.schema if isinstance(model, BatchExportEventsCustomModel) else None,
                filters=filters,
                extra_query_parameters=extra_query_parameters,
                full_range=full_range,
                s3_staging_folder=s3_staging_folder,
                num_partitions=num_partitions,
                run_id=staging_run_id,
            )
        except NON_RETRYABLE_ERRORS as e:
            logger.warning("Staging data failed with a non-retryable error", error=str(e))
            return InternalStageResult(
                stage_folder=s3_staging_folder.folder,
                error=BatchExportError(type=type(e).__name__, message=str(e)),
            )

    logger.info("Staging data completed successfully", records_total=records_total)
    return InternalStageResult(stage_folder=s3_staging_folder.folder, records_total=records_total)


async def _stage_query_results(
    inputs: BatchExportInsertIntoInternalStageInputs,
    *,
    record_batch_model: RecordBatchModel | None,
    model_name: str,
    fields: list[BatchExportField] | None,
    filters: list[dict[str, str | bool | float | list[str | bool | float] | None]] | None,
    extra_query_parameters: dict[str, typing.Any] | None,
    full_range: tuple[dt.datetime | None, dt.datetime | None],
    custom_schema: BatchExportSchema | None = None,
    s3_staging_folder: S3StagingFolder,
    num_partitions: int,
    run_id: str | None = None,
) -> int | None:
    """Build this run's query and write its results into the internal S3 staging area.

    Returns the number of rows staged, or None if the count couldn't be determined.
    """
    if record_batch_model is not None:
        query_or_model: str | RecordBatchModel = record_batch_model
        query_parameters: dict[str, typing.Any] = {}
        reads_recent_events = False
        reads_new_events_table = False
    else:
        if full_range[1] is None or inputs.data_interval_end is None:
            raise MissingRequiredInputsError("Fixed batch export models require data_interval_end")
        stage_query = await _get_query(
            model_name=model_name,
            backfill_details=inputs.backfill_details,
            team_id=inputs.team_id,
            batch_export_id=inputs.batch_export_id,
            s3_staging_folder_url=s3_staging_folder.url,
            full_range=(full_range[0], full_range[1]),
            data_interval_start=inputs.data_interval_start,
            data_interval_end=inputs.data_interval_end,
            fields=fields,
            custom_schema=custom_schema,
            filters=filters,
            destination_default_fields=inputs.destination_default_fields,
            exclude_events=inputs.exclude_events,
            include_events=inputs.include_events,
            extra_query_parameters=extra_query_parameters,
            num_partitions=num_partitions,
            is_workflows=inputs.is_workflows,
            new_events_schema_opt_in=inputs.use_new_events_schema,
        )
        query_or_model = stage_query.query
        query_parameters = stage_query.parameters
        reads_recent_events = stage_query.reads_recent_events
        reads_new_events_table = stage_query.reads_new_events_table

    try:
        return await _write_batch_export_record_batches_to_internal_stage(
            query_or_model=query_or_model,
            full_range=full_range,
            query_parameters=query_parameters,
            team_id=inputs.team_id,
            batch_export_id=inputs.batch_export_id,
            data_interval_start=inputs.data_interval_start,
            data_interval_end=inputs.data_interval_end,
            s3_staging_folder_url=s3_staging_folder.url,
            num_partitions=num_partitions,
            run_id=run_id,
            reads_recent_events=reads_recent_events,
            reads_new_events_table=reads_new_events_table,
        )
    except ClickHouseUnknownTableError as e:
        if isinstance(record_batch_model, HogQLQueryRecordBatchModel):
            # With HogQL, users may need to solve this, so we raise a more friendly
            # but unretryable version.
            table_names = ", ".join(record_batch_model.hogql_table_names)
            raise HogQLTableNotSupportedError(
                "Batch exports could not find a required table. "
                f"Tables referenced in your query: {table_names}. "
                "Contact support for help."
            ) from e
        # If not HogQL, this should never happen.
        # Raise retryable so we can figure out what's going on.
        raise
    except ClickHouseError as e:
        _raise_on_hogql_resource_limit_error(e, model_name)
        raise


async def compute_num_partitions(
    batch_export_id: str,
    data_interval_start: dt.datetime | None,
    data_interval_end: dt.datetime | None,
    on_demand: bool = False,
) -> int:
    """Choose how many staging files (partitions) to write for this run.

    We estimate the export size from the most recent completed run at or before the interval being
    processed, then pick a partition count targeting a roughly-constant number of rows per staging
    Arrow file, clamped to [MIN, MAX].

    Sizing relative to the current interval keeps backfills of old intervals from being sized off
    today's (potentially much larger) live runs. We size off the most recent run only if its interval
    length matches this one's, so a change in export frequency doesn't size off a differently-sized
    interval (we fall back and let the next run, which has a same-frequency predecessor, re-adjust).

    We fall back to the static default when there is no usable estimate (first run, frequency
    change, or a run with no recorded count), if the fetch fails, or if dynamic partitioning is
    disabled entirely via BATCH_EXPORT_DYNAMIC_PARTITIONING_ENABLED.

    An on-demand export skips the estimate without querying. Each request creates its own
    `BatchExportOnDemand` and runs once, so there is never an earlier run to size from.
    """
    logger = LOGGER.bind()
    static_default = settings.BATCH_EXPORT_CLICKHOUSE_S3_PARTITIONS

    if not settings.BATCH_EXPORT_DYNAMIC_PARTITIONING_ENABLED or on_demand:
        return static_default

    # Without the current interval's bounds we can't match the previous run's frequency, so don't risk
    # sizing off a differently-sized interval (e.g. an unbounded backfill) -> fall back to the default.
    if data_interval_start is None or data_interval_end is None:
        return static_default
    interval_duration = data_interval_end - data_interval_start

    estimate_rows: int | None = None
    try:
        estimate_rows = await afetch_last_run_records_completed(
            uuid.UUID(batch_export_id),
            before_or_at_interval_end=data_interval_end,
            # ignore stale runs from a long-paused export
            not_older_than=data_interval_end - dt.timedelta(days=365),
            matching_interval_duration=interval_duration,
        )
    except Exception:
        logger.warning("Failed to fetch last run records completed; falling back to static default", exc_info=True)
    if not estimate_rows or estimate_rows <= 0:
        return static_default

    min_partitions = settings.BATCH_EXPORT_CLICKHOUSE_S3_MIN_PARTITIONS
    # guard against misconfiguration where max is set below min
    max_partitions = max(settings.BATCH_EXPORT_CLICKHOUSE_S3_MAX_PARTITIONS, min_partitions)
    # guard against misconfiguration where the target is set to 0
    target_rows = max(settings.BATCH_EXPORT_CLICKHOUSE_S3_TARGET_ROWS_PER_PARTITION, 1)
    n = math.ceil(estimate_rows / target_rows)
    return max(min_partitions, min(n, max_partitions))


@frozen
class _EventsQuery:
    query: str
    parameters: dict[str, typing.Any]
    reads_recent_events: bool


async def _get_new_events_query(
    *,
    team_id: int,
    full_range: tuple[dt.datetime | None, dt.datetime],
    backfill_details: BackfillDetails | None,
    is_workflows: bool,
    fields: list[BatchExportField],
    custom_schema: BatchExportSchema | None,
    filters: list[dict[str, str | bool | float | list[str | bool | float] | None]] | None,
    extra_query_parameters: dict[str, typing.Any],
    s3_function: str,
) -> _EventsQuery:
    """The export query on the new events tables, which `events_json_recent` serves for the ranges it holds."""
    # The stored fields of a custom schema read the legacy tables, so a run on the native table recompiles them.
    # TODO: Temporary. Choose the table once up front and compile for it in `resolve_batch_exports_model` instead
    # (see `prepare_serialized_export_query`).
    if custom_schema is not None:
        hogql_query = custom_schema.get("hogql_query")
        if not hogql_query:
            raise CustomSchemaWithoutQueryError()
        fields, extra_query_parameters = await database_sync_to_async(recompile_stored_schema)(
            team_id, custom_schema, hogql_query
        )

    fields = with_inserted_at_field(fields)

    filters_str = ""
    if filters:
        filters_str, extra_query_parameters = await database_sync_to_async(compose_filters_clause)(
            filters, team_id=team_id, values=extra_query_parameters, use_new_events_schema=True
        )

    reads_recent_events = not is_workflows and use_distributed_events_recent_table(
        is_backfill=backfill_details is not None, backfill_details=backfill_details, data_interval_start=full_range[0]
    )
    if reads_recent_events:
        LOGGER.info("Using events_json_recent table for batch export")
        query = native_recent_events_export_query(
            fields,
            filters_str,
            includes_feature_flag_called=exports_feature_flag_called_events(team_id),
            reads_typed_columns=bool(filters_str) or custom_schema is not None,
            s3_function=s3_function,
        )
    else:
        LOGGER.info("Using events_json table for batch export")
        query = native_events_export_query(fields, filters_str, s3_function=s3_function)

    return _EventsQuery(query=query, parameters=extra_query_parameters, reads_recent_events=reads_recent_events)


async def _get_legacy_events_query(
    *,
    team_id: int,
    full_range: tuple[dt.datetime | None, dt.datetime],
    backfill_details: BackfillDetails | None,
    is_workflows: bool,
    fields: list[BatchExportField],
    filters: list[dict[str, str | bool | float | list[str | bool | float] | None]] | None,
    extra_query_parameters: dict[str, typing.Any],
    s3_function: str,
) -> _EventsQuery:
    """The export query on the legacy events tables."""
    parameters = dict(extra_query_parameters)
    is_backfill = backfill_details is not None
    # for 5 min batch exports we query the events_recent table, which is known to have zero replication lag, but
    # may not be able to handle the load from all batch exports
    if is_5_min_batch_export(full_range=full_range) and not is_backfill and not is_workflows:
        LOGGER.info("Using events_recent table for 5 min batch export")
        query_template = EXPORT_TO_S3_FROM_EVENTS_RECENT
    # for other batch exports that should use `events_recent` we use the `distributed_events_recent` table
    # which is a distributed table that sits in front of the `events_recent` table
    elif (
        use_distributed_events_recent_table(
            is_backfill=is_backfill, backfill_details=backfill_details, data_interval_start=full_range[0]
        )
        and not is_workflows
    ):
        LOGGER.info("Using distributed_events_recent table for batch export")
        query_template = EXPORT_TO_S3_FROM_DISTRIBUTED_EVENTS_RECENT
    elif is_workflows:
        LOGGER.info("Using workflows events query for batch export")
        query_template = EXPORT_TO_S3_FROM_EVENTS_WORKFLOWS
    elif is_backfill:
        LOGGER.info("Using events_batch_export_backfill query for batch export")
        query_template = EXPORT_TO_S3_FROM_EVENTS_BACKFILL
    else:
        LOGGER.info("Using events table for batch export")
        query_template = EXPORT_TO_S3_FROM_EVENTS
        parameters["lookback_days"] = settings.OVERRIDE_TIMESTAMP_TEAM_IDS.get(
            team_id, settings.DEFAULT_TIMESTAMP_LOOKBACK_DAYS
        )

    filters_str = ""
    if filters:
        filters_str, parameters = await database_sync_to_async(compose_filters_clause)(
            filters, team_id=team_id, values=parameters, use_new_events_schema=False
        )

    query_fields = build_select_list(with_inserted_at_field(fields))
    query = query_template.safe_substitute(
        fields=query_fields,
        filters=f"AND {filters_str}" if filters_str else "",
        s3_function=s3_function,
    )
    return _EventsQuery(
        query=query,
        parameters=parameters,
        reads_recent_events=query_template
        in (EXPORT_TO_S3_FROM_EVENTS_RECENT, EXPORT_TO_S3_FROM_DISTRIBUTED_EVENTS_RECENT),
    )


@frozen
class _StageQuery:
    """A raw SQL staging query, with the tables it reads so that it connects to the cluster that stores them."""

    query: str
    parameters: dict[str, typing.Any]
    reads_recent_events: bool
    reads_new_events_table: bool


async def _get_query(
    model_name: str,
    backfill_details: BackfillDetails | None,
    team_id: int,
    batch_export_id: str,
    s3_staging_folder_url: str,
    full_range: tuple[dt.datetime | None, dt.datetime],
    data_interval_start: str | None,
    data_interval_end: str,
    fields: list[BatchExportField] | None = None,
    custom_schema: BatchExportSchema | None = None,
    destination_default_fields: list[BatchExportField] | None = None,
    filters: list[dict[str, str | bool | float | list[str | bool | float] | None]] | None = None,
    num_partitions: int | None = None,
    is_workflows: bool = False,
    new_events_schema_opt_in: bool = False,
    **parameters,
) -> _StageQuery:
    if fields is None:
        if destination_default_fields is None:
            fields = default_fields()
        else:
            fields = destination_default_fields

    extra_query_parameters = parameters.pop("extra_query_parameters", {}) or {}
    reads_recent_events = False
    reads_new_events_table = False

    is_backfill = backfill_details is not None
    # The number of partitions controls how many files ClickHouse writes to concurrently.
    num_partitions = num_partitions or settings.BATCH_EXPORT_CLICKHOUSE_S3_PARTITIONS
    assert num_partitions is not None  # to satisfy mypy

    s3_function = get_s3_function_call(
        s3_folder=s3_staging_folder_url,
        credentials=_get_s3_credentials(),
        num_partitions=num_partitions,
    )

    if model_name == "persons":
        if is_backfill and full_range[0] is None:
            query_template = EXPORT_TO_S3_FROM_PERSONS_BACKFILL
            query = query_template.safe_substitute(s3_function=s3_function)
        else:
            query_template = EXPORT_TO_S3_FROM_PERSONS
            if str(team_id) in settings.BATCH_EXPORTS_PERSONS_LIMITED_EXPORT_TEAM_IDS:
                filter_distinct_ids = """
                HAVING
                    (
                        _timestamp >= %(interval_start)s::DateTime64
                    )
                    AND (
                        _timestamp < %(interval_end)s::DateTime64
                    )
                """
            else:
                filter_distinct_ids = ""
            query = query_template.safe_substitute(
                s3_function=s3_function,
                filter_distinct_ids=filter_distinct_ids,
            )
    else:
        if parameters.get("exclude_events", None):
            parameters["exclude_events"] = list(parameters["exclude_events"])
        else:
            parameters["exclude_events"] = []

        if parameters.get("include_events", None):
            parameters["include_events"] = list(parameters["include_events"])
        else:
            parameters["include_events"] = []

        reads_new_events_table = batch_exports_read_new_events_table(team_id, export_opted_in=new_events_schema_opt_in)
        if reads_new_events_table:
            events_query = await _get_new_events_query(
                team_id=team_id,
                full_range=full_range,
                backfill_details=backfill_details,
                is_workflows=is_workflows,
                fields=fields,
                custom_schema=custom_schema,
                filters=filters,
                extra_query_parameters=extra_query_parameters,
                s3_function=s3_function,
            )
        else:
            events_query = await _get_legacy_events_query(
                team_id=team_id,
                full_range=full_range,
                backfill_details=backfill_details,
                is_workflows=is_workflows,
                fields=fields,
                filters=filters,
                extra_query_parameters=extra_query_parameters,
                s3_function=s3_function,
            )
        query = events_query.query
        extra_query_parameters = events_query.parameters
        reads_recent_events = events_query.reads_recent_events

    parameters["team_id"] = team_id

    batch_export_uuid: uuid.UUID | None = None
    with suppress(Exception):
        batch_export_uuid = uuid.UUID(batch_export_id)
    query_tagging.tag_queries(
        team_id=team_id,
        batch_export_id=batch_export_uuid,
        product=Product.BATCH_EXPORT,
        query_type="batch_export",
    )
    parameters["log_comment"] = query_tagging.get_query_tags().to_json()

    parameters = {**parameters, **extra_query_parameters}
    return _StageQuery(
        query=query,
        parameters=parameters,
        reads_recent_events=reads_recent_events,
        reads_new_events_table=reads_new_events_table,
    )


def get_base_s3_staging_folder(
    batch_export_id: str,
    data_interval_start: str | None,
    data_interval_end: str | None,
    run_id: str | None = None,
) -> str:
    """Get the base S3 staging folder for a given batch export."""
    subfolder = "batch-exports"
    if run_id is not None:
        return f"{subfolder}/{batch_export_id}/runs/{run_id}"
    if data_interval_end is None:
        raise MissingRequiredInputsError("A staging folder requires data_interval_end or run_id")
    return f"{subfolder}/{batch_export_id}/{data_interval_start}-{data_interval_end}"


def get_s3_staging_folder(
    batch_export_id: str,
    data_interval_start: str | None,
    data_interval_end: str | None,
    attempt_number: int,
    run_id: str | None = None,
) -> S3StagingFolder:
    """Get the S3 staging folder for a given batch export and attempt number."""
    base_s3_staging_folder = get_base_s3_staging_folder(
        batch_export_id, data_interval_start, data_interval_end, run_id=run_id
    )
    folder = f"{base_s3_staging_folder}/attempt_{attempt_number}"
    url = _get_clickhouse_s3_staging_folder_url(folder)
    return S3StagingFolder(folder=folder, url=url)


def _get_clickhouse_s3_staging_folder_url(folder: str) -> str:
    """Get the URL for the S3 staging folder of a given batch export and attempt number.

    This is passed to the ClickHouse query as the `s3_folder` parameter.
    When running the stack locally, ClickHouse and the local object storage are both running in Docker so we use the hostname of the
    container.
    """
    bucket = settings.BATCH_EXPORT_INTERNAL_STAGING_BUCKET
    region = settings.BATCH_EXPORT_OBJECT_STORAGE_REGION
    # in these environments this will be a URL for the local object storage
    if _uses_object_storage_endpoint():
        base_url = f"{settings.BATCH_EXPORT_OBJECT_STORAGE_ENDPOINT}/{bucket}/"
    else:
        base_url = f"https://{bucket}.s3.{region}.amazonaws.com/"

    return f"{base_url}{folder}"


async def _write_batch_export_record_batches_to_internal_stage(
    query_or_model: str | RecordBatchModel,
    full_range: tuple[dt.datetime | None, dt.datetime | None],
    query_parameters: dict[str, typing.Any],
    team_id: int,
    batch_export_id: str,
    data_interval_start: str | None,
    data_interval_end: str | None,
    s3_staging_folder_url: str,
    num_partitions: int | None = None,
    run_id: str | None = None,
    reads_recent_events: bool = False,
    reads_new_events_table: bool = False,
) -> int | None:
    """Write record batches to our own internal S3 staging area.

    `reads_recent_events` and `reads_new_events_table` describe a raw SQL query. A `RecordBatchModel` gives
    `reads_new_events_table` itself, and `reads_recent_events` stays False for it.

    Returns the number of rows written to the stage, or None if the count couldn't be
    determined.
    """
    logger = LOGGER.bind()

    # Data can sometimes take a while to settle, so for 5 min batch exports we wait several seconds just to be safe.
    # For all other batch exports we wait for 1 minute since we're querying the events_recent table using a
    # distributed table and setting `max_replica_delay_for_distributed_queries` to 1 minute
    if is_5_min_batch_export(full_range):
        delta = dt.timedelta(seconds=30)
    else:
        delta = dt.timedelta(minutes=1)
    interval_start, interval_end = full_range

    if _is_local_dev_or_test() is False:
        # Some tests create data in the future, so we do not check this.
        now = dt.datetime.now(dt.UTC)
        if interval_start is not None and interval_start > now:
            raise DataIntervalInFutureError("data_interval_start", interval_start)
        if interval_end is not None and interval_end > now:
            raise DataIntervalInFutureError("data_interval_end", interval_end)

    if interval_end is None and not isinstance(query_or_model, HogQLQueryRecordBatchModel):
        raise MissingRequiredInputsError("Fixed batch export models and raw SQL queries require data_interval_end")

    if interval_end is not None and (
        not isinstance(query_or_model, RecordBatchModel) or query_or_model.wait_for_data_interval_end
    ):
        with TRACER.start_as_current_span("batch_export.stage.wait_for_delta"):
            await wait_for_delta_past_data_interval_end(interval_end, delta)

    # TODO - in future we might want to catch any ClickHouse memory usage errors and split the
    # interval into sub-intervals, running one query per sub-interval, to reduce memory usage
    if interval_start is not None:
        query_parameters["interval_start"] = interval_start.strftime("%Y-%m-%d %H:%M:%S.%f")
    else:
        query_parameters["interval_start"] = None
    if interval_end is not None:
        query_parameters["interval_end"] = interval_end.strftime("%Y-%m-%d %H:%M:%S.%f")

    workload = Workload.OFFLINE
    if isinstance(query_or_model, RecordBatchModel):
        query, context = await query_or_model.as_insert_into_s3_query_with_context(
            data_interval_start=interval_start,
            data_interval_end=interval_end,
            s3_folder=s3_staging_folder_url,
            credentials=_get_s3_credentials(),
            num_partitions=num_partitions or settings.BATCH_EXPORT_CLICKHOUSE_S3_PARTITIONS,
        )
        query_parameters = context.values
        query_settings = query_or_model.get_clickhouse_request_settings()
        workload = context.workload or Workload.OFFLINE
        reads_new_events_table = query_or_model.reads_new_events_table(context)
    else:
        query = query_or_model
        query_settings = {}

    if str(team_id) in settings.BATCH_EXPORT_ARROW_COMPRESSION_TEAM_IDS:
        query_settings["output_format_arrow_compression_method"] = settings.BATCH_EXPORT_ARROW_COMPRESSION_METHOD
    if record_batch_size_bytes := settings.BATCH_EXPORT_CLICKHOUSE_RECORD_BATCH_SIZE_BYTES:
        query_settings["output_format_arrow_record_batch_size_bytes"] = str(record_batch_size_bytes)

    async with get_batch_exports_client(
        team_id=team_id,
        reads_new_events_table=reads_new_events_table,
        reads_recent_events=reads_recent_events,
        workload=workload,
        # TODO: Strict limits are available in ClickHouse 26.4
        # We should uncomment all of these here to let max_insert_block_size_bytes dictate the size
        # once clickhouse is upgraded.
        # use_strict_insert_block_limits=1,
        # max_insert_block_size_rows=0,
        # max_insert_block_size_bytes=settings.BATCH_EXPORTS_CLICKHOUSE_MAX_INSERT_BLOCK_SIZE_BYTES,
        min_insert_block_size_bytes=settings.BATCH_EXPORTS_CLICKHOUSE_MAX_INSERT_BLOCK_SIZE_BYTES,
        # Disable all of these so only the bytes limits counts.
        min_insert_block_size_rows=0,
    ) as client:
        if not await client.is_alive():
            raise ConnectionError("Cannot establish connection to ClickHouse")

        base_s3_staging_folder = get_base_s3_staging_folder(
            batch_export_id=batch_export_id,
            data_interval_start=data_interval_start,
            data_interval_end=data_interval_end,
            run_id=run_id,
        )
        # First delete any existing files in the staging folder.
        # We technically don't need to do this, since the Temporal activity attempt number is used in the S3 key,
        # however, since we only make use of the most recent attempt, we can save on storage space by deleting the
        # files here.
        try:
            with TRACER.start_as_current_span("batch_export.stage.delete_existing_objects"):
                await _delete_all_from_bucket_with_prefix(
                    bucket_name=settings.BATCH_EXPORT_INTERNAL_STAGING_BUCKET, key_prefix=base_s3_staging_folder
                )
        except Exception:
            logger.exception(
                "Unexpected error occurred while deleting existing objects from internal S3 staging bucket",
            )
            raise

        try:
            with TRACER.start_as_current_span("batch_export.stage.clickhouse_query") as query_span:
                written_rows = await _execute_query(client, query, query_parameters, query_settings)
                if written_rows is not None:
                    query_span.set_attribute("batch_export.stage.written_rows", written_rows)
        except ClickHouseError:
            logger.exception(
                "ClickHouse error occurred while writing record batches to internal S3 staging bucket",
            )
            raise

    return written_rows


def _written_rows_from_summary(summary: dict[str, typing.Any] | None) -> int | None:
    """Extract `written_rows` from a ClickHouse query summary (its values are strings)."""
    if not summary or "written_rows" not in summary:
        return None
    try:
        return int(summary["written_rows"])
    except (TypeError, ValueError):
        return None


async def _execute_query(
    client: ClickHouseClient,
    query: str,
    query_parameters: dict[str, typing.Any],
    query_settings: dict[str, str] | None = None,
) -> int | None:
    """Execute the batch exports query and wait for it to complete.

    If the query takes longer than 300 seconds, we time out and wait for the query to complete by checking the query log
    and process list.
    If the query fails, we will raise an error.

    Returns the number of rows the query wrote to the stage, or None if it couldn't be
    determined. On the happy path this comes from ClickHouse's response summary; on the
    timeout path (where the summary is lost) we recover it from the query log.
    """
    query_id = str(uuid.uuid4())
    logger = LOGGER.bind(query_id=query_id)
    with log_query_duration(logger=logger, query_id=query_id, query_type="insert_into_internal_stage"):
        async with _kill_query_on_cancellation(client, query_id):
            try:
                summary = await client.execute_query_with_summary(
                    query, query_parameters=query_parameters, query_id=query_id, timeout=300, settings=query_settings
                )
            except ClickHouseClientTimeoutError:
                logger.warning(
                    "Timed-out waiting for insert into S3. Will attempt to check query status and wait for completion",
                    timeout=300,
                )
                await _wait_for_query_completion(client, query_id)
                # The summary is gone with the timed-out response, but the query has finished, so
                # recover the written-row count from its query log entry.
                return await client.aget_written_rows_from_query_log(query_id)
    return _written_rows_from_summary(summary)


@asynccontextmanager
async def _kill_query_on_cancellation(client: ClickHouseClient, query_id: str) -> typing.AsyncIterator[None]:
    """Kill `query_id` if we are cancelled while waiting on it.

    Dropping the connection does not stop an INSERT: `cancel_http_readonly_queries_on_client_close`
    is enabled on our cluster but covers only reads, and ClickHouse currently offers no INSERT
    equivalent. Without an explicit kill the query keeps writing to the stage until its own
    execution time limit, despite us no longer waiting on it.

    The kill is best-effort. It is timeout-bounded so a slow ClickHouse cannot hold up our exit, and
    a kill that fails is logged rather than raised so it cannot replace the `CancelledError` we are
    handling — a cancelled run must still be recorded as cancelled, not as a failure. Being cancelled
    again abandons the attempt, which is deliberate: the kill cannot outlive the client.
    """
    logger = LOGGER.bind(query_id=query_id)
    try:
        yield
    except asyncio.CancelledError:
        logger.warning("Cancelled while waiting for insert into S3. Attempting to cancel the query")
        try:
            await asyncio.wait_for(client.acancel_query(query_id), timeout=30)
        except asyncio.CancelledError:
            logger.warning("Cancelled again while cancelling query")
        except TimeoutError:
            logger.warning("Timed out cancelling query", timeout=30)
        except Exception:
            logger.warning("Failed to cancel query after cancellation", exc_info=True)
        raise


async def _wait_for_query_completion(client: ClickHouseClient, query_id: str) -> None:
    """Wait for the query to complete by checking the query log and process list.

    If checking for the query status fails for some reason, we attempt to cancel the original query and raise an error.

    Raises:
        ClickHouseQueryNotFound: If the query is not found in the query log or process list after a number of retries.
        ClickHouseCheckQueryStatusError: If an error occurs while checking the query status after a number of retries.
        ClickHouseError: If the query were are trying to check has failed.
    """
    logger = LOGGER.bind(query_id=query_id)
    num_attempts = 10
    # This check can fail while ClickHouse is under heavy load, plus it can also take a while for
    # queries to be flushed to the query_log, so we retry a few times, over a period of time.
    check_query = make_retryable_with_exponential_backoff(
        client.acheck_query,
        max_attempts=num_attempts,
        max_retry_delay=5,
        retryable_exceptions=(ClickHouseQueryNotFound, ClickHouseCheckQueryStatusError),
    )

    try:
        status = await check_query(query_id, raise_on_error=True)
        while status == ClickHouseQueryStatus.RUNNING:
            await asyncio.sleep(10)
            status = await check_query(query_id, raise_on_error=True)
    except (ClickHouseQueryNotFound, ClickHouseCheckQueryStatusError):
        logger.exception("Wait for query failed", num_attempts=num_attempts)
        try:
            await client.acancel_query(query_id)
        except Exception:
            logger.warning("Failed to cancel query", exc_info=True)
        raise
