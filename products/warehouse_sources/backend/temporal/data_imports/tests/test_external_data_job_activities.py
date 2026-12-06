import typing
import asyncio
import datetime as dt
import contextlib

import pytest
from posthog.test.base import BaseTest
from unittest import mock

from django.db import OperationalError
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from temporalio.exceptions import ApplicationError, CancelledError, TimeoutError, TimeoutType
from temporalio.testing import ActivityEnvironment

from posthog.models import Organization, Team
from posthog.temporal.common.shutdown import WorkerShuttingDownError
from posthog.temporal.utils import ExternalDataWorkflowInputs

from products.data_warehouse.backend.facade.api import update_external_job_status as real_update_external_job_status
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.ssh_tunnel import SSH_GATEWAY_CLOSED_BEFORE_BANNER_ERROR
from products.warehouse_sources.backend.temporal.data_imports.external_data_job import (
    CANCELLED_RUN_MESSAGE,
    IMPORT_ACTIVITY_TYPE,
    RAILWAY_PROXY_CONNECTION_MESSAGE,
    SSH_GATEWAY_KEPT_CLOSING_MESSAGE,
    SYNC_RUN_STALLED_MESSAGE,
    SYNC_RUN_TOO_LONG_MESSAGE,
    TRANSIENT_CONNECT_DROPPED_MESSAGE,
    TRANSIENT_EGRESS_MESSAGE,
    TRANSIENT_POOLER_MESSAGE,
    TRANSIENT_SOURCE_CONNECTION_MESSAGE,
    TRANSIENT_SOURCE_ERROR_MESSAGE,
    TRANSIENT_SSH_GATEWAY_BUSY_MESSAGE,
    TRANSIENT_SSH_TUNNEL_CONNECT_DROPPED_MESSAGE,
    TRANSIENT_VENDOR_UNAVAILABLE_MESSAGE,
    UNEXPECTED_ERROR_MESSAGE,
    WORKER_RESTART_ERROR_MESSAGE,
    Any_Source_Errors,
    FailureKind,
    FailureOutcome,
    UpdateExternalDataJobStatusInputs,
    _customer_facing_error,
    _is_app_db_failure,
    _non_retryable_error_message,
    classify_failure,
    trigger_schedule_buffer_one_activity,
    update_external_data_job_model,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    BillingLimitsWillBeReachedException,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.ops import (
    OBJECT_STORE_TRANSIENT_MESSAGE,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.test.test_delta_errors import (
    OWN_BUCKET,
    OWN_BUCKET_LIST_FORBIDDEN,
    OWN_BUCKET_REDIRECT_WITHOUT_LOCATION,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.errors import (
    ACCESS_DENIED_ERROR,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.rest_client import (
    RESTClientRetryableError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.source import (
    _MONGO_NOT_AUTHORIZED_MESSAGE,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import (
    XMIN_AS_INCREMENTAL_FIELD_ERROR,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import (
    _CONNECTION_LIMIT_EXHAUSTED_MESSAGE,
    _CUSTOM_ACCESS_DENIAL_ERROR,
    PostgresSource,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.redshift.source import RedshiftSource
from products.warehouse_sources.backend.temporal.data_imports.util import NonRetryableException
from products.warehouse_sources.backend.types import ExternalDataJobStatus, ExternalDataSourceType
from products.warehouse_sources.sources.amazon_s3.source import AmazonS3Source


class TestCustomerFacingError(SimpleTestCase):
    def test_strips_leaked_internal_exception_class_name(self) -> None:
        # Temporal wraps a driver connection drop as an ApplicationError whose str() is
        # "<ClassName>: <message>". The customer-facing latest_error must be the message alone,
        # not the internal class name.
        message = "connection failed: server closed the connection unexpectedly"
        cause = ApplicationError(message, type="OperationalError")
        assert _customer_facing_error(cause) == message

    @parameterized.expand(
        [
            (
                "rest_client",
                ApplicationError("HTTP 503 for https://api.example.com/usage", type="RESTClientRetryableError"),
            ),
            (
                "vendor_retry",
                ApplicationError("HTTP 503 for https://api.example.com/usage", type="RetryableHTTPError"),
            ),
            ("raised_outside_an_activity", RESTClientRetryableError("HTTP 503 for https://api.example.com/usage")),
        ]
    )
    def test_retryable_rest_error_becomes_a_friendly_message(self, _name: str, cause: BaseException) -> None:
        # A REST source that exhausts its retries on an HTTP 429/5xx surfaces as an ApplicationError
        # typed RESTClientRetryableError, whose message is a raw string like "HTTP 503 for <url>".
        # The customer must read a friendly message, not the raw HTTP status.
        assert _customer_facing_error(cause) == TRANSIENT_SOURCE_ERROR_MESSAGE

    def test_falls_back_to_str_when_cause_has_no_message(self) -> None:
        assert _customer_facing_error(ValueError("connection reset")) == "connection reset"

    def test_cancelled_run_does_not_surface_the_bare_cancelled_word(self) -> None:
        # A superseded/paused run cancels the activity; its cause is a CancelledError whose message
        # is the bare word "Cancelled". The customer must get a readable message instead.
        result = _customer_facing_error(CancelledError())
        assert result == CANCELLED_RUN_MESSAGE
        assert result != "Cancelled"

    def test_missing_cause_does_not_show_the_customer_none(self) -> None:
        assert _customer_facing_error(None) == UNEXPECTED_ERROR_MESSAGE

    @parameterized.expand(
        [
            ("import_start_to_close", TimeoutType.START_TO_CLOSE, IMPORT_ACTIVITY_TYPE, SYNC_RUN_TOO_LONG_MESSAGE),
            (
                "import_schedule_to_close",
                TimeoutType.SCHEDULE_TO_CLOSE,
                IMPORT_ACTIVITY_TYPE,
                SYNC_RUN_TOO_LONG_MESSAGE,
            ),
            ("import_heartbeat", TimeoutType.HEARTBEAT, IMPORT_ACTIVITY_TYPE, SYNC_RUN_STALLED_MESSAGE),
            ("import_schedule_to_start", TimeoutType.SCHEDULE_TO_START, IMPORT_ACTIVITY_TYPE, SYNC_RUN_STALLED_MESSAGE),
            ("import_unknown", None, IMPORT_ACTIVITY_TYPE, SYNC_RUN_STALLED_MESSAGE),
            # Job creation and the billing check have a one-minute budget, so running past it is a slow
            # step on our side, not a table too large to sync.
            (
                "create_job_start_to_close",
                TimeoutType.START_TO_CLOSE,
                "create_external_data_job_model_activity",
                SYNC_RUN_STALLED_MESSAGE,
            ),
            (
                "billing_check_schedule_to_close",
                TimeoutType.SCHEDULE_TO_CLOSE,
                "check_billing_limits_activity",
                SYNC_RUN_STALLED_MESSAGE,
            ),
            ("no_activity_type", TimeoutType.START_TO_CLOSE, None, SYNC_RUN_STALLED_MESSAGE),
        ]
    )
    def test_timed_out_activity_does_not_surface_temporals_own_wording(
        self, _name: str, timeout_type: TimeoutType | None, activity_type: str | None, expected: str
    ) -> None:
        # Temporal's message for a timed-out activity is "activity <Budget> timeout", which names our
        # orchestration and gives the customer nothing to act on.
        cause = TimeoutError("activity StartToClose timeout", type=timeout_type, last_heartbeat_details=[])
        result = _customer_facing_error(cause, activity_type)
        assert result == expected
        assert "timeout" not in result


@pytest.mark.django_db(transaction=True)
class TestTimeoutFinalization:
    @parameterized.expand(
        [
            ("stalled", TimeoutType.HEARTBEAT, 1),
            ("over_budget", TimeoutType.START_TO_CLOSE, 2),
        ]
    )
    def test_only_import_budget_timeouts_count_as_source_failures(
        self, _name: str, timeout_type: TimeoutType, expected_failed_runs: int
    ) -> None:
        org = Organization.objects.create(name="org")
        team = Team.objects.create(organization=org, name="team")
        source = ExternalDataSource.objects.create(team=team, source_type=ExternalDataSourceType.POSTGRES.value)
        schema = ExternalDataSchema.objects.create(
            team=team, source=source, name="table", status=ExternalDataSchema.Status.RUNNING
        )
        schema.note_failed_run(dt.datetime.now(dt.UTC))
        schema.save(update_fields=["sync_type_config"])
        job = ExternalDataJob.objects.create(
            team=team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING, rows_synced=0
        )

        cause = TimeoutError("activity timed out", type=timeout_type, last_heartbeat_details=[])
        inputs = UpdateExternalDataJobStatusInputs(
            team_id=team.id,
            job_id=str(job.id),
            schema_id=str(schema.id),
            source_id=str(source.id),
            status=ExternalDataJob.Status.FAILED,
            internal_error=str(cause),
            latest_error=_customer_facing_error(cause, IMPORT_ACTIVITY_TYPE),
        )
        module = "products.warehouse_sources.backend.temporal.data_imports.external_data_job"
        jobs_module = "products.data_warehouse.backend.logic.external_data_source.jobs"

        with (
            mock.patch(f"{module}.get_rows", return_value=0),
            mock.patch(f"{module}.finish_row_tracking"),
            mock.patch("posthoganalytics.capture"),
            mock.patch(f"{jobs_module}.emit_data_import_app_metrics"),
            mock.patch(f"{jobs_module}.schedule_external_data_failure_digest"),
        ):
            asyncio.run(ActivityEnvironment().run(update_external_data_job_model, inputs))

        job.refresh_from_db()
        schema.refresh_from_db()
        assert job.status == ExternalDataJob.Status.FAILED
        assert schema.status == ExternalDataSchema.Status.FAILED
        assert schema.failed_runs_in_a_row == expected_failed_runs


def _as_temporal_failure(error: BaseException | None) -> ApplicationError | None:
    """The `ApplicationError` chain Temporal hands the workflow for an error raised in an activity."""
    if error is None:
        return None
    converted = ApplicationError(str(error), type=type(error).__name__)
    converted.__cause__ = _as_temporal_failure(error.__cause__)
    return converted


def _non_retryable(wrapped: BaseException) -> NonRetryableException:
    error = NonRetryableException("Sync stopped after repeated failures")
    error.__cause__ = wrapped
    return error


_SHUTDOWN = WorkerShuttingDownError("job-1", "sync.extract", "warehouse-extract", 2, "wf-1", "external-data-job")


class TestClassifyFailure(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "shutdown_on_v3",
                _SHUTDOWN,
                True,
                FailureOutcome(
                    kind=FailureKind.WORKER_SHUTDOWN,
                    status=ExternalDataJob.Status.FAILED,
                    internal_error=f"WorkerShuttingDownError: {_SHUTDOWN}",
                    latest_error=WORKER_RESTART_ERROR_MESSAGE,
                ),
            ),
            (
                "shutdown_on_v2",
                _SHUTDOWN,
                False,
                FailureOutcome(kind=FailureKind.WORKER_SHUTDOWN, status=None, internal_error=None, latest_error=None),
            ),
            (
                "billing_limit",
                BillingLimitsWillBeReachedException("Your rows would pass the billing limit"),
                True,
                FailureOutcome(
                    kind=FailureKind.BILLING_LIMIT_TOO_LOW,
                    status=ExternalDataJob.Status.BILLING_LIMIT_TOO_LOW,
                    internal_error=None,
                    latest_error=None,
                ),
            ),
            (
                "non_retryable_reports_the_wrapped_error",
                _non_retryable(OperationalError("password authentication failed for user")),
                True,
                FailureOutcome(
                    kind=FailureKind.NON_RETRYABLE,
                    status=ExternalDataJob.Status.FAILED,
                    internal_error="OperationalError: password authentication failed for user",
                    latest_error="password authentication failed for user",
                ),
            ),
            (
                "retryable_source_error",
                RESTClientRetryableError("HTTP 503 for https://api.example.com/usage"),
                True,
                FailureOutcome(
                    kind=FailureKind.OTHER,
                    status=ExternalDataJob.Status.FAILED,
                    internal_error="RESTClientRetryableError: HTTP 503 for https://api.example.com/usage",
                    latest_error=TRANSIENT_SOURCE_ERROR_MESSAGE,
                ),
            ),
            (
                "missing_cause",
                None,
                True,
                FailureOutcome(
                    kind=FailureKind.OTHER,
                    status=ExternalDataJob.Status.FAILED,
                    internal_error="None",
                    latest_error=UNEXPECTED_ERROR_MESSAGE,
                ),
            ),
        ]
    )
    def test_a_plain_error_classifies_like_its_temporal_failure(
        self, _name: str, error: BaseException | None, is_v3: bool, expected: FailureOutcome
    ) -> None:
        # The workflow sees the ApplicationError Temporal made of the error. A run outside an
        # activity has only the error itself. Both must finalize the job the same way.
        assert classify_failure(_as_temporal_failure(error), is_v3=is_v3) == expected
        assert classify_failure(error, is_v3=is_v3) == expected


class TestIsAppDbFailure(SimpleTestCase):
    @parameterized.expand(
        [
            # A pooled connection left on a demoted standby by a failover. Ours, and it clears.
            ("failover", "InternalError", "cannot execute UPDATE in a read-only transaction", True),
            # Django reports a corrupted index under the same class name. That one is a defect, so
            # it must not be labeled a passing outage and told to wait for the next run.
            ("corrupted_index", "InternalError", 'index "posthog_team_pkey" contains a zero page', False),
            # psycopg raises the source-side read-only condition under its own class name, which is
            # how a customer's write-on-read view stays the customer's to fix.
            ("source_side", "ReadOnlySqlTransaction", "cannot execute INSERT in a read-only transaction", False),
        ]
    )
    def test_only_the_failover_case_counts_as_ours(
        self, _name: str, exc_type: str, message: str, expected: bool
    ) -> None:
        # str(ApplicationError) is what the workflow stores as internal_error, so build the input
        # the same way rather than hand-writing the prefix this depends on.
        assert _is_app_db_failure(str(ApplicationError(message, type=exc_type))) is expected


class TestNonRetryableErrorMessage(SimpleTestCase):
    @parameterized.expand(
        [
            # Each class-name or broad key below has a None value and sits before the entry that
            # carries the message, so a first-match pick showed the customer the raw driver text.
            (
                "postgres_table_permission",
                PostgresSource,
                "InsufficientPrivilege",
                "permission denied for table orders",
                "GRANT SELECT",
            ),
            (
                "postgres_schema_permission",
                PostgresSource,
                "InsufficientPrivilege",
                "permission denied for schema analytics",
                "USAGE",
            ),
            (
                "redshift_relation_permission",
                RedshiftSource,
                "InsufficientPrivilege",
                "permission denied for relation orders",
                "Redshift reported",
            ),
            (
                "postgres_xmin_as_incremental_field",
                PostgresSource,
                "ValueError",
                XMIN_AS_INCREMENTAL_FIELD_ERROR,
                "choose a different incremental field",
            ),
        ]
    )
    def test_a_none_entry_does_not_hide_a_later_message(
        self, _name: str, source_cls: type, exc_type: str, message: str, expected_fragment: str
    ) -> None:
        errors = {**Any_Source_Errors, **source_cls().get_non_retryable_errors()}
        result = _non_retryable_error_message(errors, str(ApplicationError(message, type=exc_type)))
        assert result is not None
        assert expected_fragment in result
        assert "orders" not in result and "analytics" not in result

    def test_an_error_only_none_entries_match_keeps_no_message(self) -> None:
        errors = {**Any_Source_Errors, **PostgresSource().get_non_retryable_errors()}
        internal_error = str(ApplicationError("table orders is gone", type="NoSuchTableError"))
        assert _non_retryable_error_message(errors, internal_error) is None


class TestTriggerScheduleBufferOneActivity(BaseTest):
    @parameterized.expand([("billable", True), ("non_billable", False)])
    def test_worker_shutdown_retry_keeps_the_runs_billable_flag(self, _name: str, billable: bool):
        source = ExternalDataSource.objects.create(team=self.team)
        schema = ExternalDataSchema.objects.create(team=self.team, source=source, name="table")

        env = ActivityEnvironment()
        ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJob.Status.RUNNING,
            rows_synced=0,
            billable=billable,
            workflow_id=env.info.workflow_id,
            workflow_run_id=env.info.workflow_run_id,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.sync_connect"
            ) as mock_connect,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.trigger_schedule_buffer_one"
            ) as mock_trigger_schedule,
        ):
            client = mock.AsyncMock()
            mock_connect.return_value = client

            env.run(trigger_schedule_buffer_one_activity, str(schema.id))

        if billable:
            mock_trigger_schedule.assert_called_once_with(mock.ANY, str(schema.id))
            client.start_workflow.assert_not_called()
            return

        # The schedule's stored action is always billable, so a non-billable run has to resume ad-hoc.
        mock_trigger_schedule.assert_not_called()
        inputs = client.start_workflow.call_args.args[1]
        assert isinstance(inputs, ExternalDataWorkflowInputs)
        assert inputs.billable is False
        assert inputs.external_data_schema_id == schema.id


class TestUpdateExternalDataJobModelActivity(BaseTest):
    def test_leftover_tracked_rows_on_completed_job_are_not_captured_as_an_exception(self) -> None:
        # rows_to_sync is a pre-extraction COUNT(*) estimate that can race with concurrent
        # changes on the source table, so a small leftover on a completed job is expected and
        # must not be reported to error tracking as a bug.
        env = ActivityEnvironment()
        inputs = UpdateExternalDataJobStatusInputs(
            team_id=self.team.id,
            job_id="019fde98-0727-0000-3f05-9991b4c84155",
            schema_id="019fde98-0727-0000-3f05-9991b4c84156",
            source_id="019fde98-0727-0000-3f05-9991b4c84157",
            status=ExternalDataJob.Status.COMPLETED,
            internal_error=None,
            latest_error=None,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_rows",
                return_value=1,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.finish_row_tracking"
            ) as mock_finish_row_tracking,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.capture_exception"
            ) as mock_capture_exception,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_external_job_status"
            ) as mock_update_job_status,
        ):
            asyncio.run(env.run(update_external_data_job_model, inputs))

        mock_capture_exception.assert_not_called()
        mock_finish_row_tracking.assert_called_once_with(self.team.id, inputs.schema_id)
        mock_update_job_status.assert_called_once()

    @parameterized.expand(
        [
            ("completed", ExternalDataJob.Status.COMPLETED, True),
            ("failed", ExternalDataJob.Status.FAILED, False),
            ("billing_limit", ExternalDataJob.Status.BILLING_LIMIT_REACHED, False),
        ]
    )
    def test_resumes_a_schedule_paused_for_an_ad_hoc_run_only_on_completion(
        self, _name: str, status: ExternalDataJobStatus, expect_resume: bool
    ) -> None:
        env = ActivityEnvironment()
        inputs = UpdateExternalDataJobStatusInputs(
            team_id=self.team.id,
            job_id="019fde98-0727-0000-3f05-9991b4c84155",
            schema_id="019fde98-0727-0000-3f05-9991b4c84156",
            source_id="019fde98-0727-0000-3f05-9991b4c84157",
            status=status,
            internal_error=None,
            latest_error=None,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_rows",
                return_value=0,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.finish_row_tracking"
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_external_job_status"
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.resume_schedule_after_ad_hoc_run",
                return_value=True,
            ) as mock_resume,
        ):
            asyncio.run(env.run(update_external_data_job_model, inputs))

        if expect_resume:
            mock_resume.assert_called_once_with(inputs.schema_id, self.team.id, inputs.job_id)
        else:
            mock_resume.assert_not_called()

    @parameterized.expand(
        [
            ("handed_a_token", "run-token", ["update", "release"]),
            ("no_token", None, ["update"]),
        ]
    )
    def test_releases_the_v3_lock_only_when_handed_a_token_and_after_the_status_write(
        self, _name: str, release_lock_token: str | None, expected_calls: list[str]
    ) -> None:
        env = ActivityEnvironment()
        inputs = UpdateExternalDataJobStatusInputs(
            team_id=self.team.id,
            job_id="019fde98-0727-0000-3f05-9991b4c84155",
            schema_id="019fde98-0727-0000-3f05-9991b4c84156",
            source_id="019fde98-0727-0000-3f05-9991b4c84157",
            status=ExternalDataJob.Status.FAILED,
            internal_error=None,
            latest_error=None,
            release_lock_token=release_lock_token,
        )
        calls = mock.Mock()

        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_rows",
                return_value=0,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.finish_row_tracking"
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_external_job_status",
                calls.update,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.external_data_job.release_v3_pipeline_lock",
                calls.release,
            ),
        ):
            asyncio.run(env.run(update_external_data_job_model, inputs))

        # The release must follow the status write: releasing first would let the next run start
        # while this one's terminal status is still unwritten.
        assert [call[0] for call in calls.mock_calls] == expected_calls
        if release_lock_token is not None:
            calls.release.assert_called_once_with(self.team.id, inputs.schema_id, release_lock_token)


# transaction=True commits the fixture rows: the activity resolves the schema through
# database_sync_to_async_pool, whose pool-thread connection can't see a test transaction.
@parameterized.expand(
    [
        ("plain text", "could not create the sync job", "could not create the sync job"),
        # Raw driver/vendor text can carry a NUL byte, which Postgres text columns reject
        # outright and would otherwise crash this save with a DataError.
        ("nul byte stripped", "could not create\x00 the sync job", "could not create the sync job"),
    ]
)
@pytest.mark.django_db(transaction=True)
def test_failed_finalization_with_no_job_resets_stale_running_schema(
    _name: str, latest_error: str, expected_latest_error: str
) -> None:
    # When an early activity fails before the job row is committed, no later finalization can
    # repaint the schema, so the Running status painted at trigger time would stick forever.
    org = Organization.objects.create(name="org")
    team = Team.objects.create(organization=org, name="team")
    source = ExternalDataSource.objects.create(team=team)
    schema = ExternalDataSchema.objects.create(
        team=team, source=source, name="table", status=ExternalDataSchema.Status.RUNNING
    )

    env = ActivityEnvironment()
    inputs = UpdateExternalDataJobStatusInputs(
        team_id=team.id,
        job_id=None,
        schema_id=str(schema.id),
        source_id=str(source.id),
        status=ExternalDataJob.Status.FAILED,
        internal_error=None,
        latest_error=latest_error,
        workflow_run_id="run-id-with-no-job",
    )

    with (
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_rows",
            return_value=0,
        ),
        mock.patch("products.warehouse_sources.backend.temporal.data_imports.external_data_job.finish_row_tracking"),
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.capture_exception"
        ) as mock_capture_exception,
    ):
        asyncio.run(env.run(update_external_data_job_model, inputs))

    mock_capture_exception.assert_not_called()
    schema.refresh_from_db()
    assert schema.status == ExternalDataSchema.Status.FAILED
    assert schema.latest_error == expected_latest_error


@parameterized.expand(
    [
        ("job_id_passed", True, ExternalDataJob.Status.COMPLETED),
        ("job_resolved_by_run_id", False, ExternalDataJob.Status.COMPLETED),
        ("failed_run", True, ExternalDataJob.Status.FAILED),
    ]
)
@pytest.mark.django_db(transaction=True)
def test_finalization_ignores_a_job_deleted_before_the_status_write(
    _name: str, pass_job_id: bool, status: ExternalDataJobStatus
) -> None:
    # Jobs cascade-delete with their source and schema, so a delete during the sync removes the row
    # after finalization resolved it and before the status write locks it.
    org = Organization.objects.create(name="org")
    team = Team.objects.create(organization=org, name="team")
    source = ExternalDataSource.objects.create(team=team)
    schema = ExternalDataSchema.objects.create(team=team, source=source, name="table")
    job = ExternalDataJob.objects.create(
        team=team,
        pipeline=source,
        schema=schema,
        status=ExternalDataJob.Status.RUNNING,
        rows_synced=0,
        workflow_run_id="run-whose-job-is-deleted",
    )

    def delete_job_then_update(**kwargs: typing.Any) -> ExternalDataJob:
        ExternalDataJob.objects.filter(id=job.id).delete()
        return real_update_external_job_status(**kwargs)

    env = ActivityEnvironment()
    inputs = UpdateExternalDataJobStatusInputs(
        team_id=team.id,
        job_id=str(job.id) if pass_job_id else None,
        schema_id=str(schema.id),
        source_id=str(source.id),
        status=status,
        internal_error=None,
        latest_error=None,
        workflow_run_id="run-whose-job-is-deleted",
        release_lock_token="run-token",
    )

    with (
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_rows",
            return_value=0,
        ),
        mock.patch("products.warehouse_sources.backend.temporal.data_imports.external_data_job.finish_row_tracking"),
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_external_job_status",
            delete_job_then_update,
        ),
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.release_v3_pipeline_lock",
            return_value=True,
        ) as mock_release,
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.capture_exception"
        ) as mock_capture_exception,
    ):
        asyncio.run(env.run(update_external_data_job_model, inputs))

    mock_capture_exception.assert_not_called()
    assert not ExternalDataJob.objects.filter(id=job.id).exists()
    # The run still holds the schema's V3 lock, so finalization must release it even with no job.
    mock_release.assert_called_once_with(team.id, str(schema.id), "run-token")


# transaction=True for the same reason as the test above: the activity resolves the source through
# database_sync_to_async_pool, and the pool thread's connection can't see a test transaction.
@parameterized.expand(
    [
        # A customer relation whose own definition writes while we read it (a view or trigger that
        # refreshes a materialized view). psycopg raises it on the source connection, so it reaches
        # finalization under its own class name, and both the friendly message and the disable are
        # correct.
        ("raised_by_the_source", "ReadOnlySqlTransaction", True),
        # The identical SQLSTATE 25006 wording from our own app DB after a primary failover, which
        # Django reports as InternalError. Nothing is wrong with the source, and disabling makes the
        # customer re-enable a sync our outage stopped.
        ("raised_by_our_app_db", "InternalError", False),
    ]
)
@pytest.mark.django_db(transaction=True)
def test_read_only_transaction_disables_the_schema_only_when_the_source_raised_it(
    _name: str, exc_type: str, expect_disabled: bool
) -> None:
    org = Organization.objects.create(name="org")
    team = Team.objects.create(organization=org, name="team")
    source = ExternalDataSource.objects.create(team=team, source_type=ExternalDataSourceType.POSTGRES.value)
    schema = ExternalDataSchema.objects.create(team=team, source=source, name="table")
    job = ExternalDataJob.objects.create(
        team=team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING, rows_synced=0
    )

    env = ActivityEnvironment()
    inputs = UpdateExternalDataJobStatusInputs(
        team_id=team.id,
        job_id=str(job.id),
        schema_id=str(schema.id),
        source_id=str(source.id),
        status=ExternalDataJob.Status.FAILED,
        internal_error=str(ApplicationError("cannot execute UPDATE in a read-only transaction", type=exc_type)),
        latest_error="cannot execute UPDATE in a read-only transaction",
    )

    with (
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_rows", return_value=0
        ),
        mock.patch("products.warehouse_sources.backend.temporal.data_imports.external_data_job.finish_row_tracking"),
        mock.patch("products.warehouse_sources.backend.temporal.data_imports.external_data_job.capture_exception"),
        mock.patch("posthoganalytics.capture"),
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_should_sync"
        ) as mock_update_should_sync,
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_external_job_status"
        ) as mock_update_job_status,
    ):
        asyncio.run(env.run(update_external_data_job_model, inputs))

    assert mock_update_should_sync.called is expect_disabled
    customer_message = mock_update_job_status.call_args.kwargs["latest_error"] or ""
    assert ("tries to write to your database" in customer_message) is expect_disabled


# transaction=True for the same reason as the tests above: the activity resolves the source through
# database_sync_to_async_pool, and the pool thread's connection can't see a test transaction.
@parameterized.expand(
    [
        # A busy server refuses only part of a burst, so a new source's first close stays retryable.
        ("first_run", [], False),
        ("short_streak", [TRANSIENT_SSH_GATEWAY_BUSY_MESSAGE] * 3, False),
        # A wrong port or a blocked address closes on every run, so a full streak disables the schema.
        ("full_streak", [TRANSIENT_SSH_GATEWAY_BUSY_MESSAGE] * 4, True),
        # Newest first: a run that failed for another reason ends the streak of closes.
        ("streak_broken_by_another_error", ["timeout", *[TRANSIENT_SSH_GATEWAY_BUSY_MESSAGE] * 4], False),
    ]
)
@pytest.mark.django_db(transaction=True)
def test_ssh_gateway_closed_before_banner_disables_the_schema_only_after_a_full_streak(
    _name: str, earlier_errors_newest_first: list[str], expect_disabled: bool
) -> None:
    org = Organization.objects.create(name="org")
    team = Team.objects.create(organization=org, name="team")
    source = ExternalDataSource.objects.create(team=team, source_type=ExternalDataSourceType.POSTGRES.value)
    schema = ExternalDataSchema.objects.create(team=team, source=source, name="table")
    now = dt.datetime.now(dt.UTC)
    for minutes_ago, earlier_error in enumerate(earlier_errors_newest_first, start=1):
        earlier_job = ExternalDataJob.objects.create(
            team=team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJob.Status.FAILED,
            rows_synced=0,
            latest_error=earlier_error,
        )
        # `created_at` is auto_now_add, so the order is set after the insert.
        ExternalDataJob.objects.filter(id=earlier_job.id).update(created_at=now - dt.timedelta(minutes=minutes_ago))
    job = ExternalDataJob.objects.create(
        team=team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING, rows_synced=0
    )
    internal_error = str(ApplicationError(SSH_GATEWAY_CLOSED_BEFORE_BANNER_ERROR, type="NonReportableError"))

    env = ActivityEnvironment()
    inputs = UpdateExternalDataJobStatusInputs(
        team_id=team.id,
        job_id=str(job.id),
        schema_id=str(schema.id),
        source_id=str(source.id),
        status=ExternalDataJob.Status.FAILED,
        internal_error=internal_error,
        latest_error=internal_error,
    )

    with (
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_rows", return_value=0
        ),
        mock.patch("products.warehouse_sources.backend.temporal.data_imports.external_data_job.finish_row_tracking"),
        mock.patch("posthoganalytics.capture"),
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_should_sync"
        ) as mock_update_should_sync,
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_external_job_status"
        ) as mock_update_job_status,
    ):
        asyncio.run(env.run(update_external_data_job_model, inputs))

    assert mock_update_should_sync.called is expect_disabled
    assert mock_update_job_status.call_args.kwargs["latest_error"] == (
        SSH_GATEWAY_KEPT_CLOSING_MESSAGE if expect_disabled else TRANSIENT_SSH_GATEWAY_BUSY_MESSAGE
    )


# transaction=True for the same reason as the tests above: the activity resolves the source through
# database_sync_to_async_pool, and the pool thread's connection can't see a test transaction.
@parameterized.expand(
    [
        # Our own bucket's 403 body says "not authorized", which the Postgres row-level security
        # entry and the MongoDB role entry both match. Neither source caused it.
        (
            "postgres_own_bucket_forbidden",
            ExternalDataSourceType.POSTGRES,
            OWN_BUCKET_LIST_FORBIDDEN,
            False,
            OBJECT_STORE_TRANSIENT_MESSAGE,
        ),
        (
            "mongodb_own_bucket_forbidden",
            ExternalDataSourceType.MONGODB,
            OWN_BUCKET_LIST_FORBIDDEN,
            False,
            OBJECT_STORE_TRANSIENT_MESSAGE,
        ),
        (
            "postgres_own_bucket_redirect",
            ExternalDataSourceType.POSTGRES,
            OWN_BUCKET_REDIRECT_WITHOUT_LOCATION,
            False,
            OBJECT_STORE_TRANSIENT_MESSAGE,
        ),
        # The guard must leave a genuine source-side denial alone.
        (
            "postgres_row_level_security_raise",
            ExternalDataSourceType.POSTGRES,
            "RaiseException: Access denied: No user ID provided",
            True,
            _CUSTOM_ACCESS_DENIAL_ERROR,
        ),
        (
            "mongodb_role_not_authorized",
            ExternalDataSourceType.MONGODB,
            'OperationFailure: not authorized on example_db to execute command { find: "orders" }',
            True,
            _MONGO_NOT_AUTHORIZED_MESSAGE,
        ),
        (
            "amazon_s3_customer_bucket_denied",
            ExternalDataSourceType.AMAZONS3,
            f"ObjectStorageError: {ACCESS_DENIED_ERROR} 's3://acme-uploads/exports/'. Check the access key "
            "and secret, and that the key can list and read objects in this bucket.",
            True,
            AmazonS3Source().get_non_retryable_errors()[ACCESS_DENIED_ERROR],
        ),
    ]
)
@override_settings(DATAWAREHOUSE_BUCKET=OWN_BUCKET, BUCKET_URL=f"s3://{OWN_BUCKET}")
@pytest.mark.django_db(transaction=True)
def test_warehouse_bucket_error_never_disables_the_schema_or_shows_source_copy(
    _name: str,
    source_type: ExternalDataSourceType,
    internal_error: str,
    expect_disabled: bool,
    expected_message: str,
) -> None:
    org = Organization.objects.create(name="org")
    team = Team.objects.create(organization=org, name="team")
    source = ExternalDataSource.objects.create(team=team, source_type=source_type.value)
    schema = ExternalDataSchema.objects.create(team=team, source=source, name="table")
    job = ExternalDataJob.objects.create(
        team=team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING, rows_synced=0
    )

    env = ActivityEnvironment()
    inputs = UpdateExternalDataJobStatusInputs(
        team_id=team.id,
        job_id=str(job.id),
        schema_id=str(schema.id),
        source_id=str(source.id),
        status=ExternalDataJob.Status.FAILED,
        internal_error=internal_error,
        latest_error=internal_error,
    )

    with (
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_rows", return_value=0
        ),
        mock.patch("products.warehouse_sources.backend.temporal.data_imports.external_data_job.finish_row_tracking"),
        mock.patch("products.warehouse_sources.backend.temporal.data_imports.external_data_job.capture_exception"),
        mock.patch("posthoganalytics.capture"),
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_should_sync"
        ) as mock_update_should_sync,
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_external_job_status"
        ) as mock_update_job_status,
    ):
        asyncio.run(env.run(update_external_data_job_model, inputs))

    assert mock_update_should_sync.called is expect_disabled
    status_kwargs = mock_update_job_status.call_args.kwargs
    assert status_kwargs["latest_error"] == expected_message
    # A PostHog-side failure must not count toward the source's failure streak either.
    assert status_kwargs["counts_as_source_failure"] is False


# transaction=True for the same reason as the tests above: the activity resolves the source through
# database_sync_to_async_pool, and the pool thread's connection can't see a test transaction.
@parameterized.expand(
    [
        # psycopg's connect-time wrapper around a dropped TLS session. The address is a
        # documentation-reserved one, standing in for the host the driver echoes back.
        (
            "postgres_ssl_drop_at_connect",
            ExternalDataSourceType.POSTGRES,
            'connection failed: connection to server at "198.51.100.7", port 5432 failed: '
            "SSL SYSCALL error: EOF detected",
            TRANSIENT_CONNECT_DROPPED_MESSAGE,
        ),
        # An SSH-tunneled source connects to the local end of the tunnel, so libpq names loopback.
        # The tunnel closes the connection when the SSH server cannot reach the database.
        (
            "postgres_ssh_tunnel_closed_at_connect",
            ExternalDataSourceType.POSTGRES,
            'connection failed: connection to server at "127.0.0.1", port 40123 failed: '
            "server closed the connection unexpectedly",
            TRANSIENT_SSH_TUNNEL_CONNECT_DROPPED_MESSAGE,
        ),
        # A loopback host does not claim failures that are not a connect-time drop.
        (
            "postgres_ssh_tunnel_connection_limit",
            ExternalDataSourceType.POSTGRES,
            'connection failed: connection to server at "127.0.0.1", port 40123 failed: '
            "FATAL: sorry, too many clients already",
            _CONNECTION_LIMIT_EXHAUSTED_MESSAGE,
        ),
        # The same drop on an established connection, which keeps the idle-connection copy.
        (
            "postgres_server_closed_mid_stream",
            ExternalDataSourceType.POSTGRES,
            "consuming input failed: server closed the connection unexpectedly",
            TRANSIENT_SOURCE_CONNECTION_MESSAGE,
        ),
        # A connect-time capacity refusal. The generic map has no entry for it, so the Postgres
        # source's own exhaustion message fills the gap.
        (
            "postgres_connection_limit",
            ExternalDataSourceType.POSTGRES,
            'connection failed: connection to server at "198.51.100.7", port 5432 failed: '
            "FATAL: sorry, too many clients already",
            _CONNECTION_LIMIT_EXHAUSTED_MESSAGE,
        ),
        # pymysql renders a mid-query drop as a bare code/message tuple.
        (
            "mysql_lost_connection",
            ExternalDataSourceType.MYSQL,
            "(2013, 'Lost connection to MySQL server during query')",
            TRANSIENT_SOURCE_CONNECTION_MESSAGE,
        ),
        # Supavisor refusing the connect after its own credential lookup failed.
        (
            "pooler_credential_lookup",
            ExternalDataSourceType.POSTGRES,
            "FATAL: (ECIRCUITBREAKER) failed to retrieve database credentials after multiple "
            "attempts, new connections are temporarily blocked",
            TRANSIENT_POOLER_MESSAGE,
        ),
        # PostHog's own egress proxy refusing or throttling the CONNECT.
        (
            "egress_proxy_bad_gateway",
            ExternalDataSourceType.SALESFORCE,
            "ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed: 502 Bad gateway'))",
            TRANSIENT_EGRESS_MESSAGE,
        ),
        (
            "egress_proxy_rate_limited",
            ExternalDataSourceType.STRIPE,
            "OSError('Tunnel connection failed: 429 Too Many Requests')",
            TRANSIENT_EGRESS_MESSAGE,
        ),
        # A REST source whose vendor stayed unavailable for longer than both retry layers.
        (
            "vendor_service_unavailable",
            ExternalDataSourceType.APPLESEARCHADS,
            "503 Server Error: Service Temporarily Unavailable for url: https://api.example.com/v1/things",
            TRANSIENT_VENDOR_UNAVAILABLE_MESSAGE,
        ),
        # Railway's TCP proxy, which the generic connection-drop copy would otherwise claim. Both
        # shapes are matched, because a customer configures either the proxy host or its address.
        (
            "railway_proxy_by_host",
            ExternalDataSourceType.POSTGRES,
            'connection failed: connection to server at "test.proxy.rlwy.net" (198.51.100.7), '
            "port 31234 failed: server closed the connection unexpectedly",
            RAILWAY_PROXY_CONNECTION_MESSAGE,
        ),
        (
            "railway_proxy_by_address",
            ExternalDataSourceType.POSTGRES,
            'connection failed: connection to server at "66.33.22.7", port 31234 failed: '
            "server closed the connection unexpectedly",
            RAILWAY_PROXY_CONNECTION_MESSAGE,
        ),
        # Railway's HTTP domain is not its TCP proxy, so a REST source hosted on Railway keeps the
        # copy for its own failure rather than being told to check a connection limit.
        (
            "railway_hosted_rest_api",
            ExternalDataSourceType.APPLESEARCHADS,
            "503 Server Error: Service Temporarily Unavailable for url: https://api.up.railway.app/v1/things",
            TRANSIENT_VENDOR_UNAVAILABLE_MESSAGE,
        ),
        # A hand-rolled transport's own retryable marker, which no map names for this source.
        (
            "retryable_status_marker",
            ExternalDataSourceType.GITHUB,
            "Github API error (retryable): status=500, url=https://api.example.com/repos/things",
            TRANSIENT_SOURCE_ERROR_MESSAGE,
        ),
        # A source that names its vendor for the same marker keeps that copy over the generic one.
        (
            "retryable_status_marker_with_source_copy",
            ExternalDataSourceType.STRIPE,
            "Acme API error (retryable): status=503, url=https://api.example.com/index.php",
            "Acme kept returning temporary errors.",
            {"Acme API error (retryable)": "Acme kept returning temporary errors."},
        ),
        # An SSH server at its limit of new connections closes the excess ones before its banner.
        # The schemas of one source connect at the same time, so the server serves some and refuses
        # the others. Every SQL source that tunnels must keep the schema enabled.
        *[
            (
                f"ssh_gateway_closed_before_banner_{source_type.value.lower()}",
                source_type,
                str(ApplicationError(SSH_GATEWAY_CLOSED_BEFORE_BANNER_ERROR, type="NonReportableError")),
                TRANSIENT_SSH_GATEWAY_BUSY_MESSAGE,
            )
            for source_type in (
                ExternalDataSourceType.POSTGRES,
                ExternalDataSourceType.MYSQL,
                ExternalDataSourceType.MSSQL,
                ExternalDataSourceType.CLICKHOUSE,
                ExternalDataSourceType.REDSHIFT,
            )
        ],
        # A Redshift cluster that never answered the connect keeps its schedule.
        (
            "redshift_connect_timeout",
            ExternalDataSourceType.REDSHIFT,
            "connection timeout expired",
            RedshiftSource().get_retry_exhausted_errors()["connection timeout expired"],
        ),
    ]
)
@pytest.mark.django_db(transaction=True)
def test_transient_failure_replaces_the_raw_driver_text_without_disabling_the_schema(
    _name: str,
    source_type: ExternalDataSourceType,
    internal_error: str,
    expected_message: str,
    fake_retry_exhausted_errors: dict[str, str] | None = None,
) -> None:
    org = Organization.objects.create(name="org")
    team = Team.objects.create(organization=org, name="team")
    source = ExternalDataSource.objects.create(team=team, source_type=source_type.value)
    schema = ExternalDataSchema.objects.create(team=team, source=source, name="table")
    job = ExternalDataJob.objects.create(
        team=team, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING, rows_synced=0
    )

    env = ActivityEnvironment()
    inputs = UpdateExternalDataJobStatusInputs(
        team_id=team.id,
        job_id=str(job.id),
        schema_id=str(schema.id),
        source_id=str(source.id),
        status=ExternalDataJob.Status.FAILED,
        internal_error=internal_error,
        latest_error=internal_error,
    )

    fake_source = mock.MagicMock()
    fake_source.get_non_retryable_errors.return_value = {}
    fake_source.get_retry_exhausted_errors.return_value = fake_retry_exhausted_errors
    registry_patch = (
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.SourceRegistry.get_source",
            return_value=fake_source,
        )
        if fake_retry_exhausted_errors is not None
        else contextlib.nullcontext()
    )

    with (
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.get_rows", return_value=0
        ),
        mock.patch("products.warehouse_sources.backend.temporal.data_imports.external_data_job.finish_row_tracking"),
        mock.patch("posthoganalytics.capture"),
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_should_sync"
        ) as mock_update_should_sync,
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.external_data_job.update_external_job_status"
        ) as mock_update_job_status,
        registry_patch,
    ):
        asyncio.run(env.run(update_external_data_job_model, inputs))

    mock_update_should_sync.assert_not_called()
    assert mock_update_job_status.call_args.kwargs["latest_error"] == expected_message
