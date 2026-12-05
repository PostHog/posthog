import json
import datetime as dt
import dataclasses

from django.db import transaction

from structlog import get_logger
from structlog.contextvars import bind_contextvars
from temporalio import activity

from posthog.exceptions_capture import capture_exception
from posthog.sync import database_sync_to_async_pool

from products.data_modeling.backend.facade.models import (
    TERMINAL_JOB_STATUSES,
    DataModelingJob,
    DataModelingJobEngine,
    DataModelingJobStatus,
    DataWarehouseSavedQuery,
    Node,
)

from .utils import bind_data_modeling_log_context, clear_node_suspension, update_node_system_properties

LOGGER = get_logger(__name__)


@dataclasses.dataclass(frozen=False)
class SucceedMaterializationInputs:
    team_id: int
    node_id: str
    dag_id: str
    job_id: str
    row_count: int
    duration_seconds: float
    update_node: bool = True
    # JSON of the inputs as they were before this run read them. None when the run did not check them.
    input_snapshot: str | None = None


@dataclasses.dataclass
class SucceedMaterializationResult:
    """Enough for the workflow to fire the semantic-enrichment child only when the view actually changed."""

    enrichment_needed: bool = False
    saved_query_id: str | None = None


def _view_enrichment_needed(node: Node | None) -> tuple[bool, str | None]:
    """Whether the view's descriptions are stale vs the just-materialized state.

    Compares the current enrichment hash to the one stored on the saved query so a steady-state
    (hourly) re-materialization doesn't spawn a no-op enrichment child every run. Best-effort — any
    failure degrades to "not needed" and never fails the materialization.
    """
    if node is None or node.saved_query_id is None:
        return False, None
    try:
        from products.data_modeling.backend.facade.api import (  # noqa: PLC0415
            enrichment_gates_pass,
            view_ready_for_enrichment,
        )

        saved_query = node.saved_query
        if saved_query is None:
            return False, str(node.saved_query_id)
        if not view_ready_for_enrichment(saved_query):
            return False, str(node.saved_query_id)
        # Gate on AI-processing approval before enqueuing, so a non-consented team's re-materialization
        # never creates enrichment workflow work. The child activity re-checks it as the source of truth.
        if not enrichment_gates_pass(saved_query):
            return False, str(node.saved_query_id)
        return True, str(node.saved_query_id)
    except Exception as e:
        capture_exception(e)
        return False, str(node.saved_query_id)


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class SucceedNodeAndJobOutcome:
    node: Node | None
    job: DataModelingJob
    enrichment_needed: bool
    enrichment_saved_query_id: str | None


@database_sync_to_async_pool
def _succeed_node_and_data_modeling_job(
    inputs: SucceedMaterializationInputs,
) -> SucceedNodeAndJobOutcome:
    node: Node | None = None
    if inputs.update_node:
        with transaction.atomic():
            # of=("self",) + select_related: skip the extra node.saved_query query without locking the joined row.
            node = (
                Node.objects.select_for_update(of=("self",))
                .select_related("saved_query")
                .get(id=inputs.node_id, team_id=inputs.team_id, dag_id=inputs.dag_id)
            )
            status = DataModelingJobStatus.COMPLETED
            update_node_system_properties(
                node,
                status=status,
                job_id=inputs.job_id,
                rows=inputs.row_count,
                duration_seconds=inputs.duration_seconds,
            )
            clear_node_suspension(node, engine=DataModelingJobEngine.CLICKHOUSE)
            node.save()

    enrichment_needed, enrichment_saved_query_id = _view_enrichment_needed(node)

    job = DataModelingJob.objects.get(id=inputs.job_id)

    # if the job is already in a terminal state, don't overwrite it
    if job.status in TERMINAL_JOB_STATUSES:
        return SucceedNodeAndJobOutcome(
            node=node,
            job=job,
            enrichment_needed=enrichment_needed,
            enrichment_saved_query_id=enrichment_saved_query_id,
        )

    job.status = DataModelingJobStatus.COMPLETED
    job.rows_materialized = inputs.row_count
    job.last_run_at = dt.datetime.now(dt.UTC)
    job.error = None
    job.input_snapshot = json.loads(inputs.input_snapshot) if inputs.input_snapshot else None
    job.save()
    _clear_modified_marker(job)

    return SucceedNodeAndJobOutcome(
        node=node,
        job=job,
        enrichment_needed=enrichment_needed,
        enrichment_saved_query_id=enrichment_saved_query_id,
    )


def _clear_modified_marker(job: DataModelingJob) -> None:
    # The API stamps `Modified` on a query edit. A serving run that started after the last save has
    # consumed that edit, so the marker must go. `updated_at` moves on every save, which is why the
    # comparison happens here, at run time, and not when the view is read.
    if job.engine != DataModelingJobEngine.CLICKHOUSE or job.saved_query_id is None:
        return
    DataWarehouseSavedQuery.objects.filter(
        id=job.saved_query_id,
        status=DataWarehouseSavedQuery.Status.MODIFIED,
        updated_at__lte=job.created_at,
    ).update(status=None)


@activity.defn
async def succeed_materialization_activity(inputs: SucceedMaterializationInputs) -> SucceedMaterializationResult:
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind()

    outcome = await _succeed_node_and_data_modeling_job(inputs)

    if outcome.job.saved_query_id is not None:
        bind_data_modeling_log_context(inputs.team_id, outcome.job.saved_query_id)
    await logger.ainfo(
        f"Succeeded materialization job: node={inputs.node_id} dag={inputs.dag_id} job={outcome.job.id} "
        f"workflow={outcome.job.workflow_id} workflow_run={outcome.job.workflow_run_id}"
    )
    return SucceedMaterializationResult(
        enrichment_needed=outcome.enrichment_needed, saved_query_id=outcome.enrichment_saved_query_id
    )
