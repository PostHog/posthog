import uuid
import datetime as dt

import pytest
from unittest.mock import MagicMock, patch

from django.db import IntegrityError, OperationalError
from django.utils import timezone

import redis
from parameterized import parameterized

from posthog.models import Organization, Team
from posthog.temporal.common.posthog_client import is_expected_activity_failure

from products.warehouse_sources.backend.models.column_annotation import WarehouseColumnAnnotation
from products.warehouse_sources.backend.models.column_statistics import WarehouseColumnStatistics
from products.warehouse_sources.backend.models.credential import DataWarehouseCredential
from products.warehouse_sources.backend.models.external_data_destination import (
    ExternalDataDestination,
    ExternalDataSourceDestination,
)
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_sink import ExternalDataSinkRun
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.destinations.enablement import (
    NO_ACTIVE_DESTINATIONS_MESSAGE,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller import (
    coarsen_trigger_budget,
    split_budget_bytes,
    target_partition_bytes,
)
from products.warehouse_sources.backend.temporal.data_imports.util import NonRetryableException
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.create_job_model import (
    JOB_CREATION_TIMED_OUT_MESSAGE,
    CreateExternalDataJobModelActivityInputs,
    JobCreationTimedOutError,
    SourceOrSchemaDeletedError,
    V2PipelineRemovedError,
    V3PipelineLockLostError,
    _build_schema_snapshot,
    _create_job,
    _enrichment_pending,
    _start_to_close_deadline_passed,
    _statistics_stale,
    _verify_v3_lock_still_held,
    create_external_data_job_model_activity,
)

MODULE = "products.warehouse_sources.backend.temporal.data_imports.workflow_activities.create_job_model"
CONTROLLER_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller"
DB_RETRY_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.common.db_retry"


def _team() -> Team:
    org = Organization.objects.create(name="org")
    return Team.objects.create(organization=org, name="t")


def _table(team: Team, *, columns: dict | None = None) -> DataWarehouseTable:
    credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=team)
    return DataWarehouseTable.objects.create(
        name="stripe_charge",
        format="Parquet",
        team=team,
        credential=credential,
        url_pattern="https://bucket.s3/data/*",
        columns=columns or {"amount": {"clickhouse": "Nullable(Int64)"}},
    )


def _schema(team: Team, table: DataWarehouseTable | None, *, description: str | None = None) -> ExternalDataSchema:
    source = ExternalDataSource.objects.create(source_id="src", connection_id="conn", team=team, source_type="Stripe")
    return ExternalDataSchema.objects.create(
        name="Charge", team=team, source=source, table=table, description=description
    )


class TestVerifyV3LockStillHeld:
    RUN_ID = "run-abc-123"
    SCHEMA_ID = uuid.uuid4()

    @parameterized.expand(
        [
            # Own token still on the lock: the normal healthy path must proceed.
            ("holder_matches", "run-abc-123", False),
            # Redis down (or lock vanished): the guard is best-effort — availability must not regress.
            ("redis_unavailable", None, False),
            # Another run took the lock during this run's startup window: fail fast
            # instead of double-writing the Delta table alongside the new holder.
            ("lock_lost_to_other_run", "run-thief-999", True),
        ]
    )
    @patch(f"{MODULE}.get_v3_pipeline_lock_holder")
    @patch(f"{MODULE}.activity")
    def test_lock_guard(
        self,
        _name: str,
        holder: str | None,
        expect_raise: bool,
        mock_activity: MagicMock,
        mock_get_holder: MagicMock,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = self.RUN_ID
        mock_get_holder.return_value = holder

        if expect_raise:
            with pytest.raises(V3PipelineLockLostError) as exc_info:
                _verify_v3_lock_still_held(1, self.SCHEMA_ID)
            # The takeover in acquire_v3_lock.py only steals from a terminal-looking holder, so
            # this is the mechanism working as designed and must not open an error tracking issue.
            assert is_expected_activity_failure(exc_info.value)
        else:
            _verify_v3_lock_still_held(1, self.SCHEMA_ID)


@pytest.mark.django_db
class TestStatisticsStale:
    def test_stale_when_table_is_none(self) -> None:
        # First-ever sync: the table is created during the sync, so the (post-sync) profiling should run.
        team = _team()
        assert _statistics_stale(team.id, None) is True

    def test_stale_when_no_stats_rows(self) -> None:
        team = _team()
        table = _table(team)
        assert _statistics_stale(team.id, table) is True

    @parameterized.expand(
        [
            # Guards against re-profiling a freshly-computed table on every sync (the bug we're fixing).
            ("recent_not_stale", {"amount": dt.timedelta(hours=1)}, True, None, False),
            # Guards against never recomputing once a row exists.
            ("older_than_interval_stale", {"amount": dt.timedelta(hours=25)}, True, None, True),
            ("no_rows_never_checked", {"amount": dt.timedelta(days=2)}, False, None, True),
            ("no_rows_checked_within_interval", {"amount": dt.timedelta(days=2)}, False, dt.timedelta(hours=1), False),
            ("no_rows_checked_past_interval", {"amount": dt.timedelta(days=2)}, False, dt.timedelta(hours=25), True),
            ("rows_written_after_the_check", {"amount": dt.timedelta(days=2)}, True, dt.timedelta(hours=1), True),
            ("no_rows_past_weekly_cap", {"amount": dt.timedelta(days=8)}, False, dt.timedelta(hours=1), True),
            # The activity recomputes these whatever the version, so a recent check must not hold them back.
            (
                "a_column_without_a_row",
                {"amount": dt.timedelta(days=2), "fee": None},
                False,
                dt.timedelta(hours=1),
                True,
            ),
            (
                "oldest_column_past_weekly_cap",
                {"amount": dt.timedelta(days=2), "fee": dt.timedelta(days=8)},
                False,
                dt.timedelta(hours=1),
                True,
            ),
        ]
    )
    def test_staleness_by_recency(
        self,
        _name: str,
        column_ages: dict[str, dt.timedelta | None],
        wrote_rows: bool,
        checked_ago: dt.timedelta | None,
        expected: bool,
    ) -> None:
        team = _team()
        table = _table(team, columns={name: {"clickhouse": "Nullable(Int64)"} for name in column_ages})
        checked_at = timezone.now() - checked_ago if checked_ago is not None else None
        for column_name, age in column_ages.items():
            if age is not None:
                WarehouseColumnStatistics.objects.for_team(team.id).create(
                    team=team,
                    table=table,
                    column_name=column_name,
                    computed_at=timezone.now() - age,
                    checked_at=checked_at,
                )
        assert _statistics_stale(team.id, table, wrote_rows=wrote_rows) is expected


@pytest.mark.django_db
class TestEnrichmentPending:
    def _annotate(self, team: Team, table: DataWarehouseTable, column_name: str) -> None:
        WarehouseColumnAnnotation.objects.for_team(team.id).create(
            team=team,
            table=table,
            column_name=column_name,
            description="desc",
            description_source=WarehouseColumnAnnotation.DescriptionSource.AI_GENERATED,
        )

    def test_pending_when_table_is_none(self) -> None:
        # First-ever sync: nothing is annotated yet, so there is work to do.
        team = _team()
        assert _enrichment_pending(team.id, None, _schema(team, None)) is True

    def test_pending_when_a_column_is_unannotated(self) -> None:
        # New/undescribed column must re-trigger enrichment, else added columns never get described.
        team = _team()
        table = _table(team, columns={"amount": {}, "currency": {}})
        self._annotate(team, table, "amount")
        # currency has no annotation
        assert _enrichment_pending(team.id, table, _schema(team, table, description="present")) is True

    def test_not_pending_when_all_columns_annotated_and_table_described(self) -> None:
        # The steady state: nothing new to do — must NOT spawn a workflow every sync.
        team = _team()
        table = _table(team, columns={"amount": {}})
        self._annotate(team, table, "amount")
        assert _enrichment_pending(team.id, table, _schema(team, table, description="present")) is False

    def test_not_pending_when_only_hidden_columns_unannotated(self) -> None:
        # Hidden plumbing columns (_dlt_id, partition key, …) are never enriched, so they must not
        # count as pending work — otherwise enrichment re-fires on every steady-state sync.
        team = _team()
        table = _table(
            team,
            columns={"amount": {}, "_dlt_id": {}, "_dlt_load_id": {}, "_ph_debug": {}, "_ph_partition_key": {}},
        )
        self._annotate(team, table, "amount")
        assert _enrichment_pending(team.id, table, _schema(team, table, description="present")) is False

    def test_not_pending_when_renamed_columns_are_annotated_under_hogql_names(self) -> None:
        team = _team()
        table = _table(team, columns={"created": {}, "customer": {}})
        self._annotate(team, table, "created_at")
        self._annotate(team, table, "customer_id")
        assert _enrichment_pending(team.id, table, _schema(team, table, description="present")) is False

    def test_not_pending_without_enrichable_columns_even_when_the_description_is_missing(self) -> None:
        # The activity skips a table with no enrichable columns before it looks at the description.
        team = _team()
        table = _table(team, columns={"x" * 401: {}})
        assert _enrichment_pending(team.id, table, _schema(team, table)) is False

    def test_pending_when_table_description_missing(self) -> None:
        # Columns all annotated, but neither a schema description nor a table-level ("") annotation exists.
        team = _team()
        table = _table(team, columns={"amount": {}})
        self._annotate(team, table, "amount")
        assert _enrichment_pending(team.id, table, _schema(team, table, description=None)) is True

    def test_not_pending_when_table_level_annotation_exists(self) -> None:
        # A table-level annotation ("" column) satisfies the table-description requirement.
        team = _team()
        table = _table(team, columns={"amount": {}})
        self._annotate(team, table, "amount")
        self._annotate(team, table, "")
        assert _enrichment_pending(team.id, table, _schema(team, table, description=None)) is False


class TestBuildSchemaSnapshot:
    def test_copies_the_config_without_the_column_list(self) -> None:
        config = {
            "incremental_field": "updated_at",
            "incremental_field_last_value": "2026-09-01T00:00:00+00:00",
            "reset_pipeline": True,
            "schema_metadata": {"columns": [{"name": "id", "type": "int"}]},
        }
        schema = ExternalDataSchema(name="Charge", sync_type="incremental", sync_type_config=dict(config))

        snapshot = _build_schema_snapshot(schema)

        assert snapshot["sync_type_config"] == {
            "incremental_field": "updated_at",
            "incremental_field_last_value": "2026-09-01T00:00:00+00:00",
            "reset_pipeline": True,
        }
        assert snapshot["sync_type"] == "incremental"
        assert schema.sync_type_config == config


@pytest.mark.django_db
class TestCreateJob:
    # Guards the deadlock we saw in production: Postgres can abort the ExternalDataJob INSERT with
    # "deadlock detected" while taking its FK lock on posthog_team. The INSERT leaves no row behind,
    # so retrying from scratch is safe — this activity has no Temporal-level retry (a retry after the
    # job row exists would create a duplicate), so the retry has to happen around the INSERT itself.
    @patch(f"{DB_RETRY_MODULE}.close_old_connections")
    @patch(f"{DB_RETRY_MODULE}.time.sleep")
    @patch(f"{MODULE}.activity")
    def test_retries_once_on_deadlock_then_succeeds(
        self, mock_activity: MagicMock, mock_sleep: MagicMock, mock_close_connections: MagicMock
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        mock_activity.info.return_value.start_to_close_timeout = None

        team = _team()
        schema = _schema(team, None)
        original_create = ExternalDataJob.objects.create

        def flaky_create(*args: object, **kwargs: object) -> ExternalDataJob:
            flaky_create.calls += 1  # type: ignore[attr-defined]
            if flaky_create.calls == 1:  # type: ignore[attr-defined]
                raise OperationalError("deadlock detected")
            return original_create(*args, **kwargs)

        flaky_create.calls = 0  # type: ignore[attr-defined]

        with patch.object(ExternalDataJob.objects, "create", side_effect=flaky_create) as mock_create:
            job = _create_job(
                team_id=team.id,
                source_id=schema.source_id,
                schema_id=schema.id,
                pipeline_version=ExternalDataJob.PipelineVersion.V3,
                billable=True,
                schema_snapshot={},
            )

        assert mock_create.call_count == 2
        assert ExternalDataJob.objects.filter(schema_id=schema.id).count() == 1
        assert job.id is not None
        mock_sleep.assert_called_once()


class TestStartToCloseDeadline:
    @parameterized.expand(
        [
            ("no_timeout", dt.timedelta(seconds=500), None, False),
            ("inside_the_timeout", dt.timedelta(seconds=10), dt.timedelta(minutes=1), False),
            ("past_the_timeout", dt.timedelta(seconds=75), dt.timedelta(minutes=1), True),
        ]
    )
    @patch(f"{MODULE}.activity")
    def test_deadline(
        self,
        _name: str,
        started_ago: dt.timedelta,
        timeout: dt.timedelta | None,
        expected: bool,
        mock_activity: MagicMock,
    ) -> None:
        mock_activity.info.return_value.started_time = dt.datetime.now(dt.UTC) - started_ago
        mock_activity.info.return_value.start_to_close_timeout = timeout

        assert _start_to_close_deadline_passed() is expected


@pytest.mark.django_db
class TestCreateJobActivityAfterTimeout:
    # The server times the activity out and the worker still runs its thread. The workflow has
    # finalized the run by then, so a Running row made now would never be closed.
    def _inputs(self, schema: ExternalDataSchema) -> CreateExternalDataJobModelActivityInputs:
        return CreateExternalDataJobModelActivityInputs(
            team_id=schema.team_id, schema_id=schema.id, source_id=schema.source_id, billable=True
        )

    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}._verify_v3_lock_still_held")
    @patch(f"{MODULE}.activity")
    def test_a_late_start_creates_no_job_and_leaves_the_schema_alone(
        self, mock_activity: MagicMock, _mock_verify_lock: MagicMock, _mock_close_connections: MagicMock
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        mock_activity.info.return_value.started_time = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
        mock_activity.info.return_value.start_to_close_timeout = dt.timedelta(minutes=1)
        schema = _schema(_team(), None)
        schema.status = ExternalDataSchema.Status.COMPLETED
        schema.save()

        with pytest.raises(JobCreationTimedOutError) as exc_info:
            create_external_data_job_model_activity(self._inputs(schema))

        assert is_expected_activity_failure(exc_info.value)
        assert not ExternalDataJob.objects.filter(schema_id=schema.id).exists()
        schema.refresh_from_db()
        assert schema.status == ExternalDataSchema.Status.COMPLETED

    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}._verify_v3_lock_still_held")
    @patch(f"{MODULE}._start_to_close_deadline_passed", side_effect=[False, True])
    @patch(f"{MODULE}.is_sinks_enabled", return_value=True)
    @patch(f"{MODULE}.activity")
    def test_a_timeout_during_the_insert_closes_the_new_job(
        self,
        mock_activity: MagicMock,
        _mock_sinks_flag: MagicMock,
        _mock_deadline: MagicMock,
        _mock_verify_lock: MagicMock,
        _mock_close_connections: MagicMock,
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        schema = _schema(_team(), None)
        schema.status = ExternalDataSchema.Status.COMPLETED
        schema.save()

        with pytest.raises(JobCreationTimedOutError):
            create_external_data_job_model_activity(self._inputs(schema))

        job = ExternalDataJob.objects.get(schema_id=schema.id)
        assert job.status == ExternalDataJob.Status.FAILED
        assert job.latest_error == JOB_CREATION_TIMED_OUT_MESSAGE
        assert job.finished_at is not None
        assert not ExternalDataSinkRun.objects.for_team(schema.team_id).filter(job_id=job.id).exists()
        schema.refresh_from_db()
        assert schema.status == ExternalDataSchema.Status.COMPLETED


@pytest.mark.django_db
class TestCreateJobActivityStatusOrdering:
    # The Running status must only be persisted once the job row exists: a Running schema with no
    # job behind it can never be finalized, so it stays stuck on Running forever and blocks cancel.
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}._create_job", side_effect=OperationalError("insert failed"))
    @patch(f"{MODULE}._verify_v3_lock_still_held")
    def test_schema_not_left_running_when_job_creation_fails(
        self, _mock_verify_lock: MagicMock, _mock_create: MagicMock, _mock_close_connections: MagicMock
    ) -> None:
        team = _team()
        schema = _schema(team, None)
        schema.status = ExternalDataSchema.Status.FAILED
        schema.save()

        inputs = CreateExternalDataJobModelActivityInputs(
            team_id=team.id,
            schema_id=schema.id,
            source_id=schema.source_id,
            billable=True,
        )

        with pytest.raises(OperationalError):
            create_external_data_job_model_activity(inputs)

        schema.refresh_from_db()
        assert schema.status == ExternalDataSchema.Status.FAILED

    # A replayed pre-patch history can still ask for a V2 job. The V2 pipeline is gone, so the
    # run must fail before it creates a job row that no pipeline can run.
    @patch(f"{MODULE}.close_old_connections")
    def test_a_v2_request_fails_without_creating_a_job(self, _mock_close_connections: MagicMock) -> None:
        team = _team()
        schema = _schema(team, None)

        with pytest.raises(V2PipelineRemovedError):
            create_external_data_job_model_activity(
                CreateExternalDataJobModelActivityInputs(
                    team_id=team.id, schema_id=schema.id, source_id=schema.source_id, billable=True, is_v3=False
                )
            )

        assert not ExternalDataJob.objects.filter(schema_id=schema.id).exists()

    @parameterized.expand([("broken", "cdc_broken"), ("paused", "cdc_extraction_paused")])
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.activity")
    def test_a_halted_cdc_schema_keeps_its_failed_status(
        self, _name: str, marker: str, mock_activity: MagicMock, _mock_close_connections: MagicMock
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        mock_activity.info.return_value.start_to_close_timeout = None
        team = _team()
        schema = _schema(team, None)
        schema.status = ExternalDataSchema.Status.FAILED
        schema.sync_type_config = {marker: {"reason": "critical_lag_self_managed"}}
        schema.save()

        create_external_data_job_model_activity(
            CreateExternalDataJobModelActivityInputs(
                team_id=team.id, schema_id=schema.id, source_id=schema.source_id, billable=True
            )
        )

        schema.refresh_from_db()
        assert ExternalDataJob.objects.filter(schema_id=schema.id).exists()
        assert schema.status == ExternalDataSchema.Status.FAILED

    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.activity")
    def test_outputs_carry_the_schemas_failure_streak(
        self, mock_activity: MagicMock, _mock_close_connections: MagicMock
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        mock_activity.info.return_value.start_to_close_timeout = None
        team = _team()
        schema = _schema(team, None)
        schema.sync_type_config = {
            "failure_streak": {"runs": 4, "last_failed_at": (timezone.now() - dt.timedelta(minutes=5)).isoformat()}
        }
        schema.save()

        outputs = create_external_data_job_model_activity(
            CreateExternalDataJobModelActivityInputs(
                team_id=team.id, schema_id=schema.id, source_id=schema.source_id, billable=True
            )
        )

        assert outputs.failed_runs_in_a_row == 4

    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}._verify_v3_lock_still_held")
    @patch(f"{MODULE}.is_multi_destination_enabled", return_value=True)
    def test_a_table_whose_every_destination_is_paused_fails_before_the_job_exists(
        self, _mock_flag: MagicMock, _mock_lock: MagicMock, mock_activity: MagicMock, _mock_close: MagicMock
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        mock_activity.info.return_value.start_to_close_timeout = None
        team = _team()
        schema = _schema(team, None)
        destination = ExternalDataDestination.objects.for_team(team.id).create(
            team_id=team.id, type=ExternalDataDestination.Type.REDSHIFT, name="paused"
        )
        ExternalDataSourceDestination.objects.for_team(team.id).create(
            team_id=team.id, source=schema.source, destination=destination, enabled=False
        )

        with pytest.raises(NonRetryableException) as exc_info:
            create_external_data_job_model_activity(
                CreateExternalDataJobModelActivityInputs(
                    team_id=team.id, schema_id=schema.id, source_id=schema.source_id, billable=True, is_v3=True
                )
            )

        assert str(exc_info.value.cause) == NO_ACTIVE_DESTINATIONS_MESSAGE
        assert not ExternalDataJob.objects.filter(schema_id=schema.id).exists()


@pytest.mark.django_db
class TestCreateJobActivitySinks:
    def _run(self, schema: ExternalDataSchema, *, sinks_enabled: bool, multi_destination: bool) -> ExternalDataJob:
        with (
            patch(f"{MODULE}.close_old_connections"),
            patch(f"{MODULE}._verify_v3_lock_still_held"),
            patch(f"{MODULE}.activity") as mock_activity,
            patch(f"{MODULE}.is_sinks_enabled", return_value=sinks_enabled),
            patch(f"{MODULE}.is_multi_destination_enabled", return_value=multi_destination),
            patch(f"{MODULE}.delete_external_data_schedule") as mock_delete_schedule,
        ):
            mock_activity.info.return_value.workflow_id = "wf-1"
            mock_activity.info.return_value.workflow_run_id = "run-1"
            mock_activity.info.return_value.start_to_close_timeout = None
            create_external_data_job_model_activity(
                CreateExternalDataJobModelActivityInputs(
                    team_id=schema.team_id, schema_id=schema.id, source_id=schema.source_id, billable=True
                )
            )
        mock_delete_schedule.assert_not_called()
        return ExternalDataJob.objects.get(schema_id=schema.id)

    def _sink_destinations(self, job: ExternalDataJob) -> list[str]:
        return sorted(
            str(destination_id)
            for destination_id in ExternalDataSinkRun.objects.for_team(job.team_id)
            .filter(job_id=job.id)
            .values_list("sink__destination_id", flat=True)
        )

    @parameterized.expand(
        [
            ("flag_off", False, True, False, 0),
            ("one_per_destination", True, True, False, 2),
            ("warehouse_only_run", True, False, False, 1),
            ("cdc_table", True, True, True, 0),
        ]
    )
    def test_records_one_sink_run_per_destination(
        self, _name: str, sinks_enabled: bool, multi_destination: bool, cdc: bool, expected: int
    ) -> None:
        team = _team()
        schema = _schema(team, None)
        if cdc:
            schema.sync_type = ExternalDataSchema.SyncType.CDC
            schema.save(update_fields=["sync_type"])
        for destination_type in (ExternalDataDestination.Type.POSTHOG_WAREHOUSE, ExternalDataDestination.Type.POSTGRES):
            destination = ExternalDataDestination.objects.for_team(team.id).create(
                team_id=team.id, type=destination_type, name=destination_type
            )
            ExternalDataSourceDestination.objects.for_team(team.id).create(
                team_id=team.id, source=schema.source, destination=destination
            )

        job = self._run(schema, sinks_enabled=sinks_enabled, multi_destination=multi_destination)

        assert len(self._sink_destinations(job)) == expected
        if expected > 1:
            assert self._sink_destinations(job) == sorted(job.destination_ids)

    def test_a_failure_to_record_the_sinks_leaves_the_run_without_them(self) -> None:
        schema = _schema(_team(), None)

        with patch(f"{MODULE}.create_sink_runs", side_effect=IntegrityError("duplicate key")):
            job = self._run(schema, sinks_enabled=True, multi_destination=False)

        assert job.status == ExternalDataJob.Status.RUNNING
        assert self._sink_destinations(job) == []


@pytest.mark.django_db
class TestCreateJobActivityScheduledFullRefresh:
    @parameterized.expand(
        [
            ("due_on_a_scheduled_run", True, dt.timedelta(days=-1), {}, False, True),
            ("due_on_a_directly_started_run", False, dt.timedelta(days=-1), {}, False, False),
            ("not_yet_due", True, dt.timedelta(days=1), {}, False, False),
            (
                "due_with_a_staged_repartition_swap",
                True,
                dt.timedelta(days=-1),
                {"repartition_swap": {"state": "ready", "temp_uri": "s3://temp", "live_uri": "s3://live"}},
                False,
                False,
            ),
            (
                "due_with_a_held_repartition_rewrite",
                True,
                dt.timedelta(days=-1),
                {"repartition_rewrite": {"temp_uri": "s3://temp", "rows_written": 10}},
                True,
                False,
            ),
            (
                "due_with_a_rewrite_while_the_hold_flag_is_off",
                True,
                dt.timedelta(days=-1),
                {"repartition_rewrite": {"temp_uri": "s3://temp", "rows_written": 10}},
                False,
                True,
            ),
            (
                "due_with_a_queued_repartition",
                True,
                dt.timedelta(days=-1),
                {"repartition_pending": {"partition_mode": "datetime", "partition_keys": ["created_at"]}},
                False,
                True,
            ),
        ]
    )
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.activity")
    def test_only_a_due_scheduled_run_becomes_a_full_refresh(
        self,
        _name: str,
        started_by_schedule: bool,
        due_in: dt.timedelta,
        repartition_config: dict,
        hold_flag_enabled: bool,
        expect_refresh: bool,
        mock_activity: MagicMock,
        _mock_close_connections: MagicMock,
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        mock_activity.info.return_value.start_to_close_timeout = None
        team = _team()
        schema = _schema(team, None)
        schema.sync_type = ExternalDataSchema.SyncType.INCREMENTAL
        schema.full_refresh_interval_days = 7
        schema.next_full_refresh_at = timezone.now() + due_in
        config = {**(schema.sync_type_config or {}), **repartition_config}
        if "repartition_rewrite" in config:
            config["repartition_rewrite"] = {**config["repartition_rewrite"], "held_at": timezone.now().isoformat()}
        schema.sync_type_config = config
        schema.save()

        with patch(f"{CONTROLLER_MODULE}.is_repartition_hold_enabled", return_value=hold_flag_enabled):
            result = create_external_data_job_model_activity(
                CreateExternalDataJobModelActivityInputs(
                    team_id=team.id,
                    schema_id=schema.id,
                    source_id=schema.source_id,
                    billable=True,
                    started_by_schedule=started_by_schedule,
                )
            )

        schema.refresh_from_db()
        snapshot = ExternalDataJob.objects.get(schema_id=schema.id).schema_snapshot
        assert snapshot is not None
        assert result.scheduled_full_refresh is expect_refresh
        assert snapshot.get("scheduled_full_refresh", False) is expect_refresh
        assert schema.reset_pipeline is False


@pytest.mark.django_db
class TestCreateJobActivityDeletedSourceOrSchema:
    # Deleting a source or a schema cancels its schedule, but a run Temporal already started still
    # reaches this activity and finds the rows gone. The activity has to cancel the leftover
    # schedule and fail with an error the interceptor will not report, or the race opens an error
    # tracking issue per orphaned run.
    @parameterized.expand(
        [
            ("source_deleted", True, False),
            ("schema_deleted", False, True),
        ]
    )
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.delete_external_data_schedule")
    def test_schedule_is_cancelled_and_the_failure_is_not_reported(
        self,
        _name: str,
        delete_source: bool,
        delete_schema: bool,
        mock_delete_schedule: MagicMock,
        _mock_close_connections: MagicMock,
    ) -> None:
        team = _team()
        schema = _schema(team, None)
        if delete_source:
            schema.source.deleted = True
            schema.source.save()
        if delete_schema:
            schema.deleted = True
            schema.save()

        inputs = CreateExternalDataJobModelActivityInputs(
            team_id=team.id,
            schema_id=schema.id,
            source_id=schema.source_id,
            billable=True,
        )

        with pytest.raises(SourceOrSchemaDeletedError) as exc_info:
            create_external_data_job_model_activity(inputs)

        assert is_expected_activity_failure(exc_info.value)
        mock_delete_schedule.assert_called_once_with(str(schema.id))
        assert ExternalDataJob.objects.filter(schema_id=schema.id).count() == 0

    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.delete_external_data_schedule")
    @patch(f"{MODULE}._create_job")
    @patch(f"{MODULE}._verify_v3_lock_still_held")
    def test_integrity_error_on_insert_is_treated_as_the_same_race(
        self,
        _mock_verify_lock: MagicMock,
        mock_create_job: MagicMock,
        mock_delete_schedule: MagicMock,
        _mock_close_connections: MagicMock,
    ) -> None:
        # The row can still vanish (e.g. a team deletion cascading to its source/schema) between
        # the existence check passing and the insert itself, surfacing as a raw IntegrityError
        # instead of the early check catching it.
        team = _team()
        schema = _schema(team, None)
        mock_create_job.side_effect = IntegrityError(
            'insert or update on table "posthog_externaldatajob" violates foreign key constraint'
        )

        inputs = CreateExternalDataJobModelActivityInputs(
            team_id=team.id,
            schema_id=schema.id,
            source_id=schema.source_id,
            billable=True,
        )

        with pytest.raises(SourceOrSchemaDeletedError) as exc_info:
            create_external_data_job_model_activity(inputs)

        assert is_expected_activity_failure(exc_info.value)
        mock_delete_schedule.assert_called_once_with(str(schema.id))


@pytest.mark.django_db
class TestCreateJobActivityPrepareRunOutputs:
    @parameterized.expand(
        [
            ("non_billable_run_is_never_limited", False, True, False, True),
            ("billable_run_under_quota", True, False, False, True),
            ("billable_run_over_quota", True, True, True, True),
            # The quota limiter's Redis stays down past the in-place retries: the run keeps its job
            # and leaves the check to the separate billing activity instead of failing.
            (
                "billable_run_while_quota_redis_is_down",
                True,
                redis.exceptions.TimeoutError("Timeout connecting to server"),
                False,
                False,
            ),
        ]
    )
    @patch("tenacity.nap.time.sleep")
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.activity")
    def test_answers_the_billing_limit_with_the_job_row(
        self,
        _name: str,
        billable: bool,
        team_limited: bool | Exception,
        expect_hit: bool,
        expect_checked: bool,
        mock_activity: MagicMock,
        _mock_close_connections: MagicMock,
        _mock_sleep: MagicMock,
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        mock_activity.info.return_value.start_to_close_timeout = None
        team = _team()
        schema = _schema(team, None)
        # Past the free window for a new source, so only the quota decides.
        ExternalDataSource.objects.filter(id=schema.source_id).update(created_at=timezone.now() - dt.timedelta(days=30))

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.workflow_activities.check_billing_limits.is_team_limited",
            side_effect=[team_limited] if isinstance(team_limited, bool) else team_limited,
        ):
            result = create_external_data_job_model_activity(
                CreateExternalDataJobModelActivityInputs(
                    team_id=team.id, schema_id=schema.id, source_id=schema.source_id, billable=billable
                )
            )

        assert result.billing_limit_checked is expect_checked
        assert result.hit_billing_limit is expect_hit
        assert ExternalDataJob.objects.filter(schema_id=schema.id).count() == 1

    @parameterized.expand(
        [
            ("stripe_first_sync", "Stripe", False, True),
            ("stripe_after_a_completed_sync", "Stripe", True, False),
            ("other_source", "Postgres", False, False),
        ]
    )
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.activity")
    def test_source_templates_needed_only_for_a_stripe_sources_first_sync(
        self,
        _name: str,
        source_type: str,
        has_completed_job: bool,
        expected: bool,
        mock_activity: MagicMock,
        _mock_close_connections: MagicMock,
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        mock_activity.info.return_value.start_to_close_timeout = None
        team = _team()
        source = ExternalDataSource.objects.create(
            source_id="src", connection_id="conn", team=team, source_type=source_type
        )
        schema = ExternalDataSchema.objects.create(name="Charge", team=team, source=source)
        if has_completed_job:
            ExternalDataJob.objects.create(
                team=team, pipeline=source, schema=schema, status=ExternalDataJob.Status.COMPLETED, rows_synced=0
            )

        result = create_external_data_job_model_activity(
            CreateExternalDataJobModelActivityInputs(
                team_id=team.id, schema_id=schema.id, source_id=source.id, billable=False
            )
        )

        assert result.source_templates_needed is expected

    @parameterized.expand(
        [
            ("no_data_since_a_healthy_measurement", 0, False),
            ("rows_written_since_the_measurement", 5, True),
        ]
    )
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.activity")
    def test_repartition_skipped_while_the_last_measurement_holds(
        self,
        _name: str,
        rows_since_measurement: int,
        expected: bool,
        mock_activity: MagicMock,
        _mock_close_connections: MagicMock,
    ) -> None:
        mock_activity.info.return_value.workflow_id = "wf-1"
        mock_activity.info.return_value.workflow_run_id = "run-1"
        mock_activity.info.return_value.start_to_close_timeout = None
        team = _team()
        schema = _schema(team, None)
        measured = ExternalDataJob.objects.create(
            team=team, pipeline=schema.source, schema=schema, status=ExternalDataJob.Status.COMPLETED, rows_synced=10
        )
        ExternalDataJob.objects.create(
            team=team,
            pipeline=schema.source,
            schema=schema,
            status=ExternalDataJob.Status.COMPLETED,
            rows_synced=rows_since_measurement,
        )
        schema.sync_type = ExternalDataSchema.SyncType.INCREMENTAL
        schema.sync_type_config = {
            "partition_measurement": {
                "healthy": True,
                "job_id": str(measured.id),
                "phase": "post_load",
                "budget": target_partition_bytes(),
                "split_budget": split_budget_bytes(schema),
                "coarsen_budget": coarsen_trigger_budget(schema, operator_requested=False),
            }
        }
        schema.save()

        result = create_external_data_job_model_activity(
            CreateExternalDataJobModelActivityInputs(
                team_id=team.id, schema_id=schema.id, source_id=schema.source_id, billable=False
            )
        )

        assert result.repartition_needed is expected
