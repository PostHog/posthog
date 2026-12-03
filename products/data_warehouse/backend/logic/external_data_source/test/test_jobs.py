import uuid
from datetime import UTC, datetime, timedelta

import pytest
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from temporalio.exceptions import CancelledError

from posthog.models import Organization, Team

from products.data_warehouse.backend.logic.external_data_source.jobs import update_external_job_status
from products.warehouse_sources.backend.facade.models import (
    SCHEMA_DELETED_JOB_ERROR,
    SYNC_DISABLED_JOB_ERROR,
    WORKER_RESTART_ERROR_MESSAGE,
    ExternalDataJob,
    ExternalDataSchema,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.pipelines import LOCK_TAKEOVER_LATEST_ERROR
from products.warehouse_sources.backend.facade.types import (
    ExternalDataJobPipelineVersion,
    ExternalDataJobStatus,
    ExternalDataSchemaStatus,
)

pytestmark = [
    pytest.mark.django_db,
]


def _create_org_team_source_schema_job(
    pipeline_version: ExternalDataJobPipelineVersion | None = None,
) -> tuple[Team, ExternalDataSource, ExternalDataSchema, ExternalDataJob]:
    org = Organization.objects.create(name="Test Org")
    team = Team.objects.create(organization=org, name="Test Team")
    source = ExternalDataSource.objects.create(
        team=team,
        source_id=str(uuid.uuid4()),
        connection_id=str(uuid.uuid4()),
        destination_id=str(uuid.uuid4()),
        status="running",
        source_type="Stripe",
    )
    schema = ExternalDataSchema.objects.create(name="Charge", team=team, source=source)
    job = ExternalDataJob.objects.create(
        team=team,
        pipeline=source,
        schema=schema,
        status=ExternalDataJobStatus.RUNNING,
        rows_synced=100,
        pipeline_version=pipeline_version,
    )
    return team, source, schema, job


class TestUpdateExternalJobStatus:
    def test_first_terminal_transition_stamps_finished_at_and_emits(self):
        team, _source, _schema, job = _create_org_team_source_schema_job()

        with patch(
            "products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"
        ) as mock_emit:
            updated = update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.COMPLETED,
                logger=MagicMock(),
                latest_error=None,
            )

        assert updated.status == ExternalDataJobStatus.COMPLETED
        assert updated.finished_at is not None
        mock_emit.assert_called_once()
        emitted_job = mock_emit.call_args.args[0]
        assert emitted_job.id == job.id
        assert emitted_job.status == ExternalDataJobStatus.COMPLETED

    def test_retried_terminal_transition_is_idempotent(self):
        """A redelivered Kafka message or retried Temporal activity must not
        re-emit app_metrics2 rows for a job that already reached terminal state."""
        team, _source, _schema, job = _create_org_team_source_schema_job()

        with patch(
            "products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"
        ) as mock_emit:
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.COMPLETED,
                logger=MagicMock(),
                latest_error=None,
            )
            first_finished_at = ExternalDataJob.objects.get(id=job.id).finished_at

            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.COMPLETED,
                logger=MagicMock(),
                latest_error=None,
            )

        assert mock_emit.call_count == 1
        second_finished_at = ExternalDataJob.objects.get(id=job.id).finished_at
        assert second_finished_at == first_finished_at

    def test_non_terminal_status_does_not_emit_or_stamp(self):
        team, _source, _schema, job = _create_org_team_source_schema_job()

        with patch(
            "products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"
        ) as mock_emit:
            updated = update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.RUNNING,
                logger=MagicMock(),
                latest_error=None,
            )

        assert updated.finished_at is None
        mock_emit.assert_not_called()

    def test_concurrent_rows_synced_update_is_not_clobbered(self):
        """Regression: `update_external_job_status` must not overwrite `rows_synced`
        with the in-memory value it loaded at the top of the function. In V3 the
        consumer-side completion can race a still-pending `update_job_row_count`
        F-update from the activity (e.g. on retry). Saving the full model would
        rewind the count — and downstream emit `count: 0` for the rows metric."""
        team, _source, _schema, job = _create_org_team_source_schema_job()
        # Job loaded with rows_synced=100; simulate a concurrent F-update bumping
        # it to 500 between objects.get() and model.save() inside the function.

        original_save = ExternalDataJob.save

        def save_with_concurrent_update(self, *args, **kwargs):
            ExternalDataJob.objects.filter(id=self.id).update(rows_synced=500)
            return original_save(self, *args, **kwargs)

        with (
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"
            ) as mock_emit,
            patch.object(ExternalDataJob, "save", autospec=True, side_effect=save_with_concurrent_update),
        ):
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.COMPLETED,
                logger=MagicMock(),
                latest_error=None,
            )

        # The concurrent +400 increment must survive the status save.
        assert ExternalDataJob.objects.get(id=job.id).rows_synced == 500
        emitted_job = mock_emit.call_args.args[0]
        assert emitted_job.rows_synced == 500

    @parameterized.expand(
        [
            ("plain text", "boom", "boom"),
            # Raw driver/vendor text can carry a NUL byte, which Postgres text columns reject
            # outright and would otherwise crash this save with a DataError.
            ("nul byte stripped", "boom\x00boom", "boomboom"),
        ]
    )
    def test_failed_status_emits_and_stamps(self, _name, latest_error, expected_latest_error):
        team, _source, _schema, job = _create_org_team_source_schema_job()

        with patch(
            "products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"
        ) as mock_emit:
            updated = update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.FAILED,
                logger=MagicMock(),
                latest_error=latest_error,
            )

        assert updated.status == ExternalDataJobStatus.FAILED
        assert updated.finished_at is not None
        assert updated.latest_error == expected_latest_error
        mock_emit.assert_called_once()

    @pytest.mark.parametrize(
        "status,expect_notify",
        [
            (ExternalDataJobStatus.FAILED, True),
            (ExternalDataJobStatus.COMPLETED, False),
            (ExternalDataJobStatus.BILLING_LIMIT_REACHED, False),
            (ExternalDataJobStatus.BILLING_LIMIT_TOO_LOW, False),
            (ExternalDataJobStatus.RUNNING, False),
        ],
    )
    def test_failure_notification_only_fires_on_failed_status(self, status, expect_notify):
        team, _source, _schema, job = _create_org_team_source_schema_job()

        with (
            patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs.schedule_external_data_failure_digest"
            ) as mock_schedule_digest,
        ):
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=status,
                logger=MagicMock(),
                latest_error="boom" if status == ExternalDataJobStatus.FAILED else None,
            )

        if expect_notify:
            mock_schedule_digest.assert_called_once_with(team.pk)
        else:
            mock_schedule_digest.assert_not_called()

    def test_failure_notification_not_repeated_on_retried_terminal_transition(self):
        team, _source, _schema, job = _create_org_team_source_schema_job()

        with (
            patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs.schedule_external_data_failure_digest"
            ) as mock_schedule_digest,
        ):
            for _ in range(2):
                update_external_job_status(
                    job_id=str(job.id),
                    team_id=team.pk,
                    status=ExternalDataJobStatus.FAILED,
                    logger=MagicMock(),
                    latest_error="boom",
                )

        mock_schedule_digest.assert_called_once()

    def test_failed_digest_scheduling_error_does_not_fail_status_update(self):
        team, _source, _schema, job = _create_org_team_source_schema_job()

        with (
            patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs.schedule_external_data_failure_digest"
            ) as mock_schedule_digest,
        ):
            mock_schedule_digest.side_effect = Exception("broker down")
            updated = update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.FAILED,
                logger=MagicMock(),
                latest_error="boom",
            )

        assert updated.status == ExternalDataJobStatus.FAILED
        assert updated.finished_at is not None

    @pytest.mark.parametrize(
        "first_status,rejected_status",
        [
            (ExternalDataJobStatus.COMPLETED, ExternalDataJobStatus.FAILED),
            (ExternalDataJobStatus.FAILED, ExternalDataJobStatus.COMPLETED),
        ],
    )
    def test_terminal_to_different_terminal_is_rejected(self, first_status, rejected_status):
        team, _source, _schema, job = _create_org_team_source_schema_job()

        with patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"):
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=first_status,
                logger=MagicMock(),
                latest_error="first error" if first_status == ExternalDataJobStatus.FAILED else None,
            )

        result = update_external_job_status(
            job_id=str(job.id),
            team_id=team.pk,
            status=rejected_status,
            logger=MagicMock(),
            latest_error="late error",
        )

        assert result.status == first_status
        db_job = ExternalDataJob.objects.get(id=job.id)
        assert db_job.status == first_status
        expected_error = "first error" if first_status == ExternalDataJobStatus.FAILED else None
        assert db_job.latest_error == expected_error

    def test_terminal_error_not_clobbered_by_later_cancelled_finalization(self):
        # A schema auto-disable force-fails a still-running sibling job with the real reason, then
        # cancels its workflow; Temporal re-finalizes that job as FAILED with a bare "Cancelled".
        # That later same-status write must not overwrite the actionable error on the job or schema.
        team, _source, schema, job = _create_org_team_source_schema_job()

        with patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"):
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.FAILED,
                logger=MagicMock(),
                latest_error="Tenant or user not found",
            )

            updated = update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.FAILED,
                logger=MagicMock(),
                latest_error="Cancelled",
            )

        assert updated.latest_error == "Tenant or user not found"
        db_job = ExternalDataJob.objects.get(id=job.id)
        assert db_job.latest_error == "Tenant or user not found"
        schema.refresh_from_db()
        assert schema.latest_error == "Tenant or user not found"

    def test_completed_after_lock_takeover_failure_is_allowed(self):
        # A job force-failed by lock takeover while the loader was still working its run
        # must accept the loader's completion instead of rejecting Failed -> Completed.
        team, _source, schema, job = _create_org_team_source_schema_job()

        with patch(
            "products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"
        ) as mock_emit:
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.FAILED,
                logger=MagicMock(),
                latest_error=LOCK_TAKEOVER_LATEST_ERROR,
            )

            updated = update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.COMPLETED,
                logger=MagicMock(),
                latest_error=None,
            )

        assert updated.status == ExternalDataJobStatus.COMPLETED
        assert updated.latest_error is None
        assert updated.finished_at is not None
        # Success metrics must be emitted even though the takeover already stamped finished_at.
        assert mock_emit.call_count == 2
        assert mock_emit.call_args.args[0].status == ExternalDataJobStatus.COMPLETED
        schema.refresh_from_db()
        assert schema.status == ExternalDataSchemaStatus.COMPLETED
        assert schema.latest_error is None

    @pytest.mark.parametrize(
        "halting_marker",
        [
            {"cdc_broken": {"reason": "slot_missing", "at": "2026-06-29T10:40:00+00:00"}},
            {"cdc_extraction_paused": {"reason": "auth_failed", "at": "2026-06-29T10:40:00+00:00"}},
        ],
    )
    def test_cdc_halted_schema_status_is_not_overwritten(self, halting_marker):
        # A loader finishing an in-flight batch after `mark_cdc_broken` (or after a non-retryable
        # error paused extraction) must not repaint the schema healthy while syncing is stopped —
        # the job completes, the schema stays FAILED until the marker is cleared.
        team, _source, schema, job = _create_org_team_source_schema_job()
        schema.sync_type_config = halting_marker
        schema.status = ExternalDataSchemaStatus.FAILED
        schema.latest_error = "The replication slot no longer exists on the source database."
        schema.save()

        with patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"):
            updated = update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.COMPLETED,
                logger=MagicMock(),
                latest_error=None,
            )

        assert updated.status == ExternalDataJobStatus.COMPLETED
        schema.refresh_from_db()
        assert schema.status == ExternalDataSchemaStatus.FAILED
        assert schema.latest_error == "The replication slot no longer exists on the source database."

    @pytest.mark.parametrize(
        "starting_status,starting_error",
        [
            (ExternalDataSchemaStatus.FAILED, "connection failed: server closed the connection unexpectedly"),
            (ExternalDataSchemaStatus.COMPLETED, None),
        ],
    )
    def test_billing_limit_moves_the_status_but_keeps_the_error(self, starting_status, starting_error):
        # The billing gate returns before extraction, so a billing-limited run must not erase the
        # connection error a real failure left behind.
        team, _source, schema, job = _create_org_team_source_schema_job()
        schema.status = starting_status
        schema.latest_error = starting_error
        schema.save()

        with patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"):
            updated = update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.BILLING_LIMIT_REACHED,
                logger=MagicMock(),
                latest_error=None,
            )

        assert updated.status == ExternalDataJobStatus.BILLING_LIMIT_REACHED
        schema.refresh_from_db()
        assert schema.status == ExternalDataSchemaStatus.BILLING_LIMIT_REACHED
        assert schema.latest_error == starting_error

    def test_rejected_transition_does_not_overwrite_schema_status(self):
        team, _source, schema, job = _create_org_team_source_schema_job()

        with patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"):
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.COMPLETED,
                logger=MagicMock(),
                latest_error=None,
            )

        schema.refresh_from_db()
        assert schema.status == ExternalDataSchemaStatus.COMPLETED

        update_external_job_status(
            job_id=str(job.id),
            team_id=team.pk,
            status=ExternalDataJobStatus.FAILED,
            logger=MagicMock(),
            latest_error="late failure",
        )

        schema.refresh_from_db()
        assert schema.status == ExternalDataSchemaStatus.COMPLETED
        assert schema.latest_error is None

    @staticmethod
    def _finalize(team, job, status, **kwargs):
        with patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"):
            return update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=status,
                logger=MagicMock(),
                latest_error="boom" if status == ExternalDataJobStatus.FAILED else None,
                **kwargs,
            )

    def test_first_failed_write_starts_the_failure_streak(self):
        team, _source, schema, job = _create_org_team_source_schema_job()
        assert schema.failed_runs_in_a_row == 0

        before = datetime.now(UTC)
        self._finalize(team, job, ExternalDataJobStatus.FAILED)

        schema = ExternalDataSchema.objects.get(id=schema.id)
        assert schema.failed_runs_in_a_row == 1
        last_failed_at = schema.failure_streak_last_failed_at
        assert last_failed_at is not None
        assert last_failed_at.tzinfo is not None
        assert before - timedelta(seconds=1) <= last_failed_at <= datetime.now(UTC) + timedelta(seconds=1)

    @pytest.mark.parametrize(
        "halting_marker",
        [
            {"cdc_broken": {"reason": "slot_missing", "at": "2026-06-29T10:40:00+00:00"}},
            {"cdc_extraction_paused": {"reason": "auth_failed", "at": "2026-06-29T10:40:00+00:00"}},
        ],
    )
    def test_a_failed_run_of_a_cdc_halted_schema_still_moves_the_streak(self, halting_marker):
        team, _source, schema, job = _create_org_team_source_schema_job()
        schema.sync_type_config = {
            **halting_marker,
            "failure_streak": {"runs": 4, "last_failed_at": datetime.now(UTC).isoformat()},
        }
        schema.status = ExternalDataSchemaStatus.FAILED
        schema.latest_error = "The replication slot no longer exists on the source database."
        schema.save()

        self._finalize(team, job, ExternalDataJobStatus.FAILED)

        schema = ExternalDataSchema.objects.get(id=schema.id)
        assert schema.failed_runs_in_a_row == 5
        assert schema.cdc_halted
        assert schema.status == ExternalDataSchemaStatus.FAILED
        assert schema.latest_error == "The replication slot no longer exists on the source database."

    def test_a_repeated_failed_write_for_the_same_job_does_not_count_again(self):
        team, _source, schema, job = _create_org_team_source_schema_job()
        schema.sync_type_config = {"failure_streak": {"runs": 2, "last_failed_at": datetime.now(UTC).isoformat()}}
        schema.save()

        self._finalize(team, job, ExternalDataJobStatus.FAILED)
        self._finalize(team, job, ExternalDataJobStatus.FAILED)
        self._finalize(team, job, ExternalDataJobStatus.FAILED)

        assert ExternalDataSchema.objects.get(id=schema.id).failed_runs_in_a_row == 3

    def test_a_completed_write_clears_the_failure_streak(self):
        team, _source, schema, job = _create_org_team_source_schema_job()
        schema.sync_type_config = {
            "other": "kept",
            "failure_streak": {"runs": 7, "last_failed_at": datetime.now(UTC).isoformat()},
        }
        schema.save()

        self._finalize(team, job, ExternalDataJobStatus.COMPLETED)

        schema = ExternalDataSchema.objects.get(id=schema.id)
        assert schema.failed_runs_in_a_row == 0
        assert schema.failure_streak_last_failed_at is None
        assert schema.sync_type_config == {"other": "kept"}

    @pytest.mark.parametrize(
        "status,counts_as_source_failure",
        [
            (ExternalDataJobStatus.FAILED, False),
            (ExternalDataJobStatus.BILLING_LIMIT_REACHED, True),
            (ExternalDataJobStatus.BILLING_LIMIT_TOO_LOW, True),
        ],
    )
    def test_runs_that_say_nothing_about_the_source_leave_the_streak_alone(self, status, counts_as_source_failure):
        team, _source, schema, job = _create_org_team_source_schema_job()
        last_failed_at = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        schema.sync_type_config = {"failure_streak": {"runs": 7, "last_failed_at": last_failed_at}}
        schema.save()

        self._finalize(team, job, status, counts_as_source_failure=counts_as_source_failure)

        schema = ExternalDataSchema.objects.get(id=schema.id)
        assert schema.sync_type_config == {"failure_streak": {"runs": 7, "last_failed_at": last_failed_at}}


class TestFinalizeQueueSweep:
    @pytest.mark.parametrize(
        "status,latest_error,spared_sync_types",
        [
            # The loader still loads a failed job's incremental batches, so the sweep leaves them.
            (ExternalDataJobStatus.FAILED, "boom", ["incremental"]),
            (ExternalDataJobStatus.FAILED, None, ["incremental"]),
            # The next job continues this run's cursor, so its incremental batches must still load.
            (ExternalDataJobStatus.FAILED, WORKER_RESTART_ERROR_MESSAGE, ["incremental"]),
            # A deliberate stop, a permanent failure and a deletion: the loader loads nothing more.
            (ExternalDataJobStatus.FAILED, SYNC_DISABLED_JOB_ERROR, None),
            (ExternalDataJobStatus.FAILED, SCHEMA_DELETED_JOB_ERROR, None),
            (ExternalDataJobStatus.FAILED, "Primary key required for incremental syncs", None),
            (ExternalDataJobStatus.FAILED, "ExternalDataSchema matching query does not exist", None),
            # The takeover needs every leftover batch failed before a new run starts.
            (ExternalDataJobStatus.FAILED, LOCK_TAKEOVER_LATEST_ERROR, None),
            (ExternalDataJobStatus.BILLING_LIMIT_REACHED, "boom", None),
            (ExternalDataJobStatus.BILLING_LIMIT_TOO_LOW, "boom", None),
        ],
    )
    def test_v3_risky_terminal_sweeps_queue_batches(
        self, status, latest_error, spared_sync_types, django_capture_on_commit_callbacks
    ):
        # Any non-Completed terminal can leave enqueued batches behind; the sweep must fire
        # after commit or the batches stay claimable until the retention prune.
        team, _source, _schema, job = _create_org_team_source_schema_job(
            pipeline_version=ExternalDataJobPipelineVersion.V3
        )

        with (
            patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs.schedule_external_data_failure_digest"
            ),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs._sweep_v3_queue_batches"
            ) as mock_sweep,
            django_capture_on_commit_callbacks(execute=True),
        ):
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=status,
                logger=MagicMock(),
                latest_error=latest_error,
            )

        mock_sweep.assert_called_once()
        assert mock_sweep.call_args.kwargs["job_id"] == str(job.id)
        assert mock_sweep.call_args.kwargs["exclude_sync_types"] == spared_sync_types

    @pytest.mark.parametrize(
        "pipeline_version,status,latest_error",
        [
            # A normally-completed v3 run has drained its queue by construction; the fleet's
            # hottest status write must not gain a cross-DB call.
            (ExternalDataJobPipelineVersion.V3, ExternalDataJobStatus.COMPLETED, None),
            # v1/v2 have no batch queue at all.
            (ExternalDataJobPipelineVersion.V2, ExternalDataJobStatus.FAILED, "boom"),
            (ExternalDataJobPipelineVersion.V1, ExternalDataJobStatus.FAILED, "boom"),
            (None, ExternalDataJobStatus.FAILED, "boom"),
        ],
    )
    def test_no_queue_sweep_for_normal_completion_or_non_v3(
        self, pipeline_version, status, latest_error, django_capture_on_commit_callbacks
    ):
        team, _source, _schema, job = _create_org_team_source_schema_job(pipeline_version=pipeline_version)

        with (
            patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs.schedule_external_data_failure_digest"
            ),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs._sweep_v3_queue_batches"
            ) as mock_sweep,
            django_capture_on_commit_callbacks(execute=True),
        ):
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=status,
                logger=MagicMock(),
                latest_error=latest_error,
            )

        mock_sweep.assert_not_called()

    def test_takeover_recovery_completed_flip_sweeps_queue_batches(self, django_capture_on_commit_callbacks):
        # Failed -> Completed after lock takeover is the one Completed write that can leave
        # batches behind: a producer may have enqueued after the takeover's own sweep.
        team, _source, _schema, job = _create_org_team_source_schema_job(
            pipeline_version=ExternalDataJobPipelineVersion.V3
        )

        with (
            patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs.schedule_external_data_failure_digest"
            ),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs._sweep_v3_queue_batches"
            ) as mock_sweep,
        ):
            with django_capture_on_commit_callbacks(execute=True):
                update_external_job_status(
                    job_id=str(job.id),
                    team_id=team.pk,
                    status=ExternalDataJobStatus.FAILED,
                    logger=MagicMock(),
                    latest_error=LOCK_TAKEOVER_LATEST_ERROR,
                )
            mock_sweep.reset_mock()

            with django_capture_on_commit_callbacks(execute=True):
                update_external_job_status(
                    job_id=str(job.id),
                    team_id=team.pk,
                    status=ExternalDataJobStatus.COMPLETED,
                    logger=MagicMock(),
                    latest_error=None,
                )

        mock_sweep.assert_called_once()
        assert mock_sweep.call_args.kwargs["status"] == ExternalDataJobStatus.COMPLETED

    def test_queue_sweep_error_does_not_fail_status_update(self, django_capture_on_commit_callbacks):
        # The queue is a separate physical Postgres; an outage there must never fail or roll
        # back the status write the sweep rides on.
        team, _source, _schema, job = _create_org_team_source_schema_job(
            pipeline_version=ExternalDataJobPipelineVersion.V3
        )

        with (
            patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs.schedule_external_data_failure_digest"
            ),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs._sweep_v3_queue_batches",
                side_effect=Exception("queue db down"),
            ) as mock_sweep,
            django_capture_on_commit_callbacks(execute=True),
        ):
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.FAILED,
                logger=MagicMock(),
                latest_error="boom",
            )

        mock_sweep.assert_called_once()
        db_job = ExternalDataJob.objects.get(id=job.id)
        assert db_job.status == ExternalDataJobStatus.FAILED
        assert db_job.finished_at is not None

    def test_queue_sweep_cancellation_propagates_instead_of_being_reported(self, django_capture_on_commit_callbacks):
        # Temporal can inject a CancelledError into the sweep's thread when the activity that
        # triggered this status write is itself cancelled mid-sweep. That must propagate so the
        # caller's own cancellation handling runs, not get swallowed and reported as a sweep bug.
        team, _source, _schema, job = _create_org_team_source_schema_job(
            pipeline_version=ExternalDataJobPipelineVersion.V3
        )

        with (
            patch("products.data_warehouse.backend.logic.external_data_source.jobs.emit_data_import_app_metrics"),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs.schedule_external_data_failure_digest"
            ),
            patch(
                "products.data_warehouse.backend.logic.external_data_source.jobs._sweep_v3_queue_batches",
                side_effect=CancelledError("Cancelled"),
            ) as mock_sweep,
            patch("products.data_warehouse.backend.logic.external_data_source.jobs.capture_exception") as mock_capture,
            pytest.raises(CancelledError),
            django_capture_on_commit_callbacks(execute=True),
        ):
            update_external_job_status(
                job_id=str(job.id),
                team_id=team.pk,
                status=ExternalDataJobStatus.FAILED,
                logger=MagicMock(),
                latest_error="boom",
            )

        mock_sweep.assert_called_once()
        mock_capture.assert_not_called()
