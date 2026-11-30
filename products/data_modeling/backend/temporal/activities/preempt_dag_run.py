import asyncio
import dataclasses
from datetime import timedelta

from django.utils import timezone

from structlog import get_logger
from structlog.contextvars import bind_contextvars
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from posthog.exceptions_capture import capture_exception
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.client import async_connect

from products.data_modeling.backend.facade.api import clamp_dag_targets_to_plan_floor
from products.data_modeling.backend.facade.models import (
    DataModelingJob,
    DataModelingJobEngine,
    DataModelingJobStatus,
    Node,
)

LOGGER = get_logger(__name__)

PREEMPTED_ERROR = "Preempted: a new DAG run started before this job completed"
ABANDONED_ERROR = "Abandoned: the materialization workflow is no longer running"
SINGLE_NODE_LOOKUP_CONCURRENCY = 20
SINGLE_NODE_LOOKUP_TIMEOUT = timedelta(seconds=5)


@dataclasses.dataclass(frozen=False)
class PreemptDAGRunInputs:
    team_id: int
    dag_id: str
    node_ids: list[str] | None = None
    # Defaulted so inputs serialized before this field existed still decode.
    engine: str = DataModelingJobEngine.CLICKHOUSE


def single_node_workflow_id(node_id: str) -> str:
    """The workflow id of a run that materializes one node on its own, outside any DAG run."""
    return f"materialize-view-{node_id}"


def _node_id_from_workflow_id(workflow_id: str, dag_id: str) -> str | None:
    """Recover the node id from a child workflow id, or None if it doesn't belong to this DAG."""
    prefix = f"materialize-view-{dag_id}-"
    if not workflow_id.startswith(prefix):
        return None
    # The remainder is `{node_id}-{suffix}`. Node ids are UUIDs, so take the first five
    # dash-separated groups rather than assuming a fixed overall length.
    groups = workflow_id[len(prefix) :].split("-")
    return "-".join(groups[:5]) if len(groups) >= 5 else None


@database_sync_to_async_pool
def _get_running_jobs_for_dag(team_id: int, dag_id: str, engine: str) -> list[DataModelingJob]:
    """Every RUNNING job of one engine in this DAG, whether or not this run owns its node.

    Child workflow IDs follow the pattern `materialize-view-{dag_id}-{node_id}-{suffix}`,
    so we can match jobs by their workflow_id prefix. The ClickHouse and Trino runs of a DAG
    materialize the same nodes at the same time, so each run only touches its own engine's jobs.
    """
    return list(
        DataModelingJob.objects.filter(
            team_id=team_id,
            status=DataModelingJobStatus.RUNNING,
            engine=engine,
            workflow_id__startswith=f"materialize-view-{dag_id}-",
        )
    )


@database_sync_to_async_pool
def _resolve_owned_node_ids(team_id: int, dag_id: str, node_ids: list[str] | None) -> list[str]:
    """The nodes this run owns. An unset or empty `node_ids` means a whole-DAG run, which owns every node."""
    if node_ids:
        return node_ids
    return [
        str(node_id) for node_id in Node.objects.filter(team_id=team_id, dag_id=dag_id).values_list("id", flat=True)
    ]


@database_sync_to_async_pool
def _get_running_single_node_jobs(team_id: int, node_ids: list[str]) -> list[DataModelingJob]:
    """Every RUNNING ClickHouse job of a single-node run of these nodes.

    A single-node run writes the same table as a DAG child of that node, but its workflow id has
    no DAG prefix, so the lookup above cannot find it.
    """
    if not node_ids:
        return []
    return list(
        DataModelingJob.objects.filter(
            team_id=team_id,
            status=DataModelingJobStatus.RUNNING,
            engine=DataModelingJobEngine.CLICKHOUSE,
            workflow_id__in=[single_node_workflow_id(node_id) for node_id in node_ids],
        )
    )


async def _running_single_node_runs(temporal: Client, node_ids: list[str]) -> list[tuple[str, str | None]]:
    """The workflow id and run id of each running single-node run of these nodes.

    A single-node run writes its job row only after a worker picks up its first activity, so a
    backed-up queue leaves a live run with no row. Its fixed workflow id finds it anyway.
    A lookup that fails counts as no run, so a slow Temporal cannot fail the whole DAG run.
    """
    limit = asyncio.Semaphore(SINGLE_NODE_LOOKUP_CONCURRENCY)

    async def describe(node_id: str) -> tuple[str, str | None] | None:
        workflow_id = single_node_workflow_id(node_id)
        try:
            async with limit:
                description = await temporal.get_workflow_handle(workflow_id).describe(
                    rpc_timeout=SINGLE_NODE_LOOKUP_TIMEOUT
                )
        except Exception:
            return None
        if description.status != WorkflowExecutionStatus.RUNNING:
            return None
        return workflow_id, description.run_id

    runs = await asyncio.gather(*(describe(node_id) for node_id in node_ids))
    return [run for run in runs if run is not None]


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class PartitionedJobs:
    owned: list[DataModelingJob]
    others: list[DataModelingJob]


def partition_running_jobs(jobs: list[DataModelingJob], dag_id: str, node_ids: list[str] | None) -> PartitionedJobs:
    """Split this DAG's running jobs into the nodes this run owns and everything else.

    Cadence tiers of one DAG hold disjoint node sets, so only the owned half may be preempted —
    preempting DAG-wide is what lets one tier cancel another tier's live work. An unset
    `node_ids` means a whole-DAG run (the legacy single v2 schedule), which owns every node.

    The rest are merely *candidates* for reaping: whether they are corpses is decided by asking
    Temporal, not by anything on the row.
    """
    owned = set(node_ids or [])
    ours: list[DataModelingJob] = []
    others: list[DataModelingJob] = []
    for job in jobs:
        # Empty node_ids means "every node", matching how ExecuteDAGWorkflow reads the same field.
        if not node_ids or _node_id_from_workflow_id(job.workflow_id or "", dag_id) in owned:
            ours.append(job)
        else:
            others.append(job)
    return PartitionedJobs(owned=ours, others=others)


async def _abandoned_jobs(temporal: Client, candidates: list[DataModelingJob]) -> list[DataModelingJob]:
    """Of these rows, the ones whose workflow is no longer running.

    A row saying Running while its workflow is closed (or gone from Temporal's retention) is a
    corpse: nothing will ever close it. Asking Temporal is the only way to tell a corpse from a
    slow run — a job's wall-clock age cannot, because nothing bounds it. Activity
    `start_to_close_timeout` caps one attempt, not queue wait, retries, or the workflow overall,
    and MaterializeViewWorkflow is started with no execution timeout.
    """
    abandoned: list[DataModelingJob] = []
    for job in candidates:
        if not job.workflow_id:
            continue
        try:
            # Trino builds reuse one workflow id, so describe this row's run rather than the latest one.
            description = await temporal.get_workflow_handle(job.workflow_id, run_id=job.workflow_run_id).describe()
        except RPCError as e:
            # NOT_FOUND is the only error that proves absence. Timeouts, unavailability and
            # permission errors say nothing about the workflow, and marking a live job Failed is
            # unrecoverable (succeed_materialization refuses to overwrite a terminal status), so
            # anything else leaves the row alone for a later run to judge.
            if e.status == RPCStatusCode.NOT_FOUND:
                abandoned.append(job)
            continue
        except Exception:
            continue
        if description.status != WorkflowExecutionStatus.RUNNING:
            abandoned.append(job)
    return abandoned


@database_sync_to_async_pool
def _mark_jobs_failed(job_ids: list[str], error: str) -> int:
    return DataModelingJob.objects.filter(id__in=job_ids, status=DataModelingJobStatus.RUNNING).update(
        status=DataModelingJobStatus.FAILED,
        rows_materialized=0,
        error=error,
        last_run_at=timezone.now(),
    )


@database_sync_to_async_pool
def _clamp_to_plan_floor(team_id: int, dag_id: str) -> None:
    try:
        clamp_dag_targets_to_plan_floor(team_id, dag_id)
    except Exception as e:
        capture_exception(e)
        LOGGER.exception("Plan floor clamp failed", team_id=team_id, dag_id=dag_id)


@activity.defn
async def preempt_dag_run_activity(inputs: PreemptDAGRunInputs) -> None:
    """Preempt in-flight materializations of the nodes this run is about to materialize, from an
    earlier DAG run or a single-node run, and reap rows anywhere in the DAG whose workflow died
    without closing them.

    Cancels each owned node's own MaterializeViewWorkflow rather than the parent
    ExecuteDAGWorkflow: parent cancellation cascades to every sibling child via
    ParentClosePolicy.REQUEST_CANCEL, so preempting one node that has since moved between
    cadence tiers would take down the whole run that still owns its siblings.
    A parent starts each of its nodes once, so there is no child to re-spawn behind us.

    A Trino run preempts nothing, because cancelling a Trino build does not stop its write.

    Rows outside that node set (every row, on Trino) are only reaped, and only once Temporal
    confirms their workflow is no longer running: they are marked, never cancelled, because there is nothing left to
    cancel and cancelling on another tier's behalf is exactly what this activity must not do.
    """
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind()

    # ClickHouse owns the recurring schedule and starts Trino shadows, so its rewrite also limits shadow frequency.
    # Shadow and manual Trino runs must not rewrite that shared schedule.
    if inputs.engine == DataModelingJobEngine.CLICKHOUSE:
        await _clamp_to_plan_floor(inputs.team_id, inputs.dag_id)

    running_jobs = await _get_running_jobs_for_dag(inputs.team_id, inputs.dag_id, inputs.engine)
    partitioned = partition_running_jobs(running_jobs, inputs.dag_id, inputs.node_ids)
    # Two full refreshes of one table delete each other's files, so the writes of both runs fail.
    # A ClickHouse run must therefore also preempt the single-node runs of its nodes.
    single_node_ids: list[str] = []
    if inputs.engine == DataModelingJobEngine.CLICKHOUSE:
        owned_node_ids = await _resolve_owned_node_ids(inputs.team_id, inputs.dag_id, inputs.node_ids)
        single_node_jobs = await _get_running_single_node_jobs(inputs.team_id, owned_node_ids)
        partitioned = PartitionedJobs(owned=partitioned.owned + single_node_jobs, others=partitioned.others)
        with_rows = {job.workflow_id for job in single_node_jobs}
        single_node_ids = [node_id for node_id in owned_node_ids if single_node_workflow_id(node_id) not in with_rows]
    if inputs.engine == DataModelingJobEngine.MANAGED_WAREHOUSE:
        # The Trino client cannot kill a running statement. The fixed Trino child id stops a second build instead.
        partitioned = PartitionedJobs(owned=[], others=partitioned.owned + partitioned.others)
    if not partitioned.owned and not partitioned.others and not single_node_ids:
        await logger.adebug("No previous DAG run to preempt")
        return

    try:
        temporal = await async_connect()
    except Exception as e:
        # Nothing has been touched yet, and marking a row Failed without cancelling its workflow
        # is the corruption this activity exists to avoid. Leave everything Running and let the
        # activity's own retry (or the next run) handle it.
        capture_exception(e)
        await logger.aexception(f"Failed to connect to Temporal: {str(e)}")
        raise

    # Preempt first, and cancel before marking. Reaping below makes one RPC per candidate row and
    # can outrun the activity timeout; if that happens after the owned rows are already marked, a
    # retry no longer finds them as Running and their workflows would never be cancelled, leaving
    # the new run free to materialize the same node concurrently. Cancelling first also means a
    # crash between the two steps is recoverable: the rows are still Running, so the retry
    # re-finds them and cancellation is idempotent.
    if partitioned.owned:
        await logger.ainfo(
            f"Preempting previous DAG run: found {len(partitioned.owned)} running jobs",
            dag_id=inputs.dag_id,
        )
        for workflow_id in {job.workflow_id for job in partitioned.owned if job.workflow_id}:
            try:
                await temporal.get_workflow_handle(workflow_id).cancel()
                await logger.ainfo(f"Requested cancellation of materialize workflow {workflow_id}")
            except Exception as e:
                # workflow may have already completed — that's fine
                await logger.awarning(f"Could not cancel materialize workflow {workflow_id}: {str(e)}")
        updated_count = await _mark_jobs_failed([str(job.id) for job in partitioned.owned], PREEMPTED_ERROR)
        await logger.ainfo(f"Marked {updated_count} jobs as preempted", dag_id=inputs.dag_id)

    for workflow_id, run_id in await _running_single_node_runs(temporal, single_node_ids):
        try:
            await temporal.get_workflow_handle(workflow_id, run_id=run_id).cancel()
            await logger.ainfo(f"Requested cancellation of single-node workflow {workflow_id} before its job row")
        except Exception as e:
            await logger.awarning(f"Could not cancel single-node workflow {workflow_id}: {str(e)}")

    if not partitioned.others:
        return

    # Best-effort cleanup: it must never undo or block the preemption above.
    try:
        abandoned = await _abandoned_jobs(temporal, partitioned.others)
        if abandoned:
            reaped = await _mark_jobs_failed([str(job.id) for job in abandoned], ABANDONED_ERROR)
            await logger.ainfo(f"Reaped {reaped} abandoned jobs", dag_id=inputs.dag_id)
    except Exception as e:
        capture_exception(e)
        await logger.aexception(f"Failed to reap abandoned jobs: {str(e)}")
