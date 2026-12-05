import json
import uuid
import asyncio
import datetime as dt
import dataclasses

from django.conf import settings

import temporalio.common
import temporalio.workflow
import temporalio.exceptions
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.utils import CDPProducerWorkflowInputs

from products.customer_analytics.backend.facade.temporal_contracts import StageAccountPropertySyncInput
from products.data_modeling.backend.facade.enums import MaterializationRunTrigger
from products.data_modeling.backend.facade.models import DataModelingJobEngine, DataModelingJobRunMode
from products.data_modeling.backend.temporal.activities import (
    ClearCDPStagingInputs,
    CreateDataModelingJobInputs,
    FailMaterializationInputs,
    ManagedWarehouseShadowEligibilityInputs,
    ManagedWarehouseShadowInputs,
    ManagedWarehouseShadowResult,
    MaterializeViewInputs,
    MaterializeViewResult,
    PrepareQueryableTableInputs,
    PrepareQueryableTableResult,
    PublishQueryableTableInputs,
    QualityBlockMaterializationInputs,
    SkipUnchangedBuildInputs,
    SkipUnchangedBuildResult,
    StageQueryableFilesResult,
    SucceedMaterializationInputs,
    SucceedMaterializationResult,
    check_managed_warehouse_shadow_eligibility_activity,
    clear_cdp_staging_activity,
    create_data_modeling_job_activity,
    fail_materialization_activity,
    materialize_view_activity,
    materialize_view_managed_warehouse_activity,
    prepare_queryable_table_activity,
    publish_queryable_table_activity,
    quality_block_materialization_activity,
    skip_unchanged_build_activity,
    stage_queryable_files_activity,
    succeed_materialization_activity,
)
from products.data_modeling.backend.temporal.activities.enrich_view_semantics import EnrichViewSemanticsInputs
from products.data_modeling.backend.temporal.activities.fail_materialization import FAIL_MATERIALIZATION_MAX_ATTEMPTS
from products.data_modeling.backend.temporal.metrics import (
    CANCELLED_STATUS,
    COMPLETED_STATUS,
    FAILED_STATUS,
    NO_ERROR_LABEL,
    QUALITY_BLOCKED_STATUS,
    UNKNOWN_RUN_MODE,
    error_class,
    error_code,
    get_node_duration_metric,
    get_node_finished_metric,
    get_node_rows_materialized_metric,
    get_node_storage_delta_mib_metric,
    get_node_total_storage_mib_metric,
    record_request_to_finish,
    tag_run_request_on_workflow_span,
    tier_label,
)
from products.data_modeling.backend.temporal.workflows.enrich_view_semantics import EnrichViewSemanticsWorkflow
from products.data_quality.backend.facade.contracts import (
    CHECK_SUITE_WORKFLOW_NAME,
    QUALITY_AUDIT_GATE,
    QUALITY_AUDIT_SKIP,
    QUALITY_AUDIT_WARN,
    QualityAuditMode,
    is_quality_audit_mode,
)
from products.data_quality.backend.facade.enums import SuiteRunTrigger
from products.warehouse_sources.backend.facade.hooks import (
    MATERIALIZED_VIEW_SOURCE_TYPE,
    PersonPropertySyncActivityInputs,
)

# these indicate problems with the query or data, not transient issues
NON_RETRYABLE_ERRORS = [
    "CHQueryErrorMemoryLimitExceeded",
    "ClickHouseUserQueryError",
    "CannotCoerceColumnException",
    "InvalidNodeTypeException",
    "NodeNotFoundException",
    "EmptyHogQLResponseColumnsError",
    "DuplicateOutputColumnError",
    "HogQLModelQueryError",
    "DuplicateUniqueKeyError",
    "WindowCannotShrinkError",
    "UnstorableIntegerError",
    "EndpointMaterializationTurnedOffError",
]


def _is_cancellation(error: BaseException) -> bool:
    """The SDK never re-delivers a cancel, so a handler that swallows one keeps issuing commands."""
    if isinstance(error, temporalio.exceptions.CancelledError | asyncio.CancelledError):
        return True
    return isinstance(
        error, temporalio.exceptions.ActivityError | temporalio.exceptions.ChildWorkflowError
    ) and isinstance(error.cause, temporalio.exceptions.CancelledError)


def _status_of_run_ended_by(error: BaseException) -> str | None:
    if _is_cancellation(error):
        return CANCELLED_STATUS
    if temporalio.workflow.is_failure_exception(error):
        return FAILED_STATUS
    return None


@dataclasses.dataclass(frozen=True, kw_only=True)
class MaterializeViewWorkflowInputs:
    """Inputs for the MaterializeViewWorkflow.

    Attributes:
        team_id: The team ID that owns the node.
        dag_id: The DAG the node belongs to.
        node_id: The UUID of the Node to materialize.
        manually_triggered_by_id: The user who asked for this run, when a person did.
        trigger: What started this run, a MaterializationRunTrigger value.
        requested_at: The ISO 8601 time of the request that started this run, when its start recorded one.
    """

    team_id: int
    dag_id: str
    node_id: str
    managed_warehouse_only: bool = False
    dangerously_execute_raw_sql: bool = False
    manually_triggered_by_id: int | None = None
    skip_trino: bool = False
    trigger: str = MaterializationRunTrigger.UNKNOWN.value
    requested_at: str | None = None
    # Old workflow payloads contain this field, so removing it would prevent replay after deployment.
    duckgres_only: bool = False
    # Set only for a scheduled run. A run that a person or a product asked for always builds.
    skip_if_unchanged: bool = False

    @property
    def properties_to_log(self) -> dict:
        return {
            "team_id": self.team_id,
            "dag_id": self.dag_id,
            "node_id": self.node_id,
        }


@dataclasses.dataclass(frozen=False)
class MaterializeViewWorkflowResult:
    """Result from the MaterializeViewWorkflow.

    Attributes:
        job_id: The ID of the DataModelingJob created for this run.
        node_id: The ID of the node that was materialized.
        rows_materialized: The number of rows written to the delta table.
        duration_seconds: The total duration of the workflow in seconds.
        quality_blocking_failures: Error-severity check failures that blocked the publish. None
            means no gated audit ran.
        quality_audited: Whether a check suite covered this run, so the DAG's post-run sweep must
            not run one again.
        trino_materialized: Whether this run materialized the node in Trino. None means it made
            no Trino attempt, as for every ClickHouse run.
    """

    job_id: str
    node_id: str
    rows_materialized: int
    duration_seconds: float
    quality_blocking_failures: int | None = None
    quality_audited: bool = False
    trino_materialized: bool | None = None


@frozen
class _StagedAuditVerdict:
    suite_run_id: str | None
    blocking_failures: int


SKIP_UNCHANGED_BUILD_PATCH = "data-modeling-skip-unchanged-build"

CLICKHOUSE_ENGINE = DataModelingJobEngine.CLICKHOUSE.value
MANAGED_WAREHOUSE_ENGINE = DataModelingJobEngine.MANAGED_WAREHOUSE.value


def _run_mode(materialize_result: MaterializeViewResult | None) -> str:
    if materialize_result is None:
        return UNKNOWN_RUN_MODE
    if materialize_result.incremental:
        return DataModelingJobRunMode.INCREMENTAL.value
    return DataModelingJobRunMode.FULL_REFRESH.value


def _record_managed_warehouse_node_metrics(result: ManagedWarehouseShadowResult, tier: str) -> None:
    if result.skipped:
        get_node_finished_metric("skipped", MANAGED_WAREHOUSE_ENGINE, tier=tier, run_mode=result.run_mode).add(1)
        return
    if result.error is not None:
        get_node_finished_metric(
            "failed",
            MANAGED_WAREHOUSE_ENGINE,
            tier=tier,
            run_mode=result.run_mode,
            error_class=error_class(result.error),
            error_code=error_code(result.error),
        ).add(1)
        return
    get_node_finished_metric("completed", MANAGED_WAREHOUSE_ENGINE, tier=tier, run_mode=result.run_mode).add(1)
    get_node_duration_metric(MANAGED_WAREHOUSE_ENGINE, run_mode=result.run_mode).record(result.duration_seconds)
    get_node_rows_materialized_metric(MANAGED_WAREHOUSE_ENGINE).record(result.row_count)
    if result.file_size_bytes > 0:
        get_node_total_storage_mib_metric(MANAGED_WAREHOUSE_ENGINE).record(result.file_size_bytes / (1024 * 1024))
        if result.file_size_delta_bytes >= 0:
            get_node_storage_delta_mib_metric(MANAGED_WAREHOUSE_ENGINE).record(
                result.file_size_delta_bytes / (1024 * 1024)
            )


@temporalio.workflow.defn(name="data-modeling-materialize-view")
class MaterializeViewWorkflow(PostHogWorkflow):
    """Temporal workflow to materialize a single view.

    This workflow handles the complete materialization of a single view/materialized view:
    1. Creates a job record to track progress
    2. Executes the HogQL query and writes results to a delta lake table, or, when
       `managed_warehouse_only` is set, materializes it in the managed warehouse instead
    3. Updates the node and job with completion status

    This workflow is designed to be called directly for ad hoc materialization of a single view
    (i.e. a user clicks 'materialize now' or something to that effect), or as a child workflow
    from the DAG orchestrator workflow
    """

    @staticmethod
    def parse_inputs(inputs: list[str]) -> MaterializeViewWorkflowInputs:
        """Parse inputs from the management command CLI."""
        loaded = json.loads(inputs[0])
        return MaterializeViewWorkflowInputs(**loaded)

    @temporalio.workflow.run
    async def run(self, inputs: MaterializeViewWorkflowInputs) -> MaterializeViewWorkflowResult:
        tag_run_request_on_workflow_span(inputs.trigger, inputs.requested_at)
        engine = MANAGED_WAREHOUSE_ENGINE if inputs.managed_warehouse_only else CLICKHOUSE_ENGINE
        started_at = temporalio.workflow.now()
        try:
            unchanged_check = await self._check_for_unchanged_inputs(inputs)
            if unchanged_check.unchanged_job_id is not None:
                result = self._unchanged_run(inputs, unchanged_check.unchanged_job_id, started_at)
            else:
                result = await self._materialize(inputs, unchanged_check.input_snapshot)
        except (Exception, asyncio.CancelledError) as error:
            ended_status = _status_of_run_ended_by(error)
            if ended_status is not None:
                record_request_to_finish(inputs.trigger, inputs.requested_at, engine=engine, status=ended_status)
            raise
        record_request_to_finish(
            inputs.trigger,
            inputs.requested_at,
            engine=engine,
            status=QUALITY_BLOCKED_STATUS if result.quality_blocking_failures else COMPLETED_STATUS,
        )
        return result

    async def _materialize(
        self, inputs: MaterializeViewWorkflowInputs, input_snapshot: str | None = None
    ) -> MaterializeViewWorkflowResult:
        temporalio.workflow.logger.info("Starting MaterializeViewWorkflow", extra=inputs.properties_to_log)
        start_time = temporalio.workflow.now()
        parent_info = temporalio.workflow.info().parent
        parent_workflow_id = parent_info.workflow_id if parent_info else None
        tier = tier_label(parent_workflow_id)
        job_id = None
        managed_warehouse_job_id = None
        managed_warehouse_only = inputs.managed_warehouse_only

        if not managed_warehouse_only:
            managed_warehouse_enabled = False
        else:
            managed_warehouse_enabled = await temporalio.workflow.execute_activity(
                check_managed_warehouse_shadow_eligibility_activity,
                ManagedWarehouseShadowEligibilityInputs(
                    team_id=inputs.team_id,
                    dag_id=inputs.dag_id,
                    node_id=inputs.node_id,
                ),
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=temporalio.common.RetryPolicy(
                    maximum_attempts=3,
                ),
            )

        use_trino = managed_warehouse_enabled
        trino_materialized: bool | None = False if use_trino else None
        managed_warehouse_shadow_handle = None
        if (managed_warehouse_enabled or managed_warehouse_only) and not (use_trino and inputs.skip_trino):
            managed_warehouse_job_id = await temporalio.workflow.execute_activity(
                create_data_modeling_job_activity,
                CreateDataModelingJobInputs(
                    team_id=inputs.team_id,
                    node_id=inputs.node_id,
                    dag_id=inputs.dag_id,
                    engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
                    parent_workflow_id=parent_workflow_id,
                    manually_triggered_by_id=inputs.manually_triggered_by_id,
                ),
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=temporalio.common.RetryPolicy(
                    maximum_attempts=3,
                ),
            )
            # This activity runs in parallel so shadow failures cannot block the ClickHouse materialization.
            managed_warehouse_shadow_handle = temporalio.workflow.start_activity(
                materialize_view_managed_warehouse_activity,
                ManagedWarehouseShadowInputs(
                    team_id=inputs.team_id,
                    node_id=inputs.node_id,
                    dag_id=inputs.dag_id,
                    job_id=managed_warehouse_job_id,
                    dangerously_execute_raw_sql=inputs.dangerously_execute_raw_sql,
                    use_trino=use_trino,
                ),
                start_to_close_timeout=dt.timedelta(minutes=365 if use_trino else 20),
                heartbeat_timeout=dt.timedelta(minutes=2) if use_trino else None,
                cancellation_type=(
                    temporalio.workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED
                    if use_trino
                    else temporalio.workflow.ActivityCancellationType.TRY_CANCEL
                ),
                retry_policy=temporalio.common.RetryPolicy(
                    maximum_attempts=3 if managed_warehouse_only else 1,
                    initial_interval=dt.timedelta(seconds=10),
                    maximum_interval=dt.timedelta(minutes=5),
                ),
            )

        if not managed_warehouse_only:
            job_id = await temporalio.workflow.execute_activity(
                create_data_modeling_job_activity,
                CreateDataModelingJobInputs(
                    team_id=inputs.team_id,
                    node_id=inputs.node_id,
                    dag_id=inputs.dag_id,
                    parent_workflow_id=parent_workflow_id,
                    manually_triggered_by_id=inputs.manually_triggered_by_id,
                ),
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=temporalio.common.RetryPolicy(
                    maximum_attempts=3,
                ),
            )
            materialize_result: MaterializeViewResult | None = None
            try:
                materialize_result = await temporalio.workflow.execute_activity(
                    materialize_view_activity,
                    MaterializeViewInputs(
                        team_id=inputs.team_id,
                        node_id=inputs.node_id,
                        dag_id=inputs.dag_id,
                        job_id=job_id,
                    ),
                    # clickhouse timeout is 10mins so start to close is that plus a bit of margin
                    start_to_close_timeout=dt.timedelta(minutes=20),
                    heartbeat_timeout=dt.timedelta(minutes=2),
                    retry_policy=temporalio.common.RetryPolicy(
                        maximum_attempts=3,
                        initial_interval=dt.timedelta(seconds=10),
                        maximum_interval=dt.timedelta(minutes=5),
                        non_retryable_error_types=NON_RETRYABLE_ERRORS,
                    ),
                    cancellation_type=temporalio.workflow.ActivityCancellationType.TRY_CANCEL,
                )

                # prepare files for querying and create DataWarehouseTable.
                # materialize_view_activity guarantees file_uris is non-empty even for
                # zero-row results — it falls back to _write_empty_parquet_for_zero_rows
                # so prepare_s3_files_for_querying has something to list.
                quality_audit = self._audit_mode(materialize_result, inputs)
                staged_verdict: _StagedAuditVerdict | None = None
                prepare_inputs = PrepareQueryableTableInputs(
                    team_id=inputs.team_id,
                    job_id=job_id,
                    saved_query_id=materialize_result.saved_query_id,
                    table_uri=materialize_result.table_uri,
                    file_uris=materialize_result.file_uris,
                    row_count=materialize_result.row_count,
                    incremental=materialize_result.incremental,
                    file_sizes=materialize_result.file_sizes,
                )
                if quality_audit == QUALITY_AUDIT_GATE:
                    stage_result: StageQueryableFilesResult = await temporalio.workflow.execute_activity(
                        stage_queryable_files_activity,
                        prepare_inputs,
                        start_to_close_timeout=dt.timedelta(minutes=5),
                        retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
                    )
                    staged_verdict = await self._staged_audit_verdict(
                        inputs, job_id, materialize_result, stage_result.staged_folder_path
                    )
                    if staged_verdict is not None and staged_verdict.blocking_failures:
                        await temporalio.workflow.execute_activity(
                            quality_block_materialization_activity,
                            QualityBlockMaterializationInputs(
                                team_id=inputs.team_id,
                                node_id=inputs.node_id,
                                dag_id=inputs.dag_id,
                                job_id=job_id,
                                blocking_failures=staged_verdict.blocking_failures,
                                suite_run_id=staged_verdict.suite_run_id,
                            ),
                            start_to_close_timeout=dt.timedelta(minutes=5),
                            retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
                        )
                        get_node_finished_metric(
                            "quality_blocked", CLICKHOUSE_ENGINE, tier=tier, run_mode=_run_mode(materialize_result)
                        ).add(1)
                        await self._discard_staged_cdp_rows(inputs, job_id, materialize_result)
                        end_time = temporalio.workflow.now()
                        blocked_duration_seconds = (end_time - start_time).total_seconds()
                        return MaterializeViewWorkflowResult(
                            job_id=job_id,
                            node_id=inputs.node_id,
                            rows_materialized=materialize_result.row_count,
                            duration_seconds=blocked_duration_seconds,
                            quality_blocking_failures=staged_verdict.blocking_failures,
                            quality_audited=True,
                            trino_materialized=trino_materialized,
                        )
                    storage_result: PrepareQueryableTableResult = await temporalio.workflow.execute_activity(
                        publish_queryable_table_activity,
                        PublishQueryableTableInputs(
                            **dataclasses.asdict(prepare_inputs),
                            staged_folder_path=stage_result.staged_folder_path,
                            staged_size_mib=stage_result.staged_size_mib,
                        ),
                        start_to_close_timeout=dt.timedelta(minutes=5),
                        retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
                    )
                else:
                    storage_result = await temporalio.workflow.execute_activity(
                        prepare_queryable_table_activity,
                        prepare_inputs,
                        start_to_close_timeout=dt.timedelta(minutes=5),
                        retry_policy=temporalio.common.RetryPolicy(
                            maximum_attempts=3,
                        ),
                    )
                # handle success
                end_time = temporalio.workflow.now()
                duration_seconds = (end_time - start_time).total_seconds()
                succeed_result = await temporalio.workflow.execute_activity(
                    succeed_materialization_activity,
                    SucceedMaterializationInputs(
                        team_id=inputs.team_id,
                        node_id=inputs.node_id,
                        dag_id=inputs.dag_id,
                        job_id=job_id,
                        row_count=materialize_result.row_count,
                        duration_seconds=duration_seconds,
                        input_snapshot=input_snapshot,
                    ),
                    start_to_close_timeout=dt.timedelta(minutes=5),
                    retry_policy=temporalio.common.RetryPolicy(
                        maximum_attempts=3,
                    ),
                )

                # Draft/refresh the view's semantic descriptions once its definition or columns changed
                # (including the first materialization). Fire-and-forget on the metadata queue so LLM work
                # never contends with materialization slots or blocks this workflow. `succeed_result` is
                # None for in-flight runs on the pre-deploy activity version — treat that as "not needed".
                await self._maybe_enrich_view_semantics(inputs, succeed_result)

                await self._maybe_produce_cdp_rows(inputs, job_id, materialize_result)

                quality_audited = staged_verdict is not None
                if quality_audit == QUALITY_AUDIT_WARN:
                    quality_audited = await self._start_suite_on_published_data(inputs, job_id, materialize_result)

                # Upsert this view's columns onto person/group properties for any warehouse property
                # that reads it. Fire-and-forget on the metadata queue, like enrichment above.
                await self._maybe_sync_person_properties(inputs, materialize_result, job_id)

                await self._maybe_stage_account_properties(inputs, materialize_result, job_id)

                temporalio.workflow.logger.info(
                    "MaterializeViewWorkflow completed successfully",
                    extra={
                        "rows_materialized": materialize_result.row_count,
                        "duration_seconds": duration_seconds,
                        **inputs.properties_to_log,
                    },
                )

                # node-level metrics
                run_mode = _run_mode(materialize_result)
                get_node_finished_metric("completed", CLICKHOUSE_ENGINE, tier=tier, run_mode=run_mode).add(1)
                get_node_duration_metric(CLICKHOUSE_ENGINE, run_mode=run_mode).record(duration_seconds)
                get_node_rows_materialized_metric(CLICKHOUSE_ENGINE).record(materialize_result.row_count)
                if storage_result.storage_delta_mib is not None and storage_result.storage_delta_mib >= 0:
                    get_node_storage_delta_mib_metric(CLICKHOUSE_ENGINE).record(storage_result.storage_delta_mib)
                if storage_result.total_storage_mib is not None:
                    get_node_total_storage_mib_metric(CLICKHOUSE_ENGINE).record(storage_result.total_storage_mib)

                return MaterializeViewWorkflowResult(
                    job_id=job_id,
                    node_id=inputs.node_id,
                    rows_materialized=materialize_result.row_count,
                    duration_seconds=duration_seconds,
                    quality_blocking_failures=(
                        staged_verdict.blocking_failures if staged_verdict is not None else None
                    ),
                    quality_audited=quality_audited,
                    trino_materialized=trino_materialized,
                )
            except Exception as e:
                # handle failure
                cancelled = _is_cancellation(e)
                if cancelled:
                    error_message = "Workflow was cancelled"
                elif isinstance(e, temporalio.exceptions.ActivityError):
                    error_message = str(e.cause) if e.cause else str(e)
                else:
                    capture_exception(e)
                    error_message = str(e)
                temporalio.workflow.logger.error(
                    f"MaterializeViewWorkflow failed: {error_message}",
                    extra=inputs.properties_to_log,
                )
                # A failure after the activity returned (publish, succeed) leaves that run's staged
                # rows behind. The activity cleans up after its own failures itself.
                if materialize_result is not None:
                    await self._discard_staged_cdp_rows(inputs, job_id, materialize_result)
                failed_run_mode = None
                try:
                    failed_run_mode = await temporalio.workflow.execute_activity(
                        fail_materialization_activity,
                        FailMaterializationInputs(
                            team_id=inputs.team_id,
                            node_id=inputs.node_id,
                            dag_id=inputs.dag_id,
                            job_id=job_id,
                            error=error_message,
                            cancelled=cancelled,
                        ),
                        start_to_close_timeout=dt.timedelta(minutes=5),
                        retry_policy=temporalio.common.RetryPolicy(
                            maximum_attempts=FAIL_MATERIALIZATION_MAX_ATTEMPTS,
                        ),
                    )
                except Exception as fail_err:
                    temporalio.workflow.logger.error(
                        f"Failed to mark job as failed: {str(fail_err)}",
                        extra=inputs.properties_to_log,
                    )
                get_node_finished_metric(
                    "cancelled" if cancelled else "failed",
                    CLICKHOUSE_ENGINE,
                    tier=tier,
                    # A history recorded before the activity returned the mode decodes it as None.
                    run_mode=failed_run_mode or _run_mode(materialize_result),
                    error_class="none" if cancelled else error_class(error_message),
                ).add(1)
                raise

        # Keep the parent workflow's concurrency slot until managed warehouse finishes the query.
        result = None
        if managed_warehouse_shadow_handle is not None:
            try:
                result = await managed_warehouse_shadow_handle
                _record_managed_warehouse_node_metrics(result, tier)
            except Exception as shadow_err:
                shadow_cancelled = _is_cancellation(shadow_err)
                get_node_finished_metric(
                    "cancelled" if shadow_cancelled else "failed",
                    MANAGED_WAREHOUSE_ENGINE,
                    tier=tier,
                    run_mode=UNKNOWN_RUN_MODE,
                    error_class="none" if shadow_cancelled else error_class(str(shadow_err)),
                    error_code=NO_ERROR_LABEL if shadow_cancelled else error_code(str(shadow_err)),
                ).add(1)
                await self._finalize_orphaned_managed_warehouse_job(managed_warehouse_job_id, inputs, shadow_err)
                temporalio.workflow.logger.warning(
                    f"Managed warehouse shadow activity failed (managed_warehouse_only): {str(shadow_err)}",
                    extra=inputs.properties_to_log,
                )
                capture_exception(shadow_err)
        if use_trino:
            trino_materialized = result is not None and result.error is None
            if not trino_materialized:
                raise temporalio.exceptions.ApplicationError(
                    result.error if result and result.error else "Trino materialization did not complete"
                )
        # The managed warehouse job is the serving job when ClickHouse did not run.
        if job_id is None:
            if managed_warehouse_job_id is None:
                raise temporalio.exceptions.ApplicationError("No data modeling job was created")
            job_id = managed_warehouse_job_id
        return MaterializeViewWorkflowResult(
            job_id=job_id,
            node_id=inputs.node_id,
            rows_materialized=result.row_count if result else 0,
            duration_seconds=result.duration_seconds if result else 0,
            trino_materialized=trino_materialized,
        )

    async def _check_for_unchanged_inputs(self, inputs: MaterializeViewWorkflowInputs) -> SkipUnchangedBuildResult:
        """Ask whether this run can skip its build. An empty result means the run builds as usual."""
        # The input comes before the patch, so that a run that does not check records no marker.
        if (
            inputs.managed_warehouse_only
            or not inputs.skip_if_unchanged
            or not temporalio.workflow.patched(SKIP_UNCHANGED_BUILD_PATCH)
        ):
            return SkipUnchangedBuildResult()
        parent_info = temporalio.workflow.info().parent
        parent_workflow_id = parent_info.workflow_id if parent_info else None
        try:
            return await temporalio.workflow.execute_activity(
                skip_unchanged_build_activity,
                SkipUnchangedBuildInputs(
                    team_id=inputs.team_id,
                    node_id=inputs.node_id,
                    dag_id=inputs.dag_id,
                    parent_workflow_id=parent_workflow_id,
                ),
                # The run holds a slot of its DAG run while it waits, and a check that is slow or
                # fails costs only the build it could have saved. So it gets one short attempt.
                start_to_close_timeout=dt.timedelta(minutes=2),
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=1),
            )
        except temporalio.exceptions.ActivityError as error:
            if _is_cancellation(error):
                raise
            # The check only saves work, so the model builds when the check itself fails.
            temporalio.workflow.logger.warning(
                "Could not check for unchanged inputs, building", extra=inputs.properties_to_log
            )
            return SkipUnchangedBuildResult()

    def _unchanged_run(
        self, inputs: MaterializeViewWorkflowInputs, job_id: str, started_at: dt.datetime
    ) -> MaterializeViewWorkflowResult:
        parent_info = temporalio.workflow.info().parent
        tier = tier_label(parent_info.workflow_id if parent_info else None)
        get_node_finished_metric(
            "completed", CLICKHOUSE_ENGINE, tier=tier, run_mode=DataModelingJobRunMode.UNCHANGED.value
        ).add(1)
        return MaterializeViewWorkflowResult(
            job_id=job_id,
            node_id=inputs.node_id,
            rows_materialized=0,
            duration_seconds=(temporalio.workflow.now() - started_at).total_seconds(),
        )

    async def _staged_audit_verdict(
        self,
        inputs: MaterializeViewWorkflowInputs,
        job_id: str,
        materialize_result: MaterializeViewResult,
        staged_folder_path: str,
    ) -> _StagedAuditVerdict | None:
        """The suite ID and blocking-failure count, or None when the audit reached no verdict.

        None still publishes, because a broken check pipeline is not a verdict on the data, and it
        leaves the node to the DAG's sweep so the checks get another chance. Cancellation is not
        such a case, so it propagates rather than publishing unaudited data.
        """
        try:
            result = await temporalio.workflow.execute_child_workflow(
                CHECK_SUITE_WORKFLOW_NAME,
                {
                    "team_id": inputs.team_id,
                    "trigger": SuiteRunTrigger.MATERIALIZATION.value,
                    "saved_query_ids": [materialize_result.saved_query_id],
                    "data_modeling_job_id": job_id,
                    "staged_queryable_folder": staged_folder_path,
                },
                id=f"data-quality-gate-{job_id}",
                task_queue=settings.DATA_MODELING_TASK_QUEUE,
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=1),
                execution_timeout=dt.timedelta(minutes=30),
            )
        except Exception as e:
            if _is_cancellation(e):
                raise
            capture_exception(e)
            temporalio.workflow.logger.warning(
                "Staged data quality audit did not complete; publishing without a verdict",
                extra={"error": str(e), **inputs.properties_to_log},
            )
            return None
        if isinstance(result, dict):
            suite_run_id = result.get("suite_run_id")
            return _StagedAuditVerdict(
                suite_run_id=suite_run_id if isinstance(suite_run_id, str) else None,
                blocking_failures=int(result.get("checks_failed_blocking") or 0),
            )
        return None

    async def _start_suite_on_published_data(
        self,
        inputs: MaterializeViewWorkflowInputs,
        job_id: str,
        materialize_result: MaterializeViewResult,
    ) -> bool:
        """False sends the node back to the DAG's sweep, which is where a failed start gets covered."""
        try:
            await temporalio.workflow.start_child_workflow(
                CHECK_SUITE_WORKFLOW_NAME,
                {
                    "team_id": inputs.team_id,
                    "trigger": SuiteRunTrigger.MATERIALIZATION.value,
                    "saved_query_ids": [materialize_result.saved_query_id],
                    "data_modeling_job_id": job_id,
                },
                id=f"data-quality-materialization-{job_id}",
                parent_close_policy=temporalio.workflow.ParentClosePolicy.ABANDON,
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=1),
                execution_timeout=dt.timedelta(hours=1),
            )
        except WorkflowAlreadyStartedError:
            temporalio.workflow.logger.info(
                "Data quality checks already running for this job, skipping",
                extra=inputs.properties_to_log,
            )
            return True
        except Exception as e:
            capture_exception(e)
            temporalio.workflow.logger.warning(
                "Could not start the data quality check suite",
                extra={"error": str(e), **inputs.properties_to_log},
            )
            return False
        return True

    def _audit_mode(
        self, materialize_result: MaterializeViewResult, inputs: MaterializeViewWorkflowInputs
    ) -> QualityAuditMode:
        """A mode this version does not know reads as ``skip``, the behavior that predates the gate."""
        mode = materialize_result.quality_audit
        if is_quality_audit_mode(mode):
            return mode
        temporalio.workflow.logger.warning(
            f"Unknown data quality audit mode {mode!r}, publishing without a gate",
            extra=inputs.properties_to_log,
        )
        return QUALITY_AUDIT_SKIP

    async def _maybe_sync_person_properties(
        self,
        inputs: MaterializeViewWorkflowInputs,
        materialize_result: MaterializeViewResult,
        job_id: str,
    ) -> None:
        """Fire the person-property sync child when this run staged rows for a warehouse property.

        Same isolation as enrichment above: ABANDON so it never blocks or fails this workflow, and
        every error swallowed. Keyed per job rather than per view, because each run stages its rows
        under a job-scoped S3 prefix that only its own child consumes — a per-view id would coalesce
        a concurrent run's child and silently drop that run's staged rows.

        Gated on ``person_property_sync_enabled``, a defaulted field on the materialize activity's
        result, so an in-flight run recorded before this existed decodes it as False and never runs
        this command during replay.
        """
        if not materialize_result.person_property_sync_enabled:
            return
        try:
            await temporalio.workflow.start_child_workflow(
                "sync-warehouse-person-properties",
                PersonPropertySyncActivityInputs(
                    team_id=inputs.team_id,
                    schema_id=None,
                    source_id=None,
                    job_id=job_id,
                    source_type=MATERIALIZED_VIEW_SOURCE_TYPE,
                    schema_name=materialize_result.node_name,
                    last_synced_at=None,
                    saved_query_id=uuid.UUID(materialize_result.saved_query_id),
                    complete_table_read=materialize_result.person_property_complete_table_read,
                ),
                id=f"sync-warehouse-person-properties-{job_id}",
                id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                task_queue=settings.DATA_WAREHOUSE_METADATA_TASK_QUEUE,
                parent_close_policy=temporalio.workflow.ParentClosePolicy.ABANDON,
                execution_timeout=dt.timedelta(hours=6),
            )
        except WorkflowAlreadyStartedError:
            temporalio.workflow.logger.info(
                "Person-property sync already running for this job, skipping",
                extra={"job_id": job_id},
            )
        except Exception as e:
            capture_exception(e)
            temporalio.workflow.logger.warning(
                "Failed to start person-property sync",
                extra={"job_id": job_id, "error": str(e)},
            )

    async def _maybe_stage_account_properties(
        self,
        inputs: MaterializeViewWorkflowInputs,
        materialize_result: MaterializeViewResult,
        job_id: str,
    ) -> None:
        if not materialize_result.account_property_sync_enabled or materialize_result.delta_version is None:
            return
        try:
            await temporalio.workflow.start_child_workflow(
                "stage-warehouse-account-properties",
                StageAccountPropertySyncInput(
                    team_id=inputs.team_id,
                    saved_query_id=materialize_result.saved_query_id,
                    job_id=job_id,
                    table_uri=materialize_result.table_uri,
                    delta_version=materialize_result.delta_version,
                ),
                id=f"stage-warehouse-account-properties-{job_id}",
                id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                task_queue=settings.DATA_WAREHOUSE_METADATA_TASK_QUEUE,
                parent_close_policy=temporalio.workflow.ParentClosePolicy.ABANDON,
                execution_timeout=dt.timedelta(hours=24),
            )
        except WorkflowAlreadyStartedError:
            temporalio.workflow.logger.info(
                "Account-property staging already running for this job, skipping",
                extra={"job_id": job_id},
            )
        except Exception as error:
            capture_exception(error)
            temporalio.workflow.logger.warning(
                "Failed to start account-property staging",
                extra={"job_id": job_id, "error": str(error)},
            )

    async def _maybe_produce_cdp_rows(
        self,
        inputs: MaterializeViewWorkflowInputs,
        job_id: str,
        materialize_result: MaterializeViewResult,
    ) -> None:
        """Hand this run's rows to the CDP producer so subscribed destinations and workflows run.

        Started only after the queryable publish, so a destination that queries the view back sees
        the rows it was told about. Best effort and fully isolated: ABANDON so it never blocks this
        workflow, and every error is swallowed — a trigger that misses a run must not fail the
        materialization behind it.
        """
        if not materialize_result.should_trigger_cdp_producer:
            return

        try:
            await temporalio.workflow.start_child_workflow(
                workflow="dwh-cdp-producer-job",
                arg=dataclasses.asdict(
                    CDPProducerWorkflowInputs(
                        team_id=inputs.team_id,
                        job_id=job_id,
                        saved_query_id=materialize_result.saved_query_id,
                    )
                ),
                id=f"dwh-cdp-producer-job-{job_id}",
                task_queue=str(settings.DATA_WAREHOUSE_CDP_PRODUCER_TASK_QUEUE),
                parent_close_policy=temporalio.workflow.ParentClosePolicy.ABANDON,
                retry_policy=temporalio.common.RetryPolicy(
                    maximum_attempts=3,
                    non_retryable_error_types=["NondeterminismError"],
                ),
            )
        except WorkflowAlreadyStartedError:
            # Already running against this job's staged rows, so they are still wanted.
            temporalio.workflow.logger.info(
                "CDP producer job already running, skipping",
                extra={"job_id": job_id},
            )
        except Exception as e:
            capture_exception(e)
            temporalio.workflow.logger.warning(
                "Failed to start the CDP producer job",
                extra={"job_id": job_id, "error": str(e)},
            )
            # Nothing will ever read this job's staged rows now, and its prefix is keyed on the job,
            # so no later run's own clear would reach them.
            await self._discard_staged_cdp_rows(inputs, job_id, materialize_result)

    async def _discard_staged_cdp_rows(
        self,
        inputs: MaterializeViewWorkflowInputs,
        job_id: str,
        materialize_result: MaterializeViewResult,
    ) -> None:
        """Drop rows staged by a run that then never published.

        The staging prefix is keyed on the job, so no later run's own clear will ever reach it.
        """
        if not materialize_result.should_trigger_cdp_producer:
            return

        try:
            await temporalio.workflow.execute_activity(
                clear_cdp_staging_activity,
                ClearCDPStagingInputs(
                    team_id=inputs.team_id,
                    saved_query_id=materialize_result.saved_query_id,
                    job_id=job_id,
                ),
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
            )
        except Exception as e:
            capture_exception(e)
            temporalio.workflow.logger.warning(
                "Failed to clear staged CDP rows",
                extra={"job_id": job_id, "error": str(e)},
            )

    async def _maybe_enrich_view_semantics(
        self,
        inputs: MaterializeViewWorkflowInputs,
        succeed_result: SucceedMaterializationResult | None,
    ) -> None:
        """Fire the semantic-enrichment child when the just-materialized view's descriptions are stale.

        Best-effort and fully isolated: keyed per saved query so a concurrent run gets
        WorkflowAlreadyStartedError (swallowed), ABANDON so it never blocks or fails this workflow, and any
        other error is swallowed so enrichment can never break a materialization. A None result comes from
        an in-flight run on the pre-deploy activity version and is treated as "not needed".
        """
        if succeed_result is None or not succeed_result.enrichment_needed or not succeed_result.saved_query_id:
            return
        saved_query_id = succeed_result.saved_query_id
        try:
            await temporalio.workflow.start_child_workflow(
                EnrichViewSemanticsWorkflow.run,
                EnrichViewSemanticsInputs(team_id=inputs.team_id, saved_query_id=saved_query_id),
                id=f"enrich-view-semantics-{saved_query_id}",
                id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                task_queue=settings.DATA_WAREHOUSE_METADATA_TASK_QUEUE,
                parent_close_policy=temporalio.workflow.ParentClosePolicy.ABANDON,
                execution_timeout=dt.timedelta(minutes=30),
            )
        except WorkflowAlreadyStartedError:
            temporalio.workflow.logger.info(
                "View semantic enrichment already running, skipping",
                extra={"saved_query_id": saved_query_id},
            )
        except Exception as e:
            capture_exception(e)
            temporalio.workflow.logger.warning(
                "Failed to start view semantic enrichment",
                extra={"saved_query_id": saved_query_id, "error": str(e)},
            )

    async def _finalize_orphaned_managed_warehouse_job(
        self,
        managed_warehouse_job_id: str | None,
        inputs: MaterializeViewWorkflowInputs,
        error: BaseException,
    ) -> None:
        """Mark a managed warehouse shadow job FAILED when its activity died before self-finalizing.

        A cancelled activity marks the job CANCELLED instead, since it never got to fail on its own.

        The shadow activity finalizes its own job on the happy path and on caught errors, but a
        timeout, worker loss, or a raise before its try block leaves the job stuck in RUNNING. The
        workflow is the only place guaranteed to observe the activity's death, so it backstops
        finalization here. Idempotent: fail_materialization_activity skips already-terminal jobs.
        """
        if managed_warehouse_job_id is None:
            return
        try:
            await temporalio.workflow.execute_activity(
                fail_materialization_activity,
                FailMaterializationInputs(
                    team_id=inputs.team_id,
                    node_id=inputs.node_id,
                    dag_id=inputs.dag_id,
                    job_id=managed_warehouse_job_id,
                    error=f"Managed warehouse shadow activity did not finalize: {error}",
                    cancelled=_is_cancellation(error),
                    update_node=False,
                ),
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=FAIL_MATERIALIZATION_MAX_ATTEMPTS),
            )
        except Exception as fail_err:
            temporalio.workflow.logger.warning(
                f"Failed to finalize orphaned managed warehouse job: {str(fail_err)}",
                extra=inputs.properties_to_log,
            )
