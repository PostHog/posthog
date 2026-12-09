from __future__ import annotations

import re
import enum
import json
import time
import uuid
import typing
import asyncio
import hashlib
import datetime as dt
import threading
import contextlib
import dataclasses
from collections.abc import Callable, Iterator, Sequence

from django.conf import settings
from django.db import close_old_connections

import psycopg
from psycopg import sql as psql
from structlog.contextvars import bind_contextvars
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models import Team
from posthog.sync import database_sync_to_async
from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.common.heartbeat_sync import HeartbeaterSync
from posthog.temporal.common.logger import get_logger
from posthog.temporal.common.metrics import ExecutionTimeRecorder

from products.data_warehouse.backend.facade.api import get_s3_client
from products.managed_warehouse.backend.backfill_trino import (
    data_imports_gigahog_flag,
    data_imports_gigahog_shadow_flag,
    data_imports_through_trino,
    data_imports_trino_flag,
    hoglake_schema,
    hoglake_sidecar_ready_for,
    trino_backend_for,
)
from products.managed_warehouse.backend.client import make_duckgres_conninfo
from products.managed_warehouse.backend.common import (
    _get_org_id_for_team,
    duckgres_data_imports_schema,
    duckgres_data_imports_table_name,
    get_config,
    get_duckgres_server_by_team_org,
    get_duckgres_server_for_organization,
    is_dev_mode,
)
from products.managed_warehouse.backend.duckgres_availability import (
    DuckgresOrganizationStatus,
    probe_duckgres_organization,
)
from products.managed_warehouse.backend.facade.api import get_control_plane_data_path
from products.managed_warehouse.backend.facade.contracts import (
    CPUnavailableError,
    ManagedWarehouseSourceJobStatus,
    ManagedWarehouseSourceJobUpdate,
    ManagedWarehouseSourceJobWorkflow,
)
from products.managed_warehouse.backend.models import ManagedWarehouseSourceJob
from products.managed_warehouse.backend.presentation import hogtower
from products.managed_warehouse.backend.storage import connect_to_duckgres, setup_duckgres_session
from products.managed_warehouse.backend.temporal.ducklake_declared_columns import (
    DeclaredColumn,
    columns_missing_from_files,
    declared_columns,
    duckdb_type_for_clickhouse,
)
from products.managed_warehouse.backend.temporal.ducklake_register_data_imports_trino import (
    cleanup_trino_registration_tables,
    register_prepared_files_through_trino,
    staging_table_minted_at,
    staging_table_name,
)
from products.managed_warehouse.backend.temporal.gigahog_client import GigahogClient, GigahogConfig, GigahogTokenError
from products.managed_warehouse.backend.temporal.gigahog_register_data_imports import (
    REPLACEMENT_MAX_FILES,
    gigahog_commit_refused,
    gigahog_config,
    gigahog_landing_uri,
    gigahog_target_config,
    gigahog_team_filesystem,
    hoglake_import_table_name,
    register_prepared_files_in_gigahog,
    require_gigahog_namespace,
)
from products.managed_warehouse.backend.temporal.metrics import (
    get_ducklake_register_data_imports_bytes_metric,
    get_ducklake_register_data_imports_duration_metric,
    get_ducklake_register_data_imports_files_metric,
    get_ducklake_register_data_imports_finished_metric,
    get_ducklake_register_data_imports_last_success_metric,
    get_ducklake_register_data_imports_rows_metric,
    get_ducklake_register_data_imports_skipped_metric,
    get_ducklake_register_data_imports_stale_metric,
    get_ducklake_register_data_imports_started_metric,
    record_ducklake_register_data_imports_stage_duration,
)
from products.managed_warehouse.backend.temporal.source_job_state import record_managed_warehouse_source_job_activity
from products.managed_warehouse.backend.trino_compiler import get_trino_target_readiness
from products.warehouse_sources.backend.facade.api import earliest_import_table_named
from products.warehouse_sources.backend.facade.ducklake import query_folder_publishing_job_id
from products.warehouse_sources.backend.facade.models import ExternalDataSchema

LOGGER = get_logger(__name__)
DATA_IMPORTS_GENERATIONS_PREFIX = "_imports"
DUCKLAKE_REGISTER_STAGE_DURATION_METRIC = "ducklake_register_data_imports_stage_duration"
S3_COPY_BATCH_SIZE = 16
# One CALL per batch. A generation-wide glob runs parquet_full_metadata on the
# DuckLake metadata connection and can stall there for large file counts.
_ADD_DATA_FILES_BATCH_SIZE = 200
_PARQUET_FILE_GLOB = "**/*.[pP][aA][rR][qQ][uU][eE][tT]"
_DUCKGRES_CANCEL_MARGIN = dt.timedelta(minutes=1)
_DUCKGRES_CANCEL_MAX_ATTEMPTS = 10
_DUCKGRES_CANCEL_RETRY_SECONDS = 0.5
_DUCKGRES_CANCEL_TIMEOUT_SECONDS = 5.0
# Registration materializes a whole import generation through
# `CREATE TABLE ... AS SELECT * FROM read_parquet(<glob>)`, so peak memory
# tracks the generation's parquet size, not the batch size. A duckgres worker
# is also reused across the sequential sessions one registration run opens, and
# DuckDB does not release buffer-pool pages back to the OS between them, so the
# pod's RSS ratchets toward its DuckDB memory_limit plus the allocations that
# limit does not govern (Arrow batches, libpq buffers, the Go runtime). At 16Gi
# that left too little margin and the worker was OOM-killed mid-registration,
# which surfaces to the client as a lost connection. Keep CPU low -- this is an
# IO-bound scan -- but leave memory room to absorb a large generation.
_DUCKGRES_REGISTER_WORKER_OPTIONS = "-c duckgres.worker_cpu=4 -c duckgres.worker_memory=32Gi"
# Duckgres cancel fires one minute before this deadline. One attempt: a
# StartToClose timeout has an unknown catalog outcome, so a retry could race
# the original CALL.
_REGISTER_COPY_START_TO_CLOSE = dt.timedelta(hours=4)
_SOURCE_JOB_STATE_PATCH_ID = "ducklake-register-source-job-state-2026-08"
_CLEANUP_FINALIZER_PATCH_ID = "ducklake-register-cleanup-finalizer-2026-08"
_GIGAHOG_IMPORT_LEASE_PATCH_ID = "gigahog-import-lease-split-2026-12"
_MAX_GIGAHOG_LEASE_ATTEMPTS = 3
_GIGAHOG_LEASE_TTL_SECONDS = 900
ENGINE_DUCKGRES = "duckgres"
ENGINE_TRINO = "trino"
ENGINE_HOGLAKE = "hoglake"
ENGINE_GIGAHOG = "gigahog"
# Prefix of the folders that hold a Trino registration's copy of the files, below the DuckLake data path.
_TRINO_IMPORTS_PREFIX = "_ph_imports"
_SHADOW_TABLE_PREFIX = "__ph_register_"


def _register_workflow_type(destination: typing.Literal["gigahog"] | None) -> ManagedWarehouseSourceJobWorkflow:
    # A shadow run records its own type, so its rows never stand in for the primary run's rows or the reverse. A
    # hoglake-backed organization's primary run also writes to Gigahog but keeps REGISTER, so this keys on the
    # override and not on the engine.
    if destination == "gigahog":
        return ManagedWarehouseSourceJobWorkflow.REGISTER_GIGAHOG
    return ManagedWarehouseSourceJobWorkflow.REGISTER


def _register_source_job_update(
    *,
    inputs: DuckLakeRegisterDataImportsInputs,
    status: ManagedWarehouseSourceJobStatus,
    started_at: dt.datetime,
    finished_at: dt.datetime | None = None,
    latest_error: str | None = None,
) -> ManagedWarehouseSourceJobUpdate:
    workflow_id = None
    workflow_run_id = None
    if workflow.in_workflow():
        workflow_info = workflow.info()
        workflow_id = workflow_info.workflow_id
        workflow_run_id = workflow_info.run_id
    return ManagedWarehouseSourceJobUpdate(
        team_id=inputs.team_id,
        schema_ids=[inputs.schema_id],
        source_job_id=inputs.job_id,
        attempt_id=f"{inputs.job_id}:{_generation_token(inputs.prepared_queryable_folder, inputs.job_id)}",
        workflow_type=_register_workflow_type(inputs.destination),
        status=status,
        started_at=started_at,
        finished_at=finished_at,
        latest_error=latest_error,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
    )


async def _record_register_source_job_state(
    *,
    inputs: DuckLakeRegisterDataImportsInputs,
    status: ManagedWarehouseSourceJobStatus,
    started_at: dt.datetime,
    finished_at: dt.datetime | None = None,
    latest_error: str | None = None,
    split_gigahog_lease: bool = False,
) -> None:
    activity_kwargs: dict[str, typing.Any] = {
        "start_to_close_timeout": dt.timedelta(seconds=30),
        "retry_policy": RetryPolicy(maximum_attempts=3),
    }
    if split_gigahog_lease:
        activity_kwargs["task_queue"] = settings.WAREHOUSE_CONTROL_TASK_QUEUE
    await workflow.execute_activity(
        record_managed_warehouse_source_job_activity,
        _register_source_job_update(
            inputs=inputs,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            latest_error=latest_error,
        ),
        **activity_kwargs,
    )


async def _record_register_terminal_source_job_state(
    *,
    inputs: DuckLakeRegisterDataImportsInputs,
    status: ManagedWarehouseSourceJobStatus,
    started_at: dt.datetime,
    finished_at: dt.datetime,
    split_gigahog_lease: bool = False,
) -> None:
    try:
        await _record_register_source_job_state(
            inputs=inputs,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            split_gigahog_lease=split_gigahog_lease,
        )
    except Exception:
        await _record_register_source_job_state(
            inputs=inputs,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            split_gigahog_lease=split_gigahog_lease,
        )


def _metric_destination(destination: str | None) -> dict[str, str]:
    # Only a shadow run adds the label, so the primary registration's series and calls stay as they are.
    return {} if destination is None else {"destination": destination}


def _stage_timer(*, stage: str, team_id: int, schema_id: str, destination: str | None = None) -> ExecutionTimeRecorder:
    return ExecutionTimeRecorder(
        DUCKLAKE_REGISTER_STAGE_DURATION_METRIC,
        "Execution duration of one post-gate DuckLake data import registration stage.",
        {"stage": stage, "team_id": str(team_id), "schema_id": schema_id, **_metric_destination(destination)},
        log=True,
        histogram_recorder=record_ducklake_register_data_imports_stage_duration,
    )


def _bind_registration_activity_context(*, team_id: int, schema_id: str, job_id: str) -> None:
    identifiers = {"team_id": team_id, "schema_id": schema_id, "job_id": job_id}
    if activity.in_activity():
        workflow_id = activity.info().workflow_id
        if workflow_id is not None:
            identifiers["workflow_id"] = workflow_id
    bind_contextvars(**identifiers)


@dataclasses.dataclass(frozen=True)
class DuckLakeRegisterDataImportsGateInputs:
    team_id: int
    register_through_trino: bool | None = None
    destination: typing.Literal["gigahog"] | None = None


@dataclasses.dataclass(frozen=True)
class DuckLakeRegisterDataImportsInputs:
    team_id: int
    job_id: str
    schema_id: uuid.UUID
    prepared_queryable_folder: str
    # None follows the data imports flag, True forces Trino and False forces duckgres.
    register_through_trino: bool | None = None
    use_trino_canary: bool = False
    # "gigahog" makes this a shadow run that writes to Gigahog for a DuckLake-backed organization. None is the
    # organization's primary registration.
    destination: typing.Literal["gigahog"] | None = None

    @property
    def properties_to_log(self) -> dict[str, typing.Any]:
        return {
            "team_id": self.team_id,
            "job_id": self.job_id,
            "schema_id": str(self.schema_id),
            "prepared_queryable_folder": self.prepared_queryable_folder,
            "register_through_trino": self.register_through_trino,
            "use_trino_canary": self.use_trino_canary,
            "destination": self.destination,
        }


@dataclasses.dataclass(frozen=True)
class DuckLakeRegisterDataImportsMetadata:
    source_schema_id: str
    prepared_queryable_folder: str
    prepared_source_uri: str
    landing_uri: str
    ducklake_schema_name: str
    ducklake_table_name: str
    engine: str = ENGINE_DUCKGRES
    trino_canary: bool = False
    # The columns of the table record. Histories recorded before this field have none, which registers the file
    # columns only.
    declared_columns: list[DeclaredColumn] = dataclasses.field(default_factory=list)
    destination: typing.Literal["gigahog"] | None = None
    organization_id: str | None = None
    source_prefix: str | None = None


@dataclasses.dataclass(frozen=True)
class DuckLakeRegisterDataImportsActivityInputs:
    team_id: int
    job_id: str
    metadata: DuckLakeRegisterDataImportsMetadata
    # None only for histories recorded before the workflow minted the names;
    # those fall back to activity-local names (which the workflow cannot clean up).
    registration_table_names: RegistrationTableNames | None = None


@dataclasses.dataclass(frozen=True)
class MintGigahogImportLeaseInputs:
    team_id: int
    job_id: str
    metadata: DuckLakeRegisterDataImportsMetadata


@dataclasses.dataclass(frozen=True)
class GigahogCopyAndRegisterInputs:
    team_id: int
    job_id: str
    metadata: DuckLakeRegisterDataImportsMetadata
    attempt_token: str
    lease_id: str


@dataclasses.dataclass(frozen=True)
class DuckLakeRegisterCleanupInputs:
    team_id: int
    schema_name: str
    table_names: list[str]
    engine: str = ENGINE_DUCKGRES
    trino_canary: bool = False
    table_name: str | None = None


class _StalePreparedGenerationError(Exception):
    pass


async def _shadow_registration_gate(team_id: int, organization_id: str, logger: typing.Any) -> bool:
    shadow = await asyncio.to_thread(_gigahog_shadow_decision, organization_id)
    if shadow is _ShadowDecision.REGISTER:
        return True
    await logger.ainfo("Skipping the Gigahog shadow registration of data imports", reason=shadow.value)
    get_ducklake_register_data_imports_skipped_metric(team_id=team_id, reason=shadow.value).add(1)
    return False


@activity.defn
async def ducklake_register_data_imports_gate_activity(inputs: DuckLakeRegisterDataImportsGateInputs) -> bool:
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind()

    try:
        team = await database_sync_to_async(Team.objects.only("organization_id").get)(id=inputs.team_id)
    except Team.DoesNotExist:
        await logger.aerror("Team does not exist when evaluating DuckLake data imports registration gate")
        return False

    organization_id = str(team.organization_id)
    from products.managed_warehouse.backend.facade.access import data_imports_registration_allowed  # noqa: PLC0415

    if not await database_sync_to_async(data_imports_registration_allowed)(organization_id):
        return False

    if inputs.destination == "gigahog":
        return await _shadow_registration_gate(inputs.team_id, organization_id, logger)

    destination = await asyncio.to_thread(_registration_destination, organization_id)
    if destination is _Destination.GIGAHOG:
        # Gigahog is PostHog's own catalog, so the organization's Trino target and duckgres play no part.
        return True
    if destination is _Destination.SKIP:
        await logger.ainfo(
            "The organization's warehouse is hoglake-backed and Gigahog imports are not enabled for it; "
            "skipping data imports registration"
        )
        get_ducklake_register_data_imports_skipped_metric(team_id=inputs.team_id, reason="gigahog_not_enabled").add(1)
        return False

    trino_flag: bool | None
    if inputs.register_through_trino is not None:
        trino_flag = inputs.register_through_trino
    else:
        trino_flag = await asyncio.to_thread(data_imports_trino_flag, organization_id)
    register_through_trino = trino_flag is True
    if not register_through_trino:
        # The flag alone is not sufficient: registration resolves the team's schema through
        # the duckgres control plane, which only knows orgs with a provisioned server, so a
        # flag-enabled team in an unprovisioned org would fail the prepare activity with a
        # spurious "control plane unreachable" error. Dev mode has no DuckgresServer rows
        # (connections come from env vars), so the check applies only to real deployments.
        if is_dev_mode():
            return True

        server = await database_sync_to_async(get_duckgres_server_by_team_org)(inputs.team_id)
        if server is None:
            if trino_flag is None:
                # Trino is the only engine this organization can use, and the flag may enable it, so the gate retries
                # instead of skipping a run the flag would allow.
                raise ApplicationError(
                    f"The Trino registration flag gave no answer for team {inputs.team_id}, "
                    "and its organization has no duckgres server",
                    non_retryable=False,
                )
            await logger.ainfo(
                "No DuckgresServer provisioned for team's organization; skipping DuckLake data imports registration"
            )
            return False

        # An organization that duckgres refuses registers through Trino, because PostHog provisions every warehouse
        # with Trino. An unanswered probe keeps duckgres, which fails the run visibly if it is wrong. An explicit
        # duckgres override skips the probe, because the engine choice honors the override.
        if inputs.register_through_trino is not None:
            return True
        status = await asyncio.to_thread(probe_duckgres_organization, server)
        if status is not DuckgresOrganizationStatus.REFUSED:
            return True
        await logger.ainfo("duckgres refuses the organization; registering DuckLake data imports through Trino")

    return await _trino_target_ready(inputs.team_id, organization_id, logger)


async def _trino_target_ready(team_id: int, organization_id: str, logger: typing.Any) -> bool:
    readiness = await asyncio.to_thread(get_trino_target_readiness, organization_id)
    if readiness.lookup_failed:
        raise ApplicationError(f"The Trino target readiness check failed for team {team_id}", non_retryable=False)
    # A warehouse on the Trino path may have no duckgres, so a Trino target that is not ready skips the run
    # instead of falling back to duckgres. The next completed sync starts registration again.
    if readiness.catalog_name is None:
        await logger.ainfo("Trino target is not ready; skipping data imports registration through Trino")
        get_ducklake_register_data_imports_skipped_metric(team_id=team_id, reason="trino_not_ready").add(1)
        return False
    return True


@activity.defn
async def should_trigger_gigahog_shadow_registration_activity(team_id: int) -> bool:
    """Evaluate whether a team's organization requires a Gigahog shadow registration run."""
    try:
        organization_id = await database_sync_to_async(_get_org_id_for_team)(team_id)
    except Team.DoesNotExist:
        return False
    from products.managed_warehouse.backend.facade.access import gigahog_shadow_registration_needed  # noqa: PLC0415

    return await asyncio.to_thread(gigahog_shadow_registration_needed, str(organization_id))


def _gigahog_target_config() -> GigahogConfig | None:
    return gigahog_target_config(
        url=settings.GIGAHOG_URL,
        catalog=settings.GIGAHOG_IMPORTS_CATALOG,
        data_path=settings.GIGAHOG_IMPORTS_DATA_PATH,
        token_url=settings.GIGAHOG_IMPORTS_TOKEN_URL,
        api_direct=settings.GIGAHOG_API_DIRECT,
        oauth_direct=settings.GIGAHOG_OAUTH_DIRECT,
    )


def _gigahog_lease_config(lease_id: str | None) -> GigahogConfig | None:
    return gigahog_config(
        url=settings.GIGAHOG_URL,
        catalog=settings.GIGAHOG_IMPORTS_CATALOG,
        data_path=settings.GIGAHOG_IMPORTS_DATA_PATH,
        token_url=settings.GIGAHOG_IMPORTS_TOKEN_URL,
        actor_token_file=getattr(settings, "GIGAHOG_IMPORTS_ACTOR_TOKEN_FILE", None),
        lease_id=lease_id,
        api_direct=settings.GIGAHOG_API_DIRECT,
        oauth_direct=settings.GIGAHOG_OAUTH_DIRECT,
    )


def _gigahog_config() -> GigahogConfig | None:
    return gigahog_config(
        url=settings.GIGAHOG_URL,
        catalog=settings.GIGAHOG_IMPORTS_CATALOG,
        data_path=settings.GIGAHOG_IMPORTS_DATA_PATH,
        token_url=settings.GIGAHOG_IMPORTS_TOKEN_URL,
        client_id=settings.GIGAHOG_IMPORTS_CLIENT_ID,
        client_secret=settings.GIGAHOG_IMPORTS_CLIENT_SECRET,
        api_direct=settings.GIGAHOG_API_DIRECT,
        oauth_direct=settings.GIGAHOG_OAUTH_DIRECT,
    )


class _Destination(enum.Enum):
    GIGAHOG = "gigahog"
    SKIP = "skip"
    OTHER = "other"


def _registration_destination(organization_id: str) -> _Destination:
    """Where the organization's data imports are written, decided by the backend of its warehouse.

    Only a hoglake-backed warehouse can use Gigahog, and no other path can serve it, so the Gigahog flag is read for
    those organizations only. For them the flag is a rollout gate. A worker without Gigahog settings refuses a flagged
    organization instead of falling back to another path, so a missing deployment setting shows as failed runs and not
    as imports that land in the wrong place. On a worker with Gigahog settings, a flag lookup without an answer is
    retried, because reading it as off would leave the organization's Gigahog table stale. A worker without them reads
    it as off, so a flag that is not defined does not stop data imports where Gigahog is not deployed.
    """
    try:
        backend = trino_backend_for(organization_id, use_cache=True)
    except CPUnavailableError as error:
        raise ApplicationError(str(error), non_retryable=False) from error
    if backend != "hoglake":
        return _Destination.OTHER
    configured = bool(settings.GIGAHOG_URL)
    flag = data_imports_gigahog_flag(organization_id)
    if flag:
        if not configured:
            raise ApplicationError(
                "The organization's data imports go to Gigahog, and this worker has no GIGAHOG_URL", non_retryable=True
            )
        # Only flagged organizations need the target settings, so an incomplete rollout of them does not stop
        # the imports of organizations that do not use Gigahog.
        _gigahog_target_config()
        return _Destination.GIGAHOG
    if flag is None and configured:
        raise ApplicationError(
            f"The Gigahog data imports flag gave no answer for organization {organization_id}", non_retryable=False
        )
    return _Destination.SKIP


class _ShadowDecision(enum.Enum):
    REGISTER = "register"
    # The primary run of a hoglake-backed organization already writes to Gigahog.
    SKIP_HOGLAKE = "gigahog_shadow_hoglake_primary"
    SKIP_NOT_CONFIGURED = "gigahog_shadow_not_configured"
    SKIP_FLAG_OFF = "gigahog_shadow_not_enabled"


def _gigahog_shadow_decision(organization_id: str) -> _ShadowDecision:
    """Whether a shadow run writes the organization's data import to Gigahog next to its DuckLake registration.

    The gate and the prepare activity both call this, so they cannot disagree. A worker without Gigahog settings
    skips, because it cannot write there. Dual-warehouse organizations with an active Hoglake sidecar register even
    without the explicit shadow rollout flag. A flag lookup without an answer is retried, because reading it as off
    would leave the Gigahog table stale.
    """
    try:
        backend = trino_backend_for(organization_id, use_cache=True)
    except CPUnavailableError as error:
        raise ApplicationError(str(error), non_retryable=False) from error
    if backend == "hoglake":
        return _ShadowDecision.SKIP_HOGLAKE
    if not settings.GIGAHOG_URL:
        return _ShadowDecision.SKIP_NOT_CONFIGURED
    try:
        sidecar_ready = hoglake_sidecar_ready_for(organization_id, use_cache=True)
    except CPUnavailableError as error:
        raise ApplicationError(str(error), non_retryable=False) from error
    if sidecar_ready:
        _gigahog_target_config()
        return _ShadowDecision.REGISTER
    flag = data_imports_gigahog_shadow_flag(organization_id)
    if flag is None:
        raise ApplicationError(
            f"The Gigahog shadow registration flag gave no answer for organization {organization_id}",
            non_retryable=False,
        )
    if not flag:
        return _ShadowDecision.SKIP_FLAG_OFF
    _gigahog_target_config()
    return _ShadowDecision.REGISTER


@activity.defn
async def prepare_ducklake_data_imports_registration_activity(
    inputs: DuckLakeRegisterDataImportsInputs,
) -> DuckLakeRegisterDataImportsMetadata | None:
    schema_id = str(inputs.schema_id)
    _bind_registration_activity_context(team_id=inputs.team_id, schema_id=schema_id, job_id=inputs.job_id)
    logger = LOGGER.bind(schema_id=str(inputs.schema_id), job_id=inputs.job_id)

    with _stage_timer(
        stage="prepare", team_id=inputs.team_id, schema_id=schema_id, destination=inputs.destination
    ) as timer:
        if not _is_valid_queryable_folder(inputs.prepared_queryable_folder):
            raise ApplicationError(
                f"Invalid prepared queryable folder '{inputs.prepared_queryable_folder}'",
                non_retryable=True,
            )

        schema = await database_sync_to_async(ExternalDataSchema.objects.select_related("table", "source").get)(
            id=inputs.schema_id,
            team_id=inputs.team_id,
        )
        if schema.table is None or schema.table.queryable_folder != inputs.prepared_queryable_folder:
            timer.set_status("STALE")
            get_ducklake_register_data_imports_stale_metric(
                team_id=inputs.team_id, schema_id=schema_id, stage="prepare", **_metric_destination(inputs.destination)
            ).add(1)
            await logger.ainfo(
                "Skipping stale prepared Parquet generation before registration",
                prepared_queryable_folder=inputs.prepared_queryable_folder,
            )
            return None

        prepared_source_uri = f"{settings.BUCKET_URL}/{schema.folder_path()}/{inputs.prepared_queryable_folder}"
        # Database lookups use the shared database thread, and network calls run in their own threads, so a slow
        # flags service or control plane cannot block other activities' database calls.
        organization_id = str(await database_sync_to_async(_get_org_id_for_team)(inputs.team_id))
        if inputs.destination == "gigahog":
            shadow = await asyncio.to_thread(_gigahog_shadow_decision, organization_id)
            if shadow is not _ShadowDecision.REGISTER:
                timer.set_status("SKIPPED")
                get_ducklake_register_data_imports_skipped_metric(team_id=inputs.team_id, reason=shadow.value).add(1)
                await logger.ainfo(
                    "The Gigahog shadow registration no longer applies after the gate passed", reason=shadow.value
                )
                return None
            return await _prepare_gigahog_registration(
                inputs, schema=schema, organization_id=organization_id, prepared_source_uri=prepared_source_uri
            )
        destination = await asyncio.to_thread(_registration_destination, organization_id)
        if destination is _Destination.GIGAHOG:
            return await _prepare_gigahog_registration(
                inputs, schema=schema, organization_id=organization_id, prepared_source_uri=prepared_source_uri
            )
        if destination is _Destination.SKIP:
            # The flag went off after the gate passed. A rollback must not show as a failed import, so the run ends
            # as the gate would have ended it.
            timer.set_status("SKIPPED")
            get_ducklake_register_data_imports_skipped_metric(team_id=inputs.team_id, reason="gigahog_not_enabled").add(
                1
            )
            await logger.ainfo(
                "Gigahog imports were turned off for the organization after the registration gate passed"
            )
            return None
        ducklake_schema_name = await database_sync_to_async(duckgres_data_imports_schema)(inputs.team_id)
        ducklake_table_name = await database_sync_to_async(duckgres_data_imports_table_name)(schema)
        engine_choice = await _registration_engine_for_team(
            inputs.team_id, organization_id, inputs.register_through_trino
        )
        engine = engine_choice.engine
        trino_canary = inputs.use_trino_canary and engine == ENGINE_TRINO
        await logger.ainfo(
            "Chose the DuckLake data imports registration engine",
            engine=engine,
            engine_source=engine_choice.source,
            trino_canary=trino_canary,
        )
        if engine == ENGINE_TRINO:
            landing_uri = _trino_landing_uri(
                await asyncio.to_thread(get_control_plane_data_path, organization_id),
                team_id=inputs.team_id,
                ducklake_schema_name=ducklake_schema_name,
                ducklake_table_name=ducklake_table_name,
                source_schema_id=str(inputs.schema_id),
                job_id=inputs.job_id,
                prepared_queryable_folder=inputs.prepared_queryable_folder,
            )
        else:
            landing_uri = await database_sync_to_async(_resolve_data_imports_landing_uri)(
                team_id=inputs.team_id,
                ducklake_schema_name=ducklake_schema_name,
                ducklake_table_name=ducklake_table_name,
                source_schema_id=str(inputs.schema_id),
                job_id=inputs.job_id,
                prepared_queryable_folder=inputs.prepared_queryable_folder,
            )
        return DuckLakeRegisterDataImportsMetadata(
            source_schema_id=str(schema.id),
            prepared_queryable_folder=inputs.prepared_queryable_folder,
            prepared_source_uri=prepared_source_uri,
            landing_uri=landing_uri,
            ducklake_schema_name=ducklake_schema_name,
            ducklake_table_name=ducklake_table_name,
            engine=engine,
            trino_canary=trino_canary,
            declared_columns=declared_columns(schema.table.columns),
        )


async def _prepare_gigahog_registration(
    inputs: DuckLakeRegisterDataImportsInputs,
    *,
    schema: ExternalDataSchema,
    organization_id: str,
    prepared_source_uri: str,
) -> DuckLakeRegisterDataImportsMetadata:
    assert schema.table is not None
    table_name = hoglake_import_table_name(schema.table.name)
    holder = await database_sync_to_async(_import_table_name_holder)(team_id=inputs.team_id, table_name=table_name)
    if holder is not None and holder != schema.table.id:
        raise ApplicationError(
            f"Import table {holder} of team {inputs.team_id} already holds the name '{table_name}' in Gigahog, so "
            "this import is not written there until it has a name of its own",
            non_retryable=True,
        )
    config = _gigahog_target_config()
    assert config is not None
    source_prefix = f"{schema.folder_path().strip('/')}/{inputs.prepared_queryable_folder}"
    await LOGGER.ainfo("Writing the data import to the team's Gigahog namespace", table=table_name)
    return DuckLakeRegisterDataImportsMetadata(
        source_schema_id=str(schema.id),
        prepared_queryable_folder=inputs.prepared_queryable_folder,
        prepared_source_uri=prepared_source_uri,
        landing_uri=gigahog_landing_uri(
            config.data_path,
            organization_id=organization_id,
            team_id=inputs.team_id,
            table_name=table_name,
            source_schema_id=str(inputs.schema_id),
            job_id=re.sub(r"[^A-Za-z0-9_-]", "_", str(inputs.job_id)),
            generation_token=_generation_token(inputs.prepared_queryable_folder, inputs.job_id),
        ),
        ducklake_schema_name=hoglake_schema(inputs.team_id),
        ducklake_table_name=table_name,
        engine=ENGINE_GIGAHOG,
        destination=inputs.destination,
        organization_id=organization_id,
        source_prefix=source_prefix,
    )


def _import_table_name_holder(*, team_id: int, table_name: str) -> uuid.UUID | None:
    """The import table that holds `table_name` in the team's Gigahog namespace: the earliest created one.

    HogQL does not keep import table names unique within a team, and Gigahog holds one table per name. A later import
    is refused from its first sync on, so the earliest one is the first holder and keeps syncing.
    """
    return earliest_import_table_named(team_id, table_name)


@activity.defn
def copy_and_register_ducklake_data_imports_activity(inputs: DuckLakeRegisterDataImportsActivityInputs) -> bool:
    activity_started_monotonic = time.monotonic()
    schema_id = inputs.metadata.source_schema_id
    _bind_registration_activity_context(team_id=inputs.team_id, schema_id=schema_id, job_id=inputs.job_id)
    logger = LOGGER.bind(
        schema_id=schema_id,
        job_id=inputs.job_id,
    )
    if not settings.TEST:
        close_old_connections()

    heartbeater = HeartbeaterSync(
        details=("ducklake_register_data_imports", inputs.metadata.source_schema_id),
        logger=logger,
    )
    if inputs.metadata.engine == ENGINE_GIGAHOG:
        return _copy_and_register_in_gigahog(
            inputs,
            heartbeater=heartbeater,
            logger=logger,
            schema_id=schema_id,
        )
    if inputs.metadata.engine == ENGINE_HOGLAKE:
        # Only a workflow that older code started during a deploy can carry this engine.
        raise ApplicationError(
            "The hoglake Trino import path was removed, so this registration cannot run", non_retryable=True
        )
    if inputs.metadata.engine == ENGINE_TRINO:
        return _copy_and_register_through_trino(
            inputs,
            heartbeater=heartbeater,
            logger=logger,
            schema_id=schema_id,
            activity_started_monotonic=activity_started_monotonic,
        )

    with heartbeater:
        landing_uri = _generation_scoped_landing_uri(
            inputs.metadata.landing_uri,
            job_id=inputs.job_id,
            prepared_queryable_folder=inputs.metadata.prepared_queryable_folder,
        )
        with _stage_timer(stage="copy", team_id=inputs.team_id, schema_id=schema_id):
            landing_paths, copied_bytes = _copy_prepared_parquet_files(
                inputs.metadata.prepared_source_uri,
                landing_uri,
            )
        try:
            with _connect_to_duckgres_for_team(inputs.team_id) as conn:
                cancel_delay = _duckgres_cancel_delay(activity_started_monotonic)
                with _cancel_duckgres_query_after(conn, cancel_delay) as cancel_requested:
                    registered_rows = _register_prepared_parquet_files(
                        inputs,
                        conn,
                        landing_paths,
                        cancel_requested=cancel_requested,
                    )
        except _StalePreparedGenerationError:
            _record_stale_generation_skip(team_id=inputs.team_id, schema_id=schema_id, logger=logger)
            return False

        _record_registration_metrics(
            team_id=inputs.team_id,
            schema_id=schema_id,
            file_count=len(landing_paths),
            row_count=registered_rows,
            copied_bytes=copied_bytes,
        )

        logger.info(
            "Copied, verified, and registered prepared Parquet files in DuckLake",
            ducklake_table=f"{inputs.metadata.ducklake_schema_name}.{inputs.metadata.ducklake_table_name}",
            file_count=len(landing_paths),
            landing_uri=landing_uri,
        )
        return True


def _record_stale_generation_skip(
    *, team_id: int, schema_id: str, logger: typing.Any, destination: str | None = None
) -> None:
    get_ducklake_register_data_imports_stale_metric(
        team_id=team_id, schema_id=schema_id, stage="publish", **_metric_destination(destination)
    ).add(1)
    logger.info("Skipping stale prepared Parquet generation before catalog swap")


def _record_registration_metrics(
    *,
    team_id: int,
    schema_id: str,
    file_count: int,
    row_count: int,
    copied_bytes: int,
    destination: str | None = None,
) -> None:
    get_ducklake_register_data_imports_files_metric(
        team_id=team_id, schema_id=schema_id, **_metric_destination(destination)
    ).record(float(file_count))
    get_ducklake_register_data_imports_rows_metric(
        team_id=team_id, schema_id=schema_id, **_metric_destination(destination)
    ).record(float(row_count))
    get_ducklake_register_data_imports_bytes_metric(
        team_id=team_id, schema_id=schema_id, **_metric_destination(destination)
    ).record(float(copied_bytes))


@frozen
class _RegistrationEngineChoice:
    engine: str
    source: typing.Literal["override", "flag", "duckgres_refusal", "default"]


async def _registration_engine_for_team(
    team_id: int, organization_id: str, register_through_trino: bool | None
) -> _RegistrationEngineChoice:
    if register_through_trino is not None:
        return _RegistrationEngineChoice(
            engine=ENGINE_TRINO if register_through_trino else ENGINE_DUCKGRES, source="override"
        )
    if await asyncio.to_thread(data_imports_through_trino, organization_id):
        return _RegistrationEngineChoice(engine=ENGINE_TRINO, source="flag")
    if is_dev_mode():
        return _RegistrationEngineChoice(engine=ENGINE_DUCKGRES, source="default")
    # data_imports_through_trino returns False when the flag evaluation fails, so an org without a duckgres server
    # must retry instead of falling back to an engine it cannot use.
    server = await database_sync_to_async(get_duckgres_server_by_team_org)(team_id)
    if server is None:
        raise ApplicationError(
            f"The Trino engine could not be confirmed for team {team_id} and its organization has no duckgres server",
            non_retryable=False,
        )
    # The copy activity copies files before it connects to duckgres, so the engine is decided here, not at connect time.
    if await asyncio.to_thread(probe_duckgres_organization, server) is DuckgresOrganizationStatus.REFUSED:
        return _RegistrationEngineChoice(engine=ENGINE_TRINO, source="duckgres_refusal")
    return _RegistrationEngineChoice(engine=ENGINE_DUCKGRES, source="default")


def _trino_landing_uri(
    data_path: str | None,
    *,
    team_id: int,
    ducklake_schema_name: str,
    ducklake_table_name: str,
    source_schema_id: str,
    job_id: str,
    prepared_queryable_folder: str,
) -> str:
    if not data_path:
        # The control plane returns no path both when it is unreachable and when it names no bucket. The gate
        # already found the Trino target ready, so the prepare activity retries.
        raise ApplicationError(f"No DuckLake data path available for team {team_id}", non_retryable=False)
    safe_job_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(job_id))
    generation_token = _generation_token(prepared_queryable_folder, job_id)
    return (
        f"{data_path}{_TRINO_IMPORTS_PREFIX}/{ducklake_schema_name}/{ducklake_table_name}/"
        f"{source_schema_id}/{safe_job_id}/{generation_token}"
    )


def _finish_prepared_registration(
    inputs: DuckLakeRegisterDataImportsActivityInputs | GigahogCopyAndRegisterInputs,
    *,
    published: bool,
    row_count: int,
    landing_uri: str,
    landing_paths: list[str],
    copied_bytes: int,
    schema_id: str,
    logger: typing.Any,
    message: str,
    table_field: str,
    delete_landing_files: Callable[[], None],
) -> bool:
    if not published:
        delete_landing_files()
        _record_stale_generation_skip(
            team_id=inputs.team_id, schema_id=schema_id, logger=logger, destination=inputs.metadata.destination
        )
        return False

    _record_registration_metrics(
        team_id=inputs.team_id,
        schema_id=schema_id,
        file_count=len(landing_paths),
        row_count=row_count,
        copied_bytes=copied_bytes,
        destination=inputs.metadata.destination,
    )
    metadata = inputs.metadata
    logger.info(
        message,
        **{table_field: f"{metadata.ducklake_schema_name}.{metadata.ducklake_table_name}"},
        file_count=len(landing_paths),
        landing_uri=landing_uri,
    )
    return True


def _source_prefix_from_prepared_uri(prepared_source_uri: str) -> str | None:
    if "/dlt/" not in prepared_source_uri:
        return None
    return prepared_source_uri.split("/dlt/", 1)[1].strip("/")


@activity.defn
def mint_gigahog_import_lease_activity(inputs: MintGigahogImportLeaseInputs) -> str | None:
    """Control-plane activity: verify generation freshness and mint a short-lived Gigahog import lease in Hogtower."""
    schema_id = inputs.metadata.source_schema_id
    _bind_registration_activity_context(team_id=inputs.team_id, schema_id=schema_id, job_id=inputs.job_id)
    logger = LOGGER.bind(schema_id=schema_id, job_id=inputs.job_id)
    if not settings.TEST:
        close_old_connections()

    publish_check_inputs = DuckLakeRegisterDataImportsActivityInputs(
        team_id=inputs.team_id,
        job_id=inputs.job_id,
        metadata=inputs.metadata,
    )
    if not _should_publish_prepared_generation(publish_check_inputs):
        _record_stale_generation_skip(
            team_id=inputs.team_id, schema_id=schema_id, logger=logger, destination=inputs.metadata.destination
        )
        return None

    config = _gigahog_target_config()
    if config is None:
        raise ApplicationError("This worker has no GIGAHOG_URL to mint an import lease for", non_retryable=True)
    if not hogtower.is_configured():
        raise ApplicationError("HOGTOWER_API_URL is required to mint Gigahog import leases", non_retryable=True)

    organization_id = inputs.metadata.organization_id or str(_get_org_id_for_team(inputs.team_id))
    source_prefix = inputs.metadata.source_prefix or _source_prefix_from_prepared_uri(
        inputs.metadata.prepared_source_uri
    )
    if not source_prefix:
        raise ApplicationError(
            f"Unable to derive source_prefix from '{inputs.metadata.prepared_source_uri}'", non_retryable=True
        )

    response = hogtower.create_gigahog_import_lease(
        organization_id,
        catalog=config.catalog,
        team_id=inputs.team_id,
        table_name=inputs.metadata.ducklake_table_name,
        source_prefix=source_prefix,
        job_id=inputs.job_id,
        ttl_seconds=_GIGAHOG_LEASE_TTL_SECONDS,
    )
    if not response.ok:
        retryable = response.status_code == 429 or response.status_code >= 500
        raise ApplicationError(
            f"Hogtower refused Gigahog import lease (HTTP {response.status_code}): {response.text}",
            non_retryable=not retryable,
        )
    body = response.json()
    lease_id = body.get("lease_id") if isinstance(body, dict) else None
    if not lease_id:
        raise ApplicationError("Hogtower returned no lease_id in gigahog-import-leases response", non_retryable=False)
    return str(lease_id)


@activity.defn
def copy_and_register_gigahog_data_imports_activity(inputs: GigahogCopyAndRegisterInputs) -> bool:
    """Stateless data-plane activity: exchange an import lease + projected OIDC token, copy Parquet, and commit."""
    schema_id = inputs.metadata.source_schema_id
    _bind_registration_activity_context(team_id=inputs.team_id, schema_id=schema_id, job_id=inputs.job_id)
    logger = LOGGER.bind(schema_id=schema_id, job_id=inputs.job_id)
    config = _gigahog_lease_config(inputs.lease_id)
    if config is None:
        raise ApplicationError("This worker has no GIGAHOG_URL to write the data import to", non_retryable=True)
    organization_id = inputs.metadata.organization_id
    if not organization_id:
        raise ApplicationError("Missing organization_id in Gigahog import metadata", non_retryable=True)
    heartbeater = HeartbeaterSync(
        details=("gigahog_register_data_imports", schema_id),
        logger=logger,
    )
    return _run_gigahog_copy_and_register(
        inputs,
        config=config,
        organization_id=organization_id,
        attempt_token=inputs.attempt_token,
        should_publish=lambda: True,
        heartbeater=heartbeater,
        logger=logger,
        schema_id=schema_id,
    )


def _copy_and_register_in_gigahog(
    inputs: DuckLakeRegisterDataImportsActivityInputs,
    *,
    heartbeater: HeartbeaterSync,
    logger: typing.Any,
    schema_id: str,
) -> bool:
    config = _gigahog_config()
    if config is None:
        raise ApplicationError("This worker has no GIGAHOG_URL to write the data import to", non_retryable=True)
    registration_names = inputs.registration_table_names or _new_registration_table_names()
    # The workflow mints the names and records them in its history, so the token, which keys the commit's
    # idempotency, stays the same for this registration.
    attempt_token = registration_names.shadow_name.removeprefix(_SHADOW_TABLE_PREFIX)
    organization_id = inputs.metadata.organization_id or str(_get_org_id_for_team(inputs.team_id))
    return _run_gigahog_copy_and_register(
        inputs,
        config=config,
        organization_id=organization_id,
        attempt_token=attempt_token,
        should_publish=lambda: _should_publish_prepared_generation(inputs),
        heartbeater=heartbeater,
        logger=logger,
        schema_id=schema_id,
    )


def _run_gigahog_copy_and_register(
    inputs: DuckLakeRegisterDataImportsActivityInputs | GigahogCopyAndRegisterInputs,
    *,
    config: GigahogConfig,
    organization_id: str,
    attempt_token: str,
    should_publish: Callable[[], bool],
    heartbeater: HeartbeaterSync,
    logger: typing.Any,
    schema_id: str,
) -> bool:
    metadata = inputs.metadata
    generation_uri = _generation_scoped_landing_uri(
        metadata.landing_uri,
        job_id=inputs.job_id,
        prepared_queryable_folder=metadata.prepared_queryable_folder,
    )
    landing_uri = f"{generation_uri}/{attempt_token}/{uuid.uuid4().hex[:16]}"

    commit_started = False

    def mark_commit_started() -> None:
        nonlocal commit_started
        commit_started = True

    with heartbeater, GigahogClient(config, team_id=inputs.team_id) as client:
        require_gigahog_namespace(client, organization_id=organization_id, team_id=inputs.team_id)

        def delete_landing_files() -> None:
            _delete_gigahog_landing_files(client, landing_uri, logger=logger)

        try:
            # The worker's own role cannot write to Gigahog, so every S3 call uses the team's session. A filesystem's
            # credentials cannot be renewed, so the copy gets a session with its full lifetime.
            with _stage_timer(
                stage="copy", team_id=inputs.team_id, schema_id=schema_id, destination=metadata.destination
            ):
                landing_paths, copied_bytes = _copy_prepared_parquet_files(
                    metadata.prepared_source_uri,
                    landing_uri,
                    s3=gigahog_team_filesystem(client, fresh=True),
                    max_files=REPLACEMENT_MAX_FILES,
                )
            with _stage_timer(
                stage="register", team_id=inputs.team_id, schema_id=schema_id, destination=metadata.destination
            ):
                result = register_prepared_files_in_gigahog(
                    config=config,
                    organization_id=organization_id,
                    team_id=inputs.team_id,
                    table_name=metadata.ducklake_table_name,
                    attempt_token=attempt_token,
                    landing_uri=landing_uri,
                    landing_paths=landing_paths,
                    hive_partition_columns=_hive_partition_columns(landing_uri, landing_paths),
                    filesystem=gigahog_team_filesystem(client),
                    object_store=_GigahogTeamObjectStore(client),
                    should_publish=should_publish,
                    before_commit=mark_commit_started,
                    client=client,
                )
        except Exception as error:
            # No table references this execution's files before the commit or after Gigahog refuses it, and no other
            # execution writes here. A commit with an unknown outcome may reference them, so they stay.
            if not commit_started or gigahog_commit_refused(error):
                delete_landing_files()
            raise
        if result.replaced_through_write_path:
            # The table references the copies below the new definition's write path, not these files.
            delete_landing_files()
        return _finish_prepared_registration(
            inputs,
            published=result.published,
            row_count=result.row_count,
            landing_uri=landing_uri,
            landing_paths=landing_paths,
            copied_bytes=copied_bytes,
            schema_id=schema_id,
            logger=logger,
            message="Copied prepared Parquet files to Gigahog and committed them",
            table_field="gigahog_table",
            delete_landing_files=delete_landing_files,
        )


class _GigahogTeamObjectStore:
    """The copies and deletes of a Gigahog replacement, on the team's S3 session."""

    def __init__(self, client: GigahogClient) -> None:
        self._client = client

    def copy(self, sources: Sequence[str], destinations: Sequence[str]) -> None:
        # A filesystem's credentials cannot be renewed, so the copy gets a session with its full lifetime. A new
        # filesystem also starts with an empty listing cache, which s3fs reads the details of each source from.
        gigahog_team_filesystem(self._client, fresh=True).copy(
            [path.removeprefix("s3://") for path in sources],
            [path.removeprefix("s3://") for path in destinations],
            batch_size=S3_COPY_BATCH_SIZE,
        )

    def delete(self, paths: Sequence[str]) -> None:
        if paths:
            gigahog_team_filesystem(self._client).rm([path.removeprefix("s3://") for path in paths])


def _delete_gigahog_landing_files(client: GigahogClient, landing_uri: str, *, logger: typing.Any) -> None:
    try:
        filesystem = gigahog_team_filesystem(client)
    except Exception as error:
        logger.warning("Failed to get the team's S3 session to delete Gigahog landing files", error=str(error))
        capture_exception(error)
        return
    _delete_trino_landing_files(landing_uri, logger=logger, s3=filesystem)


def _copy_and_register_through_trino(
    inputs: DuckLakeRegisterDataImportsActivityInputs,
    *,
    heartbeater: HeartbeaterSync,
    logger: typing.Any,
    schema_id: str,
    activity_started_monotonic: float,
) -> bool:
    metadata = inputs.metadata
    registration_names = inputs.registration_table_names or _new_trino_registration_table_names(
        dt.datetime.now(dt.UTC), uuid.uuid4().hex[:16]
    )
    minted_at = staging_table_minted_at(registration_names.shadow_name)
    if minted_at is not None and dt.datetime.now(dt.UTC) - minted_at > _TRINO_MAX_START_DELAY:
        raise ApplicationError(
            f"The registration started {dt.datetime.now(dt.UTC) - minted_at} after its staging table name was minted, "
            "so the stale-table sweep could drop the table while it loads",
            non_retryable=True,
        )
    attempt_token = registration_names.shadow_name.removeprefix(_SHADOW_TABLE_PREFIX)
    generation_uri = _generation_scoped_landing_uri(
        metadata.landing_uri,
        job_id=inputs.job_id,
        prepared_queryable_folder=metadata.prepared_queryable_folder,
    )
    landing_uri = f"{generation_uri}/{attempt_token}/{uuid.uuid4().hex[:16]}"
    organization_id = str(_get_org_id_for_team(inputs.team_id))

    add_files_started = False

    def mark_add_files_started() -> None:
        nonlocal add_files_started
        add_files_started = True

    with heartbeater:
        try:
            with _stage_timer(stage="copy", team_id=inputs.team_id, schema_id=schema_id):
                landing_paths, copied_bytes = _copy_prepared_parquet_files(metadata.prepared_source_uri, landing_uri)
            cancel_delay = _duckgres_cancel_delay(activity_started_monotonic)
            with _stage_timer(stage="register", team_id=inputs.team_id, schema_id=schema_id):
                result = register_prepared_files_through_trino(
                    organization_id=organization_id,
                    team_id=inputs.team_id,
                    schema_id=uuid.UUID(schema_id),
                    ducklake_schema=metadata.ducklake_schema_name,
                    ducklake_table=metadata.ducklake_table_name,
                    shadow_name=registration_names.shadow_name,
                    attempt_token=attempt_token,
                    landing_paths=landing_paths,
                    hive_partition_columns=_hive_partition_columns(landing_uri, landing_paths),
                    filesystem=get_s3_client(),
                    should_publish=lambda: _should_publish_prepared_generation(inputs),
                    before_add_files=mark_add_files_started,
                    deadline_monotonic=None if cancel_delay is None else time.monotonic() + cancel_delay,
                    canary=metadata.trino_canary,
                    declared_columns=metadata.declared_columns,
                )
        except Exception:
            # No table can reference this execution's files before it adds them, and no other execution writes
            # into this folder.
            if not add_files_started:
                _delete_trino_landing_files(landing_uri, logger=logger)
            raise
        if not result.published:
            _record_stale_generation_skip(team_id=inputs.team_id, schema_id=schema_id, logger=logger)
            return False

        _record_registration_metrics(
            team_id=inputs.team_id,
            schema_id=schema_id,
            file_count=len(landing_paths),
            row_count=result.row_count,
            copied_bytes=copied_bytes,
        )
        logger.info(
            "Copied, verified, and registered prepared Parquet files in DuckLake through Trino",
            ducklake_table=f"{metadata.ducklake_schema_name}.{metadata.ducklake_table_name}",
            file_count=len(landing_paths),
            landing_uri=landing_uri,
        )
        return True


def _trino_landing_files(landing_uri: str, *, s3: typing.Any = None) -> list[str]:
    s3 = get_s3_client() if s3 is None else s3
    # The trailing slash keeps the listing inside this execution's folder.
    prefix = landing_uri.removeprefix("s3://").rstrip("/") + "/"
    s3.invalidate_cache(prefix)
    return list(_find_under(s3, prefix))


def _find_under(s3: typing.Any, folder: str, *, detail: bool = False) -> typing.Any:
    """`s3.find(folder)`, where an empty folder lists as empty.

    When a listing is empty, s3fs looks the folder up as an object, and S3 answers that HeadObject with 403, not 404,
    to a session whose ListBucket grant is limited to a prefix, as the team's Gigahog session is. Listing again with
    the folder as `prefix` skips that lookup, so an empty answer there means the folder is empty, and a refusal there
    is a real one.
    """
    try:
        return s3.find(folder, detail=detail)
    except PermissionError:
        parent, name = folder.rstrip("/").rsplit("/", 1)
        if s3.find(parent, prefix=f"{name}/", detail=detail):
            raise
        return {} if detail else []


def _delete_trino_landing_files(landing_uri: str, *, logger: typing.Any, s3: typing.Any = None) -> None:
    try:
        s3 = get_s3_client() if s3 is None else s3
        paths = _trino_landing_files(landing_uri, s3=s3)
        if paths:
            s3.rm(paths)
        remaining = _trino_landing_files(landing_uri, s3=s3)
        if remaining:
            raise RuntimeError(f"{len(remaining)} files remain after the delete")
        logger.info(
            "Deleted the files of a registration attempt that added none of them",
            landing_uri=landing_uri,
            file_count=len(paths),
        )
    except Exception as error:
        logger.warning(
            "Failed to delete the files of a registration attempt that added none of them",
            landing_uri=landing_uri,
            error=str(error),
        )
        capture_exception(error)


def _is_valid_queryable_folder(queryable_folder: str) -> bool:
    return bool(queryable_folder) and "/" not in queryable_folder and queryable_folder not in {".", ".."}


# `<table>__query_<epoch_seconds>[_<8 hex>]`, produced by prepare_s3_files_for_querying.
_GENERATION_SUFFIX_PATTERN = re.compile(r"__query_(\d+(?:_[0-9a-f]{8})?)$")


def _timestamped_generation(prepared_queryable_folder: str) -> str | None:
    match = _GENERATION_SUFFIX_PATTERN.search(prepared_queryable_folder)
    return match.group(1) if match else None


def _generation_token(prepared_queryable_folder: str, job_id: str) -> str:
    timestamped = _timestamped_generation(prepared_queryable_folder)
    if timestamped is not None:
        return timestamped
    # A fixed folder name (a rotation slot, or the legacy `__query` folder) is reused by later syncs,
    # so the name alone does not identify a generation; the job that published it does.
    return hashlib.sha256(f"{prepared_queryable_folder}:{job_id}".encode()).hexdigest()[:12]


def build_register_data_imports_workflow_id(
    *, team_id: int, schema_id: str, destination: typing.Literal["gigahog"] | None = None
) -> str:
    """Workflow id for one in-flight registration per schema.

    Callers treat WorkflowAlreadyStartedError as "already running" and drop the
    trigger. Job and generation stay out of the id so a later sync cannot start
    until this run finishes. The next import after that can start and pick up
    the latest prepared folder. A shadow run has its own id, so it can run beside the primary run for the same schema.
    """
    workflow_id = f"ducklake-register-data-imports-{team_id}-{schema_id}"
    return f"{workflow_id}-{destination}" if destination else workflow_id


def _resolve_data_imports_landing_uri(
    *,
    team_id: int,
    ducklake_schema_name: str,
    ducklake_table_name: str,
    source_schema_id: str,
    job_id: str,
    prepared_queryable_folder: str,
) -> str:
    if is_dev_mode():
        bucket = get_config().get("DUCKLAKE_BUCKET")
    else:
        server = get_duckgres_server_by_team_org(team_id)
        bucket = server.bucket if server is not None else None
    if not bucket:
        raise ApplicationError(f"No S3 bucket configured for team {team_id}", non_retryable=True)

    safe_job_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(job_id))
    job_landing_uri = (
        f"s3://{bucket}/{ducklake_schema_name}/{ducklake_table_name}/"
        f"{DATA_IMPORTS_GENERATIONS_PREFIX}/{source_schema_id}/{safe_job_id}"
    )
    return _generation_scoped_landing_uri(
        job_landing_uri,
        job_id=job_id,
        prepared_queryable_folder=prepared_queryable_folder,
    )


def _generation_scoped_landing_uri(
    landing_uri: str,
    *,
    job_id: str,
    prepared_queryable_folder: str,
) -> str:
    normalized_uri = landing_uri.rstrip("/")
    safe_job_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(job_id))
    generation_token = _generation_token(prepared_queryable_folder, job_id)
    generation_suffix = f"/{safe_job_id}/{generation_token}"
    if normalized_uri.endswith(generation_suffix):
        return normalized_uri
    if normalized_uri.endswith(f"/{safe_job_id}"):
        # Activity inputs can outlive worker deployments, so accept a recorded job-scoped URI.
        return f"{normalized_uri}/{generation_token}"
    raise ApplicationError("DuckLake landing URI does not match the registration job", non_retryable=True)


def _copy_prepared_parquet_files(
    source_uri: str, landing_uri: str, *, s3: typing.Any = None, max_files: int | None = None
) -> tuple[list[str], int]:
    source_prefix = source_uri.removeprefix("s3://").rstrip("/")
    landing_prefix = landing_uri.removeprefix("s3://").rstrip("/")
    s3 = get_s3_client() if s3 is None else s3
    # The client is cached per thread for the life of the worker, and its listings never expire.
    # s3fs find() never replaces a listing that is already cached, and copy() reads the details of
    # each source file from that listing. A rotating prepared folder that was rewritten with new
    # file names would fail with FileNotFoundError, so start from an empty cache.
    s3.invalidate_cache()
    found = _find_under(s3, source_prefix, detail=True)
    source_paths = list(found.keys()) if isinstance(found, dict) else list(found)
    parquet_paths = sorted(str(path) for path in source_paths if str(path).lower().endswith(".parquet"))
    if not parquet_paths:
        raise ApplicationError(f"No prepared Parquet files found under {source_uri}", non_retryable=True)
    if max_files is not None and len(parquet_paths) > max_files:
        raise ApplicationError(
            f"The generation has {len(parquet_paths)} files, and the destination takes at most {max_files} per "
            "registration",
            non_retryable=True,
        )

    source_copy_paths: list[str] = []
    landing_copy_paths: list[str] = []
    landing_paths: list[str] = []
    for source_path_value in parquet_paths:
        source_path = source_path_value.removeprefix("s3://")
        relative_path = source_path.removeprefix(f"{source_prefix}/")
        if relative_path == source_path or relative_path.startswith("../"):
            raise ApplicationError(f"Prepared file escaped source prefix: {source_path}", non_retryable=True)
        landing_path = f"{landing_prefix}/{relative_path}"
        source_copy_paths.append(source_path)
        landing_copy_paths.append(landing_path)
        landing_paths.append(f"s3://{landing_path}")

    s3.copy(source_copy_paths, landing_copy_paths, batch_size=S3_COPY_BATCH_SIZE)

    copied_bytes = 0
    if isinstance(found, dict):
        copied_bytes = sum(
            int(details.get("Size", 0))
            for path, details in found.items()
            if str(path).lower().endswith(".parquet") and isinstance(details, dict)
        )

    return landing_paths, copied_bytes


def _current_prepared_queryable_folder(inputs: DuckLakeRegisterDataImportsActivityInputs) -> str | None:
    try:
        schema = ExternalDataSchema.objects.select_related("table").get(
            id=inputs.metadata.source_schema_id,
            team_id=inputs.team_id,
        )
    except ExternalDataSchema.DoesNotExist:
        return None
    if schema.table is None:
        return None
    return schema.table.queryable_folder


def _prepared_generation_is_current(inputs: DuckLakeRegisterDataImportsActivityInputs) -> bool:
    return _current_prepared_queryable_folder(inputs) == inputs.metadata.prepared_queryable_folder


def _publishing_job_id(*, team_id: int, schema_uuid: uuid.UUID, prepared_queryable_folder: str) -> str | None:
    return query_folder_publishing_job_id(
        team_id=team_id, schema_id=schema_uuid, queryable_folder=prepared_queryable_folder
    )


def _register_completed_for_generation(
    *,
    team_id: int,
    schema_id: str,
    prepared_queryable_folder: str,
    destination: typing.Literal["gigahog"] | None = None,
) -> bool:
    try:
        schema_uuid = uuid.UUID(schema_id)
    except ValueError:
        return False
    token = _timestamped_generation(prepared_queryable_folder)
    if token is None:
        # A fixed folder name needs the job that published the current generation. Without that
        # record nothing can prove the newer generation landed, so this one is published.
        publishing_job_id = _publishing_job_id(
            team_id=team_id, schema_uuid=schema_uuid, prepared_queryable_folder=prepared_queryable_folder
        )
        if publishing_job_id is None:
            return False
        token = _generation_token(prepared_queryable_folder, publishing_job_id)
    return (
        ManagedWarehouseSourceJob.objects.for_team(team_id)
        .filter(
            schema_id=schema_uuid,
            workflow_type=_register_workflow_type(destination).value,
            status=ManagedWarehouseSourceJob.Status.COMPLETED,
            attempt_id__endswith=f":{token}",
        )
        .exists()
    )


def _should_publish_prepared_generation(inputs: DuckLakeRegisterDataImportsActivityInputs) -> bool:
    # A newer folder appearing mid-run is the common case for large generations.
    # Aborting after ducklake_add_data_files leaves the live table unchanged and
    # the next run can lose the same race. Publish this verified snapshot unless
    # the newer folder has already landed, so the live table does not move backward.
    if _prepared_generation_is_current(inputs):
        return True
    current_folder = _current_prepared_queryable_folder(inputs)
    if current_folder is None:
        return False
    return not _register_completed_for_generation(
        team_id=inputs.team_id,
        schema_id=inputs.metadata.source_schema_id,
        prepared_queryable_folder=current_folder,
        destination=inputs.metadata.destination,
    )


@contextlib.contextmanager
def _connect_to_duckgres_for_team(team_id: int) -> Iterator[psycopg.Connection]:
    if is_dev_mode():
        conninfo = make_duckgres_conninfo(team_id, application_name="ducklake-register")
        with psycopg.connect(conninfo, autocommit=True, options=_DUCKGRES_REGISTER_WORKER_OPTIONS) as conn:
            yield conn
        return

    organization_id = _get_org_id_for_team(team_id)
    server = get_duckgres_server_for_organization(organization_id)
    if server is None:
        raise ApplicationError(f"No DuckgresServer configured for team {team_id}", non_retryable=True)
    with connect_to_duckgres(
        server,
        application_name="ducklake-register",
        options=_DUCKGRES_REGISTER_WORKER_OPTIONS,
    ) as conn:
        yield conn


def _duckgres_cancel_delay(activity_started_monotonic: float) -> float | None:
    try:
        start_to_close_timeout = activity.info().start_to_close_timeout
    except RuntimeError:
        return None
    if start_to_close_timeout is None:
        return None

    elapsed = time.monotonic() - activity_started_monotonic
    return max(0.0, start_to_close_timeout.total_seconds() - elapsed - _DUCKGRES_CANCEL_MARGIN.total_seconds())


@contextlib.contextmanager
def _cancel_duckgres_query_after(
    conn: psycopg.Connection,
    delay_seconds: float | None,
) -> Iterator[threading.Event]:
    cancel_requested = threading.Event()
    if delay_seconds is None:
        yield cancel_requested
        return
    if delay_seconds <= 0:
        raise TimeoutError("Duckgres registration started too close to the Temporal activity deadline")

    stop_canceling = threading.Event()

    def cancel_query() -> None:
        if stop_canceling.is_set():
            return
        cancel_requested.set()
        LOGGER.warning("Canceling Duckgres query before Temporal activity timeout")
        cancellation_failure_logged = False
        for attempt in range(_DUCKGRES_CANCEL_MAX_ATTEMPTS):
            if stop_canceling.is_set():
                return
            try:
                conn.cancel_safe(timeout=_DUCKGRES_CANCEL_TIMEOUT_SECONDS)
            except Exception:
                if not cancellation_failure_logged:
                    LOGGER.exception("Failed to cancel Duckgres query before Temporal activity timeout")
                    cancellation_failure_logged = True
            if attempt == _DUCKGRES_CANCEL_MAX_ATTEMPTS - 1:
                LOGGER.error("Stopped retrying Duckgres query cancellation before Temporal activity timeout")
                return
            if stop_canceling.wait(_DUCKGRES_CANCEL_RETRY_SECONDS):
                return

    timer = threading.Timer(delay_seconds, cancel_query)
    timer.daemon = True
    timer.start()
    try:
        yield cancel_requested
    finally:
        stop_canceling.set()
        timer.cancel()
        timer.join(timeout=_DUCKGRES_CANCEL_TIMEOUT_SECONDS + 1)


def _raise_if_duckgres_cancel_requested(cancel_requested: threading.Event | None) -> None:
    if cancel_requested is not None and cancel_requested.is_set():
        raise TimeoutError("Duckgres registration reached the Temporal activity deadline")


def _add_data_files_path_batches(landing_paths: Sequence[str], *, batch_size: int | None = None) -> list[list[str]]:
    resolved_batch_size = _ADD_DATA_FILES_BATCH_SIZE if batch_size is None else batch_size
    if resolved_batch_size < 1:
        raise ValueError("add_data_files batch size must be at least 1")
    return [
        list(landing_paths[index : index + resolved_batch_size])
        for index in range(0, len(landing_paths), resolved_batch_size)
    ]


def _duckdb_varchar_list_literal(values: Sequence[str]) -> psql.Composed:
    return psql.SQL("[{}]").format(psql.SQL(", ").join(psql.Literal(value) for value in values))


def _add_declared_columns_missing_from_files(
    conn: psycopg.Connection,
    schema_name: str,
    table_name: str,
    declared: Sequence[DeclaredColumn],
    *,
    cancel_requested: threading.Event | None,
) -> None:
    """Add each declared column that the table, created from the file columns, lacks.

    ducklake_add_data_files with allow_missing reads a column that a file lacks as NULL. The additions share one
    transaction, because on the autocommit connection each one is its own DuckLake snapshot and catalog commit.
    """
    if not declared:
        return
    _raise_if_duckgres_cancel_requested(cancel_requested)
    cursor = conn.execute(
        psql.SQL("SELECT * FROM {}.{} LIMIT 0").format(psql.Identifier(schema_name), psql.Identifier(table_name))
    )
    file_columns = [column.name for column in cursor.description or ()]
    missing = columns_missing_from_files(declared, file_columns)
    if not missing:
        return
    with conn.transaction():
        for column in missing:
            _raise_if_duckgres_cancel_requested(cancel_requested)
            conn.execute(
                psql.SQL("ALTER TABLE {}.{} ADD COLUMN {} {}").format(
                    psql.Identifier(schema_name),
                    psql.Identifier(table_name),
                    psql.Identifier(column.name),
                    # The type comes from a fixed mapping, so it is safe to put in the statement as SQL.
                    psql.SQL(duckdb_type_for_clickhouse(column.clickhouse_type)),
                )
            )


def _register_prepared_parquet_files(
    inputs: DuckLakeRegisterDataImportsActivityInputs,
    conn: psycopg.Connection,
    landing_paths: list[str],
    *,
    cancel_requested: threading.Event | None = None,
) -> int:
    schema_name = inputs.metadata.ducklake_schema_name
    table_name = inputs.metadata.ducklake_table_name
    registration_names = inputs.registration_table_names or _new_registration_table_names()
    landing_uri = _generation_scoped_landing_uri(
        inputs.metadata.landing_uri,
        job_id=inputs.job_id,
        prepared_queryable_folder=inputs.metadata.prepared_queryable_folder,
    )
    parquet_glob = psql.Literal(f"{landing_uri}/{_PARQUET_FILE_GLOB}")
    partition_columns = _hive_partition_columns(landing_uri, landing_paths)

    _raise_if_duckgres_cancel_requested(cancel_requested)
    setup_duckgres_session(conn, extensions=("ducklake", "httpfs"))
    shadow_is_published = False
    publish_attempted = False
    try:
        with _stage_timer(stage="register", team_id=inputs.team_id, schema_id=inputs.metadata.source_schema_id):
            _raise_if_duckgres_cancel_requested(cancel_requested)
            conn.execute(psql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(psql.Identifier(schema_name)))
            _raise_if_duckgres_cancel_requested(cancel_requested)
            conn.execute(
                psql.SQL(
                    "CREATE TABLE {}.{} AS SELECT * FROM "
                    "read_parquet({}, union_by_name=true, hive_partitioning=true) LIMIT 0"
                ).format(
                    psql.Identifier(schema_name),
                    psql.Identifier(registration_names.shadow_name),
                    parquet_glob,
                )
            )
            _add_declared_columns_missing_from_files(
                conn,
                schema_name,
                registration_names.shadow_name,
                inputs.metadata.declared_columns,
                cancel_requested=cancel_requested,
            )
            if partition_columns:
                _raise_if_duckgres_cancel_requested(cancel_requested)
                conn.execute(
                    psql.SQL("ALTER TABLE {}.{} SET PARTITIONED BY ({})").format(
                        psql.Identifier(schema_name),
                        psql.Identifier(registration_names.shadow_name),
                        psql.SQL(", ").join(psql.Identifier(column) for column in partition_columns),
                    )
                )
            _raise_if_duckgres_cancel_requested(cancel_requested)
            for path_batch in _add_data_files_path_batches(landing_paths):
                _raise_if_duckgres_cancel_requested(cancel_requested)
                conn.execute(
                    psql.SQL(
                        "CALL ducklake_add_data_files({}, {}, {}, schema => {}, "
                        "allow_missing => true, hive_partitioning => true)"
                    ).format(
                        psql.Literal("ducklake"),
                        psql.Literal(registration_names.shadow_name),
                        _duckdb_varchar_list_literal(path_batch),
                        psql.Literal(schema_name),
                    )
                )

        with _stage_timer(stage="verify", team_id=inputs.team_id, schema_id=inputs.metadata.source_schema_id):
            _raise_if_duckgres_cancel_requested(cancel_requested)
            source_row = conn.execute(
                psql.SQL("SELECT count(*) FROM read_parquet({}, union_by_name=true, hive_partitioning=true)").format(
                    parquet_glob
                )
            ).fetchone()
            _raise_if_duckgres_cancel_requested(cancel_requested)
            registered_row = conn.execute(
                psql.SQL("SELECT count(*) FROM {}.{}").format(
                    psql.Identifier(schema_name),
                    psql.Identifier(registration_names.shadow_name),
                )
            ).fetchone()
            source_count = int(source_row[0]) if source_row else 0
            registered_count = int(registered_row[0]) if registered_row else 0
            if source_count != registered_count:
                raise ApplicationError(
                    "DuckLake prepared-file registration row count mismatch: "
                    f"source={source_count}, registered={registered_count}",
                    non_retryable=True,
                )

        generation_is_stale = False
        with _stage_timer(stage="publish", team_id=inputs.team_id, schema_id=inputs.metadata.source_schema_id) as timer:
            _raise_if_duckgres_cancel_requested(cancel_requested)
            if _should_publish_prepared_generation(inputs):
                _raise_if_duckgres_cancel_requested(cancel_requested)
                publish_attempted = True
                # Keep this transaction limited to publication. DuckLake flushes staged file
                # metadata at commit, so including registration makes the catalog commit expensive.
                with conn.transaction():
                    conn.execute(
                        psql.SQL("ALTER TABLE IF EXISTS {}.{} RENAME TO {}").format(
                            psql.Identifier(schema_name),
                            psql.Identifier(table_name),
                            psql.Identifier(registration_names.previous_name),
                        )
                    )
                    _raise_if_duckgres_cancel_requested(cancel_requested)
                    conn.execute(
                        psql.SQL("ALTER TABLE {}.{} RENAME TO {}").format(
                            psql.Identifier(schema_name),
                            psql.Identifier(registration_names.shadow_name),
                            psql.Identifier(table_name),
                        )
                    )
                shadow_is_published = True
            else:
                timer.set_status("STALE")
                generation_is_stale = True

        if generation_is_stale:
            raise _StalePreparedGenerationError

        return registered_count
    finally:
        cleanup_names = [registration_names.previous_name] if publish_attempted else []
        if not shadow_is_published:
            cleanup_names.insert(0, registration_names.shadow_name)
        _cleanup_registration_tables(conn, schema_name, cleanup_names)


@dataclasses.dataclass(frozen=True, kw_only=True)
class RegistrationTableNames:
    shadow_name: str
    previous_name: str


def registration_table_names_from_token(attempt_token: str) -> RegistrationTableNames:
    return RegistrationTableNames(
        shadow_name=f"{_SHADOW_TABLE_PREFIX}{attempt_token}",
        previous_name=f"__ph_previous_{attempt_token}",
    )


def _new_registration_table_names() -> RegistrationTableNames:
    return registration_table_names_from_token(uuid.uuid4().hex)


def _new_trino_registration_table_names(minted_at: dt.datetime, token: str) -> RegistrationTableNames:
    shadow_name = staging_table_name(minted_at, token)
    return registration_table_names_from_token(shadow_name.removeprefix(_SHADOW_TABLE_PREFIX))


_CLEANUP_DROP_ATTEMPTS = 3
_CLEANUP_DROP_RETRY_SECONDS = 2.0


def _drop_registration_table(conn: psycopg.Connection, schema_name: str, table_name: str) -> None:
    conn.execute(
        psql.SQL("DROP TABLE IF EXISTS {}.{}").format(
            psql.Identifier(schema_name),
            psql.Identifier(table_name),
        )
    )


def _cleanup_registration_tables(conn: psycopg.Connection, schema_name: str, table_names: list[str]) -> None:
    # Best-effort: this runs in the register `finally`, so raising here would mask
    # the in-flight exception. A table left behind is picked up by the workflow's
    # cleanup finalizer activity, which retries with a fresh connection.
    #
    # A dead connection cannot recover, so retrying the drop or reporting the
    # failure adds no value: the register activity already failed on the transport,
    # and the finalizer retries the drop with a fresh connection.
    if conn.closed:
        LOGGER.warning(
            "Skipped DuckLake registration cleanup on a closed connection; the workflow cleanup finalizer will retry",
            schema_name=schema_name,
        )
        return
    for table_name in table_names:
        for attempt in range(1, _CLEANUP_DROP_ATTEMPTS + 1):
            try:
                _drop_registration_table(conn, schema_name, table_name)
                break
            except (psycopg.OperationalError, psycopg.InterfaceError):
                LOGGER.warning(
                    "Aborted DuckLake registration cleanup on a broken connection; the workflow cleanup finalizer will retry",
                    table_name=f"{schema_name}.{table_name}",
                )
                return
            except Exception as error:
                if attempt == _CLEANUP_DROP_ATTEMPTS:
                    LOGGER.error(
                        "Failed to clean up DuckLake registration table; the workflow cleanup finalizer will retry",
                        table_name=f"{schema_name}.{table_name}",
                        exc_info=True,
                    )
                    capture_exception(error)
                else:
                    time.sleep(_CLEANUP_DROP_RETRY_SECONDS * attempt)


# A registration attempt's tables can live at most 4h (the copy activity's
# start_to_close) plus ~25min of finalizer retries; anything older under the
# registration naming pattern is an orphan from a path no finalizer could reach
# (workflow terminate, pre-patch histories, cleanup retry exhaustion). The
# missing-snapshot rule below additionally requires every deployment's snapshot
# retention to exceed this age, or an in-flight attempt's table could be swept.
_SWEEP_MIN_AGE = dt.timedelta(hours=6)
# A Trino staging name carries the time the workflow minted it, not the time the table was created, so a wait in
# the task queue counts toward the sweep age. The register activity refuses to start after this delay, so the
# start delay plus the copy activity's start_to_close stays under the sweep age.
_TRINO_MAX_START_DELAY = _SWEEP_MIN_AGE - _REGISTER_COPY_START_TO_CLOSE - dt.timedelta(minutes=30)
# Each drop is its own catalog commit; the batch is sized so a full sweep fits
# comfortably inside the finalizer's start_to_close on a contended catalog.
# Every registration run sweeps again, so a backlog drains across runs.
_SWEEP_BATCH_LIMIT = 15
_REGISTRATION_TABLE_REGEX = "^__ph_(register|previous)_[0-9a-f]{32}$"


def _sweep_query(schema_name: str) -> psql.Composed:
    # A missing snapshot row means the table's creation snapshot already expired,
    # so it is strictly older than any age guard: treat it as stale, not unknown.
    return psql.SQL(
        "SELECT t.table_name "
        "FROM __ducklake_metadata_ducklake.ducklake_table t "
        "JOIN __ducklake_metadata_ducklake.ducklake_schema s "
        "  ON s.schema_id = t.schema_id AND s.end_snapshot IS NULL "
        "LEFT JOIN __ducklake_metadata_ducklake.ducklake_snapshot sn "
        "  ON sn.snapshot_id = t.begin_snapshot "
        "WHERE t.end_snapshot IS NULL "
        "  AND s.schema_name = {} "
        "  AND t.table_name ~ {} "
        # DuckDB does not infer intervals from bare string literals; the
        # explicit CAST is what makes the age guard bind at all.
        "  AND (sn.snapshot_id IS NULL OR CAST(sn.snapshot_time AS TIMESTAMPTZ) < now() - CAST({} AS INTERVAL)) "
        "LIMIT {}"
    ).format(
        psql.Literal(schema_name),
        psql.Literal(_REGISTRATION_TABLE_REGEX),
        psql.Literal(f"{int(_SWEEP_MIN_AGE.total_seconds())} seconds"),
        psql.Literal(_SWEEP_BATCH_LIMIT),
    )


def _sweep_stale_registration_tables(conn: psycopg.Connection, schema_name: str) -> list[str]:
    rows = conn.execute(_sweep_query(schema_name)).fetchall()
    swept: list[str] = []
    for (table_name,) in rows:
        _drop_registration_table(conn, schema_name, table_name)
        swept.append(table_name)
    return swept


@activity.defn
def cleanup_ducklake_registration_tables_activity(inputs: DuckLakeRegisterCleanupInputs) -> None:
    """Drop this attempt's registration tables, however the register activity ended.

    Runs as a workflow-level finalizer so a worker crash, OOM, or activity timeout
    cannot orphan the shadow/previous tables: the workflow replays and re-schedules
    this activity until the drops land. Attempt-scoped uuid names plus
    ``DROP TABLE IF EXISTS`` make it idempotent and collision-free with any other
    registration attempt. Afterwards it sweeps stale registration tables in the
    same schema, so each run that reaches registration also disposes of orphans
    no finalizer could reach; the age guard keeps concurrent attempts' young
    tables safe.
    """
    activity_started_monotonic = time.monotonic()
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind(schema_name=inputs.schema_name)
    if not settings.TEST:
        close_old_connections()

    if inputs.engine == ENGINE_GIGAHOG:
        # A Gigahog replacement is one commit and creates no staging or previous tables.
        return

    if inputs.engine == ENGINE_HOGLAKE:
        # The hoglake Trino import path was removed. Trino refuses writes to a team namespace, so a registration that
        # older code started cannot have renamed a table, and there is nothing to restore or drop.
        return

    if inputs.engine == ENGINE_TRINO:
        cleanup_trino_registration_tables(
            organization_id=str(_get_org_id_for_team(inputs.team_id)),
            team_id=inputs.team_id,
            schema_name=inputs.schema_name,
            table_names=inputs.table_names,
            sweep_min_age=_SWEEP_MIN_AGE,
            sweep_limit=_SWEEP_BATCH_LIMIT,
            cancel_after_seconds=_duckgres_cancel_delay(activity_started_monotonic),
            canary=inputs.trino_canary,
        )
        return

    with _connect_to_duckgres_for_team(inputs.team_id) as conn:
        setup_duckgres_session(conn, extensions=("ducklake",))
        for table_name in inputs.table_names:
            _drop_registration_table(conn, inputs.schema_name, table_name)
        logger.info("Cleaned up DuckLake registration tables", table_names=inputs.table_names)
        try:
            swept = _sweep_stale_registration_tables(conn, inputs.schema_name)
        except Exception as error:
            # The sweep is opportunistic: this attempt's own tables are already
            # dropped, and the next registration in this schema sweeps again.
            logger.warning("Stale registration table sweep failed", error=str(error))
            capture_exception(error)
        else:
            if swept:
                logger.info("Swept stale DuckLake registration tables", table_names=swept)


def _hive_partition_columns(landing_uri: str, landing_paths: list[str]) -> list[str]:
    landing_prefix = landing_uri.rstrip("/") + "/"
    columns: list[str] = []
    for landing_path in landing_paths:
        relative_path = landing_path.removeprefix(landing_prefix)
        for segment in relative_path.split("/")[:-1]:
            column, separator, _ = segment.partition("=")
            if separator and column and column not in columns:
                columns.append(column)
    return columns


def _is_gigahog_lease_expired_error(error: BaseException) -> bool:
    cause = error.cause if isinstance(error, ActivityError) and error.cause is not None else error
    if isinstance(cause, GigahogTokenError):
        return cause.is_lease_expired or cause.retryable
    if isinstance(cause, ApplicationError):
        if cause.type == "GigahogLeaseExpired":
            return True
        if "lease_expired" in str(cause).lower():
            return True
    return False


@workflow.defn(name="ducklake-register.data-imports")
class DuckLakeRegisterDataImportsWorkflow(PostHogWorkflow):
    @staticmethod
    def parse_inputs(inputs: list[str]) -> DuckLakeRegisterDataImportsInputs:
        loaded = json.loads(inputs[0])
        schema_id = loaded["schema_id"]
        return DuckLakeRegisterDataImportsInputs(
            team_id=loaded["team_id"],
            job_id=loaded["job_id"],
            schema_id=uuid.UUID(schema_id) if isinstance(schema_id, str) else schema_id,
            prepared_queryable_folder=loaded["prepared_queryable_folder"],
            register_through_trino=loaded.get("register_through_trino"),
            use_trino_canary=loaded.get("use_trino_canary", False),
            destination=loaded.get("destination"),
        )

    @workflow.run
    async def run(self, inputs: DuckLakeRegisterDataImportsInputs) -> None:
        logger = LOGGER.bind(**inputs.properties_to_log)
        if workflow.in_workflow():
            logger = logger.bind(workflow_id=workflow.info().workflow_id)
        workflow_started_at = workflow.now()
        logger.info("Starting DuckLakeRegisterDataImportsWorkflow")

        split_gigahog_lease = workflow.patched(_GIGAHOG_IMPORT_LEASE_PATCH_ID)
        control_queue_kwargs: dict[str, typing.Any] = (
            {"task_queue": settings.WAREHOUSE_CONTROL_TASK_QUEUE} if split_gigahog_lease else {}
        )

        should_register = await workflow.execute_activity(
            ducklake_register_data_imports_gate_activity,
            DuckLakeRegisterDataImportsGateInputs(
                team_id=inputs.team_id,
                register_through_trino=inputs.register_through_trino,
                destination=inputs.destination,
            ),
            start_to_close_timeout=dt.timedelta(seconds=30),
            retry_policy=RetryPolicy(
                maximum_attempts=3, initial_interval=dt.timedelta(seconds=10), backoff_coefficient=2.0
            ),
            **control_queue_kwargs,
        )
        if not should_register:
            logger.info(
                "DuckLake data imports registration gated off (flag disabled, no DuckgresServer, or Trino not ready)"
            )
            return

        track_source_job_state = workflow.patched(_SOURCE_JOB_STATE_PATCH_ID)
        schema_id = str(inputs.schema_id)
        get_ducklake_register_data_imports_started_metric(
            team_id=inputs.team_id, schema_id=schema_id, **_metric_destination(inputs.destination)
        ).add(1)
        status = "failed"
        try:
            if track_source_job_state:
                await _record_register_source_job_state(
                    inputs=inputs,
                    status=ManagedWarehouseSourceJobStatus.RUNNING,
                    started_at=workflow_started_at,
                    split_gigahog_lease=split_gigahog_lease,
                )
            metadata = await workflow.execute_activity(
                prepare_ducklake_data_imports_registration_activity,
                inputs,
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=3),
                **control_queue_kwargs,
            )
            if metadata is None:
                status = "stale"
                if track_source_job_state:
                    await _record_register_terminal_source_job_state(
                        inputs=inputs,
                        status=ManagedWarehouseSourceJobStatus.STALE,
                        started_at=workflow_started_at,
                        finished_at=workflow.now(),
                        split_gigahog_lease=split_gigahog_lease,
                    )
                logger.info("Prepared Parquet generation is stale; nothing to register")
                return

            # Minting the names in the workflow puts them in history, so the cleanup
            # finalizer can drop them even when the register activity's process dies
            # before its own finally runs and leaves the shadow/previous tables behind.
            registration_table_names: RegistrationTableNames | None = None
            if workflow.patched(_CLEANUP_FINALIZER_PATCH_ID):
                if metadata.engine == ENGINE_TRINO:
                    registration_table_names = _new_trino_registration_table_names(
                        workflow.now(), workflow.uuid4().hex[:16]
                    )
                else:
                    registration_table_names = registration_table_names_from_token(workflow.uuid4().hex)

            if split_gigahog_lease and metadata.engine == ENGINE_GIGAHOG:
                attempt_token = (
                    registration_table_names.shadow_name.removeprefix(_SHADOW_TABLE_PREFIX)
                    if registration_table_names is not None
                    else workflow.uuid4().hex
                )
                copy_applied = False
                for lease_attempt in range(1, _MAX_GIGAHOG_LEASE_ATTEMPTS + 1):
                    lease_id = await workflow.execute_activity(
                        mint_gigahog_import_lease_activity,
                        MintGigahogImportLeaseInputs(
                            team_id=inputs.team_id,
                            job_id=inputs.job_id,
                            metadata=metadata,
                        ),
                        task_queue=settings.WAREHOUSE_CONTROL_TASK_QUEUE,
                        start_to_close_timeout=dt.timedelta(minutes=1),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                    if lease_id is None:
                        copy_applied = False
                        break
                    try:
                        copy_applied = await workflow.execute_activity(
                            copy_and_register_gigahog_data_imports_activity,
                            GigahogCopyAndRegisterInputs(
                                team_id=inputs.team_id,
                                job_id=inputs.job_id,
                                metadata=metadata,
                                attempt_token=attempt_token,
                                lease_id=lease_id,
                            ),
                            task_queue=settings.GIGAHOG_IMPORTS_TASK_QUEUE,
                            start_to_close_timeout=_REGISTER_COPY_START_TO_CLOSE,
                            heartbeat_timeout=dt.timedelta(minutes=2),
                            retry_policy=RetryPolicy(maximum_attempts=1),
                        )
                        break
                    except (ActivityError, ApplicationError, GigahogTokenError) as lease_error:
                        if _is_gigahog_lease_expired_error(lease_error) and lease_attempt < _MAX_GIGAHOG_LEASE_ATTEMPTS:
                            logger.warning(
                                "Gigahog import lease expired before registration completed; minting a fresh lease",
                                lease_attempt=lease_attempt,
                            )
                            continue
                        raise
            else:
                activity_inputs = DuckLakeRegisterDataImportsActivityInputs(
                    team_id=inputs.team_id,
                    job_id=inputs.job_id,
                    metadata=metadata,
                    registration_table_names=registration_table_names,
                )
                try:
                    copy_applied = await workflow.execute_activity(
                        copy_and_register_ducklake_data_imports_activity,
                        activity_inputs,
                        start_to_close_timeout=_REGISTER_COPY_START_TO_CLOSE,
                        heartbeat_timeout=dt.timedelta(minutes=2),
                        retry_policy=RetryPolicy(maximum_attempts=1),
                    )
                finally:
                    if registration_table_names is not None:
                        try:
                            await workflow.execute_activity(
                                cleanup_ducklake_registration_tables_activity,
                                DuckLakeRegisterCleanupInputs(
                                    team_id=inputs.team_id,
                                    schema_name=metadata.ducklake_schema_name,
                                    table_names=[
                                        registration_table_names.shadow_name,
                                        registration_table_names.previous_name,
                                    ],
                                    engine=metadata.engine,
                                    trino_canary=metadata.trino_canary,
                                    table_name=metadata.ducklake_table_name,
                                ),
                                start_to_close_timeout=dt.timedelta(minutes=2),
                                # Patient on purpose: the drops are idempotent and a leaked
                                # table is permanent, so ~25 minutes of retries rides out a
                                # duckgres outage (the correlated cause of cleanup failing).
                                retry_policy=RetryPolicy(
                                    maximum_attempts=10,
                                    initial_interval=dt.timedelta(seconds=5),
                                    backoff_coefficient=2.0,
                                    maximum_interval=dt.timedelta(minutes=5),
                                ),
                            )
                        except Exception:
                            # Cleanup failure must not mask the register outcome; leftover
                            # tables are visible via the __ph_register_/__ph_previous_ naming.
                            logger.exception("DuckLake registration table cleanup failed after retries")
            if not copy_applied:
                status = "stale"
                if track_source_job_state:
                    await _record_register_terminal_source_job_state(
                        inputs=inputs,
                        status=ManagedWarehouseSourceJobStatus.STALE,
                        started_at=workflow_started_at,
                        finished_at=workflow.now(),
                        split_gigahog_lease=split_gigahog_lease,
                    )
                logger.info("Prepared Parquet generation became stale; registration skipped")
                return

            status = "completed"
            if track_source_job_state:
                await _record_register_terminal_source_job_state(
                    inputs=inputs,
                    status=ManagedWarehouseSourceJobStatus.COMPLETED,
                    started_at=workflow_started_at,
                    finished_at=workflow.now(),
                    split_gigahog_lease=split_gigahog_lease,
                )
        except Exception as error:
            if track_source_job_state and status == "failed":
                await _record_register_source_job_state(
                    inputs=inputs,
                    status=ManagedWarehouseSourceJobStatus.FAILED,
                    started_at=workflow_started_at,
                    finished_at=workflow.now(),
                    latest_error=str(error),
                    split_gigahog_lease=split_gigahog_lease,
                )
            raise
        finally:
            finished_at = workflow.now()
            duration_seconds = (finished_at - workflow_started_at).total_seconds()
            logger.info(
                "Finished DuckLakeRegisterDataImportsWorkflow",
                status=status,
                duration_seconds=duration_seconds,
            )
            get_ducklake_register_data_imports_finished_metric(
                team_id=inputs.team_id, schema_id=schema_id, status=status, **_metric_destination(inputs.destination)
            ).add(1)
            get_ducklake_register_data_imports_duration_metric(
                team_id=inputs.team_id, schema_id=schema_id, status=status, **_metric_destination(inputs.destination)
            ).record(duration_seconds)
            if status == "completed":
                get_ducklake_register_data_imports_last_success_metric(
                    team_id=inputs.team_id, schema_id=schema_id, **_metric_destination(inputs.destination)
                ).set(finished_at.timestamp())
