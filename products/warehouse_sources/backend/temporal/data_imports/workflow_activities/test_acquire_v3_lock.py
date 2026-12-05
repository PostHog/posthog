import uuid
from datetime import UTC, datetime, timedelta

import pytest
import time_machine
from unittest.mock import AsyncMock, MagicMock, patch

from django.db import OperationalError

import psycopg
import structlog
from structlog.testing import capture_logs
from temporalio.client import WorkflowExecutionStatus

from posthog.helpers.url_scrubbing import scrub_log_event
from posthog.models import Organization, Team

from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.acquire_v3_lock import (
    CDC_NOTHING_TO_LOAD,
    AcquireV3LockActivityInputs,
    CheckPipelineVersionActivityInputs,
    HolderWorkflowDescription,
    ReleaseV3LockActivityInputs,
    acquire_v3_pipeline_lock_activity,
    check_pipeline_version_activity,
    release_v3_pipeline_lock_activity,
)
from products.warehouse_sources_queue.backend.core.jobs_db import RunActivitySummary

TEAM_ID = 1
SCHEMA_ID = uuid.uuid4()
SOURCE_ID = uuid.uuid4()
WORKFLOW_RUN_ID = "run-abc-123"

MODULE = "products.warehouse_sources.backend.temporal.data_imports.workflow_activities.acquire_v3_lock"


def _uuid7_token(age_seconds: float) -> str:
    ms = int((datetime.now(UTC) - timedelta(seconds=age_seconds)).timestamp() * 1000)
    return str(uuid.UUID(int=(ms << 80) | (0x7 << 76) | (0x2 << 62)))


class TestCheckPipelineVersionActivity:
    # Pre-patch workflow histories still schedule this activity. It must answer V3 without a
    # database read, so a replayed run never asks for the removed V2 pipeline.
    @pytest.mark.parametrize("schema_id", [None, SCHEMA_ID], ids=["legacy_payload", "with_schema"])
    def test_always_returns_v3(self, schema_id: uuid.UUID | None) -> None:
        result = check_pipeline_version_activity(
            CheckPipelineVersionActivityInputs(team_id=TEAM_ID, source_id=SOURCE_ID, schema_id=schema_id)
        )

        assert result.is_v3 is True


class TestAcquireV3PipelineLockActivity:
    @pytest.mark.parametrize(
        "lock_acquired",
        [True, False],
        ids=["lock_free", "lock_held"],
    )
    @patch(f"{MODULE}.write_v3_pipeline_lock_meta")
    @patch(f"{MODULE}._take_over_lock_if_holder_finished", return_value=False)
    @patch(f"{MODULE}.acquire_v3_pipeline_lock")
    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}.bind_contextvars")
    def test_lock_result(
        self,
        _bind: MagicMock,
        mock_activity: MagicMock,
        mock_acquire: MagicMock,
        mock_take_over: MagicMock,
        mock_write_meta: MagicMock,
        lock_acquired: bool,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = WORKFLOW_RUN_ID
        mock_activity.info.return_value.workflow_id = "wf-abc-123"
        mock_acquire.return_value = lock_acquired

        with capture_logs() as logs:
            result = acquire_v3_pipeline_lock_activity(
                AcquireV3LockActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID)
            )

        assert result.acquired is lock_acquired
        assert result.token == WORKFLOW_RUN_ID
        (logged,) = [entry for entry in logs if entry["event"] == "v3_pipeline_lock_acquire_result"]
        assert scrub_log_event(None, "info", logged)["lock_run_id"] == WORKFLOW_RUN_ID
        mock_acquire.assert_called_once_with(TEAM_ID, str(SCHEMA_ID), WORKFLOW_RUN_ID)
        if lock_acquired:
            mock_take_over.assert_not_called()
            # Without meta, a later contender can't describe this workflow pre-job-row
            # and the takeover race guard degrades to the age grace.
            mock_write_meta.assert_called_once_with(
                TEAM_ID, str(SCHEMA_ID), run_id=WORKFLOW_RUN_ID, workflow_id="wf-abc-123"
            )
        else:
            mock_take_over.assert_called_once()
            mock_write_meta.assert_not_called()

    @patch(f"{MODULE}.write_v3_pipeline_lock_meta")
    @patch(f"{MODULE}._take_over_lock_if_holder_finished", return_value=True)
    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=False)
    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}.bind_contextvars")
    def test_take_over_result_wins_when_holder_finished(
        self,
        _bind: MagicMock,
        mock_activity: MagicMock,
        _mock_acquire: MagicMock,
        _mock_take_over: MagicMock,
        _mock_write_meta: MagicMock,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = WORKFLOW_RUN_ID

        result = acquire_v3_pipeline_lock_activity(AcquireV3LockActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID))

        assert result.acquired is True

    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}.bind_contextvars")
    def test_empty_workflow_run_id_fails_closed(
        self,
        _bind: MagicMock,
        mock_activity: MagicMock,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = ""

        result = acquire_v3_pipeline_lock_activity(AcquireV3LockActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID))

        assert result.acquired is False
        assert result.token == ""


def _schema_with_config(sync_type_config: dict, *, organization_is_active: bool | None = True) -> ExternalDataSchema:
    org = Organization.objects.create(name="org", is_active=organization_is_active)
    team = Team.objects.create(organization=org, name="t")
    source = ExternalDataSource.objects.create(source_id="src", connection_id="conn", team=team, source_type="Stripe")
    return ExternalDataSchema.objects.create(name="Charge", team=team, source=source, sync_type_config=sync_type_config)


def _streak(runs: int, failed_ago: timedelta) -> dict:
    return {"runs": runs, "last_failed_at": (datetime.now(UTC) - failed_ago).isoformat()}


@pytest.mark.django_db
class TestAcquireV3PipelineLockActivityDeferral:
    @pytest.mark.parametrize(
        "_name,config_extra,streak_extra,runs,failed_ago,expect_deferred",
        [
            ("streak_at_threshold_inside_gap", {}, {}, 5, timedelta(minutes=2), True),
            ("long_streak_inside_capped_gap", {}, {}, 30, timedelta(minutes=40), True),
            ("streak_at_threshold_past_gap", {}, {}, 5, timedelta(minutes=11), False),
            ("long_streak_past_capped_gap", {}, {}, 30, timedelta(minutes=61), False),
            ("streak_below_threshold", {}, {}, 4, timedelta(seconds=1), False),
            ("reset_pipeline_runs_anyway", {"reset_pipeline": True}, {}, 8, timedelta(minutes=1), False),
            ("manual_sync_runs_anyway", {}, {"manual_run_requested": True}, 8, timedelta(minutes=1), False),
        ],
    )
    @patch(f"{MODULE}.write_v3_pipeline_lock_meta")
    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=True)
    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}.bind_contextvars")
    def test_deferral(
        self,
        _bind: MagicMock,
        mock_activity: MagicMock,
        mock_acquire: MagicMock,
        _mock_write_meta: MagicMock,
        _name: str,
        config_extra: dict,
        streak_extra: dict,
        runs: int,
        failed_ago: timedelta,
        expect_deferred: bool,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = WORKFLOW_RUN_ID
        mock_activity.info.return_value.workflow_id = "wf-abc-123"
        schema = _schema_with_config({**config_extra, "failure_streak": {**_streak(runs, failed_ago), **streak_extra}})

        result = acquire_v3_pipeline_lock_activity(
            AcquireV3LockActivityInputs(team_id=schema.team_id, schema_id=schema.id)
        )

        assert result.deferred is expect_deferred
        assert result.acquired is not expect_deferred
        assert result.token == WORKFLOW_RUN_ID
        if expect_deferred:
            mock_acquire.assert_not_called()
        else:
            mock_acquire.assert_called_once()

    @pytest.mark.parametrize(
        "failing_read",
        [
            "products.warehouse_sources.backend.temporal.data_imports.organization_state.Team.objects",
            f"{MODULE}.ExternalDataSchema.objects",
        ],
    )
    @patch(f"{MODULE}.write_v3_pipeline_lock_meta")
    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=True)
    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}.bind_contextvars")
    def test_a_failing_read_does_not_stop_the_sync(
        self,
        _bind: MagicMock,
        mock_activity: MagicMock,
        mock_acquire: MagicMock,
        _mock_write_meta: MagicMock,
        failing_read: str,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = WORKFLOW_RUN_ID
        mock_activity.info.return_value.workflow_id = "wf-abc-123"
        schema = _schema_with_config({})

        with patch(failing_read) as mock_objects:
            mock_objects.filter.side_effect = OperationalError("db unavailable")
            result = acquire_v3_pipeline_lock_activity(
                AcquireV3LockActivityInputs(team_id=schema.team_id, schema_id=schema.id)
            )

        assert result.deferred is False
        assert result.organization_deactivated is False
        assert result.acquired is True
        mock_acquire.assert_called_once()


@pytest.mark.django_db
class TestAcquireV3PipelineLockActivityDeactivatedOrganization:
    @pytest.mark.parametrize(
        "_name,organization_is_active,config_extra,streak_extra,streak_runs,expected",
        [
            ("active_org_syncs", True, {}, {}, None, "acquired"),
            ("null_active_state_syncs", None, {}, {}, None, "acquired"),
            ("deactivated_org_skips", False, {}, {}, None, "skipped"),
            ("deactivated_org_skips_a_reset", False, {"reset_pipeline": True}, {}, None, "skipped"),
            ("deactivated_org_skips_a_manual_sync", False, {}, {"manual_run_requested": True}, 1, "skipped"),
            ("deactivated_org_wins_over_deferral", False, {}, {}, 8, "skipped"),
            ("active_org_still_defers", True, {}, {}, 8, "deferred"),
        ],
    )
    @patch(f"{MODULE}.write_v3_pipeline_lock_meta")
    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=True)
    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}.bind_contextvars")
    def test_deactivated_organization(
        self,
        _bind: MagicMock,
        mock_activity: MagicMock,
        mock_acquire: MagicMock,
        _mock_write_meta: MagicMock,
        _name: str,
        organization_is_active: bool | None,
        config_extra: dict,
        streak_extra: dict,
        streak_runs: int | None,
        expected: str,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = WORKFLOW_RUN_ID
        mock_activity.info.return_value.workflow_id = "wf-abc-123"
        config = dict(config_extra)
        if streak_runs is not None:
            config["failure_streak"] = {**_streak(streak_runs, timedelta(minutes=1)), **streak_extra}
        schema = _schema_with_config(config, organization_is_active=organization_is_active)

        result = acquire_v3_pipeline_lock_activity(
            AcquireV3LockActivityInputs(team_id=schema.team_id, schema_id=schema.id)
        )

        assert result.token == WORKFLOW_RUN_ID
        assert result.organization_deactivated is (expected == "skipped")
        assert result.deferred is (expected == "deferred")
        assert result.acquired is (expected == "acquired")
        if expected == "acquired":
            mock_acquire.assert_called_once()
        else:
            mock_acquire.assert_not_called()


_GATE = "products.warehouse_sources.backend.temporal.data_imports.cdc.dispatch.consumer_tick_stands_down"


@pytest.mark.django_db
class TestCDCConsumerTickGate:
    @patch(f"{MODULE}.write_v3_pipeline_lock_meta")
    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=True)
    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}.bind_contextvars")
    def test_a_non_cdc_run_takes_the_path_it_took_before_the_gate(
        self,
        _bind: MagicMock,
        mock_activity: MagicMock,
        mock_acquire: MagicMock,
        _mock_write_meta: MagicMock,
        django_assert_num_queries,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = WORKFLOW_RUN_ID
        schema = _schema_with_config({})

        with patch(_GATE) as gate, django_assert_num_queries(2):
            result = acquire_v3_pipeline_lock_activity(
                AcquireV3LockActivityInputs(team_id=schema.team_id, schema_id=schema.id)
            )

        gate.assert_not_called()
        assert (result.acquired, result.deferred, result.stood_down_reason) == (True, False, None)
        mock_acquire.assert_called_once()

    @pytest.mark.parametrize("stands_down", [True, False], ids=["nothing_to_load", "load_owed"])
    @patch(f"{MODULE}.write_v3_pipeline_lock_meta")
    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=True)
    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}.bind_contextvars")
    def test_a_cdc_tick_with_nothing_to_load_stands_down_before_the_lock(
        self,
        _bind: MagicMock,
        mock_activity: MagicMock,
        mock_acquire: MagicMock,
        _mock_write_meta: MagicMock,
        stands_down: bool,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = WORKFLOW_RUN_ID
        schema = _schema_with_config({})
        ExternalDataSchema.objects.filter(id=schema.id).update(sync_type=ExternalDataSchema.SyncType.CDC)

        with patch(_GATE, return_value=stands_down):
            result = acquire_v3_pipeline_lock_activity(
                AcquireV3LockActivityInputs(team_id=schema.team_id, schema_id=schema.id)
            )

        assert result.deferred is stands_down
        assert result.acquired is not stands_down
        assert result.stood_down_reason == (CDC_NOTHING_TO_LOAD if stands_down else None)
        assert mock_acquire.called is not stands_down


@pytest.mark.django_db
class TestSkippedRunResumesPausedSchedule:
    @pytest.mark.parametrize("unpause_error", [None, RuntimeError("temporal down")], ids=["unpauses", "unpause_fails"])
    @pytest.mark.parametrize(
        "marker",
        ["wf-ad-hoc", "wf-other", True],
        ids=["own_marker", "other_run_marker", "legacy_marker"],
    )
    @pytest.mark.parametrize("outcome", ["deferred", "cdc_stood_down", "not_acquired", "acquired"])
    @patch(f"{MODULE}.write_v3_pipeline_lock_meta")
    @patch(f"{MODULE}._take_over_lock_if_holder_finished", return_value=False)
    @patch(f"{MODULE}.acquire_v3_pipeline_lock")
    @patch(f"{MODULE}.activity")
    @patch(f"{MODULE}.bind_contextvars")
    def test_schedule_resume(
        self,
        _bind: MagicMock,
        mock_activity: MagicMock,
        mock_acquire: MagicMock,
        _mock_take_over: MagicMock,
        _mock_write_meta: MagicMock,
        outcome: str,
        marker: str | bool,
        unpause_error: Exception | None,
    ) -> None:
        mock_activity.info.return_value.workflow_run_id = WORKFLOW_RUN_ID
        mock_activity.info.return_value.workflow_id = "wf-ad-hoc"
        mock_acquire.return_value = outcome == "acquired"
        config: dict = {"admin_unpause_schedule_after_run": marker}
        if outcome == "deferred":
            config["failure_streak"] = _streak(5, timedelta(minutes=2))
        schema = _schema_with_config(config)
        if outcome == "cdc_stood_down":
            ExternalDataSchema.objects.filter(id=schema.id).update(sync_type=ExternalDataSchema.SyncType.CDC)

        with (
            patch(_GATE, return_value=outcome == "cdc_stood_down"),
            patch(
                "products.warehouse_sources.backend.ad_hoc_sync.a_unpause_external_data_schedule",
                side_effect=unpause_error,
            ) as mock_unpause,
        ):
            result = acquire_v3_pipeline_lock_activity(
                AcquireV3LockActivityInputs(team_id=schema.team_id, schema_id=schema.id)
            )

        skipped = outcome != "acquired"
        assert (result.acquired, result.deferred, result.stood_down_reason) == (
            outcome == "acquired",
            outcome in ("deferred", "cdc_stood_down"),
            CDC_NOTHING_TO_LOAD if outcome == "cdc_stood_down" else None,
        )
        assert result.token == WORKFLOW_RUN_ID
        should_unpause = skipped and marker == "wf-ad-hoc"
        assert mock_unpause.called is should_unpause
        schema.refresh_from_db()
        marker_removed = should_unpause and unpause_error is None
        assert ("admin_unpause_schedule_after_run" not in schema.sync_type_config) is marker_removed


class TestTakeOverStaleLock:
    HOLDER_TOKEN = "stale-run-999"

    def _run(self, logger: object | None = None) -> bool:
        from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.acquire_v3_lock import (
            _take_over_lock_if_holder_finished,
        )

        inputs = AcquireV3LockActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID)
        return _take_over_lock_if_holder_finished(inputs, WORKFLOW_RUN_ID, logger or MagicMock())

    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=True)
    @patch(f"{MODULE}.get_v3_pipeline_lock_holder", return_value=None)
    def test_retries_acquire_when_lock_vanished(self, _holder: MagicMock, mock_acquire: MagicMock) -> None:
        assert self._run() is True
        mock_acquire.assert_called_once_with(TEAM_ID, str(SCHEMA_ID), WORKFLOW_RUN_ID)

    @patch(f"{MODULE}.get_v3_pipeline_lock_meta", return_value=None)
    @patch(
        f"{MODULE}._describe_holder_workflow",
        return_value=HolderWorkflowDescription(
            status=WorkflowExecutionStatus.RUNNING, job=None, status_is_assumed=False
        ),
    )
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.get_v3_pipeline_lock_holder", return_value=HOLDER_TOKEN)
    def test_fails_closed_when_holder_workflow_running(
        self, _holder: MagicMock, _close: MagicMock, _describe: MagicMock, _meta: MagicMock
    ) -> None:
        assert self._run() is False

    @patch(f"{MODULE}.get_v3_pipeline_lock_meta", return_value=None)
    @patch(
        f"{MODULE}._describe_holder_workflow",
        return_value=HolderWorkflowDescription(status=None, job=None, status_is_assumed=False),
    )
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.get_v3_pipeline_lock_holder", return_value=HOLDER_TOKEN)
    def test_fails_closed_when_describe_fails(
        self, _holder: MagicMock, _close: MagicMock, _describe: MagicMock, _meta: MagicMock
    ) -> None:
        with capture_logs() as logs:
            assert self._run(structlog.get_logger()) is False

        (logged,) = logs
        assert scrub_log_event(None, "warning", logged)["holder_run_id"] == self.HOLDER_TOKEN

    @pytest.mark.parametrize(
        "holder_status, expected_takeover",
        [
            (WorkflowExecutionStatus.RUNNING, False),
            (WorkflowExecutionStatus.COMPLETED, True),
            (WorkflowExecutionStatus.TERMINATED, True),
        ],
        ids=["running_fails_closed", "completed_takes_over", "terminated_takes_over"],
    )
    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=True)
    @patch(f"{MODULE}.release_v3_pipeline_lock")
    @patch(f"{MODULE}.sync_connect")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.get_v3_pipeline_lock_meta")
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.get_v3_pipeline_lock_holder")
    def test_no_job_row_with_meta_asks_temporal(
        self,
        mock_holder: MagicMock,
        _close: MagicMock,
        mock_meta: MagicMock,
        mock_job_model: MagicMock,
        mock_sync_connect: MagicMock,
        mock_release: MagicMock,
        mock_acquire: MagicMock,
        holder_status: WorkflowExecutionStatus,
        expected_takeover: bool,
    ) -> None:
        # Core race: meta lets us ask Temporal instead of assuming a pre-job-row
        # holder crashed; a young token proves Temporal's answer beats the age grace.
        holder_token = _uuid7_token(age_seconds=2)
        mock_holder.return_value = holder_token
        mock_meta.return_value = {"run_id": holder_token, "workflow_id": "wf-holder-1"}
        mock_job_model.objects.filter.return_value.order_by.return_value.only.return_value.first.return_value = None
        handle = MagicMock()
        handle.describe = AsyncMock(return_value=MagicMock(status=holder_status))
        mock_sync_connect.return_value.get_workflow_handle.return_value = handle

        assert self._run() is expected_takeover
        mock_sync_connect.return_value.get_workflow_handle.assert_called_once_with("wf-holder-1", run_id=holder_token)
        if expected_takeover:
            mock_release.assert_called_once_with(TEAM_ID, str(SCHEMA_ID), holder_token)
        else:
            mock_release.assert_not_called()

    @pytest.mark.parametrize(
        "holder_age_seconds, meta, expected_takeover",
        [
            (60, None, False),
            (7200, None, True),
            (60, {"run_id": "some-other-run", "workflow_id": "wf-stale"}, False),
            (None, None, True),
        ],
        ids=[
            "young_holder_fails_closed",
            "old_holder_takes_over",
            "stale_meta_ignored_grace_applies",
            "undecodable_token_takes_over",
        ],
    )
    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=True)
    @patch(f"{MODULE}.release_v3_pipeline_lock")
    @patch(f"{MODULE}.sync_connect")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.get_v3_pipeline_lock_meta")
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.get_v3_pipeline_lock_holder")
    def test_no_job_row_without_meta_applies_age_grace(
        self,
        mock_holder: MagicMock,
        _close: MagicMock,
        mock_meta: MagicMock,
        mock_job_model: MagicMock,
        mock_sync_connect: MagicMock,
        mock_release: MagicMock,
        mock_acquire: MagicMock,
        holder_age_seconds: float | None,
        meta: dict | None,
        expected_takeover: bool,
    ) -> None:
        # Legacy/crash path (no usable meta): without a workflow_id the token's
        # UUIDv7 age decides; undecodable tokens keep today's take-over behavior.
        holder_token = _uuid7_token(holder_age_seconds) if holder_age_seconds is not None else self.HOLDER_TOKEN
        mock_holder.return_value = holder_token
        mock_meta.return_value = meta
        mock_job_model.objects.filter.return_value.order_by.return_value.only.return_value.first.return_value = None

        assert self._run() is expected_takeover
        mock_sync_connect.assert_not_called()
        if expected_takeover:
            mock_release.assert_called_once_with(TEAM_ID, str(SCHEMA_ID), holder_token)
        else:
            mock_release.assert_not_called()

    @pytest.mark.parametrize(
        "holder_status",
        ["Completed", "Failed"],
        ids=["holder_completed", "holder_failed"],
    )
    @patch(f"{MODULE}.get_v3_pipeline_lock_meta", return_value=None)
    @patch(f"{MODULE}.acquire_v3_pipeline_lock", return_value=True)
    @patch(f"{MODULE}.release_v3_pipeline_lock")
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.get_v3_pipeline_lock_holder", return_value=HOLDER_TOKEN)
    def test_takes_over_when_holder_job_terminal(
        self,
        _holder: MagicMock,
        _close: MagicMock,
        mock_release: MagicMock,
        mock_acquire: MagicMock,
        _meta: MagicMock,
        holder_status: str,
    ) -> None:
        holder_job = MagicMock()
        holder_job.status = holder_status
        with patch(
            f"{MODULE}._describe_holder_workflow",
            return_value=HolderWorkflowDescription(
                status=WorkflowExecutionStatus.COMPLETED, job=holder_job, status_is_assumed=False
            ),
        ):
            assert self._run() is True
        mock_release.assert_called_once_with(TEAM_ID, str(SCHEMA_ID), self.HOLDER_TOKEN)

    @patch(f"{MODULE}.get_v3_pipeline_lock_meta", return_value=None)
    @patch(f"{MODULE}._take_over_stale_running_job", return_value=False)
    @patch(f"{MODULE}.close_old_connections")
    @patch(f"{MODULE}.get_v3_pipeline_lock_holder", return_value=HOLDER_TOKEN)
    def test_delegates_to_queue_db_when_job_running(
        self,
        _holder: MagicMock,
        _close: MagicMock,
        mock_stale: MagicMock,
        _meta: MagicMock,
    ) -> None:
        holder_job = MagicMock()
        holder_job.status = "Running"
        with patch(
            f"{MODULE}._describe_holder_workflow",
            return_value=HolderWorkflowDescription(
                status=WorkflowExecutionStatus.COMPLETED, job=holder_job, status_is_assumed=False
            ),
        ):
            assert self._run() is False
        mock_stale.assert_called_once()


class TestTakeOverStaleRunningJob:
    HOLDER_TOKEN = "stale-run-999"

    def _run(self, *, holder_created_at: datetime | None = None) -> bool:
        from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.acquire_v3_lock import (
            _take_over_stale_running_job,
        )

        inputs = AcquireV3LockActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID)
        holder_job = MagicMock()
        holder_job.id = "job-123"
        holder_job.status = "Running"
        holder_job.created_at = holder_created_at or datetime.now(UTC) - timedelta(hours=1)
        return _take_over_stale_running_job(inputs, self.HOLDER_TOKEN, WORKFLOW_RUN_ID, holder_job, MagicMock())

    @patch(f"{MODULE}._release_and_acquire", return_value=True)
    @patch(f"{MODULE}.update_external_job_status")
    @patch(f"{MODULE}.BatchQueue")
    @patch(f"{MODULE}.psycopg.Connection")
    def test_takes_over_when_no_batches(
        self,
        mock_conn_cls: MagicMock,
        mock_queue: MagicMock,
        mock_update: MagicMock,
        mock_release: MagicMock,
    ) -> None:
        mock_queue.get_run_activity_summary.return_value = RunActivitySummary(
            has_batches=False, has_non_terminal=False, is_stale=True
        )
        assert self._run() is True
        mock_update.assert_called_once()

    # A live loader keeps the lock past the max hold: a takeover lets the new run's batch 0
    # overwrite the table while the old loader is still merging and then publishing it.
    @pytest.mark.parametrize(
        "is_stale,hold_hours,expect_takeover",
        [
            pytest.param(False, 1, False, id="live_holder_within_max_hold"),
            pytest.param(False, 25, False, id="live_holder_past_max_hold"),
            pytest.param(True, 1, True, id="stale_holder_within_max_hold"),
            pytest.param(True, 25, True, id="stale_holder_past_max_hold"),
        ],
    )
    @time_machine.travel("2026-01-15 12:00:00+00:00", tick=False)
    @patch(f"{MODULE}._release_and_acquire", return_value=True)
    @patch(f"{MODULE}.update_external_job_status")
    @patch(f"{MODULE}.BatchQueue")
    @patch(f"{MODULE}.psycopg.Connection")
    def test_takes_over_only_a_stale_holder_with_pending_batches(
        self,
        mock_conn_cls: MagicMock,
        mock_queue: MagicMock,
        mock_update: MagicMock,
        mock_release: MagicMock,
        is_stale: bool,
        hold_hours: int,
        expect_takeover: bool,
    ) -> None:
        mock_queue.get_run_activity_summary.return_value = RunActivitySummary(
            has_batches=True, has_non_terminal=True, is_stale=is_stale
        )

        assert self._run(holder_created_at=datetime.now(UTC) - timedelta(hours=hold_hours)) is expect_takeover

        assert mock_queue.fail_batches_for_job_sync.called is expect_takeover
        assert mock_update.called is expect_takeover
        assert mock_release.called is expect_takeover

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.psycopg.Connection")
    def test_fails_closed_when_queue_db_unreachable(
        self,
        mock_conn_cls: MagicMock,
        mock_capture: MagicMock,
    ) -> None:
        mock_conn_cls.connect.side_effect = RuntimeError("connection refused")
        assert self._run() is False

    # A PgBouncer pool-saturation blip (query_wait_timeout) clears on its own, so it must not be
    # reported to error tracking as a bug - unlike a genuine failure from the queue DB query.
    @pytest.mark.parametrize(
        "error,expect_captured",
        [
            pytest.param(psycopg.errors.ProtocolViolation("query_wait_timeout"), False, id="transient_pool_timeout"),
            pytest.param(ValueError("unexpected row shape"), True, id="genuine_bug"),
        ],
    )
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.BatchQueue")
    @patch(f"{MODULE}.psycopg.Connection")
    def test_capture_exception_skipped_for_transient_queue_db_errors(
        self,
        mock_conn_cls: MagicMock,
        mock_queue: MagicMock,
        mock_capture: MagicMock,
        error: Exception,
        expect_captured: bool,
    ) -> None:
        mock_queue.get_run_activity_summary.side_effect = error
        assert self._run() is False
        assert mock_capture.called is expect_captured

    @patch(f"{MODULE}._release_and_acquire", return_value=True)
    @patch(f"{MODULE}.update_external_job_status")
    @patch(f"{MODULE}.BatchQueue")
    @patch(f"{MODULE}.psycopg.Connection")
    def test_takeover_fails_the_holders_queue_batches(
        self,
        mock_conn_cls: MagicMock,
        mock_queue: MagicMock,
        mock_update: MagicMock,
        mock_release: MagicMock,
    ) -> None:
        # Leftover claimable batches loaded after takeover stale-overwrite newer
        # data or flip the FAILED job back to COMPLETED.
        mock_queue.get_run_activity_summary.return_value = RunActivitySummary(
            has_batches=True, has_non_terminal=True, is_stale=True
        )
        assert self._run() is True
        mock_queue.fail_batches_for_job_sync.assert_called_once()
        assert mock_queue.fail_batches_for_job_sync.call_args[1]["job_id"] == "job-123"

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.update_external_job_status")
    @patch(f"{MODULE}.BatchQueue")
    @patch(f"{MODULE}.psycopg.Connection")
    def test_fails_closed_when_queue_batch_fail_fails(
        self,
        mock_conn_cls: MagicMock,
        mock_queue: MagicMock,
        mock_update: MagicMock,
        mock_capture: MagicMock,
    ) -> None:
        # If the batches can't be made terminal, stealing the lock would leave
        # them claimable under a FAILED job — the exact window this guards.
        mock_queue.get_run_activity_summary.return_value = RunActivitySummary(
            has_batches=True, has_non_terminal=True, is_stale=True
        )
        mock_queue.fail_batches_for_job_sync.side_effect = RuntimeError("queue write failed")
        assert self._run() is False
        mock_update.assert_not_called()


class TestReleaseV3PipelineLockActivity:
    @patch(f"{MODULE}.release_v3_pipeline_lock")
    @patch(f"{MODULE}.bind_contextvars")
    def test_delegates_to_sync_lock(self, _bind: MagicMock, mock_release: MagicMock) -> None:
        inputs = ReleaseV3LockActivityInputs(
            team_id=TEAM_ID,
            schema_id=SCHEMA_ID,
            token=WORKFLOW_RUN_ID,
        )

        release_v3_pipeline_lock_activity(inputs)

        mock_release.assert_called_once_with(TEAM_ID, str(SCHEMA_ID), WORKFLOW_RUN_ID)
