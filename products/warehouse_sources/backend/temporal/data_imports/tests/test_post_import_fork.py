"""The post-import fork in `external-data-job`.

The load-dependent post-import steps run only in `data-import-post-import`: runs
with batches rely on the load consumer to start it after the final batch loads, while
zero-batch runs start it from `external-data-job` after the COMPLETED status write.
If the workflow-side trigger is dropped, zero-batch syncs silently lose every step; if
it fires before the status write, the resolve activity skips them all; if it
over-applies, runs with batches double-trigger or externally managed schemas gain a
fan-out they never had.
"""

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from unittest import mock

from temporalio import activity
from temporalio.common import RetryPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.temporal.utils import ExternalDataWorkflowInputs

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.temporal.data_imports.external_data_job import (
    CreateSourceTemplateInputs,
    ExternalDataJobWorkflow,
    UpdateExternalDataJobStatusInputs,
    _reads_complete_table,
    _started_by_own_schedule,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.typings import PipelineResult
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.acquire_v3_lock import (
    AcquireV3LockActivityInputs,
    AcquireV3LockActivityOutputs,
    CheckPipelineVersionActivityInputs,
    CheckPipelineVersionActivityOutputs,
    ReleaseV3LockActivityInputs,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.calculate_table_size import (
    CalculateTableSizeActivityInputs,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.check_billing_limits import (
    CheckBillingLimitsActivityInputs,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.create_job_model import (
    CreateExternalDataJobModelActivityInputs,
    CreateExternalDataJobModelActivityOutputs,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.import_data_sync import (
    ImportDataActivityInputs,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.repartition_table import (
    RepartitionActivityInputs,
)

_JOB_ID = "01960000-0000-0000-0000-000000000000"
_SCHEMA_ID = uuid.UUID("01960000-0000-0000-0000-000000000001")


def _stub_activities(
    executed: list[str],
    *,
    consumer_manages_job_status: bool,
    skip_post_import_activities: bool = False,
    fast_return_eligible: bool = False,
    source_has_new_data: bool = True,
    scheduled_full_refresh: bool = False,
    repartition_needed: bool = True,
    billing_limit_checked: bool = True,
    hit_billing_limit: bool = False,
    source_templates_needed: bool = True,
) -> list:
    @activity.defn(name="check_pipeline_version_activity")
    async def check_pipeline_version(inputs: CheckPipelineVersionActivityInputs) -> CheckPipelineVersionActivityOutputs:
        executed.append("check_pipeline_version_activity")
        return CheckPipelineVersionActivityOutputs(is_v3=True)

    @activity.defn(name="acquire_v3_pipeline_lock_activity")
    async def acquire_lock(inputs: AcquireV3LockActivityInputs) -> AcquireV3LockActivityOutputs:
        executed.append("acquire_v3_pipeline_lock_activity")
        return AcquireV3LockActivityOutputs(acquired=True, token="token")

    @activity.defn(name="release_v3_pipeline_lock_activity")
    async def release_lock(inputs: ReleaseV3LockActivityInputs) -> None:
        executed.append("release_v3_pipeline_lock_activity")

    @activity.defn(name="create_external_data_job_model_activity")
    async def create_job(inputs: CreateExternalDataJobModelActivityInputs) -> CreateExternalDataJobModelActivityOutputs:
        executed.append("create_external_data_job_model_activity")
        return CreateExternalDataJobModelActivityOutputs(
            job_id=_JOB_ID,
            incremental_or_append=False,
            source_type="Stripe",
            schema_name="Customer",
            last_synced_at=None,
            emit_signals_enabled=True,
            enrichment_needed=True,
            statistics_needed=True,
            person_property_sync_enabled=True,
            fast_return_eligible=fast_return_eligible,
            scheduled_full_refresh=scheduled_full_refresh,
            repartition_needed=repartition_needed,
            billing_limit_checked=billing_limit_checked,
            hit_billing_limit=hit_billing_limit,
            source_templates_needed=source_templates_needed,
        )

    @activity.defn(name="check_billing_limits_activity")
    async def check_billing(inputs: CheckBillingLimitsActivityInputs) -> bool:
        executed.append("check_billing_limits_activity")
        return False

    @activity.defn(name="maybe_repartition_table_activity")
    async def maybe_repartition(inputs: RepartitionActivityInputs) -> None:
        executed.append("maybe_repartition_table_activity")

    @activity.defn(name="import_data_activity_sync")
    async def import_data(inputs: ImportDataActivityInputs) -> PipelineResult:
        executed.append("import_data_activity_sync")
        if inputs.scheduled_full_refresh:
            executed.append("import_data_activity_sync:scheduled_full_refresh")
        if inputs.fast_return_eligible and not source_has_new_data:
            return PipelineResult(
                should_trigger_cdp_producer=False,
                skip_post_import_activities=True,
                fast_returned=True,
            )
        return PipelineResult(
            should_trigger_cdp_producer=False,
            consumer_manages_job_status=consumer_manages_job_status,
            skip_post_import_activities=skip_post_import_activities,
        )

    @activity.defn(name="create_source_templates")
    async def create_templates(inputs: CreateSourceTemplateInputs) -> None:
        executed.append("create_source_templates")

    @activity.defn(name="calculate_table_size_activity")
    async def calculate_table_size(inputs: CalculateTableSizeActivityInputs) -> None:
        executed.append("calculate_table_size_activity")

    @activity.defn(name="update_external_data_job_model")
    async def update_job(inputs: UpdateExternalDataJobStatusInputs) -> None:
        executed.append("update_external_data_job_model")
        executed.append(f"update_external_data_job_model:status={inputs.status}")
        if inputs.release_lock_token is not None:
            executed.append(f"update_external_data_job_model:release_lock_token={inputs.release_lock_token}")

    return [
        check_pipeline_version,
        acquire_lock,
        release_lock,
        create_job,
        check_billing,
        maybe_repartition,
        import_data,
        create_templates,
        calculate_table_size,
        update_job,
    ]


async def _run_workflow(
    *,
    consumer_manages_job_status: bool,
    skip_post_import_activities: bool = False,
    fast_return_eligible: bool = False,
    source_has_new_data: bool = True,
    scheduled_full_refresh: bool = False,
    repartition_needed: bool = True,
    billing_limit_checked: bool = True,
    hit_billing_limit: bool = False,
    source_templates_needed: bool = True,
) -> tuple[list[str], list[str]]:
    """Run the workflow with stubbed activities; return (executed activities + child starts in
    order, started child ids)."""
    executed: list[str] = []

    async def record_child_start(*args, **kwargs) -> None:
        executed.append(f"child:{kwargs['id']}")

    with (
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.workflow.start_child_workflow",
            new_callable=mock.AsyncMock,
            side_effect=record_child_start,
        ) as mock_start_child,
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_data_import_finished_metric"
        ),
    ):
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="test-post-import-fork",
                workflows=[ExternalDataJobWorkflow],
                activities=_stub_activities(
                    executed,
                    consumer_manages_job_status=consumer_manages_job_status,
                    skip_post_import_activities=skip_post_import_activities,
                    fast_return_eligible=fast_return_eligible,
                    source_has_new_data=source_has_new_data,
                    scheduled_full_refresh=scheduled_full_refresh,
                    repartition_needed=repartition_needed,
                    billing_limit_checked=billing_limit_checked,
                    hit_billing_limit=hit_billing_limit,
                    source_templates_needed=source_templates_needed,
                ),
                workflow_runner=UnsandboxedWorkflowRunner(),
                activity_executor=ThreadPoolExecutor(max_workers=10),
            ):
                await env.client.execute_workflow(
                    ExternalDataJobWorkflow.run,
                    ExternalDataWorkflowInputs(
                        team_id=1,
                        external_data_source_id=uuid.uuid4(),
                        external_data_schema_id=uuid.uuid4(),
                        billable=False,
                    ),
                    id=str(uuid.uuid4()),
                    task_queue="test-post-import-fork",
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )

    child_ids = [call.kwargs["id"] for call in mock_start_child.call_args_list]
    return executed, child_ids


LOAD_DEPENDENT_CHILD_PREFIXES = (
    "emit-data-import-signals-",
    "enrich-warehouse-table-semantics-",
    "compute-warehouse-table-statistics-",
    "ducklake-copy-data-imports-",
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "consumer_manages_job_status,skip_post_import_activities,expect_post_import_child",
    [
        # Zero batches: the consumer never sees a final batch, so the workflow keeps ownership.
        pytest.param(False, False, True, id="zero_batches_starts_post_import_workflow"),
        # With batches: the load consumer starts data-import-post-import; starting it here
        # too would race the consumer's load.
        pytest.param(True, False, False, id="with_batches_leaves_trigger_to_consumer"),
        # Externally managed schemas never ran the post-import steps; the finally-block
        # trigger must not give them a fan-out.
        pytest.param(False, True, False, id="externally_managed_schema_gets_no_post_import"),
    ],
)
async def test_post_import_fork(
    consumer_manages_job_status: bool,
    skip_post_import_activities: bool,
    expect_post_import_child: bool,
):
    executed, child_ids = await _run_workflow(
        consumer_manages_job_status=consumer_manages_job_status,
        skip_post_import_activities=skip_post_import_activities,
    )

    # New executions skip the version check and always take the V3 lock first.
    assert "check_pipeline_version_activity" not in executed
    assert executed[0] == "acquire_v3_pipeline_lock_activity"

    # The load-dependent steps never run inline in new executions — data-import-post-import
    # is their only home (the inline path survives solely for pre-patch replay).
    started = {prefix for prefix in LOAD_DEPENDENT_CHILD_PREFIXES if any(c.startswith(prefix) for c in child_ids)}
    assert started == set()
    assert "calculate_table_size_activity" not in executed

    post_import_marker = f"child:data-import-post-import-{_JOB_ID}"
    if expect_post_import_child:
        # Must start after the COMPLETED write: the resolve activity skips every step
        # for a non-completed job, so the reverse order silently loses them all.
        assert executed.index("update_external_data_job_model") < executed.index(post_import_marker)
    else:
        assert post_import_marker not in executed

    if not skip_post_import_activities:
        # The person-property sync child reads extraction-staged chunks, not the loaded
        # table, so it must keep starting from the workflow on every path.
        assert any(c.startswith("sync-warehouse-person-properties-") for c in child_ids)
        # Steps that don't read the loaded table stay inline.
        assert "create_source_templates" in executed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fast_return_eligible,source_has_new_data,expect_fast_return",
    [
        pytest.param(True, False, True, id="eligible_and_source_unchanged_fast_returns"),
        pytest.param(True, True, False, id="eligible_but_source_changed_syncs"),
        pytest.param(False, False, False, id="not_eligible_runs_the_full_path"),
    ],
)
async def test_fast_return_skips_post_import_only_when_the_source_is_unchanged(
    fast_return_eligible: bool, source_has_new_data: bool, expect_fast_return: bool
):
    executed, child_ids = await _run_workflow(
        consumer_manages_job_status=False,
        fast_return_eligible=fast_return_eligible,
        source_has_new_data=source_has_new_data,
    )

    assert "import_data_activity_sync" in executed
    assert "update_external_data_job_model" in executed
    if expect_fast_return:
        assert "create_source_templates" not in executed
        assert child_ids == []
    else:
        assert "create_source_templates" in executed


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled_full_refresh", [True, False])
async def test_the_import_learns_a_run_is_a_scheduled_full_refresh(scheduled_full_refresh: bool):
    executed, _ = await _run_workflow(consumer_manages_job_status=False, scheduled_full_refresh=scheduled_full_refresh)

    assert ("import_data_activity_sync:scheduled_full_refresh" in executed) is scheduled_full_refresh
    assert ("maybe_repartition_table_activity" in executed) is not scheduled_full_refresh


@pytest.mark.asyncio
@pytest.mark.parametrize("repartition_needed", [True, False])
async def test_repartition_activity_is_scheduled_only_when_job_creation_finds_work(repartition_needed: bool):
    # The activity round trip is most of what a healthy sync paid for repartitioning; the
    # job-creation activity already knows whether anything is queued or due for measurement.
    executed, _ = await _run_workflow(consumer_manages_job_status=False, repartition_needed=repartition_needed)

    assert ("maybe_repartition_table_activity" in executed) is repartition_needed
    assert "import_data_activity_sync" in executed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "billing_limit_checked,hit_billing_limit,expect_check_activity,expect_import",
    [
        pytest.param(True, False, False, True, id="answered_under_limit_syncs"),
        pytest.param(True, True, False, False, id="answered_over_limit_stops_the_run"),
        pytest.param(False, False, True, True, id="legacy_payload_runs_the_check_activity"),
    ],
)
async def test_billing_limit_answered_by_job_creation_skips_the_check_activity(
    billing_limit_checked: bool, hit_billing_limit: bool, expect_check_activity: bool, expect_import: bool
) -> None:
    executed, _ = await _run_workflow(
        consumer_manages_job_status=False,
        billing_limit_checked=billing_limit_checked,
        hit_billing_limit=hit_billing_limit,
    )

    assert ("check_billing_limits_activity" in executed) is expect_check_activity
    assert ("import_data_activity_sync" in executed) is expect_import
    expected_status = (
        ExternalDataJob.Status.COMPLETED if expect_import else ExternalDataJob.Status.BILLING_LIMIT_REACHED
    )
    assert f"update_external_data_job_model:status={expected_status}" in executed


@pytest.mark.asyncio
@pytest.mark.parametrize("source_templates_needed", [True, False])
async def test_source_templates_activity_runs_only_when_job_creation_finds_work(source_templates_needed: bool) -> None:
    executed, _ = await _run_workflow(
        consumer_manages_job_status=False, source_templates_needed=source_templates_needed
    )

    assert ("create_source_templates" in executed) is source_templates_needed
    assert "update_external_data_job_model" in executed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "consumer_manages_job_status,expect_finalizer_releases",
    [
        pytest.param(False, True, id="zero_batches_finalizer_releases"),
        pytest.param(True, False, id="with_batches_leaves_lock_to_the_loader"),
    ],
)
async def test_v3_lock_release_rides_the_finalizer(
    consumer_manages_job_status: bool, expect_finalizer_releases: bool
) -> None:
    executed, _ = await _run_workflow(consumer_manages_job_status=consumer_manages_job_status)

    assert "release_v3_pipeline_lock_activity" not in executed
    assert ("update_external_data_job_model:release_lock_token=token" in executed) is expect_finalizer_releases


@pytest.mark.parametrize(
    "search_attributes,expected",
    [
        pytest.param({"TemporalScheduledById": [str(_SCHEMA_ID)]}, True, id="own_schedule"),
        pytest.param({"TemporalScheduledById": [str(uuid.uuid4())]}, False, id="another_schedule"),
        pytest.param({}, False, id="started_directly"),
    ],
)
def test_only_the_schemas_own_schedule_counts_as_scheduled(search_attributes: dict, expected: bool):
    assert _started_by_own_schedule(search_attributes, _SCHEMA_ID) is expected


@pytest.mark.parametrize(
    "incremental_or_append,scheduled_full_refresh,reset_pipeline,is_resumable_source,expected",
    [
        pytest.param(False, False, False, False, True, id="full_refresh"),
        pytest.param(True, False, False, False, False, id="incremental_or_append"),
        pytest.param(True, True, False, False, True, id="scheduled_full_refresh"),
        pytest.param(True, False, True, False, True, id="reset_pipeline"),
        pytest.param(False, False, False, True, False, id="resumable_full_refresh"),
        pytest.param(True, True, True, True, False, id="resumable_source_never_complete"),
    ],
)
def test_only_runs_that_staged_the_whole_table_may_remove_person_properties(
    incremental_or_append: bool,
    scheduled_full_refresh: bool,
    reset_pipeline: bool,
    is_resumable_source: bool,
    expected: bool,
):
    assert (
        _reads_complete_table(
            incremental_or_append=incremental_or_append,
            scheduled_full_refresh=scheduled_full_refresh,
            reset_pipeline=reset_pipeline,
            is_resumable_source=is_resumable_source,
        )
        is expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "steps_mode",
    [
        # New runs dispatch from the step list the resolve activity recorded.
        pytest.param("activity", id="activity_step_list"),
        # In-flight pre-deploy runs have a context without `steps`; the legacy fallback
        # must reproduce the old command sequence or their replay breaks on deploy.
        pytest.param("legacy", id="legacy_fallback"),
    ],
)
@pytest.mark.parametrize(
    "gates_on",
    [
        pytest.param(True, id="all_steps_gated_on"),
        pytest.param(False, id="gated_steps_skipped"),
    ],
)
async def test_post_import_workflow_runs_moved_steps(gates_on: bool, steps_mode: str):
    # If a step is dropped from the registry, V3 syncs silently lose it (there is no
    # other place it runs); if the gates are ignored, disabled products run. Both
    # dispatch paths must issue the same commands for the same gating.
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        DUCKLAKE_COPY_STEP,
        EMIT_SIGNALS_STEP,
        SEMANTIC_ENRICHMENT_STEP,
        TABLE_SIZE_STEP,
        TABLE_STATISTICS_STEP,
        PostImportContext,
        PostImportWorkflow,
        PostImportWorkflowInputs,
    )

    executed: list[str] = []

    gated_steps = [EMIT_SIGNALS_STEP, SEMANTIC_ENRICHMENT_STEP, TABLE_STATISTICS_STEP] if gates_on else []
    steps = None if steps_mode == "legacy" else [*gated_steps, TABLE_SIZE_STEP, DUCKLAKE_COPY_STEP]

    @activity.defn(name="resolve_post_import_context_activity")
    async def resolve_context(inputs: PostImportWorkflowInputs) -> PostImportContext:
        return PostImportContext(
            source_type="Stripe",
            schema_name="Customer",
            last_synced_at="2026-07-01T00:00:00+00:00",
            emit_signals_enabled=gates_on,
            enrichment_needed=gates_on,
            statistics_needed=gates_on,
            steps=steps,
        )

    @activity.defn(name="calculate_table_size_activity")
    async def calculate_table_size(inputs: CalculateTableSizeActivityInputs) -> None:
        executed.append("calculate_table_size_activity")

    with mock.patch(
        "products.warehouse_sources.backend.temporal.data_imports.post_import_job.workflow.start_child_workflow",
        new_callable=mock.AsyncMock,
    ) as mock_start_child:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="test-post-import-workflow",
                workflows=[PostImportWorkflow],
                activities=[resolve_context, calculate_table_size],
                workflow_runner=UnsandboxedWorkflowRunner(),
                activity_executor=ThreadPoolExecutor(max_workers=10),
            ):
                await env.client.execute_workflow(
                    PostImportWorkflow.run,
                    PostImportWorkflowInputs(
                        team_id=1,
                        job_id=_JOB_ID,
                        schema_id=str(uuid.uuid4()),
                        source_id=str(uuid.uuid4()),
                    ),
                    id=str(uuid.uuid4()),
                    task_queue="test-post-import-workflow",
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )

    child_ids = [call.kwargs["id"] for call in mock_start_child.call_args_list]
    gated_prefixes = (
        "emit-data-import-signals-",
        "enrich-warehouse-table-semantics-",
        "compute-warehouse-table-statistics-",
    )
    started = {prefix for prefix in gated_prefixes if any(c.startswith(prefix) for c in child_ids)}
    assert started == (set(gated_prefixes) if gates_on else set())

    # Table size and the DuckLake copy run for every completed V3 import.
    assert executed == ["calculate_table_size_activity"]
    assert any(c.startswith("ducklake-copy-data-imports-") for c in child_ids)


async def test_each_completed_sync_gets_its_own_data_quality_suite():
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        PostImportContext,
        PostImportWorkflowInputs,
        _start_data_quality_checks,
    )

    schema_id, table_id = str(uuid.uuid4()), str(uuid.uuid4())
    ctx = PostImportContext(table_id=table_id)

    with mock.patch(
        "products.warehouse_sources.backend.temporal.data_imports.post_import_job.workflow.start_child_workflow",
        new_callable=mock.AsyncMock,
    ) as mock_start_child:
        for job_id in (_JOB_ID, str(uuid.uuid4())):
            await _start_data_quality_checks(
                PostImportWorkflowInputs(team_id=1, job_id=job_id, schema_id=schema_id, source_id=str(uuid.uuid4())),
                ctx,
            )

    child_ids = [call.kwargs["id"] for call in mock_start_child.call_args_list]
    assert len(set(child_ids)) == 2
    assert all(child_id.startswith(f"data-quality-source-sync-{schema_id}-") for child_id in child_ids)


@pytest.fixture
def _no_close_old_connections():
    # The activity reconnects stale worker connections; under pytest-django that would
    # close the test transaction's connection mid-test.
    with mock.patch("products.warehouse_sources.backend.temporal.data_imports.post_import_job.close_old_connections"):
        yield


def _create_job(team, *, status, schema_snapshot, schema_last_synced_at, rows_synced=5):
    from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
    from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

    source = ExternalDataSource.objects.create(team=team, source_type="Stripe")
    schema = ExternalDataSchema.objects.create(
        team=team, name="Customer", source=source, last_synced_at=schema_last_synced_at
    )
    job = ExternalDataJob.objects.create(
        team=team,
        pipeline=source,
        schema=schema,
        status=status,
        schema_snapshot=schema_snapshot,
        rows_synced=rows_synced,
    )
    return source, schema, job


@pytest.mark.django_db
def test_resolve_context_uses_pre_sync_watermark_from_snapshot(team, _no_close_old_connections):
    # By the time the post-import workflow runs, post-load bookkeeping has already advanced
    # schema.last_synced_at to this sync. Reading the live value instead of the job's
    # creation-time snapshot would filter the entire sync window out of signal emission.
    from datetime import UTC, datetime

    from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        TABLE_SIZE_STEP,
        PostImportWorkflowInputs,
        resolve_post_import_context_activity,
    )

    pre_sync = "2026-07-01T00:00:00+00:00"
    source, schema, job = _create_job(
        team,
        status=ExternalDataJob.Status.COMPLETED,
        schema_snapshot={"last_synced_at": pre_sync},
        schema_last_synced_at=datetime(2026, 7, 30, tzinfo=UTC),
    )

    ctx = resolve_post_import_context_activity(
        PostImportWorkflowInputs(
            team_id=team.pk, job_id=str(job.id), schema_id=str(schema.id), source_id=str(source.id)
        )
    )

    assert ctx.source_type == "Stripe"
    assert ctx.schema_name == "Customer"
    assert ctx.last_synced_at == pre_sync
    # The always-on steps must be recorded for a completed job (feature-gated steps are
    # off in the test environment); a None here would send new runs down the legacy path.
    assert ctx.steps is not None
    assert ctx.steps[-1:] == [TABLE_SIZE_STEP]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "rows_synced,table_size_written,expect_steps",
    [
        pytest.param(5, False, True, id="rows_written"),
        pytest.param(0, False, False, id="zero_rows"),
        pytest.param(None, False, True, id="row_count_unknown"),
        # The load consumer recorded the size from the Delta log, so the activity that opens the
        # table again must not run.
        pytest.param(5, True, False, id="size_written_by_the_loader"),
        pytest.param(None, True, False, id="size_written_by_the_loader_row_count_unknown"),
    ],
)
def test_table_size_runs_only_as_the_fallback(
    team, rows_synced, table_size_written, expect_steps, _no_close_old_connections
):
    from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        TABLE_SIZE_STEP,
        PostImportWorkflowInputs,
        resolve_post_import_context_activity,
    )

    source, schema, job = _create_job(
        team,
        status=ExternalDataJob.Status.COMPLETED,
        schema_snapshot={"last_synced_at": "2026-07-01T00:00:00+00:00"},
        schema_last_synced_at=None,
        rows_synced=rows_synced,
    )

    ctx = resolve_post_import_context_activity(
        PostImportWorkflowInputs(
            team_id=team.pk,
            job_id=str(job.id),
            schema_id=str(schema.id),
            source_id=str(source.id),
            table_size_written=table_size_written,
        )
    )

    assert ctx.steps is not None
    assert (TABLE_SIZE_STEP in ctx.steps) is expect_steps


@pytest.mark.django_db
@pytest.mark.parametrize(
    "flag_result,expect_copy",
    [
        pytest.param(True, True, id="flag_on"),
        pytest.param(False, False, id="flag_off"),
        pytest.param(RuntimeError("flags unavailable"), False, id="flag_lookup_fails"),
    ],
)
def test_ducklake_copy_follows_its_flag_even_at_zero_rows(team, flag_result, expect_copy, _no_close_old_connections):
    from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        DUCKLAKE_COPY_STEP,
        PostImportWorkflowInputs,
        resolve_post_import_context_activity,
    )

    source, schema, job = _create_job(
        team,
        status=ExternalDataJob.Status.COMPLETED,
        schema_snapshot={"last_synced_at": "2026-07-01T00:00:00+00:00"},
        schema_last_synced_at=None,
        rows_synced=0,
    )

    def feature_enabled(key, *args, **kwargs):
        if key != "ducklake-data-imports-copy-workflow":
            return False
        if isinstance(flag_result, Exception):
            raise flag_result
        return flag_result

    with mock.patch("posthoganalytics.feature_enabled", side_effect=feature_enabled):
        ctx = resolve_post_import_context_activity(
            PostImportWorkflowInputs(
                team_id=team.pk, job_id=str(job.id), schema_id=str(schema.id), source_id=str(source.id)
            )
        )

    assert ctx.steps is not None
    assert (DUCKLAKE_COPY_STEP in ctx.steps) is expect_copy


@pytest.mark.django_db
@pytest.mark.parametrize(
    "has_table,rows_synced,expect_statistics,expect_enrichment",
    [
        pytest.param(False, 5, False, False, id="no_table"),
        pytest.param(True, 0, False, True, id="zero_rows_checked_within_the_day"),
        pytest.param(True, 5, True, True, id="rows_written_stats_past_daily_interval"),
    ],
)
def test_statistics_and_enrichment_start_only_when_the_child_has_work(
    team, has_table, rows_synced, expect_statistics, expect_enrichment, _no_close_old_connections
):
    from datetime import timedelta

    from django.utils import timezone

    from products.warehouse_sources.backend.models.column_statistics import WarehouseColumnStatistics
    from products.warehouse_sources.backend.models.credential import DataWarehouseCredential
    from products.warehouse_sources.backend.models.table import DataWarehouseTable
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        SEMANTIC_ENRICHMENT_STEP,
        TABLE_STATISTICS_STEP,
        PostImportWorkflowInputs,
        resolve_post_import_context_activity,
    )

    team.organization.is_ai_data_processing_approved = True
    team.organization.save()
    source, schema, job = _create_job(
        team,
        status=ExternalDataJob.Status.COMPLETED,
        schema_snapshot={"last_synced_at": "2026-07-01T00:00:00+00:00"},
        schema_last_synced_at=None,
        rows_synced=rows_synced,
    )
    if has_table:
        credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=team)
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="Parquet",
            team=team,
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
            columns={"email": {"clickhouse": "Nullable(String)"}},
        )
        schema.table = table
        schema.save()
        WarehouseColumnStatistics.objects.for_team(team.id).create(
            team=team,
            table=table,
            column_name="email",
            computed_at=timezone.now() - timedelta(days=2),
            checked_at=timezone.now() - timedelta(hours=1),
        )

    ctx = resolve_post_import_context_activity(
        PostImportWorkflowInputs(
            team_id=team.pk, job_id=str(job.id), schema_id=str(schema.id), source_id=str(source.id)
        )
    )

    assert ctx.steps is not None
    assert (TABLE_STATISTICS_STEP in ctx.steps) is expect_statistics
    assert (SEMANTIC_ENRICHMENT_STEP in ctx.steps) is expect_enrichment


@pytest.mark.django_db
@pytest.mark.parametrize(
    "hint_status,expect_hints",
    [
        pytest.param(None, False, id="no_hints"),
        pytest.param("pending", True, id="pending_hint"),
        pytest.param("applied", False, id="applied_hint"),
    ],
)
def test_catalog_hints_apply_before_enrichment_without_ai_approval(
    team, hint_status, expect_hints, _no_close_old_connections
):
    from products.warehouse_sources.backend.models.catalog_hint import WarehouseCatalogHint
    from products.warehouse_sources.backend.models.credential import DataWarehouseCredential
    from products.warehouse_sources.backend.models.table import DataWarehouseTable
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        CATALOG_HINTS_STEP,
        PostImportWorkflowInputs,
        resolve_post_import_context_activity,
    )

    team.organization.is_ai_data_processing_approved = False
    team.organization.save()
    source, schema, job = _create_job(
        team,
        status=ExternalDataJob.Status.COMPLETED,
        schema_snapshot={"last_synced_at": "2026-07-01T00:00:00+00:00"},
        schema_last_synced_at=None,
    )
    credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=team)
    schema.table = DataWarehouseTable.objects.create(
        name="stripe_customer",
        format="Parquet",
        team=team,
        credential=credential,
        url_pattern="https://bucket.s3/data/*",
        columns={"email": {"clickhouse": "Nullable(String)"}},
    )
    schema.save()
    if hint_status is not None:
        WarehouseCatalogHint.objects.for_team(team.id).create(
            team=team,
            source=source,
            table_name=schema.name,
            column_name="email",
            description="The customer's billing email.",
            code_path="app/models.py",
            status=hint_status,
        )

    ctx = resolve_post_import_context_activity(
        PostImportWorkflowInputs(
            team_id=team.pk, job_id=str(job.id), schema_id=str(schema.id), source_id=str(source.id)
        )
    )

    assert ctx.steps is not None
    assert (CATALOG_HINTS_STEP in ctx.steps) is expect_hints


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["job_deleted", "job_not_completed"])
def test_resolve_context_skips_all_steps_when_job_is_gone_or_not_completed(team, case, _no_close_old_connections):
    # A cancelled job (Completed write suppressed after the final batch) or a deleted job
    # must not fan out any step — steps=[] rather than None, or the workflow's legacy
    # fallback would still run table size and the DuckLake copy for it.
    from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        PostImportContext,
        PostImportWorkflowInputs,
        resolve_post_import_context_activity,
    )

    source, schema, job = _create_job(
        team,
        status=ExternalDataJob.Status.FAILED if case == "job_not_completed" else ExternalDataJob.Status.COMPLETED,
        schema_snapshot={"last_synced_at": "2026-07-01T00:00:00+00:00"},
        schema_last_synced_at=None,
    )
    job_id = str(uuid.uuid4()) if case == "job_deleted" else str(job.id)

    ctx = resolve_post_import_context_activity(
        PostImportWorkflowInputs(team_id=team.pk, job_id=job_id, schema_id=str(schema.id), source_id=str(source.id))
    )

    assert ctx == PostImportContext(steps=[])


@pytest.mark.django_db
@pytest.mark.parametrize(
    "source_type, superseded, job_status, expect_step",
    [
        pytest.param("FileUpload", True, "Completed", True, id="replaced_upload_waits"),
        pytest.param("FileUpload", False, "Completed", False, id="nothing_replaced"),
        # The old file must outlive a failed sync of the new one.
        pytest.param("FileUpload", True, "Failed", False, id="failed_sync_keeps_the_old_file"),
        pytest.param("Stripe", True, "Completed", False, id="other_sources_never_clean_up"),
    ],
)
def test_source_cleanup_runs_only_when_the_source_has_work(
    team, source_type, superseded, job_status, expect_step, _no_close_old_connections
):
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        SOURCE_CLEANUP_STEP,
        PostImportWorkflowInputs,
        resolve_post_import_context_activity,
    )

    source, schema, job = _create_job(team, status=job_status, schema_snapshot={}, schema_last_synced_at=None)
    source.source_type = source_type
    source.connection_metadata = {
        "file_upload": {
            "superseded": [
                {
                    "upload_id": "11111111-2222-4333-8444-555555555555",
                    "filename": "orders.csv",
                    "superseded_at": "2026-01-01T00:00:00+00:00",
                }
            ]
            if superseded
            else []
        }
    }
    source.save()

    ctx = resolve_post_import_context_activity(
        PostImportWorkflowInputs(
            team_id=team.pk, job_id=str(job.id), schema_id=str(schema.id), source_id=str(source.id)
        )
    )

    assert (SOURCE_CLEANUP_STEP in (ctx.steps or [])) is expect_step


@pytest.mark.django_db
@pytest.mark.parametrize("source_deleted", [False, True])
def test_the_cleanup_activity_deletes_an_upload_replaced_before_the_sync(
    team, source_deleted, _no_close_old_connections
):
    from django.test import override_settings

    from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
    from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
        PostImportWorkflowInputs,
        cleanup_source_after_sync_activity,
    )

    source, schema, job = _create_job(
        team, status=ExternalDataJob.Status.COMPLETED, schema_snapshot={}, schema_last_synced_at=None
    )
    source.source_type = "FileUpload"
    source.deleted = source_deleted
    source.job_inputs = {
        "upload_id": "22222222-2222-4333-8444-555555555555",
        "filename": "orders_v2.csv",
        "file_format": "csv",
        "schema_name": "Customer",
    }
    source.connection_metadata = {
        "file_upload": {
            "superseded": [
                {
                    "upload_id": "11111111-2222-4333-8444-555555555555",
                    "filename": "orders.csv",
                    "superseded_at": "2020-01-01T00:00:00+00:00",
                }
            ]
        }
    }
    source.save()
    s3 = mock.MagicMock()

    with (
        override_settings(DATAWAREHOUSE_BUCKET="ph-warehouse", DATAWAREHOUSE_BUCKET_DOMAIN="warehouse.example.com"),
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.file_upload.storage.get_s3_client",
            return_value=s3,
        ),
    ):
        cleanup_source_after_sync_activity(
            PostImportWorkflowInputs(
                team_id=team.pk, job_id=str(job.id), schema_id=str(schema.id), source_id=str(source.id)
            )
        )

    if source_deleted:
        s3.rm.assert_not_called()
    else:
        s3.rm.assert_called_once_with(
            f"ph-warehouse/file_uploads/team_{team.pk}/11111111-2222-4333-8444-555555555555/orders.csv"
        )
