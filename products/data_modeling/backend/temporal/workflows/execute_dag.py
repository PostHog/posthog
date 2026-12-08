import json
import uuid
import asyncio
import datetime as dt
import dataclasses
from collections import defaultdict

import temporalio.common
import temporalio.workflow
import temporalio.exceptions
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.workflow import ParentClosePolicy

from posthog.exceptions_capture import capture_exception
from posthog.temporal.common.base import PostHogWorkflow

from products.data_modeling.backend.facade.enums import MaterializationRunTrigger
from products.data_modeling.backend.facade.models import DataModelingJobEngine
from products.data_modeling.backend.logic.cohort_scheduling import overran_tier
from products.data_modeling.backend.temporal.activities import (
    UPSTREAM_NAMES_IN_SKIP_REASON,
    GetDAGStructureInputs,
    NotifyDAGMaterializationFailuresInputs,
    PreemptDAGRunInputs,
    RecordScheduleOverrunInputs,
    RecordSkippedDataModelingJobsInputs,
    SkippedDataModelingNode,
    check_team_managed_warehouse_shadow_eligibility_activity,
    get_clickhouse_kill_switch_level_activity,
    get_dag_structure_activity,
    notify_dag_materialization_failures_activity,
    preempt_dag_run_activity,
    record_schedule_overrun_activity,
    record_skipped_data_modeling_jobs_activity,
)
from products.data_modeling.backend.temporal.activities.utils import strip_hostname_from_error
from products.data_modeling.backend.temporal.metrics import (
    COMPLETED_STATUS,
    FAILED_STATUS,
    get_dag_duration_metric,
    get_dag_finished_metric,
    get_dag_node_count_metric,
    get_trino_shadow_start_metric,
    record_request_to_finish,
    run_trigger,
    tag_run_request_on_workflow_span,
    tier_label,
)
from products.data_modeling.backend.temporal.workflows.materialize_view import (
    MaterializeViewWorkflow,
    MaterializeViewWorkflowInputs,
    MaterializeViewWorkflowResult,
    _is_cancellation,
    _status_of_run_ended_by,
)
from products.data_quality.backend.facade.contracts import CHECK_SUITE_WORKFLOW_NAME, MATERIALIZATION_GATE_ACTIVITY_NAME
from products.data_quality.backend.facade.enums import SuiteRunTrigger

MAX_CONCURRENT_CHILDREN = 10
# A Trino model runs for hours, so at the ClickHouse limit a shadow run cannot get through its DAG before its timeout.
TRINO_SHADOW_MAX_CONCURRENT_CHILDREN = 25
TRINO_SHADOW_CONCURRENCY_PATCH = "data-modeling-trino-shadow-concurrency"

TRINO_CHILD_LOCK_PATCH = "data-modeling-trino-child-lock"
BUILT_BY_ANOTHER_RUN_SKIP_REASON = "Being built by another run"

KILL_SWITCH_WINDOW_PATCH = "data-modeling-kill-switch-window"
# Under a ClickHouse kill switch a DAG run starts fewer materializations at once, so the CPU that the
# switch frees goes to interactive queries. A node that waits for a slot waits inside this workflow and
# holds no activity slot, so a smaller window does not grow the task queue that the worker scales on.
KILL_SWITCH_MAX_CONCURRENT_CHILDREN = {"off": MAX_CONCURRENT_CHILDREN, "light": 3, "full": 1}
KILL_SWITCH_RECHECK_INTERVAL = dt.timedelta(minutes=2)

TRINO_SHADOW_DAG_RUN_PATCH = "data-modeling-trino-shadow-dag-run"
SCHEDULE_OVERRUN_PATCH = "data-modeling-schedule-overrun-notice"
SLOWEST_SHARE_OF_RUN_TO_NAME = 0.5
# Under a day, so a run that uses its whole budget still ends before the next daily shadow starts.
TRINO_SHADOW_RUN_TIMEOUT = dt.timedelta(hours=23)


def trino_shadow_workflow_id(workflow_id: str, dag_id: str) -> str:
    """The fixed id of the Trino shadow run for the DAG run with this workflow id.

    Tier schedule runs are `execute-dag-{dag_id}:{tier}-{timestamp}`, so each cadence tier gets
    its own shadow id. Any other run shares one id per DAG. A fixed id lets Temporal refuse a
    second shadow while the previous one is still running.
    """
    tier = tier_schedule(workflow_id, dag_id)
    if tier:
        return f"execute-dag-trino-{dag_id}:{tier}"
    return f"execute-dag-trino-{dag_id}"


def tier_schedule(workflow_id: str, dag_id: str) -> str:
    tier_prefix = f"execute-dag-{dag_id}:"
    if not workflow_id.startswith(tier_prefix):
        return ""
    return workflow_id[len(tier_prefix) :].split("-", 1)[0]


def trino_build_workflow_id(dag_id: str, node_id: str) -> str:
    """The fixed id of the Trino build of one node.

    Temporal runs one workflow per id at a time, so a second run that reaches this node while the
    first still builds it cannot start a build of its own. Cancelling a Trino build does not stop
    its SQL, so this refusal is the only thing that keeps two runs from writing one table at once.
    The `materialize-view-{dag_id}-{node_id}` prefix is shared with ClickHouse builds, which is
    what preemption, job lookups and the abandoned-job reaper match on.
    """
    return f"materialize-view-{dag_id}-{node_id}-trino"


def manual_trino_workflow_id(dag_id: str) -> str:
    """A new id for a Trino run that a person starts by hand.

    Each manual run gets its own id, so manual runs of different models can overlap. The fixed
    build id of each node keeps two runs from building one model at once. The id shares the
    `execute-dag-trino-{dag_id}` prefix with the scheduled shadows, so one visibility query
    finds every Trino run of the DAG.
    """
    return f"execute-dag-trino-{dag_id}-manual-{uuid.uuid4()}"


async def _kill_switch_child_limit(team_id: int) -> int:
    try:
        level = await temporalio.workflow.execute_activity(
            get_clickhouse_kill_switch_level_activity,
            team_id,
            start_to_close_timeout=dt.timedelta(seconds=30),
            retry_policy=temporalio.common.RetryPolicy(maximum_attempts=1),
        )
    except temporalio.exceptions.ActivityError:
        return MAX_CONCURRENT_CHILDREN
    return KILL_SWITCH_MAX_CONCURRENT_CHILDREN.get(level, MAX_CONCURRENT_CHILDREN)


class _KillSwitchChildWindow:
    def __init__(self, team_id: int) -> None:
        self._team_id = team_id
        self._limit = MAX_CONCURRENT_CHILDREN
        self._running = 0
        self._waiting = 0
        self._checked_at: dt.datetime | None = None
        self._reading = False
        self._closed = False
        self._refresher: asyncio.Task[None] | None = None

    async def _refresh(self) -> None:
        if self._closed:
            return
        # The children of a level all arrive in the same instant. Without this wait they would enter
        # with the old limit while the first one is still reading the new one.
        if self._reading:
            await temporalio.workflow.wait_condition(lambda: not self._reading)
            return
        now = temporalio.workflow.now()
        if self._checked_at is not None and now - self._checked_at < KILL_SWITCH_RECHECK_INTERVAL:
            return
        self._reading = True
        try:
            self._checked_at = now
            self._limit = await _kill_switch_child_limit(self._team_id)
        finally:
            self._reading = False

    async def _refresh_while_children_wait(self) -> None:
        # One shared timer rereads the level. A timeout on each waiter would put a timer in the history
        # for every waiter on every completion, and frequent completions would keep resetting those
        # timeouts so that the level was never read again.
        while True:
            await temporalio.workflow.wait_condition(lambda: self._waiting > 0 or self._closed)
            if self._closed:
                return
            await temporalio.workflow.sleep(KILL_SWITCH_RECHECK_INTERVAL)
            await self._refresh()

    def close(self) -> None:
        self._closed = True

    async def __aenter__(self) -> None:
        if self._refresher is None:
            self._refresher = asyncio.create_task(self._refresh_while_children_wait())
        await self._refresh()
        while self._running >= self._limit:
            self._waiting += 1
            try:
                await temporalio.workflow.wait_condition(lambda: self._running < self._limit)
            finally:
                self._waiting -= 1
        self._running += 1

    async def __aexit__(self, *_: object) -> None:
        self._running -= 1


class EmptyDAGOrCycleError(Exception):
    """Raised when the DAG is empty or contains a cycle according to _dag_execution_levels."""

    pass


@dataclasses.dataclass(frozen=False)
class ExecuteDAGInputs:
    """Inputs for the ExecuteDAGWorkflow.

    Attributes:
        team_id: the team ID that owns the DAG.
        dag_id: the DAG to execute.
        node_ids: optional list of specific node IDs to materialize. If not provided,
            all materializable nodes in the DAG will be processed.
        shadow: a Trino shadow of a ClickHouse run. Its failures stay in job rows and metrics,
            so it runs no data quality checks and sends no failure notifications.
        manually_triggered_by_id: the user who asked for this run, when a person did.
        trigger: what started this run, a MaterializationRunTrigger value.
        requested_at: the ISO 8601 time of the request that started this run, when its start recorded one.
    """

    team_id: int
    dag_id: str
    node_ids: list[str] | None = None
    managed_warehouse_only: bool = False
    dangerously_execute_raw_sql: bool = False
    # Old workflow payloads contain this field, so removing it would prevent replay after deployment.
    duckgres_only: bool = False
    shadow: bool = False
    manually_triggered_by_id: int | None = None
    trigger: str = MaterializationRunTrigger.UNKNOWN.value
    requested_at: str | None = None

    @property
    def properties_to_log(self) -> dict:
        return {
            "team_id": self.team_id,
            "dag_id": self.dag_id,
            "node_ids": self.node_ids,
        }


def _serving_engine(inputs: ExecuteDAGInputs) -> str:
    engine = (
        DataModelingJobEngine.MANAGED_WAREHOUSE if inputs.managed_warehouse_only else DataModelingJobEngine.CLICKHOUSE
    )
    return engine.value


def _dag_status(*, successful_nodes: int, failed_nodes: int, skipped_nodes: int) -> str:
    if failed_nodes == 0 and skipped_nodes == 0:
        return COMPLETED_STATUS
    if successful_nodes == 0 and failed_nodes == 0:
        return "skipped"
    if successful_nodes == 0:
        return FAILED_STATUS
    return "partial_failure"


@dataclasses.dataclass(frozen=False)
class NodeResult:
    """Result for a single node materialization."""

    node_id: str
    success: bool
    rows_materialized: int | None = None
    duration_seconds: float | None = None
    error: str | None = None
    skipped: bool = False
    skip_reason: str | None = None
    quality_failed: bool = False
    quality_audited: bool = False
    trino_materialized: bool | None = None


@dataclasses.dataclass
class ExecuteDAGResult:
    """Result from the ExecuteDAGWorkflow.

    Attributes:
        dag_id: The DAG that was orchestrated.
        scheduled_nodes: Total number of nodes that were scheduled for materialization.
        successful_nodes: Number of nodes that materialized successfully.
        failed_nodes: Number of nodes that failed to materialize.
        skipped_nodes: Number of nodes skipped due to upstream failures.
        duration_seconds: Total duration of the workflow in seconds.
        node_results: Individual results for each node.
    """

    dag_id: str
    scheduled_nodes: int
    successful_nodes: int
    failed_nodes: int
    skipped_nodes: int
    duration_seconds: float
    node_results: list[NodeResult]


def _seconds_since(started_at: dt.datetime) -> float:
    return (temporalio.workflow.now() - started_at).total_seconds()


def _schedule_overrun_inputs(
    inputs: ExecuteDAGInputs,
    tier: str,
    duration_seconds: float,
    start_time: dt.datetime,
    node_results: list[NodeResult],
) -> RecordScheduleOverrunInputs:
    slow_enough_to_name = [
        result
        for result in node_results
        if (result.duration_seconds or 0) > duration_seconds * SLOWEST_SHARE_OF_RUN_TO_NAME
    ]
    slowest = max(slow_enough_to_name, key=lambda result: result.duration_seconds or 0, default=None)
    return RecordScheduleOverrunInputs(
        team_id=inputs.team_id,
        dag_id=inputs.dag_id,
        interval_seconds=int(tier),
        tier_schedule=tier_schedule(temporalio.workflow.info().workflow_id, inputs.dag_id),
        duration_seconds=duration_seconds,
        run_started_at=start_time.isoformat(),
        node_ids=[result.node_id for result in node_results],
        slowest_node_id=slowest.node_id if slowest is not None else None,
    )


def _get_edge_lookup(edges: list[tuple[str, str]]):
    edge_lookup = defaultdict(set)
    for source, target in edges:
        edge_lookup[target].add(source)
    return edge_lookup


def _get_dependent_lookup(edge_lookup: dict):
    # builds the inverse of the edge_lookup in the DAG object
    dependents = defaultdict(set)
    for target, sources in edge_lookup.items():
        for source in sources:
            dependents[source].add(target)
    return dependents


def _get_downstream_lookup(edge_lookup: dict):
    downstreams = _get_dependent_lookup(edge_lookup)

    def _get_all_downstream(node_id: str, visited: set[str]) -> set[str]:
        if node_id in visited:
            return set()
        visited.add(node_id)
        result = set(downstreams[node_id])
        for downstream in list(downstreams[node_id]):
            result.update(_get_all_downstream(downstream, visited))
        return result

    for node in list(downstreams.keys()):
        visited: set[str] = set()
        downstreams[node] = _get_all_downstream(node, visited)

    return downstreams


def _dag_execution_levels(
    team_id: int,
    dag_id: str,
    nodes: list[str],
    edge_lookup: dict,
) -> list[list[str]]:
    """Compute execution levels using kahn's topological sort."""
    node_set = set(nodes)
    in_degree = {}
    for node_id in node_set:
        # the intersection filters out nodes which may not be in the user requested node set
        in_degree[node_id] = len(edge_lookup.get(node_id, set()) & node_set)
    dependents = _get_dependent_lookup(edge_lookup)
    levels: list[list[str]] = []
    remaining = nodes.copy()
    while remaining:
        current_level = [node_id for node_id in remaining if in_degree[node_id] == 0]
        if not current_level:
            # we have extensive checks for cycles in DAGs. this is precautionary and shouldn't happen
            problem_nodes = {
                node_id: {
                    "in_degree": in_degree[node_id],
                    "dependencies": list(edge_lookup.get(node_id, set())),
                    "unfulfilled_dependencies": list(edge_lookup.get(node_id, set()) & set(remaining)),
                }
                for node_id in remaining
            }
            raise EmptyDAGOrCycleError(
                f"DAG is empty or contains a cycle: team={team_id} dag={dag_id} problem_nodes={problem_nodes}"
            )
        levels.append(current_level)
        for node_id in current_level:
            remaining.remove(node_id)
            for dependent in dependents[node_id]:
                if dependent in remaining:
                    in_degree[dependent] -= 1
    return levels


@temporalio.workflow.defn(name="data-modeling-execute-dag")
class ExecuteDAGWorkflow(PostHogWorkflow):
    """Temporal workflow to orchestrate materialization of all nodes in a DAG.

    This workflow:
    1. Fetches the DAG structure (nodes and edges)
    2. Computes execution levels based on dependencies
    3. Executes materialization workflows in parallel for each level
    4. Tracks success/failure and skips downstream nodes on failure
    """

    @staticmethod
    def parse_inputs(inputs: list[str]) -> ExecuteDAGInputs:
        """Parse inputs from the management command CLI."""
        loaded = json.loads(inputs[0])
        return ExecuteDAGInputs(**loaded)

    @temporalio.workflow.run
    async def run(self, inputs: ExecuteDAGInputs) -> ExecuteDAGResult:
        inputs = dataclasses.replace(
            inputs, trigger=run_trigger(temporalio.workflow.info().workflow_id, inputs.trigger)
        )
        tag_run_request_on_workflow_span(inputs.trigger, inputs.requested_at)
        engine = _serving_engine(inputs)
        try:
            result = await self._preempt_and_execute_dag(inputs)
        except (Exception, asyncio.CancelledError) as error:
            ended_status = _status_of_run_ended_by(error)
            if ended_status is not None:
                record_request_to_finish(inputs.trigger, inputs.requested_at, engine=engine, status=ended_status)
            raise
        record_request_to_finish(
            inputs.trigger,
            inputs.requested_at,
            engine=engine,
            status=_dag_status(
                successful_nodes=result.successful_nodes,
                failed_nodes=result.failed_nodes,
                skipped_nodes=result.skipped_nodes,
            ),
        )
        return result

    async def _preempt_and_execute_dag(self, inputs: ExecuteDAGInputs) -> ExecuteDAGResult:
        temporalio.workflow.logger.info("Starting ExecuteDAGWorkflow", extra=inputs.properties_to_log)
        # NOTE: this should be handled by temporal's cancellation policy but
        # we leave this in to clean up any jobs left in a dirty state
        await temporalio.workflow.execute_activity(
            preempt_dag_run_activity,
            PreemptDAGRunInputs(
                team_id=inputs.team_id,
                dag_id=inputs.dag_id,
                node_ids=inputs.node_ids,
                engine=_serving_engine(inputs),
            ),
            start_to_close_timeout=dt.timedelta(minutes=5),
            retry_policy=temporalio.common.RetryPolicy(
                maximum_attempts=3,
            ),
        )
        try:
            return await self._execute_dag(inputs)
        except asyncio.CancelledError:
            temporalio.workflow.logger.warning(
                "ExecuteDAGWorkflow was cancelled",
                extra=inputs.properties_to_log,
            )
            raise

    async def _execute_dag(self, inputs: ExecuteDAGInputs) -> ExecuteDAGResult:
        start_time = temporalio.workflow.now()
        # fetch DAG structure
        dag_structure = await temporalio.workflow.execute_activity(
            get_dag_structure_activity,
            GetDAGStructureInputs(
                team_id=inputs.team_id,
                dag_id=inputs.dag_id,
            ),
            start_to_close_timeout=dt.timedelta(minutes=5),
            retry_policy=temporalio.common.RetryPolicy(
                maximum_attempts=3,
            ),
        )
        executable_nodes = dag_structure.executable_nodes
        # filter to requested nodes if specified
        if inputs.node_ids:
            requested_node_set = set(inputs.node_ids)
            executable_nodes = [node_id for node_id in dag_structure.executable_nodes if node_id in requested_node_set]

        if not executable_nodes:
            temporalio.workflow.logger.info("No executable nodes found", extra=inputs.properties_to_log)
            end_time = temporalio.workflow.now()
            return ExecuteDAGResult(
                dag_id=inputs.dag_id,
                scheduled_nodes=0,
                successful_nodes=0,
                failed_nodes=0,
                skipped_nodes=0,
                duration_seconds=(end_time - start_time).total_seconds(),
                node_results=[],
            )

        if not inputs.managed_warehouse_only and temporalio.workflow.patched(TRINO_SHADOW_DAG_RUN_PATCH):
            await self._maybe_start_trino_shadow(inputs)

        edge_lookup = _get_edge_lookup(dag_structure.edges)
        levels = _dag_execution_levels(inputs.team_id, inputs.dag_id, executable_nodes, edge_lookup)

        temporalio.workflow.logger.info(
            "DAG execution levels",
            extra={
                "levels": levels,
                "num_levels": len(levels),
                "nodes_per_level": [len(level) for level in levels],
                **inputs.properties_to_log,
            },
        )

        node_results: list[NodeResult] = []
        ephemeral_node_set = set(dag_structure.ephemeral_nodes)
        failed_node_set: set[str] = set()
        quality_failed_node_set: set[str] = set()
        managed_warehouse_only = inputs.managed_warehouse_only
        serving_engine = _serving_engine(inputs)
        suspended_node_set: set[str] = set(dag_structure.suspended_nodes.get(serving_engine, []))
        downstreams = _get_downstream_lookup(edge_lookup)
        skipped_jobs: list[SkippedDataModelingNode] = []
        unavailable_trino_nodes: set[str] = set(dag_structure.suspended_nodes.get("managed_warehouse", []))
        skipped_trino_jobs: list[SkippedDataModelingNode] = []
        # execute child workflows with bounded concurrency using a sliding window;
        # the semaphore limits how many child workflows run simultaneously across
        # all levels to be a friendlier neighbor to managed warehouse and ClickHouse infrastructure
        max_concurrent_children = MAX_CONCURRENT_CHILDREN
        if managed_warehouse_only and temporalio.workflow.patched(TRINO_SHADOW_CONCURRENCY_PATCH):
            max_concurrent_children = TRINO_SHADOW_MAX_CONCURRENT_CHILDREN
        # Histories from before the patch must replay their timestamped child ids.
        trino_build_lock = managed_warehouse_only and temporalio.workflow.patched(TRINO_CHILD_LOCK_PATCH)
        # Histories from before the patch keep the semaphore, because its wake-up order decides the
        # order of child-start commands, and replay must reproduce that order.
        child_window: asyncio.Semaphore | _KillSwitchChildWindow
        if not managed_warehouse_only and temporalio.workflow.patched(KILL_SWITCH_WINDOW_PATCH):
            child_window = _KillSwitchChildWindow(inputs.team_id)
        else:
            child_window = asyncio.Semaphore(max_concurrent_children)
        for i, level in enumerate(levels):
            temporalio.workflow.logger.info(
                f"Executing level {i + 1}/{len(levels)}",
                extra={"nodes": level, **inputs.properties_to_log},
            )
            execute_nodes = []
            skip_nodes = []
            ephemeral_nodes = []
            for node_id in level:
                should_skip = False
                skip_reason = None
                failed_upstream: list[str] = []
                suspended_upstream: list[str] = []
                if node_id in suspended_node_set:
                    # a node paused for its own failures keeps its Failed job as the latest one, which
                    # is what the resume banner and the failure digest both read
                    should_skip = True
                    skip_reason = "Node suspended after repeated materialization failures"
                else:
                    for blocked_id in sorted(failed_node_set) + sorted(suspended_node_set):
                        if node_id not in downstreams[blocked_id]:
                            continue
                        suspended = blocked_id in suspended_node_set
                        if blocked_id in (suspended_upstream if suspended else failed_upstream):
                            continue
                        (suspended_upstream if suspended else failed_upstream).append(blocked_id)
                        if not should_skip:
                            should_skip = True
                            if suspended:
                                verb = "suspended"
                            elif blocked_id in quality_failed_node_set:
                                verb = "failed data quality checks"
                            else:
                                verb = "failed"
                            skip_reason = f"Upstream node {blocked_id} {verb}"
                if should_skip:
                    skip_nodes.append((node_id, skip_reason))
                    if node_id not in ephemeral_node_set and (failed_upstream or suspended_upstream):
                        skipped_jobs.append(
                            SkippedDataModelingNode(
                                node_id=node_id,
                                failed_upstream_node_ids=failed_upstream[:UPSTREAM_NAMES_IN_SKIP_REASON],
                                failed_upstream_total=len(failed_upstream),
                                suspended_upstream_node_ids=suspended_upstream[:UPSTREAM_NAMES_IN_SKIP_REASON],
                                suspended_upstream_total=len(suspended_upstream),
                            )
                        )
                elif node_id in ephemeral_node_set:
                    ephemeral_nodes.append(node_id)
                else:
                    execute_nodes.append(node_id)

            for node_id, skip_reason in skip_nodes:
                node_results.append(
                    NodeResult(
                        node_id=node_id,
                        success=False,
                        skipped=True,
                        skip_reason=skip_reason,
                    )
                )
            for node_id in ephemeral_nodes:
                node_results.append(
                    NodeResult(
                        node_id=node_id,
                        success=True,
                    )
                )
                temporalio.workflow.logger.info(
                    f"Node {node_id} is ephemeral, skipping materialization",
                    extra=inputs.properties_to_log,
                )

            if not execute_nodes:
                continue

            async def _run_child(node_id: str) -> NodeResult:
                async with child_window:
                    blocked_trino_upstreams = sorted(
                        upstream for upstream in unavailable_trino_nodes if node_id in downstreams[upstream]
                    )
                    child_inputs = MaterializeViewWorkflowInputs(
                        team_id=inputs.team_id,
                        dag_id=inputs.dag_id,
                        node_id=node_id,
                        managed_warehouse_only=managed_warehouse_only,
                        dangerously_execute_raw_sql=inputs.dangerously_execute_raw_sql,
                        manually_triggered_by_id=inputs.manually_triggered_by_id,
                        skip_trino=bool(blocked_trino_upstreams),
                        trigger=inputs.trigger,
                        requested_at=inputs.requested_at,
                    )
                    trino_skip = (
                        SkippedDataModelingNode(
                            node_id=node_id,
                            failed_upstream_node_ids=blocked_trino_upstreams[:UPSTREAM_NAMES_IN_SKIP_REASON],
                            failed_upstream_total=len(blocked_trino_upstreams),
                        )
                        if blocked_trino_upstreams
                        else None
                    )
                    if trino_skip is not None and managed_warehouse_only:
                        skipped_trino_jobs.append(trino_skip)
                        return NodeResult(
                            node_id=node_id,
                            success=False,
                            skipped=True,
                            skip_reason="Upstream Trino materialization unavailable",
                            trino_materialized=False,
                        )
                    child_id = (
                        trino_build_workflow_id(inputs.dag_id, node_id)
                        if trino_build_lock
                        else f"materialize-view-{inputs.dag_id}-{node_id}-{start_time.isoformat()}"
                    )
                    child_started_at = temporalio.workflow.now()
                    try:
                        handle = await temporalio.workflow.start_child_workflow(
                            MaterializeViewWorkflow.run,
                            child_inputs,
                            id=child_id,
                            parent_close_policy=ParentClosePolicy.REQUEST_CANCEL,
                            retry_policy=temporalio.common.RetryPolicy(
                                maximum_attempts=1,  # retries handled within child workflow
                            ),
                        )
                    except WorkflowAlreadyStartedError:
                        if not trino_build_lock:
                            raise
                        temporalio.workflow.logger.info(
                            f"Node {node_id} is being built on Trino by another run, skipping",
                            extra=inputs.properties_to_log,
                        )
                        skipped_trino_jobs.append(SkippedDataModelingNode(node_id=node_id, built_by_another_run=True))
                        return NodeResult(
                            node_id=node_id,
                            success=False,
                            skipped=True,
                            skip_reason=BUILT_BY_ANOTHER_RUN_SKIP_REASON,
                            trino_materialized=False,
                        )
                    try:
                        result: MaterializeViewWorkflowResult = await handle
                        if trino_skip is not None and result.trino_materialized is False:
                            skipped_trino_jobs.append(trino_skip)
                        if result.quality_blocking_failures is not None and result.quality_blocking_failures > 0:
                            temporalio.workflow.logger.warning(
                                f"Node {node_id} materialized but was not published: "
                                f"{result.quality_blocking_failures} data quality checks failed",
                                extra=inputs.properties_to_log,
                            )
                            return NodeResult(
                                node_id=node_id,
                                success=False,
                                duration_seconds=result.duration_seconds,
                                error=f"Not published: {result.quality_blocking_failures} data quality checks failed",
                                quality_failed=True,
                                quality_audited=True,
                            )
                        temporalio.workflow.logger.info(
                            f"Node {node_id} materialized successfully",
                            extra={"rows_materialized": result.rows_materialized, **inputs.properties_to_log},
                        )
                        return NodeResult(
                            node_id=node_id,
                            success=True,
                            rows_materialized=result.rows_materialized,
                            duration_seconds=result.duration_seconds,
                            quality_audited=result.quality_audited,
                            trino_materialized=result.trino_materialized,
                        )
                    except temporalio.exceptions.ChildWorkflowError as e:
                        error_message = str(e.cause) if e.cause else str(e)
                        temporalio.workflow.logger.error(
                            f"Node {node_id} failed to materialize: {error_message}",
                            extra=inputs.properties_to_log,
                        )
                        return NodeResult(
                            node_id=node_id,
                            success=False,
                            duration_seconds=_seconds_since(child_started_at),
                            error=strip_hostname_from_error(error_message),
                        )
                    except Exception as e:
                        capture_exception(e)
                        error_str = str(e)
                        temporalio.workflow.logger.error(
                            f"Node {node_id} failed with unexpected error: {error_str}",
                            extra=inputs.properties_to_log,
                        )
                        return NodeResult(
                            node_id=node_id,
                            success=False,
                            duration_seconds=_seconds_since(child_started_at),
                            error=strip_hostname_from_error(error_str),
                        )

            level_results = await asyncio.gather(*[_run_child(node_id) for node_id in execute_nodes])
            for nr in level_results:
                node_results.append(nr)
                if nr.trino_materialized is True:
                    unavailable_trino_nodes.discard(nr.node_id)
                if nr.trino_materialized is False or (not managed_warehouse_only and nr.trino_materialized is None):
                    unavailable_trino_nodes.add(nr.node_id)
                # A node another run builds did not fail. Its dependents skip through unavailable_trino_nodes instead.
                if not nr.success and nr.skip_reason != BUILT_BY_ANOTHER_RUN_SKIP_REASON:
                    failed_node_set.add(nr.node_id)
                    if nr.quality_failed:
                        quality_failed_node_set.add(nr.node_id)

        if isinstance(child_window, _KillSwitchChildWindow):
            child_window.close()

        if skipped_jobs:
            await temporalio.workflow.execute_activity(
                record_skipped_data_modeling_jobs_activity,
                RecordSkippedDataModelingJobsInputs(
                    team_id=inputs.team_id,
                    dag_id=inputs.dag_id,
                    engine=serving_engine,
                    skipped_nodes=skipped_jobs,
                    manually_triggered_by_id=inputs.manually_triggered_by_id,
                ),
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
            )

        if skipped_trino_jobs:
            await temporalio.workflow.execute_activity(
                record_skipped_data_modeling_jobs_activity,
                RecordSkippedDataModelingJobsInputs(
                    team_id=inputs.team_id,
                    dag_id=inputs.dag_id,
                    engine=DataModelingJobEngine.MANAGED_WAREHOUSE.value,
                    skipped_nodes=skipped_trino_jobs,
                    run_started_at=start_time.isoformat(),
                    manually_triggered_by_id=inputs.manually_triggered_by_id,
                ),
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
            )

        # compute summary
        end_time = temporalio.workflow.now()
        duration_seconds = (end_time - start_time).total_seconds()

        successful_nodes = sum(1 for r in node_results if r.success and not r.skipped)
        failed_nodes = sum(1 for r in node_results if not r.success and not r.skipped)
        skipped_nodes = sum(1 for r in node_results if r.skipped)

        temporalio.workflow.logger.info(
            "ExecuteDAGWorkflow completed",
            extra={
                "total_nodes": len(node_results),
                "successful_nodes": successful_nodes,
                "failed_nodes": failed_nodes,
                "skipped_nodes": skipped_nodes,
                "duration_seconds": duration_seconds,
                **inputs.properties_to_log,
            },
        )
        # DAG-level metrics
        dag_status = _dag_status(
            successful_nodes=successful_nodes, failed_nodes=failed_nodes, skipped_nodes=skipped_nodes
        )
        engine = _serving_engine(inputs)
        tier = tier_label(temporalio.workflow.info().workflow_id)
        get_dag_finished_metric(dag_status, engine, tier=tier).add(1)
        get_dag_duration_metric(engine, tier=tier).record(duration_seconds)
        get_dag_node_count_metric("successful", engine).record(successful_nodes)
        get_dag_node_count_metric("failed", engine).record(failed_nodes)
        get_dag_node_count_metric("skipped", engine).record(skipped_nodes)

        if not inputs.shadow:
            await self._run_data_quality_checks(inputs, node_results)

        if failed_nodes and not inputs.shadow:
            await temporalio.workflow.execute_activity(
                notify_dag_materialization_failures_activity,
                NotifyDAGMaterializationFailuresInputs(
                    team_id=inputs.team_id,
                    dag_id=inputs.dag_id,
                    parent_workflow_id=temporalio.workflow.info().workflow_id,
                    run_started_at=start_time.isoformat(),
                ),
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
            )

        await self._record_schedule_overrun(inputs, tier, duration_seconds, start_time, node_results)

        return ExecuteDAGResult(
            dag_id=inputs.dag_id,
            scheduled_nodes=len(node_results),
            successful_nodes=successful_nodes,
            failed_nodes=failed_nodes,
            skipped_nodes=skipped_nodes,
            duration_seconds=duration_seconds,
            node_results=node_results,
        )

    async def _record_schedule_overrun(
        self,
        inputs: ExecuteDAGInputs,
        tier: str,
        duration_seconds: float,
        start_time: dt.datetime,
        node_results: list[NodeResult],
    ) -> None:
        if inputs.shadow or not temporalio.workflow.patched(SCHEDULE_OVERRUN_PATCH):
            return
        if not overran_tier(tier, duration_seconds):
            return
        try:
            await temporalio.workflow.execute_activity(
                record_schedule_overrun_activity,
                _schedule_overrun_inputs(inputs, tier, duration_seconds, start_time, node_results),
                start_to_close_timeout=dt.timedelta(minutes=1),
                schedule_to_close_timeout=dt.timedelta(minutes=3),
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
            )
        except temporalio.exceptions.ActivityError as e:
            if _is_cancellation(e):
                raise
            temporalio.workflow.logger.warning(
                "Could not record the schedule overrun", extra={"error": str(e), **inputs.properties_to_log}
            )

    async def _maybe_start_trino_shadow(self, inputs: ExecuteDAGInputs) -> None:
        """Start a managed_warehouse_only run of the same nodes when the org shadows into Trino.

        ABANDON and never awaited, so the Trino runtime can neither delay nor fail this run. When
        the previous shadow of this tier is still running, this one is skipped rather than
        restarting it, so a slow Trino never builds a backlog.
        """
        try:
            eligible = await temporalio.workflow.execute_activity(
                check_team_managed_warehouse_shadow_eligibility_activity,
                inputs.team_id,
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
            )
            if not eligible:
                return
            await temporalio.workflow.start_child_workflow(
                ExecuteDAGWorkflow.run,
                ExecuteDAGInputs(
                    team_id=inputs.team_id,
                    dag_id=inputs.dag_id,
                    node_ids=inputs.node_ids,
                    managed_warehouse_only=True,
                    dangerously_execute_raw_sql=inputs.dangerously_execute_raw_sql,
                    shadow=True,
                    trigger=inputs.trigger,
                    requested_at=inputs.requested_at,
                    manually_triggered_by_id=inputs.manually_triggered_by_id,
                ),
                id=trino_shadow_workflow_id(temporalio.workflow.info().workflow_id, inputs.dag_id),
                parent_close_policy=ParentClosePolicy.ABANDON,
                # Later shadows of this tier are skipped while one runs, so a hung run must end.
                execution_timeout=TRINO_SHADOW_RUN_TIMEOUT,
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=1),
            )
            get_trino_shadow_start_metric("started").add(1)
        except WorkflowAlreadyStartedError:
            # A shadow that hangs until its timeout emits no DAG metric, so a rising skip rate is its only signal.
            get_trino_shadow_start_metric("skipped_still_running").add(1)
            temporalio.workflow.logger.info(
                "Previous Trino shadow run is still running, skipping", extra=inputs.properties_to_log
            )
        except Exception as e:
            if _is_cancellation(e):
                raise
            get_trino_shadow_start_metric("error").add(1)
            capture_exception(e)
            temporalio.workflow.logger.warning(
                "Could not start the Trino shadow run", extra={"error": str(e), **inputs.properties_to_log}
            )

    async def _run_data_quality_checks(self, inputs: ExecuteDAGInputs, node_results: list[NodeResult]) -> None:
        """Fire the check suite for the nodes this run refreshed but did not audit per-node.

        Best-effort and fully isolated: started by registered name so data_modeling never imports
        the catalog product, and ABANDON so a check suite can neither delay nor fail the DAG. The
        node ids come from recorded child results, so replay stays deterministic.

        The gate activity owns the feature flag and the "are there any checks here" question, both
        of which need the database. Asking first keeps a team with no checks, or an org that never
        opted in, from paying for a child workflow and a suite row on every materialization.
        """
        checkable_node_ids = [
            result.node_id
            for result in node_results
            if result.success and not result.skipped and not result.quality_audited
        ]
        if not checkable_node_ids:
            return

        try:
            checks_needed = await temporalio.workflow.execute_activity(
                MATERIALIZATION_GATE_ACTIVITY_NAME,
                {"team_id": inputs.team_id, "node_ids": checkable_node_ids},
                start_to_close_timeout=dt.timedelta(minutes=1),
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
            )
            if not checks_needed:
                return

            await temporalio.workflow.start_child_workflow(
                CHECK_SUITE_WORKFLOW_NAME,
                {
                    "team_id": inputs.team_id,
                    "trigger": SuiteRunTrigger.MATERIALIZATION.value,
                    "node_ids": checkable_node_ids,
                },
                id=f"data-quality-run-suite-{inputs.dag_id}-{temporalio.workflow.info().run_id}",
                parent_close_policy=ParentClosePolicy.ABANDON,
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=1),
            )
        except Exception as e:
            capture_exception(e)
            temporalio.workflow.logger.warning(
                "Could not start the data quality check suite", extra=inputs.properties_to_log
            )
