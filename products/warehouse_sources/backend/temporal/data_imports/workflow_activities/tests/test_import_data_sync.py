import uuid
import asyncio
import functools
import threading
import contextlib
import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
import time_machine
from posthog.test.base import BaseTest
from unittest import mock

from django.db import InterfaceError, InternalError, OperationalError
from django.test import override_settings

import redis.exceptions as redis_exceptions
import deltalake.exceptions
from jsonpath_ng.exceptions import JsonPathParserError
from parameterized import parameterized
from requests.exceptions import HTTPError, ProxyError
from temporalio.exceptions import ApplicationError

from posthog.credentials_service.errors import (
    CredentialsServiceUnreachableError,
    SecretInRecoveryError,
    SecretMissingError,
)
from posthog.temporal.common.errors import NonReportableError
from posthog.temporal.common.shutdown import WorkerShuttingDownError

from products.warehouse_sources.backend.models.external_data_destination import ExternalDataDestination
from products.warehouse_sources.backend.models.external_data_destination_delivery import ExternalDataDestinationDelivery
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    WORKER_RESTART_ERROR_MESSAGE,
    ExternalDataSchema,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.ssh_tunnel import (
    SSH_GATEWAY_CLOSED_BEFORE_BANNER_ERROR,
    SSHGatewayClosedBeforeBannerError,
)
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.self_managed_access import ADOPTION_ACCESS_ERROR
from products.warehouse_sources.backend.temporal.data_imports import run_control as run_control_module
from products.warehouse_sources.backend.temporal.data_imports.external_data_job import (
    IMPORT_NON_RETRYABLE_ERROR_TYPES,
    NEW_TABLE_NOT_READY_MESSAGE,
    Any_Source_Errors,
    _transient_error_message,
)
from products.warehouse_sources.backend.temporal.data_imports.incremental_history import (
    IncrementalHistoryUnavailableError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.extract import KeptTableCorruptError
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.preemption import PreemptionConfig
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.ride_out import (
    DurableProgress,
    RideOutConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core import repartition_controller
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    SchemaColumnTypeChangedException,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.test.test_delta_errors import (
    OWN_BUCKET,
    OWN_BUCKET_LIST_FORBIDDEN,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import build_table_name
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline import PipelineV3
from products.warehouse_sources.backend.temporal.data_imports.retry_limits import PROGRESSLESS_RESUMABLE_ATTEMPTS
from products.warehouse_sources.backend.temporal.data_imports.run_control import (
    EventShutdownMonitor,
    RunControl,
    no_heartbeat,
    temporal_run_control,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ResumableSource,
    SimpleSource,
    SourceExtractionNotImplementedError,
    error_message_matches,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.http.retry_policy import RetryableHTTPError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import TemporaryHostResolutionError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.auth import (
    OAUTH2_PERMANENT_ERROR_MARKER,
    OAuth2AuthRequestError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.rest_client import (
    RESTClientNonRetryableError,
    RESTClientRetryableError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import (
    UNKNOWN_RESOURCE_PREFIX,
    UnknownResourceError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.util import (
    NonRetryableException,
    PostHogInternalDatabaseError,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities import import_data_sync as module
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.import_data_sync import (
    ImportDataActivityInputs,
    _resolve_reset_pipeline,
    import_data_activity_sync,
)
from products.warehouse_sources.backend.types import DataWarehouseTableFormat, IncrementalFieldType


def _event_control(event: asyncio.Event | None = None, *, attempt: int = 1) -> RunControl:
    """The control a run outside a Temporal activity gets: no heartbeat, shutdown from an event."""
    return RunControl(
        heartbeat=no_heartbeat,
        shutdown_monitor=EventShutdownMonitor(
            event if event is not None else asyncio.Event(),
            activity_id="job-1",
            activity_type="sync.extract",
            task_queue="warehouse-extract",
            attempt=attempt,
            workflow_id="wf-1",
            workflow_type="external-data-job",
        ),
        attempt=attempt,
        workflow_id="wf-1",
        workflow_run_id="job-1",
        verify_v3_lock=False,
    )


def _temporal_control(*, attempt: int) -> RunControl:
    """The activity's own control, with its attempt read from a stubbed activity context."""
    with mock.patch.object(run_control_module, "current_import_attempt", return_value=attempt):
        control = temporal_run_control()
    # The Temporal heartbeater needs a real activity to enter.
    return dataclasses.replace(control, heartbeat=no_heartbeat)


class _FakeAsyncCM:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _passthrough(fn, *, executor=None):
    """Stand-in for database_sync_to_async_pool that honors an explicitly selected executor."""

    async def _inner(*args, **kwargs):
        if executor is None:
            return fn(*args, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(executor, functools.partial(fn, *args, **kwargs))

    return _inner


def _without_oauth_fields(source_mock: Any) -> None:
    # The store asks the source class where its OAuth pointer is. A MagicMock answer is not an integration id.
    if isinstance(source_mock, mock.Mock):
        source_mock.in_use_oauth_slot.return_value = None
        source_mock.in_use_oauth_pointer.return_value = None


@contextlib.contextmanager
def _patched_activity(source_mock, model=None, schema=None):
    """Patch out every dependency import_data_activity_sync touches before source setup."""
    _without_oauth_fields(source_mock)
    if model is None:
        model = mock.MagicMock()
        model.pipeline_version = ExternalDataJob.PipelineVersion.V3
        model.pipeline.source_type = "MongoDB"
        model.pipeline.job_inputs = {}
        # The source has no credentials row, so the store reads `job_inputs` as stored.
        model.pipeline.credentials_integration_id = None
        model.folder_path = mock.Mock(return_value="dataset")

    if schema is None:
        schema = mock.MagicMock()
        schema.sync_type = ExternalDataSchema.SyncType.FULL_REFRESH
        schema.should_use_incremental_field = False
        schema.row_filters = None
        schema.delta_revive_required = None
        schema.keeps_history = False

    with (
        mock.patch.object(module, "tag_queries"),
        mock.patch.object(module, "report_heartbeat_timeout"),
        mock.patch.object(module, "temporal_run_control", return_value=_event_control()),
        mock.patch.object(module, "setup_row_tracking", new=mock.AsyncMock()),
        mock.patch.object(module, "_get_external_data_job", new=mock.AsyncMock(return_value=model)),
        mock.patch.object(module, "_get_external_data_schema", new=mock.AsyncMock(return_value=schema)),
        mock.patch.object(module, "known_source_key", return_value="MongoDB"),
        mock.patch.object(module, "bind_job_context"),
        mock.patch.object(module, "trim_source_job_inputs", new=mock.AsyncMock()),
        mock.patch.object(module, "database_sync_to_async_pool", new=_passthrough),
        mock.patch.object(module.SourceRegistry, "is_registered", return_value=True),
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source_mock),
        mock.patch.object(module, "handle_non_retryable_error", new=mock.AsyncMock()) as handle_mock,
    ):
        yield handle_mock


def _make_source(error: Exception, non_retryable: dict[str, str | None]):
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.get_non_retryable_errors.return_value = non_retryable
    source.get_required_parent_schemas.return_value = []
    source.source_for_pipeline.side_effect = error
    return source


def _inputs() -> ImportDataActivityInputs:
    return ImportDataActivityInputs(
        team_id=1,
        schema_id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        run_id=str(uuid.uuid4()),
        reset_pipeline=True,
    )


class TestGetModelsPrefetchesSource(BaseTest):
    def test_folder_path_needs_no_query_after_load(self) -> None:
        # folder_path() reads schema.source.source_type. If _get_models stops prefetching
        # schema__source, that read fires a lazy SELECT later in the run, on a pooled app-DB
        # connection the transaction pooler can drop mid-sync — surfacing as a spurious
        # OperationalError/DNS failure far from where the real query would have been.
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=self.team, source_type="Stripe"
        )
        schema = ExternalDataSchema.objects.create(name="Invoice", team=self.team, source=source, sync_type_config={})
        job = ExternalDataJob.objects.create(
            team=self.team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING
        )

        # Call the undecorated sync loader directly so the query capture runs on this thread.
        # `.func` is the wrapped sync callable on database_sync_to_async_pool's DatabaseSyncToAsync
        # (asgiref); it isn't on the decorator's static type, hence the cast.
        models = cast(Any, module._get_models).func(str(job.id))

        with self.assertNumQueries(0):
            models.job.folder_path()


_INCREMENTAL = ExternalDataSchema.SyncType.INCREMENTAL
_CDC = ExternalDataSchema.SyncType.CDC
_PIPELINE_V3 = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline"


class TestGetModelsRelinksAnOrphanedTable(BaseTest):
    def _first_ever_sync_stamp(self, models: module.ImportJobModels, *, reset_pipeline: bool) -> bool:
        # The flag the producer stamps on every queued batch: True makes the loader overwrite on batch 0.
        resource = mock.MagicMock(
            primary_keys=["id"],
            partition_count=None,
            partition_size=None,
            partition_keys=None,
            partition_format=None,
            partition_mode=None,
            cdc_write_mode=None,
            lanes=None,
            webhook_only=False,
            chunk_size=None,
            chunk_size_bytes=None,
        )
        resource.name = "orders"
        with (
            mock.patch(f"{_PIPELINE_V3}.current_import_attempt", return_value=1),
            mock.patch(f"{_PIPELINE_V3}.current_workflow_id", return_value="wf-1"),
            mock.patch(f"{_PIPELINE_V3}.current_workflow_run_id", return_value="wfrun-1"),
            mock.patch(f"{_PIPELINE_V3}.S3BatchWriter"),
            mock.patch(f"{_PIPELINE_V3}.DeltaTableRef"),
            mock.patch(f"{_PIPELINE_V3}.build_pipeline_sinks"),
            mock.patch(f"{_PIPELINE_V3}.PostgresProducer") as producer_cls,
        ):
            PipelineV3(
                source_response=resource,
                logger=mock.MagicMock(),
                job_id=str(models.job.id),
                reset_pipeline=reset_pipeline,
                shutdown_monitor=mock.MagicMock(),
                resumable_source_manager=None,
                models=models,
            )
        return producer_cls.call_args.kwargs["is_first_ever_sync"]

    @parameterized.expand(
        [
            # (case, sync_type, sync_type_config, reset_pipeline, expected_table, expected_first_ever_sync)
            ("linked_table_is_kept", _INCREMENTAL, {}, False, "linked", False),
            ("orphan_is_relinked", _INCREMENTAL, {}, False, "orphan", False),
            ("no_table_is_a_first_sync", _INCREMENTAL, {}, False, None, True),
            # A cdc_only schema writes its `_cdc` companion, so the consolidated table is not its own.
            ("cdc_only_schema_is_not_relinked", _CDC, {"cdc_table_mode": "cdc_only"}, False, None, True),
            # A reset of a relinked schema is a reset of a linked table: the Delta delete in
            # `handle_reset_or_full_refresh` makes the run rebuild (see TestTableRebuildAcrossAttempts).
            ("reset_relinks_and_leaves_the_rebuild_to_the_delete", _INCREMENTAL, {}, True, "orphan", False),
        ]
    )
    def test_relinks_an_orphan_before_the_pipeline_decides_on_a_first_sync(
        self,
        case: str,
        sync_type: str,
        sync_type_config: dict[str, Any],
        reset_pipeline: bool,
        expected_table: str | None,
        expected_first_ever_sync: bool,
    ) -> None:
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=self.team, source_type="Postgres"
        )
        schema = ExternalDataSchema.objects.create(
            name="orders",
            team=self.team,
            source=source,
            sync_type=sync_type,
            sync_type_config={"incremental_field": "updated_at", **sync_type_config},
        )
        tables: dict[str, DataWarehouseTable] = {}
        if case != "no_table_is_a_first_sync":
            tables["orphan"] = DataWarehouseTable.objects.create(
                name=build_table_name(source, "orders"),
                format=DataWarehouseTableFormat.DeltaS3Wrapper,
                url_pattern="s3://bucket/orders/*.parquet",
                team=self.team,
                external_data_source=source,
                row_count=1000,
            )
        if case == "linked_table_is_kept":
            tables["linked"] = tables.pop("orphan")
            schema.table = tables["linked"]
            schema.save()
        job = ExternalDataJob.objects.create(
            team=self.team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING
        )

        models = cast(Any, module._get_models).func(str(job.id))

        expected = tables[expected_table] if expected_table else None
        assert models.table == expected
        assert models.schema.table == expected
        schema.refresh_from_db()
        assert schema.table == expected
        assert self._first_ever_sync_stamp(models, reset_pipeline=reset_pipeline) is expected_first_ever_sync


class TestSchemaSyncHistory(BaseTest):
    @parameterized.expand(
        [
            (ExternalDataJob.Status.COMPLETED, True, True, True),
            (ExternalDataJob.Status.FAILED, True, True, False),
            (ExternalDataJob.Status.RUNNING, True, True, False),
            (ExternalDataJob.Status.COMPLETED, False, True, False),
            (ExternalDataJob.Status.COMPLETED, True, False, False),
        ]
    )
    def test_only_a_completed_job_for_this_team_and_schema_counts(
        self, status: str, same_schema: bool, same_team: bool, expected: bool
    ) -> None:
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=self.team, source_type="Gladly"
        )
        schema = ExternalDataSchema.objects.create(name="contact_timestamps", team=self.team, source=source)
        ExternalDataJob.objects.create(team=self.team, pipeline=source, schema=schema, status=status)

        has_completed_job = cast(Any, module._has_completed_schema_job).func(
            schema.id if same_schema else uuid.uuid4(), self.team.pk if same_team else self.team.pk + 1
        )

        assert has_completed_job is expected


class TestJobToContinue(BaseTest):
    @parameterized.expand(
        [
            (
                "worker_restarts",
                ExternalDataJob.Status.FAILED,
                WORKER_RESTART_ERROR_MESSAGE,
                "webhook",
                "webhook",
                True,
            ),
            ("user_cancel", ExternalDataJob.Status.FAILED, "Sync cancelled by user", "webhook", "webhook", False),
            ("source_error", ExternalDataJob.Status.FAILED, "401 Unauthorized", "webhook", "webhook", False),
            ("completed", ExternalDataJob.Status.COMPLETED, None, "webhook", "webhook", False),
            (
                "sync_type_changed",
                ExternalDataJob.Status.FAILED,
                WORKER_RESTART_ERROR_MESSAGE,
                "incremental",
                "webhook",
                False,
            ),
            (
                "full_refresh",
                ExternalDataJob.Status.FAILED,
                WORKER_RESTART_ERROR_MESSAGE,
                "full_refresh",
                "full_refresh",
                False,
            ),
        ]
    )
    def test_only_a_job_stopped_by_worker_restarts_hands_its_cursor_to_the_next_job(
        self, _name: str, status: str, latest_error: str | None, previous_sync_type: str, sync_type: str, expected: bool
    ) -> None:
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=self.team, source_type="Stripe"
        )
        schema = ExternalDataSchema.objects.create(name="Charge", team=self.team, source=source, sync_type=sync_type)
        previous = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=status,
            latest_error=latest_error,
            schema_snapshot={"sync_type": previous_sync_type},
        )
        job = ExternalDataJob.objects.create(
            team=self.team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING
        )
        ExternalDataJob.objects.filter(id=previous.id).update(created_at=job.created_at - timedelta(minutes=1))

        jobs_to_continue = cast(Any, module._jobs_to_continue).func(job, schema)

        assert [continued.id for continued in jobs_to_continue] == ([previous.id] if expected else [])

    def test_the_chain_stops_at_the_first_job_that_worker_restarts_did_not_stop(self) -> None:
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=self.team, source_type="Stripe"
        )
        schema = ExternalDataSchema.objects.create(name="Charge", team=self.team, source=source, sync_type="webhook")

        def stopped() -> ExternalDataJob:
            return ExternalDataJob.objects.create(
                team=self.team,
                pipeline=source,
                schema=schema,
                status=ExternalDataJob.Status.FAILED,
                latest_error=WORKER_RESTART_ERROR_MESSAGE,
                schema_snapshot={"sync_type": "webhook"},
            )

        before_completed = stopped()
        completed = ExternalDataJob.objects.create(
            team=self.team, pipeline=source, schema=schema, status=ExternalDataJob.Status.COMPLETED
        )
        older, newer = stopped(), stopped()
        job = ExternalDataJob.objects.create(
            team=self.team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING
        )
        for minutes, previous in enumerate([newer, older, completed, before_completed], start=1):
            ExternalDataJob.objects.filter(id=previous.id).update(
                created_at=job.created_at - timedelta(minutes=minutes)
            )

        jobs_to_continue = cast(Any, module._jobs_to_continue).func(job, schema)

        assert [continued.id for continued in jobs_to_continue] == [newer.id, older.id]

    def test_the_continuing_job_bills_the_usage_of_the_job_it_continues_once(self) -> None:
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=self.team, source_type="Stripe"
        )
        schema = ExternalDataSchema.objects.create(name="Charge", team=self.team, source=source, sync_type="webhook")
        stopped = ExternalDataJob.objects.create(
            team=self.team, pipeline=source, schema=schema, status=ExternalDataJob.Status.FAILED, rows_synced=500
        )
        job = ExternalDataJob.objects.create(
            team=self.team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING, rows_synced=0
        )
        destination = ExternalDataDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, type=ExternalDataDestination.Type.SNOWFLAKE, name="snowflake"
        )
        ExternalDataDestinationDelivery.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            job=stopped,
            destination=destination,
            run_uuid="run-a1",
            batch_index=0,
            rows_written=500,
            bytes_exported=2048,
        )

        cast(Any, module._carry_billable_usage).func(job, stopped)
        cast(Any, module._carry_billable_usage).func(job, stopped)

        job.refresh_from_db()
        assert job.rows_synced == 500
        billed_jobs = ExternalDataDestinationDelivery.objects.for_team(self.team.pk).values_list("job_id", flat=True)
        assert list(billed_jobs) == [job.id]


@pytest.mark.asyncio
async def test_non_retryable_setup_error_routes_through_handler():
    # A MongoDB mongodb+srv:// URI resolves DNS in the MongoClient constructor, so a deleted
    # cluster hostname raises during source setup (source_for_pipeline), before the run phase.
    error = Exception("The DNS query name does not exist: _mongodb._tcp.cluster0.example.mongodb.net.")
    source = _make_source(error, {"The DNS query name does not exist": None})

    with _patched_activity(source) as handle_mock:
        # handle_non_retryable_error always raises (re-raises the error, or NonRetryableException
        # once retries are exhausted) — mirror that so the activity doesn't fall through to _run.
        handle_mock.side_effect = NonRetryableException()
        with pytest.raises(NonRetryableException):
            await import_data_activity_sync(_inputs())

    handle_mock.assert_awaited_once()
    assert handle_mock.await_args.args[5] is error


@pytest.mark.asyncio
async def test_retryable_setup_error_is_reraised():
    error = Exception("connection reset by peer")
    source = _make_source(error, {"The DNS query name does not exist": None})

    with _patched_activity(source) as handle_mock:
        with pytest.raises(Exception, match="connection reset by peer"):
            await import_data_activity_sync(_inputs())

    handle_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_unimplemented_source_extraction_is_retryable_and_unreported():
    # A scaffolded source is only connectable once its implementation ships, so a worker that
    # still holds the base stub is running the build from before that release. The next retry
    # lands on a caught-up worker, so the run must stay retryable, must not disable the schema,
    # and must not mint an error-tracking issue for a rollout window.
    error = SourceExtractionNotImplementedError("DepotSource does not implement source_for_pipeline")
    source = _make_source(error, {})

    with _patched_activity(source) as handle_mock:
        with pytest.raises(NonReportableError) as exc_info:
            await import_data_activity_sync(_inputs())

    assert exc_info.value.__cause__ is error
    assert str(exc_info.value) == module.SOURCE_ROLLOUT_IN_PROGRESS_MESSAGE
    handle_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_plain_not_implemented_error_from_a_source_is_still_reported():
    # Source implementations raise NotImplementedError for real defects — an unbound resolve param
    # in a REST manifest, or the Postgres guard against building a pipeline off the base template.
    # Only the base stub means "this build is behind", so a plain one must still escape raw.
    error = NotImplementedError("Resource orders defines resolve params that are not bound in path")
    source = _make_source(error, {})

    with _patched_activity(source) as handle_mock:
        with pytest.raises(NotImplementedError) as exc_info:
            await import_data_activity_sync(_inputs())

    assert exc_info.value is error
    handle_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_unparseable_config_routes_through_handler():
    # A corrupt / double-encoded stored config makes parse_config raise deterministically before
    # source setup. It must be treated as non-retryable instead of crash-looping on every attempt.
    error = ValueError("invalid literal for int() with base 10: 'not-an-int'")
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.side_effect = error
    source.get_non_retryable_errors.return_value = {}

    with _patched_activity(source) as handle_mock:
        handle_mock.side_effect = NonRetryableException()
        with pytest.raises(NonRetryableException):
            await import_data_activity_sync(_inputs())

    handle_mock.assert_awaited_once()
    assert handle_mock.await_args.args[5] is error
    source.source_for_pipeline.assert_not_called()


@pytest.mark.asyncio
async def test_schema_deleted_mid_sync_routes_through_handler():
    # The schema can be deleted (or soft-deleted) between the job being created and this
    # activity's mid-run re-fetch of it, e.g. a user removes the table while its sync is in
    # flight. Every retry re-reads the same gone row, so it must be treated as non-retryable
    # instead of crash-looping on every attempt.
    error = ExternalDataSchema.DoesNotExist("ExternalDataSchema matching query does not exist.")
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}

    with (
        _patched_activity(source) as handle_mock,
        mock.patch.object(module, "_get_external_data_schema", new=mock.AsyncMock(side_effect=error)),
    ):
        handle_mock.side_effect = NonRetryableException()
        with pytest.raises(NonRetryableException):
            await import_data_activity_sync(_inputs())

    handle_mock.assert_awaited_once()
    assert handle_mock.await_args.args[5] is error
    source.parse_config.assert_not_called()


@pytest.mark.asyncio
async def test_a_refused_self_managed_adoption_stops_the_run_before_extraction():
    message = f"{ADOPTION_ACCESS_ERROR} 'orders', because the access rules of the table or of its source changed"
    source = _make_source(AssertionError("must not extract"), {})

    with (
        _patched_activity(source) as handle_mock,
        mock.patch.object(module, "self_managed_adoption_error", return_value=message),
    ):
        with pytest.raises(NonRetryableException, match="access rules of the table") as exc_info:
            await import_data_activity_sync(_inputs())

    source.parse_config.assert_not_called()
    source.source_for_pipeline.assert_not_called()
    handle_mock.assert_not_awaited()
    # Temporal doesn't retry the activity, and the job's finalizer pauses the schema with the message.
    assert type(exc_info.value).__name__ in IMPORT_NON_RETRYABLE_ERROR_TYPES
    assert error_message_matches(str(exc_info.value), Any_Source_Errors.keys())
    assert Any_Source_Errors[ADOPTION_ACCESS_ERROR] is None
    # The workflow records `e.cause.cause` as the job's error, so the refusal must be the cause.
    assert str(exc_info.value.__cause__) == message


@pytest.mark.asyncio
async def test_job_not_found_on_first_read_is_non_reportable():
    # A run_id can point at a job that was never created, e.g. an older worker's
    # create_external_data_job_model_activity still returning the legacy tuple result during a
    # rolling deploy (see external_data_job.py). Every other activity that fetches ExternalDataJob
    # by id already treats this as benign (check_billing_limits_activity, repartition_table.py,
    # calculate_table_size.py); this first read in the import activity must too, rather than
    # escaping raw and minting an error-tracking issue for a deploy skew.
    error = ExternalDataJob.DoesNotExist("ExternalDataJob matching query does not exist.")
    source = mock.MagicMock(spec=SimpleSource)

    with (
        _patched_activity(source),
        mock.patch.object(module, "_get_external_data_job", new=mock.AsyncMock(side_effect=error)),
    ):
        with pytest.raises(NonReportableError) as exc_info:
            await import_data_activity_sync(_inputs())

    assert exc_info.value.__cause__ is error
    source.parse_config.assert_not_called()


@parameterized.expand(
    [
        ("pooler_cooldown", OperationalError, "server login has been failing, cached error: (server_login_retry)"),
        ("failover_read_only", InternalError, "cannot execute INSERT in a read-only transaction"),
    ]
)
@pytest.mark.asyncio
async def test_transient_app_db_error_in_setup_is_retryable_not_raw(
    _name: str, error_cls: type[Exception], message: str
):
    # The setup phase resolves this run's job/schema/source rows over the Django ORM (our own app
    # DB). A transient blip there — a PgBouncer server_login_retry cooldown, or a pooled connection
    # left on a demoted standby after a failover — raises before the source's error handling runs.
    # It's our infra, not the customer's source, so it must be re-raised as NonReportableError
    # (Temporal retries the whole activity and it self-heals) rather than escaping raw and being
    # stored verbatim as latest_error while minting error-tracking noise. Both driver strings are
    # wording the Postgres source's non-retryable map matches, so the message must not survive.
    error = error_cls(message)
    source = mock.MagicMock(spec=SimpleSource)

    with (
        _patched_activity(source) as handle_mock,
        mock.patch.object(module, "_get_external_data_job", new=mock.AsyncMock(side_effect=error)),
    ):
        with pytest.raises(NonReportableError) as exc_info:
            await import_data_activity_sync(_inputs())

    assert exc_info.value.__cause__ is error
    assert str(exc_info.value) == module.POSTHOG_DATABASE_UNAVAILABLE_MESSAGE
    handle_mock.assert_not_awaited()
    source.source_for_pipeline.assert_not_called()


@pytest.mark.asyncio
async def test_non_failover_internal_error_in_setup_is_not_hidden_as_a_platform_outage():
    # InternalError is the Django class for the failover case above, but also for corrupted data or
    # indexes and failed-transaction states. Those are deterministic defects: wrapping them as
    # NonReportableError would spend the retry budget on an error no retry fixes, and keep it out of
    # error tracking behind a message telling the customer nothing is wrong.
    error = InternalError('index "posthog_team_pkey" contains unexpected zero page at block 0')
    source = mock.MagicMock(spec=SimpleSource)

    with (
        _patched_activity(source),
        mock.patch.object(module, "_get_external_data_job", new=mock.AsyncMock(side_effect=error)),
    ):
        with pytest.raises(InternalError) as exc_info:
            await import_data_activity_sync(_inputs())

    assert exc_info.value is error


@pytest.mark.asyncio
async def test_source_classified_retryable_error_logged_as_warning_not_exception():
    # A rate-limit / transient error the source retries internally reaches _handle_import_error only
    # once those retries exhaust. Temporal retries the whole activity, so it must be logged at
    # warning (not aexception, which mints error-tracking noise) while still being re-raised. Logging
    # alone doesn't keep it out of error tracking though: the Temporal activity interceptor
    # (posthog_client.py) captures whatever exception type escapes the activity regardless of log
    # level, unless it's a NonReportableError — so the re-raise must wrap it as one, the same way
    # RESTClientRetryableError already does for REST sources.
    error = Exception("Mixpanel API error (retryable): status=429, url=https://data.mixpanel.com/api/2.0/export")
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = {"Mixpanel API error (retryable)"}

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(NonReportableError, match="retryable") as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value.__cause__ is error
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_shutdown_is_reraised_unwrapped_as_a_handoff_not_an_exception():
    error = WorkerShuttingDownError("5", "import_data_activity_sync", "data-warehouse-task-queue", 2, "wf", "wt")
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = {"worker that is shutting down"}

    logger = mock.MagicMock()
    logger.ainfo = mock.AsyncMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(WorkerShuttingDownError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value is error
    logger.ainfo.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_resource_error_reraised_as_non_reportable():
    # The web pods and the data-import workers deploy separately, so for about an hour after a new
    # table ships the schema picker offers one the worker cannot resolve. Left unclassified the
    # lookup failure disables nothing but reports as a bug and reaches the customer as raw Python;
    # the next attempt lands on a rolled-out worker, so it must retry as a warning instead.
    error = UnknownResourceError(f"{UNKNOWN_RESOURCE_PREFIX} ad_stats_by_link_url")
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(NonReportableError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value.__cause__ is error
    assert _transient_error_message(str(exc_info.value)) == NEW_TABLE_NOT_READY_MESSAGE
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_fragment"),
    [
        # The host policy's own lookup answered "try again" rather than a verdict on the host, so the
        # source is fine and a fresh attempt recovers. The message carries the host, so no source could
        # list it in get_retryable_errors, and the activity interceptor captures whatever escapes unless
        # it is a NonReportableError — without this branch a resolver outage mints one captured
        # exception per attempt, across every direct SQL source at once.
        (TemporaryHostResolutionError("db.example.com"), "db.example.com"),
        # An SSH server at its limit of new connections closes the excess ones, while it serves the
        # other schemas of the same source. A later attempt gets through, so it must not report.
        (SSHGatewayClosedBeforeBannerError(), SSH_GATEWAY_CLOSED_BEFORE_BANNER_ERROR),
        # The customer's OAuth2 token endpoint answered 5xx, or did not answer, while the sync minted
        # its token. The next attempt mints again, so it must not report as a bug.
        (
            OAuth2AuthRequestError("HTTP 503 from the OAuth2 token endpoint", is_permanent=False),
            "HTTP 503 from the OAuth2 token endpoint",
        ),
        (
            OAuth2AuthRequestError(
                "HTTPSConnectionPool(host='auth.example.com', port=443): Read timed out. (read timeout=30)"
            ),
            "Read timed out",
        ),
    ],
)
async def test_transient_connect_error_reraised_as_non_reportable(error: Exception, expected_fragment: str):
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(NonReportableError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value.__cause__ is error
    assert expected_fragment in str(exc_info.value)
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("non_retryable_errors", "expected_error"),
    [
        # A source that maps the marker stops the sync through the non-retryable path.
        ({OAUTH2_PERMANENT_ERROR_MARKER: "Check the OAuth2 config."}, NonRetryableException),
        # A source that does not map the marker still must not hide the error as a transient blip.
        ({}, OAuth2AuthRequestError),
    ],
)
async def test_permanent_oauth2_token_error_is_not_treated_as_transient(
    non_retryable_errors: dict[str, str | None], expected_error: type[Exception]
):
    # A 4xx from the token endpoint means the OAuth2 config is wrong, so retrying it quietly as a
    # transient token failure would hide a problem only the customer can fix.
    error = OAuth2AuthRequestError("HTTP 401 from the OAuth2 token endpoint: unauthorized_client", is_permanent=True)
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = non_retryable_errors
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()
    logger.ainfo = mock.AsyncMock()

    with (
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source),
        mock.patch.object(module, "handle_non_retryable_error", new=mock.AsyncMock()) as handle_mock,
    ):
        handle_mock.side_effect = NonRetryableException()
        with pytest.raises(expected_error) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    if expected_error is OAuth2AuthRequestError:
        assert exc_info.value is error
        handle_mock.assert_not_awaited()
    else:
        handle_mock.assert_awaited_once()


@parameterized.expand(
    [
        (
            "tunnel_429",
            "HTTPSConnectionPool(host='api.example.com', port=443): Max retries exceeded with url: /v1/things "
            "(Caused by ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed: 429 Too Many Requests')))",
        ),
        (
            "connect_refused",
            "HTTPSConnectionPool(host='login.example.com', port=443): Max retries exceeded with url: /oauth2/token "
            "(Caused by ProxyError('Unable to connect to proxy', NewConnectionError('<urllib3.connection.HTTPSConnection "
            "object at 0x7f>: Failed to establish a new connection: [Errno 111] Connection refused')))",
        ),
    ]
)
@pytest.mark.asyncio
async def test_transient_egress_proxy_error_reraised_as_non_reportable_without_source_opt_in(_name: str, message: str):
    error = ProxyError(message)
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(NonReportableError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value.__cause__ is error
    assert str(exc_info.value) == message
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
async def test_proxy_auth_failure_is_still_reported():
    error = ProxyError(
        "HTTPSConnectionPool(host='api.example.com', port=443): Max retries exceeded with url: /v1/things "
        "(Caused by ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed: 407 Proxy Authentication Required')))"
    )
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(ProxyError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value is error
    logger.aexception.assert_awaited_once()
    assert _transient_error_message(str(error)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        # The REST engine's "retrying can never help" signal: a non-JSON body on an otherwise-successful response.
        RESTClientNonRetryableError("Non-JSON response from https://api.example.com/v1/data/leads"),
        # A schema whose history table needs a primary key it doesn't have fails every run the same way.
        IncrementalHistoryUnavailableError("orders keeps a history table, which needs a primary key"),
        # A corrupt table no run can rebuild, so every run would extract and bill rows it can't write.
        KeptTableCorruptError("The table of orders is damaged"),
        # A 404 from the REST engine's fallback raise_for_status() means the endpoint doesn't exist, so
        # every retry hits the same dead URL.
        HTTPError(
            "404 Client Error: Not Found for url: https://api.example.com/export",
            response=mock.MagicMock(status_code=404),
        ),
        # The REST engine compiles JSONPath fields at sync time, and jsonpath_ng's messages vary by failure shape,
        # so a malformed path is honored by type.
        JsonPathParserError("Parse error at 1:0 near token . (.)"),
        # Raised in shared pipeline code and listed in the shared Any_Source_Errors, so every source stops on them:
        # a keyless table syncing incrementally, and an object storage endpoint botocore rejects.
        Exception("Primary key required for incremental syncs"),
        Exception("Invalid endpoint: http://posthog_objectstorage:19000"),
    ],
)
async def test_deterministic_errors_route_through_handler_without_source_opt_in(error: Exception):
    # Honored by type or status even when the source's get_non_retryable_errors doesn't list the message,
    # so the run stops instead of retrying the same failure to the activity max and minting error-tracking noise.
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with (
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source),
        mock.patch.object(module, "handle_non_retryable_error", new=mock.AsyncMock()) as handle_mock,
    ):
        handle_mock.side_effect = NonRetryableException()
        with pytest.raises(NonRetryableException):
            await module._handle_import_error(mock.MagicMock(), logger, error)

    handle_mock.assert_awaited_once()
    assert handle_mock.await_args is not None
    assert handle_mock.await_args.args[5] is error
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_401_is_reraised_for_activity_retry():
    # A 401 can mean an access token expired mid-run — the REST engine's own auth layer re-mints
    # the token on the next attempt, so this must stay retryable rather than being swept into the
    # same non-retryable bucket as a 404 (which has no self-recovering path).
    error = HTTPError(
        "401 Client Error: Unauthorized for url: https://api.example.com/export",
        response=mock.MagicMock(status_code=401),
    )
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with (
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source),
        mock.patch.object(module, "handle_non_retryable_error", new=mock.AsyncMock()) as handle_mock,
    ):
        with pytest.raises(HTTPError):
            await module._handle_import_error(mock.MagicMock(), logger, error)

    handle_mock.assert_not_awaited()
    logger.aexception.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_class", [RESTClientRetryableError, RetryableHTTPError])
@pytest.mark.parametrize(
    "retry_after, expected_delay",
    [
        (None, None),
        (3600.0, timedelta(hours=1)),
        (86400.0, module.MAX_SERVER_RETRY_DELAY),
        (float("inf"), module.MAX_SERVER_RETRY_DELAY),
        (1e15, module.MAX_SERVER_RETRY_DELAY),
    ],
)
async def test_rest_client_retryable_error_logged_as_warning_without_source_opt_in(
    error_class: type[RESTClientRetryableError | RetryableHTTPError],
    retry_after: float | None,
    expected_delay: timedelta | None,
):
    # RESTClientRetryableError only escapes the shared REST engine's tenacity retry loop once its
    # own attempts (rate limits, transient 5xx, connection resets/timeouts) are exhausted. It must
    # be honored by type even when the source's get_retryable_errors doesn't list the message, so
    # every REST-based source gets this benign, self-recovering failure logged as a warning instead
    # of minting error-tracking noise.
    error = error_class("HTTP 429 for https://api.example.com/v3/orders/", retry_after=retry_after)
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(NonReportableError) as raised:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    if expected_delay is None:
        assert raised.value is error
    else:
        assert isinstance(raised.value, ApplicationError)
        assert raised.value.type == error_class.__name__
        assert raised.value.next_retry_delay == expected_delay
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@parameterized.expand(
    [
        ("operational_error", OperationalError, "query_wait_timeout"),
        ("interface_error", InterfaceError, "connection already closed"),
        # Raised by shared pipeline code (e.g. cdp_producer's should_run check) when a lookup
        # against PostHog's own app DB fails — already reclassified clear of wording a customer's
        # misconfigured source host would produce, so it must get the same NonReportableError
        # treatment as the Django exception types above, not fall through to the default branch.
        ("posthog_internal_database_error", PostHogInternalDatabaseError, "Failed to check hog function triggers"),
        # A pooled connection that outlived a primary failover now talks to a demoted standby, so
        # our own writes fail with SQLSTATE 25006. Django surfaces psycopg's ReadOnlySqlTransaction
        # as InternalError, a different DB-API class from the two above, so it needs its own arm
        # here. Without one it falls through to the source's non-retryable map, whose Postgres entry
        # matches the identical wording a customer's write-on-read view produces.
        ("read_only_transaction", InternalError, "cannot execute UPDATE in a read-only transaction"),
    ]
)
@pytest.mark.asyncio
async def test_app_db_connection_error_reraised_as_non_reportable(_name: str, error_cls: type[Exception], message: str):
    # A Django OperationalError/InterfaceError here can only come from a lookup against PostHog's
    # own app DB (e.g. resolving a team or CustomPropertySource for the person-property staging
    # hook) — sources talk to a customer's own database over a raw driver connection, never Django's
    # ORM. It's a transient connection-pool blip on our side (e.g. a PgBouncer query_wait_timeout
    # under load), so it must be re-raised as NonReportableError (like RESTClientRetryableError
    # above) rather than the bare exception, which the activity interceptor would still capture.
    error = error_cls(message)
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(NonReportableError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value.__cause__ is error
    # The raw driver string is wording the source non-retryable maps match on, and the workflow
    # hands whatever escapes here to the finalization activity as the customer's latest_error.
    # Carry the platform message instead so neither can mistake our outage for their source.
    assert str(exc_info.value) == module.POSTHOG_DATABASE_UNAVAILABLE_MESSAGE
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_failover_internal_error_falls_through_to_the_default_branch():
    # Same narrowing as the setup phase, at the mid-run handler: only the failover read-only case is
    # ours to retry silently. A corrupted index has to keep escaping so error tracking sees it.
    error = InternalError('index "posthog_team_pkey" contains unexpected zero page at block 0')
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(InternalError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value is error
    logger.aexception.assert_awaited_once()


@parameterized.expand(
    [
        # A transient S3 credential-provider blip (IMDS/STS) talking to our own data-warehouse
        # bucket, e.g. while resetting the Delta table.
        (
            "credential_provider_blip",
            OSError(
                "Operation not supported: the credential provider was not enabled: "
                "no providers in chain provided credentials"
            ),
        ),
        # Our own bucket's 403 after another exception type wrapped it. Its body says "not
        # authorized", which the source map below matches as a customer access denial.
        ("own_bucket_forbidden_wrapped", Exception(OWN_BUCKET_LIST_FORBIDDEN)),
    ]
)
@override_settings(DATAWAREHOUSE_BUCKET=OWN_BUCKET, BUCKET_URL=f"s3://{OWN_BUCKET}")
@pytest.mark.asyncio
async def test_transient_object_store_error_reraised_as_non_reportable(_name: str, error: Exception):
    # It's retryable (Temporal retries the activity as usual), but re-raising the bare error would
    # still be captured by the activity interceptor, which only skips reporting for
    # NonReportableError — so it must be wrapped, not just logged at warning.
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {"not authorized": "Your row-level security policy denied the read."}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with (
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source),
        mock.patch.object(module, "handle_non_retryable_error", new=mock.AsyncMock()) as mock_non_retryable,
    ):
        with pytest.raises(NonReportableError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    mock_non_retryable.assert_not_awaited()
    assert exc_info.value.__cause__ is error
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
async def test_transient_delta_maintenance_error_reraised_as_non_reportable():
    # A warehouse-parent fan-out reader pins a parent table to a version, then opens it lazily —
    # if the parent resyncs and resets its table in between, the pinned version's `_delta_log`
    # entry is gone by the time the read happens. Self-healing on retry (a fresh pin resolves
    # against the post-reset table), so it must not be captured as a bug, same as the identical
    # race already classified for the writer's own maintenance path.
    error = deltalake.exceptions.DeltaError(
        "Kernel error: File not found: dlt/team_1_stripe_source/customer/_delta_log/00000000000000000017.json"
    )
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(NonReportableError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value.__cause__ is error
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_version_race_reraised_as_non_reportable():
    # execute_with_conflict_retry (ops.py) already retries this exact race a bounded number of
    # times; sustained contention (a zombie attempt still committing during a rolling deploy) can
    # exhaust that budget and let the raw DeltaError escape here. Self-healing on the next Temporal
    # attempt, same as the maintenance-path race above, so it must not be captured as a bug either.
    error = deltalake.exceptions.DeltaError("Invalid table version: 124")
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(NonReportableError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value.__cause__ is error
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@parameterized.expand(
    [
        (
            "connection_error",
            redis_exceptions.ConnectionError,
            "Error 111 connecting to localhost:6379. Connection refused.",
        ),
        ("timeout_error", redis_exceptions.TimeoutError, "Timeout connecting to server"),
    ]
)
@pytest.mark.asyncio
async def test_data_warehouse_redis_error_reraised_as_non_reportable(
    _name: str, error_cls: type[Exception], message: str
):
    # ResumableSourceManager._get_redis (and row tracking, sync locks) talk to PostHog's own
    # DATA_WAREHOUSE_REDIS instance, never anything a customer's source touches. Left unclassified,
    # a connection blip there escapes the activity as a raw redis exception, spending the whole retry
    # budget as a captured error-tracking issue instead of the benign, self-recovering blip it is.
    error = error_cls(message)
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(NonReportableError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value.__cause__ is error
    assert str(exc_info.value) == message
    logger.awarning.assert_awaited_once()
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
async def test_redis_response_error_is_still_reported():
    # ResponseError (e.g. a malformed command) is a real defect, not a connectivity blip — it must
    # keep reaching error tracking rather than being swept into the same bucket as ConnectionError.
    error = redis_exceptions.ResponseError("wrong number of arguments")
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with mock.patch.object(module.SourceRegistry, "get_source", return_value=source):
        with pytest.raises(redis_exceptions.ResponseError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    assert exc_info.value is error
    logger.aexception.assert_awaited_once()


@pytest.mark.asyncio
async def test_schema_column_type_changed_routes_through_handler_without_source_opt_in():
    # SchemaColumnTypeChangedException is raised in shared pipeline code when incoming data can't be
    # cast into the stored Delta column type — a deterministic failure that only a reset and re-sync
    # fixes. It must be non-retryable by type for every source, not just the SQL sources that list
    # "Source column type changed" in get_non_retryable_errors, so non-SQL sources stop retrying it.
    error = SchemaColumnTypeChangedException(
        "Source column type changed: 'val' has values that no longer fit its stored type int32 "
        "(incoming data is now string). Reset and fully re-sync this table to adopt the new type."
    )
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    # autospec enforces handle_non_retryable_error's real signature, so a call with the wrong
    # positional args (as this branch once had) fails here instead of only at runtime.
    with (
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source),
        mock.patch.object(module, "handle_non_retryable_error", autospec=True) as handle_mock,
    ):
        handle_mock.side_effect = NonRetryableException()
        with pytest.raises(NonRetryableException):
            await module._handle_import_error(mock.MagicMock(), logger, error)

    handle_mock.assert_awaited_once()
    assert handle_mock.await_args is not None
    assert handle_mock.await_args.args[5] is error
    logger.aexception.assert_not_awaited()


def _incremental_schema(*, is_incremental: bool, lookback_seconds: int | None) -> mock.MagicMock:
    schema = mock.MagicMock()
    schema.sync_type = (
        ExternalDataSchema.SyncType.INCREMENTAL if is_incremental else ExternalDataSchema.SyncType.FULL_REFRESH
    )
    schema.should_use_incremental_field = True
    schema.is_incremental = is_incremental
    schema.incremental_field_type = IncrementalFieldType.Timestamp
    schema.incremental_field_lookback_seconds = lookback_seconds
    schema.incremental_field_earliest_value = None
    schema.row_filters = None
    schema.api_version = None
    schema.delta_revive_required = None
    schema.keeps_history = False
    # The model reads this marker out of the persisted config through a property. Set both, because
    # the mock cannot run the property, and the config carries the shape a real revive leaves behind.
    schema.sync_type_config = {
        "incremental_field_last_value": "2026-06-14T15:33:31.802833",
        "incremental_field_type": "timestamp",
        "delta_revive_required": None,
    }
    return schema


@contextlib.contextmanager
def _patched_activity_reaching_run(source_mock, schema, api_version=None, workflow_run_id=None):
    _without_oauth_fields(source_mock)
    model = mock.MagicMock()
    model.workflow_run_id = workflow_run_id
    model.pipeline_version = ExternalDataJob.PipelineVersion.V3
    model.pipeline.source_type = "MongoDB"
    model.pipeline.job_inputs = {}
    model.pipeline.credentials_integration_id = None
    model.pipeline.api_version = api_version
    model.folder_path = mock.Mock(return_value="dataset")

    with (
        mock.patch.object(module, "tag_queries"),
        mock.patch.object(module, "report_heartbeat_timeout"),
        mock.patch.object(
            module,
            "temporal_run_control",
            side_effect=lambda grace=0.0: dataclasses.replace(_event_control(), shutdown_grace_seconds=grace),
        ),
        mock.patch.object(module, "setup_row_tracking", new=mock.AsyncMock()),
        mock.patch.object(module, "_get_external_data_job", new=mock.AsyncMock(return_value=model)),
        mock.patch.object(module, "_get_external_data_schema", new=mock.AsyncMock(return_value=schema)),
        mock.patch.object(module, "known_source_key", return_value="MongoDB"),
        mock.patch.object(module, "bind_job_context"),
        mock.patch.object(module, "trim_source_job_inputs", new=mock.AsyncMock()),
        mock.patch.object(module, "database_sync_to_async_pool", new=_passthrough),
        mock.patch.object(module.SourceRegistry, "is_registered", return_value=True),
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source_mock),
        mock.patch.object(
            module, "_run", new=mock.AsyncMock(return_value={"should_trigger_cdp_producer": False})
        ) as run_mock,
    ):
        yield run_mock


def _inputs_no_reset() -> ImportDataActivityInputs:
    return ImportDataActivityInputs(
        team_id=1,
        schema_id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        run_id=str(uuid.uuid4()),
        reset_pipeline=False,
    )


@pytest.mark.asyncio
async def test_source_setup_uses_a_dedicated_executor():
    thread_names: list[str] = []
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.side_effect = lambda *_args: thread_names.append(threading.current_thread().name)
    schema = _incremental_schema(is_incremental=False, lookback_seconds=None)

    with _patched_activity_reaching_run(source, schema):
        await import_data_activity_sync(_inputs_no_reset())

    assert thread_names[0].startswith("warehouse-source-setup")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "is_incremental,expected_last_value,expected_before_lookback",
    [
        (True, datetime(2026, 6, 14, 14, 33, 31, 802833), datetime(2026, 6, 14, 15, 33, 31, 802833)),
        (False, datetime(2026, 6, 14, 15, 33, 31, 802833), None),
    ],
)
async def test_incremental_lookback_shifts_query_value_not_stored_watermark(
    is_incremental, expected_last_value, expected_before_lookback
):
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    schema = _incremental_schema(is_incremental=is_incremental, lookback_seconds=3600)

    with _patched_activity_reaching_run(source, schema):
        await import_data_activity_sync(_inputs_no_reset())

    _, source_inputs = source.source_for_pipeline.call_args.args
    assert source_inputs.db_incremental_field_last_value == expected_last_value
    assert source_inputs.last_synced_at == schema.last_synced_at
    assert schema.sync_type_config["incremental_field_last_value"] == "2026-06-14T15:33:31.802833"
    # The unshifted cursor travels alongside the shifted one. A consumer needs both to tell overlap
    # from new ground, and capturing it after the shift would make them equal and silently disarm
    # that rule with every test still passing.
    assert source_inputs.db_incremental_field_last_value_before_lookback == expected_before_lookback


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "last_synced_at,has_completed_job,expected_has_ever_synced",
    [
        pytest.param(None, False, False, id="never_synced"),
        pytest.param(None, True, True, id="deleted_table"),
        pytest.param(datetime(2026, 6, 14), False, True, id="successful_sync"),
    ],
)
async def test_reset_run_drops_cursors_but_preserves_sync_history(
    last_synced_at: datetime | None, has_completed_job: bool, expected_has_ever_synced: bool
) -> None:
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    schema = _incremental_schema(is_incremental=True, lookback_seconds=3600)
    schema.last_synced_at = last_synced_at
    with (
        _patched_activity_reaching_run(source, schema),
        mock.patch.object(module, "_has_completed_schema_job", new=mock.AsyncMock(return_value=has_completed_job)),
    ):
        await import_data_activity_sync(dataclasses.replace(_inputs_no_reset(), reset_pipeline=True))

    _, source_inputs = source.source_for_pipeline.call_args.args
    assert source_inputs.db_incremental_field_last_value is None
    assert source_inputs.last_synced_at is None
    assert source_inputs.schema_has_ever_synced is expected_has_ever_synced


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reset_pipeline,copied,continues",
    [(False, True, True), (False, False, True), (True, False, False)],
    ids=["first_execution", "later_execution", "reset"],
)
async def test_a_resumable_run_continues_the_cursor_of_the_interrupted_job_unless_it_resets(
    reset_pipeline: bool, copied: bool, continues: bool
) -> None:
    source = mock.MagicMock(spec=ResumableSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    manager = source.get_resumable_source_manager.return_value
    schema = _incremental_schema(is_incremental=True, lookback_seconds=None)

    interrupted = mock.MagicMock(id="interrupted-job", workflow_run_id="interrupted-run")
    earlier = mock.MagicMock(id="earlier-job", workflow_run_id="earlier-run")
    manager.continue_from_job.return_value = copied

    with (
        _patched_activity_reaching_run(source, schema) as run_mock,
        mock.patch.object(module, "_jobs_to_continue", new=mock.AsyncMock(return_value=[interrupted, earlier])),
        mock.patch.object(module, "_carry_billable_usage", new=mock.AsyncMock()) as carry,
    ):
        await import_data_activity_sync(dataclasses.replace(_inputs_no_reset(), reset_pipeline=reset_pipeline))

    if continues:
        manager.continue_from_job.assert_called_once_with("interrupted-job")
    else:
        manager.continue_from_job.assert_not_called()
    # A later execution of the continuing job copies nothing, and still holds the loader to the stopped jobs.
    assert carry.await_count == (1 if continues and copied else 0)
    assert run_mock.call_args.kwargs["continued_workflow_run_id"] == ("interrupted-run" if continues else None)
    assert run_mock.call_args.kwargs["continued_job_ids"] == (("interrupted-job", "earlier-job") if continues else ())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "is_incremental,external_destination_ids,reads_from_start",
    [(False, ["dest-1"], True), (False, [], False), (True, ["dest-1"], False)],
    ids=["full_refresh_to_destination", "full_refresh_to_warehouse_only", "incremental_to_destination"],
)
async def test_a_full_refresh_to_an_external_destination_reads_the_source_from_the_start(
    is_incremental: bool, external_destination_ids: list[str], reads_from_start: bool
) -> None:
    source = mock.MagicMock(spec=ResumableSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    manager = source.get_resumable_source_manager.return_value
    manager.continue_from_job.return_value = True
    schema = _incremental_schema(is_incremental=is_incremental, lookback_seconds=None)
    interrupted = mock.MagicMock(id="interrupted-job", workflow_run_id="interrupted-run")

    with (
        _patched_activity_reaching_run(source, schema) as run_mock,
        mock.patch.object(module, "external_destination_ids_for", return_value=external_destination_ids),
        mock.patch.object(module, "_jobs_to_continue", new=mock.AsyncMock(return_value=[interrupted])),
        mock.patch.object(module, "_carry_billable_usage", new=mock.AsyncMock()),
    ):
        await import_data_activity_sync(_inputs_no_reset())

    # The destination publishes the staging table of this attempt alone, so it must hold every row.
    assert manager.clear_job_state.called is reads_from_start
    assert manager.continue_from_job.called is not reads_from_start
    assert run_mock.call_args.kwargs["continued_job_ids"] == (() if reads_from_start else ("interrupted-job",))


@pytest.mark.asyncio
async def test_pending_delta_revive_extracts_full_table_not_incremental_slice():
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    schema = _incremental_schema(is_incremental=True, lookback_seconds=3600)
    schema.last_synced_at = datetime(2026, 6, 14)
    schema.incremental_field_earliest_value = "2026-01-01T00:00:00"
    # The model reads this marker out of the persisted config through a property. Set both, because
    # the mock cannot run the property, and the config carries the shape a real revive leaves behind.
    revive_marker = {
        "reason": "missing_data_file",
        "missing_path": "part-0.parquet",
        "detected_at": "2026-06-15T00:00:00+00:00",
    }
    schema.sync_type_config["delta_revive_required"] = revive_marker
    schema.delta_revive_required = revive_marker

    with _patched_activity_reaching_run(source, schema):
        await import_data_activity_sync(_inputs_no_reset())

    _, source_inputs = source.source_for_pipeline.call_args.args
    # The revive resets the table and the loader overwrites it from batch 0, so any bound cursor
    # replaces the whole table with the rows after the watermark.
    assert source_inputs.db_incremental_field_last_value is None
    assert source_inputs.db_incremental_field_earliest_value is None
    assert source_inputs.last_synced_at is None
    assert source_inputs.schema_has_ever_synced is True
    # The stored watermark stays put, so a completed rebuild advances it from the rows it read.
    assert schema.sync_type_config["incremental_field_last_value"] == "2026-06-14T15:33:31.802833"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema_override,pinned,expected",
    [
        (None, "2020-01-01", "2020-01-01"),  # a stored pin is honored verbatim
        (None, None, "vdefault"),  # no pin resolves to the source's default_version
        ("2021-05-05", "2020-01-01", "2021-05-05"),  # a user-managed schema override wins over the source pin
    ],
)
async def test_pinned_api_version_is_resolved_into_source_inputs(schema_override, pinned, expected):
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    source.resolve_api_version = lambda p: p or "vdefault"
    schema = _incremental_schema(is_incremental=False, lookback_seconds=None)
    schema.api_version = schema_override

    with _patched_activity_reaching_run(source, schema, api_version=pinned):
        await import_data_activity_sync(_inputs_no_reset())

    _, source_inputs = source.source_for_pipeline.call_args.args
    assert source_inputs.api_version == expected


def _fanout_child_schema() -> mock.MagicMock:
    schema = mock.MagicMock()
    schema.name = "issue_events"
    return schema


def _fanout_source() -> mock.MagicMock:
    source = mock.MagicMock(spec=SimpleSource)
    source.get_required_parent_schemas.return_value = ["issues"]
    return source


def _parent(
    should_sync: bool,
    initial_sync_complete: bool,
    sync_type: str = ExternalDataSchema.SyncType.INCREMENTAL,
    row_count: int | None = 50_000,
) -> mock.MagicMock:
    parent = mock.MagicMock()
    parent.should_sync = should_sync
    parent.initial_sync_complete = initial_sync_complete
    parent.sync_type = sync_type
    parent.is_incremental = sync_type == ExternalDataSchema.SyncType.INCREMENTAL
    parent.table = mock.MagicMock(row_count=row_count) if row_count is not None else None
    return parent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parent",
    [None, "disabled", "never_synced", "append_mode", "cdc_mode", "too_small", "unknown_size"],
)
async def test_unusable_parent_falls_back_to_the_api_path(parent):
    # A child enabled without its parent is a config that syncs today, so reuse must leave it
    # working: fall back to the parent API instead of failing the run. Append and
    # CDC parents hold more than one row per key, so the reader must not stream them either. A
    # parent under the size floor costs more to open than the listing it would replace.
    parent_obj = None
    if parent == "disabled":
        parent_obj = _parent(should_sync=False, initial_sync_complete=True)
    elif parent == "never_synced":
        parent_obj = _parent(should_sync=True, initial_sync_complete=False)
    elif parent == "append_mode":
        parent_obj = _parent(should_sync=True, initial_sync_complete=True, sync_type=ExternalDataSchema.SyncType.APPEND)
    elif parent == "cdc_mode":
        parent_obj = _parent(should_sync=True, initial_sync_complete=True, sync_type=ExternalDataSchema.SyncType.CDC)
    elif parent == "too_small":
        parent_obj = _parent(should_sync=True, initial_sync_complete=True, row_count=999)
    elif parent == "unknown_size":
        parent_obj = _parent(should_sync=True, initial_sync_complete=True, row_count=None)

    with (
        mock.patch.object(module, "database_sync_to_async_pool", new=_passthrough),
        mock.patch.object(module, "get_schema_if_exists", return_value=parent_obj),
    ):
        result = await module._warehouse_parent_reuse_available(
            _fanout_source(), _fanout_child_schema(), uuid.uuid4(), 1, mock.AsyncMock()
        )

    assert result is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sync_type",
    [
        ExternalDataSchema.SyncType.INCREMENTAL,
        ExternalDataSchema.SyncType.FULL_REFRESH,
        ExternalDataSchema.SyncType.WEBHOOK,
    ],
)
async def test_synced_parent_uses_the_warehouse_path(sync_type):
    # Every sync type here leaves one row per key, so each drives the reader. Webhook qualifies
    # because its drains merge on the primary key rather than appending.
    with (
        mock.patch.object(module, "database_sync_to_async_pool", new=_passthrough),
        mock.patch.object(
            module,
            "get_schema_if_exists",
            return_value=_parent(should_sync=True, initial_sync_complete=True, sync_type=sync_type),
        ),
    ):
        result = await module._warehouse_parent_reuse_available(
            _fanout_source(), _fanout_child_schema(), uuid.uuid4(), 1, mock.AsyncMock()
        )

    assert result is True


@pytest.mark.asyncio
async def test_persisted_append_mode_reaches_source_before_extraction():
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    schema = _incremental_schema(is_incremental=False, lookback_seconds=None)
    schema.sync_type = ExternalDataSchema.SyncType.APPEND

    with _patched_activity_reaching_run(source, schema):
        await import_data_activity_sync(_inputs_no_reset())

    _, source_inputs = source.source_for_pipeline.call_args.args
    assert source_inputs.sync_type == ExternalDataSchema.SyncType.APPEND


@pytest.mark.asyncio
async def test_fanout_gate_result_threaded_into_source_inputs():
    # The gate's decision must reach the source via SourceInputs — if this wiring drops,
    # every child silently falls back to re-pulling the parent API.
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.get_required_parent_schemas.return_value = ["issues"]
    source.source_for_pipeline.return_value = mock.MagicMock()
    source.resolve_api_version = lambda p: p or "v1"
    schema = _incremental_schema(is_incremental=False, lookback_seconds=None)

    with (
        _patched_activity_reaching_run(source, schema),
        mock.patch.object(
            module, "get_schema_if_exists", return_value=_parent(should_sync=True, initial_sync_complete=True)
        ),
    ):
        await import_data_activity_sync(_inputs_no_reset())

    _, source_inputs = source.source_for_pipeline.call_args.args
    assert source_inputs.fanout_warehouse_reuse is True


@pytest.mark.asyncio
async def test_parent_gate_inert_for_sources_without_requirements():
    source = mock.MagicMock(spec=SimpleSource)
    source.get_required_parent_schemas.return_value = []

    with mock.patch.object(module, "get_schema_if_exists") as schema_lookup:
        result = await module._warehouse_parent_reuse_available(
            source, _fanout_child_schema(), uuid.uuid4(), 1, mock.AsyncMock()
        )

    assert result is False
    schema_lookup.assert_not_called()


def _probe_model() -> mock.MagicMock:
    model = mock.MagicMock()
    model.pipeline_version = ExternalDataJob.PipelineVersion.V3
    model.pipeline.source_type = "Postgres"
    model.pipeline.job_inputs = {}
    model.pipeline.credentials_integration_id = None
    model.folder_path = mock.Mock(return_value="dataset")
    return model


def _probe_schema() -> mock.MagicMock:
    schema = mock.MagicMock()
    schema.id = uuid.uuid4()
    schema.sync_type = ExternalDataSchema.SyncType.FULL_REFRESH
    schema.should_use_incremental_field = False
    schema.is_incremental = False
    schema.sync_type_config = {}
    schema.incremental_field_earliest_value = None
    schema.incremental_field_type = None
    schema.row_filters = None
    schema.schema_metadata = None
    schema.delta_revive_required = None
    return schema


def _probe_source(probe: Any) -> mock.MagicMock:
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.get_non_retryable_errors.return_value = {}
    source.get_required_parent_schemas.return_value = []
    if isinstance(probe, Exception):
        source.probe_new_data.side_effect = probe
    else:
        source.probe_new_data.return_value = probe
    source.source_for_pipeline.return_value = mock.MagicMock()
    return source


def _probe_inputs(**overrides: Any) -> ImportDataActivityInputs:
    kwargs: dict[str, Any] = {
        "team_id": 1,
        "schema_id": uuid.uuid4(),
        "source_id": uuid.uuid4(),
        "run_id": str(uuid.uuid4()),
        "reset_pipeline": False,
        "fast_return_eligible": True,
    }
    kwargs.update(overrides)
    return ImportDataActivityInputs(**kwargs)


_FULL_SYNC_RESULT: Any = {"should_trigger_cdp_producer": True}


@contextlib.contextmanager
def _probe_ctx(source: mock.MagicMock, model: mock.MagicMock):
    with (
        _patched_activity(source, model=model, schema=_probe_schema()),
        mock.patch.object(module, "history_start_for_schema", return_value=None),
        mock.patch.object(module, "ExternalDataSchema") as schema_model,
        mock.patch.object(module, "_run", new=mock.AsyncMock(return_value=_FULL_SYNC_RESULT)),
    ):
        yield schema_model


@pytest.mark.asyncio
async def test_fast_return_completes_without_source_setup():
    model = _probe_model()
    source = _probe_source(probe=False)

    with _probe_ctx(source, model) as schema_model:
        result = await import_data_activity_sync(_probe_inputs())

    assert result == {
        "should_trigger_cdp_producer": False,
        "skip_post_import_activities": True,
        "fast_returned": True,
    }
    source.source_for_pipeline.assert_not_called()
    update = schema_model.objects.filter.return_value.update
    update.assert_called_once()
    assert update.call_args.kwargs["last_synced_at"] is model.created_at
    assert update.call_args.kwargs["last_checked_at"] is model.created_at
    assert set(update.call_args.kwargs) == {"last_synced_at", "last_checked_at", "updated_at"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "probe",
    [
        pytest.param(True, id="source_has_new_data"),
        pytest.param(None, id="source_cannot_answer"),
        pytest.param(RuntimeError("probe blew up"), id="probe_raises"),
        pytest.param(TimeoutError(), id="probe_times_out"),
    ],
)
async def test_probe_uncertainty_runs_the_full_sync(probe: Any):
    model = _probe_model()
    source = _probe_source(probe=probe)

    with _probe_ctx(source, model):
        result = await import_data_activity_sync(_probe_inputs())

    assert result is _FULL_SYNC_RESULT
    source.probe_new_data.assert_called_once()
    source.source_for_pipeline.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"fast_return_eligible": False}, id="not_eligible"),
        pytest.param({"reset_pipeline": True}, id="reset_requested"),
    ],
)
async def test_probe_never_runs_when_not_eligible_or_resetting(overrides: dict[str, Any]):
    model = _probe_model()
    source = _probe_source(probe=False)

    with _probe_ctx(source, model):
        result = await import_data_activity_sync(_probe_inputs(**overrides))

    assert result is _FULL_SYNC_RESULT
    source.probe_new_data.assert_not_called()
    source.source_for_pipeline.assert_called_once()


# Credentials the credentials service holds are PostHog's own — the OAuth app secrets and API keys
# we own, not anything a customer configured. Every failure state it has is therefore ours, and
# every one of them ends on its own (a key in recovery is re-provisioned, a missing key is added, an
# unreachable service comes back). The classification has to reflect both facts: retry, and never
# reach handle_non_retryable_error, which disables the schema and makes the customer re-enable a
# sync they never broke. Without this, one key going into recovery would disable every sync of that
# source type across every customer.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,reported",
    [
        (SecretInRecoveryError("HUBSPOT_APP_CLIENT_SECRET"), False),
        (SecretMissingError("HUBSPOT_APP_CLIENT_SECRET"), True),
        (SecretMissingError("HUBSPOT_APP_CLIENT_SECRET", disabled_reason="unconfigured"), True),
        (CredentialsServiceUnreachableError("connection refused"), False),
    ],
)
async def test_credentials_service_failure_retries_without_disabling_the_schema(error, reported):
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with (
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source),
        mock.patch.object(module, "handle_non_retryable_error", new=mock.AsyncMock()) as handle_mock,
        mock.patch.object(module, "capture_exception") as capture_mock,
    ):
        with pytest.raises(NonReportableError) as exc_info:
            await module._handle_import_error(mock.MagicMock(), logger, error)

    # Never disabled: that is the behaviour this whole branch exists to prevent.
    handle_mock.assert_not_awaited()
    assert exc_info.value.__cause__ is error

    # The customer reads a message that names no internal credential and asks nothing of them.
    assert str(exc_info.value) == module.INTEGRATION_CREDENTIAL_UNAVAILABLE_MESSAGE
    assert "HUBSPOT_APP_CLIENT_SECRET" not in str(exc_info.value)
    assert "CREDENTIALS_SERVICE_URL" not in str(exc_info.value)

    # Reported only when a person has to act. NonReportableError already keeps the activity
    # interceptor from capturing on escape, so an explicit capture is the only way these reach
    # error tracking at all — and the only way the ones that don't need a human stay quiet.
    assert capture_mock.call_count == (1 if reported else 0)
    if reported:
        assert capture_mock.call_args.args[0] is error
        logger.aexception.assert_awaited_once()
    else:
        logger.awarning.assert_awaited_once()
        logger.aexception.assert_not_awaited()


# The bare-404 rule below this branch reads a 404 as "the customer's configured endpoint is gone"
# and stops the sync for good. A misrouted CREDENTIALS_SERVICE_URL answers 404 too, so ordering
# decides whether our own deploy error is charged to the customer. The client wraps its transport
# failures precisely so the two can't collide; this pins the ordering that keeps it true anyway.
@pytest.mark.asyncio
async def test_integration_failure_is_classified_before_the_bare_404_rule():
    error = CredentialsServiceUnreachableError("404 Client Error: Not Found for url: http://credentials-service")
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()

    logger = mock.MagicMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with (
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source),
        mock.patch.object(module, "handle_non_retryable_error", new=mock.AsyncMock()) as handle_mock,
        mock.patch.object(module, "capture_exception"),
    ):
        with pytest.raises(NonReportableError):
            await module._handle_import_error(mock.MagicMock(), logger, error)

    handle_mock.assert_not_awaited()


# The retry budget can run out while the credential is still unavailable. When it does, the
# customer-facing message above becomes the run's `internal_error`, and finalization
# (update_external_data_job_model) matches that text against every non-retryable pattern — a
# case-insensitive substring test. A match there would disable the schema, which is the exact
# outcome the whole classification exists to avoid, arriving by the back door.
#
# So the message is not free text: no pattern may be a substring of it. This sweeps every
# registered source rather than the shared dict alone, because a source-specific pattern
# (a bare word like "unavailable") would do it just as well.
@parameterized.expand(
    [
        ("integration_credential", "INTEGRATION_CREDENTIAL_UNAVAILABLE_MESSAGE"),
        ("posthog_database", "POSTHOG_DATABASE_UNAVAILABLE_MESSAGE"),
    ]
)
def test_the_customer_facing_message_matches_no_non_retryable_pattern(_name: str, message_attr: str):
    from products.warehouse_sources.backend.temporal.data_imports.external_data_job import Any_Source_Errors
    from products.warehouse_sources.backend.temporal.data_imports.sources import SourceRegistry
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches

    patterns = set(Any_Source_Errors.keys())
    for source in SourceRegistry.get_all_sources().values():
        patterns |= set(source.get_non_retryable_errors().keys())

    # Guard the guard: if the registry ever fails to load, an empty pattern set would make this
    # test pass while checking nothing.
    assert len(patterns) > 20, f"expected the source registry to contribute patterns, got {len(patterns)}"

    message = getattr(module, message_attr)
    offenders = [p for p in patterns if error_message_matches(message, [p])]
    assert offenders == [], (
        f"These non-retryable patterns match {message_attr}, so an exhausted "
        f"retry budget would disable the customer's schema: {offenders}"
    )


@parameterized.expand(
    [
        ("swap_staged", {"state": "ready", "temp_uri": "s3://bucket/t__repartitioned"}, True),
        ("no_swap_staged", None, False),
    ]
)
def test_a_staged_repartition_swap_holds_the_import_whatever_the_rollout_flag_says(
    _name: str, swap: dict | None, expected: bool
) -> None:
    # While a swap is staged the table's data may already be re-bucketed under the new scheme while
    # the schema row still holds the old one. The merge derives each row's partition key from that
    # row and scopes its predicate to it, so merging across the gap matches nothing and inserts every
    # fetched row instead of upserting it. Unlike the converging-rewrite hold, this one is not behind
    # the rollout flag: releasing it corrupts the table rather than merely restarting a rewrite.
    schema = mock.MagicMock()
    schema.id = uuid.uuid4()
    schema.team_id = 1
    schema.name = "public.usages"
    schema.repartition_swap = swap
    schema.repartition_holds_import = False

    with (
        mock.patch.object(module, "capture_repartition_event"),
        mock.patch.object(repartition_controller, "is_repartition_hold_enabled", return_value=False) as flag,
    ):
        held = module._import_held_for_repartition(schema, mock.MagicMock())

    assert held is expected
    flag.assert_not_called()


@pytest.mark.parametrize(
    "scheduled_full_refresh,next_full_refresh_at,expected",
    [
        pytest.param(True, datetime(2026, 9, 22, 1, 0, tzinfo=UTC), True, id="first_attempt_of_a_due_refresh"),
        pytest.param(
            True, datetime(2026, 9, 29, 1, 31, tzinfo=UTC), False, id="retry_after_the_wipe_moved_the_due_time"
        ),
        # A 1-day interval at 03:00: the 01:31 wipe moved the due time to 03:00 the same day, which is within the
        # slack of a retry at 02:11.
        pytest.param(
            True, datetime(2026, 9, 22, 3, 0, tzinfo=UTC), False, id="retry_after_a_wipe_before_the_chosen_time"
        ),
        pytest.param(False, datetime(2026, 9, 22, 1, 0, tzinfo=UTC), False, id="run_not_marked_as_a_refresh"),
    ],
)
def test_a_scheduled_full_refresh_resets_only_while_the_schema_is_due(
    scheduled_full_refresh: bool, next_full_refresh_at: datetime, expected: bool
) -> None:
    schema = ExternalDataSchema(
        sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
        sync_type_config={},
        sync_frequency_interval=timedelta(days=1),
        full_refresh_interval_days=1,
        next_full_refresh_at=next_full_refresh_at,
    )
    inputs = ImportDataActivityInputs(
        team_id=1,
        schema_id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        run_id="run",
        scheduled_full_refresh=scheduled_full_refresh,
    )

    with time_machine.travel(datetime(2026, 9, 22, 2, 11, tzinfo=UTC), tick=False):
        assert (
            _resolve_reset_pipeline(inputs, schema, job_created_at=datetime(2026, 9, 22, 1, 30, tzinfo=UTC)) is expected
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "run_reset,destination_reset_required,reset_handed_over,expected",
    [
        pytest.param(True, False, False, True, id="run_asked_for_a_reset"),
        pytest.param(False, True, False, True, id="source_asked_for_a_reset"),
        pytest.param(True, True, True, False, id="source_handed_the_reset_over"),
    ],
)
async def test_the_pipeline_deletes_the_table_only_for_a_reset_the_source_kept(
    run_reset: bool, destination_reset_required: bool, reset_handed_over: bool, expected: bool
) -> None:
    source_response = SourceResponse(
        name="users",
        items=lambda: iter(()),
        primary_keys=["id"],
        destination_reset_required=destination_reset_required,
        reset_handed_over=reset_handed_over,
    )
    pipeline_cls = mock.MagicMock()
    pipeline_cls.return_value.run = mock.AsyncMock()

    with (
        mock.patch.object(module, "_get_models", new=mock.AsyncMock()),
        mock.patch.object(module, "v3_pipeline_class", return_value=pipeline_cls),
    ):
        await module._run(
            mock.MagicMock(),
            source_response,
            mock.AsyncMock(),
            reset_pipeline=run_reset,
            control=_event_control(),
            resumable_source_manager=None,
        )

    assert pipeline_cls.call_args.args[3] is expected


_STORED_WATERMARK = datetime(2026, 6, 14, 15, 33, 31, 802833)
_QUEUED_UP_TO = datetime(2026, 6, 20, 8, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "carry_over_enabled,staged,reset_pipeline,expected_last_value,expected_resumed",
    [
        pytest.param(
            True,
            {
                "run_uuid": "wfrun-1-a1",
                "last_value": "2026-06-21T00:00:00",
                "ordered_resume_value": "2026-06-20T08:00:00",
            },
            False,
            _QUEUED_UP_TO,
            _QUEUED_UP_TO,
            id="continues_after_the_last_queued_batch",
        ),
        # The lookback of one hour applies to a run that starts from the stored watermark.
        pytest.param(
            False,
            {
                "run_uuid": "wfrun-1-a1",
                "last_value": "2026-06-21T00:00:00",
                "ordered_resume_value": "2026-06-20T08:00:00",
            },
            False,
            _STORED_WATERMARK - timedelta(hours=1),
            None,
            id="setting_off_restarts_from_the_stored_watermark",
        ),
        pytest.param(
            True,
            {
                "run_uuid": "wfrun-0-a1",
                "last_value": "2026-06-21T00:00:00",
                "ordered_resume_value": "2026-06-20T08:00:00",
            },
            False,
            _STORED_WATERMARK - timedelta(hours=1),
            None,
            id="value_of_an_earlier_workflow_run_is_not_used",
        ),
        pytest.param(
            True,
            {"run_uuid": "wfrun-1-a1", "last_value": "2026-06-21T00:00:00"},
            False,
            _STORED_WATERMARK - timedelta(hours=1),
            None,
            id="earlier_attempt_recorded_no_value",
        ),
        pytest.param(
            True,
            {
                "run_uuid": "wfrun-1-a1",
                "last_value": "2026-06-21T00:00:00",
                "ordered_resume_value": "2026-06-20T08:00:00",
            },
            True,
            None,
            None,
            id="reset_reads_everything",
        ),
    ],
)
async def test_an_interrupted_incremental_import_continues_after_its_last_queued_batch(
    carry_over_enabled: bool,
    staged: dict[str, Any],
    reset_pipeline: bool,
    expected_last_value: datetime | None,
    expected_resumed: datetime | None,
    settings,
):
    settings.DATA_WAREHOUSE_IMPORT_WATERMARK_CARRY_OVER_ENABLED = carry_over_enabled
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    schema = _incremental_schema(is_incremental=True, lookback_seconds=3600)
    schema.sync_type_config["incremental_staged"] = staged

    with _patched_activity_reaching_run(source, schema, workflow_run_id="wfrun-1") as run_mock:
        await import_data_activity_sync(dataclasses.replace(_inputs_no_reset(), reset_pipeline=reset_pipeline))

    _, source_inputs = source.source_for_pipeline.call_args.args
    assert source_inputs.db_incremental_field_last_value == expected_last_value
    # The pipeline queues the attempt as a resume exactly when it reads after the earlier rows.
    assert run_mock.await_args.kwargs["resumed_incremental_value"] == expected_resumed
    assert run_mock.await_args.kwargs["resumed_incremental_run_uuid"] == (
        "wfrun-1-a1" if expected_resumed is not None else None
    )
    # The stored watermark moves only when the loader completes the whole run.
    assert schema.sync_type_config["incremental_field_last_value"] == "2026-06-14T15:33:31.802833"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handoffs_are_free,made_progress",
    [(True, False), (True, True), (False, False)],
    ids=["free_without_progress", "free_with_progress", "retry"],
)
async def test_a_free_handoff_is_a_result_and_any_other_handoff_is_a_retry(
    handoffs_are_free: bool, made_progress: bool
):
    error = WorkerShuttingDownError("5", "import_data_activity_sync", "data-warehouse-task-queue", 2, "wf", "wt")
    inputs = dataclasses.replace(_inputs_no_reset(), handoffs_are_free=handoffs_are_free, prior_attempts=4)

    async def import_then_hand_off(_inputs, _logger, _control, progress):
        if made_progress:
            progress.mark("resume_commit")
            progress.record_handoff_reason("progress")
        raise error

    with (
        mock.patch.object(module, "tag_queries"),
        mock.patch.object(module, "report_heartbeat_timeout"),
        mock.patch.object(module, "temporal_run_control", return_value=_event_control()),
        mock.patch.object(module, "aworkload_reporting", return_value=_FakeAsyncCM()),
        mock.patch.object(module, "run_extraction", new=mock.AsyncMock(side_effect=import_then_hand_off)),
        mock.patch.object(module, "current_activity_attempt", return_value=2),
    ):
        if handoffs_are_free:
            result = await import_data_activity_sync(inputs)
            # The workflow adds the attempts up, so it needs the attempt number of this execution only.
            assert result == {
                "should_trigger_cdp_producer": False,
                "handed_off": True,
                "handoff_attempts_used": 2,
                "handoff_made_progress": made_progress,
                "handoff_reason": "progress" if made_progress else "unknown",
            }
        else:
            with pytest.raises(WorkerShuttingDownError):
                await import_data_activity_sync(inputs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "behavior,handoffs_are_free,expected_outcome",
    [
        ("completes", False, "completed"),
        ("hands_off", True, "handed_off"),
        ("hands_off", False, "handed_off"),
        ("raises", False, "failed"),
        ("cancelled", False, "cancelled"),
    ],
)
async def test_each_attempt_records_one_duration_with_its_outcome(
    behavior: str, handoffs_are_free: bool, expected_outcome: str
):
    shutdown = WorkerShuttingDownError("5", "import_data_activity_sync", "data-warehouse-task-queue", 2, "wf", "wt")

    async def import_attempt(_inputs, _logger, _control, _progress):
        module._attempt_source_type.set("MongoDB")
        if behavior == "hands_off":
            raise shutdown
        if behavior == "raises":
            raise ValueError("boom")
        if behavior == "cancelled":
            raise asyncio.CancelledError()
        return {"should_trigger_cdp_producer": False}

    inputs = dataclasses.replace(_inputs_no_reset(), handoffs_are_free=handoffs_are_free)

    with (
        mock.patch.object(module, "tag_queries"),
        mock.patch.object(module, "report_heartbeat_timeout"),
        mock.patch.object(module, "temporal_run_control", return_value=_event_control()),
        mock.patch.object(module, "aworkload_reporting", return_value=_FakeAsyncCM()),
        mock.patch.object(module, "run_extraction", new=mock.AsyncMock(side_effect=import_attempt)),
        mock.patch.object(module, "current_activity_attempt", return_value=1),
        mock.patch.object(module, "get_import_attempt_duration_metric") as metric_mock,
        mock.patch.object(module.activity, "in_activity", return_value=True),
    ):
        if behavior == "completes" or (behavior == "hands_off" and handoffs_are_free):
            await import_data_activity_sync(inputs)
        else:
            expected_error = {
                "hands_off": WorkerShuttingDownError,
                "raises": ValueError,
                "cancelled": asyncio.CancelledError,
            }[behavior]
            with pytest.raises(expected_error):
                await import_data_activity_sync(inputs)

    metric_mock.assert_called_once_with("MongoDB", expected_outcome)
    metric_mock.return_value.record.assert_called_once()
    assert metric_mock.return_value.record.call_args.args[0] >= 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preemption_enabled,handoffs_are_free,carry_over_enabled,expected",
    [
        pytest.param(
            True,
            True,
            True,
            PreemptionConfig(quiet_period_seconds=45.0, watermark_carry_over_enabled=True),
            id="on_for_a_run_with_free_handoffs",
        ),
        pytest.param(
            True,
            True,
            False,
            PreemptionConfig(quiet_period_seconds=45.0, watermark_carry_over_enabled=False),
            id="carry_over_setting_reaches_the_pipeline",
        ),
        # A preempted run that uses a retry attempt for each hand-off fails after a few deploys.
        pytest.param(True, False, True, None, id="off_when_a_handoff_uses_a_retry_attempt"),
        pytest.param(False, True, True, None, id="off_by_default"),
    ],
)
async def test_the_pipeline_preempts_only_with_the_setting_on_and_free_handoffs(
    preemption_enabled: bool,
    handoffs_are_free: bool,
    carry_over_enabled: bool,
    expected: PreemptionConfig | None,
    settings,
):
    settings.DATA_WAREHOUSE_IMPORT_PREEMPTION_ENABLED = preemption_enabled
    settings.DATA_WAREHOUSE_IMPORT_PREEMPTION_QUIET_PERIOD_SECONDS = 45.0
    settings.DATA_WAREHOUSE_IMPORT_WATERMARK_CARRY_OVER_ENABLED = carry_over_enabled
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    schema = _incremental_schema(is_incremental=True, lookback_seconds=None)

    with _patched_activity_reaching_run(source, schema, workflow_run_id="wfrun-1") as run_mock:
        await import_data_activity_sync(dataclasses.replace(_inputs_no_reset(), handoffs_are_free=handoffs_are_free))

    assert run_mock.await_args.kwargs["preemption"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handoffs_are_free,grace,shutdown_grace,expected",
    [
        pytest.param(True, 7200, 0.0, RideOutConfig(grace_seconds=7200.0, max_seconds=1800.0), id="on"),
        # The ride-out starts when the shutdown grace ends, so its deadline leaves that time out.
        pytest.param(
            True, 7200, 60.0, RideOutConfig(grace_seconds=7140.0, max_seconds=1800.0), id="after_shutdown_grace"
        ),
        # The worker falls back to a five-minute graceful shutdown when the setting is unset.
        pytest.param(True, None, 0.0, RideOutConfig(grace_seconds=300.0, max_seconds=1800.0), id="no_grace_period"),
        # Holding the worker past the deadline on the retry path would cost an attempt at the hand-off.
        pytest.param(False, 7200, 0.0, None, id="off_when_a_handoff_uses_a_retry_attempt"),
    ],
)
async def test_the_pipeline_rides_out_only_with_free_handoffs(
    handoffs_are_free: bool,
    grace: int | None,
    shutdown_grace: float,
    expected: RideOutConfig | None,
    settings,
):
    settings.DATA_WAREHOUSE_IMPORT_RIDE_OUT_MAX_SECONDS = 1800.0
    settings.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS = grace
    settings.DATA_WAREHOUSE_IMPORT_SHUTDOWN_GRACE_SECONDS = shutdown_grace
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    schema = _incremental_schema(is_incremental=True, lookback_seconds=None)

    with _patched_activity_reaching_run(source, schema, workflow_run_id="wfrun-1") as run_mock:
        await import_data_activity_sync(dataclasses.replace(_inputs_no_reset(), handoffs_are_free=handoffs_are_free))

    assert run_mock.await_args.kwargs["ride_out"] == expected
    assert isinstance(run_mock.await_args.kwargs["progress"], DurableProgress)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "grace_setting,graceful_timeout,expected",
    [
        pytest.param(60.0, 7200, 60.0, id="default"),
        pytest.param(0.0, 7200, 0.0, id="zero_hands_off_at_the_signal"),
        # The hand-off after the grace keeps at least half the graceful shutdown timeout.
        pytest.param(600.0, None, 150.0, id="capped_at_half_the_default_timeout"),
        pytest.param(-5.0, 7200, 0.0, id="negative_is_no_grace"),
    ],
)
async def test_the_shutdown_grace_reaches_the_monitor_and_the_pipeline(
    grace_setting: float, graceful_timeout: int | None, expected: float, settings
):
    settings.DATA_WAREHOUSE_IMPORT_SHUTDOWN_GRACE_SECONDS = grace_setting
    settings.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS = graceful_timeout
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.source_for_pipeline.return_value = mock.MagicMock()
    schema = _incremental_schema(is_incremental=True, lookback_seconds=None)

    with (
        _patched_activity_reaching_run(source, schema, workflow_run_id="wfrun-1") as run_mock,
        mock.patch.object(
            module,
            "temporal_run_control",
            side_effect=lambda grace: dataclasses.replace(_event_control(), shutdown_grace_seconds=grace),
        ) as control_factory,
    ):
        await import_data_activity_sync(_inputs_no_reset())

    control_factory.assert_called_once_with(expected)
    assert run_mock.await_args.kwargs["shutdown_grace_seconds"] == expected


@parameterized.expand(
    [
        ("no_checkpoint_past_the_allowance", True, PROGRESSLESS_RESUMABLE_ATTEMPTS + 1, False, True),
        ("checkpoint_past_the_allowance", True, PROGRESSLESS_RESUMABLE_ATTEMPTS + 1, True, False),
        ("no_checkpoint_inside_the_allowance", True, PROGRESSLESS_RESUMABLE_ATTEMPTS, False, False),
        ("first_attempt", True, 1, False, False),
        # A smaller cap was chosen knowing each attempt restarts, so it stands.
        ("not_on_the_resumable_cap", False, PROGRESSLESS_RESUMABLE_ATTEMPTS + 5, False, False),
    ]
)
def test_the_progressless_stand_down_needs_a_spent_resumable_cap(
    _name: str, on_resumable_cap: bool, attempt: int, can_resume: bool, expected: bool
):
    manager = mock.MagicMock()
    manager.can_resume.return_value = can_resume

    assert module._spent_resumable_cap_without_resuming(manager, on_resumable_cap, attempt) is expected


def test_a_source_with_no_resumable_manager_never_stands_down():
    assert module._spent_resumable_cap_without_resuming(None, True, PROGRESSLESS_RESUMABLE_ATTEMPTS + 5) is False


def test_an_unreadable_checkpoint_keeps_the_run_retrying():
    # A Redis blip must not end a run's retries, or one unavailable dependency of ours fails syncs.
    manager = mock.MagicMock()
    manager.can_resume.side_effect = redis_exceptions.ConnectionError("redis is down")

    assert module._spent_resumable_cap_without_resuming(manager, True, PROGRESSLESS_RESUMABLE_ATTEMPTS + 5) is False


@pytest.mark.asyncio
async def test_a_spent_progressless_cap_stops_retrying_but_keeps_the_real_error():
    # The finalizer classifies `internal_error` to pick the customer-facing message, so losing the
    # cause here would replace a connection failure with this decision.
    error = Exception('connection to server at "10.0.0.1", port 5432 failed: server closed the connection unexpectedly')
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = {"server closed the connection unexpectedly"}

    manager = mock.MagicMock()
    manager.can_resume.return_value = False

    logger = mock.MagicMock()
    logger.ainfo = mock.AsyncMock()
    logger.awarning = mock.AsyncMock()
    logger.aexception = mock.AsyncMock()
    logger.adebug = mock.AsyncMock()

    with (
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source),
        mock.patch.object(module, "current_import_attempt", return_value=PROGRESSLESS_RESUMABLE_ATTEMPTS + 1),
    ):
        with pytest.raises(NonRetryableException) as exc_info:
            await module._handle_import_error(
                mock.MagicMock(),
                logger,
                error,
                resumable_source_manager=manager,
                on_resumable_retry_budget=True,
            )

    assert exc_info.value.__cause__ is error
    logger.aexception.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_non_retryable_error_keeps_its_own_give_up_path():
    # The source's own policy disables the schema and shows its own message, so the stand-down
    # must not pre-empt it and turn an actionable credential error into a bare failure.
    error = Exception("password authentication failed for user")
    source = mock.MagicMock(spec=SimpleSource)
    source.get_non_retryable_errors.return_value = {"password authentication failed": "Check your password."}
    source.get_retryable_errors.return_value = set()

    manager = mock.MagicMock()
    manager.can_resume.return_value = False

    logger = mock.MagicMock()
    logger.adebug = mock.AsyncMock()

    with (
        mock.patch.object(module.SourceRegistry, "get_source", return_value=source),
        mock.patch.object(module, "current_import_attempt", return_value=PROGRESSLESS_RESUMABLE_ATTEMPTS + 1),
        mock.patch.object(module, "handle_non_retryable_error", new=mock.AsyncMock()) as handle_mock,
    ):
        handle_mock.side_effect = NonRetryableException()
        with pytest.raises(NonRetryableException):
            await module._handle_import_error(
                mock.MagicMock(),
                logger,
                error,
                resumable_source_manager=manager,
                on_resumable_retry_budget=True,
            )

    handle_mock.assert_awaited_once()


def _v3_model(status: str) -> mock.MagicMock:
    model = mock.MagicMock()
    model.pipeline_version = ExternalDataJob.PipelineVersion.V3
    model.status = status
    model.pipeline.source_type = "MongoDB"
    model.pipeline.job_inputs = {}
    model.pipeline.credentials_integration_id = None
    model.folder_path = mock.Mock(return_value="dataset")
    return model


def _extracting_source() -> mock.MagicMock:
    source = mock.MagicMock(spec=SimpleSource)
    source.parse_config.return_value = {}
    source.get_non_retryable_errors.return_value = {}
    source.get_retryable_errors.return_value = set()
    source.get_required_parent_schemas.return_value = []
    source.source_for_pipeline.return_value = mock.MagicMock()
    return source


@pytest.mark.asyncio
@pytest.mark.parametrize("control_shape", ["temporal", "event"])
@pytest.mark.parametrize(
    "attempt,status,short_circuits",
    [
        pytest.param(2, ExternalDataJob.Status.COMPLETED, True, id="retry_of_a_completed_job"),
        pytest.param(3, ExternalDataJob.Status.FAILED, True, id="retry_of_a_failed_job"),
        pytest.param(1, ExternalDataJob.Status.COMPLETED, False, id="first_attempt"),
        pytest.param(2, ExternalDataJob.Status.RUNNING, False, id="retry_of_a_running_job"),
    ],
)
async def test_a_retry_of_a_terminal_v3_job_does_not_extract_again(
    control_shape: str, attempt: int, status: str, short_circuits: bool
) -> None:
    source = _extracting_source()
    control = _temporal_control(attempt=attempt) if control_shape == "temporal" else _event_control(attempt=attempt)

    with (
        _patched_activity(source, model=_v3_model(status)),
        mock.patch.object(module, "_run", new=mock.AsyncMock(return_value=_FULL_SYNC_RESULT)),
    ):
        result = await module.run_extraction(_inputs(), module.LOGGER.bind(), control)

    if short_circuits:
        assert result == {"should_trigger_cdp_producer": False, "consumer_manages_job_status": True}
        source.source_for_pipeline.assert_not_called()
    else:
        assert result is _FULL_SYNC_RESULT


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown_requested", [False, True], ids=["running", "shutdown_requested"])
async def test_a_run_outside_an_activity_takes_its_ids_and_shutdown_from_the_control(
    shutdown_requested: bool,
) -> None:
    built: list[dict[str, Any]] = []

    class _BatchBoundaryPipeline:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._shutdown_monitor = args[4]
            built.append(kwargs)

        async def run(self) -> Any:
            self._shutdown_monitor.raise_if_is_worker_shutdown()
            return _FULL_SYNC_RESULT

    event = asyncio.Event()
    if shutdown_requested:
        event.set()
    models = mock.MagicMock()
    models.job.pipeline_version = ExternalDataJob.PipelineVersion.V3

    with (
        _patched_activity(_extracting_source(), model=_v3_model(ExternalDataJob.Status.RUNNING)),
        mock.patch.object(module, "_get_models", new=mock.AsyncMock(return_value=models)),
        mock.patch.object(module, "v3_pipeline_class", return_value=_BatchBoundaryPipeline),
    ):
        run = module.run_extraction(_inputs(), module.LOGGER.bind(), _event_control(event, attempt=2))
        if shutdown_requested:
            with pytest.raises(WorkerShuttingDownError) as exc_info:
                await run
            assert exc_info.value.workflow_id == "wf-1"
        else:
            assert await run is _FULL_SYNC_RESULT

    assert len(built) == 1
    assert {key: built[0][key] for key in ("attempt", "workflow_id", "workflow_run_id")} == {
        "attempt": 2,
        "workflow_id": "wf-1",
        "workflow_run_id": "job-1",
    }
