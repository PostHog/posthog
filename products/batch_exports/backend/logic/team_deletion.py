import asyncio
from asyncio import timeout
from collections.abc import Sequence, Set

import structlog
from asgiref.sync import async_to_sync
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError, WorkflowHandle
from temporalio.service import RPCError, RPCStatusCode

from products.batch_exports.backend.models.batch_export import BatchExport, BatchExportBackfill, BatchExportRun
from products.batch_exports.backend.service import get_backfills_for_batch_export, get_runs_for_batch_export

logger = structlog.get_logger(__name__)


async def _request_cancellation(
    temporal: Client, workflow_id: str, already_requested: Set[tuple[str, str | None]]
) -> WorkflowHandle[object, object] | None:
    try:
        description = await temporal.get_workflow_handle(workflow_id).describe()
        if (
            description.status != WorkflowExecutionStatus.RUNNING
            or (workflow_id, description.run_id) in already_requested
        ):
            return None

        handle = temporal.get_workflow_handle(workflow_id, run_id=description.run_id)
        await handle.cancel()
        return handle
    except RPCError as error:
        if error.status != RPCStatusCode.NOT_FOUND:
            raise
        return None


async def _wait_for_close(handle: WorkflowHandle[object, object]) -> None:
    try:
        await handle.result()
    except WorkflowFailureError:
        # A cancelled or failed workflow is closed, which is all deletion needs.
        return
    except RPCError as error:
        if error.status != RPCStatusCode.NOT_FOUND:
            raise


async def _request_cancellations(
    temporal: Client, workflow_ids: set[str], *, already_requested: Set[tuple[str, str | None]] = frozenset()
) -> list[WorkflowHandle[object, object]]:
    async with asyncio.TaskGroup() as group:
        requests = [
            group.create_task(_request_cancellation(temporal, workflow_id, already_requested))
            for workflow_id in workflow_ids
        ]
    return [handle for request in requests if (handle := request.result()) is not None]


async def _wait_for_workflows(handles: Sequence[WorkflowHandle[object, object]]) -> None:
    async with asyncio.TaskGroup() as group:
        for handle in handles:
            group.create_task(_wait_for_close(handle))


async def _get_running_workflow_ids(temporal: Client, query: str) -> set[str]:
    workflow_ids: set[str] = set()
    try:
        async for execution in temporal.list_workflows(query=f'ExecutionStatus = "Running" AND {query}'):
            workflow_ids.add(execution.id)
    except RPCError:
        logger.warning(
            "Could not finish listing batch export workflows; continuing with known workflow IDs",
            visibility_query=query,
            exc_info=True,
        )
    return workflow_ids


async def _request_backfill_cancellations(
    temporal: Client, export: BatchExport
) -> list[WorkflowHandle[object, object]]:
    # Visibility can lag behind Postgres, and a workflow can be open before it creates a row.
    workflow_ids = {
        backfill.workflow_id
        async for backfill in get_backfills_for_batch_export(
            export.id, statuses=(BatchExportBackfill.Status.STARTING, BatchExportBackfill.Status.RUNNING)
        )
        .filter(team_id=export.team_id)
        .only("batch_export__id", "start_at", "end_at")
    }
    workflow_ids |= await _get_running_workflow_ids(temporal, f'WorkflowId STARTS_WITH "{export.id}-Backfill-"')
    return await _request_cancellations(temporal, workflow_ids)


async def _request_run_cancellations(
    temporal: Client, export: BatchExport, *, already_requested: Set[tuple[str, str | None]] = frozenset()
) -> list[WorkflowHandle[object, object]]:
    workflow_ids = {
        run.workflow_id
        async for run in get_runs_for_batch_export(
            export.id, statuses=(BatchExportRun.Status.STARTING, BatchExportRun.Status.RUNNING)
        )
        .filter(batch_export__team_id=export.team_id)
        .only("batch_export__id", "data_interval_end")
    }
    workflow_ids |= await _get_running_workflow_ids(temporal, f'TemporalScheduledById = "{export.id}"')
    return await _request_cancellations(temporal, workflow_ids, already_requested=already_requested)


async def _wait_for_backfills_and_cancel_late_runs(
    temporal: Client,
    export: BatchExport,
    backfills: Sequence[WorkflowHandle[object, object]],
    runs: Sequence[WorkflowHandle[object, object]],
) -> None:
    await _wait_for_workflows(backfills)
    # A backfill may start another run before it receives the cancellation request.
    late_runs = await _request_run_cancellations(
        temporal, export, already_requested={(handle.id, handle.run_id) for handle in runs}
    )
    await _wait_for_workflows(late_runs)


@async_to_sync
async def cancel_batch_export_workflows(
    temporal: Client, exports: Sequence[BatchExport], *, cancellation_timeout_seconds: float
) -> None:
    async with timeout(cancellation_timeout_seconds):
        async with asyncio.TaskGroup() as requests:
            backfill_requests = [
                requests.create_task(_request_backfill_cancellations(temporal, export)) for export in exports
            ]
            run_requests = [requests.create_task(_request_run_cancellations(temporal, export)) for export in exports]

        async with asyncio.TaskGroup() as waits:
            for export, backfill_request, run_request in zip(exports, backfill_requests, run_requests, strict=True):
                backfills = backfill_request.result()
                runs = run_request.result()
                waits.create_task(_wait_for_workflows(runs))
                if backfills:
                    waits.create_task(_wait_for_backfills_and_cancel_late_runs(temporal, export, backfills, runs))
