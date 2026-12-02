import json
import datetime as dt
import dataclasses

from django.db import transaction

from structlog import get_logger
from structlog.contextvars import bind_contextvars
from structlog.types import FilteringBoundLogger
from temporalio import activity

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.sync import database_sync_to_async_pool

from products.data_modeling.backend.facade.models import (
    DataModelingJob,
    DataModelingJobEngine,
    DataModelingJobStatus,
    Node,
)
from products.data_modeling.backend.logic.unchanged_inputs import (
    Ineligible,
    InputSnapshot,
    Verdict,
    capture_inputs,
    decide,
    last_clickhouse_run,
)
from products.warehouse_sources.backend.facade.hooks import saved_query_binding
from products.warehouse_sources.backend.facade.pipelines import CDPProducer
from products.warehouse_sources.backend.facade.temporal import AccountPropertyRowSink, PersonPropertyRowSink

from .utils import bind_data_modeling_log_context, update_node_system_properties

LOGGER = get_logger(__name__)

CHECK_FAILED_REASON = "check_failed"
FEEDS_A_ROW_CONSUMER_REASON = "feeds_a_row_consumer"


@dataclasses.dataclass(frozen=True, kw_only=True)
class SkipUnchangedBuildInputs:
    team_id: int
    node_id: str
    dag_id: str
    parent_workflow_id: str | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class SkipUnchangedBuildResult:
    # The job that records the skipped build. None means the model must build.
    unchanged_job_id: str | None = None
    # JSON of the inputs as they were before the build, which the build records when it succeeds.
    # None means the next run cannot compare, so it builds too.
    input_snapshot: str | None = None
    build_reason: str | None = None


@frozen
class _CheckedInputs:
    saved_query_id: str
    verdict: Verdict
    current: InputSnapshot | None
    recorded: InputSnapshot | None


@database_sync_to_async_pool
def _check_inputs(inputs: SkipUnchangedBuildInputs) -> _CheckedInputs:
    node = Node.objects.select_related("saved_query__team").get(
        id=inputs.node_id, team_id=inputs.team_id, dag_id=inputs.dag_id
    )
    saved_query = node.saved_query
    if saved_query is None or saved_query.deleted:
        raise ValueError(f"Node {inputs.node_id} has no saved query to check")
    current = capture_inputs(saved_query.team, saved_query, now=dt.datetime.now(dt.UTC))
    last_run = last_clickhouse_run(inputs.team_id, saved_query.id)
    return _CheckedInputs(
        saved_query_id=str(saved_query.id),
        verdict=decide(current=current, last_run=last_run),
        current=None if isinstance(current, Ineligible) else current,
        recorded=last_run.snapshot if last_run is not None else None,
    )


@database_sync_to_async_pool
def _record_unchanged_run(
    inputs: SkipUnchangedBuildInputs, snapshot: InputSnapshot, workflow_id: str, workflow_run_id: str
) -> str:
    """Record the skipped build as a completed run, so that freshness readers see the table as current."""
    with transaction.atomic():
        node = (
            Node.objects.select_for_update(of=("self",))
            .select_related("saved_query")
            .get(id=inputs.node_id, team_id=inputs.team_id, dag_id=inputs.dag_id)
        )
        # A retry of the activity finds the run it already recorded.
        recorded = DataModelingJob.objects.filter(
            team_id=inputs.team_id,
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            run_mode=DataModelingJob.RunMode.UNCHANGED,
        ).first()
        if recorded is not None:
            return str(recorded.id)
        job = DataModelingJob.objects.create(
            team_id=inputs.team_id,
            saved_query=node.saved_query,
            status=DataModelingJobStatus.COMPLETED,
            engine=DataModelingJobEngine.CLICKHOUSE,
            run_mode=DataModelingJob.RunMode.UNCHANGED,
            input_snapshot=snapshot.to_stored(),
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            parent_workflow_id=inputs.parent_workflow_id,
            created_by_id=node.saved_query.created_by_id if node.saved_query else None,
            # The run sent no query to ClickHouse. The usage collector only fills in runs it finds
            # queries for, so without these the run would stay unmeasured.
            read_bytes=0,
            read_rows=0,
            cpu_microseconds=0,
            query_count=0,
            usage_updated_at=dt.datetime.now(dt.UTC),
        )
        # No row count and no duration, so the node keeps the ones of the build that wrote its table.
        update_node_system_properties(node, status=DataModelingJobStatus.COMPLETED, job_id=str(job.id))
        node.save(update_fields=["properties", "updated_at"])
    return str(job.id)


async def _feeds_a_row_consumer(team_id: int, saved_query_id: str, logger: FilteringBoundLogger) -> bool:
    """Whether a build of this model hands its rows to a destination, a workflow, or a property sync.

    Each build stages its rows for those consumers, and a build that follows a failed delivery
    stages them again. A skipped run would leave a failed delivery without that retry until a
    source changes, so a model with a consumer always builds.
    """
    binding = saved_query_binding(saved_query_id)
    # The job id only names the files a build stages. None of the gates read it.
    gates = (
        CDPProducer.for_view(team_id=team_id, saved_query_id=saved_query_id, job_id="", logger=logger),
        PersonPropertyRowSink(team_id=team_id, binding=binding, job_id="", logger=logger, is_incremental=False),
        AccountPropertyRowSink(team_id=team_id, binding=binding, job_id="", logger=logger),
    )
    for gate in gates:
        if await gate.should_run():
            return True
    return False


@activity.defn
async def skip_unchanged_build_activity(inputs: SkipUnchangedBuildInputs) -> SkipUnchangedBuildResult:
    """Record a scheduled build as unchanged when nothing the model reads has changed since its last build."""
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind()

    workflow_id = activity.info().workflow_id
    workflow_run_id = activity.info().workflow_run_id
    assert workflow_id
    assert workflow_run_id

    try:
        checked = await _check_inputs(inputs)
        feeds_a_row_consumer = checked.verdict.skip and await _feeds_a_row_consumer(
            inputs.team_id, checked.saved_query_id, logger
        )
    except Exception as error:
        # The check is an optimization, so a fault in it must cost a build and not fail the run.
        capture_exception(error)
        return SkipUnchangedBuildResult(build_reason=CHECK_FAILED_REASON)
    bind_data_modeling_log_context(inputs.team_id, checked.saved_query_id)

    if feeds_a_row_consumer:
        await logger.ainfo(f"Node {inputs.node_id} builds: {FEEDS_A_ROW_CONSUMER_REASON}")
        return SkipUnchangedBuildResult(
            input_snapshot=json.dumps(checked.current.to_stored()) if checked.current is not None else None,
            build_reason=FEEDS_A_ROW_CONSUMER_REASON,
        )

    if checked.verdict.skip and checked.recorded is not None:
        # The recorded snapshot carries the time of the build it came from, so the age limit
        # keeps counting from that build.
        job_id = await _record_unchanged_run(inputs, checked.recorded, workflow_id, workflow_run_id)
        await logger.ainfo(f"Skipped the build of node {inputs.node_id}: its inputs are unchanged")
        return SkipUnchangedBuildResult(unchanged_job_id=job_id)

    reason = checked.verdict.build_reason
    await logger.ainfo(
        f"Node {inputs.node_id} builds: {reason.value if reason else CHECK_FAILED_REASON} {checked.verdict.detail}"
    )
    return SkipUnchangedBuildResult(
        input_snapshot=json.dumps(checked.current.to_stored()) if checked.current is not None else None,
        build_reason=reason.value if reason is not None else CHECK_FAILED_REASON,
    )
