import asyncio
import datetime as dt
import tempfile
import contextlib
from collections.abc import AsyncIterator, Callable, Collection, Iterable
from dataclasses import replace
from io import BytesIO
from typing import Any, cast
from uuid import uuid4

import pytest
import unittest.mock

from django.conf import settings
from django.test import override_settings

import httpx
import aiohttp
import pyarrow as pa
import deltalake
import pyarrow.parquet as pq
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from temporalio.exceptions import ApplicationError
from trino.exceptions import TrinoUserError

from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.errors import ServerConfigurationQueryError
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.resolver import ResolverFactory
from posthog.hogql.transforms.trino.errors import TrinoLoweringError

from posthog.clickhouse.client.execute import KillSwitchLevel
from posthog.clickhouse.query_tagging import get_query_tags
from posthog.models import Team, User
from posthog.sync import database_sync_to_async
from posthog.temporal.common.clickhouse import (
    ClickHouseClient,
    ClickHouseError,
    ClickHouseQueryTimeoutError,
    ClickHouseTooManySimultaneousQueriesError,
)
from posthog.temporal.common.errors import NonReportableError
from posthog.temporal.common.open_telemetry import CachingReplaySafeTracerProvider
from posthog.temporal.tests.utils.events import generate_test_events_in_clickhouse

from products.customer_analytics.backend.facade.temporal import stage_warehouse_account_property_files_activity
from products.customer_analytics.backend.facade.temporal_contracts import StageAccountPropertySyncInput
from products.data_modeling.backend.facade.api import (
    TRINO_INCREMENTAL_SCOPE,
    clear_node_suspension,
    compute_enrichment_hash,
    definition_fingerprint,
    get_incremental_config,
    get_incremental_state,
    link_table_if_materializing,
    set_incremental_state,
)
from products.data_modeling.backend.facade.modeling import (
    ResolutionCycleError,
    ResolutionTimeoutError,
    bounded_resolver_factory_for_view,
)
from products.data_modeling.backend.facade.models import (
    DataModelingJob,
    DataModelingJobEngine,
    DataModelingJobStatus,
    DataWarehouseSavedQuery,
    Node,
    NodeType,
)
from products.data_modeling.backend.temporal.activities import (
    CreateDataModelingJobInputs,
    FailMaterializationInputs,
    GetDAGStructureInputs,
    MaterializeViewInputs,
    PrepareQueryableTableInputs,
    QualityBlockMaterializationInputs,
    SucceedMaterializationInputs,
    create_data_modeling_job_activity,
    fail_materialization_activity,
    get_dag_structure_activity,
    materialize_view_activity,
    prepare_queryable_table_activity,
    quality_block_materialization_activity,
    succeed_materialization_activity,
)
from products.data_modeling.backend.temporal.activities.materialize_view import (
    LOGGER,
    DuplicateOutputColumnError,
    EmptyHogQLResponseColumnsError,
    HogQLModelQueryError,
    IncrementalWindow,
    InvalidNodeTypeException,
    LiveFiles,
    _adaptive_retry_delay,
    _AttemptProgress,
    _compact_when_fragmented,
    _describe_columns,
    _recent_capacity_errors,
    _RecentCapacityErrors,
    get_aws_storage_options,
    get_s3_client,
    hogql_table,
    live_files,
)
from products.data_modeling.backend.temporal.activities.materialize_view_managed_warehouse import (
    ManagedWarehouseShadowEligibilityInputs,
    ManagedWarehouseShadowInputs,
    check_managed_warehouse_shadow_eligibility_activity,
    materialize_view_managed_warehouse_activity,
)
from products.data_modeling.backend.temporal.activities.notify_materialization_failure import _SavedQueryViewers
from products.data_modeling.backend.temporal.activities.prepare_queryable_table import staged_size_mib
from products.data_modeling.backend.temporal.workflows.materialize_view import NON_RETRYABLE_ERRORS
from products.data_quality.backend.facade.enums import (
    CheckRunStatus,
    CheckSeverity,
    CheckType,
    SubjectType,
    SuiteRunStatus,
    SuiteRunTrigger,
)
from products.data_quality.backend.facade.models import DataQualityCheckRun, DataQualitySuiteRun
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.data_warehouse.backend.facade.api import CreateTableResult
from products.managed_warehouse.backend.facade.contracts import (
    DuckLakeTableResult,
    StoredColumnType,
    TrinoIncrementalWrite,
)
from products.notifications.backend.facade.api import NotificationType, Priority, TargetType
from products.warehouse_sources.backend.facade.hooks import (
    AccountPropertySourceProjection,
    PersonPropertySourceProjection,
    saved_query_binding,
)
from products.warehouse_sources.backend.facade.models import DataWarehouseTable
from products.warehouse_sources.backend.facade.temporal import (
    account_property_job_staged_prefix,
    person_property_job_staged_prefix,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db]


async def _make_job(
    ateam,
    saved_query,
    status,
    *,
    engine=DataModelingJobEngine.CLICKHOUSE,
    error=None,
    parent_workflow_id=None,
    manually_triggered_by=None,
):
    return await database_sync_to_async(DataModelingJob.objects.create)(
        team=ateam,
        saved_query=saved_query,
        status=status,
        engine=engine,
        error=error,
        parent_workflow_id=parent_workflow_id,
        manually_triggered_by=manually_triggered_by,
    )


def _rust_panic() -> BaseException:
    # pyo3 creates PanicException at runtime, so no module exports it. delta-rs panics on a
    # decimal buffer that is not 16-byte aligned, which gives a real one.
    zeros = pa.array([0, 0, 0], pa.int64()).buffers()[1]
    assert zeros is not None
    misaligned = pa.Array.from_buffers(pa.decimal128(38, 0), 1, [None, zeros.slice(8, 16)])
    with tempfile.TemporaryDirectory() as table_path:
        try:
            deltalake.write_deltalake(table_path, pa.RecordBatch.from_arrays([misaligned], names=["d"]))
        except BaseException as panic:
            return panic
    raise AssertionError("delta-rs accepted a misaligned decimal buffer")


class TestMaterializeViewManagedWarehouseActivity:
    @pytest.mark.parametrize("flag_enabled,target_ready", [(False, True), (True, False), (True, True)])
    async def test_shadow_eligibility_does_not_require_translation(
        self, activity_environment, ateam, anode, adag, flag_enabled: bool, target_ready: bool
    ) -> None:
        inputs = ManagedWarehouseShadowEligibilityInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
        )
        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view_managed_warehouse._is_managed_warehouse_shadow_flag_enabled",
                return_value=flag_enabled,
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view_managed_warehouse.is_data_modeling_shadow_ready",
                return_value=target_ready,
            ) as is_ready,
        ):
            assert await activity_environment.run(check_managed_warehouse_shadow_eligibility_activity, inputs) is (
                flag_enabled and target_ready
            )
        if flag_enabled:
            is_ready.assert_called_once_with(organization_id=ateam.organization_id, team_id=ateam.pk)
        else:
            is_ready.assert_not_called()

    @pytest.mark.parametrize(
        "compile_error,error_tracked,alias_dispatch_fails,upstream_unbuilt,failed_status",
        [
            (None, False, False, False, None),
            (ValueError("Trino compilation failed"), True, False, False, DataModelingJobStatus.FAILED),
            (
                TrinoLoweringError("TRINO_TABLE_LOCATOR_MISSING", "table"),
                False,
                False,
                False,
                DataModelingJobStatus.FAILED,
            ),
            (
                TrinoUserError({"errorName": "COLUMN_NOT_FOUND", "errorType": "USER_ERROR"}),
                False,
                False,
                False,
                DataModelingJobStatus.FAILED,
            ),
            (
                TrinoUserError({"errorName": "TABLE_NOT_FOUND", "errorType": "USER_ERROR"}),
                False,
                False,
                True,
                DataModelingJobStatus.SKIPPED,
            ),
            (
                TrinoUserError({"errorName": "TABLE_NOT_FOUND", "errorType": "USER_ERROR"}),
                False,
                False,
                False,
                DataModelingJobStatus.FAILED,
            ),
            (
                TrinoUserError({"errorName": "SYNTAX_ERROR", "errorType": "USER_ERROR"}),
                True,
                False,
                False,
                DataModelingJobStatus.FAILED,
            ),
            (None, True, True, False, None),
        ],
    )
    async def test_trino_shadow_records_execution_or_compilation_result(
        self,
        activity_environment,
        ateam,
        anode,
        ajob,
        adag,
        asaved_query,
        compile_error: Exception | None,
        error_tracked: bool,
        alias_dispatch_fails: bool,
        upstream_unbuilt: bool,
        failed_status: DataModelingJobStatus | None,
    ) -> None:
        inputs = ManagedWarehouseShadowInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            dangerously_execute_raw_sql=True,
            use_trino=True,
        )
        asaved_query.origin = DataWarehouseSavedQuery.Origin.ENDPOINT
        asaved_query.columns = {
            "flag": {"clickhouse": "UInt8", "hogql": "IntegerDatabaseField", "valid": True},
            "verified": {"clickhouse": "Nullable(Bool)", "hogql": "BooleanDatabaseField", "valid": True},
        }
        await database_sync_to_async(asaved_query.save)(update_fields=["origin", "columns"])
        executable_query = {"kind": "HogQLQuery", "query": "SELECT 2"}

        def execute_trino_model(**kwargs: Any) -> DuckLakeTableResult:
            kwargs["on_processed_bytes"](300)
            kwargs["on_processed_bytes"](45)
            kwargs["on_cpu_milliseconds"](20)
            kwargs["on_cpu_milliseconds"](5)
            if compile_error is not None:
                raise compile_error
            return DuckLakeTableResult(schema_name="shadow_models", table_name="test_model", row_count=12)

        with (
            unittest.mock.patch(
                "products.managed_warehouse.backend.facade.client.request_model_alias_reconciliation",
                side_effect=RuntimeError("Temporal unavailable") if alias_dispatch_fails else None,
            ) as reconcile_aliases,
            unittest.mock.patch(
                "products.managed_warehouse.backend.facade.client.execute_trino_model",
                side_effect=execute_trino_model,
            ) as execute,
            unittest.mock.patch(
                "products.managed_warehouse.backend.facade.client.execute_ducklake_create_table"
            ) as legacy_execute,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view_managed_warehouse.prepare_executable_query",
                side_effect=lambda saved_query: setattr(saved_query, "query", executable_query),
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view_managed_warehouse.unbuilt_upstream_saved_query_ids",
                return_value=frozenset({uuid4()}) if upstream_unbuilt else frozenset(),
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view_managed_warehouse.capture_exception"
            ) as capture,
        ):
            result = await activity_environment.run(materialize_view_managed_warehouse_activity, inputs)

        execute.assert_called_once_with(
            organization_id=str(ateam.organization_id),
            team_id=ateam.pk,
            saved_query_id=asaved_query.id,
            source_query=executable_query,
            incremental=None,
            stored_column_types=(
                StoredColumnType(name="flag", clickhouse_type="UInt8"),
                StoredColumnType(name="verified", clickhouse_type="Nullable(Bool)"),
            ),
            on_processed_bytes=unittest.mock.ANY,
            on_cpu_milliseconds=unittest.mock.ANY,
        )
        legacy_execute.assert_not_called()
        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.read_bytes == 345
        assert ajob.cpu_microseconds == 25_000
        assert ajob.usage_updated_at is not None
        assert capture.called is error_tracked
        if compile_error is not None:
            reconcile_aliases.assert_not_awaited()
            assert result.error == str(compile_error)
            assert ajob.status == failed_status
        else:
            reconcile_aliases.assert_awaited_once_with(ateam.pk, str(asaved_query.id))
            assert result.row_count == 12
            assert result.error is None
            assert ajob.status == DataModelingJobStatus.COMPLETED
            assert ajob.rows_materialized == 12

    @pytest.mark.parametrize("merge_fails", [False, True])
    async def test_trino_shadow_keeps_its_own_incremental_watermark(
        self, activity_environment, ateam, anode, ajob, adag, asaved_query, merge_fails: bool
    ) -> None:
        clickhouse_mark = dt.datetime(2026, 10, 5, tzinfo=dt.UTC)
        trino_mark = dt.datetime(2026, 10, 3, tzinfo=dt.UTC)
        written_mark = dt.datetime(2026, 10, 7, tzinfo=dt.UTC)

        def seed() -> None:
            asaved_query.incremental_config = {"enabled": True, "incremental_key": "ts", "unique_key": ["id"]}
            asaved_query.save(update_fields=["incremental_config"])
            fingerprint = definition_fingerprint(asaved_query.query, get_incremental_config(asaved_query))
            set_incremental_state(asaved_query, watermark=clickhouse_mark, fingerprint=fingerprint, mode="incremental")
            set_incremental_state(
                asaved_query,
                watermark=trino_mark,
                fingerprint=fingerprint,
                mode="incremental",
                scope=TRINO_INCREMENTAL_SCOPE,
            )

        await database_sync_to_async(seed)()
        inputs = ManagedWarehouseShadowInputs(
            team_id=ateam.pk, node_id=str(anode.id), dag_id=str(adag.id), job_id=str(ajob.id), use_trino=True
        )
        with (
            unittest.mock.patch(
                "products.managed_warehouse.backend.facade.client.request_model_alias_reconciliation",
            ),
            unittest.mock.patch(
                "products.managed_warehouse.backend.facade.client.execute_trino_model",
                return_value=DuckLakeTableResult(
                    schema_name="s", table_name="t", row_count=4, watermark=written_mark, merged=True
                ),
                side_effect=RuntimeError("MERGE failed") if merge_fails else None,
            ) as execute,
        ):
            await activity_environment.run(materialize_view_managed_warehouse_activity, inputs)

        assert execute.call_args.kwargs["incremental"] == TrinoIncrementalWrite(
            incremental_key="ts", unique_key=("id",), since=trino_mark
        )
        await database_sync_to_async(asaved_query.refresh_from_db)()
        trino_state = get_incremental_state(asaved_query, scope=TRINO_INCREMENTAL_SCOPE)
        assert trino_state.watermark == (None if merge_fails else written_mark.isoformat())
        # ClickHouse progress is never moved by the shadow.
        assert get_incremental_state(asaved_query).watermark == clickhouse_mark.isoformat()

    async def test_records_failure_against_the_job_engine(self, activity_environment, ateam, anode, ajob, adag):
        ajob.engine = DataModelingJobEngine.LEGACY_DUCKGRES
        await database_sync_to_async(ajob.save)(update_fields=["engine"])
        inputs = ManagedWarehouseShadowInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            dangerously_execute_raw_sql=True,
        )

        with (
            unittest.mock.patch(
                "products.managed_warehouse.backend.facade.client.execute_ducklake_create_table",
                side_effect=RuntimeError("materialization failed"),
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view_managed_warehouse.maybe_suspend_node_for_engine",
                new_callable=unittest.mock.AsyncMock,
                return_value=False,
            ) as mock_maybe_suspend,
        ):
            await activity_environment.run(materialize_view_managed_warehouse_activity, inputs)

        mock_maybe_suspend.assert_awaited_once()
        assert mock_maybe_suspend.await_args is not None
        assert mock_maybe_suspend.await_args.kwargs["engine"] == DataModelingJobEngine.LEGACY_DUCKGRES


class TestCreateDataModelingJobActivity:
    @pytest.mark.parametrize("with_runner", [True, False])
    async def test_creates_job_with_running_status(
        self, activity_environment, ateam, auser, anode, asaved_query, adag, aorganization, with_runner
    ):
        # These tests share a database, so the emails have to be unique per run.
        runner = await database_sync_to_async(User.objects.create_and_join)(
            aorganization, f"runner-{uuid4()}@posthog.com", None
        )
        inputs = CreateDataModelingJobInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            manually_triggered_by_id=runner.pk if with_runner else None,
        )
        with unittest.mock.patch("temporalio.activity.info") as mock_info:
            mock_info.return_value.workflow_id = "test-workflow-id"
            mock_info.return_value.workflow_run_id = "test-run-id"

            job_id = await activity_environment.run(create_data_modeling_job_activity, inputs)

        job = await database_sync_to_async(DataModelingJob.objects.get)(id=job_id)
        assert job.status == DataModelingJob.Status.RUNNING
        assert job.team_id == ateam.pk
        assert job.saved_query_id == asaved_query.id
        assert job.workflow_id == "test-workflow-id"
        assert job.workflow_run_id == "test-run-id"
        # The person who wrote the view is not the person who started this run.
        assert job.created_by_id == auser.id
        assert job.manually_triggered_by_id == (runner.pk if with_runner else None)


class TestFailMaterializationActivity:
    @pytest.mark.parametrize("node_deleted", [False, True])
    @pytest.mark.parametrize(
        "cancelled,expected_status",
        [(False, DataModelingJob.Status.FAILED), (True, DataModelingJob.Status.CANCELLED)],
    )
    async def test_marks_job_as_terminal(
        self, activity_environment, ateam, anode, ajob, adag, cancelled, expected_status, node_deleted
    ):
        if node_deleted:
            await database_sync_to_async(Node.objects.filter(id=anode.id).delete)()
        ajob.run_mode = DataModelingJob.RunMode.INCREMENTAL
        await database_sync_to_async(ajob.save)(update_fields=["run_mode"])
        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            error="Test error message",
            cancelled=cancelled,
        )
        run_mode = await activity_environment.run(fail_materialization_activity, inputs)
        assert run_mode == "incremental"
        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.status == expected_status
        assert ajob.rows_materialized == 0
        assert ajob.error == "Test error message"
        # The UI derives run duration and the log-search window from last_run_at, so a
        # terminal transition must stamp it (the model default is the job's start time).
        assert ajob.last_run_at > ajob.created_at

    # When the last attempt cannot mark the job failed, the job stays Running with nothing
    # else watching it, so that attempt has to reach error tracking. Earlier attempts retry.
    @pytest.mark.parametrize("attempt,expect_captured", [(1, False), (3, True)])
    async def test_reports_when_the_last_attempt_cannot_mark_the_job_failed(
        self, activity_environment, ateam, anode, adag, attempt, expect_captured
    ):
        activity_environment.info = replace(activity_environment.info, attempt=attempt)
        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(uuid4()),
            error="Query failed: timeout",
        )
        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.fail_materialization.capture_exception"
        ) as capture:
            with pytest.raises(DataModelingJob.DoesNotExist):
                await activity_environment.run(fail_materialization_activity, inputs)

        assert capture.called is expect_captured
        if expect_captured:
            assert isinstance(capture.call_args.args[0], DataModelingJob.DoesNotExist)

        # The node is marked failed even though the job it ran for is gone.
        await database_sync_to_async(anode.refresh_from_db)()
        system_props = anode.properties.get("system", {})
        assert system_props["last_run_status"] == DataModelingJobStatus.FAILED
        assert system_props["last_run_error"] == "Query failed: timeout"

    @pytest.mark.parametrize(
        "status,error",
        [
            (DataModelingJob.Status.COMPLETED, None),
            # A Trino shadow saved as skipped, then backstopped as orphaned after the worker died,
            # would otherwise become a failure that counts toward suspension.
            (DataModelingJob.Status.SKIPPED, "TABLE_NOT_FOUND: upstream missing"),
        ],
    )
    async def test_does_not_overwrite_already_terminal_job(
        self, activity_environment, ateam, anode, ajob, adag, status, error
    ):
        ajob.status = status
        ajob.error = error
        await database_sync_to_async(ajob.save)()
        await database_sync_to_async(ajob.refresh_from_db)()
        terminal_last_run_at = ajob.last_run_at

        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            error="Late failure",
            update_node=False,
        )
        await activity_environment.run(fail_materialization_activity, inputs)
        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.status == status
        assert ajob.error == error
        assert ajob.last_run_at == terminal_last_run_at

    async def test_updates_node_system_properties(self, activity_environment, ateam, anode, ajob, adag):
        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            error="Query failed: timeout",
        )
        await activity_environment.run(fail_materialization_activity, inputs)
        await database_sync_to_async(anode.refresh_from_db)()
        system_props = anode.properties.get("system", {})
        assert system_props["last_run_status"] == DataModelingJobStatus.FAILED
        assert system_props["last_run_job_id"] == str(ajob.id)
        assert system_props["last_run_error"] == "Query failed: timeout"
        assert "last_run_at" in system_props

    async def test_unknown_table_revert_marks_node_ephemeral(
        self, activity_environment, ateam, anode, ajob, asaved_query, adag
    ):
        asaved_query.is_materialized = True
        await database_sync_to_async(asaved_query.save)(update_fields=["is_materialized"])
        ajob.parent_workflow_id = "execute-dag-workflow"
        await database_sync_to_async(ajob.save)(update_fields=["parent_workflow_id"])
        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            error="Unknown table old_source",
        )

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.notify_materialization_failure.send_matview_failure_immediate_email"
        ):
            await activity_environment.run(fail_materialization_activity, inputs)

        await database_sync_to_async(asaved_query.refresh_from_db)()
        await database_sync_to_async(anode.refresh_from_db)()
        dag = await activity_environment.run(
            get_dag_structure_activity,
            GetDAGStructureInputs(team_id=ateam.pk, dag_id=str(adag.id)),
        )
        assert asaved_query.is_materialized is False
        assert anode.type == NodeType.VIEW
        assert str(anode.id) in dag.ephemeral_nodes

    @pytest.mark.parametrize(
        "previous_error,error",
        [
            ("boom", "Some other error"),
            # Timeouts used to route to a v1 per-query schedule pause instead of the streak
            # counter. That schedule is gone, so a timeout has to reach suspension like any
            # other failure or repeat timeouts get no circuit breaker at all.
            ("Timeout exceeded", "Timeout exceeded in query"),
        ],
    )
    async def test_suspends_node_after_consecutive_failures(
        self, activity_environment, ateam, anode, asaved_query, adag, previous_error, error
    ):
        from products.data_modeling.backend.temporal.activities.utils import is_node_suspended

        for _ in range(4):
            await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error=previous_error)
        current_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.RUNNING)

        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(current_job.id),
            error=error,
        )
        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.notify_materialization_failure.create_notification"
            ) as mock_create,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.notify_materialization_failure.send_matview_failure_immediate_email"
            ) as mock_email,
        ):
            # The first attempt saves the marker, but the in-app notice never lands.
            mock_create.side_effect = RuntimeError("notifications unavailable")
            await activity_environment.run(fail_materialization_activity, inputs)

            await database_sync_to_async(anode.refresh_from_db)()
            assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is True
            suspended_email = unittest.mock.call(ateam.pk, str(asaved_query.id), str(current_job.id), suspended=True)
            assert mock_email.delay.call_args_list == [suspended_email]

            # The retry no longer sees the transition but still owes the notice. It resends with the
            # same job, so the email's campaign key and the in-app idempotency key both dedupe.
            mock_create.side_effect = None
            await activity_environment.run(fail_materialization_activity, inputs)
            assert mock_email.delay.call_args_list == [suspended_email, suspended_email]
            data = mock_create.call_args.args[0]
            assert "suspended" in data.title
            assert "Last error: " + error in data.body
            assert data.target_type == TargetType.TEAM
            assert {call.args[0].idempotency_key for call in mock_create.call_args_list} == {data.idempotency_key}

            # Resuming and failing the full streak again is a new suspension, so it notifies again.
            await database_sync_to_async(clear_node_suspension)(
                anode, engine=DataModelingJobEngine.CLICKHOUSE, by="api"
            )
            await database_sync_to_async(anode.save)()
            for _ in range(4):
                await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error=previous_error)
            next_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.RUNNING)
            await activity_environment.run(fail_materialization_activity, replace(inputs, job_id=str(next_job.id)))

        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is True
        assert mock_email.delay.call_args_list[-1] == unittest.mock.call(
            ateam.pk, str(asaved_query.id), str(next_job.id), suspended=True
        )
        assert mock_email.delay.call_count == 3

    @pytest.mark.parametrize(
        "previous_status,parent_workflow_id,with_runner,expect_email,expect_in_app",
        [
            (None, None, True, True, True),
            (DataModelingJob.Status.COMPLETED, None, True, True, True),
            (DataModelingJob.Status.FAILED, None, True, False, True),
            (DataModelingJob.Status.FAILED, None, False, False, True),
            (DataModelingJob.Status.FAILED, "execute-dag-workflow", True, False, False),
        ],
    )
    async def test_emails_at_streak_start_and_notifies_in_app_on_every_manual_run(
        self,
        activity_environment,
        ateam,
        auser,
        anode,
        asaved_query,
        adag,
        previous_status,
        parent_workflow_id,
        with_runner,
        expect_email,
        expect_in_app,
    ):
        if previous_status is not None:
            error = "boom" if previous_status == DataModelingJob.Status.FAILED else None
            await _make_job(ateam, asaved_query, previous_status, error=error)
        current_job = await _make_job(
            ateam,
            asaved_query,
            DataModelingJob.Status.RUNNING,
            parent_workflow_id=parent_workflow_id,
            manually_triggered_by=auser if with_runner else None,
        )

        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(current_job.id),
            error="Some non-timeout error",
        )
        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.notify_materialization_failure.create_notification"
            ) as mock_create,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.notify_materialization_failure.send_matview_failure_immediate_email"
            ) as mock_email,
        ):
            await activity_environment.run(fail_materialization_activity, inputs)

        assert mock_email.delay.called == expect_email
        if expect_in_app:
            mock_create.assert_called_once()
            data = mock_create.call_args.args[0]
            assert data.notification_type == NotificationType.MATERIALIZATION_FAILURE
            assert data.resource_id == str(asaved_query.id)
            if with_runner:
                assert data.target_type == TargetType.USER
                assert data.target_id == str(auser.pk)
                assert data.priority == Priority.CRITICAL
            else:
                assert data.target_type == TargetType.TEAM
                assert data.target_id == str(ateam.pk)
                assert data.priority == Priority.NORMAL
        else:
            mock_create.assert_not_called()

    @pytest.mark.parametrize("intervening_status", [DataModelingJob.Status.CANCELLED, DataModelingJob.Status.RUNNING])
    async def test_an_inconclusive_run_does_not_restart_the_streak(
        self, activity_environment, ateam, anode, asaved_query, adag, intervening_status
    ):
        await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom")
        await _make_job(ateam, asaved_query, intervening_status)
        current_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.RUNNING)

        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(current_job.id),
            error="Some non-timeout error",
        )
        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.notify_materialization_failure.send_matview_failure_immediate_email"
        ) as mock_email:
            await activity_environment.run(fail_materialization_activity, inputs)

        mock_email.delay.assert_not_called()

    async def test_notifies_when_recovery_raises(self, activity_environment, ateam, anode, asaved_query, adag):
        current_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.RUNNING)

        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(current_job.id),
            error="Some non-timeout error",
        )
        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.fail_materialization.maybe_suspend_node_for_engine",
                side_effect=Exception("suspension blew up"),
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.notify_materialization_failure.create_notification"
            ) as mock_create,
        ):
            await activity_environment.run(fail_materialization_activity, inputs)

        mock_create.assert_called_once()

    async def test_does_not_notify_when_cancelled(self, activity_environment, ateam, anode, asaved_query, adag):
        current_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.RUNNING)

        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(current_job.id),
            error="Workflow was cancelled",
            cancelled=True,
        )
        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.notify_materialization_failure.create_notification"
        ) as mock_create:
            await activity_environment.run(fail_materialization_activity, inputs)

        mock_create.assert_not_called()

    async def test_notification_resolver_drops_members_denied_on_the_view(
        self, activity_environment, ateam, anode, asaved_query, adag, aorganization
    ):
        # These tests share a database, so the emails have to be unique per run.
        allowed = await database_sync_to_async(User.objects.create_and_join)(
            aorganization, f"allowed-{uuid4()}@posthog.com", None
        )
        denied = await database_sync_to_async(User.objects.create_and_join)(
            aorganization, f"denied-{uuid4()}@posthog.com", None
        )

        class FakeAccess:
            def __init__(self, user, team):
                self._user = user

            is_organization_admin = False

            def check_access_level_for_object(self, obj, required_level):
                return self._user.id == allowed.id

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.notify_materialization_failure.UserAccessControl",
            FakeAccess,
        ):
            resolved = await database_sync_to_async(_SavedQueryViewers(asaved_query).resolve)(
                TargetType.TEAM, str(ateam.pk), ateam.pk
            )

        assert allowed.id in resolved
        assert denied.id not in resolved

    async def test_notification_resolver_drops_a_named_user_who_left_the_project(
        self, activity_environment, ateam, asaved_query, aorganization
    ):
        # These tests share a database, so the emails have to be unique per run.
        member = await database_sync_to_async(User.objects.create_and_join)(
            aorganization, f"member-{uuid4()}@posthog.com", None
        )
        outsider = await database_sync_to_async(User.objects.create_user)(
            f"outsider-{uuid4()}@posthog.com", None, "Outsider"
        )

        class FakeAccess:
            def __init__(self, user, team):
                pass

            is_organization_admin = False

            def check_access_level_for_object(self, obj, required_level):
                return True

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.notify_materialization_failure.UserAccessControl",
            FakeAccess,
        ):
            resolve = database_sync_to_async(_SavedQueryViewers(asaved_query).resolve)
            kept = await resolve(TargetType.USER, str(member.pk), ateam.pk)
            dropped = await resolve(TargetType.USER, str(outsider.pk), ateam.pk)

        assert kept == [member.pk]
        assert dropped == []

    async def test_a_child_of_a_dag_run_leaves_the_in_app_notification_to_its_parent(
        self, activity_environment, ateam, anode, asaved_query, adag
    ):
        current_job = await _make_job(
            ateam, asaved_query, DataModelingJob.Status.RUNNING, parent_workflow_id="execute-dag-workflow"
        )
        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(current_job.id),
            error="boom",
        )

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.notify_materialization_failure.create_notification"
            ) as mock_create,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.notify_materialization_failure.send_matview_failure_immediate_email"
            ) as mock_email,
        ):
            await activity_environment.run(fail_materialization_activity, inputs)

        mock_create.assert_not_called()
        mock_email.delay.assert_called_once()

    async def test_notification_carries_the_per_view_resolver(
        self, activity_environment, ateam, anode, asaved_query, adag
    ):
        current_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.RUNNING)
        inputs = FailMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(current_job.id),
            error="boom",
        )

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.notify_materialization_failure.create_notification"
        ) as mock_create:
            await activity_environment.run(fail_materialization_activity, inputs)

        resolver = mock_create.call_args.args[0].resolver
        assert isinstance(resolver, _SavedQueryViewers)


class TestQualityBlockMaterializationActivity:
    async def test_a_blocked_publish_fails_the_node_and_job_but_starts_no_recovery(
        self, activity_environment, ateam, anode, asaved_query, adag
    ):
        job = await _make_job(ateam, asaved_query, DataModelingJob.Status.RUNNING)
        inputs = QualityBlockMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(job.id),
            blocking_failures=2,
            suite_run_id="suite-1",
        )

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.quality_block_materialization.data_quality_facade.materialization_failure_summary",
            side_effect=RuntimeError("summary unavailable"),
        ):
            await activity_environment.run(quality_block_materialization_activity, inputs)

        await database_sync_to_async(anode.refresh_from_db)()
        await database_sync_to_async(job.refresh_from_db)()
        system_props = anode.properties.get("system", {})
        assert system_props["last_run_status"] == DataModelingJobStatus.FAILED
        expected_error = (
            "Not published: 2 data quality checks failed. The previous version keeps serving until the checks pass."
        )
        assert system_props["last_run_error"] == expected_error
        assert job.status == DataModelingJob.Status.FAILED
        assert job.error == expected_error
        assert "suspended" not in system_props

        await database_sync_to_async(job.delete)()

    async def test_persists_the_safe_suite_summary_on_the_node_and_job(
        self, activity_environment, ateam, anode, asaved_query, adag
    ):
        job = await _make_job(ateam, asaved_query, DataModelingJob.Status.RUNNING)
        suite_run = await database_sync_to_async(
            lambda: DataQualitySuiteRun.objects.for_team(ateam.pk).create(
                team=ateam,
                trigger=SuiteRunTrigger.MATERIALIZATION,
                status=SuiteRunStatus.COMPLETED,
                data_modeling_job_id=job.id,
                subject_type=SubjectType.VIEW,
                subject_uuid=asaved_query.id,
            )
        )()
        await database_sync_to_async(
            lambda: DataQualityCheckRun.objects.for_team(ateam.pk).create(
                team=ateam,
                suite_run=suite_run,
                subject_type=SubjectType.VIEW,
                subject_uuid=asaved_query.id,
                subject_name="subject",
                check_type=CheckType.ROW_COUNT,
                check_fingerprint=uuid4().hex,
                check_config={"min": 1_000},
                check_severity=CheckSeverity.ERROR,
                status=CheckRunStatus.FAILED,
                observed_value=999,
            )
        )()
        inputs = QualityBlockMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(job.id),
            blocking_failures=1,
            suite_run_id=str(suite_run.id),
        )

        await activity_environment.run(quality_block_materialization_activity, inputs)

        await database_sync_to_async(anode.refresh_from_db)()
        await database_sync_to_async(job.refresh_from_db)()
        expected_error = "Not published: the row count is below its minimum. The previous version keeps serving until the checks pass."
        assert anode.properties["system"]["last_run_error"] == expected_error
        assert job.error == expected_error
        await database_sync_to_async(job.delete)()

    async def test_fails_the_node_when_the_job_no_longer_exists(self, activity_environment, ateam, anode, adag):
        inputs = QualityBlockMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(uuid4()),
            blocking_failures=1,
        )

        with pytest.raises(DataModelingJob.DoesNotExist):
            await activity_environment.run(quality_block_materialization_activity, inputs)

        await database_sync_to_async(anode.refresh_from_db)()
        system_props = anode.properties.get("system", {})
        assert system_props["last_run_status"] == DataModelingJobStatus.FAILED
        assert system_props["last_run_error"] == (
            "Not published: 1 data quality check failed. The previous version keeps serving until the checks pass."
        )


class TestFailedJobThatSavedProgress:
    @pytest.mark.parametrize("progressed", [True, False])
    async def test_only_a_failed_job_that_saved_no_progress_counts_toward_suspension(
        self, activity_environment, ateam, anode, asaved_query, adag, progressed
    ):
        from products.data_modeling.backend.facade.api import set_incremental_state
        from products.data_modeling.backend.temporal.activities.utils import (
            CONSECUTIVE_FAILURES_TO_SUSPEND,
            is_node_suspended,
        )

        through = dt.datetime(2026, 11, 18, tzinfo=dt.UTC)
        jobs = []
        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.notify_materialization_failure.create_notification"
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.notify_materialization_failure.send_matview_failure_immediate_email"
            ),
        ):
            for _ in range(CONSECUTIVE_FAILURES_TO_SUSPEND):
                job = await _make_job(ateam, asaved_query, DataModelingJob.Status.RUNNING)
                jobs.append(job)
                await database_sync_to_async(set_incremental_state)(
                    asaved_query,
                    watermark=through,
                    fingerprint="definition",
                    mode="full_refresh",
                    progress_job_id=str(job.id) if progressed else None,
                )
                await activity_environment.run(
                    fail_materialization_activity,
                    FailMaterializationInputs(
                        team_id=ateam.pk,
                        node_id=str(anode.id),
                        dag_id=str(adag.id),
                        job_id=str(job.id),
                        error="Timeout exceeded",
                    ),
                )

        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is not progressed
        await database_sync_to_async(jobs[0].refresh_from_db)()
        if progressed:
            assert jobs[0].error == (
                "Built through 2026-11-18 00:00:00 UTC so far. Progress is saved, and the next run "
                "continues from there. Last error: Timeout exceeded"
            )
        else:
            assert jobs[0].error == "Timeout exceeded"

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for job in jobs:
            await database_sync_to_async(job.delete)()


class TestNodeSuspension:
    async def test_suspends_for_engine_after_consecutive_failures(self, ateam, anode, asaved_query, adag):
        from products.data_modeling.backend.temporal.activities.utils import (
            CONSECUTIVE_FAILURES_TO_SUSPEND,
            is_node_suspended,
            maybe_suspend_node_for_engine,
        )

        jobs = [
            await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom")
            for _ in range(CONSECUTIVE_FAILURES_TO_SUSPEND)
        ]
        job = await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom")
        jobs.append(job)

        suspended = await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason="boom",
            job_id=str(job.id),
        )

        assert suspended is True
        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is True
        assert is_node_suspended(anode, DataModelingJobEngine.MANAGED_WAREHOUSE) is False
        await database_sync_to_async(job.refresh_from_db)()
        assert "has been suspended" in job.error

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for j in jobs:
            await database_sync_to_async(j.delete)()

    @pytest.mark.parametrize(
        "aborted_error",
        [
            "Code: 202. DB::Exception: Too many simultaneous queries",
            "ClickHouseError: Code: 32. DB::Exception: Attempt to read after eof: while receiving packet from "
            "ch-offline.example.com:9440: While executing Remote. (ATTEMPT_TO_READ_AFTER_EOF)",
            "Cannot connect to host ch-offline.example.com:8443",
            'ProxyConnectionError: Failed to connect to proxy URL: "http://proxy.example.com:3128/"',
            "PanicException: Memory pointer from external source (e.g, FFI) is not aligned with the specified scalar type.",
            "Abandoned: the materialization workflow is no longer running",
            "QueueEmpty: Application error",
            "Preempted: a new DAG run started before this job completed",
            "Not published: 2 data quality checks failed. The previous version keeps serving until the checks pass.",
            "InvalidMessageFormat: Arrow stream contains bytes that are not an IPC message: 'garbage'",
            "InvalidMessageFormat: Encapsulated IPC message format must begin with continuation bytes, received: 'b'",
            "This model has been suspended after 5 consecutive failed materializations. "
            "Error: InvalidMessageFormat: Arrow stream contains bytes that are not an IPC message: 'garbage'",
            'TrinoQueryError(type=INSUFFICIENT_RESOURCES, name=CLUSTER_OUT_OF_MEMORY, message="Query killed because the cluster is out of memory. Please try again in a few minutes.", query_id=20261011_000000_00000_abcde)',
            'TrinoQueryError(type=INTERNAL_ERROR, name=TOO_MANY_REQUESTS_FAILED, message="Encountered too many errors talking to a worker node. The node may have crashed or be under too much load.", query_id=20261017_000000_00000_abcde)',
            'TrinoQueryError(type=INTERNAL_ERROR, name=PAGE_TRANSPORT_TIMEOUT, message="Page transport timed out. This is probably a transient issue, please retry.", query_id=20261024_000000_00000_abcde)',
            "TrinoUserError(type=USER_ERROR, name=ADMINISTRATIVELY_KILLED, message=\"Query killed by user 'ops'. Message: this query was cancelled because the Trino instance running it was being replaced; please run it again\", query_id=20261119_000000_00000_abcde)",
            "Trino restarted while it was building this model, and all 3 attempts failed. The model's query did not cause this. "
            "The model builds again on its next scheduled run, or you can run it now. Trino query ID: 20261119_000000_00000_abcde",
            "error 403: b'This tenant is not admitted to the pool yet; the request was not dispatched'",
            "error 502: bad gateway",
            "error 503: service unavailable",
            "error 504: gateway timeout",
            "ClientPayloadError: Response payload is not completed: <TransferEncodingError: 400, "
            "message='Not enough data to satisfy transfer length header.'>",
            "Response payload is not completed: <ContentLengthError: 400, message='Not enough data to satisfy "
            "content length header.'>. ConnectionResetError(104, 'Connection reset by peer')",
            "ClickHouseError: Code: 210. DB::Exception: Received from [host]. DB::Exception: I/O error: Broken pipe, "
            "while writing to socket (10.0.0.1:9440 -> 10.0.0.2:51000): While executing ExternalTableSink: "
            "While executing Remote. (NETWORK_ERROR)",
            "Code: 210. DB::Exception: SSL Exception: unexpected eof while reading, while receiving packet from "
            "ch-offline.example.com:9440: While executing Remote. (NETWORK_ERROR)",
            "This model has been suspended after 5 consecutive failed materializations. Error: Code: 210. "
            "DB::Exception: SSL Exception: unexpected eof while reading, while receiving packet from "
            "ch-offline.example.com:9440: While executing Remote. (NETWORK_ERROR)",
            "OperationalError: [Errno -3] Temporary failure in name resolution",
            "OperationalError: [Errno -2] Name or service not known",
            "OperationalError: server login has been failing, cached error: connect failed (server_login_retry)",
            "ValueError: CLICKHOUSE_HOGQL_RDSPROXY env vars missing to create postgresql link from clickhouse",
            "OSError: Generic S3 error\n  Error performing POST https://bucket.example.com/?delete after 10 retries\n"
            "  503 Service Unavailable\n  <Error><Code>SlowDown</Code><Message>Please reduce your request rate."
            "</Message></Error>",
            "Kernel error -> Generic S3 error\n  Error performing GET https://bucket.example.com/models/_delta_log\n"
            "  503 Service Unavailable\n  <Error><Code>SlowDown</Code></Error>",
            "OSError: Kernel error -> Generic S3 error\n  Error performing GET https://bucket.example.com/models/"
            '_delta_log/_last_checkpoint after 10 retries\n  503 Service Unavailable\n  <?xml version="1.0" '
            'encoding="UTF-8"?><Error><Code>SlowDown</Code><Message>Please reduce your request rate.</Message>'
            "</Error>",
            "failed to execute: HTTPSConnectionPool(host='trino.example.com', port=443): Max retries exceeded with "
            "url: /v1/statement (Caused by ProxyError('Unable to connect to proxy', OSError('Tunnel connection "
            "failed: 407 Request rejected by proxy')))",
            "failed to execute: HTTPSConnectionPool(host='trino.example.com', port=443): Max retries exceeded with "
            "url: /v1/statement (Caused by NewConnectionError('Failed to establish a new connection: "
            "[Errno 111] Connection refused'))",
            "failed to execute: HTTPSConnectionPool(host='trino.example.com', port=443): Max retries exceeded with "
            "url: /v1/statement (Caused by ConnectTimeoutError('Connection to trino.example.com timed out.'))",
            "failed to execute: HTTPSConnectionPool(host='trino.example.com', port=443): Max retries exceeded with "
            "url: /v1/statement (Caused by NameResolutionError(\"HTTPSConnection(host='trino.example.com', "
            "port=443): Failed to resolve 'trino.example.com' ([Errno -2] Name or service not known)\"))",
            "Managed warehouse shadow activity did not finalize: Activity cancelled",
        ],
    )
    async def test_externally_aborted_failures_do_not_suspend(self, ateam, anode, asaved_query, adag, aborted_error):
        from products.data_modeling.backend.temporal.activities.utils import (
            CONSECUTIVE_FAILURES_TO_SUSPEND,
            is_node_suspended,
            maybe_suspend_node_for_engine,
        )

        jobs = [
            await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error=aborted_error)
            for _ in range(CONSECUTIVE_FAILURES_TO_SUSPEND)
        ]

        suspended = await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason=aborted_error,
            job_id=str(jobs[-1].id),
        )

        assert suspended is False
        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is False

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for job in jobs:
            await database_sync_to_async(job.delete)()

    @pytest.mark.parametrize(
        "error",
        [
            *(
                f"Code: 47. DB::Exception: Missing columns: '{identifier}' while processing query"
                for identifier in [
                    "Preempted",
                    "QueueEmpty",
                    "ProxyConnectionError",
                    "InvalidMessageFormat: Arrow stream contains bytes that are not an IPC message: ",
                    "InvalidMessageFormat: Encapsulated IPC message format must begin with continuation bytes, received: ",
                    "x while receiving packet from a While executing Remote. (NETWORK_ERROR)",
                    "x While executing ExternalTableSink: While executing Remote. (NETWORK_ERROR)",
                    "ClientPayloadError: Response payload is not completed: ",
                    "OperationalError: [Errno -2] Name or service not known",
                    "ValueError: CLICKHOUSE_HOGQL_RDSPROXY env vars missing",
                    "NETWORK_ERROR",
                    "<Code>SlowDown</Code>",
                    "failed to execute: HTTPSConnectionPool(",
                    "Managed warehouse shadow activity did not finalize: Activity cancelled",
                ]
            ),
            *(
                f"TrinoUserError(type=USER_ERROR, name=COLUMN_NOT_FOUND, message=\"line 1:8: Column '{identifier}' cannot be resolved\", query_id=20261024_000000_00000_abcde)"
                for identifier in [
                    "error 403: b'This tenant is not admitted to the pool yet",
                    "name=CLUSTER_OUT_OF_MEMORY,",
                    "name=TOO_MANY_REQUESTS_FAILED,",
                    "the Trino instance running it was being replaced",
                    "Trino restarted while it was building this model",
                    "name=PAGE_TRANSPORT_TIMEOUT,",
                    "error 503: service unavailable",
                ]
            ),
        ],
    )
    async def test_suspends_when_a_customer_identifier_spells_an_abort_marker(
        self, ateam, anode, asaved_query, adag, error
    ):
        from products.data_modeling.backend.temporal.activities.utils import (
            CONSECUTIVE_FAILURES_TO_SUSPEND,
            is_node_suspended,
            maybe_suspend_node_for_engine,
        )

        jobs = [
            await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error=error)
            for _ in range(CONSECUTIVE_FAILURES_TO_SUSPEND)
        ]

        suspended = await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason=error,
            job_id=str(jobs[-1].id),
        )

        assert suspended is True
        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is True

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for job in jobs:
            await database_sync_to_async(job.delete)()

    @pytest.mark.parametrize(
        "query_error",
        [
            "ClickHouseMemoryLimitExceededError: Code: 241. DB::Exception: Memory limit (for query) exceeded",
            "ClickHouseMemoryLimitExceededError: Code: 241. DB::Exception: (total) memory limit exceeded",
            "ClickHouseMemoryLimitExceededError: Code: 241. DB::Exception: Query memory limit exceeded",
            "ClickHouseError: Code: 32. DB::Exception: Cannot parse Int64 from String, because value is too short. "
            "(ATTEMPT_TO_READ_AFTER_EOF)",
            "TrinoUserError(type=USER_ERROR, name=ADMINISTRATIVELY_KILLED, message=\"Query killed by user 'ops'. Message: runaway query\", query_id=20261119_000000_00000_abcde)",
            "activity StartToClose timeout",
            "Activity task timed out\nCaused by TimeoutError: activity StartToClose timeout\n"
            "Caused by TimeoutError: activity Heartbeat timeout",
            "ClickHouseError: Code: 210. DB::Exception: Timeout: connect timed out: s3.example.com:443. (NETWORK_ERROR)",
            "ClickHouseError: Code: 210. DB::Exception: Received from [host]. DB::Exception: Timeout: connect timed "
            "out: s3.example.com:443: While executing Remote. (NETWORK_ERROR)",
            "ClickHouseError: Code: 210. DB::Exception: Received from [host]. DB::Exception: Connection reset by peer, "
            "while reading from socket (10.0.0.3:443): While executing Remote. (NETWORK_ERROR)",
            "OSError: Kernel error -> The operation lacked the necessary privileges to complete for path "
            "models/_delta_log/_last_checkpoint\n  Error performing GET https://bucket.example.com/models/"
            "_delta_log/_last_checkpoint - Server returned non-2xx status code\n  403 Forbidden\n  <Error>"
            "<Code>AccessDenied</Code><Message>Access Denied</Message></Error>",
            "OSError: Kernel error -> Generic S3 error\n  Error performing GET https://bucket.example.com/models/"
            "_delta_log/_last_checkpoint\n  400 Bad Request\n  <Error><Code>InvalidAccessKeyId</Code></Error>",
            "failed to execute: HTTPSConnectionPool(host='trino.example.com', port=443): Read timed out. "
            "(read timeout=300)",
            "failed to execute: HTTPSConnectionPool(host='trino.example.com', port=443): Max retries exceeded with "
            "url: /v1/statement (Caused by ReadTimeoutError(\"HTTPSConnectionPool(host='trino.example.com', "
            'port=443): Read timed out. (read timeout=300)"))',
        ],
    )
    async def test_suspends_when_the_query_itself_fails(self, ateam, anode, asaved_query, adag, query_error):
        from products.data_modeling.backend.temporal.activities.utils import (
            CONSECUTIVE_FAILURES_TO_SUSPEND,
            is_node_suspended,
            maybe_suspend_node_for_engine,
        )

        jobs = [
            await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error=query_error)
            for _ in range(CONSECUTIVE_FAILURES_TO_SUSPEND)
        ]

        suspended = await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason=query_error,
            job_id=str(jobs[-1].id),
        )

        assert suspended is True
        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is True

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for job in jobs:
            await database_sync_to_async(job.delete)()

    async def test_infrastructure_failure_breaks_a_customer_streak(self, ateam, anode, asaved_query, adag):
        from products.data_modeling.backend.temporal.activities.utils import (
            is_node_suspended,
            maybe_suspend_node_for_engine,
        )

        jobs = [await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom") for _ in range(4)]
        jobs.append(
            await _make_job(
                ateam, asaved_query, DataModelingJob.Status.FAILED, error="Code: 202. Too many simultaneous queries"
            )
        )
        job = await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom")
        jobs.append(job)

        suspended = await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason="boom",
            job_id=str(job.id),
        )

        assert suspended is False
        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is False

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for j in jobs:
            await database_sync_to_async(j.delete)()

    async def test_does_not_suspend_when_latest_run_succeeded(self, ateam, anode, asaved_query, adag):
        from products.data_modeling.backend.temporal.activities.utils import (
            is_node_suspended,
            maybe_suspend_node_for_engine,
        )

        jobs = [await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom") for _ in range(4)]
        jobs.append(await _make_job(ateam, asaved_query, DataModelingJob.Status.COMPLETED))
        last_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.COMPLETED)
        jobs.append(last_job)

        suspended = await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason="boom",
            job_id=str(last_job.id),
        )

        assert suspended is False
        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is False

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for job in jobs:
            await database_sync_to_async(job.delete)()

    async def test_does_not_restamp_when_already_suspended(self, ateam, anode, asaved_query, adag):
        from products.data_modeling.backend.temporal.activities.utils import maybe_suspend_node_for_engine

        jobs = [await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom") for _ in range(5)]
        first_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom")
        jobs.append(first_job)
        assert await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason="boom",
            job_id=str(first_job.id),
        )

        next_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom again")
        jobs.append(next_job)
        suspended_again = await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason="boom again",
            job_id=str(next_job.id),
        )

        assert suspended_again is False
        await database_sync_to_async(next_job.refresh_from_db)()
        assert next_job.error == "boom again"

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for job in jobs:
            await database_sync_to_async(job.delete)()

    async def test_skipped_runs_do_not_break_the_failure_streak(self, ateam, anode, asaved_query, adag):
        from products.data_modeling.backend.temporal.activities.utils import (
            CONSECUTIVE_FAILURES_TO_SUSPEND,
            is_node_suspended,
            maybe_suspend_node_for_engine,
        )

        jobs = [
            await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom")
            for _ in range(CONSECUTIVE_FAILURES_TO_SUSPEND - 1)
        ]
        # an upstream failure parks this node for one run; it never got to succeed
        jobs.append(await _make_job(ateam, asaved_query, DataModelingJob.Status.SKIPPED, error="upstream failed"))
        job = await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom")
        jobs.append(job)

        suspended = await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason="boom",
            job_id=str(job.id),
        )

        assert suspended is True
        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is True

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for j in jobs:
            await database_sync_to_async(j.delete)()

    async def test_does_not_resuspend_on_failures_from_before_a_resume(self, ateam, anode, asaved_query, adag):
        from products.data_modeling.backend.facade.api import unsuspend_nodes
        from products.data_modeling.backend.temporal.activities.utils import (
            is_node_suspended,
            maybe_suspend_node_for_engine,
        )

        jobs = [await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom") for _ in range(5)]
        first_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom")
        jobs.append(first_job)
        assert await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason="boom",
            job_id=str(first_job.id),
        )

        await database_sync_to_async(anode.refresh_from_db)()
        await database_sync_to_async(unsuspend_nodes)([anode], by="query_edit")

        next_job = await _make_job(ateam, asaved_query, DataModelingJob.Status.FAILED, error="boom again")
        jobs.append(next_job)
        suspended_again = await maybe_suspend_node_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            saved_query_id=asaved_query.id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            reason="boom again",
            job_id=str(next_job.id),
        )

        assert suspended_again is False
        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is False

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for job in jobs:
            await database_sync_to_async(job.delete)()

    async def test_engine_suspension_is_independent(self, ateam, anode, asaved_query, adag):
        from products.data_modeling.backend.temporal.activities.utils import (
            is_node_suspended,
            maybe_suspend_node_for_engine,
        )

        jobs = [
            await _make_job(
                ateam,
                asaved_query,
                DataModelingJob.Status.FAILED,
                engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
                error="boom",
            )
            for _ in range(5)
        ]
        job = await _make_job(
            ateam,
            asaved_query,
            DataModelingJob.Status.FAILED,
            engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
            error="boom",
        )
        jobs.append(job)

        kwargs = {
            "node_id": str(anode.id),
            "team_id": ateam.pk,
            "dag_id": str(adag.id),
            "saved_query_id": asaved_query.id,
            "reason": "boom",
            "job_id": str(job.id),
        }
        assert await maybe_suspend_node_for_engine(engine=DataModelingJobEngine.CLICKHOUSE, **kwargs) is False
        assert await maybe_suspend_node_for_engine(engine=DataModelingJobEngine.MANAGED_WAREHOUSE, **kwargs) is True

        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.MANAGED_WAREHOUSE) is True
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is False
        # shadow-engine suspension must not stamp customer digest language onto the job
        await database_sync_to_async(job.refresh_from_db)()
        assert job.error == "boom"

        # DataModelingJob.team is SET_NULL, so it survives the ateam fixture's team teardown.
        for j in jobs:
            await database_sync_to_async(j.delete)()

    async def test_clear_suspension_only_affects_one_engine(self, ateam, anode, adag):
        from products.data_modeling.backend.temporal.activities.utils import (
            clear_node_suspension_for_engine,
            is_node_suspended,
            mark_node_suspended,
        )

        mark_node_suspended(anode, engine=DataModelingJobEngine.CLICKHOUSE, reason="x", job_id="j1")
        mark_node_suspended(anode, engine=DataModelingJobEngine.MANAGED_WAREHOUSE, reason="y", job_id="j2")
        await database_sync_to_async(anode.save)()

        cleared = await clear_node_suspension_for_engine(
            node_id=str(anode.id),
            team_id=ateam.pk,
            dag_id=str(adag.id),
            engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
        )

        assert cleared is True
        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.MANAGED_WAREHOUSE) is False
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is True


ENRICHABLE_VIEW_COLUMNS = {"amount": {"clickhouse": "Int64", "hogql": "IntegerDatabaseField"}}


class TestSucceedMaterializationActivity:
    async def test_marks_job_as_completed(self, activity_environment, ateam, anode, ajob, adag):
        inputs = SucceedMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            row_count=1000,
            duration_seconds=45.5,
        )
        await activity_environment.run(succeed_materialization_activity, inputs)
        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.status == DataModelingJob.Status.COMPLETED
        assert ajob.error is None
        assert ajob.last_run_at is not None

    async def test_updates_node_system_properties(self, activity_environment, ateam, anode, ajob, adag):
        inputs = SucceedMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            row_count=500,
            duration_seconds=30.0,
        )
        await activity_environment.run(succeed_materialization_activity, inputs)
        await database_sync_to_async(anode.refresh_from_db)()
        system_props = anode.properties.get("system", {})
        assert system_props["last_run_status"] == DataModelingJobStatus.COMPLETED
        assert system_props["last_run_job_id"] == str(ajob.id)
        assert system_props["last_run_rows"] == 500
        assert system_props["last_run_duration_seconds"] == 30.0
        assert system_props.get("last_run_error") is None
        assert "last_run_at" in system_props

    async def test_clears_previous_error(self, activity_environment, ateam, anode, ajob, adag):
        anode.properties = {"system": {"last_run_error": "Previous error"}}
        await database_sync_to_async(anode.save)()
        inputs = SucceedMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            row_count=100,
            duration_seconds=10.0,
        )
        await activity_environment.run(succeed_materialization_activity, inputs)
        await database_sync_to_async(anode.refresh_from_db)()
        system_props = anode.properties.get("system", {})
        assert system_props.get("last_run_error") is None

    async def test_clears_clickhouse_suspension_on_success(self, activity_environment, ateam, anode, ajob, adag):
        from products.data_modeling.backend.temporal.activities.utils import is_node_suspended, mark_node_suspended

        mark_node_suspended(anode, engine=DataModelingJobEngine.CLICKHOUSE, reason="x", job_id="old")
        mark_node_suspended(anode, engine=DataModelingJobEngine.MANAGED_WAREHOUSE, reason="y", job_id="old")
        await database_sync_to_async(anode.save)()

        inputs = SucceedMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            row_count=10,
            duration_seconds=1.0,
        )
        await activity_environment.run(succeed_materialization_activity, inputs)

        await database_sync_to_async(anode.refresh_from_db)()
        assert is_node_suspended(anode, DataModelingJobEngine.CLICKHOUSE) is False
        assert is_node_suspended(anode, DataModelingJobEngine.MANAGED_WAREHOUSE) is True

    @pytest.mark.parametrize("edited_after_the_run_started", [False, True])
    async def test_success_clears_modified_only_when_the_run_started_after_the_edit(
        self, activity_environment, ateam, anode, ajob, adag, asaved_query, edited_after_the_run_started
    ):
        # The API stamps Modified on a query edit; a run that started after the edit consumes it,
        # while an edit landing mid-run must survive until the next run.
        edited_at = ajob.created_at + dt.timedelta(minutes=1 if edited_after_the_run_started else -1)
        await database_sync_to_async(DataWarehouseSavedQuery.objects.filter(id=asaved_query.id).update)(
            status=DataWarehouseSavedQuery.Status.MODIFIED, updated_at=edited_at
        )
        inputs = SucceedMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            row_count=1,
            duration_seconds=1.0,
        )
        await activity_environment.run(succeed_materialization_activity, inputs)

        await database_sync_to_async(asaved_query.refresh_from_db)()
        expected = DataWarehouseSavedQuery.Status.MODIFIED if edited_after_the_run_started else None
        assert asaved_query.status == expected

    @pytest.mark.parametrize("columns", [ENRICHABLE_VIEW_COLUMNS, {}])
    async def test_flags_enrichment_for_a_never_enriched_view_only_when_it_has_columns(
        self, activity_environment, ateam, anode, ajob, adag, asaved_query, columns
    ):
        # A view with no stored enrichment hash (never enriched) must signal the workflow to enrich.
        await database_sync_to_async(DataWarehouseSavedQuery.objects.filter(id=asaved_query.id).update)(columns=columns)
        inputs = SucceedMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            row_count=1,
            duration_seconds=1.0,
        )
        result = await activity_environment.run(succeed_materialization_activity, inputs)
        assert result.enrichment_needed is bool(columns)
        assert result.saved_query_id == str(anode.saved_query_id)

    async def test_no_enrichment_when_hash_matches(self, activity_environment, ateam, anode, ajob, adag, asaved_query):
        # A steady-state re-materialization (stored hash still current) must not spawn an enrichment child.
        asaved_query.columns = ENRICHABLE_VIEW_COLUMNS
        await database_sync_to_async(DataWarehouseSavedQuery.objects.filter(id=asaved_query.id).update)(
            columns=ENRICHABLE_VIEW_COLUMNS, semantic_enrichment_hash=compute_enrichment_hash(asaved_query)
        )
        inputs = SucceedMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            row_count=1,
            duration_seconds=1.0,
        )
        result = await activity_environment.run(succeed_materialization_activity, inputs)
        assert result.enrichment_needed is False

    async def test_flags_enrichment_needed_once_the_table_is_linked(
        self, activity_environment, ateam, anode, ajob, adag, asaved_query
    ):
        # The definition-only pass stored an unsampled hash. The first run links the table before this
        # activity runs, while its own job is still Running, and that alone must flip the hash.
        asaved_query.columns = ENRICHABLE_VIEW_COLUMNS
        await database_sync_to_async(DataWarehouseSavedQuery.objects.filter(id=asaved_query.id).update)(
            columns=ENRICHABLE_VIEW_COLUMNS, semantic_enrichment_hash=compute_enrichment_hash(asaved_query)
        )
        table = await database_sync_to_async(DataWarehouseTable.objects.create)(
            team=ateam, name="test_model", format="Delta"
        )
        await database_sync_to_async(DataWarehouseSavedQuery.objects.filter(id=asaved_query.id).update)(table=table)
        inputs = SucceedMaterializationInputs(
            team_id=ateam.pk,
            node_id=str(anode.id),
            dag_id=str(adag.id),
            job_id=str(ajob.id),
            row_count=1,
            duration_seconds=1.0,
        )
        result = await activity_environment.run(succeed_materialization_activity, inputs)
        assert result.enrichment_needed is True


def test_a_failed_size_lookup_leaves_the_files_without_sizes():
    delta_table = unittest.mock.MagicMock()
    delta_table.file_uris.return_value = ["s3://bucket/model/part-0.parquet"]
    delta_table._table.get_add_file_sizes.side_effect = OSError("log read failed")

    files = live_files(delta_table)

    assert (files.uris, files.sizes_by_relative_path) == (["s3://bucket/model/part-0.parquet"], {})


@pytest.mark.parametrize("files_written,expected_files", [(2, 2), (3, 1)])
async def test_a_table_is_compacted_only_above_the_file_threshold(tmp_path, files_written, expected_files):
    table_uri = str(tmp_path / "model")
    for value in range(files_written):
        deltalake.write_deltalake(table_uri, pa.table({"id": [value]}), mode="append")
    delta_table = deltalake.DeltaTable(table_uri)

    with unittest.mock.patch(
        "products.data_modeling.backend.temporal.activities.materialize_view.COMPACT_FILE_THRESHOLD", 2
    ):
        await _compact_when_fragmented(delta_table, LOGGER, _AttemptProgress(job_id="job", attempt=1))

    assert len(delta_table.file_uris()) == expected_files


@pytest.mark.parametrize(
    "file_uris,expected_mib",
    [
        (["s3://bucket/model/part-0.parquet", "s3://bucket/model/part-1.parquet"], 3.0),
        (["s3://bucket/model/part-0.parquet", "s3://bucket/model/empty.parquet"], None),
    ],
)
def test_staged_size_needs_a_logged_size_for_every_staged_file(file_uris, expected_mib):
    sizes = {"part-0.parquet": 1024 * 1024, "part-1.parquet": 2 * 1024 * 1024}
    files = LiveFiles(uris=file_uris, sizes_by_relative_path=sizes)
    assert staged_size_mib("s3://bucket/model", files) == expected_mib


class TestPrepareQueryableTableActivity:
    @pytest.mark.parametrize("incremental,expected_row_count", [(False, 100), (True, None)])
    async def test_creates_warehouse_table_from_saved_query(
        self, activity_environment, ateam, asaved_query, ajob, incremental, expected_row_count
    ):
        inputs = PrepareQueryableTableInputs(
            team_id=ateam.pk,
            job_id=str(ajob.id),
            saved_query_id=str(asaved_query.id),
            table_uri="s3://test-bucket/test_table",
            file_uris=["s3://test-bucket/test_table/part-0.parquet"],
            row_count=100,
            incremental=incremental,
            file_sizes={"part-0.parquet": 2 * 1024 * 1024},
        )
        warehouse_table = await database_sync_to_async(DataWarehouseTable.objects.create)(
            team=ateam,
            name="test_warehouse_table",
            format="Delta",
        )
        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.prepare_s3_files_for_querying"
            ) as mock_prepare,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.create_table_from_saved_query"
            ) as mock_create_table,
        ):
            mock_prepare.return_value = "test-bucket/queryable_folder"
            mock_create_table.return_value = CreateTableResult(
                table=warehouse_table, published=True, storage_delta_mib=None, total_storage_mib=None
            )
            await activity_environment.run(prepare_queryable_table_activity, inputs)
            mock_prepare.assert_called_once()
            mock_create_table.assert_called_once_with(
                str(ajob.id),
                str(asaved_query.id),
                ateam.pk,
                "test-bucket/queryable_folder",
                row_count=expected_row_count,
                size_in_s3_mib=2.0,
            )
        await database_sync_to_async(warehouse_table.delete)()

    async def test_passes_refresh_file_uris_that_re_reads_the_delta_table(
        self, activity_environment, ateam, asaved_query, ajob
    ):
        # Regression: this call site used to omit refresh_file_uris, so a source file a concurrent
        # compact/vacuum pass deleted mid-copy raised FileNotFoundError straight through instead of
        # retrying with a fresh listing (see prepare_s3_files_for_querying's vanished-file handling).
        inputs = PrepareQueryableTableInputs(
            team_id=ateam.pk,
            job_id=str(ajob.id),
            saved_query_id=str(asaved_query.id),
            table_uri="s3://test-bucket/test_table",
            file_uris=["s3://test-bucket/test_table/part-0.parquet"],
            row_count=100,
            file_sizes={"part-0.parquet": 2 * 1024 * 1024},
        )
        warehouse_table = await database_sync_to_async(DataWarehouseTable.objects.create)(
            team=ateam,
            name="test_warehouse_table",
            format="Delta",
        )
        refreshed_file_uris = ["s3://test-bucket/test_table/compacted.parquet"]
        mock_delta_table = unittest.mock.MagicMock()
        mock_delta_table.file_uris.return_value = refreshed_file_uris
        mock_delta_table._table.get_add_file_sizes.return_value = {"compacted.parquet": 1024 * 1024}
        file_lists_read_during_copy: list[list[str]] = []

        async def copy_that_loses_a_source_file(**kwargs: Any) -> str:
            file_lists_read_during_copy.append(await kwargs["refresh_file_uris"]())
            return "test-bucket/queryable_folder"

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.prepare_s3_files_for_querying"
            ) as mock_prepare,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.create_table_from_saved_query"
            ) as mock_create_table,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.get_aws_storage_options",
                return_value={},
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.deltalake.DeltaTable",
                return_value=mock_delta_table,
            ) as mock_delta_table_cls,
        ):
            mock_prepare.side_effect = copy_that_loses_a_source_file
            mock_create_table.return_value = CreateTableResult(
                table=warehouse_table, published=True, storage_delta_mib=None, total_storage_mib=None
            )
            await activity_environment.run(prepare_queryable_table_activity, inputs)

            assert file_lists_read_during_copy == [refreshed_file_uris]
            mock_delta_table_cls.assert_called_once_with(inputs.table_uri, storage_options={})
            assert mock_create_table.call_args.kwargs["size_in_s3_mib"] is None
        await database_sync_to_async(warehouse_table.delete)()

    async def test_updates_saved_query_with_table_reference(self, activity_environment, ateam, asaved_query, ajob):
        asaved_query.is_materialized = True
        await database_sync_to_async(asaved_query.save)()
        inputs = PrepareQueryableTableInputs(
            team_id=ateam.pk,
            job_id=str(ajob.id),
            saved_query_id=str(asaved_query.id),
            table_uri="s3://test-bucket/test_table",
            file_uris=["s3://test-bucket/test_file.parquet"],
            row_count=250,
        )
        warehouse_table = await database_sync_to_async(DataWarehouseTable.objects.create)(
            team=ateam,
            name="test_warehouse_table",
            format="Delta",
        )
        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.prepare_s3_files_for_querying"
            ) as mock_prepare,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.create_table_from_saved_query"
            ) as mock_create_table,
        ):
            mock_prepare.return_value = "test-bucket/queryable_folder"
            mock_create_table.return_value = CreateTableResult(
                table=warehouse_table, published=True, storage_delta_mib=None, total_storage_mib=None
            )
            await activity_environment.run(prepare_queryable_table_activity, inputs)
            await database_sync_to_async(asaved_query.refresh_from_db)()
            assert asaved_query.table_id == warehouse_table.id
        await database_sync_to_async(warehouse_table.delete)()

    @pytest.mark.parametrize(
        "is_materialized,expected_type,keeps_table",
        [(True, NodeType.MAT_VIEW, True), (False, NodeType.VIEW, False)],
    )
    async def test_linking_a_table_retypes_the_node_only_while_the_query_asks_to_materialize(
        self, activity_environment, ateam, asaved_query, anode, ajob, is_materialized, expected_type, keeps_table
    ):
        # A node left typed VIEW is treated as ephemeral by every scheduled DAG run, which skips
        # materialization without recording a job. Linking a table is where that gets repaired —
        # unless the query was reverted mid-run, where retyping would resurrect a materialization
        # the customer just turned off.
        anode.type = NodeType.VIEW
        await database_sync_to_async(anode.save)()
        asaved_query.is_materialized = True
        await database_sync_to_async(asaved_query.save)()

        inputs = PrepareQueryableTableInputs(
            team_id=ateam.pk,
            job_id=str(ajob.id),
            saved_query_id=str(asaved_query.id),
            table_uri="s3://test-bucket/test_table",
            file_uris=["s3://test-bucket/test_file.parquet"],
            row_count=10,
        )
        warehouse_table = await database_sync_to_async(DataWarehouseTable.objects.create)(
            team=ateam,
            name=asaved_query.name,
            format="Delta",
        )
        view_join = await database_sync_to_async(DataWarehouseJoin.objects.create)(
            team=ateam,
            source_table_name=asaved_query.name,
            source_table_key="id",
            joining_table_name="events",
            joining_table_key="distinct_id",
            field_name="events",
        )

        async def publish_while_the_query_changes(*args, **kwargs):
            await database_sync_to_async(DataWarehouseSavedQuery.objects.filter(id=asaved_query.id).update)(
                is_materialized=is_materialized, table=warehouse_table
            )
            return CreateTableResult(
                table=warehouse_table, published=True, storage_delta_mib=None, total_storage_mib=None
            )

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.prepare_s3_files_for_querying"
            ) as mock_prepare,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.create_table_from_saved_query",
                side_effect=publish_while_the_query_changes,
            ),
        ):
            mock_prepare.return_value = "test-bucket/queryable_folder"
            await activity_environment.run(prepare_queryable_table_activity, inputs)

        await database_sync_to_async(anode.refresh_from_db)()
        await database_sync_to_async(asaved_query.refresh_from_db)()
        await database_sync_to_async(warehouse_table.refresh_from_db)()
        await database_sync_to_async(view_join.refresh_from_db)()
        assert anode.type == expected_type
        assert (asaved_query.table_id == warehouse_table.id) is keeps_table
        assert bool(warehouse_table.deleted) is not keeps_table
        assert not view_join.deleted
        await database_sync_to_async(warehouse_table.delete)()

    async def test_a_revert_that_lands_right_after_the_link_still_wins(
        self, activity_environment, ateam, asaved_query, ajob
    ):
        asaved_query.is_materialized = True
        await database_sync_to_async(asaved_query.save)()
        inputs = PrepareQueryableTableInputs(
            team_id=ateam.pk,
            job_id=str(ajob.id),
            saved_query_id=str(asaved_query.id),
            table_uri="s3://test-bucket/test_table",
            file_uris=["s3://test-bucket/test_file.parquet"],
            row_count=10,
        )
        warehouse_table = await database_sync_to_async(DataWarehouseTable.objects.create)(
            team=ateam,
            name=asaved_query.name,
            format="Delta",
        )

        def link_then_revert(team_id, saved_query_id, table_id):
            loaded_before_the_link = DataWarehouseSavedQuery.objects.get(id=asaved_query.id)
            linked = link_table_if_materializing(team_id, saved_query_id, table_id)
            loaded_before_the_link.revert_materialization()
            return linked

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.prepare_s3_files_for_querying",
                return_value="test-bucket/queryable_folder",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.create_table_from_saved_query",
                return_value=CreateTableResult(
                    table=warehouse_table, published=True, storage_delta_mib=None, total_storage_mib=None
                ),
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.link_table_if_materializing",
                side_effect=link_then_revert,
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.logic.schedule_reconcile.apply_saved_query_frequency_target"
            ),
        ):
            await activity_environment.run(prepare_queryable_table_activity, inputs)

        await database_sync_to_async(asaved_query.refresh_from_db)()
        await database_sync_to_async(warehouse_table.refresh_from_db)()
        assert (asaved_query.is_materialized, asaved_query.table_id) == (False, None)
        assert warehouse_table.deleted
        await database_sync_to_async(warehouse_table.delete)()

    async def test_skips_publish_and_clears_incremental_state_when_blocked_by_mask_rebuild(
        self, activity_environment, ateam, asaved_query, ajob
    ) -> None:
        from temporalio.exceptions import ApplicationError

        from products.data_modeling.backend.temporal.activities.materialize_view import (
            _save_incremental_state_if_unblocked,
        )

        asaved_query.is_materialized = True
        asaved_query.incremental_state = {"watermark": "2026-01-01T00:00:00+00:00"}
        await database_sync_to_async(asaved_query.save)(update_fields=["is_materialized", "incremental_state"])
        inputs = PrepareQueryableTableInputs(
            team_id=ateam.pk,
            job_id=str(ajob.id),
            saved_query_id=str(asaved_query.id),
            table_uri="s3://test-bucket/test_table",
            file_uris=["s3://test-bucket/test_file.parquet"],
            row_count=10,
        )

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.prepare_s3_files_for_querying",
                return_value="test-bucket/queryable_folder",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.create_table_from_saved_query"
            ) as mock_create_table,
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.saved_query_blocked_by_mask_rebuild",
                return_value=True,
            ),
            pytest.raises(ApplicationError) as publish_exc,
        ):
            await activity_environment.run(prepare_queryable_table_activity, inputs)

        assert publish_exc.value.non_retryable is True
        mock_create_table.assert_not_called()
        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert asaved_query.table_id is None
        assert get_incremental_state(asaved_query).watermark is None

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.saved_query_blocked_by_mask_rebuild",
                return_value=True,
            ),
            pytest.raises(ApplicationError) as exc_info,
        ):
            await database_sync_to_async(_save_incremental_state_if_unblocked)(
                asaved_query,
                job_id=str(ajob.id),
                watermark="2026-01-02T00:00:00+00:00",
                fingerprint="fp",
                mode="incremental",
            )
        assert exc_info.value.non_retryable is True
        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert get_incremental_state(asaved_query).watermark is None

    async def test_commits_unlink_and_discard_when_mask_changes_after_table_creation(
        self, activity_environment, ateam, ajob, asaved_query
    ):
        from temporalio.exceptions import ApplicationError

        from products.warehouse_sources.backend.facade.hogql import DataWarehouseTable

        asaved_query.is_materialized = True
        asaved_query.incremental_state = {"watermark": "2026-01-01T00:00:00+00:00"}
        await database_sync_to_async(asaved_query.save)(update_fields=["is_materialized", "incremental_state"])

        replacement_table = await database_sync_to_async(DataWarehouseTable.objects.create)(
            name="replacement_matview_table",
            format="DeltaS3Wrapper",
            team=ateam,
            url_pattern="https://bucket.s3/replacement/*",
            columns={"id": {"clickhouse": "String"}},
        )

        async def link_replacement_table(*_args, **_kwargs):
            asaved_query.table = replacement_table
            await database_sync_to_async(asaved_query.save)(update_fields=["table"])
            return CreateTableResult(
                table=replacement_table, published=True, storage_delta_mib=None, total_storage_mib=None
            )

        inputs = PrepareQueryableTableInputs(
            team_id=ateam.pk,
            job_id=str(ajob.id),
            saved_query_id=str(asaved_query.id),
            table_uri="s3://test-bucket/test_table",
            file_uris=["s3://test-bucket/test_file.parquet"],
            row_count=10,
        )

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.prepare_s3_files_for_querying",
                return_value="test-bucket/queryable_folder",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.create_table_from_saved_query",
                side_effect=link_replacement_table,
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.prepare_queryable_table.saved_query_blocked_by_mask_rebuild",
                side_effect=[False, True],
            ),
            pytest.raises(ApplicationError) as exc_info,
        ):
            await activity_environment.run(prepare_queryable_table_activity, inputs)

        assert exc_info.value.non_retryable is True
        await database_sync_to_async(asaved_query.refresh_from_db)()
        await database_sync_to_async(replacement_table.refresh_from_db)()
        assert asaved_query.table_id is None
        assert get_incremental_state(asaved_query).watermark is None
        assert replacement_table.deleted is True


class TestMaterializeViewActivity:
    async def test_rejects_table_node_type(self, activity_environment, ateam, ajob, adag):
        table_node = await database_sync_to_async(Node.objects.create)(
            team=ateam,
            dag=adag,
            name="source_table",
            type=NodeType.TABLE,
        )
        inputs = MaterializeViewInputs(
            team_id=ateam.pk,
            dag_id=str(adag.id),
            node_id=str(table_node.id),
            job_id=str(ajob.id),
        )
        with pytest.raises(InvalidNodeTypeException, match="Cannot materialize a TABLE node"):
            await activity_environment.run(materialize_view_activity, inputs)
        await database_sync_to_async(table_node.delete)()

    @pytest.mark.parametrize("shadow", [False, True])
    async def test_retires_an_endpoint_saved_query_no_version_points_at(
        self, activity_environment, ateam, anode, asaved_query, ajob, adag, shadow
    ):
        asaved_query.origin = DataWarehouseSavedQuery.Origin.ENDPOINT
        asaved_query.is_materialized = True
        await database_sync_to_async(asaved_query.save)()
        ids = {"team_id": ateam.pk, "dag_id": str(adag.id), "node_id": str(anode.id), "job_id": str(ajob.id)}
        with pytest.raises(ApplicationError) as error:
            if shadow:
                await activity_environment.run(
                    materialize_view_managed_warehouse_activity, ManagedWarehouseShadowInputs(**ids)
                )
            else:
                await activity_environment.run(materialize_view_activity, MaterializeViewInputs(**ids))

        assert error.value.non_retryable
        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert asaved_query.deleted
        assert not asaved_query.is_materialized
        assert not await database_sync_to_async(Node.objects.filter(id=anode.id).exists)()

    async def test_keeps_an_endpoint_saved_query_with_no_version_that_a_view_reads_by_name(
        self, activity_environment, ateam, auser, anode, asaved_query, ajob, adag
    ):
        asaved_query.origin = DataWarehouseSavedQuery.Origin.ENDPOINT
        await database_sync_to_async(asaved_query.save)()
        # Nothing in the DAG links the reader to the orphan, so only the name check can protect it.
        reader = await database_sync_to_async(DataWarehouseSavedQuery.objects.create)(
            team=ateam,
            name="reads_the_orphan",
            query={"kind": "HogQLQuery", "query": f"SELECT * FROM {asaved_query.name}"},
            created_by=auser,
        )
        inputs = MaterializeViewInputs(
            team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)
        )

        with pytest.raises(ApplicationError) as error:
            await activity_environment.run(materialize_view_activity, inputs)

        assert error.value.non_retryable
        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert not asaved_query.deleted
        assert await database_sync_to_async(Node.objects.filter(id=anode.id).exists)()
        await database_sync_to_async(reader.delete)()

    async def test_materializes_view_to_delta_table(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        materialized_saved_query_ids: list[str | None] = []

        def mock_hogql_table(*args, **kwargs):
            del args, kwargs
            materialized_saved_query_ids.append(get_query_tags().materialized_saved_query_id)
            data = cast(
                Collection[pa.Array],
                [pa.array([1, 2, 3], type=pa.int64()), pa.array(["a", "b", "c"], type=pa.string())],
            )
            batch = pa.RecordBatch.from_arrays(data, names=["id", "name"])

            async def async_generator():
                yield batch, [("id", "Int64"), ("name", "String")]

            return async_generator()

        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", mock_hogql_table
            ),
        ):
            inputs = MaterializeViewInputs(
                team_id=ateam.pk,
                dag_id=str(adag.id),
                node_id=str(anode.id),
                job_id=str(ajob.id),
            )
            result = await activity_environment.run(materialize_view_activity, inputs)
            assert str(result.node_id) == str(anode.id)
            assert result.node_name == anode.name
            assert result.row_count == 3
            assert result.saved_query_id == str(asaved_query.id)
            assert f"team_{ateam.pk}_model_{asaved_query.id.hex}" in result.table_uri
            assert len(result.file_uris) > 0
            assert materialized_saved_query_ids == [str(asaved_query.id)]

    async def test_updates_job_progress_during_materialization(
        self, activity_environment, ateam, anode, ajob, bucket_name, adag
    ):
        def mock_hogql_table(*args, **kwargs):
            del args, kwargs  # unused
            batch1 = pa.RecordBatch.from_arrays([pa.array([1, 2], type=pa.int64())], names=["id"])
            batch2 = pa.RecordBatch.from_arrays([pa.array([3, 4, 5], type=pa.int64())], names=["id"])

            async def async_generator():
                yield batch1, [("id", "Int64")]
                yield batch2, [("id", "Int64")]

            return async_generator()

        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", mock_hogql_table
            ),
        ):
            inputs = MaterializeViewInputs(
                team_id=ateam.pk,
                dag_id=str(adag.id),
                node_id=str(anode.id),
                job_id=str(ajob.id),
            )
            result = await activity_environment.run(materialize_view_activity, inputs)
            await database_sync_to_async(ajob.refresh_from_db)()
            assert ajob.rows_expected is None
            assert ajob.rows_materialized == 5
            assert result.row_count == 5

    async def test_preserves_column_casing_across_multiple_batches(
        self, activity_environment, ateam, anode, ajob, bucket_name, adag
    ):
        # regression: multiple batches with case-sensitive columns must materialize cleanly.
        #
        # delta-rs's DataFusion-backed append writer can lowercase identifiers and fail with
        # "Generic DeltaTable error: Schema error: No field named personid. ... Did you mean
        # 'personId'?" on tables whose column names contain uppercase characters. the activity
        # writes the first batch with mode="overwrite" (creating the table from the exact arrow
        # schema, pinning case) and appends later batches with schema_mode="merge" — the
        # data_imports write path. this asserts every batch's rows land and casing survives
        # across the overwrite + append commits.
        camel_case_names = ["Event", "DistinctId", "personId", "CamelCaseColumn"]

        def mock_hogql_table(*args, **kwargs):
            del args, kwargs
            batches = [
                pa.RecordBatch.from_arrays(
                    [pa.array([f"b{i}r0", f"b{i}r1"], type=pa.string()) for _ in camel_case_names],
                    names=camel_case_names,
                )
                for i in range(3)
            ]

            async def async_generator():
                for batch in batches:
                    yield batch, [(name, "String") for name in camel_case_names]

            return async_generator()

        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", mock_hogql_table
            ),
        ):
            inputs = MaterializeViewInputs(
                team_id=ateam.pk,
                dag_id=str(adag.id),
                node_id=str(anode.id),
                job_id=str(ajob.id),
            )
            result = await activity_environment.run(materialize_view_activity, inputs)

            assert result.row_count == 6
            delta_table = deltalake.DeltaTable(result.table_uri, storage_options=get_aws_storage_options())
            materialized = delta_table.to_pyarrow_table()
            assert materialized.column_names == camel_case_names
            assert materialized.num_rows == 6

    @pytest.mark.parametrize(
        "first_column,later_column",
        [
            pytest.param(pa.array(["r0", "r1"]), pa.array(["r0", "r1"]), id="string"),
            pytest.param(
                pa.array([[1], [2]], pa.list_(pa.field("element", pa.int64(), nullable=False))),
                pa.array([[1, None], [2]], pa.list_(pa.field("element", pa.int64()))),
                id="list_element_turns_nullable",
            ),
            pytest.param(
                pa.array([{"a": 1}, {"a": 2}], pa.struct([pa.field("a", pa.int64(), nullable=False)])),
                pa.array([{"a": None}, {"a": 2}], pa.struct([pa.field("a", pa.int64())])),
                id="struct_field_turns_nullable",
            ),
            pytest.param(
                pa.array(
                    [[("k", [1])], []],
                    pa.map_(pa.string(), pa.list_(pa.field("element", pa.int64(), nullable=False))),
                ),
                pa.array([[("k", [None])], []], pa.map_(pa.string(), pa.list_(pa.int64()))),
                id="list_element_in_a_map_value_turns_nullable",
            ),
        ],
    )
    async def test_preserves_column_casing_for_non_nullable_columns_across_batches(
        self, activity_environment, ateam, anode, ajob, bucket_name, adag, first_column, later_column
    ):
        # regression: ClickHouse emits NON-nullable columns for expressions, constants,
        # concat()/toString(), and non-Nullable source columns. When such a query spans more
        # than one batch, the first batch's overwrite pins a non-nullable delta schema and the
        # later append (schema_mode="merge") routes through delta-rs's DataFusion writer, which
        # lowercases identifiers and fails with:
        #   "Schema error: No field named userid. ... Did you mean 'userId'?"
        # for any column containing uppercase characters. This mirrors the customer query whose
        # camelCase columns (userId, portfolioId, pHuniqueId, aumDKK, ...) are all non-nullable.
        camel_case_names = ["date", "userId", "portfolioId", "pHuniqueId", "aumDKK", "aum_ETF"]

        def mock_hogql_table(*args, **kwargs):
            del args, kwargs
            batches = []
            for i in range(3):
                column = first_column if i == 0 else later_column
                schema = pa.schema([pa.field(name, column.type, nullable=False) for name in camel_case_names])
                batches.append(pa.RecordBatch.from_arrays([column for _ in camel_case_names], schema=schema))

            async def async_generator():
                for batch in batches:
                    yield batch, [(name, "String") for name in camel_case_names]

            return async_generator()

        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", mock_hogql_table
            ),
        ):
            inputs = MaterializeViewInputs(
                team_id=ateam.pk,
                dag_id=str(adag.id),
                node_id=str(anode.id),
                job_id=str(ajob.id),
            )
            result = await activity_environment.run(materialize_view_activity, inputs)

            assert result.row_count == 6
            delta_table = deltalake.DeltaTable(result.table_uri, storage_options=get_aws_storage_options())
            materialized = delta_table.to_pyarrow_table()
            assert materialized.column_names == camel_case_names
            assert materialized.num_rows == 6

    async def test_zero_row_materialization_writes_empty_parquet(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        # regression: a zero-row query must still produce a queryable empty table.
        #
        # delta-rs writes no parquet data file for an empty batch, so the activity
        # synthesizes one carrying the schema and returns it as file_uris. without
        # this, prepare_queryable_table_activity would later list a never-created
        # S3 folder and raise FileNotFoundError.
        fields: Iterable[pa.Field[Any]] = [pa.field("id", pa.int64()), pa.field("name", pa.string())]
        empty_schema = pa.schema(fields)

        def mock_hogql_table(*args, **kwargs):
            del args, kwargs
            empty_batch = pa.RecordBatch.from_arrays(
                [pa.array([], type=f.type) for f in empty_schema], schema=empty_schema
            )

            async def async_generator():
                yield empty_batch, [("id", "Int64"), ("name", "String")]

            return async_generator()

        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", mock_hogql_table
            ),
        ):
            inputs = MaterializeViewInputs(
                team_id=ateam.pk,
                dag_id=str(adag.id),
                node_id=str(anode.id),
                job_id=str(ajob.id),
            )
            result = await activity_environment.run(materialize_view_activity, inputs)
            assert result.row_count == 0
            assert len(result.file_uris) == 1
            assert result.file_uris[0].endswith(".parquet")
            # delta log carries the schema so deltaLake() reads in get_columns succeed
            delta_table = deltalake.DeltaTable(result.table_uri, storage_options=get_aws_storage_options())
            pyarrow_table = delta_table.to_pyarrow_table()
            assert pyarrow_table.num_rows == 0
            assert set(pyarrow_table.column_names) == {"id", "name"}
            # ClickHouse rejects a parquet containing a 0-row row group, so the file must be metadata-only
            s3 = get_s3_client()
            with s3.open(result.file_uris[0], "rb") as f:
                empty_parquet = pq.ParquetFile(BytesIO(f.read()))
            assert empty_parquet.metadata.num_row_groups == 0
            assert empty_parquet.schema_arrow.names == ["id", "name"]

    @pytest.mark.parametrize(
        "write_error,expected_message",
        [
            pytest.param(lambda: RuntimeError("boom"), "boom", id="exception"),
            pytest.param(_rust_panic, "not aligned with the specified scalar type", id="rust_panic"),
        ],
    )
    async def test_write_failure_surfaces(
        self, activity_environment, ateam, anode, ajob, bucket_name, adag, write_error, expected_message
    ):
        # regression: a failure in a per-batch write_deltalake call must surface from the
        # activity so Temporal retries, rather than being swallowed.
        names = ["a", "b"]

        def mock_hogql_table(*args, **kwargs):
            del args, kwargs

            async def async_generator():
                for i in range(8):
                    batch = pa.RecordBatch.from_arrays(
                        [pa.array([f"b{i}r0", f"b{i}r1"], type=pa.string()) for _ in names],
                        names=names,
                    )
                    yield batch, [(name, "String") for name in names]

            return async_generator()

        error = write_error()

        def raising_write(*args, **kwargs):
            del args, kwargs
            raise error

        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", mock_hogql_table
            ),
            unittest.mock.patch("deltalake.write_deltalake", side_effect=raising_write),
        ):
            inputs = MaterializeViewInputs(
                team_id=ateam.pk,
                dag_id=str(adag.id),
                node_id=str(anode.id),
                job_id=str(ajob.id),
            )
            with pytest.raises(Exception, match=expected_message):
                await activity_environment.run(materialize_view_activity, inputs)

    @pytest.mark.parametrize(
        "clickhouse_error,attempt,expected_delay_bounds",
        [
            (
                ClickHouseError(
                    "Code: 742. DB::Exception: Received DeltaLake kernel error GenericError: Generic delta kernel "
                    "error: No files in log segment (in snapshot). (DELTA_KERNEL_ERROR)"
                ),
                1,
                (dt.timedelta(minutes=2), dt.timedelta(minutes=2)),
            ),
            (
                ClickHouseTooManySimultaneousQueriesError(
                    "Code: 202. DB::Exception: Too many simultaneous queries. Maximum: 100. "
                    "(TOO_MANY_SIMULTANEOUS_QUERIES)"
                ),
                1,
                (dt.timedelta(minutes=1), dt.timedelta(minutes=2)),
            ),
            (
                ClickHouseQueryTimeoutError(
                    "Code: 159. DB::Exception: Timeout exceeded: elapsed 600 seconds, maximum: 600. (TIMEOUT_EXCEEDED)"
                ),
                1,
                (dt.timedelta(seconds=10), dt.timedelta(seconds=20)),
            ),
            (
                ClickHouseQueryTimeoutError(
                    "Code: 159. DB::Exception: Timeout exceeded: elapsed 600 seconds, maximum: 600. (TIMEOUT_EXCEEDED)"
                ),
                2,
                (dt.timedelta(seconds=20), dt.timedelta(seconds=40)),
            ),
            (
                aiohttp.ClientConnectorError(
                    unittest.mock.MagicMock(host="clickhouse", port=8443, ssl=True),
                    OSError(111, "Connect call failed"),
                ),
                1,
                (dt.timedelta(minutes=1), dt.timedelta(minutes=2)),
            ),
            (
                aiohttp.ClientOSError(104, "Connection reset by peer"),
                1,
                (dt.timedelta(seconds=10), dt.timedelta(seconds=20)),
            ),
            (
                aiohttp.ServerDisconnectedError("Server disconnected"),
                1,
                (dt.timedelta(seconds=10), dt.timedelta(seconds=20)),
            ),
            (
                ClickHouseError("Code: 241. DB::Exception: Memory limit (total) exceeded. (MEMORY_LIMIT_EXCEEDED)"),
                1,
                None,
            ),
        ],
    )
    async def test_transient_clickhouse_errors_retry_after_a_delay(
        self,
        activity_environment,
        ateam,
        anode,
        ajob,
        bucket_name,
        adag,
        clickhouse_error,
        attempt,
        expected_delay_bounds,
    ):
        def mock_hogql_table(*args, **kwargs):
            raise clickhouse_error

        activity_environment.info = replace(activity_environment.info, attempt=attempt)
        _recent_capacity_errors.clear()

        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", mock_hogql_table
            ),
        ):
            inputs = MaterializeViewInputs(
                team_id=ateam.pk,
                dag_id=str(adag.id),
                node_id=str(anode.id),
                job_id=str(ajob.id),
            )
            with pytest.raises(Exception) as raised:
                await activity_environment.run(materialize_view_activity, inputs)

        error = raised.value
        assert str(clickhouse_error) in str(error)
        if expected_delay_bounds is not None:
            assert isinstance(error, ApplicationError)
            assert error.type == type(clickhouse_error).__name__
            assert not error.non_retryable
            assert error.next_retry_delay is not None
            min_delay, max_delay = expected_delay_bounds
            assert min_delay <= error.next_retry_delay <= max_delay
        else:
            assert type(error) is type(clickhouse_error)


class TestAdaptiveRetryDelay:
    @pytest.mark.parametrize(
        "base,attempt,recent_errors,jitter,expected_delay",
        [
            (dt.timedelta(seconds=20), 1, 0, 0.5, dt.timedelta(seconds=10)),
            (dt.timedelta(seconds=20), 1, 0, 1.0, dt.timedelta(seconds=20)),
            (dt.timedelta(seconds=20), 1, 10, 0.5, dt.timedelta(seconds=30)),
            (dt.timedelta(seconds=20), 2, 10, 1.0, dt.timedelta(seconds=120)),
            (dt.timedelta(minutes=2), 3, 1000, 0.5, dt.timedelta(minutes=5)),
            (dt.timedelta(minutes=2), 3, 1000, 1.0, dt.timedelta(minutes=10)),
        ],
    )
    async def test_delay_grows_with_the_attempt_and_recent_errors(
        self, base, attempt, recent_errors, jitter, expected_delay
    ):
        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.random.uniform", return_value=jitter
        ):
            assert _adaptive_retry_delay(base, attempt, recent_errors) == expected_delay

    async def test_recent_errors_count_only_the_window(self):
        errors = _RecentCapacityErrors(dt.timedelta(minutes=5))

        assert [errors.record(now) for now in (0.0, 10.0, 20.0)] == [0, 1, 2]
        assert errors.record(315.0) == 1


class _EmptyArrowClient:
    describe_body = b"id\tInt64\n"

    def __init__(self, schema: pa.Schema):
        self.schema = schema
        self.arrow_query_calls = 0
        self.schema_query_calls = 0
        self.describe_settings: dict[str, str] | None = None
        self.describe_query: str | None = None
        self.describe_calls: list[tuple[str, dict[str, str] | None]] = []
        self.describe_error: Exception | None = None
        self.arrow_error: Exception | None = None
        self.arrow_query: str | None = None

    async def astream_query_as_arrow(
        self,
        query: str,
        *data: Any,
        query_parameters: dict[str, Any] | None = None,
        query_id: str | None = None,
        on_schema: Callable[[pa.Schema], None] | None = None,
        external_tables: list[Any] | None = None,
    ) -> AsyncIterator[pa.RecordBatch]:
        self.arrow_query_calls += 1
        self.arrow_query = query
        if self.arrow_error is not None:
            raise self.arrow_error
        if on_schema is not None:
            on_schema(self.schema)
        return
        yield  # type: ignore[unreachable]  # makes this an async generator that yields no batches

    @contextlib.asynccontextmanager
    async def apost_query(
        self,
        query: str,
        *data: Any,
        query_parameters: dict[str, Any] | None = None,
        query_id: str | None = None,
        settings: dict[str, str] | None = None,
        external_tables: list[Any] | None = None,
    ) -> AsyncIterator[Any]:
        if query.startswith("DESCRIBE TABLE"):
            self.describe_calls.append((query, settings))
            if self.describe_error is not None and len(self.describe_calls) == 1:
                raise self.describe_error
            self.describe_settings = settings
            self.describe_query = query
            body = self.describe_body
        else:
            self.schema_query_calls += 1
            buffer = pa.BufferOutputStream()
            with pa.ipc.new_stream(buffer, self.schema):
                pass
            body = buffer.getvalue().to_pybytes()

        class _Response:
            def __init__(self, response_body: bytes):
                self.content = self
                self.body = response_body

            async def read(self) -> bytes:
                return self.body

        yield _Response(body)


class TestHogqlTableModifiers:
    async def test_formatter_shaped_aliases_preserve_values_and_team_scope(
        self, ateam: Team, clickhouse_client: ClickHouseClient
    ) -> None:
        events, _, other_team_events = await generate_test_events_in_clickhouse(
            client=clickhouse_client,
            team_id=ateam.pk,
            start_time=dt.datetime(2024, 1, 1, tzinfo=dt.UTC),
            end_time=dt.datetime(2024, 1, 2, tzinfo=dt.UTC),
            count=2,
            count_outside_range=0,
            count_other_team=2,
            table="sharded_events",
        )

        @contextlib.asynccontextmanager
        async def get_test_client(**kwargs: object) -> AsyncIterator[ClickHouseClient]:
            yield clickhouse_client

        query = r"""
            SELECT 'quote\' backtick` slash\\ {log_comment} %(other)s' AS `{hogql_val_0}`,
                event AS `{log_comment}`, uuid AS `{{hogql_val_0}}`
            FROM events
        """
        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", get_test_client
        ):
            batches = [batch async for batch in hogql_table(query, ateam, LOGGER.bind())]

        rows = [row for table, _ in batches for row in table.to_pylist()]
        assert len(rows) == len(events)
        assert all(list(row) == ["{hogql_val_0}", "{log_comment}", "{{hogql_val_0}}"] for row in rows)
        assert {row["{hogql_val_0}"] for row in rows} == {"quote' backtick` slash\\ {log_comment} %(other)s"}
        assert {row["{{hogql_val_0}}"] for row in rows} == {event["uuid"] for event in events}
        assert not {row["{{hogql_val_0}}"] for row in rows} & {event["uuid"] for event in other_team_events}

    @pytest.mark.parametrize(
        "clickhouse_type,expected_conversion",
        [
            ("Array(UUID)", "arrayMap(x -> toString(x), person_ids) AS person_ids"),
            ("Array(IPv4)", "arrayMap(x -> toString(x), person_ids) AS person_ids"),
            ("Array(IPv6)", "arrayMap(x -> toString(x), person_ids) AS person_ids"),
            ("Array(DateTime)", "arrayMap(x -> toTimeZone(x, %(hogql_val_0)s), person_ids) AS person_ids"),
            ("Array(Nullable(UUID))", "arrayMap(x -> toString(x), person_ids) AS person_ids"),
            (
                "Array(Variant(Int64, String))",
                "arrayMap(x -> accurateCastOrNull(x, %(hogql_val_0)s), person_ids) AS person_ids",
            ),
            ("Variant(Int64, String)", "accurateCastOrNull(person_ids, %(hogql_val_0)s) AS person_ids"),
            ("Dynamic", "accurateCastOrNull(person_ids, %(hogql_val_0)s) AS person_ids"),
            ("Tuple(value Variant(Int64, String))", "accurateCastOrNull(person_ids, %(hogql_val_0)s) AS person_ids"),
            ("Array(String)", None),
            ("Array(Tuple(uuid String))", None),
            ("Array(Array(UUID))", None),
            ("Nullable(DateTime('UTC'))", "toTimeZone(person_ids, %(hogql_val_0)s) AS person_ids"),
            ("Tuple(a UInt32, b DateTime('UTC'))", None),
            ("Map(String, DateTime('UTC'))", None),
            ("Tuple(variant String, dynamic String, uuid String)", None),
            ("Tuple(`variant` String)", None),
        ],
    )
    async def test_applies_arrow_conversions(
        self, ateam: Team, clickhouse_type: str, expected_conversion: str | None
    ) -> None:
        client = _EmptyArrowClient(pa.schema([pa.field("person_ids", pa.list_(pa.string()))]))
        client.describe_body = f"person_ids\t{clickhouse_type}\n".encode()

        @contextlib.asynccontextmanager
        async def fake_get_client(**kwargs: Any) -> AsyncIterator[_EmptyArrowClient]:
            yield client

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", fake_get_client
        ):
            _ = [batch async for batch in hogql_table("SELECT [] AS person_ids", ateam, LOGGER.bind())]

        assert client.arrow_query is not None
        if expected_conversion is None:
            assert client.arrow_query.startswith("SELECT [] AS person_ids FORMAT ArrowStream")
        else:
            assert expected_conversion in client.arrow_query

    @pytest.mark.parametrize(
        "query,team_modifiers,expected_sql,expected_sql_new_events_schema",
        [
            ("SELECT $is_bounce FROM sessions LIMIT 1", {"bounceRateDurationSeconds": 123}, "123", "123"),
            # Changes the events query on both the legacy and native-JSON events tables.
            (
                "SELECT person.properties.email FROM events LIMIT 1",
                {"personsOnEventsMode": "disabled"},
                "person_distinct_id",
                "person_distinct_id",
            ),
        ],
    )
    async def test_compiles_the_view_with_the_team_default_modifiers(
        self,
        ateam: Team,
        query: str,
        team_modifiers: dict[str, Any],
        expected_sql: str,
        expected_sql_new_events_schema: str,
    ) -> None:
        ateam.modifiers = team_modifiers
        await database_sync_to_async(ateam.save)()
        captured_sql: str | None = None

        async def fake_astream_query_as_arrow(
            _client: Any, query: str, *args: Any, **kwargs: Any
        ) -> AsyncIterator[pa.RecordBatch]:
            nonlocal captured_sql
            captured_sql = query
            return
            yield  # type: ignore[unreachable]  # makes this an async generator that yields no batches

        with (
            unittest.mock.patch(
                "posthog.temporal.common.clickhouse.ClickHouseClient.astream_query_as_arrow",
                fake_astream_query_as_arrow,
            ),
            contextlib.suppress(EmptyHogQLResponseColumnsError),
        ):
            _ = [batch async for batch in hogql_table(query, ateam, LOGGER.bind())]

        expected_sql = (
            expected_sql_new_events_schema if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else expected_sql
        )
        assert captured_sql is not None and expected_sql in captured_sql

    @pytest.mark.parametrize(
        "kill_switch_level,expected_max_threads",
        [
            (KillSwitchLevel.OFF, None),
            (KillSwitchLevel.LIGHT, 16),
            (KillSwitchLevel.FULL, 8),
        ],
    )
    async def test_kill_switch_lowers_the_threads_per_query(
        self, ateam: Team, kill_switch_level: KillSwitchLevel, expected_max_threads: int | None
    ) -> None:
        client = _EmptyArrowClient(pa.schema([pa.field("id", pa.int64())]))

        @contextlib.asynccontextmanager
        async def fake_get_client(**kwargs: Any) -> AsyncIterator[_EmptyArrowClient]:
            yield client

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client",
                fake_get_client,
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.resolve_kill_switch_level",
                lambda _team_id: kill_switch_level,
            ),
        ):
            _ = [batch async for batch in hogql_table("SELECT 1", ateam, LOGGER.bind())]

        assert client.arrow_query is not None
        if expected_max_threads is None:
            assert "max_threads" not in client.arrow_query
        else:
            assert f"max_threads={expected_max_threads}" in client.arrow_query

    async def test_a_failed_clickhouse_stream_marks_its_span_as_an_error(self, ateam: Team) -> None:
        client = _EmptyArrowClient(pa.schema([pa.field("id", pa.int64())]))
        client.arrow_error = ClickHouseError("Code: 241. Memory limit exceeded")
        exporter = InMemorySpanExporter()
        provider = CachingReplaySafeTracerProvider.create(Resource.create(attributes={"service.name": "test"}))
        provider.add_span_processor(SimpleSpanProcessor(exporter))

        @contextlib.asynccontextmanager
        async def fake_get_client(**kwargs: Any) -> AsyncIterator[_EmptyArrowClient]:
            yield client

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client",
                fake_get_client,
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.tracer",
                provider.get_tracer(__name__),
            ),
            pytest.raises(ClickHouseError),
        ):
            _ = [batch async for batch in hogql_table("SELECT 1 AS id", ateam, LOGGER.bind())]

        (stream_span,) = [
            span for span in exporter.get_finished_spans() if span.name == "materialize_view.clickhouse_stream"
        ]
        assert stream_span.status.status_code == StatusCode.ERROR
        assert [event.attributes["exception.type"] for event in stream_span.events if event.attributes] == [
            f"{ClickHouseError.__module__}.{ClickHouseError.__qualname__}"
        ]

    async def test_compiles_account_dependencies_without_a_user(self, ateam: Team) -> None:
        schema_fields: list[pa.Field[Any]] = [
            pa.field("id", pa.string()),
            pa.field("feature_request_count", pa.int64()),
            pa.field("email_thread_count", pa.int64()),
        ]
        client = _EmptyArrowClient(pa.schema(schema_fields))
        client.describe_body = b"id\tUUID\nfeature_request_count\tUInt64\nemail_thread_count\tUInt64\n"

        @contextlib.asynccontextmanager
        async def fake_get_client(**kwargs: Any) -> AsyncIterator[_EmptyArrowClient]:
            yield client

        query = """
            SELECT
                id,
                feature_requests.count AS feature_request_count,
                email_threads.count AS email_thread_count
            FROM system.accounts
        """
        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", fake_get_client
        ):
            batches = [batch async for batch in hogql_table(query, ateam, LOGGER.bind())]

        assert len(batches) == 1
        assert client.arrow_query is not None

    async def test_only_the_refresh_data_query_is_tagged_with_the_views_it_reads(self, ateam: Team) -> None:
        upstream = await database_sync_to_async(DataWarehouseSavedQuery.objects.create)(
            team=ateam,
            name="upstream_orders",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            columns={"id": "Int64"},
        )
        read_tags_by_query: list[tuple[str, list[str] | None, list[str] | None]] = []

        def record_read_tags(query_kind: str) -> None:
            tags = get_query_tags()
            read_tags_by_query.append((query_kind, tags.saved_query_ids, tags.directly_read_ids))

        async def describe_columns(*args: Any, **kwargs: Any) -> Any:
            record_read_tags("describe")
            return await _describe_columns(*args, **kwargs)

        async def fake_astream_query_as_arrow(*args: Any, **kwargs: Any) -> AsyncIterator[pa.RecordBatch]:
            record_read_tags("data")
            no_batches: list[pa.RecordBatch] = []
            for batch in no_batches:
                yield batch

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view._describe_columns",
                describe_columns,
            ),
            unittest.mock.patch(
                "posthog.temporal.common.clickhouse.ClickHouseClient.astream_query_as_arrow",
                fake_astream_query_as_arrow,
            ),
            contextlib.suppress(EmptyHogQLResponseColumnsError),
        ):
            _ = [batch async for batch in hogql_table("SELECT id FROM upstream_orders", ateam, LOGGER.bind())]
        record_read_tags("after")

        upstream_ids = [str(upstream.id)]
        assert read_tags_by_query == [
            ("describe", None, None),
            ("data", upstream_ids, upstream_ids),
            ("after", None, None),
        ]


def _jev_gateway_response(_url: str, *, json: dict, headers: dict) -> httpx.Response:
    answers: dict[str, dict[str, Any]] = {}
    for name, question in json["questions"].items():
        refund = "refund" in json["state"][name]
        if question["type"] == "noul":
            answers[name] = {"type": "noul", "noul": 0.9 if refund else 0.1}
        else:
            choice = "billing" if refund else "other"
            answers[name] = {
                "type": "choice",
                "choice": choice,
                "confidence": 0.9,
                "probabilities": {label: 0.9 if label == choice else 0.1 for label in question["criteria"]},
            }
    return httpx.Response(200, json={"model": "jevk5-0.2", "answers": answers, "usage": {"input_tokens": 10}})


class TestMaterializeViewPromptJev:
    async def test_materializes_jev_results_to_delta(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        asaved_query.query = {
            "kind": "HogQLQuery",
            "query": (
                "SELECT text, is_refund, routed.choice AS team FROM ("
                "SELECT text, jev(text, 'Is this a refund request?') AS is_refund, "
                "jev(text, 'Which team should answer?', choice := ['billing', 'other']) AS routed "
                "FROM (SELECT arrayJoin(['please refund me', 'hello there']) AS text) LIMIT 10)"
            ),
        }
        await database_sync_to_async(asaved_query.save)()

        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
                AI_GATEWAY_URL="https://gateway.example.com/v1",
                AI_GATEWAY_API_KEY="test-key",
            ),
            unittest.mock.patch("httpx.AsyncClient.post", side_effect=_jev_gateway_response),
        ):
            inputs = MaterializeViewInputs(
                team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)
            )
            result = await activity_environment.run(materialize_view_activity, inputs)
            materialized = await asyncio.to_thread(
                lambda: deltalake.DeltaTable(
                    result.table_uri, storage_options=get_aws_storage_options()
                ).to_pyarrow_table()
            )

        rows = sorted(materialized.to_pylist(), key=lambda row: row["text"])
        assert rows == [
            {"text": "hello there", "is_refund": pytest.approx(0.1), "team": "other"},
            {"text": "please refund me", "is_refund": pytest.approx(0.9), "team": "billing"},
        ]

    async def test_a_self_referencing_model_hits_the_resolution_bounds(self, ateam, auser):
        # planning types the query before any model call, so a cycle must raise there instead of
        # recursing until the worker's stack runs out
        query = "SELECT jev(text, 'Is this a refund request?') AS is_refund FROM jev_cycle"
        await database_sync_to_async(DataWarehouseSavedQuery.objects.create)(
            team=ateam,
            name="jev_cycle",
            query={"kind": "HogQLQuery", "query": query},
            created_by=auser,
        )

        with (
            override_settings(AI_GATEWAY_URL="https://gateway.example.com/v1", AI_GATEWAY_API_KEY="test-key"),
            pytest.raises(HogQLModelQueryError) as error,
        ):
            [batch async for batch in hogql_table(query, ateam, LOGGER.bind(), view_name="jev_cycle")]

        assert isinstance(error.value.__cause__, ResolutionCycleError)

    async def test_a_server_without_native_clickhouse_still_reports_and_retries(self, ateam):
        query = "SELECT jev(text, 'Is this a refund request?') AS is_refund FROM (SELECT 'refund' AS text)"

        with override_settings(CLICKHOUSE_USE_HTTP=True), pytest.raises(ServerConfigurationQueryError):
            [batch async for batch in hogql_table(query, ateam, LOGGER.bind())]


class TestHogqlTableEmptyResults:
    async def test_zero_row_query_uses_the_initial_stream_schema(self, ateam):
        client = _EmptyArrowClient(pa.schema([pa.field("id", pa.int64())]))

        @contextlib.asynccontextmanager
        async def fake_get_client(**kwargs):
            yield client

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", fake_get_client
        ):
            batches = [batch async for batch in hogql_table("SELECT 1", ateam, LOGGER.bind())]

        assert len(batches) == 1
        assert batches[0][0].num_rows == 0
        assert client.arrow_query_calls == 1
        assert client.schema_query_calls == 0


class TestHogqlTableDescribeSettings:
    @staticmethod
    def _expected_ast_settings() -> dict[str, str]:
        settings = HogQLGlobalSettings()
        return {
            name: str(value)
            for name, value in {
                "max_ast_elements": settings.max_ast_elements,
                "max_expanded_ast_elements": settings.max_expanded_ast_elements,
            }.items()
            if value is not None
        }

    async def test_describe_probe_accepts_an_ast_larger_than_the_clickhouse_default(
        self, ateam: Team, clickhouse_client: ClickHouseClient
    ) -> None:
        query = f"SELECT 1 AS oversized_ast WHERE 0 IN ({', '.join(['1'] * 50_001)})"

        @contextlib.asynccontextmanager
        async def get_test_client(**kwargs: object) -> AsyncIterator[ClickHouseClient]:
            yield clickhouse_client

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", get_test_client
        ):
            batches = [batch async for batch in hogql_table(query, ateam, LOGGER.bind())]

        assert batches[0][1] == [("oversized_ast", "UInt8")]

    @pytest.mark.parametrize(
        "operator,global_function",
        [("IN", "globalIn("), ("NOT IN", "globalNotIn(")],
    )
    async def test_describe_probe_drops_global_subqueries(
        self, ateam: Team, operator: str, global_function: str
    ) -> None:
        client = _EmptyArrowClient(pa.schema([pa.field("distinct_id", pa.string())]))
        client.describe_body = b"distinct_id\tString\n"
        query = (
            f"SELECT distinct_id FROM events WHERE distinct_id {operator} "
            "(SELECT distinct_id FROM events WHERE event = 'x')"
        )

        @contextlib.asynccontextmanager
        async def fake_get_client(**kwargs: Any) -> AsyncIterator[_EmptyArrowClient]:
            yield client

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", fake_get_client
        ):
            _ = [batch async for batch in hogql_table(query, ateam, LOGGER.bind())]

        assert client.describe_settings == {
            "distributed_product_mode": "allow",
            "prefer_global_in_and_join": "0",
            **self._expected_ast_settings(),
        }
        assert client.describe_query is not None and global_function not in client.describe_query
        assert client.arrow_query is not None and global_function in client.arrow_query

    @pytest.mark.parametrize(
        "describe_error,should_fallback",
        [
            (
                ClickHouseError("Code: 8. DB::Exception: Cannot find column in source stream"),
                True,
            ),
            (
                ClickHouseTooManySimultaneousQueriesError("Code: 202. DB::Exception: Too many simultaneous queries"),
                False,
            ),
        ],
    )
    async def test_describe_probe_only_falls_back_for_planning_errors(
        self, ateam: Team, describe_error: Exception, should_fallback: bool
    ) -> None:
        client = _EmptyArrowClient(pa.schema([pa.field("distinct_id", pa.string())]))
        client.describe_body = b"distinct_id\tString\n"
        client.describe_error = describe_error
        query = "SELECT distinct_id FROM events WHERE distinct_id IN (SELECT distinct_id FROM events WHERE event = 'x')"

        @contextlib.asynccontextmanager
        async def fake_get_client(**kwargs: Any) -> AsyncIterator[_EmptyArrowClient]:
            yield client

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", fake_get_client
        ):
            if should_fallback:
                batches = [batch async for batch in hogql_table(query, ateam, LOGGER.bind())]
                assert batches[0][1] == [("distinct_id", "String")]
            else:
                with pytest.raises(type(describe_error)):
                    _ = [batch async for batch in hogql_table(query, ateam, LOGGER.bind())]

        expected_settings: list[dict[str, str] | None] = [
            {
                "distributed_product_mode": "allow",
                "prefer_global_in_and_join": "0",
                **self._expected_ast_settings(),
            }
        ]
        if should_fallback:
            expected_settings.append(self._expected_ast_settings())
            assert "globalIn(" in client.describe_calls[1][0]
        assert [settings for _, settings in client.describe_calls] == expected_settings

    async def test_arrow_query_preserves_a_generic_column_error(self, ateam: Team) -> None:
        client = _EmptyArrowClient(pa.schema([pa.field("distinct_id", pa.string())]))
        client.describe_body = b"distinct_id\tString\n"
        client.arrow_error = ClickHouseError("Code: 8. DB::Exception: Cannot find column in source stream")

        @contextlib.asynccontextmanager
        async def fake_get_client(*args, **kwargs):
            yield client

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", fake_get_client
        ):
            with pytest.raises(ClickHouseError) as error:
                _ = [batch async for batch in hogql_table("SELECT distinct_id FROM events", ateam, LOGGER.bind())]

        assert error.value is client.arrow_error
        assert client.arrow_query_calls == 1


class TestHogqlTableDuplicateOutputColumns:
    @pytest.mark.parametrize(
        ("describe_body", "expected_duplicates"),
        [
            pytest.param(b"event\tDateTime\nevent\tDateTime\n", ["event"], id="type-the-wrapper-converts"),
            pytest.param(b"event\tString\nevent\tString\n", ["event"], id="type-the-wrapper-leaves-alone"),
            # Delta refuses these at the write, so the scan they would cost is wasted either way
            pytest.param(b"event\tString\nEvent\tString\n", ["event", "Event"], id="names-differing-only-by-case"),
        ],
    )
    async def test_a_repeated_output_name_is_refused_before_the_query_runs(
        self, ateam: Team, describe_body: bytes, expected_duplicates: list[str]
    ) -> None:
        client = _EmptyArrowClient(pa.schema([pa.field("event", pa.string())]))
        client.describe_body = describe_body

        @contextlib.asynccontextmanager
        async def fake_get_client(**kwargs: Any) -> AsyncIterator[_EmptyArrowClient]:
            yield client

        # selecting a column on top of an asterisk that already includes it, which the resolver
        # allows through where an explicit `x AS a, y AS a` is refused as a redefined alias
        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client",
                fake_get_client,
            ),
            pytest.raises(DuplicateOutputColumnError) as error,
        ):
            _ = [batch async for batch in hogql_table("SELECT *, event FROM events", ateam, LOGGER.bind())]

        assert error.value.duplicates == expected_duplicates
        for name in expected_duplicates:
            assert f'"{name}"' in str(error.value)
        assert client.arrow_query_calls == 0
        # a broken saved query is the customer's to fix, so the refusal must not reach error tracking
        assert isinstance(error.value, NonReportableError)

    # ClickHouse keeps the qualifier on the bare column because its plain name is taken, while HogQL
    # names both columns `event`
    @pytest.mark.parametrize(
        ("query", "expected_columns"),
        [
            pytest.param(
                "SELECT a.event, a.timestamp, a.event AS event FROM events AS a",
                ["a.event", "timestamp", "event"],
                id="type-the-wrapper-converts",
            ),
            pytest.param(
                "SELECT a.event, a.distinct_id, a.event AS event FROM events AS a",
                ["a.event", "distinct_id", "event"],
                id="type-the-wrapper-leaves-alone",
            ),
        ],
    )
    # an incremental run re-selects the model's output through its guard, which must keep every column
    @pytest.mark.parametrize(
        "window",
        [
            pytest.param(None, id="full-run"),
            pytest.param(IncrementalWindow(incremental_key="event", since=""), id="incremental-run"),
        ],
    )
    async def test_a_qualified_column_repeated_under_its_own_name_materializes_as_described(
        self,
        ateam: Team,
        clickhouse_client: ClickHouseClient,
        query: str,
        expected_columns: list[str],
        window: IncrementalWindow | None,
    ) -> None:
        events, _, _ = await generate_test_events_in_clickhouse(
            client=clickhouse_client,
            team_id=ateam.pk,
            start_time=dt.datetime(2024, 1, 1, tzinfo=dt.UTC),
            end_time=dt.datetime(2024, 1, 2, tzinfo=dt.UTC),
            count=2,
            count_outside_range=0,
            count_other_team=0,
            table="sharded_events",
        )

        @contextlib.asynccontextmanager
        async def get_test_client(**kwargs: object) -> AsyncIterator[ClickHouseClient]:
            yield clickhouse_client

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", get_test_client
        ):
            batches = [batch async for batch in hogql_table(query, ateam, LOGGER.bind(), window=window)]

        assert [name for name, _ in batches[0][1]] == expected_columns
        assert all(table.schema.names == expected_columns for table, _ in batches)
        rows = [row for table, _ in batches for row in table.to_pylist()]
        assert len(rows) == len(events)
        assert all(row["a.event"] == row["event"] for row in rows)

    @pytest.mark.parametrize(
        ("query", "expected_columns", "expected_row_count"),
        [
            # the pinned aliases sit next to the filter and the sort, so a wrong name would redirect them
            pytest.param(
                "SELECT a.event, b.event, a.timestamp FROM events AS a JOIN events AS b ON a.team_id = b.team_id "
                "WHERE b.event = 'test-1' ORDER BY a.timestamp, a.event",
                ["a.event", "event", "timestamp"],
                4,
                id="join-filtered-on-a-pinned-column",
            ),
            # the array join already defines `n`, so pinning must not alias it a second time
            pytest.param(
                "SELECT n, timestamp FROM events ARRAY JOIN [1, 2] AS n ORDER BY timestamp, n",
                ["n", "timestamp"],
                8,
                id="array-join-alias-selected-by-name",
            ),
        ],
    )
    async def test_materializes_the_rows_the_sql_editor_returns(
        self,
        ateam: Team,
        clickhouse_client: ClickHouseClient,
        query: str,
        expected_columns: list[str],
        expected_row_count: int,
    ) -> None:
        await generate_test_events_in_clickhouse(
            client=clickhouse_client,
            team_id=ateam.pk,
            start_time=dt.datetime(2024, 1, 1, tzinfo=dt.UTC),
            end_time=dt.datetime(2024, 1, 2, tzinfo=dt.UTC),
            count=4,
            count_outside_range=0,
            count_other_team=0,
            table="sharded_events",
        )

        @contextlib.asynccontextmanager
        async def get_test_client(**kwargs: object) -> AsyncIterator[ClickHouseClient]:
            yield clickhouse_client

        with unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client", get_test_client
        ):
            batches = [batch async for batch in hogql_table(query, ateam, LOGGER.bind())]
        editor = await database_sync_to_async(execute_hogql_query)(query, ateam)

        assert [name for name, _ in batches[0][1]] == expected_columns
        materialized = [tuple(row.values()) for table, _ in batches for row in table.to_pylist()]
        assert materialized == [tuple(row) for row in editor.results]
        assert len(materialized) == expected_row_count


class TestHogqlTableCustomerQueryErrors:
    async def test_a_query_selecting_a_missing_column_fails_without_retry_or_report(self, ateam: Team) -> None:
        with pytest.raises(HogQLModelQueryError) as error:
            _ = [
                batch
                async for batch in hogql_table("SELECT column_that_does_not_exist FROM events", ateam, LOGGER.bind())
            ]

        assert isinstance(error.value, NonReportableError)
        assert type(error.value).__name__ in NON_RETRYABLE_ERRORS
        assert str(error.value) == str(error.value.__cause__)
        assert "column_that_does_not_exist" in str(error.value)


class _SlowDescribeClient(_EmptyArrowClient):
    describe_body = b"ts\tDateTime\n"

    def __init__(self, schema: pa.Schema, describe_seconds: float):
        super().__init__(schema)
        self.describe_seconds = describe_seconds

    @contextlib.asynccontextmanager
    async def apost_query(
        self,
        query: str,
        *data: Any,
        query_parameters: dict[str, Any] | None = None,
        query_id: str | None = None,
        settings: dict[str, str] | None = None,
        external_tables: list[Any] | None = None,
    ) -> AsyncIterator[Any]:
        await asyncio.sleep(self.describe_seconds)
        async with super().apost_query(
            query,
            *data,
            query_parameters=query_parameters,
            query_id=query_id,
            settings=settings,
            external_tables=external_tables,
        ) as response:
            yield response


class TestHogqlTableResolutionDeadline:
    async def test_slow_describe_does_not_exhaust_the_resolution_deadline(self, ateam):
        # regression: a DateTime column sends hogql_table back through prepare_ast_for_printing to
        # wrap the select in toTimeZone. That second pass used to share the first pass's deadline
        # anchor, so a DESCRIBE slower than the deadline made it raise ResolutionTimeoutError.
        deadline_seconds = 1.0
        client = _SlowDescribeClient(
            pa.schema([pa.field("ts", pa.timestamp("us"))]), describe_seconds=deadline_seconds + 0.2
        )

        @contextlib.asynccontextmanager
        async def fake_get_client(**kwargs: Any) -> AsyncIterator[_SlowDescribeClient]:
            yield client

        def short_deadline_factory(view_name: str | None, **kwargs: Any) -> ResolverFactory:
            return bounded_resolver_factory_for_view(view_name, **{**kwargs, "deadline_seconds": deadline_seconds})

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.get_clickhouse_client",
                fake_get_client,
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.bounded_resolver_factory_for_view",
                short_deadline_factory,
            ),
        ):
            batches = [batch async for batch in hogql_table("SELECT now() AS ts", ateam, LOGGER.bind())]

        assert [name for name, _ in batches[0][1]] == ["ts"]

    async def test_an_exhausted_resolution_deadline_stays_retryable(self, ateam):
        def expired_deadline_factory(view_name: str | None, **kwargs: Any) -> ResolverFactory:
            return bounded_resolver_factory_for_view(view_name, **{**kwargs, "deadline_seconds": -1.0})

        with (
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.bounded_resolver_factory_for_view",
                expired_deadline_factory,
            ),
            pytest.raises(ResolutionTimeoutError),
        ):
            _ = [batch async for batch in hogql_table("SELECT 1 AS one", ateam, LOGGER.bind())]


class TestMaterializeViewStagesPersonPropertyRows:
    """A view feeding a warehouse property stages its projected rows as it writes, so the post-run sync
    reads only this run's rows instead of the whole table."""

    @staticmethod
    def _hogql_table(*args, **kwargs):
        del args, kwargs
        data = cast(
            Collection[pa.Array],
            [pa.array(["a", "b"], type=pa.string()), pa.array(["pro", "free"], type=pa.string())],
        )
        batch = pa.RecordBatch.from_arrays(data, names=["distinct_id", "plan"])

        async def async_generator():
            yield batch, [("distinct_id", "String"), ("plan", "String")]

        return async_generator()

    @contextlib.contextmanager
    def _env(self, bucket_name, projection):
        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_BUCKET=bucket_name,
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
                USE_LOCAL_SETUP=True,
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", self._hogql_table
            ),
            unittest.mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports."
                "pipelines.core.person_property_row_sink.person_property_projection_for",
                return_value=projection,
            ),
        ):
            yield

    async def test_stages_projected_columns_and_flags_the_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, adag, bucket_name, minio_client
    ):
        projection = [PersonPropertySourceProjection(key_column="distinct_id", columns=frozenset({"distinct_id"}))]
        inputs = MaterializeViewInputs(
            team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)
        )
        with self._env(bucket_name, projection):
            result = await activity_environment.run(materialize_view_activity, inputs)
            # Resolved inside the overridden settings, so it names the same bucket the sink wrote to.
            prefix = person_property_job_staged_prefix(ateam.pk, saved_query_binding(asaved_query.id), str(ajob.id))

        # The workflow gates the person-property child on this field.
        assert result.person_property_sync_enabled is True
        assert result.person_property_complete_table_read is True

        listing = await minio_client.list_objects_v2(Bucket=bucket_name, Prefix=prefix.removeprefix(f"{bucket_name}/"))
        keys = [obj["Key"] for obj in listing.get("Contents", [])]
        assert len(keys) == 1, f"expected one staged chunk under {prefix}, got {keys}"

        staged = await minio_client.get_object(Bucket=bucket_name, Key=keys[0])
        table = pq.read_table(BytesIO(await staged["Body"].read()))
        # Only the projected columns leave the pipeline — "plan" isn't mapped by this projection.
        assert table.column_names == ["distinct_id"]
        assert table.column("distinct_id").to_pylist() == ["a", "b"]

    @pytest.mark.parametrize("failing_method", ["clear", "stage_chunk"])
    async def test_staging_failure_marks_the_full_read_incomplete(
        self, activity_environment, ateam, anode, asaved_query, ajob, adag, bucket_name, failing_method: str
    ) -> None:
        projection = [PersonPropertySourceProjection(key_column="distinct_id", columns=frozenset({"distinct_id"}))]
        inputs = MaterializeViewInputs(
            team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)
        )
        with (
            self._env(bucket_name, projection),
            unittest.mock.patch(
                f"products.data_modeling.backend.temporal.activities.materialize_view."
                f"PersonPropertyRowSink.{failing_method}",
                new=unittest.mock.AsyncMock(side_effect=RuntimeError("staging failed")),
            ),
        ):
            result = await activity_environment.run(materialize_view_activity, inputs)

        assert result.person_property_sync_enabled is True
        assert result.person_property_complete_table_read is False

    async def test_unmapped_view_stages_nothing_and_leaves_the_flag_off(
        self, activity_environment, ateam, anode, ajob, adag, bucket_name, minio_client
    ):
        # The gate is what keeps an unmapped view (the vast majority) from paying for staging at all.
        inputs = MaterializeViewInputs(
            team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)
        )
        with self._env(bucket_name, None):
            result = await activity_environment.run(materialize_view_activity, inputs)

        assert result.person_property_sync_enabled is False
        assert result.person_property_complete_table_read is False
        listing = await minio_client.list_objects_v2(Bucket=bucket_name, Prefix="person_property_sync/")
        assert listing.get("Contents", []) == []


class TestMaterializeViewStagesAccountPropertyRows:
    @staticmethod
    def _hogql_table(*args, **kwargs):
        del args, kwargs
        data = cast(
            Collection[pa.Array],
            [pa.array(["org-1", "org-2"], type=pa.string()), pa.array([100.0, 200.0], type=pa.float64())],
        )
        batch = pa.RecordBatch.from_arrays(data, names=["organization_id", "mrr"])

        async def async_generator():
            yield batch, [("organization_id", "String"), ("mrr", "Float64")]

        return async_generator()

    async def test_exposes_account_delta_snapshot_without_staging_inside_materialization(
        self, activity_environment, ateam, anode, asaved_query, ajob, adag, bucket_name, minio_client
    ) -> None:
        projection = [
            AccountPropertySourceProjection(
                key_column="organization_id",
                columns=frozenset({"organization_id", "mrr"}),
            )
        ]
        inputs = MaterializeViewInputs(
            team_id=ateam.pk,
            dag_id=str(adag.id),
            node_id=str(anode.id),
            job_id=str(ajob.id),
        )
        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_BUCKET=bucket_name,
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
                USE_LOCAL_SETUP=True,
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table",
                self._hogql_table,
            ),
            unittest.mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports."
                "pipelines.core.account_property_row_sink.account_property_projection_for",
                return_value=projection,
            ),
        ):
            result = await activity_environment.run(materialize_view_activity, inputs)
            prefix = account_property_job_staged_prefix(
                ateam.pk,
                saved_query_binding(asaved_query.id),
                str(ajob.id),
            )
            listing_before_staging = await minio_client.list_objects_v2(
                Bucket=bucket_name,
                Prefix=prefix.removeprefix(f"{bucket_name}/"),
            )
            assert result.delta_version is not None
            activity_environment.info = replace(activity_environment.info, workflow_run_id=str(uuid4()))
            staged = await activity_environment.run(
                stage_warehouse_account_property_files_activity,
                StageAccountPropertySyncInput(
                    team_id=ateam.pk,
                    saved_query_id=str(asaved_query.id),
                    job_id=str(ajob.id),
                    table_uri=result.table_uri,
                    delta_version=result.delta_version,
                ),
            )
            listing_after_staging = await minio_client.list_objects_v2(
                Bucket=bucket_name,
                Prefix=prefix.removeprefix(f"{bucket_name}/"),
            )

        assert result.account_property_sync_enabled is True
        assert listing_before_staging.get("Contents", []) == []
        assert staged is True
        keys = [obj["Key"] for obj in listing_after_staging.get("Contents", [])]
        assert len(keys) == 1
        staged_object = await minio_client.get_object(Bucket=bucket_name, Key=keys[0])
        table = pq.read_table(BytesIO(await staged_object["Body"].read()))
        assert table.column_names == ["mrr", "organization_id"]

    async def test_a_rust_panic_while_reading_the_snapshot_turns_account_sync_off(
        self, activity_environment, ateam, anode, ajob, adag, bucket_name
    ) -> None:
        projection = [
            AccountPropertySourceProjection(key_column="organization_id", columns=frozenset({"organization_id", "mrr"}))
        ]
        panic = _rust_panic()
        inputs = MaterializeViewInputs(
            team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)
        )
        with (
            override_settings(
                BUCKET_URL=f"s3://{bucket_name}",
                DATAWAREHOUSE_BUCKET=bucket_name,
                DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
                USE_LOCAL_SETUP=True,
            ),
            unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table",
                self._hogql_table,
            ),
            unittest.mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports."
                "pipelines.core.account_property_row_sink.account_property_projection_for",
                return_value=projection,
            ),
            unittest.mock.patch.object(deltalake.DeltaTable, "version", side_effect=panic),
        ):
            result = await activity_environment.run(materialize_view_activity, inputs)

        assert result.row_count == 2
        assert result.account_property_sync_enabled is False
        assert result.delta_version is None


class TestAwsStorageOptions:
    @override_settings(
        USE_LOCAL_SETUP=False,
        BUCKET_URL="s3://posthog-s3-datawarehouse-us-east-1/dlt",
        DATA_WAREHOUSE_S3_REGION="us-east-1",
    )
    def test_deployed_options_keep_warehouse_bucket_traffic_off_the_egress_proxy(self) -> None:
        with (
            unittest.mock.patch("products.data_modeling.backend.temporal.activities.materialize_view.TEST", False),
            unittest.mock.patch.dict(
                "os.environ", {"HTTPS_PROXY": "http://egress-proxy.svc.cluster.local:4750/", "NO_PROXY": ""}
            ),
        ):
            options = get_aws_storage_options()

        assert options["proxy_excludes"] == "posthog-s3-datawarehouse-us-east-1.s3.us-east-1.amazonaws.com"
        assert options["AWS_S3_ADDRESSING_STYLE"] == "virtual"
        assert options["AWS_S3_ALLOW_UNSAFE_RENAME"] == "true"
