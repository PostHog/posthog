"""
Dagster job to backfill ClickHouse events to customer-specific ducklings.

This job exports events from ClickHouse's `posthog.events` table to customer S3 buckets
as Parquet files, then registers those files with their DuckLake catalog.

This job targets individual customer "ducklings" - isolated DuckLake instances with their
own RDS catalog and S3 bucket.

Architecture:
    DuckgresServer (duckgres connection + DuckLake catalog connection + S3 bucket name)
        │ team_id → organization_id → connection; bucket from the control plane / stored DuckgresServer row
        ▼
    ClickHouse (events table)
        │ export via s3() - bucket policy allows ClickHouse EC2 role
        ▼
    Duckling S3 Bucket (parquet files)
        │ register via ducklake_add_data_files (duckgres auto-attaches the catalog)
        ▼
    Duckling RDS Catalog (PostgreSQL)

IAM Access:
    - ClickHouse EC2 role is allowed in duckling bucket policy (direct S3 access)
    - Dagster IRSA role can assume duckling cross-account roles (for DuckDB registration)

Partition Strategy:
    DynamicPartitionsDefinition with composite keys: {team_id}_{date}
    - team_id maps to a duckling via its duckgres control-plane team row (membership +
      enablement) + DuckgresServer (connection)
    - date is the partition date (YYYY-MM-DD)
"""

import os
import re
import math
import time
import random
import secrets
import calendar
import functools
import dataclasses
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager, closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, Protocol, cast

from django.db import DatabaseError
from django.utils import timezone

import psycopg
import pydantic
import structlog
from clickhouse_driver import Client
from clickhouse_driver.errors import Error as ClickHouseError
from dagster import (
    AssetExecutionContext,
    Config,
    DagsterRun,
    DagsterRunStatus,
    DefaultSensorStatus,
    DynamicPartitionsDefinition,
    OpExecutionContext,
    RunRecord,
    RunRequest,
    RunsFilter,
    SensorEvaluationContext,
    SensorResult,
    asset,
    define_asset_job,
    sensor,
)
from psycopg import sql as psql
from psycopg.conninfo import conninfo_to_dict
from tenacity import retry, retry_if_exception_type, stop_after_attempt, stop_after_delay, wait_exponential, wait_fixed

from posthog.hogql.escape_sql import escape_clickhouse_string

from posthog.clickhouse.client.connection import NodeRole, Workload
from posthog.clickhouse.cluster import ClickhouseCluster, get_cluster
from posthog.clickhouse.query_tagging import DagsterTags, tags_context
from posthog.cloud_utils import is_cloud
from posthog.dags.common import JobOwners, dagster_tags, settings_with_log_comment
from posthog.dataclasses import frozen

from products.data_warehouse.backend.facade.backfill_status import (
    BackfillOutcome,
    historical_backfill_months,
    record_backfill_finished,
    record_backfill_outcome,
    record_backfill_started,
    stale_running_partitions,
)
from products.data_warehouse.backend.facade.models import ManagedWarehouseBackfillPartition
from products.managed_warehouse.backend.facade.api import (
    DUCKGRES_BUCKET_REGION,
    get_catalog_connection_config,
    get_control_plane_data_path,
    get_control_plane_storage,
    get_org_id_for_team,
    get_stored_bucket_config,
    resolve_team_earliest_event_date,
)
from products.managed_warehouse.backend.facade.backfill_trino import (
    backfills_through_hoglake,
    backfills_through_trino,
    connect_backfill_catalog,
    connect_hoglake_backfill_catalog,
    get_cached_trino_backend,
    get_trino_backend,
)
from products.managed_warehouse.backend.facade.client import (
    ServiceCredential,
    ServiceCredentialUnavailable,
    classify_duckgres_refusal,
    make_duckgres_conninfo,
    mint_service_credential,
    refresh_service_credential,
)
from products.managed_warehouse.backend.facade.contracts import (
    CPUnavailableError,
    DuckgresOrganizationUnavailable,
    DuckLakeBackfillCatalog,
    DuckLakeDayReplacement,
    DuckLakeTableLayoutError,
    DuckLakeTableReplacement,
    HoglakeBackfillCatalog,
    ManagedWarehouseTeamMembership,
    TrinoBackend,
)
from products.managed_warehouse.backend.facade.metrics import (
    record_duckling_backfill_skipped,
    record_duckling_backfill_workload,
    track_duckling_backfill,
)
from products.managed_warehouse.backend.facade.team_state import (
    list_enabled_backfill_team_memberships,
    resolve_events_persons_tables,
)

logger = structlog.get_logger(__name__)

# Catalog alias used by every duckgres connection. Duckgres auto-attaches the
# DuckLake catalog under this name on session start (see duckgres server.go),
# so the DAG can hardcode it everywhere instead of threading a config value.
DUCKLAKE_ALIAS = "ducklake"

MAX_RETRY_ATTEMPTS = 3

DUCKLAKE_BUCKET_PREFIX = "posthog-duckling-"

ONE_HOUR_IN_SECONDS = 60 * 60
ONE_GB_IN_BYTES = 1024 * 1024 * 1024

DEFAULT_CLICKHOUSE_SETTINGS = {
    "max_execution_time": 4 * ONE_HOUR_IN_SECONDS,
    "max_memory_usage": 50 * ONE_GB_IN_BYTES,
    "distributed_aggregation_memory_efficient": "1",
}

# Duckgres connect timeout bounds the TCP+TLS handshake only. A backfill
# connection may have to wait for duckgres to spin up a fresh worker (a cold
# worker can require provisioning a new node, which takes minutes), so the
# handshake budget is generous and `_connect_duckgres` retries with backoff.
# Must exceed the binding duckgres server-side wait, which is the OUTER
# workerQueueTimeout (5m) — not warmAcquireTimeout (4m). On a warm-pool miss the
# CP blocks the connect server-side waiting for a colocated worker (which may need
# a cold node) instead of bouncing us with "no warm worker available"; that whole
# block is bounded by workerQueueTimeout. 360s gives margin over the 300s server
# block + TLS/handshake. Ladder: warmAcquire 4m < workerQueueTimeout 5m < 360s.
#
# We deliberately set NO statement_timeout. Duckling backfills are long-running
# OLAP statements (a partition DELETE / file registration over an event-day) —
# running long is the whole point of an OLAP engine, so capping them at 5 minutes
# (or any value) is wrong. A worker that disappears mid-statement is handled by
# reconnect-and-retry (`_DuckgresSession`), not by pre-emptively killing the query.
DUCKGRES_CONNECT_TIMEOUT = 360  # seconds

# Worker-profile control. When enabled, a backfill connection asks duckgres for a
# small COLOCATED (bin-packed) worker via libpq startup options, so it bursts into
# a right-sized pod instead of contending for the big exclusive shared workers
# (270GB / 46-thread). A metadata-only DuckLake register/DELETE has no use for
# that much worker, and grabbing one made the backfill both wasteful and fragile —
# a single shared worker dying mid-statement took out the partition. The server
# gate (DUCKGRES_K8S_ALLOW_CLIENT_WORKER_PROFILE) is on in prod, so this defaults
# ON; set DUCKGRES_WORKER_PROFILE_ENABLED=0 to put a deployment back on the big
# exclusive workers.
#
# Evaluated once at process startup, not per connection/partition — toggling it
# (including rollback) requires redeploying the Dagster code location so the
# process restarts and re-reads the env, not just unsetting the variable.
DUCKGRES_WORKER_PROFILE_ENABLED = os.environ.get("DUCKGRES_WORKER_PROFILE_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# Colocated worker size for the metadata-only DuckLake register/DELETE path.
DUCKGRES_BACKFILL_COLOCATE_CPU = "4"
DUCKGRES_BACKFILL_COLOCATE_MEMORY = "16Gi"


def _duckgres_backfill_options() -> str:
    """libpq startup `options` for a backfill connection.

    When the worker-profile feature is enabled (the default), requests a small
    colocated worker shape. Returns a single space-joined `-c key=value` string —
    psycopg forwards it as the startup `options` parameter, which duckgres parses
    to size/schedule the worker. No statement_timeout is set (see
    DUCKGRES_CONNECT_TIMEOUT note above). Returns "" when the profile is disabled,
    so the connection falls back to the default exclusive worker with no extra
    startup options.
    """
    if not DUCKGRES_WORKER_PROFILE_ENABLED:
        return ""
    return " ".join(
        [
            "-c duckgres.colocate=true",
            f"-c duckgres.worker_cpu={DUCKGRES_BACKFILL_COLOCATE_CPU}",
            f"-c duckgres.worker_memory={DUCKGRES_BACKFILL_COLOCATE_MEMORY}",
        ]
    )


@retry(
    stop=stop_after_attempt(3),
    wait=wait_fixed(5),
    retry=retry_if_exception_type((TimeoutError, OSError)),
    reraise=True,
)
def _get_cluster() -> ClickhouseCluster:
    """get_cluster() with retry for transient bootstrap timeouts.

    Retries the cluster discovery query only — does not affect subsequent
    per-host query execution, avoiding stacked retries with Tenacity
    export retry decorators.
    """
    return get_cluster()


@dataclasses.dataclass(frozen=True)
class DucklingTarget:
    """Resolved per-org duckling backfill target: connection identity + S3 storage.

    Built once per run from the team's organization id. The duckgres connection is driven by
    make_duckgres_conninfo (duckgres owns catalog attachment on the connection); the S3 bucket
    is resolved by _resolve_duckling_target (control plane → stored DuckgresServer fallback).
    The control plane is the authoritative owner of the bucket name.
    """

    team_id: int
    organization_id: str
    bucket: str
    bucket_region: str
    # Default to the shared tables; _resolve_duckling_target sets these per-team from table_suffix.
    events_table: str = "events"
    persons_table: str = "persons"
    backend: TrinoBackend = "ducklake"
    # The S3 root of the warehouse's data, as `s3://<bucket>/<prefix>/`. Only a hoglake export needs it, because a
    # hoglake warehouse sits under a prefix of a shared bucket.
    data_path: str | None = None


def _resolve_table_names(team_id: int) -> tuple[str, str]:
    """Resolve this team's per-environment events/persons table names.

    A team's duckgres control-plane row isolates its data into dedicated
    `events_<suffix>` / `persons_<suffix>` tables so multiple teams sharing one
    org-scoped duckling don't merge into the shared `posthog.events` / `posthog.persons`.
    A team without a row (legacy single-team ducklings) keeps the shared table names.
    """
    tables = resolve_events_persons_tables(team_id)
    _validate_identifier(tables.events_table)
    _validate_identifier(tables.persons_table)
    return tables.events_table, tables.persons_table


def _resolve_duckling_target(team_id: int) -> DucklingTarget:
    """Resolve the per-org duckling target for a backfill partition.

    The organization id (team → org) drives both the connection (make_duckgres_conninfo
    resolves the duckgres server itself) and the S3 bucket. The table names carry the team's
    per-environment suffix (or the shared defaults).

    Bucket resolution order:
      1. The control plane — the single owner of the duckling bucket name. It is consulted
         BEFORE the stored DuckgresServer row on purpose: a row provisioned before the
         naming fix carries a stale, locally-derived bucket that names an object store
         that doesn't exist, and that stale value must not win. cp_storage_for() also
         reconciles the row so it converges for next time.
      2. The stored DuckgresServer.bucket, only as a fallback when the control plane is
         unreachable/unconfigured, and only for a per-org posthog-duckling-* bucket, the one
         kind that keeps the warehouse at the bucket root.

    The bucket name is never re-derived locally — that derivation drifted from the
    Crossplane composition and produced buckets that don't exist. Fail loudly if nothing
    can name it rather than export to a guessed bucket.
    """
    org_id = get_org_id_for_team(team_id)
    try:
        backend = get_trino_backend(org_id)
    except CPUnavailableError:
        # Every provisioned warehouse has a stored server row, so the row alone does not name the backend. A bucket
        # named posthog-duckling-* is a per-org DuckLake bucket, and hoglake warehouses only live in the shared
        # customer bucket. Anything else must fail here, so that the run retries and never guesses.
        stored = get_stored_bucket_config(org_id)
        if stored is None or not (stored.bucket or "").startswith(DUCKLAKE_BUCKET_PREFIX):
            raise
        logger.warning(
            "duckling_backend_unavailable_using_stored_ducklake_bucket", team_id=team_id, organization_id=org_id
        )
        backend = "ducklake"
    if backend == "hoglake":
        return _resolve_hoglake_target(team_id, org_id)
    events_table, persons_table = _resolve_table_names(team_id)

    # Control plane first: authoritative, and it refuses a status body for another organization. The bucket and the
    # data path come from one status, so a failed second request cannot hide a prefix.
    storage = get_control_plane_storage(org_id)
    if storage is not None:
        # ClickHouse can neither list nor reach the objects under a prefix of a shared bucket, and the DuckLake export
        # paths ignore the prefix, so the files would land outside the warehouse.
        if storage.data_path != f"s3://{storage.bucket}/":
            raise ValueError(
                f"The DuckLake warehouse of org {org_id} keeps its data under {storage.data_path}, a prefix of a "
                "shared bucket. The backfill cannot export to a prefix."
            )
        logger.info(
            "duckling_bucket_resolved_from_control_plane",
            team_id=team_id,
            organization_id=org_id,
            bucket=storage.bucket,
        )
        return DucklingTarget(
            team_id=team_id,
            organization_id=org_id,
            bucket=storage.bucket,
            bucket_region=DUCKGRES_BUCKET_REGION,
            events_table=events_table,
            persons_table=persons_table,
        )

    # The control plane could not answer. Only a per-org DuckLake bucket keeps the warehouse at its root, so only such a
    # stored bucket is safe without the control plane naming the data path.
    stored_bucket = get_stored_bucket_config(org_id)
    if stored_bucket is not None and (stored_bucket.bucket or "").startswith(DUCKLAKE_BUCKET_PREFIX):
        bucket, bucket_region = stored_bucket.bucket, stored_bucket.region or DUCKGRES_BUCKET_REGION
        logger.warning(
            "duckling_bucket_from_stored_server_control_plane_unavailable",
            team_id=team_id,
            organization_id=org_id,
            bucket=bucket,
        )
        return DucklingTarget(
            team_id=team_id,
            organization_id=org_id,
            bucket=bucket,
            bucket_region=bucket_region,
            events_table=events_table,
            persons_table=persons_table,
        )

    raise ValueError(
        f"No S3 bucket resolvable for org {org_id}: the control plane warehouse status named none, and no stored "
        f"per-org DuckLake bucket ({DUCKLAKE_BUCKET_PREFIX}*) to fall back to."
    )


def _resolve_hoglake_target(team_id: int, org_id: str) -> DucklingTarget:
    """A hoglake team writes `team_<id>.events|persons|groups` under the warehouse's data path.

    The control-plane team row names DuckLake tables, so it has no part in this target. The control plane alone names
    the data path, because the stored duckgres row has no prefix.
    """
    data_path = get_control_plane_data_path(org_id)
    if not data_path:
        raise ValueError(f"No S3 data path resolvable for org {org_id}: the control plane warehouse status named none.")
    bucket = data_path.removeprefix("s3://").partition("/")[0]
    logger.info(
        "hoglake_data_path_resolved_from_control_plane", team_id=team_id, organization_id=org_id, data_path=data_path
    )
    return DucklingTarget(
        team_id=team_id,
        organization_id=org_id,
        bucket=bucket,
        bucket_region=DUCKGRES_BUCKET_REGION,
        backend="hoglake",
        data_path=data_path,
    )


def _mint_backfill_service_credential(target: DucklingTarget) -> ServiceCredential | None:
    """Mint one org-scoped per-credential service credential for this session,
    or None to fall back.

    The CP creates a fresh grant and returns its credential ID and secret.
    The fixed principal is audit metadata, so concurrent backfills mint
    independent credentials. Reconnects retain the credential ID and refresh
    only the grant owned by this session.

    Fallback to org-root (None) is deliberate and transitional: a CP that is
    unreachable, an org whose team row hasn't been created yet, or dev-mode
    env-var duckgres all degrade to the legacy root credential so the backfill
    keeps working while the service-credential path rolls out. Log loudly on
    every fallback — this is exactly the drift we want visible during the
    transition (the end state is root-access removed from Django entirely).
    """
    try:
        credential = mint_service_credential(
            target.organization_id,
            target.team_id,
            principal="dagster:events-backfill",
        )
        if not credential.credential_secret:
            raise ServiceCredentialUnavailable(
                f"service credential for org={target.organization_id} team={target.team_id} "
                "carries no credential_secret"
            )
        logger.info(
            "duckling_service_credential_minted",
            team_id=target.team_id,
            organization_id=target.organization_id,
            credential_id=credential.credential_id,
            expires_at=credential.expires_at.isoformat(),
        )
        return credential
    except Exception as exc:
        # Broad on purpose: the rollout policy is "keep the backfill working,"
        # and the failure modes a rollout actually hits (new CP deploys,
        # settings/import hiccups, unexpected error shapes) are precisely the
        # ones that don't arrive as ServiceCredentialUnavailable. The loud
        # event name is the alert handle for this transitional period.
        logger.warning(
            "duckling_service_credential_unavailable_falling_back_to_root",
            team_id=target.team_id,
            organization_id=target.organization_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return None


@retry(
    # The duckgres CP absorbs a warm-pool miss by blocking the connect itself for
    # up to the outer workerQueueTimeout (5m) waiting for a colocated worker — so a
    # single attempt can run the full connect_timeout (360s). The retry budget here
    # is the BACKSTOP for fast failures (network blip, CP pod rolled mid-handshake,
    # or the CP giving up after its block): the delay cap must exceed one full
    # attempt so a second one can actually run, hence 780s (~2 attempts) rather
    # than 360s (which a single 360s attempt would exhaust, making retries a no-op).
    # This guards only the initial connect; a worker that drops mid-session is
    # handled separately by _DuckgresSession's reconnect-and-retry.
    stop=stop_after_delay(780) | stop_after_attempt(12),
    wait=wait_exponential(multiplier=1, min=5, max=60),
    retry=retry_if_exception_type((psycopg.OperationalError, OSError)),
    reraise=True,
)
def _connect_duckgres(
    target: DucklingTarget, service_credential: ServiceCredential | None = None
) -> psycopg.Connection[Any]:
    """Open a psycopg connection to the org's duckgres server.

    Each org runs its own duckgres process on the duckling side; it auto-attaches
    the DuckLake catalog as `ducklake` on connection. The Dagster image is no
    longer responsible for choosing a duckdb/ducklake version — duckgres is.

    Cross-account S3 credentials are configured server-side via IRSA on the
    duckling, so the DAG no longer calls `configure_cross_account_connection`.

    Retries with backoff: a cold duckgres worker can take longer than a single
    connect_timeout to become ready (worker pod may need a fresh node), so we
    retry the connect rather than failing the partition on the first timeout.
    `psycopg.errors.ConnectionTimeout` is an `OperationalError` subclass.

    When `service_credential` is provided the connection authenticates as the
    team's canonical ``posthog_team_<id>_rw`` project_user login (team-scoped)
    rather than the org-root credential. See
    ``products/managed_warehouse/backend/service_credentials.py``.
    """
    conninfo = make_duckgres_conninfo(
        target.team_id,
        organization_id=target.organization_id,
        service_credential=service_credential,
        application_name="events-backfill",
    )
    try:
        conn = psycopg.connect(
            conninfo,
            autocommit=True,
            connect_timeout=DUCKGRES_CONNECT_TIMEOUT,
            options=_duckgres_backfill_options(),
        )
    except psycopg.OperationalError as error:
        # The retry above does not catch a refusal, because no later attempt to the same host can succeed.
        refusal = classify_duckgres_refusal(
            str(conninfo_to_dict(conninfo).get("host") or ""), target.organization_id, error
        )
        if refusal is not None:
            raise refusal from error
        raise
    # Pin the session to UTC. The ranged partition DELETEs compare the TIMESTAMPTZ catalog
    # columns against bare 'YYYY-MM-DD' strings, a cast that uses the session TimeZone; with
    # ICU loaded that defaults to system-local, which would shift the half-open [day,
    # next_day) window off the UTC day the ClickHouse export wrote and strand/over-delete
    # rows at day boundaries. Best-effort: never fail a connection over this — a server that
    # doesn't expose the setting just keeps its prior (UTC-on-our-containers) behavior.
    try:
        conn.execute("SET TimeZone='UTC'")
    except Exception as exc:
        logger.warning("duckling_set_timezone_failed", error=str(exc), error_type=type(exc).__name__)
    return conn


_CONNECTION_DROPPED_SQLSTATES = {
    "57P01",  # admin_shutdown
    "57P02",  # crash_shutdown
    "57P03",  # cannot_connect_now
    # idle_session_timeout: duckgres reaped an idle client session (the backfill
    # holds its connection open across the ClickHouse->S3 export, which can outrun
    # the server's duckgres.idle_timeout). Older duckgres just closed the socket,
    # so this arrived as a transport error matching _CONNECTION_DROPPED_MARKERS;
    # it now sends a proper FATAL first, which is a cleaner signal but a different
    # shape. Safest possible replay: the session was idle, so no statement was
    # in flight and a retry cannot double-apply.
    "57P05",
}

# Transport/connection-loss phrases ONLY. Deliberately NOT "flight execute":
# duckgres prefixes essentially every worker-side SQL error with "flight execute"
# (server/flightclient/flight_executor.go), so matching it would treat genuine,
# non-retryable engine errors as recoverable — most dangerously a worker OOM
# ("Out of Memory Error", mapped to XX000 → psycopg.InternalError), which is more
# likely now that backfills run on small 16Gi colocated workers, and must NOT be
# retried 4x. A real transport drop still carries one of these gRPC/libpq phrases
# (e.g. the observed "flight execute update: rpc error: code = Unavailable desc =
# error reading from server: EOF" matches on "code = unavailable" +
# "error reading from server"), so dropping the prefix marker loses no coverage.
_CONNECTION_DROPPED_MARKERS = (
    "broken pipe",
    "code = unavailable",
    "code=unavailable",
    "connection refused",
    "connection reset",
    "connection to server was closed",
    "connection to server was lost",
    "consuming input failed",
    "eof detected",
    "error reading from server",
    "server closed the connection",
    "terminating connection due to administrator command",
    "terminating connection due to idle timeout",
    "transport:",
)


def _connection_dropped(exc: BaseException) -> bool:
    """True when `exc` means the duckgres worker/connection went away mid-statement
    (worker pod died, control plane lost the Flight stream), as opposed to a
    SQL/logic error. Recoverable by reconnecting to a fresh worker and replaying
    the (idempotent, transactional) duckgres metadata op.
    """
    msg = str(exc).lower()
    if isinstance(exc, psycopg.errors.ConnectionException):
        return True

    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and (sqlstate.startswith("08") or sqlstate in _CONNECTION_DROPPED_SQLSTATES):
        return True

    # psycopg.OperationalError also covers permanent operational failures (for
    # example SQLSTATE class 53 resource exhaustion), so only retry the message
    # shapes that are clearly connection/transport loss.
    if isinstance(exc, psycopg.OperationalError):
        return any(marker in msg for marker in _CONNECTION_DROPPED_MARKERS)

    # The control plane surfaces a worker-side Flight RPC failure — e.g. the
    # worker pod dying mid-DELETE — back through the PG wire as InternalError
    # wrapping transport-specific gRPC text ("code = Unavailable", "connection
    # reset by peer", "transport: ...", "error reading from server").
    if isinstance(exc, psycopg.InternalError):
        return any(marker in msg for marker in _CONNECTION_DROPPED_MARKERS)
    return False


# Transient S3 responses (5xx and throttling) that DuckLake surfaces back through the PG
# wire while touching object storage: glob() listing the run's files, ducklake_add_data_files
# reading Parquet footers, and the ranged DELETE's data-file rewrites. S3 occasionally returns
# 503 SlowDown/Service Unavailable or 500 InternalError under load (e.g. right after an export
# writes a fan-out of files and registration immediately lists them).
_TRANSIENT_S3_MARKERS = (
    "http 503",
    "service unavailable",
    "http 500",
    "internalerror",
    "http 429",
    "too many requests",
    "slowdown",
    "slow down",
    "reduce your request rate",
)


def _is_transient_s3_error(exc: BaseException) -> bool:
    """True when `exc` is a transient S3 5xx/throttle surfaced by duckgres while reading or
    listing object storage. Unlike _connection_dropped the worker is healthy — S3 just
    hiccuped — so it is retryable on the SAME connection (no reconnect) after a backoff.

    Gated on the message actually referencing object storage / an HTTP transport error so a
    genuine SQL error that merely contains a number like "500" can't be misclassified.
    """
    msg = str(exc).lower()
    if not any(token in msg for token in ("s3://", "http error", "http get", "http put", "http head")):
        return False
    return any(marker in msg for marker in _TRANSIENT_S3_MARKERS)


def _is_serialization_failure(exc: BaseException) -> bool:
    """True when duckgres rejected an explicit transaction with SQLSTATE 40001."""
    return isinstance(exc, psycopg.errors.SerializationFailure) or getattr(exc, "sqlstate", None) == "40001"


class _DuckgresSession:
    """A duckgres connection that transparently reconnects to a fresh worker when
    the current worker drops mid-statement.

    A worker pod can disappear under a long-running statement for many reasons
    (node consolidation, a control-plane rollout, an engine crash); the backfill
    should survive that by re-acquiring a worker, not fail the whole partition on
    the first blip. run() replays the op on a fresh connection when that happens.

    Replay safety is the caller's responsibility — an op handed to run() MUST be
    idempotent, because a worker can die in the at-least-once window (it COMMITTED
    the DuckLake transaction, then the connection dropped before the client saw
    the ack), in which case the replay re-runs an already-applied op. The backfill
    ops satisfy this:
      - the ranged partition DELETE is idempotent (re-deleting an emptied range
        is a 0-row no-op);
      - CREATE TABLE/SCHEMA IF NOT EXISTS, SET PARTITIONED BY, and the read-only
        schema validation are idempotent;
      - file registration via `ducklake_add_data_files` is NOT idempotent on its
        own (it APPENDS a data-file entry with no dedup-by-path, so a replay would
        double-register the file → duplicate rows). The register ops are therefore
        wrapped so the replay unit is "DELETE the day's range, then add the file":
        re-running that reproduces exactly the day's file regardless of where the
        prior attempt died. Never hand a bare `ducklake_add_data_files` to run().
    """

    MAX_ATTEMPTS = 4

    def __init__(self, context: AssetExecutionContext | OpExecutionContext, target: DucklingTarget) -> None:
        self._context = context
        self._target = target
        # Keep one org-scoped credential ID for the session so reconnects
        # refresh that grant instead of minting a different credential.
        self._service_credential = _mint_backfill_service_credential(target)
        self._conn = _connect_duckgres(target, service_credential=self._service_credential)

    @property
    def conn(self) -> psycopg.Connection[Any]:
        return self._conn

    def run(
        self,
        what: str,
        op: Callable[[psycopg.Connection[Any]], Any],
        *,
        retry_serialization: bool = False,
    ) -> Any:
        """Run `op(conn)`, retrying on recoverable failure classes:

          * worker/connection drop mid-statement → reconnect to a fresh worker and replay;
          * transient S3 5xx/throttle while touching object storage → replay on the SAME
            connection (the worker is healthy) after a backoff;
          * explicit-transaction serialization failure (SQLSTATE 40001) → replay the whole
            operation on the SAME connection after a backoff, including a failure at commit.
            Callers opt in only when the whole operation is transactional or idempotent.

        Any other (genuine SQL/logic) error propagates immediately. The last recoverable
        error is re-raised once the attempt budget is exhausted. `op` MUST be idempotent —
        a replay can re-run an already-applied op (see the class docstring).
        """
        last_exc: Exception | None = None
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                return op(self._conn)
            except Exception as exc:
                dropped = _connection_dropped(exc)
                transient_s3 = _is_transient_s3_error(exc)
                serialization_failure = retry_serialization and _is_serialization_failure(exc)
                if not (dropped or transient_s3 or serialization_failure):
                    raise
                last_exc = exc
                if attempt == self.MAX_ATTEMPTS:
                    break
                if dropped:
                    self._context.log.warning(
                        f"duckgres worker/connection dropped during {what} "
                        f"(attempt {attempt}/{self.MAX_ATTEMPTS}); reconnecting to a fresh worker: {exc}"
                    )
                    logger.warning(
                        "duckling_duckgres_reconnect",
                        what=what,
                        attempt=attempt,
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                    self._reconnect()
                elif serialization_failure:
                    self._context.log.warning(
                        f"duckgres serialization failure during {what} "
                        f"(attempt {attempt}/{self.MAX_ATTEMPTS}); replaying the whole operation: {exc}"
                    )
                    logger.warning(
                        "duckling_duckgres_serialization_retry",
                        what=what,
                        attempt=attempt,
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                else:
                    # Transient S3 hiccup — the worker is fine, just back off and replay.
                    self._context.log.warning(
                        f"transient S3 error during {what} "
                        f"(attempt {attempt}/{self.MAX_ATTEMPTS}); retrying after backoff: {exc}"
                    )
                    logger.warning(
                        "duckling_duckgres_transient_s3_retry",
                        what=what,
                        attempt=attempt,
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                time.sleep(min(2**attempt, 30))
        assert last_exc is not None  # only reached after a recoverable-error break
        raise last_exc

    # Reconnects refresh the held credential when it is (nearly) expired — a
    # long-running session's TTL may lapse mid-run, and the CP rotates the
    # hash on the first mint touch after lapse.
    _CREDENTIAL_REFRESH_WINDOW = timedelta(minutes=2)

    def _reconnect(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass
        cred = self._service_credential
        if cred is not None and cred.expires_at - datetime.now(UTC) < self._CREDENTIAL_REFRESH_WINDOW:
            logger.info(
                "duckling_service_credential_refreshing_on_reconnect",
                team_id=self._target.team_id,
                organization_id=self._target.organization_id,
                credential_id=cred.credential_id,
                expires_at=cred.expires_at.isoformat(),
            )
            # Refresh by credential ID so reconnects cannot rotate another
            # run's grant, even when both runs share the same audit principal.
            cred = refresh_service_credential(self._target.organization_id, cred.credential_id)
            self._service_credential = cred
        self._conn = _connect_duckgres(self._target, service_credential=cred)

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass


EVENTS_SOURCE_INSERTED_AT_COLUMN = "inserted_at"
EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN = "_source_inserted_at_version"
EVENTS_SOURCE_INSERTED_AT_MARKER_VERSION = 1
# A v1 file written without these columns projects both as NULL when the table has them.
# Only a row whose marker is 1 proves the export selected inserted_at, so row-level deletion
# eligibility must require the marker. Backfill slice replacement rebuilds the slice from source
# and intentionally replaces legacy NULL-marker rows in that slice.
# Both new columns must stay nullable with a NULL initial default, because DuckLake fills columns absent from
# previously registered files with the initial default, which would make legacy v1 rows look like v2 rows.
EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMN_TYPES: dict[str, tuple[str, bool]] = {
    EVENTS_SOURCE_INSERTED_AT_COLUMN: ("TIMESTAMP WITH TIME ZONE", True),
    EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN: ("SMALLINT", True),
}
EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS = frozenset(EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMN_TYPES)
EVENTS_SOURCE_INSERTED_AT_COLUMNS = f"""    {EVENTS_SOURCE_INSERTED_AT_COLUMN},
    toInt16({EVENTS_SOURCE_INSERTED_AT_MARKER_VERSION}) as {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN}"""

# Columns to export from ClickHouse events table for duckling backfill.
# ClickHouse exports DateTime64 as TIMESTAMP WITH TIME ZONE in Parquet.
# DuckLake table uses TIMESTAMPTZ to match this format.
EVENTS_COMMON_COLUMNS = """    toString(uuid) as uuid,
    event,
    properties,
    timestamp,
    team_id,
    toInt64(team_id) as project_id,
    distinct_id,
    elements_chain,
    created_at,
    toString(person_id) as person_id,
    person_created_at,
    person_properties,
    group0_properties,
    group1_properties,
    group2_properties,
    group3_properties,
    group4_properties,
    group0_created_at,
    group1_created_at,
    group2_created_at,
    group3_created_at,
    group4_created_at,
    person_mode,
    historical_migration"""

EVENTS_COLUMNS = f"""
{EVENTS_COMMON_COLUMNS},
    now64(6) as _inserted_at
"""

EVENTS_COLUMNS_V2 = f"""
{EVENTS_COMMON_COLUMNS},
{EVENTS_SOURCE_INSERTED_AT_COLUMNS},
    now64(6) as _inserted_at
"""

# Expected columns in the duckling's events table for schema validation
EXPECTED_DUCKLAKE_EVENTS_COLUMNS = {
    "uuid",
    "event",
    "properties",
    "timestamp",
    "team_id",
    "project_id",
    "distinct_id",
    "elements_chain",
    "created_at",
    "person_id",
    "person_created_at",
    "person_properties",
    "group0_properties",
    "group1_properties",
    "group2_properties",
    "group3_properties",
    "group4_properties",
    "group0_created_at",
    "group1_created_at",
    "group2_created_at",
    "group3_created_at",
    "group4_created_at",
    "person_mode",
    "historical_migration",
    "_inserted_at",
}

EXPECTED_DUCKLAKE_EVENTS_COLUMNS_V2 = EXPECTED_DUCKLAKE_EVENTS_COLUMNS | EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS

BACKFILL_EVENTS_S3_PREFIX = "backfill/events"
BACKFILL_PERSONS_S3_PREFIX = "backfill/persons"

# Fan a single export out across many right-sized Parquet files instead of one
# monster object. ClickHouse PARTITION BY with a {_partition_id} placeholder in the
# S3 path emits one file per bucket, so an export becomes ~fanout files. The
# year/month/day Hive layout (and DuckLake's matching SET PARTITIONED BY) is
# unchanged — only the number of files inside each day= directory grows, which is
# what gives reads parallelism and keeps per-file scans cheap. Bucketing on a hash
# of distinct_id spreads rows evenly and keeps each file independently scannable.
#
# The fan-out is computed PER EXPORT from a cheap row-count estimate, not fixed:
# team-day volumes span many orders of magnitude (a top team's day is tens of
# millions of rows; a small team's is a handful), so one constant would either
# leave huge days as monster files or shatter tiny days into a swarm of near-empty
# objects. We target ~TARGET_ROWS_PER_FILE rows per file and clamp to
# [1, MAX_S3_FILE_FANOUT]. Row count (not bytes) is the signal because it's the
# dominant driver of file size and the only one ClickHouse estimates cheaply from
# the primary key without scanning the wide columns; wide-row teams can be tuned via
# the per-run config. At ~4KB/event-row, 5M rows lands a file near ~20GB.
#
# Larger files also mean fewer per-file DuckLake catalog commits: each Parquet
# file registered via `ducklake_add_data_files` is its own autocommit'd
# transaction, so the fan-out target directly sets the write-side commit rate
# a downstream reader (e.g. viaduck) has to contend with under DuckLake's
# per-table OCC.
#
# MAX_S3_FILE_FANOUT is bounded by WRITER MEMORY, not file count: ClickHouse's
# PartitionedSink keeps one Parquet writer open per active bucket for the whole
# INSERT (a footer is written only at stream close), and a uniform hash key activates
# all N buckets at once. Each writer stages an in-progress row group, while parallel
# encoding can retain additional groups and buffers. N × the row-group byte target
# is therefore a nominal staging baseline, not a total-memory bound. Events fan-out
# is automatically limited to keep that baseline within 32 GiB; ClickHouse's 100 GiB
# max_memory_usage remains the hard query limit.
# N may exceed ClickHouse's max_partitions_per_insert_block (default 100) safely —
# that limit gates MergeTree part creation, not the s3() PartitionedSink.
TARGET_ROWS_PER_FILE = 5_000_000
MAX_S3_FILE_FANOUT = 256

DEFAULT_PARQUET_ROW_GROUP_SIZE_BYTES = 128 * 1024 * 1024
DEFAULT_EVENTS_PARQUET_ROW_GROUP_SIZE_BYTES = 512 * 1024 * 1024
EVENTS_PARQUET_ROW_GROUP_BUFFER_BUDGET_BYTES = 32 * ONE_GB_IN_BYTES

# Parquet writer defaults shared by every export. The byte target sets the nominal size
# of each open partition writer's staging row group, so baseline memory scales as fan-out
# × this value (see MAX_S3_FILE_FANOUT). For wide event rows it is also the binding
# row-group flush trigger (the row target below only binds for narrower persons rows).
# Events may override the byte target through DucklingBackfillConfig; persons always use
# this default.
PARQUET_WRITER_SETTINGS: dict[str, Any] = {
    "output_format_parquet_row_group_size_bytes": DEFAULT_PARQUET_ROW_GROUP_SIZE_BYTES,
    "output_format_parquet_row_group_size": 250_000,  # secondary cap; binds for narrow persons rows
}

# Grace hash uses this limit to grow spill buckets before the query-wide memory limit,
# leaving headroom for FINAL and the Parquet writers.
PERSONS_JOIN_SETTINGS: dict[str, Any] = {
    "join_algorithm": "grace_hash",
    "max_bytes_in_join": 10 * ONE_GB_IN_BYTES,
}

# Shared concurrency key across events + persons backfills. Each duckling
# connection spins up a duckgres worker, and the per-org worker pool is capped
# (maxWorkers in the duckgres chart) and shared with product queries — so the
# two backfills must draw from ONE combined limit, not two independent ones.
# The limit itself is a Dagster Cloud deployment setting (charts repo); this tag
# is just the key it targets. Per-product keys are kept for optional finer limits.
DUCKLING_BACKFILL_CONCURRENCY_TAG = {
    "duckling_backfill_concurrency": "duckling_v1",
}

EVENTS_CONCURRENCY_TAG = {
    "duckling_events_backfill_concurrency": "duckling_events_v1",
    **DUCKLING_BACKFILL_CONCURRENCY_TAG,
}

PERSONS_CONCURRENCY_TAG = {
    "duckling_persons_backfill_concurrency": "duckling_persons_v1",
    **DUCKLING_BACKFILL_CONCURRENCY_TAG,
}

# Persons columns for export - joined with person_distinct_id2 to include distinct_ids
# This creates one row per distinct_id, with the person's properties denormalized
# ClickHouse exports DateTime64 as TIMESTAMP WITH TIME ZONE in Parquet.
# DuckLake table uses TIMESTAMPTZ to match this format.
# Note: _timestamp is DateTime (not DateTime64), so we convert it to DateTime64 for consistency.
# Note: is_identified is Int8 in ClickHouse, cast to Bool for proper BOOLEAN type in Parquet.
PERSONS_COLUMNS = """
    pd.team_id AS team_id,
    pd.distinct_id AS distinct_id,
    toString(p.id) AS id,
    p.properties AS properties,
    p.created_at AS created_at,
    toBool(p.is_identified) AS is_identified,
    pd.version AS person_distinct_id_version,
    p.version AS person_version,
    toDateTime64(p._timestamp, 6) AS _timestamp,
    now64(6) AS _inserted_at
"""

# A BIGINT person_version column refuses UBIGINT files, so a table converted for Trino needs a signed export.
PERSONS_COLUMNS_SIGNED_VERSION = PERSONS_COLUMNS.replace(
    "p.version AS person_version", "toInt64(p.version) AS person_version"
)

# Expected columns in the duckling's persons table for schema validation
EXPECTED_DUCKLAKE_PERSONS_COLUMNS = {
    "team_id",
    "distinct_id",
    "id",
    "properties",
    "created_at",
    "is_identified",
    "person_distinct_id_version",
    "person_version",
    "_timestamp",
    "_inserted_at",
}

# Export columns for warehouses that register through Trino. add_files refuses any type conversion, so each
# column has the exact Parquet type that DuckLake writes for its Trino column in EVENTS_TRINO_COLUMN_TYPES.
# ClickHouse writes the DateTime64 columns without a precision in milliseconds, and the Enum8 as a Parquet enum.
EVENTS_TRINO_COMMON_COLUMNS = """    toString(uuid) as uuid,
    event,
    properties,
    timestamp,
    team_id,
    toInt64(team_id) as project_id,
    distinct_id,
    elements_chain,
    created_at,
    toString(person_id) as person_id,
    toDateTime64(person_created_at, 6, 'UTC') as person_created_at,
    person_properties,
    group0_properties,
    group1_properties,
    group2_properties,
    group3_properties,
    group4_properties,
    toDateTime64(group0_created_at, 6, 'UTC') as group0_created_at,
    toDateTime64(group1_created_at, 6, 'UTC') as group1_created_at,
    toDateTime64(group2_created_at, 6, 'UTC') as group2_created_at,
    toDateTime64(group3_created_at, 6, 'UTC') as group3_created_at,
    toDateTime64(group4_created_at, 6, 'UTC') as group4_created_at,
    toString(person_mode) as person_mode,
    historical_migration"""

EVENTS_TRINO_COLUMNS = f"""
{EVENTS_TRINO_COMMON_COLUMNS},
    now64(6) as _inserted_at
"""

EVENTS_TRINO_COLUMNS_V2 = f"""
{EVENTS_TRINO_COMMON_COLUMNS},
{EVENTS_SOURCE_INSERTED_AT_COLUMNS},
    now64(6) as _inserted_at
"""

EVENTS_TRINO_COLUMN_TYPES: dict[str, str] = {
    "uuid": "varchar",
    "event": "varchar",
    "properties": "varchar",
    "timestamp": "timestamp(6) with time zone",
    "team_id": "bigint",
    "project_id": "bigint",
    "distinct_id": "varchar",
    "elements_chain": "varchar",
    "created_at": "timestamp(6) with time zone",
    "person_id": "varchar",
    "person_created_at": "timestamp(6) with time zone",
    "person_properties": "varchar",
    "group0_properties": "varchar",
    "group1_properties": "varchar",
    "group2_properties": "varchar",
    "group3_properties": "varchar",
    "group4_properties": "varchar",
    "group0_created_at": "timestamp(6) with time zone",
    "group1_created_at": "timestamp(6) with time zone",
    "group2_created_at": "timestamp(6) with time zone",
    "group3_created_at": "timestamp(6) with time zone",
    "group4_created_at": "timestamp(6) with time zone",
    "person_mode": "varchar",
    "historical_migration": "boolean",
    "_inserted_at": "timestamp(6) with time zone",
}

EVENTS_TRINO_COLUMN_TYPES_V2: dict[str, str] = {
    **{name: data_type for name, data_type in EVENTS_TRINO_COLUMN_TYPES.items() if name != "_inserted_at"},
    "inserted_at": "timestamp(6) with time zone",
    "_source_inserted_at_version": "smallint",
    "_inserted_at": EVENTS_TRINO_COLUMN_TYPES["_inserted_at"],
}
EVENTS_TRINO_SOURCE_INSERTED_AT_REQUIRED_COLUMN_TYPES: dict[str, tuple[str, bool]] = {
    column: (EVENTS_TRINO_COLUMN_TYPES_V2[column], True) for column in EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS
}

# Trino has no unsigned BIGINT, so the UInt64 person version is exported as a signed Int64.
PERSONS_TRINO_COLUMNS = """
    pd.team_id AS team_id,
    pd.distinct_id AS distinct_id,
    toString(p.id) AS id,
    p.properties AS properties,
    toDateTime64(p.created_at, 6, 'UTC') AS created_at,
    toBool(p.is_identified) AS is_identified,
    pd.version AS person_distinct_id_version,
    toInt64(p.version) AS person_version,
    toDateTime64(p._timestamp, 6) AS _timestamp,
    now64(6) AS _inserted_at
"""

PERSONS_TRINO_COLUMN_TYPES: dict[str, str] = {
    "team_id": "bigint",
    "distinct_id": "varchar",
    "id": "varchar",
    "properties": "varchar",
    "created_at": "timestamp(6) with time zone",
    "is_identified": "boolean",
    "person_distinct_id_version": "bigint",
    "person_version": "bigint",
    "_timestamp": "timestamp(6) with time zone",
    "_inserted_at": "timestamp(6) with time zone",
}

# A Trino VARCHAR column expects the Parquet UTF-8 string type, not plain binary.
TRINO_EXPORT_SETTINGS: dict[str, Any] = {"output_format_parquet_string_as_string": 1}

duckling_events_partitions_def = DynamicPartitionsDefinition(name="duckling_events_backfill")
duckling_persons_partitions_def = DynamicPartitionsDefinition(name="duckling_persons_backfill")


# The recording API itself lives in the product (logic.backfill_status) and knows nothing about
# Dagster. This adapter is the boundary: it translates Dagster's run vocabulary into ours, so a
# different scheduler only has to supply its own translation.
def _outcome_from_run_status(run_status: DagsterRunStatus) -> BackfillOutcome:
    if run_status == DagsterRunStatus.SUCCESS:
        return BackfillOutcome.SUCCEEDED
    if run_status in (DagsterRunStatus.FAILURE, DagsterRunStatus.CANCELED):
        return BackfillOutcome.FAILED
    return BackfillOutcome.RUNNING


def _stale_run_outcome(run: DagsterRun | None) -> BackfillOutcome | None:
    """How to resolve a row stuck in RUNNING, given its scheduler run — None means leave it alone.

    Only a run's own process may declare it finished while it is still in flight, so a live (or
    queued) run is never touched. A vanished run resolves to FAILED: there is no proof the data
    landed, and re-running a partition is safe while trusting a ghost run is not.
    """
    if run is None:
        return BackfillOutcome.FAILED
    outcome = _outcome_from_run_status(run.status)
    return None if outcome is BackfillOutcome.RUNNING else outcome


RETRY_HISTORY_LIMIT = 6


def _failed_run_retry_due(history: Sequence[RunRecord], *, now: datetime, base_seconds: int) -> bool:
    """Whether a partition may run again after its latest runs in `history` (newest first).

    The wait after the latest run starts at `base_seconds` and doubles with each consecutive failed or canceled run, so
    a partition that keeps failing gets fewer and fewer of the concurrency slots that its job shares with other teams.
    Sensors read RETRY_HISTORY_LIMIT runs, which caps the wait at 2 ** (RETRY_HISTORY_LIMIT - 1) times `base_seconds`.
    """
    failures = 0
    for record in history:
        if record.dagster_run.status not in (DagsterRunStatus.FAILURE, DagsterRunStatus.CANCELED):
            break
        failures += 1
    if failures == 0:
        return True
    latest = history[0]
    ended_at = latest.end_time or latest.update_timestamp.timestamp()
    return now.timestamp() >= ended_at + base_seconds * 2 ** (failures - 1)


# Bounds the run-storage lookups a single sensor tick spends resolving crashed runs.
STALE_RUNNING_REPAIR_LIMIT = 25


def _repair_stale_running_statuses(context: SensorEvaluationContext, dataset: str) -> None:
    """Resolve status rows whose recording process died before writing a terminal state.

    record_backfill_started/finished bracket the run in-process, so an OOM or pod eviction in
    between leaves the row RUNNING forever — and the UI reporting "backfilling" indefinitely.
    Each tick asks Dagster what actually happened to the oldest sufficiently stale RUNNING rows.
    """
    for row in stale_running_partitions(dataset=dataset, limit=STALE_RUNNING_REPAIR_LIMIT):
        run = context.instance.get_run_by_id(row.run_id)
        outcome = _stale_run_outcome(run)
        if outcome is None:
            continue
        record_backfill_finished(
            team_id=row.team_id,
            dataset=dataset,
            partition_key=row.partition_key,
            run_id=row.run_id,
            failure_reason=(
                None if outcome is BackfillOutcome.SUCCEEDED else "RunLost" if run is None else "RunDidNotComplete"
            ),
        )


# SQL for creating the events table in DuckLake if it doesn't exist
# Uses TIMESTAMPTZ because ClickHouse exports DateTime64 as TIMESTAMP WITH TIME ZONE in Parquet.
EVENTS_TABLE_COMMON_COLUMNS = """    uuid VARCHAR,
    event VARCHAR,
    properties VARCHAR,
    timestamp TIMESTAMPTZ,
    team_id BIGINT,
    project_id BIGINT,
    distinct_id VARCHAR,
    elements_chain VARCHAR,
    created_at TIMESTAMPTZ,
    person_id VARCHAR,
    person_created_at TIMESTAMPTZ,
    person_properties VARCHAR,
    group0_properties VARCHAR,
    group1_properties VARCHAR,
    group2_properties VARCHAR,
    group3_properties VARCHAR,
    group4_properties VARCHAR,
    group0_created_at TIMESTAMPTZ,
    group1_created_at TIMESTAMPTZ,
    group2_created_at TIMESTAMPTZ,
    group3_created_at TIMESTAMPTZ,
    group4_created_at TIMESTAMPTZ,
    person_mode VARCHAR,
    historical_migration BOOLEAN"""

EVENTS_SOURCE_INSERTED_AT_DDL_COLUMNS = f"""    {EVENTS_SOURCE_INSERTED_AT_COLUMN} TIMESTAMPTZ,
    {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT"""

# Nullable so v1 files still register under allow_missing. The marker is 1 only when the export selected inserted_at.
EVENTS_TABLE_DDL = f"""
CREATE TABLE IF NOT EXISTS {{catalog}}.posthog.{{table}} (
{EVENTS_TABLE_COMMON_COLUMNS},
    _inserted_at TIMESTAMPTZ
)
"""

EVENTS_TABLE_DDL_V2 = f"""
CREATE TABLE IF NOT EXISTS {{catalog}}.posthog.{{table}} (
{EVENTS_TABLE_COMMON_COLUMNS},
{EVENTS_SOURCE_INSERTED_AT_DDL_COLUMNS},
    _inserted_at TIMESTAMPTZ
)
"""

# SQL for creating the persons table in DuckLake if it doesn't exist
# Uses TIMESTAMPTZ because ClickHouse exports DateTime64 as TIMESTAMP WITH TIME ZONE in Parquet.
# Note: person_version uses UBIGINT to match ClickHouse's UInt64 type.
PERSONS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS {catalog}.posthog.{table} (
    team_id BIGINT,
    distinct_id VARCHAR,
    id VARCHAR,
    properties VARCHAR,
    created_at TIMESTAMPTZ,
    is_identified BOOLEAN,
    person_distinct_id_version BIGINT,
    person_version UBIGINT,
    _timestamp TIMESTAMPTZ,
    _inserted_at TIMESTAMPTZ
)
"""


class DucklingBackfillConfig(Config):
    """Config for duckling events backfill job."""

    clickhouse_settings: dict[str, Any] | None = None
    skip_ducklake_registration: bool = False
    skip_schema_validation: bool = False
    cleanup_existing_partition_data: bool = True  # Delete existing DuckLake data for partition before registering
    create_tables_if_missing: bool = True
    delete_tables: bool = False  # Danger: drops and recreates tables, losing all data
    rebuild_mismatched_table: bool = False  # A full Trino persons or groups run replaces a table with other types
    dry_run: bool = False
    # Opt-in per run. A backfill never evaluates the canary feature flag.
    use_trino_canary: bool = False
    # Opt-in per run: register through Trino even when the organization is not on the flag.
    register_through_trino: bool = False
    # Opt-in per run for a hoglake organization that is not on the hoglake flag.
    register_through_hoglake: bool = False
    events_parquet_row_group_size_bytes: int = pydantic.Field(
        default=DEFAULT_EVENTS_PARQUET_ROW_GROUP_SIZE_BYTES,
        gt=0,
        description="Uncompressed byte target for each Parquet row group written by the events export.",
    )
    # Dynamic S3 fan-out: each export is split into ~ceil(row_count / target_rows_per_file)
    # Parquet files, capped by max_s3_file_fanout and the nominal row-group buffer budget.
    # Huge team-days produce many right-sized files; tiny ones stay a single file.
    target_rows_per_file: int = TARGET_ROWS_PER_FILE
    max_s3_file_fanout: int = MAX_S3_FILE_FANOUT
    events_export_source_inserted_at: bool = pydantic.Field(
        default=False,
        description=(
            "Create a new events table with the source inserted_at and _source_inserted_at_version columns. "
            "Existing tables derive the export schema from their columns."
        ),
    )


@frozen
class _DucklakeRegistration:
    """How a backfill run registers its exports in DuckLake.

    `session` is None when the run registers through Trino, and when it only exports.
    """

    through_trino: bool
    session: _DuckgresSession | None = None


class HoglakeBackfillNotEnabled(Exception):
    """A hoglake warehouse has neither the hoglake flag nor the run override, so the run exports nothing.

    The run fails instead of finishing, because a finished run would mark its days as backfilled.
    """


HOGLAKE_NOT_ENABLED_REASON = "hoglake_not_enabled"
BACKEND_UNKNOWN_REASON = "backend_unknown"
HOGLAKE_FLAG_DEFERRED_REASON = "hoglake_flag_deferred"
# How long a sensor tick may spend asking the control plane for backends and the flags service for the hoglake flag.
# A slow or failing service would otherwise hold the tick past Dagster's sensor deadline, and no team would get its
# partitions.
SENSOR_BACKEND_LOOKUP_BUDGET_SECONDS = 20.0


def _open_ducklake_registration(
    context: AssetExecutionContext | OpExecutionContext,
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    *,
    dataset: str,
) -> _DucklakeRegistration:
    """Choose Trino or duckgres for the run, and open the duckgres session when the run registers through it.

    An organization that duckgres does not have registers through Trino, because PostHog provisions every warehouse with
    Trino. Only duckgres knows which organizations it has, so its refusal of the connection is the signal.
    A hoglake warehouse has no duckgres organization, so it registers through Trino or not at all.
    """
    if target.backend == "hoglake":
        if config.register_through_hoglake or backfills_through_hoglake(target.organization_id):
            return _DucklakeRegistration(through_trino=True)
        record_duckling_backfill_skipped(team_id=target.team_id, dataset=dataset, reason=HOGLAKE_NOT_ENABLED_REASON)
        logger.warning(
            "duckling_backfill_hoglake_not_enabled", team_id=target.team_id, organization_id=target.organization_id
        )
        raise HoglakeBackfillNotEnabled(
            f"Organization {target.organization_id} has a hoglake warehouse, but is not on the "
            "managed-warehouse-hoglake-backfill-registration flag, and the run does not set register_through_hoglake"
        )
    if config.register_through_trino or backfills_through_trino(target.organization_id):
        return _DucklakeRegistration(through_trino=True)
    if config.dry_run or config.skip_ducklake_registration:
        return _DucklakeRegistration(through_trino=False)
    try:
        return _DucklakeRegistration(through_trino=False, session=_DuckgresSession(context, target))
    except DuckgresOrganizationUnavailable as error:
        context.log.warning(f"{error}. Registering through Trino instead.")
        logger.warning(
            "duckling_backfill_duckgres_organization_unavailable",
            team_id=target.team_id,
            organization_id=target.organization_id,
        )
        return _DucklakeRegistration(through_trino=True)


def _events_row_group_buffer_fanout_limit(config: DucklingBackfillConfig) -> int:
    fanout_limit = EVENTS_PARQUET_ROW_GROUP_BUFFER_BUDGET_BYTES // config.events_parquet_row_group_size_bytes
    if fanout_limit < 1:
        raise ValueError(
            "one events Parquet writer exceeds the 32 GiB nominal row-group buffer budget; "
            "lower events_parquet_row_group_size_bytes"
        )
    return fanout_limit


def parse_partition_key(key: str) -> tuple[int, str]:
    """Parse a partition key into team_id and date.

    Args:
        key: Partition key in format "{team_id}_{date}" (e.g., "12345_2024-01-15")
             or "{team_id}_{month}" (e.g., "12345_2024-01")

    Returns:
        Tuple of (team_id, date_str)

    Raises:
        ValueError: If the partition key format is invalid.
    """
    parts = key.rsplit("_", 1)
    if len(parts) != 2:
        raise ValueError(f"Invalid partition key format: {key}. Expected 'team_id_YYYY-MM-DD' or 'team_id_YYYY-MM'")

    team_id_str, date_str = parts

    try:
        team_id = int(team_id_str)
    except ValueError as e:
        raise ValueError(f"Invalid team_id in partition key: {team_id_str}") from e

    # Try daily format first, then monthly
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        try:
            datetime.strptime(date_str, "%Y-%m")
        except ValueError as e:
            raise ValueError(f"Invalid date in partition key: {date_str}. Expected YYYY-MM-DD or YYYY-MM") from e

    return team_id, date_str


def parse_partition_key_dates(key: str) -> tuple[int, list[datetime]]:
    """Parse a partition key and return the list of dates to process.

    For daily partitions (YYYY-MM-DD): returns a single date (or empty if future)
    For monthly partitions (YYYY-MM): returns all dates in that month up to yesterday

    Args:
        key: Partition key in format "{team_id}_{date}" or "{team_id}_{month}"

    Returns:
        Tuple of (team_id, list of datetime objects to process)
    """
    team_id, date_str = parse_partition_key(key)
    yesterday = (timezone.now() - timedelta(days=1)).date()

    # Check if it's a monthly partition (YYYY-MM) or daily (YYYY-MM-DD)
    if len(date_str) == 7:  # YYYY-MM format
        year, month = int(date_str[:4]), int(date_str[5:7])
        _, last_day = calendar.monthrange(year, month)

        dates = []
        for day in range(1, last_day + 1):
            d = datetime(year, month, day)
            # Don't process future dates
            if d.date() <= yesterday:
                dates.append(d)
        return team_id, dates
    else:  # YYYY-MM-DD format
        d = datetime.strptime(date_str, "%Y-%m-%d")
        # Don't process future dates
        if d.date() > yesterday:
            return team_id, []
        return team_id, [d]


def is_full_export_partition(key: str) -> bool:
    """Detect if partition key is for full export mode.

    Full export: just team_id (e.g., "12345") - must be all digits
    Daily export: team_id with date (e.g., "12345_2024-12-04")
    """
    return key.isdigit()


def get_s3_url_for_clickhouse(bucket: str, region: str, path_without_scheme: str) -> str:
    """Build S3 URL in the format ClickHouse expects for cross-account access.

    ClickHouse uses the EC2 instance role for authentication. The duckling bucket
    policy explicitly allows the ClickHouse EC2 role, so no credentials needed.
    """
    return f"https://{bucket}.s3.{region}.amazonaws.com/{path_without_scheme}"


# The Trino hoglake `add_files` procedure registers at most this many files in one call, and a full export registers
# all of its files in one call.
HOGLAKE_ADD_FILES_MAX_FILES = 10_000
# Days that can gain rows between the scan that plans a full export and its last query, which has no upper bound.
HOGLAKE_FULL_EXPORT_SLACK_DAYS = 7
HOGLAKE_FULL_EXPORT_MAX_WRITERS = EVENTS_PARQUET_ROW_GROUP_BUFFER_BUDGET_BYTES // DEFAULT_PARQUET_ROW_GROUP_SIZE_BYTES


@frozen
class HoglakeDay:
    day: date
    rows: int


@frozen
class HoglakeExportQuery:
    """One query of a full hoglake export: `_timestamp` in [start, end), where None leaves that end open."""

    index: int
    start: date | None
    end: date | None
    days: int
    rows: int


@frozen
class HoglakeFullExportPlan:
    queries: tuple[HoglakeExportQuery, ...]
    files_per_day: int


@retry(
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    wait=wait_exponential(multiplier=1, min=4, max=60),
    retry=retry_if_exception_type((ClickHouseError, OSError, TimeoutError)),
    reraise=True,
)
def hoglake_days_with_rows(
    client: Client, table: str, timestamp_column: str, condition: str, settings: dict[str, Any]
) -> list[HoglakeDay]:
    """The UTC days that hold rows of a full export, oldest first, with their row counts."""
    rows = client.execute(
        f"SELECT toDate({timestamp_column}, 'UTC') AS day, count() FROM {table} WHERE {condition} "
        "GROUP BY day ORDER BY day",
        settings=settings,
    )
    return [HoglakeDay(day=day, rows=int(day_rows)) for day, day_rows in rows]


def plan_hoglake_full_export(config: DucklingBackfillConfig, days: Sequence[HoglakeDay]) -> HoglakeFullExportPlan:
    """Split a full export into queries over consecutive UTC days, with one number of files per day for all of them.

    A hoglake file may hold one UTC day only. Each query keeps a writer open per day and file, and the writers must
    fit in the row-group buffer budget. `add_files` registers every file of the export in one call, so the whole
    export must stay within its file limit. The busiest day sets the files per day, because a bulk update can put
    most rows on one day.

    The first query has no lower bound and the last none above, so together they cover every `_timestamp`. They run
    oldest first, and an update only moves a row to a later `_timestamp`. A row updated during the export therefore
    lands in a query that has not run yet, or stays in one that has: it can be exported twice, as the daily exports
    can, but never left out.
    """
    if not days:
        return HoglakeFullExportPlan(
            queries=(HoglakeExportQuery(index=0, start=None, end=None, days=0, rows=0),), files_per_day=1
        )
    file_limit = HOGLAKE_ADD_FILES_MAX_FILES // (len(days) + HOGLAKE_FULL_EXPORT_SLACK_DAYS)
    if file_limit < 1:
        raise ValueError(
            f"A full export over {len(days)} days needs more files than add_files registers in one call "
            f"({HOGLAKE_ADD_FILES_MAX_FILES})"
        )
    busiest = max(day.rows for day in days)
    files_per_day = min(
        _compute_fanout(busiest, config.target_rows_per_file, config.max_s3_file_fanout),
        HOGLAKE_FULL_EXPORT_MAX_WRITERS,
        file_limit,
    )
    days_per_query = max(1, HOGLAKE_FULL_EXPORT_MAX_WRITERS // files_per_day)
    groups = [days[start : start + days_per_query] for start in range(0, len(days), days_per_query)]
    queries = tuple(
        HoglakeExportQuery(
            index=index,
            start=None if index == 0 else group[0].day,
            end=None if index == len(groups) - 1 else groups[index + 1][0].day,
            days=len(group),
            rows=sum(day.rows for day in group),
        )
        for index, group in enumerate(groups)
    )
    return HoglakeFullExportPlan(queries=queries, files_per_day=files_per_day)


def hoglake_range_conditions(column: str, query: HoglakeExportQuery) -> list[str]:
    conditions = []
    if query.start is not None:
        conditions.append(f"{column} >= toDateTime('{query.start.isoformat()}', 'UTC')")
    if query.end is not None:
        conditions.append(f"{column} < toDateTime('{query.end.isoformat()}', 'UTC')")
    return conditions


@frozen
class HoglakeExport:
    """The S3 glob of a hoglake export, with the number of rows that ClickHouse wrote into it.

    `add_files` compares the row count to the footers of the files it registers, so a retry cannot silently end a day
    after an earlier attempt deleted the files.
    """

    s3_glob: str
    rows: int


def _written_or_raise(written_rows: int | None, info: str) -> int:
    if written_rows is None:
        raise ValueError(f"ClickHouse did not report the rows it wrote for {info}, so the export cannot be checked")
    return written_rows


def export_glob(result: str | HoglakeExport | None) -> str | None:
    """The S3 glob of an export, for the duckgres path, which has no use for the row count."""
    return result.s3_glob if isinstance(result, HoglakeExport) else result


def _export_result(target: DucklingTarget, s3_glob: str, written_rows: int | None) -> str | HoglakeExport:
    if target.backend != "hoglake":
        return s3_glob
    return HoglakeExport(s3_glob=s3_glob, rows=_written_or_raise(written_rows, s3_glob))


def hoglake_export_directory(target: DucklingTarget, table: str, date: datetime | None) -> str:
    """The S3 key of the directory that holds one hoglake export, below the bucket.

    A hoglake warehouse only accepts files under `data/team_<id>/` of its data path, and `add_files` lists this
    directory, so no other export may share it.
    """
    if target.data_path is None:
        raise ValueError(f"The target of team {target.team_id} has no data path, so it cannot export to hoglake")
    root = target.data_path.removeprefix(f"s3://{target.bucket}/")
    period = f"day={date.strftime('%Y-%m-%d')}" if date is not None else "full"
    return f"{root}data/team_{target.team_id}/_ph_backfill/{table}/{period}"


def _validate_identifier(identifier: str) -> None:
    """Validate that an identifier is safe for SQL interpolation.

    Only allows alphanumeric characters and underscores to prevent SQL injection.
    """
    if not identifier.replace("_", "").isalnum():
        raise ValueError(f"Invalid SQL identifier: {identifier}")


def table_exists(
    conn: psycopg.Connection[Any],
    catalog_alias: str,
    schema: str,
    table: str,
) -> bool:
    """Check if a table exists in the DuckLake catalog.

    Args:
        conn: psycopg connection to the org's duckgres server.
        catalog_alias: Catalog alias (must be alphanumeric/underscore only).
        schema: Schema name (must be alphanumeric/underscore only).
        table: Table name (must be alphanumeric/underscore only).

    Returns:
        True if the table exists, False otherwise.

    Raises:
        ValueError: If any identifier contains invalid characters.
    """
    _validate_identifier(catalog_alias)
    _validate_identifier(schema)
    _validate_identifier(table)

    try:
        conn.execute(f"DESCRIBE {catalog_alias}.{schema}.{table}")
        return True
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        return False


def _duckgres_events_columns(
    conn: psycopg.Connection[Any],
    target: DucklingTarget,
) -> dict[str, tuple[str, bool]] | None:
    _validate_identifier(DUCKLAKE_ALIAS)
    _validate_identifier("posthog")
    _validate_identifier(target.events_table)
    try:
        rows = conn.execute(f"DESCRIBE {DUCKLAKE_ALIAS}.posthog.{target.events_table}").fetchall()
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        return None
    if not rows:
        raise DuckLakeTableLayoutError(
            f"Could not read schema metadata for events table {target.events_table}: DESCRIBE returned no columns."
        )
    columns: dict[str, tuple[str, bool]] = {}
    for row in rows:
        if len(row) < 3:
            raise DuckLakeTableLayoutError(
                f"Could not read schema metadata for events table {target.events_table}: malformed DESCRIBE row."
            )
        columns[str(row[0]).lower()] = (str(row[1]).upper(), str(row[2]).upper() == "YES")
    return columns


def _persons_export_columns(conn: psycopg.Connection[Any], target: DucklingTarget) -> str:
    if not table_exists(conn, DUCKLAKE_ALIAS, "posthog", target.persons_table):
        return PERSONS_COLUMNS
    rows = conn.execute(f"DESCRIBE {DUCKLAKE_ALIAS}.posthog.{target.persons_table}").fetchall()
    version_types = {str(row[1]) for row in rows if row[0] == "person_version"}
    return PERSONS_COLUMNS_SIGNED_VERSION if version_types == {"BIGINT"} else PERSONS_COLUMNS


def _set_table_partitioning(
    conn: psycopg.Connection[Any],
    alias: str,
    table: str,
    partition_expr: str,
    context: AssetExecutionContext,
    team_id: int | None,
) -> bool:
    """Set partitioning on a DuckLake table.

    This operation is idempotent - calling it multiple times with the same
    partition expression is safe and will succeed.

    Args:
        conn: psycopg connection to the org's duckgres server.
        alias: Catalog alias.
        table: Table name (must be alphanumeric/underscore only).
        partition_expr: Partition expression (e.g., "year(timestamp), month(timestamp), day(timestamp)").
        context: Dagster asset execution context.
        team_id: Team ID for logging.

    Returns:
        True if partitioning was set successfully, False if it failed.
    """
    _validate_identifier(alias)
    _validate_identifier(table)

    context.log.info(f"Setting partitioning on {table} table...")
    try:
        conn.execute(f"ALTER TABLE {alias}.posthog.{table} SET PARTITIONED BY ({partition_expr})")
        context.log.info(f"Successfully set partitioning on {table} table")
        logger.info(
            "duckling_table_partitioning_set",
            team_id=team_id,
            table=table,
            partition_expr=partition_expr,
        )
        return True
    except Exception as exc:
        context.log.warning(f"Failed to set partitioning on {table} table: {exc}")
        logger.warning(
            "duckling_table_partitioning_failed",
            team_id=team_id,
            table=table,
            partition_expr=partition_expr,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return False


def ensure_events_table_exists(
    context: AssetExecutionContext,
    target: DucklingTarget,
    conn: psycopg.Connection[Any],
    *,
    table_ddl: str = EVENTS_TABLE_DDL,
) -> bool:
    """Create the events table in the duckling's DuckLake catalog if it doesn't exist.

    Also ensures partitioning is set on the table (idempotent operation).

    Returns True if the table was created, False if it already existed.

    Note: This function is safe to call concurrently - CREATE TABLE IF NOT EXISTS
    is idempotent and handles race conditions gracefully. Partitioning is also
    idempotent - calling SET PARTITIONED BY multiple times with the same keys succeeds.
    """
    alias = DUCKLAKE_ALIAS
    table = target.events_table

    if table_exists(conn, alias, "posthog", table):
        context.log.info("Events table already exists in duckling catalog")
        # Ensure partitioning is set even on existing tables (idempotent)
        _set_table_partitioning(
            conn,
            alias,
            table,
            "year(timestamp), month(timestamp), day(timestamp)",
            context,
            target.team_id,
        )
        return False

    context.log.info("Creating posthog schema if it doesn't exist...")
    conn.execute(f"CREATE SCHEMA IF NOT EXISTS {alias}.posthog")

    context.log.info("Creating events table in duckling catalog...")
    conn.execute(table_ddl.format(catalog=alias, table=table))
    context.log.info("Successfully created events table")

    # Set partitioning by year/month/day for efficient querying
    _set_table_partitioning(
        conn,
        alias,
        table,
        "year(timestamp), month(timestamp), day(timestamp)",
        context,
        target.team_id,
    )

    logger.info(
        "duckling_events_table_created",
        team_id=target.team_id,
        bucket=target.bucket,
    )
    return True


def ensure_persons_table_exists(
    context: AssetExecutionContext,
    target: DucklingTarget,
    conn: psycopg.Connection[Any],
) -> bool:
    """Create the persons table in the duckling's DuckLake catalog if it doesn't exist.

    Also ensures partitioning is set on the table (idempotent operation).

    Returns True if the table was created, False if it already existed.

    Note: This function is safe to call concurrently - CREATE TABLE IF NOT EXISTS
    is idempotent and handles race conditions gracefully. Partitioning is also
    idempotent - calling SET PARTITIONED BY multiple times with the same keys succeeds.
    """
    alias = DUCKLAKE_ALIAS
    table = target.persons_table

    if table_exists(conn, alias, "posthog", table):
        context.log.info("Persons table already exists in duckling catalog")
        # Ensure partitioning is set even on existing tables (idempotent)
        _set_table_partitioning(
            conn,
            alias,
            table,
            "year(_timestamp), month(_timestamp)",
            context,
            target.team_id,
        )
        return False

    context.log.info("Creating posthog schema if it doesn't exist...")
    conn.execute(f"CREATE SCHEMA IF NOT EXISTS {alias}.posthog")

    context.log.info("Creating persons table in duckling catalog...")
    conn.execute(PERSONS_TABLE_DDL.format(catalog=alias, table=table))
    context.log.info("Successfully created persons table")

    # Set partitioning by year/month of _timestamp for efficient querying
    _set_table_partitioning(
        conn,
        alias,
        table,
        "year(_timestamp), month(_timestamp)",
        context,
        target.team_id,
    )

    logger.info(
        "duckling_persons_table_created",
        team_id=target.team_id,
        bucket=target.bucket,
    )
    return True


def validate_duckling_schema(
    context: AssetExecutionContext,
    target: DucklingTarget,
    conn: psycopg.Connection[Any],
    *,
    expected_columns: Collection[str] = EXPECTED_DUCKLAKE_EVENTS_COLUMNS,
    required_column_types: Mapping[str, tuple[str, bool]] | None = None,
) -> None:
    """Validate that the duckling's events table schema matches our export columns.

    This pre-flight check ensures we don't waste time exporting data that can't
    be registered with DuckLake due to schema mismatches.
    """
    alias = DUCKLAKE_ALIAS

    with conn.cursor() as cur:
        cur.execute(f"DESCRIBE {alias}.posthog.{target.events_table}")
        rows = cur.fetchall()
    ducklake_columns = {str(row[0]).lower() for row in rows}
    ducklake_column_types = {
        str(row[0]).lower(): (str(row[1]).upper(), str(row[2]).upper() == "YES") for row in rows if len(row) >= 3
    }

    required_types = required_column_types or {}
    missing_required = sorted(set(required_types) - ducklake_columns)
    if missing_required:
        raise DuckLakeTableLayoutError(
            f"Duckling events table {target.events_table} is missing columns required for "
            f"events_export_source_inserted_at: {missing_required}. Add them to the destination "
            "events table before enabling the export."
        )
    mismatched_required = {
        column: (ducklake_column_types.get(column), expected)
        for column, expected in required_types.items()
        if ducklake_column_types.get(column) != expected
    }
    if mismatched_required:
        raise DuckLakeTableLayoutError(
            f"Duckling events table {target.events_table} has the wrong type or nullability for columns required "
            f"for events_export_source_inserted_at: {mismatched_required}. Expected (type, nullable) "
            f"{dict(required_types)}. Alter the destination events table before enabling the export."
        )

    if required_types:
        # Read DuckLake's own column metadata rather than information_schema, which does not expose
        # initial defaults. This is a check, not a lock: destination schema upgrades must be serialized
        # with in-flight backfills so an upgrade cannot commit between this read and registration.
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.column_name, c.initial_default
                FROM __ducklake_metadata_ducklake.ducklake_column c
                JOIN __ducklake_metadata_ducklake.ducklake_table t
                  ON t.table_id = c.table_id AND t.end_snapshot IS NULL
                JOIN __ducklake_metadata_ducklake.ducklake_schema s
                  ON s.schema_id = t.schema_id AND s.end_snapshot IS NULL
                WHERE s.schema_name = %s
                  AND t.table_name = %s
                  AND c.end_snapshot IS NULL
                  AND c.parent_column IS NULL
                """,
                ("posthog", target.events_table),
            )
            initial_defaults = {str(row[0]).lower(): row[1] for row in cur.fetchall()}
        missing_metadata = sorted(set(required_types) - set(initial_defaults))
        if missing_metadata:
            raise DuckLakeTableLayoutError(
                f"Duckling events table {target.events_table} has no DuckLake column metadata for columns required "
                f"for events_export_source_inserted_at: {missing_metadata}. Cannot verify their initial defaults."
            )
        non_null_initial_defaults = {
            column: initial_defaults[column] for column in required_types if initial_defaults[column] is not None
        }
        if non_null_initial_defaults:
            raise DuckLakeTableLayoutError(
                f"Duckling events table {target.events_table} has a non-NULL initial default for columns required "
                f"for events_export_source_inserted_at: {non_null_initial_defaults}. DuckLake fills fields absent "
                "from previously registered v1 files with the initial default, so legacy rows would look like v2 "
                "rows. Recreate the columns without DEFAULT before enabling the export."
            )

    missing_in_ducklake = set(expected_columns) - ducklake_columns
    if missing_in_ducklake:
        context.log.warning(
            f"Duckling events table is missing columns that we export: {missing_in_ducklake}. "
            "These columns will be added automatically by ducklake_add_data_files if the table "
            "supports schema evolution."
        )
        logger.warning(
            "duckling_schema_mismatch",
            team_id=target.team_id,
            missing_columns=list(missing_in_ducklake),
        )

    extra_in_ducklake = ducklake_columns - set(expected_columns)
    if extra_in_ducklake:
        context.log.info(f"Duckling has additional columns not in our export: {extra_in_ducklake}")

    context.log.info(
        f"Schema validation passed. Duckling has {len(ducklake_columns)} columns, "
        f"we export {len(expected_columns)} columns."
    )
    logger.info(
        "duckling_schema_validation_passed",
        team_id=target.team_id,
        ducklake_columns=len(ducklake_columns),
        export_columns=len(expected_columns),
    )


def _v1_replacement_on_upgraded_table_error(target: DucklingTarget, columns: Collection[str]) -> ValueError:
    return ValueError(
        f"Refusing to replace rows in {target.events_table} with a v1 export: the table has {sorted(columns)}, "
        "so it can contain v2 rows written while this run replaces dates. "
        "Rerun after the schema upgrade so the export includes inserted_at and the marker."
    )


def _assert_v1_events_replacement_on_v1_table(
    target: DucklingTarget,
    conn: psycopg.Connection[Any],
) -> None:
    alias = DUCKLAKE_ALIAS
    try:
        rows = conn.execute(f"DESCRIBE {alias}.posthog.{target.events_table}").fetchall()
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        return
    columns = {str(row[0]).lower() for row in rows}
    present = EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS & columns
    if present:
        raise _v1_replacement_on_upgraded_table_error(target, present)


def _v1_events_replacement_guard(
    export_source_inserted_at: bool,
    target: DucklingTarget,
    conn: psycopg.Connection[Any],
) -> Callable[[], None] | None:
    # This re-checks the schema before every destructive replacement, drop, and replay/retry, but it is
    # a check, not a lock. A schema upgrade that commits between the check and the write can still race
    # it, so destination schema upgrades must be serialized with in-flight v1 backfills. A derived v2
    # export replaces the slice from source, so legacy NULL-marker rows in that slice are intentionally
    # replaced; table metadata does not assert that existing rows are deletion-eligible v2 rows.
    if export_source_inserted_at:
        return None
    return functools.partial(_assert_v1_events_replacement_on_v1_table, target, conn)


def _drop_events_table_for_backfill(
    export_source_inserted_at: bool,
    target: DucklingTarget,
    conn: psycopg.Connection[Any],
) -> None:
    # delete_tables is explicit destructive configuration. The derived schema chooses the recreated
    # columns; dropping the table removes legacy rows by that request, not because table metadata
    # proved those rows deletion-eligible.
    before_drop = _v1_events_replacement_guard(export_source_inserted_at, target, conn)
    if before_drop is not None:
        before_drop()
    conn.execute(f"DROP TABLE IF EXISTS {DUCKLAKE_ALIAS}.posthog.{target.events_table}")


def _check_v1_events_replacement(
    config: DucklingBackfillConfig,
    export_source_inserted_at: bool,
    session: _DuckgresSession,
    target: DucklingTarget,
) -> None:
    if export_source_inserted_at or not (config.cleanup_existing_partition_data or config.delete_tables):
        return
    session.run(
        "check v1 replacement on v1 table",
        lambda c: _assert_v1_events_replacement_on_v1_table(target, c),
    )


def _assert_trino_v1_events_replacement_is_on_v1_table(
    catalog: DuckLakeBackfillCatalog | HoglakeBackfillCatalog,
    target: DucklingTarget,
) -> None:
    present = catalog.present_columns(target.events_table, EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS)
    if present:
        raise _v1_replacement_on_upgraded_table_error(target, present)


def _active_trino_ducklake_snapshot(
    catalog: DuckLakeBackfillCatalog,
    target: DucklingTarget,
) -> tuple[int, int, int, int]:
    try:
        snapshot = catalog.current_snapshot(target.events_table)
    except Exception as error:
        raise DuckLakeTableLayoutError(
            f"Cannot verify the active Truffle catalog snapshot for DuckLake table {target.events_table}: {error}. "
            "Refusing to rely on native DuckLake metadata for events_export_source_inserted_at."
        ) from error
    if snapshot is None:
        raise DuckLakeTableLayoutError(
            f"Cannot verify the active Truffle catalog snapshot for DuckLake table {target.events_table}: "
            "the catalog returned no current snapshot. Refusing to rely on native DuckLake metadata for "
            "events_export_source_inserted_at."
        )
    return snapshot


def _validate_trino_ducklake_catalog_identity(
    cur: Any,
    target: DucklingTarget,
    *,
    existing_table: bool,
    active_snapshot: tuple[int, int, int, int] | None,
) -> None:
    cur.execute("SELECT value FROM public.ducklake_metadata WHERE key = 'data_path' AND scope IS NULL")
    data_path_rows = cur.fetchall()
    expected_data_path = f"s3://{target.bucket}/"
    if len(data_path_rows) != 1 or str(data_path_rows[0][0]) != expected_data_path:
        actual_data_path = str(data_path_rows[0][0]) if data_path_rows else None
        raise DuckLakeTableLayoutError(
            f"Cannot verify the organization's native DuckLake catalog for events_export_source_inserted_at: "
            f"its data_path is {actual_data_path!r}, not {expected_data_path!r} for the active warehouse. "
            "Point catalog_* at the active Truffle catalog before enabling this export."
        )
    cur.execute(
        "SELECT snapshot_id, schema_version, next_catalog_id, next_file_id "
        "FROM public.ducklake_snapshot ORDER BY snapshot_id DESC LIMIT 1"
    )
    snapshot_rows = cur.fetchall()
    if len(snapshot_rows) != 1 or len(snapshot_rows[0]) < 4:
        raise DuckLakeTableLayoutError(
            "Cannot verify the organization's native DuckLake catalog snapshot for "
            "events_export_source_inserted_at: the catalog has no readable current snapshot. "
            "Point catalog_* at the active Truffle catalog before enabling this export."
        )
    native_snapshot = tuple(int(value) for value in snapshot_rows[0][:4])
    if not existing_table:
        return
    if active_snapshot is None:
        raise DuckLakeTableLayoutError(
            f"Cannot verify the active Truffle catalog snapshot for DuckLake table {target.events_table}: "
            "no active snapshot was read. Refusing to rely on native DuckLake metadata for "
            "events_export_source_inserted_at."
        )
    if tuple(int(value) for value in active_snapshot) != native_snapshot:
        raise DuckLakeTableLayoutError(
            f"DuckLake table {target.events_table} is not at the same snapshot in the active Truffle catalog "
            f"({tuple(active_snapshot)}) and the organization's native catalog metadata connection "
            f"({native_snapshot}). Refusing to rely on native initial defaults for events_export_source_inserted_at."
        )


def _validate_trino_ducklake_events_initial_defaults(
    target: DucklingTarget,
    *,
    existing_table: bool = True,
    active_snapshot: tuple[int, int, int, int] | None = None,
) -> None:
    """Check DuckLake's authoritative metadata for NULL initial defaults on the v2 events columns.

    The Truffle DuckLake catalog does not expose DuckLake initial defaults through information_schema,
    so read the DuckLake metadata tables directly through the organization's catalog connection. The
    native connection must point at the same warehouse data path and current snapshot as the active
    Truffle catalog, because a stale metadata database can hold a same-named table with different
    initial defaults. This check runs for every v2 events export on Truffle-backed DuckLake,
    including a new table, so missing metadata access fails before creating a table that the next
    run cannot validate. A new table with metadata access available has no existing defaults and is
    created without defaults. A missing or unreadable catalog connection blocks the export instead
    of inferring NULL defaults from information_schema. This check runs before export and is not a
    lock: destination schema upgrades must be serialized with in-flight backfills so an upgrade
    cannot commit between this read and registration.
    """
    try:
        conn = _open_catalog_conn(target)
    except RuntimeError as error:
        if existing_table:
            message = (
                f"DuckLake table {target.events_table} has columns required for events_export_source_inserted_at, "
                "but the organization's DuckgresServer has no catalog_* connection to verify their initial defaults. "
                "Populate catalog_host, catalog_port, catalog_database, catalog_username, and catalog_password before "
                "enabling this export on an existing table."
            )
        else:
            message = (
                f"Cannot create DuckLake table {target.events_table} for events_export_source_inserted_at because "
                "the organization's DuckgresServer has no catalog_* connection to verify the new table's initial "
                "defaults. Populate catalog_host, catalog_port, catalog_database, catalog_username, and "
                "catalog_password before enabling this export on a new table."
            )
        raise DuckLakeTableLayoutError(message) from error
    with closing(conn) as conn:
        with conn.cursor() as cur:
            _validate_trino_ducklake_catalog_identity(
                cur,
                target,
                existing_table=existing_table,
                active_snapshot=active_snapshot,
            )
            cur.execute(
                """
                SELECT c.column_name, c.initial_default
                FROM public.ducklake_table t
                JOIN public.ducklake_schema s
                  ON s.schema_id = t.schema_id AND s.end_snapshot IS NULL
                LEFT JOIN public.ducklake_column c
                  ON c.table_id = t.table_id
                 AND c.end_snapshot IS NULL
                 AND c.parent_column IS NULL
                WHERE s.schema_name = %s
                  AND t.table_name = %s
                  AND t.end_snapshot IS NULL
                """,
                ("posthog", target.events_table),
            )
            rows = cur.fetchall()
    if not rows:
        if existing_table:
            raise DuckLakeTableLayoutError(
                f"DuckLake table {target.events_table} has no column metadata for columns required for "
                f"events_export_source_inserted_at: {sorted(EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS)}. "
                "Cannot verify their initial defaults."
            )
        return
    if not existing_table:
        raise DuckLakeTableLayoutError(
            f"DuckLake table {target.events_table} exists in the organization's native catalog metadata "
            "connection but not in the active Truffle catalog. Refusing to rely on native initial defaults "
            "for events_export_source_inserted_at."
        )
    initial_defaults = {str(row[0]).lower(): row[1] for row in rows if row[0] is not None}
    missing_metadata = sorted(EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS - set(initial_defaults))
    if missing_metadata:
        raise DuckLakeTableLayoutError(
            f"DuckLake table {target.events_table} has no column metadata for columns required for "
            f"events_export_source_inserted_at: {missing_metadata}. Cannot verify their initial defaults."
        )
    non_null_initial_defaults = {
        column: initial_defaults[column]
        for column in EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS
        if initial_defaults[column] is not None
    }
    if non_null_initial_defaults:
        raise DuckLakeTableLayoutError(
            f"DuckLake table {target.events_table} has a non-NULL initial default for columns required for "
            f"events_export_source_inserted_at: {non_null_initial_defaults}. DuckLake fills fields absent from "
            "previously registered v1 files with the initial default, so legacy rows would look like v2 rows. "
            "Recreate the columns without DEFAULT before enabling the export."
        )


def validate_duckling_persons_schema(
    context: AssetExecutionContext,
    target: DucklingTarget,
    conn: psycopg.Connection[Any],
) -> None:
    """Validate that the duckling's persons table schema matches our export columns."""
    alias = DUCKLAKE_ALIAS

    with conn.cursor() as cur:
        cur.execute(f"DESCRIBE {alias}.posthog.{target.persons_table}")
        ducklake_columns = {row[0] for row in cur.fetchall()}

    missing_in_ducklake = EXPECTED_DUCKLAKE_PERSONS_COLUMNS - ducklake_columns
    if missing_in_ducklake:
        context.log.warning(
            f"Duckling persons table is missing columns that we export: {missing_in_ducklake}. "
            "These columns will be added automatically by ducklake_add_data_files if the table "
            "supports schema evolution."
        )
        logger.warning(
            "duckling_persons_schema_mismatch",
            team_id=target.team_id,
            missing_columns=list(missing_in_ducklake),
        )

    extra_in_ducklake = ducklake_columns - EXPECTED_DUCKLAKE_PERSONS_COLUMNS
    if extra_in_ducklake:
        context.log.info(f"Duckling persons has additional columns not in our export: {extra_in_ducklake}")

    context.log.info(
        f"Persons schema validation passed. Duckling has {len(ducklake_columns)} columns, "
        f"we export {len(EXPECTED_DUCKLAKE_PERSONS_COLUMNS)} columns."
    )
    logger.info(
        "duckling_persons_schema_validation_passed",
        team_id=target.team_id,
        ducklake_columns=len(ducklake_columns),
        export_columns=len(EXPECTED_DUCKLAKE_PERSONS_COLUMNS),
    )


def _compute_fanout(row_count: int, target_rows_per_file: int, max_fanout: int) -> int:
    """Pick how many Parquet files to split an export into.

    Sizes the fan-out to the export's actual volume: one file per ~target_rows_per_file
    rows, clamped to [1, max_fanout]. A near-empty export collapses to a single file; a
    tens-of-millions-of-rows day spreads across many right-sized files.

    Pure arithmetic — no ClickHouse I/O, so no retry decorator (the count that feeds it
    is retried in _estimate_export_row_count).

    Fails closed to a single file on an empty export or a non-positive config (these are
    user-tunable, so a 0 target must not divide-by-zero the backfill).
    """
    if row_count <= 0 or target_rows_per_file <= 0 or max_fanout <= 0:
        return 1
    return max(1, min(math.ceil(row_count / target_rows_per_file), max_fanout))


@retry(
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    wait=wait_exponential(multiplier=1, min=4, max=60),
    retry=retry_if_exception_type((ClickHouseError, OSError, TimeoutError)),
    reraise=True,
)
def _estimate_export_row_count(client: Client, count_sql: str, settings: dict[str, Any]) -> int:
    """Cheap row-count estimate used to size the export fan-out.

    `count()` over a team-day reads only the primary-key marks (team_id is the leading
    key), so it does not scan the wide event/person columns the export itself streams.
    Retried like the export itself — it's the only other ClickHouse call on the path, and
    a transient failure here shouldn't fail the whole partition before the INSERT runs.
    """
    result = client.execute(count_sql, settings=settings)
    return int(result[0][0]) if result and result[0] else 0


@retry(
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    wait=wait_exponential(multiplier=1, min=4, max=60),
    retry=retry_if_exception_type((ClickHouseError, OSError, TimeoutError)),
    reraise=True,
)
def _execute_export_with_retry(
    client: Client,
    export_sql: str,
    settings: dict[str, Any],
    info: str,
) -> int | None:
    """Execute export SQL with retry logic for transient failures.

    Returns the number of rows that ClickHouse reports it wrote, or None when the client reports none.
    """
    try:
        client.execute(export_sql, settings=settings)
        progress = getattr(getattr(client, "last_query", None), "progress", None)
        return int(progress.written_rows) if progress is not None else None
    except Exception as e:
        logger.warning(
            "duckling_export_retry",
            info=info,
            error=str(e),
            error_type=type(e).__name__,
        )
        raise


def delete_events_partition_data(
    context: AssetExecutionContext,
    target: DucklingTarget,
    team_id: int,
    partition_date: datetime,
    conn: psycopg.Connection[Any],
    *,
    before_delete: Callable[[], None] | None = None,
) -> int:
    """Delete existing events data for a specific team_id and date from DuckLake.

    Enables idempotent re-processing of partitions by removing existing data
    before registering new files. This removes every row in the team/day slice
    regardless of _source_inserted_at_version: backfill replacement rebuilds the
    slice from source, so legacy NULL-marker rows are intentionally replaced too.

    In autocommit mode, DuckLake transaction conflicts are retried server-side by duckgres
    (server/transient.go retryOnConflict, max 5 attempts with jitter). Inside an explicit
    transaction, the caller replays the whole operation on SQLSTATE 40001. Connection
    retries live in the caller — this helper operates on a connection it doesn't own.

    Returns the number of rows deleted.
    """
    alias = DUCKLAKE_ALIAS
    date_str = partition_date.strftime("%Y-%m-%d")

    # Range predicate enables DuckLake partition pruning.
    # The table is partitioned by year(timestamp), month(timestamp), day(timestamp).
    # A half-open range [start_of_day, start_of_next_day) allows DuckDB to prune
    # to a single day's partition instead of scanning all data files.
    next_date_str = (partition_date + timedelta(days=1)).strftime("%Y-%m-%d")
    delete_sql = f"""
    DELETE FROM {alias}.posthog.{target.events_table}
    WHERE team_id = %s
      AND timestamp >= %s
      AND timestamp < %s
    """

    try:
        if before_delete is not None:
            before_delete()
        with conn.cursor() as cur:
            cur.execute(delete_sql, (team_id, date_str, next_date_str))
            deleted_count = cur.rowcount if cur.rowcount != -1 else 0

        if deleted_count > 0:
            context.log.info(f"Deleted {deleted_count} existing events for team_id={team_id}, date={date_str}")
            logger.info(
                "duckling_events_partition_deleted",
                team_id=team_id,
                date=date_str,
                deleted_count=deleted_count,
            )
        return deleted_count

    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        context.log.debug(f"Events table doesn't exist yet, nothing to delete for team_id={team_id}, date={date_str}")
        return 0
    except Exception as exc:
        # A worker/connection drop here is transparently retried by the caller
        # (_DuckgresSession.run reconnects + replays), so don't emit a loud
        # ERROR/_failed log + false alert for a failure that will recover — let it
        # propagate quietly. Only a genuine failure gets the loud log.
        if not (_connection_dropped(exc) or _is_serialization_failure(exc)):
            context.log.exception(f"Failed to delete events for team_id={team_id}, date={date_str}")
            logger.exception(
                "duckling_events_delete_failed",
                team_id=team_id,
                date=date_str,
            )
        raise


def delete_persons_partition_data(
    context: AssetExecutionContext,
    target: DucklingTarget,
    team_id: int,
    partition_date: datetime | None,
    conn: psycopg.Connection[Any],
) -> int:
    """Delete existing persons data for a specific team_id (and optionally date) from DuckLake.

    For full exports (partition_date=None), deletes all persons for the team.
    For daily exports, deletes persons modified on that date.

    DuckLake transaction conflicts are retried server-side by duckgres. Connection
    retries live in the caller — this helper operates on a connection it doesn't own.

    Returns the number of rows deleted.
    """
    alias = DUCKLAKE_ALIAS
    date_label = partition_date.strftime("%Y-%m-%d") if partition_date else "full"

    delete_params: tuple[Any, ...]
    if partition_date is None:
        delete_sql = f"""
        DELETE FROM {alias}.posthog.{target.persons_table}
        WHERE team_id = %s
        """
        delete_params = (team_id,)
    else:
        date_str = partition_date.strftime("%Y-%m-%d")
        next_date_str = (partition_date + timedelta(days=1)).strftime("%Y-%m-%d")
        delete_sql = f"""
        DELETE FROM {alias}.posthog.{target.persons_table}
        WHERE team_id = %s
          AND _timestamp >= %s
          AND _timestamp < %s
        """
        delete_params = (team_id, date_str, next_date_str)

    try:
        if partition_date is None:
            context.log.info(f"Deleting all existing persons for team_id={team_id}")
        with conn.cursor() as cur:
            cur.execute(delete_sql, delete_params)
            deleted_count = cur.rowcount if cur.rowcount != -1 else 0

        if deleted_count > 0:
            context.log.info(f"Deleted {deleted_count} existing persons for team_id={team_id}, date={date_label}")
            logger.info(
                "duckling_persons_partition_deleted",
                team_id=team_id,
                date=date_label,
                deleted_count=deleted_count,
            )
        return deleted_count

    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        context.log.debug(f"Persons table doesn't exist yet, nothing to delete for team_id={team_id}")
        return 0
    except Exception as exc:
        # Connection drops are retried by the caller (_DuckgresSession.run); only
        # log loudly for genuine failures so a recovered drop doesn't false-alert.
        if not _connection_dropped(exc):
            context.log.exception(f"Failed to delete persons for team_id={team_id}, date={date_label}")
            logger.exception(
                "duckling_persons_delete_failed",
                team_id=team_id,
                date=date_label,
            )
        raise


def _events_source_table_for_parts(client: Client, table: str) -> tuple[str, str, str | None]:
    _validate_identifier(table)
    rows = client.execute(
        "SELECT currentDatabase(), engine, engine_full FROM system.tables "
        "WHERE database = currentDatabase() AND name = %(table)s",
        {"table": table},
    )
    if not rows:
        raise ValueError(f"Cannot export source inserted_at: ClickHouse table {table} does not exist.")
    current_database, engine, engine_full = rows[0]
    if engine == "Distributed":
        match = re.search(
            r"Distributed\(\s*'([^']+)'\s*,\s*'([^']+)'\s*,\s*'([^']+)'",
            str(engine_full),
        )
        if match is None:
            raise ValueError(
                f"Cannot verify source inserted_at provenance: could not read the shards of Distributed table {table}."
            )
        cluster, database, data_table = match.groups()
        return str(database), str(data_table), str(cluster)
    return str(current_database), table, None


def _validate_events_source_inserted_at_provenance(client: Client, *, table: str = "events") -> None:
    database, data_table, cluster = _events_source_table_for_parts(client, table)
    params: dict[str, Any] = {"database": database, "table": data_table}
    parts_columns = "hostName(), name, level, partition_id, min_block_number, max_block_number"
    if cluster is not None:
        params["cluster"] = cluster
        parts_query = (
            f"SELECT {parts_columns} FROM clusterAllReplicas(%(cluster)s, system.parts) "
            "WHERE database = %(database)s AND table = %(table)s AND active"
        )
        stored_query = (
            "SELECT hostName(), name FROM clusterAllReplicas(%(cluster)s, system.parts_columns) "
            "WHERE database = %(database)s AND table = %(table)s AND active AND column = 'inserted_at'"
        )
    else:
        parts_query = (
            f"SELECT {parts_columns} FROM system.parts WHERE database = %(database)s AND table = %(table)s AND active"
        )
        stored_query = (
            "SELECT hostName(), name FROM system.parts_columns "
            "WHERE database = %(database)s AND table = %(table)s AND active AND column = 'inserted_at'"
        )
    part_rows = client.execute(parts_query, params)
    stored_rows = client.execute(stored_query, params)
    parts: dict[tuple[str, str], int] = {}
    rewritten: set[tuple[str, str]] = set()
    for host, name, level, partition_id, min_block, max_block in part_rows:
        key = (str(host), str(name))
        part_level = int(level)
        parts[key] = part_level
        expected_name = f"{partition_id}_{int(min_block)}_{int(max_block)}_{part_level}"
        if str(name) != expected_name:
            rewritten.add(key)
    stored_parts = {(str(host), str(name)) for host, name in stored_rows}
    missing = sorted(set(parts) - stored_parts)
    merged = sorted(key for key, level in parts.items() if level > 0)
    if not missing and not merged and not rewritten:
        return
    reasons = []
    if missing:
        reasons.append(f"{len(missing)} active part(s) do not store inserted_at")
    if merged:
        reasons.append(f"{len(merged)} active part(s) were produced by a merge")
    if rewritten:
        reasons.append(f"{len(rewritten)} active part(s) were rewritten by a mutation")
    raise ValueError(
        f"Cannot export source inserted_at from ClickHouse table {table}: {', '.join(reasons)}. "
        "ClickHouse fills a column missing from a part from its current DEFAULT and can persist that synthesized value "
        "during a merge or mutation, so a synthesized ingestion time cannot be distinguished from a stored one. "
        "Refusing to write unproven inserted_at values with the version 1 marker."
    )


def _assert_events_source_inserted_at_provenance(cluster: ClickhouseCluster) -> None:
    cluster.any_host_by_role(
        fn=_validate_events_source_inserted_at_provenance,
        workload=Workload.OFFLINE if is_cloud() else Workload.DEFAULT,
        node_role=NodeRole.DATA,
    ).result()


def export_events_to_duckling_s3(
    context: AssetExecutionContext,
    client: Client,
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    team_id: int,
    date: datetime,
    run_id: str,
    settings: dict[str, Any],
    columns: str = EVENTS_COLUMNS,
    uses_source_inserted_at: bool = False,
) -> str | HoglakeExport | None:
    """Export events for a team/date to the duckling's S3 bucket.

    The day is fanned out across a volume-sized number of Parquet files via ClickHouse
    PARTITION BY rather than one giant per-day object (see _compute_fanout).

    ClickHouse uses its EC2 instance role for S3 access. The duckling bucket policy
    explicitly allows the ClickHouse EC2 role, so no explicit credentials are needed.

    Returns:
        S3 glob matching every file this run produced for the day, or None if dry_run.
    """
    row_group_buffer_fanout_limit = _events_row_group_buffer_fanout_limit(config)
    configured_max_fanout = max(1, config.max_s3_file_fanout)
    effective_max_fanout = min(configured_max_fanout, row_group_buffer_fanout_limit)

    year = date.strftime("%Y")
    month = date.strftime("%m")
    day = date.strftime("%d")
    date_str = date.strftime("%Y-%m-%d")

    if target.backend == "hoglake":
        day_dir = hoglake_export_directory(target, "events", date)
    else:
        day_dir = f"{BACKFILL_EVENTS_S3_PREFIX}/{team_id}/year={year}/month={month}/day={day}"

    # {_partition_id} is substituted by ClickHouse per PARTITION BY bucket, so one
    # INSERT emits {run_id}_0.parquet … {run_id}_{N-1}.parquet. The run_id prefix
    # keeps each run's files isolated: a re-run writes a fresh set, and registration
    # globs only this run's files (see register_files_with_duckling), so a replay can
    # never re-register a prior run's objects. Prior runs' physical files are left in
    # place — they're orphaned from the catalog by the DELETE-before-register step and
    # are harmless; deleting registered S3 files would corrupt the catalog.
    partition_path = f"{day_dir}/{run_id}_{{_partition_id}}.parquet"
    file_glob = f"{day_dir}/{run_id}_*.parquet"

    # ClickHouse needs HTTPS URL format for cross-account S3 access
    s3_url = get_s3_url_for_clickhouse(target.bucket, target.bucket_region, partition_path)

    # S3 glob with scheme that registration enumerates to find every produced file
    s3_glob = f"s3://{target.bucket}/{file_glob}"

    # The hoglake day partition is a UTC day, so the filter names the zone instead of relying on the server's.
    day_expression = "toDate(timestamp, 'UTC')" if target.backend == "hoglake" else "toDate(timestamp)"
    where_clause = f"team_id = {team_id} AND {day_expression} = '{date_str}'"

    # Event rows are wide (large properties/person_properties JSON). With PARTITION BY,
    # writer memory includes one row-group staging buffer per active bucket, so the byte
    # target also derives an automatic fan-out limit. ClickHouse's 100 GiB ceiling covers
    # encoding and other query memory beyond that nominal baseline.
    export_settings = settings.copy()
    export_settings.update(PARQUET_WRITER_SETTINGS)
    export_settings["output_format_parquet_row_group_size_bytes"] = config.events_parquet_row_group_size_bytes
    export_settings["max_memory_usage"] = 100 * 1024 * 1024 * 1024  # 100GB, matching the full-persons export

    info = f"team_id={team_id}, date={date_str}"

    if config.dry_run:
        context.log.info(
            f"[DRY RUN] Would estimate row count for {info} and fan the export across up to "
            f"{effective_max_fanout} files (~{config.target_rows_per_file} rows/file) to {s3_glob}"
        )
        return None

    if uses_source_inserted_at:
        _validate_events_source_inserted_at_provenance(client)

    # Size the fan-out to this team-day's actual volume.
    row_count = _estimate_export_row_count(client, f"SELECT count() FROM events WHERE {where_clause}", settings)
    configured_fanout = _compute_fanout(row_count, config.target_rows_per_file, configured_max_fanout)
    fanout = min(configured_fanout, row_group_buffer_fanout_limit)

    if fanout < configured_fanout:
        context.log.info(
            f"Limiting events export fan-out from {configured_fanout} to {fanout} writers "
            "to fit the nominal row-group buffer budget"
        )

    # ClickHouse uses its EC2 instance role - no credentials needed
    # The duckling bucket policy allows the ClickHouse EC2 role
    export_sql = f"""
    INSERT INTO FUNCTION s3(
        '{s3_url}',
        'Parquet'
    )
    PARTITION BY toString(cityHash64(distinct_id) % {fanout})
    SELECT
        {columns}
    FROM events
    WHERE {where_clause}
    SETTINGS s3_truncate_on_insert=1, use_hive_partitioning=0
    """

    context.log.info(f"Exporting events for {info} ({row_count} rows → {fanout} file(s)) to {s3_glob}")
    logger.info(
        "duckling_export_start",
        team_id=team_id,
        date=date_str,
        s3_glob=s3_glob,
        row_count=row_count,
        fanout=fanout,
        configured_fanout=configured_fanout,
        configured_max_fanout=configured_max_fanout,
        row_group_buffer_fanout_limit=row_group_buffer_fanout_limit,
        effective_max_fanout=effective_max_fanout,
        row_group_target_bytes=config.events_parquet_row_group_size_bytes,
        nominal_row_group_buffer_bytes=fanout * config.events_parquet_row_group_size_bytes,
    )

    try:
        written_rows = _execute_export_with_retry(client, export_sql, export_settings, info)
        context.log.info(f"Successfully exported events for {info}")
        logger.info("duckling_export_success", team_id=team_id, date=date_str)
        return _export_result(target, s3_glob, written_rows)
    except Exception:
        context.log.exception(f"Failed to export events for {info} after {MAX_RETRY_ATTEMPTS} attempts")
        logger.exception("duckling_export_failed", team_id=team_id, date=date_str)
        raise


def _glob_run_files(conn: psycopg.Connection[Any], s3_glob: str) -> list[str]:
    """Enumerate the Parquet files a fanned-out export produced for one run.

    The export writes a variable (and possibly empty) number of files — one per
    non-empty PARTITION BY bucket — so registration discovers them by globbing the
    run's output rather than predicting names. The glob is run-scoped, so it never
    returns a prior run's objects.

    A zero-event team-day is normal in a historical backfill: ClickHouse writes no
    Parquet for an empty partition, so the glob matches nothing. duckgres returns
    that empty glob as a command-complete with no result set (rather than an empty
    row set), which psycopg surfaces as "the last operation didn't produce a result"
    when the rows are fetched — catch that and treat it as "no files".
    """
    with conn.cursor() as cur:
        cur.execute("SELECT file FROM glob(%s) ORDER BY file", (s3_glob,))
        try:
            rows = cur.fetchall()
        except psycopg.ProgrammingError as exc:
            if "didn't produce a result" in str(exc):
                return []
            raise
        return [row[0] for row in rows]


# ---------------------------------------------------------------------------
# DuckLake ducklake_file_partition_value post-write fix-up
# ---------------------------------------------------------------------------
# Workaround for a DuckLake bug in ducklake_add_data_files(): when a partition
# spec applies multiple transforms to one source column (events: year/month/day
# on `timestamp`; persons: year/month on `_timestamp`), every ducklake_file_partition_value row lands at
# the HIGHEST partition_key_index instead of being spread across the spec's
# columns. Tier-3 compaction then fails with "Files have different hive
# partition path", and partition pruning silently misses files.
#
# Bug writeup: see PR #67168 (the workaround landing this fix-up).
# Buggy code:  ducklake src/functions/ducklake_add_data_files.cpp — see the
#              `field_partition_key_map` map keyed bare `field_id.index` and
#              the loop in `MapPartitionColumns` (line numbers will rot).
#
# Failure semantics: this fix-up raises RuntimeError on any inconsistency
# (catalog unreachable, spec drift, post-condition fail). _DuckgresSession.run
# only retries _connection_dropped exceptions, so a ducklake_file_partition_value failure is terminal
# for the partition — Dagster asset-level retry recovers, not the duckgres
# replay loop. Failures are convergent if retried because DELETE-then-INSERT
# of the same paths produces the same end state.

_DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENV_VAR = "DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENABLED"

# Catalog Postgres connect timeout. NOT shared with DUCKGRES_CONNECT_TIMEOUT —
# duckgres needs minutes for a cold-start worker; plain Postgres connects in
# under a second.
_DUCKLAKE_FILE_PARTITION_VALUE_CATALOG_CONNECT_TIMEOUT = 10

# Bound for the per-batch fix-up: DML + post-condition (the advisory lock
# acquisition is OUTSIDE the txn — see _acquire_*_session_advisory_lock).
_DUCKLAKE_FILE_PARTITION_VALUE_STATEMENT_TIMEOUT = "60s"
# Bound for any single row-lock wait inside the txn (defense in depth — the
# session advisory lock already serializes us against other maintenance ops).
_DUCKLAKE_FILE_PARTITION_VALUE_LOCK_TIMEOUT = "5s"

# pg_try_advisory_lock retry (session-scoped): bounded so a hung maintainer
# can't block a backfill step forever. Sleeps happen OUTSIDE any open txn.
_DUCKLAKE_FILE_PARTITION_VALUE_LOCK_RETRY_ATTEMPTS = 6
_DUCKLAKE_FILE_PARTITION_VALUE_LOCK_RETRY_BASE_SECONDS = 1.0
_DUCKLAKE_FILE_PARTITION_VALUE_LOCK_RETRY_MAX_SECONDS = 8.0

# Per-table partition spec: (partition_key_index, transform name). Transform
# names mirror the hive segment names in the S3 paths produced by the dagster
# exports AND the live catalog (ducklake_partition_column.transform). Asserted
# at runtime against the live catalog before any DML — drift fails loud.
_DUCKLAKE_FILE_PARTITION_VALUE_SPEC: dict[str, tuple[tuple[int, str], ...]] = {
    "events": ((0, "year"), (1, "month"), (2, "day")),
    "persons": ((0, "year"), (1, "month")),
}

# Pre-flight: every registered path must carry the spec's hive segments. Fail
# loud before any catalog DML — a NULL partition_value insert would produce a
# third class of catalog rot worse than the bug itself.
_DUCKLAKE_FILE_PARTITION_VALUE_PATH_REGEXES: dict[str, re.Pattern[str]] = {
    # Persons "full" export writes year=0/month=0 (export_persons_full_to_duckling_s3),
    # so accept any digit width on both tables.
    "events": re.compile(r"/year=\d+/month=\d+/day=\d+/[^/]+\.parquet$"),
    "persons": re.compile(r"/year=\d+/month=\d+/[^/]+\.parquet$"),
}


def _ducklake_file_partition_value_fixup_enabled() -> bool:
    return os.environ.get(_DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENV_VAR, "true").lower() in ("1", "true", "yes", "on")


def _open_catalog_conn(target: DucklingTarget) -> psycopg.Connection[Any]:
    catalog = get_catalog_connection_config(target.organization_id)
    if catalog is None:
        raise RuntimeError(
            f"DuckgresServer with catalog_* fields not found for organization_id={target.organization_id}; "
            f"set {_DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENV_VAR}=false to skip the "
            f"ducklake_file_partition_value fix-up (loses bug coverage)."
        )
    return psycopg.connect(
        host=catalog.host,
        port=catalog.port,
        dbname=catalog.database,
        user=catalog.username,
        password=catalog.password,
        autocommit=False,
        connect_timeout=_DUCKLAKE_FILE_PARTITION_VALUE_CATALOG_CONNECT_TIMEOUT,
    )


def _acquire_ducklake_file_partition_value_session_advisory_lock(conn: Any) -> None:
    # Bounded retry on the session-scoped pg_try_advisory_lock so a stuck
    # maintainer can't hang a backfill step indefinitely (pg_advisory_lock would
    # block forever). Session-scoped — not xact-scoped — so the retry backoffs
    # happen OUTSIDE any open Postgres transaction; sleeping inside an open txn
    # would leave the connection idle-in-transaction, which blocks vacuum and
    # accumulates xid age. Caller must release via the matching `_release_*`
    # helper, and must have set conn.autocommit=True before calling.
    for attempt in range(_DUCKLAKE_FILE_PARTITION_VALUE_LOCK_RETRY_ATTEMPTS):
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtext('millpond-ducklake-maintenance')::bigint)")
            row = cur.fetchone()
        if row is None:
            raise RuntimeError("pg_try_advisory_lock returned no row — Postgres protocol invariant violated")
        if row[0]:
            return
        backoff = min(
            _DUCKLAKE_FILE_PARTITION_VALUE_LOCK_RETRY_MAX_SECONDS,
            _DUCKLAKE_FILE_PARTITION_VALUE_LOCK_RETRY_BASE_SECONDS * (2**attempt),
        )
        time.sleep(backoff * (0.5 + random.random()))
    raise RuntimeError(
        f"ducklake_file_partition_value fix-up: could not acquire millpond-ducklake-maintenance advisory lock "
        f"after {_DUCKLAKE_FILE_PARTITION_VALUE_LOCK_RETRY_ATTEMPTS} attempts"
    )


def _release_ducklake_file_partition_value_session_advisory_lock(conn: Any) -> None:
    # Best-effort: if the connection is already gone, Postgres releases the
    # session-scoped lock on disconnect anyway. Caller must have set
    # conn.autocommit=True before calling so the unlock SELECT doesn't
    # implicitly start a transaction. We deliberately don't read the unlock
    # return value — `false` (didn't hold the lock) would mean the connection
    # is about to drop it anyway via `closing(...)`, so the extra roundtrip
    # is noise.
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext('millpond-ducklake-maintenance')::bigint)")
    except (psycopg.Error, OSError) as exc:
        # Narrowed to the catalog/transport error classes that the unlock SELECT
        # can actually raise. Anything else (programming bug, etc.) propagates.
        logger.warning(
            "duckling_ducklake_file_partition_value_fixup_release_failed",
            error=str(exc),
            error_type=type(exc).__name__,
        )


def _assert_live_spec_matches(
    cur: Any,
    table_kind: Literal["events", "persons"],
    table_name: str,
    table_id: int,
    partition_id: int,
) -> None:
    # The fix-up bakes _DUCKLAKE_FILE_PARTITION_VALUE_SPEC into the SQL it emits. If the live catalog spec
    # drifts (someone runs ALTER ... SET PARTITIONED BY, or a future writer
    # version reshapes things), we'd silently mis-index rows. Cheap one-SELECT
    # defense against that whole class. table_kind ("events"/"persons") keys
    # the spec; table_name is the actual catalog name and may carry a per-team
    # suffix (events_<suffix> / persons_<suffix>) — the spec is the same for
    # every suffix variant since the partition layout doesn't change.
    cur.execute(
        """
        SELECT partition_key_index, transform
        FROM public.ducklake_partition_column
        WHERE partition_id = %s AND table_id = %s
        ORDER BY partition_key_index
        """,
        (partition_id, table_id),
    )
    actual = tuple((int(idx), str(transform)) for idx, transform in cur.fetchall())
    expected = _DUCKLAKE_FILE_PARTITION_VALUE_SPEC[table_kind]
    if actual != expected:
        raise RuntimeError(
            f"ducklake_file_partition_value fix-up: live catalog spec for posthog.{table_name} "
            f"(kind={table_kind}, partition_id={partition_id}) is {actual}; expected {expected}. "
            f"Update _DUCKLAKE_FILE_PARTITION_VALUE_SPEC and redeploy before re-enabling the fix-up."
        )


def _fixup_partition_values_for_added_files(
    context: AssetExecutionContext,
    target: DucklingTarget,
    table_kind: Literal["events", "persons"],
    table_name: str,
    file_paths: list[str],
) -> None:
    # Repair ducklake_file_partition_value rows for files just registered via ducklake_add_data_files().
    # table_kind is the logical kind ("events" or "persons") used to look up the
    # spec + path regex; table_name is the actual catalog table the files were
    # registered into and may carry a per-team suffix (events_<suffix> /
    # persons_<suffix>) per the team's duckgres control-plane row. The dagster
    # registration path writes files for the suffixed table while keeping the
    # S3 prefix (backfill/events/.../) tied to the kind, not the suffix.
    # Raises RuntimeError on any inconsistency; see module-level block for the
    # failure-semantics contract. Convergent and idempotent.
    if not file_paths:
        return

    spec = _DUCKLAKE_FILE_PARTITION_VALUE_SPEC.get(table_kind)
    path_regex = _DUCKLAKE_FILE_PARTITION_VALUE_PATH_REGEXES.get(table_kind)
    if spec is None or path_regex is None:
        raise ValueError(f"_DUCKLAKE_FILE_PARTITION_VALUE_SPEC has no entry for table_kind={table_kind!r}")

    unparseable = [p for p in file_paths if not path_regex.search(p)]
    if unparseable:
        sample = ", ".join(unparseable[:3])
        raise ValueError(
            f"ducklake_file_partition_value fix-up: {len(unparseable)} of {len(file_paths)} "
            f"{table_kind} (in {table_name}) path(s) do not match the expected hive layout (sample: {sample})"
        )

    expected_index_set = [idx for idx, _ in spec]

    # closing(...) actually closes the connection on exit; psycopg3's Connection
    # context manager only commits/rolls back the open txn. We acquire the
    # session advisory lock OUTSIDE the main txn (autocommit=True during
    # acquisition) so retry backoffs don't sit idle-in-transaction; switch to
    # autocommit=False to drive the BEGIN→COMMIT (clean) or BEGIN→ROLLBACK
    # (exception) via the inner `with conn:`; finally, switch back to
    # autocommit=True to release the session lock (best-effort — PG releases
    # it on disconnect anyway, so the `closing(...)` exit is the backstop).
    with closing(_open_catalog_conn(target)) as catalog_conn:
        catalog_conn.autocommit = True
        _acquire_ducklake_file_partition_value_session_advisory_lock(catalog_conn)
        try:
            catalog_conn.autocommit = False
            with catalog_conn, catalog_conn.cursor() as cur:
                # Bound any single statement so a misbehaving server can't hang
                # the step. SET LOCAL is scoped to this txn — no global side effect.
                cur.execute(
                    psql.SQL("SET LOCAL statement_timeout = {}").format(
                        psql.Literal(_DUCKLAKE_FILE_PARTITION_VALUE_STATEMENT_TIMEOUT)
                    )
                )
                cur.execute(
                    psql.SQL("SET LOCAL lock_timeout = {}").format(
                        psql.Literal(_DUCKLAKE_FILE_PARTITION_VALUE_LOCK_TIMEOUT)
                    )
                )

                cur.execute(
                    """
                    SELECT t.table_id, pi.partition_id
                    FROM public.ducklake_table t
                    JOIN public.ducklake_schema s
                      ON s.schema_id = t.schema_id AND s.end_snapshot IS NULL
                    JOIN public.ducklake_partition_info pi
                      ON pi.table_id = t.table_id AND pi.end_snapshot IS NULL
                    WHERE s.schema_name = 'posthog'
                      AND t.table_name = %s
                      AND t.end_snapshot IS NULL
                    """,
                    (table_name,),
                )
                rows = cur.fetchall()
                if len(rows) != 1:
                    raise RuntimeError(
                        f"ducklake_file_partition_value fix-up: expected exactly one live partition_info "
                        f"for posthog.{table_name}, got {len(rows)}"
                    )
                table_id, partition_id = rows[0]

                _assert_live_spec_matches(cur, table_kind, table_name, table_id, partition_id)

                # Single-statement DELETE + INSERT so no reader sees zero ducklake_file_partition_value rows.
                # DELETE is scoped by table_id AND data_file_id (defense in depth).
                # The INSERT runs unconditionally over `to_repair`. Do NOT add a
                # defensive `WHERE EXISTS (... deleted)` or scalar-subquery
                # reference — that filters out target files whose DELETE returned
                # 0 rows (e.g., a file that arrived with no fpv rows at all),
                # leaving them stuck. `deleted` is intentionally unreferenced:
                # per PG docs §7.8.2, data-modifying CTEs in WITH execute exactly
                # once "always to completion, independently of whether the
                # primary query reads all (or indeed any) of their output."
                insert_branches = psql.SQL(" UNION ALL ").join(
                    psql.SQL(
                        "SELECT t.data_file_id, {tid}, {idx}, "
                        "(substring(t.path from {hive_re}))::INT::TEXT "
                        "FROM targets t"
                    ).format(
                        tid=psql.Literal(table_id),
                        idx=psql.Literal(key_index),
                        hive_re=psql.Literal(f"{col_name}=([0-9]+)"),
                    )
                    for key_index, col_name in spec
                )
                stmt = psql.SQL(
                    """
                    WITH targets AS (
                        SELECT data_file_id, path
                        FROM public.ducklake_data_file
                        WHERE table_id = {tid}
                          AND end_snapshot IS NULL
                          AND partition_id = {pid}
                          AND path = ANY(%s)
                    ),
                    deleted AS (
                        DELETE FROM public.ducklake_file_partition_value
                        WHERE table_id = {tid}
                          AND data_file_id IN (SELECT data_file_id FROM targets)
                        RETURNING data_file_id
                    )
                    INSERT INTO public.ducklake_file_partition_value
                        (data_file_id, table_id, partition_key_index, partition_value)
                    {inserts}
                    """
                ).format(
                    tid=psql.Literal(table_id),
                    pid=psql.Literal(partition_id),
                    inserts=insert_branches,
                )
                # file_paths bound via %s (not psql.Literal of a list) so the
                # statement text stays small and statement-cache-friendly even for
                # large batches. Keep file_paths a list — psycopg3 maps list[str]
                # to PG text[]; a tuple would map to a record instead.
                cur.execute(stmt, (list(file_paths),))

                # Post-condition: every file's actual partition_key_index set equals
                # the expected set, and no NULL partition_value rows landed. The
                # set-equality catches the bug pattern (multiple rows at the
                # highest index) that a naive count check would miss.
                cur.execute(
                    psql.SQL(
                        """
                        WITH file_partition_value_state AS (
                            SELECT df.data_file_id,
                                   COALESCE(
                                       array_agg(file_partition_value.partition_key_index
                                                 ORDER BY file_partition_value.partition_key_index)
                                       FILTER (WHERE file_partition_value.partition_key_index IS NOT NULL),
                                       '{{}}'::bigint[]
                                   ) AS indexes,
                                   COUNT(*) FILTER (WHERE file_partition_value.partition_value IS NULL) AS nulls
                            FROM public.ducklake_data_file df
                            LEFT JOIN public.ducklake_file_partition_value file_partition_value
                              ON file_partition_value.data_file_id = df.data_file_id
                             AND file_partition_value.table_id = {tid}
                            WHERE df.table_id = {tid}
                              AND df.end_snapshot IS NULL
                              AND df.path = ANY(%s)
                            GROUP BY df.data_file_id
                        )
                        SELECT
                            COUNT(*) FILTER (WHERE indexes IS DISTINCT FROM %s::bigint[]) AS wrong_indexes,
                            COUNT(*) FILTER (WHERE nulls > 0)                          AS null_values,
                            COUNT(*) AS total
                        FROM file_partition_value_state
                        """
                    ).format(tid=psql.Literal(table_id)),
                    (list(file_paths), expected_index_set),
                )
                post_condition_row = cur.fetchone()
                if post_condition_row is None:
                    raise RuntimeError(
                        "post-condition aggregate returned no row — Postgres protocol invariant violated"
                    )
                wrong_indexes, null_values, total = post_condition_row

                if wrong_indexes != 0 or null_values != 0 or total != len(file_paths):
                    # Raise inside the `with catalog_conn` block so the context
                    # manager rolls back; no explicit rollback needed. logger.error
                    # (not .exception) since we're not inside an except block — no
                    # live exception to capture a traceback from.
                    logger.error(
                        "duckling_ducklake_file_partition_value_fixup_post_condition_failed",
                        table_kind=table_kind,
                        table_name=table_name,
                        organization_id=target.organization_id,
                        team_id=target.team_id,
                        wrong_indexes=wrong_indexes,
                        null_values=null_values,
                        actual_total=total,
                        expected_total=len(file_paths),
                    )
                    raise RuntimeError(
                        f"ducklake_file_partition_value fix-up post-condition failed for {table_name}: "
                        f"wrong_indexes={wrong_indexes}, null_values={null_values}, "
                        f"total={total}, expected_total={len(file_paths)}"
                    )
        finally:
            # Release the session-scoped lock. Skip if the conn has been closed
            # mid-flight (e.g., transport drop during DML) — toggling autocommit
            # on a closed conn raises InterfaceError, which would mask the
            # original exception. PG releases session locks on disconnect
            # anyway, so there's nothing to do.
            if not catalog_conn.closed:
                catalog_conn.autocommit = True
                _release_ducklake_file_partition_value_session_advisory_lock(catalog_conn)

    context.log.info(
        f"ducklake_file_partition_value fix-up: rebuilt partition values for {len(file_paths)} {table_name} file(s)"
    )
    logger.info(
        "duckling_ducklake_file_partition_value_fixup_succeeded",
        table_kind=table_kind,
        table_name=table_name,
        organization_id=target.organization_id,
        team_id=target.team_id,
        files_rewritten=len(file_paths),
    )


def register_files_with_duckling(
    context: AssetExecutionContext,
    target: DucklingTarget,
    s3_glob: str,
    config: DucklingBackfillConfig,
    conn: psycopg.Connection[Any],
    *,
    before_register: Callable[[], None] | None = None,
    transaction: bool = False,
) -> int:
    """Register every Parquet file a fanned-out events export produced.

    A team-day export now emits many files, so this globs the run's output and
    registers each one exactly once. Cross-account S3 access is configured
    server-side on the duckling's duckgres via IRSA, so the DAG only needs a pgwire
    connection.

    DuckLake transaction conflicts are retried server-side by duckgres in autocommit
    mode. An explicit transaction returns SQLSTATE 40001 to `_DuckgresSession.run`,
    which replays the whole operation, including a failure at commit. Connection
    retries live in the caller — this helper operates on a connection it doesn't own.
    Because ducklake_add_data_files APPENDS with no dedup-by-path, the caller must
    have cleared the day's existing rows (DELETE) before calling, so a replay can't
    double-register. `transaction` wraps the clear-and-register sequence in one
    transaction so an upgrade or failure cannot leave the day without its old rows.

    Args:
        context: Dagster asset execution context.
        target: The resolved duckling target (duckgres connection identity + S3 bucket).
        s3_glob: S3 glob matching every file this run produced for the day.
        config: Job configuration.
        conn: psycopg connection to the org's duckgres server.

    Returns:
        Number of files registered (0 if skipped, dry_run, or the day was empty).
    """
    if config.skip_ducklake_registration:
        context.log.info("Skipping DuckLake registration (skip_ducklake_registration=True)")
        return 0

    if config.dry_run:
        context.log.info(
            f"[DRY RUN] Would register files matching {s3_glob} with DuckLake (org {target.organization_id})"
        )
        return 0

    alias = DUCKLAKE_ALIAS

    try:
        files = _glob_run_files(conn, s3_glob)
        if not files:
            context.log.info(f"No files produced for {s3_glob}, nothing to register")
            return 0

        context.log.info(f"Registering {len(files)} file(s) with DuckLake from {s3_glob}")

        def add_files() -> None:
            if before_register is not None:
                before_register()
            for s3_path in files:
                # allow_missing tolerates columns the live ingestion path added to the
                # duckling table via schema evolution but the backfill export doesn't carry.
                # Safe because the export SELECT is a fixed column set — a missing critical
                # column (team_id/uuid/timestamp) would only arise from an export bug, not
                # normal operation, and would surface as NULL-filled rows in downstream reads.
                conn.execute(
                    psql.SQL(
                        "CALL ducklake_add_data_files({}, {}, {}, schema => 'posthog', allow_missing => true)"
                    ).format(
                        psql.Literal(alias),
                        psql.Literal(target.events_table),
                        psql.Literal(s3_path),
                    )
                )

        if transaction:
            with conn.transaction():
                add_files()
        else:
            add_files()

        if _ducklake_file_partition_value_fixup_enabled():
            _fixup_partition_values_for_added_files(context, target, "events", target.events_table, files)
    except Exception as exc:
        # Connection drops and serialization failures are retried by the caller
        # (_DuckgresSession.run); only log loudly for genuine failures so a recovered
        # retry doesn't false-alert.
        if not (_connection_dropped(exc) or _is_serialization_failure(exc)):
            context.log.exception(f"Failed to register files matching {s3_glob}")
            logger.exception(
                "duckling_file_registration_failed",
                s3_glob=s3_glob,
                team_id=target.team_id,
            )
        raise

    context.log.info(f"Successfully registered {len(files)} file(s) from {s3_glob}")
    logger.info(
        "duckling_files_registered",
        s3_glob=s3_glob,
        file_count=len(files),
        team_id=target.team_id,
    )
    return len(files)


def export_persons_to_duckling_s3(
    context: AssetExecutionContext,
    client: Client,
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    team_id: int,
    date: datetime,
    run_id: str,
    settings: dict[str, Any],
    columns: str = PERSONS_COLUMNS,
) -> str | HoglakeExport | None:
    """Export persons for a team/date to the duckling's S3 bucket.

    Exports persons joined with person_distinct_id2 to include distinct_ids.
    Uses _timestamp (Kafka ingestion time) for date filtering since persons
    don't have a natural event timestamp.

    The query uses ReplacingMergeTree deduplication with FINAL to get the
    latest version of each person and distinct_id mapping.

    Returns:
        S3 glob matching every file this run produced, or None if dry_run.
    """
    year = date.strftime("%Y")
    month = date.strftime("%m")
    date_str = date.strftime("%Y-%m-%d")

    if target.backend == "hoglake":
        period_dir = hoglake_export_directory(target, "persons", date)
    else:
        period_dir = f"{BACKFILL_PERSONS_S3_PREFIX}/{team_id}/year={year}/month={month}"
    # Fanned out by PARTITION BY into {run_id}_*.parquet — see export_events_to_duckling_s3
    # for why the run_id prefix keeps replays from re-registering prior files.
    partition_path = f"{period_dir}/{run_id}_{{_partition_id}}.parquet"
    file_glob = f"{period_dir}/{run_id}_*.parquet"
    s3_url = get_s3_url_for_clickhouse(target.bucket, target.bucket_region, partition_path)
    s3_glob = f"s3://{target.bucket}/{file_glob}"

    info = f"team_id={team_id}, date={date_str}"

    if config.dry_run:
        context.log.info(
            f"[DRY RUN] Would estimate row count for persons {info} and fan the export across up to "
            f"{config.max_s3_file_fanout} files (~{config.target_rows_per_file} rows/file) to {s3_glob}"
        )
        return None

    # Size the fan-out from a cheap proxy: persons modified that day (team_id is the
    # leading primary key). Output rows are these persons' distinct_ids, so this under-counts
    # by the distinct-ids-per-person ratio (~1-2). We can't use the accurate
    # person_distinct_id2 count the full export uses: the daily filter is on person._timestamp
    # (which day a person changed), and person_distinct_id2 has no equivalent per-day column —
    # counting the actual output would mean running the FINAL'd JOIN, i.e. the export itself.
    # The under-count only nudges files slightly above target; persons days are small and the
    # max_s3_file_fanout clamp binds first.
    row_count = _estimate_export_row_count(
        client,
        f"SELECT count() FROM person WHERE team_id = {team_id} AND toDate(_timestamp) = '{date_str}' AND is_deleted = 0",
        settings,
    )
    fanout = _compute_fanout(row_count, config.target_rows_per_file, config.max_s3_file_fanout)

    day_expression = "toDate(p._timestamp, 'UTC')" if target.backend == "hoglake" else "toDate(p._timestamp)"
    # Filter by _timestamp to get persons modified on this date
    export_sql = persons_export_sql(
        s3_url,
        columns,
        team_id,
        partition_by=f"toString(cityHash64(distinct_id) % {fanout})",
        conditions=[f"{day_expression} = '{date_str}'"],
    )

    # Bound per-partition writer memory like the events export (see PARQUET_WRITER_SETTINGS).
    export_settings = PERSONS_JOIN_SETTINGS.copy()
    export_settings.update(settings)
    export_settings.update(PARQUET_WRITER_SETTINGS)

    context.log.info(f"Exporting persons for {info} ({row_count} persons → {fanout} file(s)) to {s3_glob}")
    logger.info(
        "duckling_persons_export_start",
        team_id=team_id,
        date=date_str,
        s3_glob=s3_glob,
        row_count=row_count,
        fanout=fanout,
    )

    try:
        written_rows = _execute_export_with_retry(client, export_sql, export_settings, info)
        context.log.info(f"Successfully exported persons for {info}")
        logger.info("duckling_persons_export_success", team_id=team_id, date=date_str)
        return _export_result(target, s3_glob, written_rows)
    except Exception:
        context.log.exception(f"Failed to export persons for {info} after {MAX_RETRY_ATTEMPTS} attempts")
        logger.exception("duckling_persons_export_failed", team_id=team_id, date=date_str)
        raise


def export_persons_full_to_duckling_s3(
    context: AssetExecutionContext,
    client: Client,
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    team_id: int,
    run_id: str,
    settings: dict[str, Any],
    columns: str = PERSONS_COLUMNS,
) -> str | HoglakeExport | None:
    """Export ALL persons for a team to the duckling's S3 bucket.

    Single FINAL query with no date filtering - much more efficient than
    per-day exports for full backfills. Exports persons joined with
    person_distinct_id2 to include distinct_ids.

    Returns:
        S3 glob matching every file this run produced, or None if dry_run.
    """
    if target.backend == "hoglake":
        period_dir = hoglake_export_directory(target, "persons", None)
    else:
        period_dir = f"{BACKFILL_PERSONS_S3_PREFIX}/{team_id}/year=0/month=0"
    # Fanned out by PARTITION BY into {run_id}_*.parquet — see export_events_to_duckling_s3
    # for why the run_id prefix keeps replays from re-registering prior files.
    partition_path = f"{period_dir}/{run_id}_{{_partition_id}}.parquet"
    file_glob = f"{period_dir}/{run_id}_*.parquet"
    s3_url = get_s3_url_for_clickhouse(target.bucket, target.bucket_region, partition_path)
    s3_glob = f"s3://{target.bucket}/{file_glob}"

    # Join person with person_distinct_id2 to get distinct_ids
    # Use FINAL to handle ReplacingMergeTree deduplication
    # No date filtering - export all persons for the team
    # Full exports need more memory due to FINAL + JOIN on large datasets
    # Also enable external sorting to spill to disk if memory is still exceeded
    full_export_settings = PERSONS_JOIN_SETTINGS.copy()
    full_export_settings.update(settings)
    full_export_settings.update(PARQUET_WRITER_SETTINGS)  # bound per-partition writer memory
    full_export_settings.update(
        {
            "max_memory_usage": 100 * 1024 * 1024 * 1024,  # 100GB for full exports
            "max_bytes_before_external_sort": 50 * 1024 * 1024 * 1024,  # Spill to disk after 50GB
        }
    )

    info = f"team_id={team_id}, full_export"

    if config.dry_run:
        context.log.info(
            f"[DRY RUN] Would estimate row count for persons {info} and fan the export across up to "
            f"{config.max_s3_file_fanout} files (~{config.target_rows_per_file} rows/file) to {s3_glob}"
        )
        return None

    if target.backend == "hoglake":
        return _export_persons_full_in_day_ranges(
            context, client, config, target, run_id, period_dir, full_export_settings, settings, columns
        )

    # Size the fan-out from the team's distinct-id rows (≈ output rows; team_id is the
    # leading primary key). No FINAL — a slight overcount only nudges the file count up.
    row_count = _estimate_export_row_count(
        client,
        f"SELECT count() FROM person_distinct_id2 WHERE team_id = {team_id} AND is_deleted = 0",
        settings,
    )
    fanout = _compute_fanout(row_count, config.target_rows_per_file, config.max_s3_file_fanout)

    export_sql = persons_export_sql(
        s3_url, columns, team_id, partition_by=f"toString(cityHash64(distinct_id) % {fanout})"
    )

    context.log.info(f"Exporting all persons for {info} ({row_count} distinct-ids → {fanout} file(s)) to {s3_glob}")
    logger.info(
        "duckling_persons_full_export_start",
        team_id=team_id,
        s3_glob=s3_glob,
        row_count=row_count,
        fanout=fanout,
    )

    try:
        written_rows = _execute_export_with_retry(client, export_sql, full_export_settings, info)
        context.log.info(f"Successfully exported all persons for {info}")
        logger.info("duckling_persons_full_export_success", team_id=team_id)
        return _export_result(target, s3_glob, written_rows)
    except Exception:
        context.log.exception(f"Failed to export persons (full) for {info} after {MAX_RETRY_ATTEMPTS} attempts")
        logger.exception("duckling_persons_full_export_failed", team_id=team_id)
        raise


def persons_export_sql(
    s3_url: str, columns: str, team_id: int, *, partition_by: str, conditions: Sequence[str] = ()
) -> str:
    """Export the team's persons, one row per distinct id, to `s3_url`.

    FINAL deduplicates the ReplacingMergeTree rows. PARTITION BY sees the output columns of the SELECT, not the
    source aliases.
    """
    extra = "".join(f"\n      AND {condition}" for condition in conditions)
    return f"""
    INSERT INTO FUNCTION s3(
        '{s3_url}',
        'Parquet'
    )
    PARTITION BY {partition_by}
    SELECT
        {columns}
    FROM person AS p FINAL
    INNER JOIN person_distinct_id2 AS pd FINAL ON p.id = pd.person_id AND p.team_id = pd.team_id
    WHERE p.team_id = {team_id}
      AND pd.team_id = {team_id}{extra}
      AND p.is_deleted = 0
      AND pd.is_deleted = 0
    SETTINGS s3_truncate_on_insert=1, use_hive_partitioning=0
    """


def hoglake_persons_full_query_sql(
    s3_url: str, columns: str, team_id: int, query: HoglakeExportQuery, files_per_day: int
) -> str:
    """One query of a full persons export, with one file per UTC day and hash bucket.

    The partition id joins the UTC day and the bucket in one string, because a tuple would put brackets and quotes
    in the file name. PARTITION BY sees the output columns of the SELECT, not the source aliases.
    """
    return persons_export_sql(
        s3_url,
        columns,
        team_id,
        partition_by=(
            f"concat(toString(toDate(_timestamp, 'UTC')), '_', toString(cityHash64(distinct_id) % {files_per_day}))"
        ),
        conditions=hoglake_range_conditions("p._timestamp", query),
    )


def _export_persons_full_in_day_ranges(
    context: AssetExecutionContext,
    client: Client,
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    run_id: str,
    period_dir: str,
    export_settings: dict[str, Any],
    settings: dict[str, Any],
    columns: str,
) -> HoglakeExport:
    """Export all persons of a hoglake team into the same `full` directory, one query per range of days.

    The persons table is partitioned by UTC day of `_timestamp`, and `add_files` refuses a file that spans two days.
    """
    team_id = target.team_id
    days = hoglake_days_with_rows(client, "person", "_timestamp", f"team_id = {team_id} AND is_deleted = 0", settings)
    plan = plan_hoglake_full_export(config, days)
    written_total = 0
    for query in plan.queries:
        partition_path = f"{period_dir}/{run_id}_{query.index:04d}_{{_partition_id}}.parquet"
        s3_url = get_s3_url_for_clickhouse(target.bucket, target.bucket_region, partition_path)
        info = f"team_id={team_id}, full_export, days from {query.start or 'the start'} to {query.end or 'now'}"
        context.log.info(f"Exporting persons for {info} ({query.rows} rows, {plan.files_per_day} file(s) per day)")
        written_rows = _execute_export_with_retry(
            client,
            hoglake_persons_full_query_sql(s3_url, columns, team_id, query, plan.files_per_day),
            export_settings,
            info,
        )
        written_total += _written_or_raise(written_rows, info)
    logger.info("duckling_persons_full_export_success", team_id=team_id, queries=len(plan.queries))
    return HoglakeExport(s3_glob=f"s3://{target.bucket}/{period_dir}/{run_id}_*.parquet", rows=written_total)


def register_persons_files_with_duckling(
    context: AssetExecutionContext,
    target: DucklingTarget,
    s3_glob: str,
    config: DucklingBackfillConfig,
    conn: psycopg.Connection[Any],
) -> int:
    """Register every Parquet file a fanned-out persons export produced.

    Globs the run's output and registers each file exactly once. The caller must
    have cleared the existing rows (DELETE) first so a replay can't double-register.

    DuckLake transaction conflicts are retried server-side by duckgres. Connection
    retries live in the caller — this helper operates on a connection it doesn't own.

    Returns:
        Number of files registered (0 if skipped, dry_run, or the export was empty).
    """
    if config.skip_ducklake_registration:
        context.log.info("Skipping DuckLake registration (skip_ducklake_registration=True)")
        return 0

    if config.dry_run:
        context.log.info(
            f"[DRY RUN] Would register files matching {s3_glob} with DuckLake (org {target.organization_id})"
        )
        return 0

    alias = DUCKLAKE_ALIAS

    try:
        files = _glob_run_files(conn, s3_glob)
        if not files:
            context.log.info(f"No persons files produced for {s3_glob}, nothing to register")
            return 0

        context.log.info(f"Registering {len(files)} persons file(s) with DuckLake from {s3_glob}")
        for s3_path in files:
            # See the events registration site for the allow_missing rationale.
            conn.execute(
                psql.SQL("CALL ducklake_add_data_files({}, {}, {}, schema => 'posthog', allow_missing => true)").format(
                    psql.Literal(alias),
                    psql.Literal(target.persons_table),
                    psql.Literal(s3_path),
                )
            )

        if _ducklake_file_partition_value_fixup_enabled():
            _fixup_partition_values_for_added_files(context, target, "persons", target.persons_table, files)
    except Exception as exc:
        # Connection drops are retried by the caller (_DuckgresSession.run); only
        # log loudly for genuine failures so a recovered drop doesn't false-alert.
        if not _connection_dropped(exc):
            context.log.exception(f"Failed to register persons files matching {s3_glob}")
            logger.exception(
                "duckling_persons_file_registration_failed",
                s3_glob=s3_glob,
                team_id=target.team_id,
            )
        raise

    context.log.info(f"Successfully registered {len(files)} persons file(s) from {s3_glob}")
    logger.info(
        "duckling_persons_files_registered",
        s3_glob=s3_glob,
        file_count=len(files),
        team_id=target.team_id,
    )
    return len(files)


def _merged_clickhouse_settings(context: AssetExecutionContext, config: DucklingBackfillConfig) -> dict[str, Any]:
    merged_settings = DEFAULT_CLICKHOUSE_SETTINGS.copy()
    merged_settings.update(settings_with_log_comment(context))
    if config.clickhouse_settings:
        merged_settings.update(config.clickhouse_settings)
        context.log.info(f"Using custom ClickHouse settings: {config.clickhouse_settings}")
    return merged_settings


@retry(
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    wait=wait_exponential(multiplier=1, min=4, max=60),
    retry=retry_if_exception_type((ClickHouseError, OSError, TimeoutError)),
    reraise=True,
)
def list_exported_files(client: Client, target: DucklingTarget, s3_glob: str, settings: dict[str, Any]) -> list[str]:
    """List the files an export wrote, for the Trino path to register them.

    ClickHouse wrote the files, and the duckling bucket policy lets it list them. The export globs have their
    wildcard in the file name only, so every listed file name joins the directory of the glob.
    """
    bucket_prefix = f"s3://{target.bucket}/"
    if not s3_glob.startswith(bucket_prefix):
        raise ValueError(f"Export glob {s3_glob} is outside the bucket {target.bucket}")
    directory, _, pattern = s3_glob.removeprefix(bucket_prefix).rpartition("/")
    url = get_s3_url_for_clickhouse(target.bucket, target.bucket_region, f"{directory}/{pattern}")
    # The One format reads no file contents, so the query only lists the objects. An export of no rows writes no
    # files, so its glob must list none, whatever a profile or a Launchpad override sets.
    rows = client.execute(
        f"SELECT _file FROM s3({escape_clickhouse_string(url)}, 'One') ORDER BY _file",
        settings={**settings, "s3_throw_on_zero_files_match": 0},
    )
    return [f"{bucket_prefix}{directory}/{row[0]}" for row in rows]


class _ExportUnderPrefix(Protocol):
    def __call__(self, *, client: Client, run_id: str) -> str | HoglakeExport | None: ...


@frozen
class TrinoExport:
    """One export that the Trino path registers in one DuckLake snapshot, or one hoglake commit.

    `export` writes the files under the given file prefix and returns their S3 glob.
    """

    label: str
    replacement: DuckLakeDayReplacement | DuckLakeTableReplacement
    export: _ExportUnderPrefix


@frozen
class TrinoBackfillResult:
    partitions_exported: int
    files_registered: int


@frozen
class HoglakeRegistrationLocation:
    """The directory that `add_files` lists for one export, and the file-name prefix it keeps."""

    directory: str
    file_prefix: str


def _hoglake_registration_location(s3_glob: str) -> HoglakeRegistrationLocation:
    directory, _, pattern = s3_glob.rpartition("/")
    if not pattern.endswith("*.parquet"):
        raise ValueError(f"Export glob {s3_glob} does not end in a file prefix and *.parquet")
    return HoglakeRegistrationLocation(directory=f"{directory}/", file_prefix=pattern.removesuffix("*.parquet"))


def _describe_export(exported: list[str] | HoglakeExport) -> str:
    return exported.s3_glob if isinstance(exported, HoglakeExport) else f"{len(exported)} file(s)"


BackfillCatalogConnector = Callable[[], AbstractContextManager[DuckLakeBackfillCatalog | HoglakeBackfillCatalog]]


def _no_replacement_guard(_catalog: DuckLakeBackfillCatalog | HoglakeBackfillCatalog) -> None:
    return


def _backfill_catalog_connector(config: DucklingBackfillConfig, target: DucklingTarget) -> BackfillCatalogConnector:
    # A connection per use, because an export can outlive the Trino service credential, which cannot be renewed.
    connect = connect_hoglake_backfill_catalog if target.backend == "hoglake" else connect_backfill_catalog
    return functools.partial(connect, target.organization_id, canary=config.use_trino_canary, team_id=target.team_id)


def _export_and_list(
    client: Client,
    *,
    item: TrinoExport,
    prefix: str,
    tags: DagsterTags,
    target: DucklingTarget,
    settings: dict[str, Any],
) -> list[str] | None:
    with tags_context(kind="dagster", dagster=tags):
        s3_glob = export_glob(item.export(client=client, run_id=prefix))
        return None if s3_glob is None else list_exported_files(client, target, s3_glob, settings)


def _export_for_hoglake(
    client: Client,
    *,
    item: TrinoExport,
    prefix: str,
    tags: DagsterTags,
    target: DucklingTarget,
    settings: dict[str, Any],
) -> HoglakeExport | None:
    with tags_context(kind="dagster", dagster=tags):
        result = item.export(client=client, run_id=prefix)
    if result is not None and not isinstance(result, HoglakeExport):
        raise ValueError(f"The hoglake export of {item.label} did not report the rows it wrote")
    return result


def _register_hoglake_export(
    context: AssetExecutionContext,
    catalog: HoglakeBackfillCatalog,
    target: DucklingTarget,
    *,
    table: str,
    column_types: Mapping[str, str],
    label: str,
    exported: HoglakeExport,
    import_id: str,
    replacement: DuckLakeDayReplacement | DuckLakeTableReplacement | None,
    rebuild: bool,
    before_replace: Callable[[], None] | None = None,
) -> int:
    location = _hoglake_registration_location(exported.s3_glob)
    if rebuild:
        catalog.replace_table(table, column_types, before_replace=before_replace)
    added = catalog.register_export(
        table,
        location=location.directory,
        file_prefix=location.file_prefix,
        import_id=import_id,
        expected_rows=exported.rows,
        replacement=replacement,
        before_replace=before_replace,
    )
    context.log.info(f"Registered {added} file(s) for {label} in {table} through hoglake")
    logger.info(
        "duckling_hoglake_files_registered", team_id=target.team_id, table=table, partition=label, file_count=added
    )
    return added


def backfill_through_trino(
    context: AssetExecutionContext,
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    *,
    table: str,
    column_types: Mapping[str, str],
    exports: Sequence[TrinoExport],
    settings: dict[str, Any],
    required_nullable_columns: Collection[str] = (),
    replacement_guard: Callable[[DuckLakeBackfillCatalog | HoglakeBackfillCatalog], None] = _no_replacement_guard,
    after_ensure_table: Callable[[DuckLakeBackfillCatalog | HoglakeBackfillCatalog], None] | None = None,
) -> TrinoBackfillResult:
    """Export each item from ClickHouse and register its files through Trino instead of duckgres.

    One add_files call adds the files of an export and removes the rows they replace in the same snapshot. A retried
    call with the same import id is a no-op, so this path needs no delete-then-register replay. A run that skips
    registration still writes the Trino types, because add_files can register only those files later.

    For a hoglake warehouse, add_files lists the files itself, so ClickHouse lists nothing, and a call without files
    still ends the day that it replaces.

    `replacement_guard` re-runs before every replacement attempt and retry. It is a check, not a lock: a
    schema upgrade that commits between the check and the statement can still race it, so destination
    schema upgrades must be serialized with in-flight v1 backfills.

    `after_ensure_table` runs after the catalog table exists and before any export, so a caller can verify
    metadata that must be visible through a separate connection.
    """
    run_id = context.run.run_id[:16]
    cluster = _get_cluster()
    tags = dagster_tags(context)
    workload = Workload.OFFLINE if is_cloud() else Workload.DEFAULT
    partitions_exported = 0
    files_registered = 0
    register = not (config.dry_run or config.skip_ducklake_registration)
    through_hoglake = target.backend == "hoglake"
    if config.rebuild_mismatched_table and config.skip_schema_validation:
        raise ValueError(
            "rebuild_mismatched_table needs the schema validation, because the validation finds the mismatch"
        )
    # Only a run that replaces the whole table loses nothing when it rebuilds the table, so only such a run may
    # replace a table whose types differ from the export, and only when the caller asked for it.
    replaces_table = (
        config.rebuild_mismatched_table
        and config.cleanup_existing_partition_data
        and bool(exports)
        and all(isinstance(item.replacement, DuckLakeTableReplacement) for item in exports)
    )
    rebuild = False
    connect = _backfill_catalog_connector(config, target)
    export = _export_for_hoglake if through_hoglake else _export_and_list

    if register:
        with connect() as catalog:
            replacement_guard(catalog)
            try:
                catalog.ensure_table(
                    table,
                    column_types,
                    drop_first=config.delete_tables,
                    create_if_missing=config.create_tables_if_missing,
                    validate=not config.skip_schema_validation,
                    required_nullable_columns=required_nullable_columns,
                    before_drop=functools.partial(replacement_guard, catalog),
                )
            except DuckLakeTableLayoutError:
                if not replaces_table:
                    raise
                rebuild = True
                context.log.warning(
                    f"{table} does not have the column types of the export, so this run rebuilds it before it "
                    "registers files"
                )
            if after_ensure_table is not None:
                after_ensure_table(catalog)
    for item in exports:
        # A new prefix for every export, because an export under an earlier prefix would overwrite files that
        # DuckLake already registered with their row counts and statistics.
        prefix = f"{run_id}_{secrets.token_hex(4)}"
        exported = cluster.any_host_by_role(
            fn=functools.partial(export, item=item, prefix=prefix, tags=tags, target=target, settings=settings),
            workload=workload,
            node_role=NodeRole.DATA,
        ).result()
        if exported is None:
            continue
        partitions_exported += 1
        replacement = item.replacement if config.cleanup_existing_partition_data else None
        if not register:
            context.log.info(f"Exported {_describe_export(exported)} for {item.label} without registering it")
            continue
        if isinstance(exported, HoglakeExport):
            with connect() as catalog:
                files_registered += _register_hoglake_export(
                    context,
                    cast(HoglakeBackfillCatalog, catalog),
                    target,
                    table=table,
                    column_types=column_types,
                    label=item.label,
                    exported=exported,
                    import_id=prefix,
                    replacement=replacement,
                    rebuild=rebuild,
                    before_replace=functools.partial(replacement_guard, catalog) if replacement is not None else None,
                )
            rebuild = False
            continue
        files = exported
        # An export can outlive the Trino service credential, which cannot be renewed after it expires.
        with connect() as catalog:
            ducklake_catalog = cast(DuckLakeBackfillCatalog, catalog)
            before_replace = functools.partial(replacement_guard, ducklake_catalog) if replacement is not None else None
            if rebuild:
                # The rebuild waits until the export finished, to keep the window with an empty table short. A file
                # count that add_files refuses fails here, before the rebuild empties the table.
                ducklake_catalog.validate_file_count(files)
                ducklake_catalog.replace_table(
                    table, column_types, before_replace=functools.partial(replacement_guard, ducklake_catalog)
                )
                rebuild = False
            if files:
                ducklake_catalog.register_files(
                    table,
                    files,
                    import_id=prefix,
                    replacement=replacement,
                    before_replace=before_replace,
                )
                files_registered += len(files)
            elif replacement is not None:
                ducklake_catalog.delete_rows(table, replacement, before_replace=before_replace)
        context.log.info(f"Registered {len(files)} file(s) for {item.label} in {table} through Trino")
        logger.info(
            "duckling_trino_files_registered",
            team_id=target.team_id,
            table=table,
            partition=item.label,
            file_count=len(files),
        )
    return TrinoBackfillResult(partitions_exported=partitions_exported, files_registered=files_registered)


@asset(
    partitions_def=duckling_events_partitions_def,
    name="duckling_events_backfill",
    tags={"owner": JobOwners.TEAM_MANAGED_WAREHOUSE.value, **EVENTS_CONCURRENCY_TAG},
)
def duckling_events_backfill(context: AssetExecutionContext, config: DucklingBackfillConfig) -> None:
    team_id, dates = parse_partition_key_dates(context.partition_key)
    if config.dry_run:
        _run_duckling_events_backfill(context, config)
        return

    mode = "monthly" if len(dates) > 1 else "daily"
    run_id = context.run.run_id
    record_backfill_started(
        team_id=team_id,
        dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
        partition_key=context.partition_key,
        run_id=run_id,
    )
    with track_duckling_backfill(
        team_id=team_id,
        dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
        mode=mode,
    ):
        try:
            _run_duckling_events_backfill(context, config)
        except Exception as error:
            record_backfill_finished(
                team_id=team_id,
                dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
                partition_key=context.partition_key,
                run_id=run_id,
                error=error,
            )
            raise

        record_backfill_finished(
            team_id=team_id,
            dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
            partition_key=context.partition_key,
            run_id=run_id,
        )


def _report_events_backfill(
    context: AssetExecutionContext,
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    dates: list[datetime],
    *,
    days_exported: int,
    files_registered: int,
) -> None:
    team_id = target.team_id
    context.add_output_metadata(
        {
            "team_id": team_id,
            "partition_key": context.partition_key,
            "dates_processed": len(dates),
            "days_exported": days_exported,
            "files_registered": files_registered,
            "bucket": target.bucket,
        }
    )
    if not config.dry_run:
        record_duckling_backfill_workload(
            team_id=team_id,
            dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
            mode="monthly" if len(dates) > 1 else "daily",
            files_registered=files_registered,
            partitions_exported=days_exported,
        )

    context.log.info(
        f"Completed duckling backfill for team_id={team_id}: "
        f"{days_exported}/{len(dates)} days exported, {files_registered} files registered"
    )
    logger.info(
        "duckling_backfill_complete",
        team_id=team_id,
        dates_processed=len(dates),
        days_exported=days_exported,
        files_registered=files_registered,
    )


@frozen
class _EventsExportSchema:
    uses_source_inserted_at: bool
    columns: str
    expected_columns: Collection[str]
    required_column_types: Mapping[str, tuple[str, bool]] | None
    required_nullable_columns: Collection[str]
    table_ddl: str
    trino_columns: str
    trino_column_types: Mapping[str, str]


def _check_events_source_inserted_at_provenance(
    schema: _EventsExportSchema,
    config: DucklingBackfillConfig,
    cluster: ClickhouseCluster | None = None,
) -> None:
    if schema.uses_source_inserted_at and not config.dry_run:
        _assert_events_source_inserted_at_provenance(cluster or _get_cluster())


def _check_events_export_schema_options(
    config: DucklingBackfillConfig,
    *,
    use_source_inserted_at: bool,
) -> None:
    if not use_source_inserted_at:
        return
    if config.skip_schema_validation:
        raise ValueError(
            "events_export_source_inserted_at requires schema validation, because the destination events table "
            "must already have inserted_at and _source_inserted_at_version with the expected types and nullability"
        )
    if config.skip_ducklake_registration:
        raise ValueError(
            "events_export_source_inserted_at requires schema validation, so it cannot run with "
            "skip_ducklake_registration: the destination events table must be checked before any export"
        )


def _events_export_schema(use_source_inserted_at: bool) -> _EventsExportSchema:
    if use_source_inserted_at:
        return _EventsExportSchema(
            uses_source_inserted_at=True,
            columns=EVENTS_COLUMNS_V2,
            expected_columns=EXPECTED_DUCKLAKE_EVENTS_COLUMNS_V2,
            required_column_types=EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMN_TYPES,
            required_nullable_columns=EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS,
            table_ddl=EVENTS_TABLE_DDL_V2,
            trino_columns=EVENTS_TRINO_COLUMNS_V2,
            trino_column_types=EVENTS_TRINO_COLUMN_TYPES_V2,
        )
    return _EventsExportSchema(
        uses_source_inserted_at=False,
        columns=EVENTS_COLUMNS,
        expected_columns=EXPECTED_DUCKLAKE_EVENTS_COLUMNS,
        required_column_types=None,
        required_nullable_columns=frozenset(),
        table_ddl=EVENTS_TABLE_DDL,
        trino_columns=EVENTS_TRINO_COLUMNS,
        trino_column_types=EVENTS_TRINO_COLUMN_TYPES,
    )


def _events_export_schema_for_destination(
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    existing_columns: Mapping[str, tuple[str, bool]] | None,
    *,
    expected_required_types: Mapping[str, tuple[str, bool]],
) -> _EventsExportSchema:
    """Choose the export columns from destination metadata before exporting.

    Existing tables with both validated nullable source columns derive v2, legacy tables without
    either derive v1, and partial or invalid upgrades fail closed. Missing tables use the explicit
    new-table opt-in. This check is not a lock: destination schema upgrades must be serialized with
    in-flight runs so a v1 export cannot register after an upgrade or initial-default change.
    """
    if existing_columns is None:
        _check_events_export_schema_options(config, use_source_inserted_at=config.events_export_source_inserted_at)
        return _events_export_schema(config.events_export_source_inserted_at)
    existing_columns = {name.lower(): value for name, value in existing_columns.items()}
    present = EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS & set(existing_columns)
    missing = EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS - present
    if present and missing:
        raise DuckLakeTableLayoutError(
            f"Duckling events table {target.events_table} has a partial events_export_source_inserted_at schema: "
            f"missing columns required for events_export_source_inserted_at: {sorted(missing)}. Add both nullable "
            "columns before exporting."
        )
    if present:
        mismatched = {
            column: (existing_columns[column], expected_required_types[column])
            for column in sorted(present)
            if existing_columns[column] != expected_required_types[column]
        }
        if mismatched:
            raise DuckLakeTableLayoutError(
                f"Duckling events table {target.events_table} has the wrong type or nullability for columns "
                f"required for events_export_source_inserted_at: {mismatched}. Expected (type, nullable) "
                f"{dict(expected_required_types)}. Alter the destination events table before exporting."
            )
        _check_events_export_schema_options(config, use_source_inserted_at=True)
        return _events_export_schema(True)
    if config.events_export_source_inserted_at:
        raise DuckLakeTableLayoutError(
            f"Duckling events table {target.events_table} is missing columns required for "
            f"events_export_source_inserted_at: {sorted(EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS)}. Add them to "
            "the destination events table before enabling the export; the opt-in only creates new tables."
        )
    return _events_export_schema(False)


def _backfill_events_through_trino(
    context: AssetExecutionContext, config: DucklingBackfillConfig, target: DucklingTarget, dates: list[datetime]
) -> None:
    after_ensure_table: Callable[[DuckLakeBackfillCatalog | HoglakeBackfillCatalog], None] | None = None
    if config.dry_run or config.skip_ducklake_registration:
        _check_events_export_schema_options(config, use_source_inserted_at=config.events_export_source_inserted_at)
        schema = _events_export_schema(config.events_export_source_inserted_at)
    else:
        connect = _backfill_catalog_connector(config, target)
        with connect() as catalog:
            existing_columns = catalog.column_metadata(target.events_table)
            schema = _events_export_schema_for_destination(
                config,
                target,
                existing_columns or None,
                expected_required_types=EVENTS_TRINO_SOURCE_INSERTED_AT_REQUIRED_COLUMN_TYPES,
            )
            active_snapshot = None
            if schema.uses_source_inserted_at and target.backend != "hoglake" and existing_columns:
                active_snapshot = _active_trino_ducklake_snapshot(cast(DuckLakeBackfillCatalog, catalog), target)
        if schema.uses_source_inserted_at and target.backend != "hoglake":
            _validate_trino_ducklake_events_initial_defaults(
                target,
                existing_table=bool(existing_columns),
                active_snapshot=active_snapshot,
            )
            if not existing_columns:

                def validate_after_ensure_table(
                    catalog: DuckLakeBackfillCatalog | HoglakeBackfillCatalog,
                ) -> None:
                    snapshot = _active_trino_ducklake_snapshot(cast(DuckLakeBackfillCatalog, catalog), target)
                    _validate_trino_ducklake_events_initial_defaults(
                        target,
                        existing_table=True,
                        active_snapshot=snapshot,
                    )

                after_ensure_table = validate_after_ensure_table
    _check_events_source_inserted_at_provenance(schema, config)
    trino_settings = {**_merged_clickhouse_settings(context, config), **TRINO_EXPORT_SETTINGS}
    replacement_guard = (
        functools.partial(_assert_trino_v1_events_replacement_is_on_v1_table, target=target)
        if not schema.uses_source_inserted_at and (config.cleanup_existing_partition_data or config.delete_tables)
        else _no_replacement_guard
    )
    result = backfill_through_trino(
        context,
        config,
        target,
        table=target.events_table,
        column_types=schema.trino_column_types,
        settings=trino_settings,
        required_nullable_columns=schema.required_nullable_columns,
        replacement_guard=replacement_guard,
        after_ensure_table=after_ensure_table,
        exports=[
            TrinoExport(
                label=partition_date.strftime("%Y-%m-%d"),
                replacement=DuckLakeDayReplacement(column="timestamp", day=partition_date.date()),
                export=functools.partial(
                    export_events_to_duckling_s3,
                    context=context,
                    config=config,
                    target=target,
                    team_id=target.team_id,
                    date=partition_date,
                    settings=trino_settings,
                    columns=schema.trino_columns,
                    uses_source_inserted_at=schema.uses_source_inserted_at,
                ),
            )
            for partition_date in dates
        ],
    )
    _report_events_backfill(
        context,
        config,
        target,
        dates,
        days_exported=result.partitions_exported,
        files_registered=result.files_registered,
    )


def _run_duckling_events_backfill(context: AssetExecutionContext, config: DucklingBackfillConfig) -> None:
    """Backfill events from ClickHouse to a customer's duckling.

    Supports both daily (YYYY-MM-DD) and monthly (YYYY-MM) partition keys.
    For monthly partitions, processes all days in the month.

    This asset:
    1. Parses the partition key to get team_id and date(s)
    2. Resolves the duckling target — DuckgresServer connection + derived S3 bucket
    3. Creates the events table if it doesn't exist (optional, enabled by default)
    4. Validates the duckling's schema compatibility (optional)
    5. For each date in the partition:
       a. Deletes existing DuckLake data for this partition (idempotent re-processing)
       b. Exports events to the duckling's S3 bucket (ClickHouse EC2 role has bucket access)
       c. Registers the Parquet file with the duckling's DuckLake catalog (via cross-account role)
    """
    _events_row_group_buffer_fanout_limit(config)
    _check_events_export_schema_options(config, use_source_inserted_at=config.events_export_source_inserted_at)

    team_id, dates = parse_partition_key_dates(context.partition_key)
    # 16 hex chars (64 bits): the file prefix that scopes each run's glob. The exactly-once
    # guarantee is the ranged DELETE, not prefix uniqueness, but a wider prefix makes a
    # same-day re-run sharing a prefix (→ globbing a prior run's orphans) effectively impossible.
    run_id = context.run.run_id[:16]

    context.log.info(f"Starting duckling backfill for team_id={team_id}, dates={len(dates)} day(s)")
    logger.info(
        "duckling_backfill_start",
        team_id=team_id,
        date_count=len(dates),
        run_id=run_id,
    )

    # Resolve the duckling target: org id (team → org) drives both the connection and the
    # S3 bucket (the control plane is the authoritative source of the bucket name).
    target = _resolve_duckling_target(team_id)

    context.log.info(f"Backfill ready for team_id={team_id}: org={target.organization_id}, bucket={target.bucket}")

    registration = _open_ducklake_registration(
        context, config, target, dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS
    )
    if registration.through_trino:
        _backfill_events_through_trino(context, config, target, dates)
        return
    session = registration.session
    try:
        cluster = _get_cluster()
        if session is not None:
            existing_columns = session.run(
                "read events destination schema",
                lambda c: _duckgres_events_columns(c, target),
            )
            schema = _events_export_schema_for_destination(
                config,
                target,
                existing_columns,
                expected_required_types=EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMN_TYPES,
            )
            _check_events_source_inserted_at_provenance(schema, config, cluster)

            # Delete events table if requested (dangerous - loses all data)
            if config.delete_tables:
                if schema.uses_source_inserted_at and existing_columns:
                    session.run(
                        "validate existing events schema",
                        lambda c: validate_duckling_schema(
                            context,
                            target,
                            c,
                            expected_columns=schema.expected_columns,
                            required_column_types=schema.required_column_types,
                        ),
                    )
                context.log.warning("delete_tables=True: Deleting events table...")
                try:
                    session.run(
                        "drop events table",
                        functools.partial(_drop_events_table_for_backfill, schema.uses_source_inserted_at, target),
                    )
                except Exception:
                    context.log.exception(f"Failed to drop events table for team_id={team_id}")
                    logger.exception(
                        "duckling_events_table_drop_failed",
                        team_id=team_id,
                        bucket=target.bucket,
                    )
                    raise

            # Create events table if it doesn't exist
            if config.create_tables_if_missing:
                context.log.info("Ensuring events table exists in duckling catalog...")
                session.run(
                    "ensure events table",
                    lambda c: ensure_events_table_exists(context, target, c, table_ddl=schema.table_ddl),
                )

            # Validate schema before starting export
            if not config.skip_schema_validation:
                context.log.info("Validating duckling schema compatibility...")
                session.run(
                    "validate events schema",
                    lambda c: validate_duckling_schema(
                        context,
                        target,
                        c,
                        expected_columns=schema.expected_columns,
                        required_column_types=schema.required_column_types,
                    ),
                )

            _check_v1_events_replacement(config, schema.uses_source_inserted_at, session, target)
        else:
            schema = _events_export_schema(config.events_export_source_inserted_at)

        # Prepare ClickHouse settings
        merged_settings = _merged_clickhouse_settings(context, config)

        tags = dagster_tags(context)
        workload = Workload.OFFLINE if is_cloud() else Workload.DEFAULT

        # Process each date in the partition
        days_exported = 0
        total_registered = 0

        for partition_date in dates:
            date_str = partition_date.strftime("%Y-%m-%d")
            context.log.info(f"Processing date {date_str}...")

            def do_export(client: Client, date: datetime = partition_date) -> str | None:
                with tags_context(kind="dagster", dagster=tags):
                    return export_glob(
                        export_events_to_duckling_s3(
                            context=context,
                            client=client,
                            config=config,
                            target=target,
                            team_id=team_id,
                            date=date,
                            run_id=run_id,
                            settings=merged_settings,
                            columns=schema.columns,
                            uses_source_inserted_at=schema.uses_source_inserted_at,
                        )
                    )

            s3_glob = cluster.any_host_by_role(
                fn=do_export,
                workload=workload,
                node_role=NodeRole.DATA,
            ).result()

            # The day's old rows stay in place through the export. The replacement delete
            # and file registration share one transaction, so an upgrade or failure leaves
            # the old rows in place rather than an empty day.
            if s3_glob:
                days_exported += 1
                if session is not None:

                    def register_events_files(
                        conn: psycopg.Connection[Any],
                        glob: str = s3_glob,
                        date: datetime = partition_date,
                    ) -> int:
                        # Idempotent replay unit: ducklake_add_data_files APPENDS with no
                        # dedup-by-path, so if a prior attempt committed some registrations
                        # but the worker died before the client saw the ack, re-clear the
                        # day's range first (idempotent DELETE) then re-add all of this run's
                        # files — the net state is exactly this run's file set for the day,
                        # wherever the prior attempt died.
                        before_replace = (
                            _v1_events_replacement_guard(schema.uses_source_inserted_at, target, conn)
                            if config.cleanup_existing_partition_data
                            else None
                        )

                        def clear_partition() -> None:
                            if before_replace is not None:
                                before_replace()
                            delete_events_partition_data(context, target, team_id, date, conn=conn)

                        registered = register_files_with_duckling(
                            context,
                            target,
                            glob,
                            config,
                            conn,
                            before_register=clear_partition if config.cleanup_existing_partition_data else None,
                            transaction=config.cleanup_existing_partition_data,
                        )
                        if registered == 0 and config.cleanup_existing_partition_data:
                            delete_events_partition_data(
                                context,
                                target,
                                team_id,
                                date,
                                conn=conn,
                                before_delete=before_replace,
                            )
                        return registered

                    total_registered += session.run(
                        f"register events files {date_str}",
                        register_events_files,
                        retry_serialization=config.cleanup_existing_partition_data,
                    )
            elif session is not None and config.cleanup_existing_partition_data:

                def delete_events_partition(conn: psycopg.Connection[Any], date: datetime = partition_date) -> None:
                    delete_events_partition_data(
                        context,
                        target,
                        team_id,
                        date,
                        conn=conn,
                        before_delete=_v1_events_replacement_guard(schema.uses_source_inserted_at, target, conn),
                    )

                session.run(
                    f"delete events partition {date_str}",
                    delete_events_partition,
                )

        _report_events_backfill(
            context, config, target, dates, days_exported=days_exported, files_registered=total_registered
        )

    finally:
        if session is not None:
            session.close()


@asset(
    partitions_def=duckling_persons_partitions_def,
    name="duckling_persons_backfill",
    tags={"owner": JobOwners.TEAM_MANAGED_WAREHOUSE.value, **PERSONS_CONCURRENCY_TAG},
)
def duckling_persons_backfill(context: AssetExecutionContext, config: DucklingBackfillConfig) -> None:
    partition_key = context.partition_key
    team_id = (
        int(partition_key) if is_full_export_partition(partition_key) else parse_partition_key_dates(partition_key)[0]
    )
    if config.dry_run:
        _run_duckling_persons_backfill(context, config)
        return

    run_id = context.run.run_id
    record_backfill_started(
        team_id=team_id,
        dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
        partition_key=partition_key,
        run_id=run_id,
    )
    mode = "full" if is_full_export_partition(partition_key) else "daily"
    with track_duckling_backfill(
        team_id=team_id,
        dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
        mode=mode,
    ):
        try:
            _run_duckling_persons_backfill(context, config)
        except Exception as error:
            record_backfill_finished(
                team_id=team_id,
                dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
                partition_key=partition_key,
                run_id=run_id,
                error=error,
            )
            raise

        record_backfill_finished(
            team_id=team_id,
            dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
            partition_key=partition_key,
            run_id=run_id,
        )


def _report_persons_backfill(
    context: AssetExecutionContext,
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    dates: list[datetime] | None,
    *,
    partitions_exported: int,
    files_registered: int,
) -> None:
    """Record the outcome of a persons run. `dates` is None for a full export."""
    team_id = target.team_id
    export_mode = "full" if dates is None else "daily"
    metadata: dict[str, Any] = {
        "team_id": team_id,
        "partition_key": context.partition_key,
        "export_mode": export_mode,
    }
    if dates is not None:
        metadata.update(dates_processed=len(dates), days_exported=partitions_exported)
    metadata.update(files_registered=files_registered, bucket=target.bucket)
    context.add_output_metadata(metadata)
    if not config.dry_run:
        record_duckling_backfill_workload(
            team_id=team_id,
            dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
            mode=export_mode,
            files_registered=files_registered,
            partitions_exported=partitions_exported,
        )

    if dates is None:
        context.log.info(
            f"Completed duckling persons full backfill for team_id={team_id}: {files_registered} files registered"
        )
        logger.info(
            "duckling_persons_backfill_complete",
            team_id=team_id,
            export_mode="full",
            files_registered=files_registered,
        )
    else:
        context.log.info(
            f"Completed duckling persons daily backfill for team_id={team_id}: "
            f"{partitions_exported}/{len(dates)} days exported, {files_registered} files registered"
        )
        logger.info(
            "duckling_persons_backfill_complete",
            team_id=team_id,
            export_mode="daily",
            dates_processed=len(dates),
            days_exported=partitions_exported,
            files_registered=files_registered,
        )


def _backfill_persons_through_trino(
    context: AssetExecutionContext,
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    dates: list[datetime] | None,
) -> None:
    """Export persons and register them through Trino. `dates` is None for a full export."""
    trino_settings = {**_merged_clickhouse_settings(context, config), **TRINO_EXPORT_SETTINGS}
    exports = (
        [
            TrinoExport(
                label="full",
                replacement=DuckLakeTableReplacement(),
                export=functools.partial(
                    export_persons_full_to_duckling_s3,
                    context=context,
                    config=config,
                    target=target,
                    team_id=target.team_id,
                    settings=trino_settings,
                    columns=PERSONS_TRINO_COLUMNS,
                ),
            )
        ]
        if dates is None
        else [
            TrinoExport(
                label=partition_date.strftime("%Y-%m-%d"),
                replacement=DuckLakeDayReplacement(column="_timestamp", day=partition_date.date()),
                export=functools.partial(
                    export_persons_to_duckling_s3,
                    context=context,
                    config=config,
                    target=target,
                    team_id=target.team_id,
                    date=partition_date,
                    settings=trino_settings,
                    columns=PERSONS_TRINO_COLUMNS,
                ),
            )
            for partition_date in dates
        ]
    )
    result = backfill_through_trino(
        context,
        config,
        target,
        table=target.persons_table,
        column_types=PERSONS_TRINO_COLUMN_TYPES,
        settings=trino_settings,
        exports=exports,
    )
    _report_persons_backfill(
        context,
        config,
        target,
        dates,
        partitions_exported=result.partitions_exported,
        files_registered=result.files_registered,
    )


def _run_duckling_persons_backfill(context: AssetExecutionContext, config: DucklingBackfillConfig) -> None:
    """Backfill persons from ClickHouse to a customer's duckling.

    Supports two partition formats with different export strategies:
    - Full export: partition key is just team_id (e.g., "12345")
      Single FINAL query exports all persons for the team efficiently.
    - Daily export: partition key is team_id with date (e.g., "12345_2024-12-04")
      Date-filtered query for incremental daily top-up.

    This asset exports persons joined with person_distinct_id2 to include all
    distinct_ids associated with each person.

    Steps:
    1. Parses the partition key to determine export mode (full vs daily)
    2. Resolves the duckling target — DuckgresServer connection + derived S3 bucket
    3. Creates the persons table if it doesn't exist (optional, enabled by default)
    4. Validates the duckling's persons schema compatibility (optional)
    5. Exports persons to S3 and registers with DuckLake
    """
    partition_key = context.partition_key
    is_full = is_full_export_partition(partition_key)
    # 16 hex chars (64 bits): the file prefix that scopes each run's glob. The exactly-once
    # guarantee is the ranged DELETE, not prefix uniqueness, but a wider prefix makes a
    # same-day re-run sharing a prefix (→ globbing a prior run's orphans) effectively impossible.
    run_id = context.run.run_id[:16]

    if is_full:
        team_id = int(partition_key)
        export_mode = "full"
    else:
        team_id, dates = parse_partition_key_dates(partition_key)
        export_mode = "daily"

    context.log.info(f"Starting duckling persons backfill for team_id={team_id}, mode={export_mode}")
    logger.info(
        "duckling_persons_backfill_start",
        team_id=team_id,
        export_mode=export_mode,
        run_id=run_id,
    )

    # Resolve the duckling target: org id (team → org) drives both the connection and the
    # S3 bucket (the control plane is the authoritative source of the bucket name).
    target = _resolve_duckling_target(team_id)

    context.log.info(f"Backfill ready for team_id={team_id}: org={target.organization_id}, bucket={target.bucket}")

    registration = _open_ducklake_registration(
        context, config, target, dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS
    )
    if registration.through_trino:
        _backfill_persons_through_trino(context, config, target, None if is_full else dates)
        return
    session = registration.session
    try:
        if session is not None:
            # Delete persons table if requested (dangerous - loses all data)
            if config.delete_tables:
                context.log.warning("delete_tables=True: Deleting persons table...")
                try:
                    session.run(
                        "drop persons table",
                        lambda c: c.execute(f"DROP TABLE IF EXISTS {DUCKLAKE_ALIAS}.posthog.{target.persons_table}"),
                    )
                except Exception:
                    context.log.exception(f"Failed to drop persons table for team_id={team_id}")
                    logger.exception(
                        "duckling_persons_table_drop_failed",
                        team_id=team_id,
                        bucket=target.bucket,
                    )
                    raise

            # Create persons table if it doesn't exist
            if config.create_tables_if_missing:
                context.log.info("Ensuring persons table exists in duckling catalog...")
                session.run(
                    "ensure persons table",
                    lambda c: ensure_persons_table_exists(context, target, c),
                )

            if not config.skip_schema_validation:
                context.log.info("Validating duckling persons schema compatibility...")
                session.run(
                    "validate persons schema",
                    lambda c: validate_duckling_persons_schema(context, target, c),
                )

        persons_columns = (
            session.run(
                "read persons column types",
                lambda c: _persons_export_columns(c, target),
            )
            if session is not None
            else PERSONS_COLUMNS
        )

        merged_settings = _merged_clickhouse_settings(context, config)

        cluster = _get_cluster()
        tags = dagster_tags(context)
        workload = Workload.OFFLINE if is_cloud() else Workload.DEFAULT

        if is_full:
            # FULL EXPORT MODE - single query for all persons
            context.log.info(f"Full export mode: exporting all persons for team_id={team_id}")

            # Delete all existing persons data for this team before full re-export
            if session is not None and config.cleanup_existing_partition_data:
                session.run(
                    "delete all persons",
                    lambda c: delete_persons_partition_data(context, target, team_id, partition_date=None, conn=c),
                )

            def do_full_export(client: Client) -> str | None:
                with tags_context(kind="dagster", dagster=tags):
                    return export_glob(
                        export_persons_full_to_duckling_s3(
                            context=context,
                            client=client,
                            config=config,
                            target=target,
                            team_id=team_id,
                            run_id=run_id,
                            settings=merged_settings,
                            columns=persons_columns,
                        )
                    )

            s3_glob = cluster.any_host_by_role(
                fn=do_full_export,
                workload=workload,
                node_role=NodeRole.DATA,
            ).result()

            files_registered = 0
            if s3_glob and session is not None:

                def register_full_persons_files(conn: psycopg.Connection[Any], glob: str = s3_glob) -> int:
                    # Idempotent replay unit (see _DuckgresSession): re-clear all of the
                    # team's persons (idempotent DELETE) then re-add all of this run's files,
                    # so a replay after a committed-but-unacked registration can't double-register.
                    if config.cleanup_existing_partition_data:
                        delete_persons_partition_data(context, target, team_id, partition_date=None, conn=conn)
                    return register_persons_files_with_duckling(context, target, glob, config, conn)

                files_registered = session.run(
                    "register persons files (full)",
                    register_full_persons_files,
                )

            _report_persons_backfill(
                context, config, target, None, partitions_exported=int(bool(s3_glob)), files_registered=files_registered
            )
        else:
            # DAILY EXPORT MODE - process each date in the partition
            days_exported = 0
            total_registered = 0

            for partition_date in dates:
                date_str = partition_date.strftime("%Y-%m-%d")
                context.log.info(f"Processing persons for date {date_str}...")

                # Delete existing DuckLake data for this partition before re-processing
                if session is not None and config.cleanup_existing_partition_data:

                    def delete_persons_partition(
                        conn: psycopg.Connection[Any], date: datetime = partition_date
                    ) -> None:
                        delete_persons_partition_data(context, target, team_id, date, conn=conn)

                    session.run(
                        f"delete persons partition {date_str}",
                        delete_persons_partition,
                    )

                def do_export(client: Client, date: datetime = partition_date) -> str | None:
                    with tags_context(kind="dagster", dagster=tags):
                        return export_glob(
                            export_persons_to_duckling_s3(
                                context=context,
                                client=client,
                                config=config,
                                target=target,
                                team_id=team_id,
                                date=date,
                                run_id=run_id,
                                settings=merged_settings,
                                columns=persons_columns,
                            )
                        )

                s3_glob = cluster.any_host_by_role(
                    fn=do_export,
                    workload=workload,
                    node_role=NodeRole.DATA,
                ).result()

                if s3_glob:
                    days_exported += 1
                    if session is not None:

                        def register_persons_files(
                            conn: psycopg.Connection[Any],
                            glob: str = s3_glob,
                            date: datetime = partition_date,
                        ) -> int:
                            # Idempotent replay unit (see _DuckgresSession): re-clear the
                            # day's range (idempotent DELETE) then re-add all of this run's
                            # files, so a replay after a committed-but-unacked registration
                            # can't double-register.
                            if config.cleanup_existing_partition_data:
                                delete_persons_partition_data(context, target, team_id, date, conn=conn)
                            return register_persons_files_with_duckling(context, target, glob, config, conn)

                        total_registered += session.run(
                            f"register persons files {date_str}",
                            register_persons_files,
                        )

            _report_persons_backfill(
                context, config, target, dates, partitions_exported=days_exported, files_registered=total_registered
            )

    finally:
        if session is not None:
            session.close()


def _sensor_backend(organization_id: str, deadline: float) -> TrinoBackend | None:
    """The organization's backend for a sensor tick, or None when the tick cannot tell.

    A cached backend needs no request. Past the deadline, or when the control plane fails, a per-org DuckLake bucket
    still names DuckLake, as it does for a run.
    """
    backend = get_cached_trino_backend(organization_id)
    if backend is not None:
        return backend
    if time.monotonic() < deadline:
        try:
            return get_trino_backend(organization_id, use_cache=True)
        except CPUnavailableError as error:
            logger.warning("duckling_sensor_backend_unavailable", organization_id=organization_id, error=str(error))
    stored = get_stored_bucket_config(organization_id)
    if stored is not None and (stored.bucket or "").startswith(DUCKLAKE_BUCKET_PREFIX):
        return "ducklake"
    return None


def _sensor_skip_reason(organization_id: str, deadline: float) -> str | None:
    backend = _sensor_backend(organization_id, deadline)
    if backend is None:
        return BACKEND_UNKNOWN_REASON
    if backend != "hoglake":
        return None
    # The flag is evaluated remotely, so it shares the tick's budget with the backend lookups.
    if time.monotonic() >= deadline:
        return HOGLAKE_FLAG_DEFERRED_REASON
    return None if backfills_through_hoglake(organization_id) else HOGLAKE_NOT_ENABLED_REASON


def schedulable_backfill_team_memberships(
    memberships: Sequence[ManagedWarehouseTeamMembership], *, dataset: str
) -> list[ManagedWarehouseTeamMembership]:
    """Keep the teams that a run can back up now.

    A hoglake warehouse without the hoglake flag gets no partitions, so its days are created once the flag turns on.
    A team whose backend the tick cannot tell gets none either, so a later tick creates them instead of a run failing
    on them.
    """
    if not memberships:
        return []
    deadline = time.monotonic() + SENSOR_BACKEND_LOOKUP_BUDGET_SECONDS
    reasons: dict[str, str | None] = {}
    schedulable: list[ManagedWarehouseTeamMembership] = []
    for membership in memberships:
        organization_id = membership.organization_id
        if organization_id not in reasons:
            reasons[organization_id] = _sensor_skip_reason(organization_id, deadline)
        reason = reasons[organization_id]
        if reason is None:
            schedulable.append(membership)
            continue
        record_duckling_backfill_skipped(team_id=membership.team_id, dataset=dataset, reason=reason)
        logger.info(
            "duckling_sensor_skipped_team",
            team_id=membership.team_id,
            organization_id=organization_id,
            dataset=dataset,
            reason=reason,
        )
    return schedulable


# Cap on current-month CATCH-UP partitions (every day older than yesterday) emitted in one
# tick. Yesterday is always emitted on top of this so freshness never starves; the cap only
# bounds the backlog a burst of newly enabled teams can create, which then drains over the
# following hourly ticks. Execution is throttled independently by the duckling_events_v1
# concurrency limit, so this only bounds sensor-eval work and Dagster queue depth.
DAILY_BACKFILL_MAX_CATCHUP_PARTITIONS_PER_TICK = 1000


@sensor(
    name="duckling_events_daily_backfill_sensor",
    minimum_interval_seconds=3600,  # Run hourly
    job_name="duckling_events_backfill_job",
)
def duckling_events_daily_backfill_sensor(
    context: SensorEvaluationContext,
) -> SensorResult:
    """Discover teams with backfills enabled (via the duckgres control plane) and keep the current month's
    daily backfill partitions filled.

    This sensor owns the CURRENT month; the full-backfill sensor owns every complete prior
    month. The two are disjoint by day, so they never write the same team-day (which is what
    used to make the current-month monthly partition race the daily runs).

    Each tick it, per enabled team:
    1. Creates a daily partition for every day from the 1st of the current month through
       yesterday that doesn't exist yet. In steady state only yesterday is new; for a team
       enabled partway through the month this catches up the earlier days the full-backfill
       sensor won't touch, closing the gap between its history and daily coverage. Yesterday
       is always emitted; the older catch-up days are bounded per tick
       (DAILY_BACKFILL_MAX_CATCHUP_PARTITIONS_PER_TICK) so a burst of newly enabled teams
       can't flood one tick — the remainder drains over the following ticks.
    2. Retries yesterday's partition if its last run failed (bounding the per-tick run lookup
       to one query per team — older caught-up days are left as-is once they've run).

    On the 1st of the month there are no current-month days on or before yesterday, so the
    sensor is a no-op; yesterday (last month's final day) is covered by last month's now-complete
    monthly partition from the full-backfill sensor.
    """
    today = timezone.now().date()
    yesterday_date = today - timedelta(days=1)
    first_of_month = today.replace(day=1)

    # Current-month days up to yesterday (empty on the 1st — see docstring).
    current_month_dates: list[date] = []
    day = first_of_month
    while day <= yesterday_date:
        current_month_dates.append(day)
        day += timedelta(days=1)

    # Get existing partitions
    existing = set(context.instance.get_dynamic_partitions("duckling_events_backfill"))

    new_partitions: list[str] = []
    run_requests: list[RunRequest] = []
    catchup_emitted = 0  # older-than-yesterday days created this tick, bounded below

    for backfill in schedulable_backfill_team_memberships(
        list_enabled_backfill_team_memberships("events_daily_backfill_sensor"),
        dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
    ):
        for partition_date in current_month_dates:
            date_str = partition_date.strftime("%Y-%m-%d")
            partition_key = f"{backfill.team_id}_{date_str}"
            is_yesterday = partition_date == yesterday_date

            if partition_key not in existing:
                # Yesterday is always emitted (freshness); older catch-up days are bounded per
                # tick so a burst of newly enabled teams can't emit tens of thousands of run
                # requests at once — the remainder drains over subsequent hourly ticks.
                if not is_yesterday and catchup_emitted >= DAILY_BACKFILL_MAX_CATCHUP_PARTITIONS_PER_TICK:
                    continue
                new_partitions.append(partition_key)
                run_requests.append(
                    RunRequest(
                        partition_key=partition_key,
                        run_key=f"{partition_key}_new",
                    )
                )
                if not is_yesterday:
                    catchup_emitted += 1
                context.log.info(f"Creating partition for team_id={backfill.team_id}, date={date_str}")
            elif is_yesterday:
                # Existing freshest partition - check if the last run failed and needs retry.
                # Only yesterday is retried, so the run lookup stays at one query per team.
                runs = context.instance.get_runs(
                    filters=RunsFilter(
                        job_name="duckling_events_backfill_job",
                        tags={"dagster/partition": partition_key},
                    ),
                    limit=1,
                )
                if runs:
                    latest_run = runs[0]
                    # Only retry if failed - skip if in progress or succeeded
                    if latest_run.status == DagsterRunStatus.FAILURE:
                        # Failed run - trigger retry with unique run_key
                        run_requests.append(
                            RunRequest(
                                partition_key=partition_key,
                                run_key=f"{partition_key}_retry_{latest_run.run_id[:8]}",
                            )
                        )
                        context.log.info(
                            f"Retrying failed partition team_id={backfill.team_id}, date={date_str} "
                            f"(previous run: {latest_run.run_id[:8]})"
                        )
                        logger.info(
                            "duckling_sensor_retry_failed_partition",
                            team_id=backfill.team_id,
                            date=date_str,
                            previous_run_id=latest_run.run_id,
                        )
                    elif latest_run.status in (
                        DagsterRunStatus.STARTED,
                        DagsterRunStatus.QUEUED,
                    ):
                        context.log.debug(
                            f"Skipping partition team_id={backfill.team_id}, date={date_str} - run in progress"
                        )

    if new_partitions:
        context.log.info(f"Discovered {len(new_partitions)} new partitions to backfill")
        logger.info(
            "duckling_sensor_discovered_partitions",
            count=len(new_partitions),
            partitions=new_partitions,
        )

    if run_requests:
        logger.info(
            "duckling_sensor_run_requests",
            total_requests=len(run_requests),
            new_partitions=len(new_partitions),
            retries=len(run_requests) - len(new_partitions),
        )

    return SensorResult(
        run_requests=run_requests,
        dynamic_partitions_requests=[duckling_events_partitions_def.build_add_request(new_partitions)]
        if new_partitions
        else [],
    )


# Number of monthly partitions to create per sensor tick (to avoid timeout).
# Still used by the persons full-backfill sensor below.
BACKFILL_MONTHS_PER_TICK = 3

# Full EVENTS-backfill sensor (round-robin, bounded top-up). Execution is throttled
# separately by the duckling_events_v1 managed concurrency limit (charts) — kept small so
# ClickHouse only ever sees a few concurrent exports. These knobs govern how the sensor
# ENQUEUES into that limit; they never widen ClickHouse load.
#
# Standing depth of the run queue the sensor keeps topped up. Bounded so Dagster never
# holds thousands of QUEUED runs: with the concurrency limit draining a few at a time, a
# shallow queue keeps every slot busy while staying small. Fairness across orgs comes from
# round-robin selection, not from depth.
EVENTS_BACKFILL_TARGET_QUEUE_DEPTH = 100
# Hard cap on RunRequests emitted in one tick, bounding the tick's work (and its 60s eval
# budget) even when filling the queue from empty.
EVENTS_BACKFILL_MAX_PARTITIONS_PER_TICK = 100
# Cap on per-team earliest-event ClickHouse lookups per tick. This is the only expensive
# sensor op; it runs once per team ever, then the result is cached on the control-plane team row.
EVENTS_BACKFILL_MAX_EARLIEST_LOOKUPS_PER_TICK = 5
# Existing installations predate the durable UI projection. Reconcile a bounded
# number of historical partitions per tick so the sensor stays within its budget.
EVENTS_BACKFILL_STATUS_RECONCILE_LIMIT = 25
# Run tag stamped on full-backfill runs only. The full and daily events sensors share one
# job (duckling_events_backfill_job), so the top-up's in-flight count filters on this tag to
# count its OWN queued runs — otherwise a burst of daily runs could zero out its slots.
_FULL_BACKFILL_RUN_TAG = {"duckling_backfill_type": "full"}


def _push_earliest_event_date_to_cp(bf: ManagedWarehouseTeamMembership) -> bool:
    """Persist a freshly resolved earliest_event_date onto the team's duckgres control-plane row.

    This push IS the persistence (the CP row is the sensor's read source). Best-effort —
    any failure (resolving the org, the CP call itself) is logged and swallowed so it can
    never fail the sensor tick — but the outcome is returned so the sensor can surface a
    failed write (the row stays unresolved and is retried on a later tick).
    """
    try:
        from products.managed_warehouse.backend.facade.api import update_team_earliest_event_date  # noqa: PLC0415

        return update_team_earliest_event_date(bf.organization_id, bf.team_id, bf.earliest_event_date)
    except Exception:
        logger.exception("duckling_earliest_event_date_cp_push_failed", team_id=bf.team_id)
        return False


def _reconcile_events_backfill_statuses(context: SensorEvaluationContext, partition_keys: list[str]) -> None:
    """Backfill the status projection for partitions that ran before it existed.

    TEMPORARY BRIDGE — the only part of this instrumentation that can't move off Dagster: it
    reconstructs status by reading Dagster's own run storage. Everything else records status as
    the run happens, through the scheduler-agnostic API in logic.backfill_status.

    Delete this (and its persons counterpart in the full-backfill sensor) once every live
    partition has a row, which happens within a few ticks of deploy. Until then, a scheduler
    migration would have to drop it rather than port it.
    """
    if not partition_keys:
        return

    team_ids = {int(partition_key.split("_", 1)[0]) for partition_key in partition_keys}
    try:
        projected = set(
            ManagedWarehouseBackfillPartition.objects.unscoped()
            # team_id == environment_id for these rows; filtering on team_id hits the unique
            # constraint's index, which leads with team.
            .filter(
                team_id__in=team_ids,
                dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
            )
            .values_list("partition_key", flat=True)
        )
    except DatabaseError:
        logger.exception("managed_warehouse_backfill_status_reconciliation_failed")
        return

    unprojected = [partition_key for partition_key in partition_keys if partition_key not in projected]
    for partition_key in unprojected[:EVENTS_BACKFILL_STATUS_RECONCILE_LIMIT]:
        runs = context.instance.get_runs(
            filters=RunsFilter(
                job_name="duckling_events_backfill_job",
                tags={"dagster/partition": partition_key},
            ),
            limit=1,
        )
        if not runs:
            # A registered partition with no findable run offers no evidence its data ever
            # landed (dropped run request, wiped run storage). Project it failed — re-running a
            # partition is safe — rather than leaving it to occupy this budget on every tick.
            record_backfill_outcome(
                team_id=int(partition_key.split("_", 1)[0]),
                dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
                partition_key=partition_key,
                run_id="unknown",
                outcome=BackfillOutcome.FAILED,
                failure_reason="RunNotFound",
            )
            continue
        latest_run = runs[0]
        record_backfill_outcome(
            team_id=int(partition_key.split("_", 1)[0]),
            dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
            partition_key=partition_key,
            run_id=latest_run.run_id,
            outcome=_outcome_from_run_status(latest_run.status),
        )


@sensor(
    name="duckling_events_full_backfill_sensor",
    minimum_interval_seconds=60,  # Cheap now (no per-month ClickHouse query) — tick often to keep the queue fed
    job_name="duckling_events_backfill_job",
    default_status=DefaultSensorStatus.RUNNING,
)
def duckling_events_full_backfill_sensor(
    context: SensorEvaluationContext,
) -> SensorResult:
    """Full historical events backfill — monthly partitions, enqueued round-robin under a bounded queue.

    Monthly partitions (``{team_id}_{YYYY-MM}``) keep the partition count down; each one
    backfills all days in its month. Only COMPLETE historical months are enqueued — the
    current, in-progress month is left to the daily backfill sensor, so a team whose earliest
    event is only in the current month gets no full-backfill partition at all.

    Enqueue strategy, decoupled from execution (which the duckling_events_v1 concurrency
    limit throttles to a handful of concurrent runs to protect ClickHouse):

      * ``earliest_event_date`` is resolved from ClickHouse ONCE per team and cached on the
        team's duckgres control-plane row (bounded to EVENTS_BACKFILL_MAX_EARLIEST_LOOKUPS_PER_TICK
        lookups per tick), so the hot path issues no ClickHouse queries and an org's whole
        history can be enqueued in a few quick ticks instead of dripping 3 months / 10 min.
      * Candidate months are interleaved ROUND-ROBIN across all enabled teams (each team
        advances one month per round), so the FIFO run queue drains fairly — no org waits
        for another's entire history to finish first.
      * The sensor tops the queue up to EVENTS_BACKFILL_TARGET_QUEUE_DEPTH (counting
        in-flight runs) rather than dumping the whole backlog, so Dagster holds a small
        bounded queue while the concurrency limit does the actual throttling.

    Idempotent and cursor-free: already-registered partitions are skipped and ``run_key`` is
    the partition key, so re-ticks and restarts never double-enqueue. Any cursor written by
    the previous serial implementation is simply ignored (safe rollback either way).
    """
    # Full backfill covers only COMPLETE historical months, up to the end of last month. The
    # current, in-progress month is owned by the daily backfill sensor (which fills it in
    # day-by-day), so emitting a whole-month partition for it is redundant — it re-DELETEs and
    # re-registers exactly the days the daily runs are handling, racing them under DuckLake's
    # per-table OCC (that conflict is why the current-month monthly partition goes red while the
    # daily partitions succeed).
    today = timezone.now().date()
    last_month_end = today.replace(day=1) - timedelta(days=1)

    backfills = schedulable_backfill_team_memberships(
        list_enabled_backfill_team_memberships("events_full_backfill_sensor"),
        dataset=ManagedWarehouseBackfillPartition.Dataset.EVENTS,
    )
    if not backfills:
        context.log.info("No enabled duckling backfill teams found")
        return SensorResult(run_requests=[])

    # 1. Resolve + persist earliest_event_date for teams that don't have it yet. This is the
    #    only expensive op (one ClickHouse query/team), bounded per tick and cached forever.
    #    Shuffled so rows whose control-plane persist keeps failing (they stay unresolved
    #    next tick) can't deterministically occupy the bounded budget and starve later teams.
    unresolved = [bf for bf in backfills if bf.earliest_event_date is None]
    random.shuffle(unresolved)
    updated_backfills: dict[int, ManagedWarehouseTeamMembership] = {}
    for bf in unresolved[:EVENTS_BACKFILL_MAX_EARLIEST_LOOKUPS_PER_TICK]:
        bf = replace(bf, earliest_event_date=resolve_team_earliest_event_date(bf.team_id))
        updated_backfills[bf.team_id] = bf
        # This push IS the persistence: the control-plane row is the read source.
        if not _push_earliest_event_date_to_cp(bf):
            context.log.warning(
                f"Control plane rejected earliest_event_date persist for team_id={bf.team_id}; retrying next tick"
            )

    # Continue scheduling with the freshly resolved values in this same sensor tick.
    backfills = [updated_backfills.get(backfill.team_id, backfill) for backfill in backfills]

    # 2. Per-team remaining months (oldest first), skipping already-registered partitions.
    existing = set(context.instance.get_dynamic_partitions("duckling_events_backfill"))
    per_team_remaining: list[list[str]] = []
    existing_historical_partitions: list[str] = []
    for bf in backfills:
        earliest = bf.earliest_event_date
        if earliest is None or earliest > last_month_end:
            # Unresolved this tick, or a team whose earliest event is only in the current
            # month — no complete month to full-backfill (the daily sensor owns the current
            # month), so skip it.
            continue
        keys = [f"{bf.team_id}_{m}" for m in historical_backfill_months(earliest, today=today)]
        existing_historical_partitions.extend(key for key in keys if key in existing)
        remaining = [k for k in keys if k not in existing]
        if remaining:
            per_team_remaining.append(remaining)

    _reconcile_events_backfill_statuses(context, existing_historical_partitions)
    _repair_stale_running_statuses(context, ManagedWarehouseBackfillPartition.Dataset.EVENTS)

    # 3. Round-robin interleave by month index: round r takes each team's r-th remaining
    #    month, so the queue order is team0-m0, team1-m0, ..., team0-m1, ... — fair under FIFO.
    candidates: list[str] = []
    round_idx = 0
    while True:
        added = False
        for team_keys in per_team_remaining:
            if round_idx < len(team_keys):
                candidates.append(team_keys[round_idx])
                added = True
        if not added:
            break
        round_idx += 1

    if not candidates:
        context.log.debug("Full events backfill: nothing left to enqueue")
        return SensorResult(run_requests=[])

    # 4. Bounded top-up: emit only enough to refill the queue to the target depth. The
    #    `limit` bounds the status query — we only need in-flight count vs. the target.
    inflight = context.instance.get_runs(
        filters=RunsFilter(
            job_name="duckling_events_backfill_job",
            tags=_FULL_BACKFILL_RUN_TAG,  # count only full-backfill runs, not the shared-job daily runs
            statuses=[
                DagsterRunStatus.QUEUED,
                DagsterRunStatus.NOT_STARTED,
                DagsterRunStatus.STARTING,
                DagsterRunStatus.STARTED,
            ],
        ),
        limit=EVENTS_BACKFILL_TARGET_QUEUE_DEPTH + 1,
    )
    slots = max(0, EVENTS_BACKFILL_TARGET_QUEUE_DEPTH - len(inflight))
    to_emit = candidates[: min(slots, EVENTS_BACKFILL_MAX_PARTITIONS_PER_TICK)]

    if not to_emit:
        context.log.debug(
            f"Full events backfill: queue at capacity ({len(inflight)}/{EVENTS_BACKFILL_TARGET_QUEUE_DEPTH}), "
            f"{len(candidates)} still pending"
        )
        return SensorResult(run_requests=[])

    # run_key = partition_key so a re-tick or restart can't double-launch the same month.
    # The tag lets the next tick's in-flight count see these as full-backfill runs.
    run_requests = [RunRequest(partition_key=k, run_key=k, tags=_FULL_BACKFILL_RUN_TAG) for k in to_emit]
    context.log.info(
        f"Enqueuing {len(to_emit)} monthly partition(s) across {len(per_team_remaining)} team(s); "
        f"{len(inflight)} in flight, {len(candidates) - len(to_emit)} still pending"
    )
    logger.info(
        "duckling_full_backfill_enqueue",
        emitted=len(to_emit),
        inflight=len(inflight),
        pending=len(candidates) - len(to_emit),
        teams_with_work=len(per_team_remaining),
    )
    return SensorResult(
        run_requests=run_requests,
        dynamic_partitions_requests=[duckling_events_partitions_def.build_add_request(to_emit)],
    )


duckling_events_backfill_job = define_asset_job(
    name="duckling_events_backfill_job",
    selection=["duckling_events_backfill"],
    tags={
        "owner": JobOwners.TEAM_MANAGED_WAREHOUSE.value,
        **EVENTS_CONCURRENCY_TAG,
    },
)


# Both persons sensors share the persons concurrency slots, so a failed run waits at least one sensor interval before a
# retry, and the wait doubles with each further failure.
PERSONS_DAILY_SENSOR_INTERVAL_SECONDS = 3600
PERSONS_FULL_SENSOR_INTERVAL_SECONDS = 600


@sensor(
    name="duckling_persons_daily_backfill_sensor",
    minimum_interval_seconds=PERSONS_DAILY_SENSOR_INTERVAL_SECONDS,  # Run hourly
    job_name="duckling_persons_backfill_job",
)
def duckling_persons_daily_backfill_sensor(
    context: SensorEvaluationContext,
) -> SensorResult:
    """Discover teams with backfills enabled (via the duckgres control plane) and create daily persons partitions.

    Similar to duckling_events_daily_backfill_sensor but for persons data.
    Uses _timestamp (Kafka ingestion time) for date filtering.
    """
    now = timezone.now()
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    # The sensor only looks at yesterday's partition. The last tick of a day retries a failed run during its backoff,
    # because no later tick looks at that partition again.
    last_tick_of_day = (now + timedelta(seconds=PERSONS_DAILY_SENSOR_INTERVAL_SECONDS)).date() != now.date()

    existing = set(context.instance.get_dynamic_partitions("duckling_persons_backfill"))

    new_partitions: list[str] = []
    run_requests: list[RunRequest] = []

    for backfill in schedulable_backfill_team_memberships(
        list_enabled_backfill_team_memberships("persons_daily_backfill_sensor"),
        dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
    ):
        partition_key = f"{backfill.team_id}_{yesterday}"

        if partition_key not in existing:
            new_partitions.append(partition_key)
            run_requests.append(
                RunRequest(
                    partition_key=partition_key,
                    run_key=f"{partition_key}_persons_new",
                )
            )
            context.log.info(f"Creating persons partition for team_id={backfill.team_id}, date={yesterday}")
        else:
            history = context.instance.get_run_records(
                filters=RunsFilter(
                    job_name="duckling_persons_backfill_job",
                    tags={"dagster/partition": partition_key},
                ),
                limit=RETRY_HISTORY_LIMIT,
            )
            if history:
                latest_run = history[0].dagster_run
                # Only retry if failed - skip if in progress or succeeded
                if latest_run.status == DagsterRunStatus.FAILURE:
                    if not last_tick_of_day and not _failed_run_retry_due(
                        history, now=now, base_seconds=PERSONS_DAILY_SENSOR_INTERVAL_SECONDS
                    ):
                        continue
                    run_requests.append(
                        RunRequest(
                            partition_key=partition_key,
                            run_key=f"{partition_key}_persons_retry_{latest_run.run_id[:8]}",
                        )
                    )
                    context.log.info(f"Retrying failed persons partition team_id={backfill.team_id}, date={yesterday}")
                    logger.info(
                        "duckling_persons_sensor_retry_failed_partition",
                        team_id=backfill.team_id,
                        date=yesterday,
                        previous_run_id=latest_run.run_id,
                    )
                elif latest_run.status in (
                    DagsterRunStatus.STARTED,
                    DagsterRunStatus.QUEUED,
                ):
                    context.log.debug(
                        f"Skipping persons partition team_id={backfill.team_id}, date={yesterday} - run in progress"
                    )

    if new_partitions:
        context.log.info(f"Discovered {len(new_partitions)} new persons partitions to backfill")
        logger.info(
            "duckling_persons_sensor_discovered_partitions",
            count=len(new_partitions),
            partitions=new_partitions,
        )

    if run_requests:
        logger.info(
            "duckling_persons_sensor_run_requests",
            total_requests=len(run_requests),
            new_partitions=len(new_partitions),
            retries=len(run_requests) - len(new_partitions),
        )

    return SensorResult(
        run_requests=run_requests,
        dynamic_partitions_requests=[duckling_persons_partitions_def.build_add_request(new_partitions)]
        if new_partitions
        else [],
    )


@sensor(
    name="duckling_persons_full_backfill_sensor",
    minimum_interval_seconds=PERSONS_FULL_SENSOR_INTERVAL_SECONDS,  # Run every 10 minutes
    job_name="duckling_persons_backfill_job",
    default_status=DefaultSensorStatus.RUNNING,
)
def duckling_persons_full_backfill_sensor(
    context: SensorEvaluationContext,
) -> SensorResult:
    """Full persons backfill sensor - one partition per team.

    Creates a single partition per team for efficient full export. Uses a single
    FINAL query to export all persons for the team in one go, rather than
    chunking by date which is expensive on ClickHouse.

    Partition format: "{team_id}" (e.g., "12345")

    Manual trigger:
        To restart from scratch, reset the cursor in Dagster UI:
        Sensors -> duckling_persons_full_backfill_sensor -> Reset cursor
    """
    backfills = schedulable_backfill_team_memberships(
        list_enabled_backfill_team_memberships("persons_full_backfill_sensor"),
        dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
    )
    if not backfills:
        context.log.info("No enabled duckling backfill teams found")
        return SensorResult(run_requests=[])

    # Check existing partitions
    existing_partitions = set(context.instance.get_dynamic_partitions("duckling_persons_backfill"))
    try:
        projected_persons_partitions = set(
            ManagedWarehouseBackfillPartition.objects.unscoped()
            # team_id == environment_id for these rows; filtering on team_id hits the unique
            # constraint's index, which leads with team.
            .filter(
                team_id__in=[backfill.team_id for backfill in backfills],
                dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
            )
            .values_list("partition_key", flat=True)
        )
    except DatabaseError:
        logger.exception("managed_warehouse_backfill_status_reconciliation_failed")
        projected_persons_partitions = existing_partitions

    _repair_stale_running_statuses(context, ManagedWarehouseBackfillPartition.Dataset.PERSONS)

    now = timezone.now()
    new_partitions: list[str] = []
    run_requests: list[RunRequest] = []

    for bf in backfills:
        team_id = bf.team_id
        partition_key = str(team_id)

        if partition_key not in existing_partitions:
            # New partition - create and trigger run
            # Batch limit to avoid timeout
            if len(new_partitions) >= BACKFILL_MONTHS_PER_TICK:
                context.log.info(f"Batch limit reached at team {team_id}")
                break

            new_partitions.append(partition_key)
            run_requests.append(
                RunRequest(
                    partition_key=partition_key,
                )
            )
            context.log.info(f"Creating full persons backfill partition for team_id={team_id}")
        else:
            # Partition exists - check if we need to retry a failed run
            history = context.instance.get_run_records(
                filters=RunsFilter(
                    job_name="duckling_persons_backfill_job",
                    tags={"dagster/partition": partition_key},
                ),
                limit=RETRY_HISTORY_LIMIT,
            )
            if history:
                latest_run = history[0].dagster_run
                if partition_key not in projected_persons_partitions:
                    record_backfill_outcome(
                        team_id=team_id,
                        dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
                        partition_key=partition_key,
                        run_id=latest_run.run_id,
                        outcome=_outcome_from_run_status(latest_run.status),
                    )
                # Only retry if failed - skip if in progress or succeeded
                if latest_run.status == DagsterRunStatus.FAILURE:
                    if not _failed_run_retry_due(history, now=now, base_seconds=PERSONS_FULL_SENSOR_INTERVAL_SECONDS):
                        continue
                    run_requests.append(
                        RunRequest(
                            partition_key=partition_key,
                            run_key=f"{partition_key}_persons_full_retry_{latest_run.run_id[:8]}",
                        )
                    )
                    context.log.info(f"Retrying failed full persons backfill for team_id={team_id}")
                    logger.info(
                        "duckling_persons_full_backfill_retry",
                        team_id=team_id,
                        previous_run_id=latest_run.run_id,
                    )
                elif latest_run.status in (
                    DagsterRunStatus.STARTED,
                    DagsterRunStatus.QUEUED,
                ):
                    context.log.debug(f"Skipping team_id={team_id} - run in progress")
            elif partition_key not in projected_persons_partitions:
                # Registered partition with no findable run: no evidence the data ever landed,
                # so project it failed rather than re-checking it every tick forever.
                record_backfill_outcome(
                    team_id=team_id,
                    dataset=ManagedWarehouseBackfillPartition.Dataset.PERSONS,
                    partition_key=partition_key,
                    run_id="unknown",
                    outcome=BackfillOutcome.FAILED,
                    failure_reason="RunNotFound",
                )

    if new_partitions:
        context.log.info(f"Creating {len(new_partitions)} full persons backfill partitions")
        logger.info(
            "duckling_persons_full_backfill_batch",
            partition_count=len(new_partitions),
            partitions=new_partitions,
        )

    if run_requests:
        logger.info(
            "duckling_persons_full_backfill_run_requests",
            total_requests=len(run_requests),
            new_partitions=len(new_partitions),
            retries=len(run_requests) - len(new_partitions),
        )

    return SensorResult(
        run_requests=run_requests,
        dynamic_partitions_requests=[duckling_persons_partitions_def.build_add_request(new_partitions)]
        if new_partitions
        else [],
    )


duckling_persons_backfill_job = define_asset_job(
    name="duckling_persons_backfill_job",
    selection=["duckling_persons_backfill"],
    tags={
        "owner": JobOwners.TEAM_MANAGED_WAREHOUSE.value,
        **PERSONS_CONCURRENCY_TAG,
    },
)
