"""Fire-and-forget Temporal starts after a run completes: DuckLake registration, post-import and the schedule resume."""

import uuid
import functools
from collections.abc import Callable
from time import monotonic
from typing import Literal

from django.conf import settings

import structlog
from asgiref.sync import async_to_sync
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from posthog.exceptions_capture import capture_exception

from products.warehouse_sources.backend.ad_hoc_sync import resume_schedule_after_ad_hoc_run
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    DUCKLAKE_REGISTRATION_SKIPPED_TOTAL,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_global_flag_enabled

logger = structlog.get_logger(__name__)


# tonic's timeout layer cancels a call that outruns the client's per-request RPC deadline and
# surfaces it as status CANCELLED with the message "Timeout expired" — the client-side analog of
# DEADLINE_EXCEEDED above — and a connection closed mid-request as CANCELLED with "operation was
# canceled". Match the phrase rather than the whole status so a genuine cancellation still
# surfaces. Same phrases the data-imports source client (sources/temporalio/temporalio.py) and the
# Temporal schedule helpers (posthog/temporal/common/schedule.py) treat as transient.
_RETRYABLE_RPC_MESSAGES_BY_STATUS: dict[RPCStatusCode, tuple[str, ...]] = {
    RPCStatusCode.CANCELLED: ("Timeout expired", "operation was canceled"),
}


def _is_retryable_temporal_rpc_error(exc: BaseException) -> bool:
    # These fire-and-forget starts run outside a Temporal workflow, so unlike
    # `workflow.start_child_workflow` they get none of the server-side retry a durable
    # workflow command would have — a bare client RPC timeout would otherwise drop the
    # trigger permanently.
    if isinstance(exc, RPCError):
        if exc.status in (RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.UNAVAILABLE):
            return True
        if any(phrase in exc.message for phrase in _RETRYABLE_RPC_MESSAGES_BY_STATUS.get(exc.status, ())):
            return True

    # `async_connect()` runs before any service client exists, so a transient failure to
    # reach the Temporal frontend (DNS blip, connection refused/reset) surfaces as the Rust
    # bridge's untyped RuntimeError rather than an RPCError — treat it the same way.
    return isinstance(exc, RuntimeError) and str(exc).startswith("Failed client connect:")


@retry(
    retry=retry_if_exception(_is_retryable_temporal_rpc_error),
    stop=stop_after_attempt(3),
    wait=wait_exponential_jitter(initial=1, max=5),
    reraise=True,
)
def _resume_schedule_with_retry(export_signal: ExportSignalMessage) -> bool:
    return resume_schedule_after_ad_hoc_run(export_signal.schema_id, export_signal.team_id, export_signal.job_id)


def resume_schedule_after_run(export_signal: ExportSignalMessage) -> None:
    try:
        if _resume_schedule_with_retry(export_signal):
            logger.info(
                "schedule_resumed_after_ad_hoc_run",
                team_id=export_signal.team_id,
                external_data_schema_id=export_signal.schema_id,
                external_data_job_id=export_signal.job_id,
            )
    except Exception as e:
        # The job is already Completed, so a failed unpause must not fail and retry the batch.
        logger.error(
            "failed_to_resume_schedule_after_ad_hoc_run",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
            exc_info=True,
        )
        capture_exception(e)


# Kill switch for skipping the start, on or off for every team. Off starts every registration, as the shadow did.
DUCKLAKE_REGISTRATION_SKIP_FLAG = "warehouse-skip-ducklake-registration-without-access"
_SKIP_SWITCH_TTL_SECONDS = 60
_skip_switch: tuple[float, bool] | None = None

# Every final batch asks, and this deployment has no local flag definitions, so each answer is a flags API
# call. A team's answer is kept for a few minutes: access changes rarely, and the workflow gate still decides.
_REGISTRATION_CHECK_TTL_SECONDS = 300
_REGISTRATION_CHECKS_MAX_TEAMS = 50_000
_registration_checks: dict[int, tuple[float, bool | None]] = {}


def _organization_id_for_team(team_id: int) -> str | None:
    """The team's organization id, or None when the lookup fails."""
    try:
        from posthog.models import Team

        return str(Team.objects.only("organization_id").get(id=team_id).organization_id)
    except Exception:
        logger.warning("registration_organization_lookup_failed", team_id=team_id, exc_info=True)
        return None


def _ducklake_registration_allowed(organization_id: str | None) -> bool | None:
    """The registration gate's first condition for the organization. None when it cannot answer."""
    if organization_id is None:
        return None
    try:
        from products.managed_warehouse.backend.facade.access import data_imports_registration_allowed

        return data_imports_registration_allowed(organization_id, only_evaluate_locally=False)
    except Exception:
        logger.warning("ducklake_registration_precheck_failed", organization_id=organization_id, exc_info=True)
        return None


def _cached_registration_allowed(team_id: int, organization_id: Callable[[], str | None]) -> bool | None:
    """The registration gate's first condition for the team, kept for a few minutes."""
    now = monotonic()
    cached = _registration_checks.get(team_id)
    if cached is not None and now - cached[0] < _REGISTRATION_CHECK_TTL_SECONDS:
        return cached[1]
    allowed = _ducklake_registration_allowed(organization_id())
    if len(_registration_checks) >= _REGISTRATION_CHECKS_MAX_TEAMS:
        _registration_checks.clear()
    _registration_checks[team_id] = (now, allowed)
    return allowed


def _skip_switch_on() -> bool:
    global _skip_switch
    now = monotonic()
    if _skip_switch is None or now - _skip_switch[0] >= _SKIP_SWITCH_TTL_SECONDS:
        _skip_switch = (now, is_global_flag_enabled(DUCKLAKE_REGISTRATION_SKIP_FLAG))
    return _skip_switch[1]


def _start_register_workflow(
    export_signal: ExportSignalMessage, prepared_queryable_folder: str, *, destination: Literal["gigahog"] | None
) -> None:
    from posthog.temporal.common.client import async_connect

    from products.managed_warehouse.backend.facade.temporal import (
        DuckLakeRegisterDataImportsInputs,
        DuckLakeRegisterDataImportsWorkflow,
        build_register_data_imports_workflow_id,
    )

    # Connect and start inside one event loop: sync_connect() builds the client in
    # asgiref's loop, and the start would then run on the loop async_to_sync spins up
    # here. Start is fire-and-forget — we only need the start ack, not the result.
    @retry(
        retry=retry_if_exception(_is_retryable_temporal_rpc_error),
        stop=stop_after_attempt(3),
        wait=wait_exponential_jitter(initial=1, max=5),
        reraise=True,
    )
    async def _start() -> None:
        temporal = await async_connect()
        await temporal.start_workflow(
            DuckLakeRegisterDataImportsWorkflow.run,
            DuckLakeRegisterDataImportsInputs(
                team_id=export_signal.team_id,
                job_id=export_signal.job_id,
                schema_id=uuid.UUID(export_signal.schema_id),
                prepared_queryable_folder=prepared_queryable_folder,
                destination=destination,
            ),
            id=build_register_data_imports_workflow_id(
                team_id=export_signal.team_id,
                schema_id=export_signal.schema_id,
                destination=destination,
            ),
            task_queue=settings.DUCKLAKE_TASK_QUEUE,
        )

    async_to_sync(_start)()


def _gigahog_shadow_enabled(organization_id: str | None) -> bool:
    """Whether the flag answers that the organization has the Gigahog shadow registration. A missing answer counts as off.

    The read uses the local flag definitions only, so the loader never waits on a flags request. A process without
    definitions starts no shadow runs. A skipped run is not lost, because the next sync registers the current
    generation, and starting a run on a missing answer would double the workflow starts of every import.
    """
    if organization_id is None:
        return False
    from products.managed_warehouse.backend.facade.access import data_imports_gigahog_shadow_enabled

    return data_imports_gigahog_shadow_enabled(organization_id) is True


def _trigger_gigahog_shadow_registration(
    export_signal: ExportSignalMessage, prepared_queryable_folder: str, organization_id: str | None
) -> None:
    """Start a second registration run that writes the import to Gigahog next to the primary one.

    The run has its own workflow id, so it cannot collide with the primary run, and it never raises, so it cannot
    affect the primary trigger or the sync. The workflow decides from the organization's backend whether it applies.
    """
    try:
        if not _gigahog_shadow_enabled(organization_id):
            return
        _start_register_workflow(export_signal, prepared_queryable_folder, destination="gigahog")
        logger.info(
            "gigahog_registration_workflow_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
        )
    except WorkflowAlreadyStartedError:
        logger.info(
            "gigahog_registration_workflow_already_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
        )
    except Exception as e:
        logger.error(
            "failed_to_start_gigahog_registration_workflow",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
            exc_info=True,
        )
        capture_exception(e)


def trigger_ducklake_register_data_imports(export_signal: ExportSignalMessage, prepared_queryable_folder: str) -> None:
    """Fire-and-forget start of `ducklake-register.data-imports` after a V3 final batch lands.

    V2 triggers this as a child workflow after `import_data_activity_sync`, but V3's
    `external-data-job` ends at extraction — the prepared Parquet generation only exists
    once this consumer's post-load operations prepare it, so the trigger lives here
    instead. The child starts only when this consumer's `*_load` deployment has Temporal
    client env vars configured; without them the trigger is skipped (load still succeeds).
    """
    if export_signal.cdc_write_mode == "scd2_append" or export_signal.sync_type == "cdc":
        # CDC finals land once per flush tick, so registering each one would copy a full
        # prepared generation into DuckLake continuously. An `incremental_merge` tick does
        # advance schema.table, so this leaves CDC schemas out of per-generation
        # registration entirely — a deliberate gap until that cadence is worked out.
        # scd2_append writes go to the _cdc companion, which the registration's staleness
        # check discards anyway.
        return

    # One lookup, made only when the primary check or the shadow check needs it, and shared by both.
    organization_id = functools.cache(lambda: _organization_id_for_team(export_signal.team_id))

    registration_allowed = _cached_registration_allowed(export_signal.team_id, organization_id)
    if registration_allowed is False and _skip_switch_on():
        DUCKLAKE_REGISTRATION_SKIPPED_TOTAL.inc()
        logger.info(
            "ducklake_registration_skipped",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
        )
        _trigger_gigahog_shadow_registration(export_signal, prepared_queryable_folder, organization_id())
        return

    try:
        _start_register_workflow(export_signal, prepared_queryable_folder, destination=None)
        logger.info(
            "ducklake_registration_workflow_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
            registration_allowed=registration_allowed,
        )
    except WorkflowAlreadyStartedError:
        # The id is one per schema, so a collision means a register is already
        # in flight. The next import after that run finishes can start.
        logger.info(
            "ducklake_registration_workflow_already_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
        )
    except Exception as e:
        logger.error(
            "failed_to_start_ducklake_registration_workflow",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
            exc_info=True,
        )
        capture_exception(e)

    _trigger_gigahog_shadow_registration(export_signal, prepared_queryable_folder, organization_id())


def trigger_post_import_workflow(export_signal: ExportSignalMessage, table_size_written: bool = False) -> None:
    """Fire-and-forget start of `data-import-post-import` after a V3 final batch lands.

    V2 starts the same workflow from `external-data-job` after the COMPLETED status
    write, but on V3 that workflow ends at extraction — the loaded table only exists
    once this consumer's post-load operations and job completion finish, so the trigger
    lives here instead. Same tolerance as `trigger_ducklake_register_data_imports`: the
    start only happens when this `*_load` deployment has Temporal client env vars
    configured; any failure is logged and captured without failing the load.
    """
    if export_signal.cdc_write_mode == "scd2_append" or export_signal.sync_type == "cdc":
        # CDC finals land once per flush tick; running the post-import fan-out on every
        # tick would spam these steps continuously. This also mirrors the pre-existing
        # workflow behavior: CDC streaming schemas return early from `external-data-job`
        # with skip_post_import_activities, so these steps never ran per tick there
        # either. Deliberate gap, same as the DuckLake registration trigger above.
        return

    try:
        from posthog.temporal.common.client import async_connect

        from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
            PostImportWorkflow,
            PostImportWorkflowInputs,
            build_post_import_workflow_id,
        )

        # Connect and start inside one event loop (see the DuckLake trigger above).
        # ALLOW_DUPLICATE_FAILED_ONLY keyed by job id: a redelivered final batch can't
        # double-run a completed post-import, but can retry a failed one.
        @retry(
            retry=retry_if_exception(_is_retryable_temporal_rpc_error),
            stop=stop_after_attempt(3),
            wait=wait_exponential_jitter(initial=1, max=5),
            reraise=True,
        )
        async def _start() -> None:
            temporal = await async_connect()
            await temporal.start_workflow(
                PostImportWorkflow.run,
                PostImportWorkflowInputs(
                    team_id=export_signal.team_id,
                    job_id=export_signal.job_id,
                    schema_id=export_signal.schema_id,
                    source_id=export_signal.source_id,
                    table_size_written=table_size_written,
                ),
                id=build_post_import_workflow_id(export_signal.job_id),
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                task_queue=settings.DATA_WAREHOUSE_TASK_QUEUE,
            )

        async_to_sync(_start)()
        logger.info(
            "post_import_workflow_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
        )
    except WorkflowAlreadyStartedError:
        logger.info(
            "post_import_workflow_already_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
        )
    except Exception as e:
        logger.error(
            "failed_to_start_post_import_workflow",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
            exc_info=True,
        )
        capture_exception(e)
