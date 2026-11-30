import uuid
from datetime import UTC, datetime, timedelta

import pytest
import time_machine
import unittest.mock

import pytest_asyncio
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import ActivityEnvironment

from posthog.sync import database_sync_to_async

from products.data_modeling.backend.facade.api import mark_node_suspended
from products.data_modeling.backend.facade.models import (
    DAG,
    DataModelingJob,
    DataModelingJobEngine,
    DataModelingJobStatus,
    DataWarehouseSavedQuery,
    Node,
    NodeType,
)
from products.data_modeling.backend.temporal.activities.preempt_dag_run import (
    ABANDONED_ERROR,
    PREEMPTED_ERROR,
    PreemptDAGRunInputs,
    preempt_dag_run_activity,
    single_node_workflow_id,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db]

DAG_ID = "019e4d6a-1d8a-7569-97f5-a78ab8467820"
NODE_HOURLY = "11111111-1111-1111-1111-111111111111"
NODE_QUARTER_HOURLY = "22222222-2222-2222-2222-222222222222"
# Ran under the hourly tier, but a reconcile has since moved it to the 15-minute tier, so the
# 15-minute run now owns a node whose in-flight job belongs to the hourly run.
NODE_MIGRATED = "33333333-3333-3333-3333-333333333333"
# In no tier at all, so no run ever owns it.
NODE_ORPHAN = "44444444-4444-4444-4444-444444444444"

# Mirrors execute_dag.py: child id is materialize-view-{dag_id}-{node_id}-{ts}, and the
# parent (tier) id is execute-dag-{dag_id}:{interval_seconds}-{ts}.
PARENT_HOURLY = f"execute-dag-{DAG_ID}:3600-2026-07-24T13:00:00"
PARENT_QUARTER_HOURLY = f"execute-dag-{DAG_ID}:900-2026-07-24T13:00:00"


def _child_workflow_id(node_id: str) -> str:
    return f"materialize-view-{DAG_ID}-{node_id}-2026-07-24T13:00:00"


@pytest_asyncio.fixture
async def tier_jobs(ateam):
    """One RUNNING job per cadence tier of the same DAG, on disjoint nodes."""

    async def make(node_id: str, parent_workflow_id: str) -> DataModelingJob:
        return await database_sync_to_async(DataModelingJob.objects.create)(
            team=ateam,
            status=DataModelingJobStatus.RUNNING,
            workflow_id=_child_workflow_id(node_id),
            parent_workflow_id=parent_workflow_id,
        )

    yield {
        NODE_HOURLY: await make(NODE_HOURLY, PARENT_HOURLY),
        NODE_QUARTER_HOURLY: await make(NODE_QUARTER_HOURLY, PARENT_QUARTER_HOURLY),
        # Shares the hourly run's parent with NODE_HOURLY.
        NODE_MIGRATED: await make(NODE_MIGRATED, PARENT_HOURLY),
    }


@pytest_asyncio.fixture
async def single_node_dag(ateam):
    """A DAG whose nodes cover each case a ClickHouse run builds or skips, and one node in another DAG."""
    dag = await database_sync_to_async(DAG.objects.create)(team=ateam, name="preempt-dag")
    other_dag = await database_sync_to_async(DAG.objects.create)(team=ateam, name="other-dag")
    saved_queries: list[DataWarehouseSavedQuery] = []

    async def make_node(node_dag: DAG, name: str, node_type: NodeType = NodeType.MAT_VIEW) -> Node:
        saved_query = await database_sync_to_async(DataWarehouseSavedQuery.objects.create)(
            team=ateam, name=name, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        saved_queries.append(saved_query)
        return await database_sync_to_async(Node.objects.create)(
            team=ateam, dag=node_dag, saved_query=saved_query, type=node_type
        )

    nodes = {
        "built": await make_node(dag, "built"),
        "sibling": await make_node(dag, "sibling"),
        "suspended": await make_node(dag, "suspended"),
        "view": await make_node(dag, "view", NodeType.VIEW),
        "other_dag": await make_node(other_dag, "other_dag"),
    }
    mark_node_suspended(
        nodes["suspended"], engine=DataModelingJobEngine.CLICKHOUSE, reason="failed repeatedly", job_id="job"
    )
    await database_sync_to_async(nodes["suspended"].save)()
    yield dag, nodes
    for node in nodes.values():
        await database_sync_to_async(node.delete)()
    for saved_query in saved_queries:
        await database_sync_to_async(saved_query.delete)()
    for created_dag in (dag, other_dag):
        await database_sync_to_async(created_dag.delete)()


NOT_FOUND = RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")
UNAVAILABLE = RPCError("temporal unavailable", RPCStatusCode.UNAVAILABLE, b"")


async def _run_activity(
    team_id: int,
    node_ids: list[str] | None,
    workflow_status: dict[str, WorkflowExecutionStatus | Exception] | None = None,
    engine: DataModelingJobEngine | None = None,
    dag_id: str = DAG_ID,
) -> list[str]:
    """Run the activity against a stubbed Temporal client, returning the workflows it cancelled.

    `workflow_status` maps a workflow id, or `{workflow_id}:{run_id}` for one run of it, to what
    describe() does: a status to report, or an exception to raise. Anything unlisted is reported
    as still RUNNING.
    """
    cancelled: list[str] = []
    statuses: dict[str, WorkflowExecutionStatus | Exception] = workflow_status or {}

    def get_workflow_handle(workflow_id: str, run_id: str | None = None) -> unittest.mock.MagicMock:
        handle = unittest.mock.MagicMock()

        async def cancel() -> None:
            cancelled.append(workflow_id)

        async def describe() -> unittest.mock.MagicMock:
            outcome = statuses.get(
                f"{workflow_id}:{run_id}", statuses.get(workflow_id, WorkflowExecutionStatus.RUNNING)
            )
            if isinstance(outcome, Exception):
                raise outcome
            description = unittest.mock.MagicMock()
            description.status = outcome
            return description

        handle.cancel = cancel
        handle.describe = describe
        return handle

    client = unittest.mock.MagicMock()
    client.get_workflow_handle = unittest.mock.MagicMock(side_effect=get_workflow_handle)

    with unittest.mock.patch(
        "products.data_modeling.backend.temporal.activities.preempt_dag_run.async_connect",
        unittest.mock.AsyncMock(return_value=client),
    ):
        await ActivityEnvironment().run(
            preempt_dag_run_activity,
            PreemptDAGRunInputs(
                team_id=team_id,
                dag_id=dag_id,
                node_ids=node_ids,
                **({"engine": engine} if engine is not None else {}),
            ),
        )
    return cancelled


@pytest.mark.parametrize(
    "preempting_engine,spared_engine",
    [
        (DataModelingJobEngine.MANAGED_WAREHOUSE, DataModelingJobEngine.CLICKHOUSE),
        (DataModelingJobEngine.CLICKHOUSE, DataModelingJobEngine.MANAGED_WAREHOUSE),
    ],
)
async def test_preempt_only_touches_the_runs_own_engine(
    preempting_engine: DataModelingJobEngine, spared_engine: DataModelingJobEngine, ateam
) -> None:
    jobs = {
        engine: await database_sync_to_async(DataModelingJob.objects.create)(
            team=ateam,
            status=DataModelingJobStatus.RUNNING,
            engine=engine,
            workflow_id=f"materialize-view-{DAG_ID}-{NODE_HOURLY}-{engine}-2026-07-24T13:00:00",
            parent_workflow_id=PARENT_HOURLY,
        )
        for engine in (DataModelingJobEngine.CLICKHOUSE, DataModelingJobEngine.MANAGED_WAREHOUSE)
    }

    await _run_activity(
        ateam.pk,
        [NODE_HOURLY],
        workflow_status={job.workflow_id or "": WorkflowExecutionStatus.COMPLETED for job in jobs.values()},
        engine=preempting_engine,
    )

    for job in jobs.values():
        await database_sync_to_async(job.refresh_from_db)()
    assert jobs[preempting_engine].status == DataModelingJobStatus.FAILED
    assert jobs[spared_engine].status == DataModelingJobStatus.RUNNING


@pytest.mark.parametrize(
    "owned,engine,expected_preempted",
    [
        pytest.param(
            ["built"], DataModelingJobEngine.CLICKHOUSE, ["built"], id="owned_node_preempts_its_single_node_run"
        ),
        pytest.param(
            None, DataModelingJobEngine.CLICKHOUSE, ["built", "sibling"], id="whole_dag_run_preempts_every_built_node"
        ),
        pytest.param(
            [], DataModelingJobEngine.CLICKHOUSE, ["built", "sibling"], id="empty_node_ids_preempts_every_built_node"
        ),
        # The DAG run skips these nodes, so the single-node run is the only run that builds them.
        pytest.param(
            ["suspended"], DataModelingJobEngine.CLICKHOUSE, [], id="suspended_node_keeps_its_single_node_run"
        ),
        pytest.param(["view"], DataModelingJobEngine.CLICKHOUSE, [], id="ephemeral_view_keeps_its_single_node_run"),
        # A Trino run preempts nothing, and single-node runs only write the ClickHouse table.
        pytest.param(["built"], DataModelingJobEngine.MANAGED_WAREHOUSE, [], id="trino_run_spares_single_node_runs"),
    ],
)
async def test_a_dag_run_preempts_single_node_runs_of_its_nodes(
    owned: list[str] | None,
    engine: DataModelingJobEngine,
    expected_preempted: list[str],
    ateam,
    single_node_dag,
) -> None:
    dag, nodes = single_node_dag
    jobs = {
        name: await database_sync_to_async(DataModelingJob.objects.create)(
            team=ateam,
            status=DataModelingJobStatus.RUNNING,
            workflow_id=single_node_workflow_id(str(node.id)),
        )
        for name, node in nodes.items()
    }
    # The rows' runs have ended, so a Trino run that took them as its own would reap them.
    workflow_status: dict[str, WorkflowExecutionStatus | Exception] = {
        job.workflow_id or "": WorkflowExecutionStatus.COMPLETED for job in jobs.values()
    }

    cancelled = await _run_activity(
        ateam.pk,
        None if owned is None else [str(nodes[name].id) for name in owned],
        workflow_status=workflow_status,
        engine=engine,
        dag_id=str(dag.id),
    )

    for name, job in jobs.items():
        await database_sync_to_async(job.refresh_from_db)()
        expected = (
            (DataModelingJobStatus.FAILED, PREEMPTED_ERROR)
            if name in expected_preempted
            else (DataModelingJobStatus.RUNNING, None)
        )
        assert (job.status, job.error) == expected, name
    assert sorted(cancelled) == sorted(single_node_workflow_id(str(nodes[name].id)) for name in expected_preempted)


@pytest.mark.parametrize(
    "engine,clamp_error,expected_calls,expected_status",
    [
        pytest.param(
            DataModelingJobEngine.CLICKHOUSE, None, 1, DataModelingJobStatus.FAILED, id="clickhouse_run_clamps"
        ),
        pytest.param(
            DataModelingJobEngine.CLICKHOUSE,
            RuntimeError("temporal down"),
            1,
            DataModelingJobStatus.FAILED,
            id="failed_clamp_still_preempts",
        ),
        pytest.param(
            DataModelingJobEngine.MANAGED_WAREHOUSE, None, 0, DataModelingJobStatus.RUNNING, id="trino_run_skips_clamp"
        ),
    ],
)
async def test_a_clickhouse_run_clamps_its_dag_to_the_plan_floor(
    engine: DataModelingJobEngine,
    clamp_error: Exception | None,
    expected_calls: int,
    expected_status: DataModelingJobStatus,
    ateam,
) -> None:
    job = await database_sync_to_async(DataModelingJob.objects.create)(
        team=ateam,
        status=DataModelingJobStatus.RUNNING,
        engine=engine,
        workflow_id=_child_workflow_id(NODE_HOURLY),
        parent_workflow_id=PARENT_HOURLY,
    )

    with unittest.mock.patch(
        "products.data_modeling.backend.temporal.activities.preempt_dag_run.clamp_dag_targets_to_plan_floor",
        side_effect=clamp_error,
    ) as clamp:
        await _run_activity(ateam.pk, [NODE_HOURLY], engine=engine)

    await database_sync_to_async(job.refresh_from_db)()
    assert clamp.call_args_list == [unittest.mock.call(ateam.pk, DAG_ID)] * expected_calls
    assert job.status == expected_status


@pytest.mark.parametrize(
    "engine,workflow_status,expect_cancelled,expected_status,expected_error",
    [
        pytest.param(
            DataModelingJobEngine.CLICKHOUSE,
            WorkflowExecutionStatus.RUNNING,
            True,
            DataModelingJobStatus.FAILED,
            PREEMPTED_ERROR,
            id="clickhouse_build_is_preempted",
        ),
        # Cancelling a Trino build does not stop its SQL.
        pytest.param(
            DataModelingJobEngine.MANAGED_WAREHOUSE,
            WorkflowExecutionStatus.RUNNING,
            False,
            DataModelingJobStatus.RUNNING,
            None,
            id="running_trino_build_is_left_alone",
        ),
        pytest.param(
            DataModelingJobEngine.MANAGED_WAREHOUSE,
            WorkflowExecutionStatus.TERMINATED,
            False,
            DataModelingJobStatus.FAILED,
            ABANDONED_ERROR,
            # A later build runs under the same fixed id, so only the row's own run shows it ended.
            id="abandoned_trino_build_is_reaped",
        ),
    ],
)
async def test_an_owned_build_is_preempted_only_on_clickhouse(
    engine: DataModelingJobEngine,
    workflow_status: WorkflowExecutionStatus,
    expect_cancelled: bool,
    expected_status: DataModelingJobStatus,
    expected_error: str | None,
    ateam,
) -> None:
    workflow_id = f"materialize-view-{DAG_ID}-{NODE_HOURLY}-trino"
    job = await database_sync_to_async(DataModelingJob.objects.create)(
        team=ateam,
        status=DataModelingJobStatus.RUNNING,
        engine=engine,
        workflow_id=workflow_id,
        workflow_run_id="run-1",
        parent_workflow_id=PARENT_HOURLY,
    )

    cancelled = await _run_activity(
        ateam.pk, [NODE_HOURLY], workflow_status={f"{workflow_id}:run-1": workflow_status}, engine=engine
    )

    await database_sync_to_async(job.refresh_from_db)()
    assert cancelled == ([workflow_id] if expect_cancelled else [])
    assert job.status == expected_status
    assert job.error == expected_error


@pytest.mark.parametrize(
    "node_ids,expected_preempted",
    [
        # The bug: the 15-minute tier must not touch the hourly tier's unrelated nodes.
        pytest.param([NODE_QUARTER_HOURLY], [NODE_QUARTER_HOURLY], id="scopes_to_own_tier"),
        # Claiming a node whose in-flight job belongs to another tier's run must not take that
        # run's siblings down with it — which cancelling the shared parent workflow would.
        pytest.param([NODE_MIGRATED], [NODE_MIGRATED], id="migrated_node_spares_its_old_runs_siblings"),
        # Legacy single whole-DAG schedule carries no node set and still preempts everything.
        pytest.param(None, [NODE_HOURLY, NODE_QUARTER_HOURLY, NODE_MIGRATED], id="no_node_ids_preempts_whole_dag"),
        # A tier whose nodes have no running jobs preempts nothing at all.
        pytest.param([str(uuid.uuid4())], [], id="unrelated_nodes_preempt_nothing"),
    ],
)
@time_machine.travel("2026-10-16T12:00:00Z", tick=False)
async def test_preempt_is_scoped_to_the_tiers_own_nodes(
    node_ids: list[str] | None,
    expected_preempted: list[str],
    ateam,
    tier_jobs,
) -> None:
    finished = datetime(2026, 10, 16, 12, tzinfo=UTC)
    started = finished - timedelta(days=1)
    await database_sync_to_async(DataModelingJob.objects.filter(id__in=[job.id for job in tier_jobs.values()]).update)(
        last_run_at=started
    )
    cancelled = await _run_activity(ateam.pk, node_ids)

    for node_id, job in tier_jobs.items():
        await database_sync_to_async(job.refresh_from_db)()
        if node_id in expected_preempted:
            assert job.status == DataModelingJobStatus.FAILED
            assert job.error == PREEMPTED_ERROR
            assert job.last_run_at == finished
        else:
            # Every other job's workflow reports RUNNING, so it is neither preempted nor reaped.
            assert job.status == DataModelingJobStatus.RUNNING
            assert job.error is None
            assert job.last_run_at == started

    # Only the owned nodes' own materialize workflows are cancelled. Cancelling a parent
    # would cascade to its siblings via ParentClosePolicy.REQUEST_CANCEL, which is the
    # over-broad cancellation this scoping exists to prevent.
    assert sorted(cancelled) == sorted(_child_workflow_id(node_id) for node_id in expected_preempted)
    assert not {PARENT_HOURLY, PARENT_QUARTER_HOURLY} & set(cancelled)


@pytest.mark.parametrize(
    "status,expect_reaped",
    [
        pytest.param(WorkflowExecutionStatus.COMPLETED, True, id="closed_workflow_is_reaped"),
        pytest.param(WorkflowExecutionStatus.TERMINATED, True, id="terminated_workflow_is_reaped"),
        pytest.param(NOT_FOUND, True, id="missing_workflow_is_reaped"),
        # The one that age could not tell apart: still running, just slow. Nothing bounds a
        # materialization's wall clock, so this must be decided by status, not elapsed time.
        pytest.param(WorkflowExecutionStatus.RUNNING, False, id="slow_live_workflow_is_left_alone"),
        # A transient RPC failure proves nothing about the workflow. Treating it as "gone" would
        # mark a live job Failed without cancelling it — the exact corruption this fix prevents,
        # and unrecoverable because succeed_materialization won't overwrite a terminal status.
        pytest.param(UNAVAILABLE, False, id="transient_rpc_error_leaves_row_alone"),
    ],
)
@time_machine.travel("2026-10-16T12:00:00Z", tick=False)
async def test_rows_we_do_not_own_are_reaped_only_when_their_workflow_is_gone(
    status: WorkflowExecutionStatus | Exception,
    expect_reaped: bool,
    ateam,
    tier_jobs,
) -> None:
    # A node in no tier: nothing ever owns it, so if ownership gated cleanup its row would stay
    # Running forever and the UI would show it perpetually materializing.
    orphan = await database_sync_to_async(DataModelingJob.objects.create)(
        team=ateam,
        status=DataModelingJobStatus.RUNNING,
        workflow_id=_child_workflow_id(NODE_ORPHAN),
        parent_workflow_id=PARENT_HOURLY,
        last_run_at=datetime(2026, 10, 15, 20, tzinfo=UTC),
    )

    cancelled = await _run_activity(
        ateam.pk,
        [NODE_QUARTER_HOURLY],
        workflow_status={_child_workflow_id(NODE_ORPHAN): status},
    )

    await database_sync_to_async(orphan.refresh_from_db)()
    if expect_reaped:
        assert orphan.status == DataModelingJobStatus.FAILED
        assert orphan.error == ABANDONED_ERROR
        assert orphan.last_run_at == datetime(2026, 10, 16, 12, tzinfo=UTC)
    else:
        assert orphan.last_run_at == datetime(2026, 10, 15, 20, tzinfo=UTC)
        assert orphan.status == DataModelingJobStatus.RUNNING
        assert orphan.error is None

    # Reaping only marks the row. There is no live workflow left to cancel, and cancelling on
    # another tier's behalf is precisely what this activity must not do.
    assert cancelled == [_child_workflow_id(NODE_QUARTER_HOURLY)]


async def test_owned_workflows_are_cancelled_even_if_reaping_blows_up(ateam, tier_jobs) -> None:
    """Reaping makes one RPC per foreign row and can outrun the activity timeout. If that happened
    after the owned rows were marked Failed, a retry would no longer see them as Running and their
    workflows would never be cancelled — leaving the new run free to materialize the same node
    concurrently. Preemption must therefore complete before reaping is attempted at all."""
    await database_sync_to_async(DataModelingJob.objects.create)(
        team=ateam,
        status=DataModelingJobStatus.RUNNING,
        workflow_id=_child_workflow_id(NODE_ORPHAN),
        parent_workflow_id=PARENT_HOURLY,
    )

    with unittest.mock.patch(
        "products.data_modeling.backend.temporal.activities.preempt_dag_run._abandoned_jobs",
        unittest.mock.AsyncMock(side_effect=RuntimeError("reaping exploded")),
    ):
        cancelled = await _run_activity(ateam.pk, [NODE_QUARTER_HOURLY])

    owned = tier_jobs[NODE_QUARTER_HOURLY]
    await database_sync_to_async(owned.refresh_from_db)()
    assert owned.status == DataModelingJobStatus.FAILED
    assert owned.error == PREEMPTED_ERROR
    assert cancelled == [_child_workflow_id(NODE_QUARTER_HOURLY)]
