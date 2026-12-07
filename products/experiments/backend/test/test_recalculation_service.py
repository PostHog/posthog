from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import AsyncMock, call, patch

from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized
from rest_framework.exceptions import ValidationError
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.models.scoping import team_scope
from posthog.models.user import User

from products.experiments.backend.metric_calculation.config import get_metric_calculation_config
from products.experiments.backend.metric_calculation.results import _recalc_fingerprint
from products.experiments.backend.models.experiment import (
    Experiment,
    ExperimentMetricResult,
    ExperimentMetricsRecalculation,
    ExperimentSavedMetric,
    ExperimentToSavedMetric,
)
from products.experiments.backend.recalculation.admission import (
    RECALCULATION_AGE_LIMIT_FEATURE_FLAG,
    RECALCULATION_WINDOW_TOO_LONG_MESSAGE,
    MetricsRecalculationStart,
    MetricsRecalculationStartOutcome,
    exceeds_recalculation_age_limit,
    request_recalculation,
    request_recalculation_without_age_limit,
    start_metrics_recalculation,
    start_metrics_recalculation_without_age_limit,
)
from products.experiments.backend.recalculation.payloads import build_timeseries_cold_start_payload, get_run_results
from products.experiments.backend.recalculation.query_progress import get_live_query_progress
from products.experiments.backend.recalculation.rate_limit import RecalculationRateLimited
from products.experiments.backend.recalculation.runs import (
    get_active_recalculation,
    get_latest_recalculation,
    get_recalculation_by_id,
)
from products.experiments.backend.test.utils import patch_calculation_key_version
from products.feature_flags.backend.models.feature_flag import FeatureFlag


def _mean_metric(uuid: str) -> dict:
    return {
        "uuid": uuid,
        "kind": "ExperimentMetric",
        "metric_type": "mean",
        "source": {"kind": "EventsNode", "event": "purchase"},
    }


def _calculation_key(experiment: Experiment, metric_uuid: str) -> str:
    calculation_config = get_metric_calculation_config(experiment, metric_uuid)
    assert calculation_config is not None
    return calculation_config.calculation_key()


_DISPATCH_MODULE = "products.experiments.backend.temporal.recalculation.dispatch"


def _workflow_running() -> SimpleNamespace:
    return SimpleNamespace(status=WorkflowExecutionStatus.RUNNING)


def _workflow_closed() -> SimpleNamespace:
    return SimpleNamespace(status=WorkflowExecutionStatus.COMPLETED)


def _workflow_not_found() -> RPCError:
    return RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")


def _temporal_unavailable() -> RPCError:
    return RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")


def _describe(outcome: SimpleNamespace | Exception) -> AsyncMock:
    if isinstance(outcome, Exception):
        return AsyncMock(side_effect=outcome)
    return AsyncMock(return_value=outcome)


@pytest.mark.django_db(transaction=True)
class TestRecalculationService(BaseTest):
    def _flag(self, key: str) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key=key,
            name=f"Flag for {key}",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "name": "Control", "rollout_percentage": 50},
                        {"key": "test", "name": "Test", "rollout_percentage": 50},
                    ]
                },
            },
        )

    def _launched_experiment(self, flag_key: str = "svc-flag") -> Experiment:
        exp = Experiment.objects.create(
            team=self.team,
            created_by=self.user,
            feature_flag=self._flag(flag_key),
            name="exp",
            start_date=timezone.now() - timedelta(days=30),
        )
        exp.metrics = [_mean_metric("m1")]
        exp.save()
        return exp

    def test_request_recalculation_creates_pending(self):
        exp = self._launched_experiment()
        result = request_recalculation(exp, self.user, "manual")
        assert result["status"] == "pending"
        assert result["is_existing"] is False
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 1

    def test_request_recalculation_sets_total_metrics_from_experiment(self):
        # inline primary + inline secondary + one saved (shared) metric → total of 3
        exp = self._launched_experiment(flag_key="total-metrics")
        exp.metrics = [_mean_metric("p1")]
        exp.metrics_secondary = [_mean_metric("s1")]
        exp.save()
        saved = ExperimentSavedMetric.objects.create(
            team=self.team,
            name="saved-shared1",
            query={"uuid": "shared1", "kind": "ExperimentMetric", "metric_type": "mean"},
        )
        ExperimentToSavedMetric.objects.create(experiment=exp, saved_metric=saved, metadata={"type": "primary"})

        result = request_recalculation(exp, self.user, "manual")

        row = ExperimentMetricsRecalculation.objects.get(id=result["id"])
        assert row.total_metrics == 3
        assert set(row.metric_uuids) == {"p1", "s1", "shared1"}

    @parameterized.expand(
        [
            # (name, trigger, latest_status, latest_trigger, minutes_since_completed, expects_new_run)
            ("manual_inside_window_is_rate_limited", "manual", "completed", "manual", 2, False),
            ("agent_mcp_inside_window_is_rate_limited", "agent_mcp", "completed", "manual", 2, False),
            ("manual_outside_window_starts_new", "manual", "completed", "manual", 6, True),
            ("manual_after_failed_run_starts_new", "manual", "failed", "manual", 2, True),
            ("manual_after_timeseries_sync_starts_new", "manual", "completed", "timeseries_sync", 2, True),
            ("heal_inside_window_starts_new", "heal_latest_run", "completed", "manual", 2, True),
            ("manual_retry_inside_window_starts_new", "manual_retry", "completed", "manual", 2, True),
        ]
    )
    @patch("products.experiments.backend.organization_flags.feature_enabled_or_false", return_value=True)
    def test_request_recalculation_user_refresh_window(
        self,
        name: str,
        trigger: str,
        latest_status: str,
        latest_trigger: str,
        minutes_since_completed: int,
        expects_new_run: bool,
        _mock_flag,
    ):
        exp = self._launched_experiment(flag_key=f"window-{name}")
        now = timezone.now()
        # query_to sits a day back, as on a stopped experiment, so the window can only come from completed_at.
        latest = ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status=latest_status,
            trigger=latest_trigger,
            query_to=now - timedelta(days=1),
            completed_at=now - timedelta(minutes=minutes_since_completed),
        )

        if expects_new_run:
            result = request_recalculation(exp, self.user, trigger)
            assert result["is_existing"] is False
            assert result["id"] != str(latest.id)
            assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 2
            return

        with pytest.raises(RecalculationRateLimited) as exc_info:
            request_recalculation(exp, self.user, trigger)
        # Three minutes of the window remain; the wait tells the caller when to try again.
        assert exc_info.value.wait is not None
        assert 170 <= exc_info.value.wait <= 180
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 1

    @parameterized.expand(
        [
            ("fresh_latest_is_returned", None, 1, False),
            ("stale_latest_starts_new", None, 13, True),
            ("ended_latest_that_reaches_the_end_is_returned", 48, 48, False),
            ("ended_latest_a_few_hours_short_of_the_end_is_returned", 48, 53, False),
            ("ended_latest_that_stops_well_before_the_end_starts_new", 48, 61, True),
        ]
    )
    def test_stale_refresh_checks_result_age_with_server_time(
        self, name: str, ended_hours_ago: int | None, query_to_hours_ago: int, expects_new_run: bool
    ):
        now = timezone.now()
        exp = self._launched_experiment(flag_key=f"stale-{name}")
        if ended_hours_ago is not None:
            exp.end_date = now - timedelta(hours=ended_hours_ago)
            exp.save()
        latest = ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status="completed",
            trigger="manual",
            query_to=now - timedelta(hours=query_to_hours_ago),
            completed_at=now - timedelta(hours=query_to_hours_ago),
        )

        result = request_recalculation(exp, self.user, "stale_refresh")

        assert result["is_existing"] is not expects_new_run
        assert (result["id"] == str(latest.id)) is not expects_new_run
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == (2 if expects_new_run else 1)

    @override_settings(DEBUG=True, TEST=False)
    @patch("products.experiments.backend.organization_flags.feature_enabled_or_false", return_value=True)
    def test_request_recalculation_skips_the_refresh_window_in_local_development(self, _mock_flag):
        exp = self._launched_experiment(flag_key="window-debug")
        ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status="completed",
            trigger="manual",
            query_to=timezone.now() - timedelta(days=1),
            completed_at=timezone.now() - timedelta(minutes=2),
        )

        result = request_recalculation(exp, self.user, "manual")

        assert result["is_existing"] is False
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 2

    @patch("products.experiments.backend.organization_flags.feature_enabled_or_false", return_value=False)
    def test_request_recalculation_skips_the_refresh_window_when_the_flag_is_off(self, _mock_flag):
        exp = self._launched_experiment(flag_key="window-flag-off")
        ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status="completed",
            trigger="manual",
            query_to=timezone.now() - timedelta(days=1),
            completed_at=timezone.now() - timedelta(minutes=2),
        )

        result = request_recalculation(exp, self.user, "manual")

        assert result["is_existing"] is False
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 2

    @parameterized.expand(
        [
            # (name, request function, age-limit flag outcome, experiment age in days, active run age in minutes,
            # expected status, whether the results page reads the experiment as over the age limit)
            ("flag_off_over_limit_starts_new", request_recalculation, False, 181, None, "pending", False),
            (
                "flag_error_over_limit_starts_new",
                request_recalculation,
                RuntimeError("flags down"),
                181,
                None,
                "pending",
                False,
            ),
            ("under_limit_starts_new", request_recalculation, True, 179, None, "pending", False),
            ("at_limit_starts_new", request_recalculation, True, 180, None, "pending", False),
            ("over_limit_is_rejected", request_recalculation, True, 181, None, "failed", True),
            ("over_limit_reuses_active_run", request_recalculation, True, 181, 5, "pending", True),
            ("over_limit_fails_a_stale_run", request_recalculation, True, 181, 120, "failed", True),
            (
                "admin_over_limit_starts_new",
                request_recalculation_without_age_limit,
                True,
                181,
                None,
                "pending",
                True,
            ),
        ]
    )
    @time_machine.travel("2026-09-01T12:00:00Z", tick=False)
    def test_request_recalculation_age_limit(
        self,
        name: str,
        request: Callable[[Experiment, User | None, str], dict],
        flag_outcome: bool | Exception,
        age_days: int,
        active_run_minutes: int | None,
        expected_status: str,
        expected_over_limit: bool,
    ):
        def evaluate_flag(key: str, *args, **kwargs) -> bool:
            if key != RECALCULATION_AGE_LIMIT_FEATURE_FLAG:
                return False
            if isinstance(flag_outcome, Exception):
                raise flag_outcome
            return flag_outcome

        exp = self._launched_experiment(flag_key=f"age-{name}")
        exp.start_date = timezone.now() - timedelta(days=age_days)
        exp.save()
        previous = ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status="completed",
            query_to=timezone.now() - timedelta(days=1),
            completed_at=timezone.now() - timedelta(days=1),
        )
        ExperimentMetricsRecalculation.objects.filter(id=previous.id).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        active = None
        if active_run_minutes is not None:
            active = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="pending")
            ExperimentMetricsRecalculation.objects.filter(id=active.id).update(
                created_at=timezone.now() - timedelta(minutes=active_run_minutes)
            )

        with (
            patch(
                "products.experiments.backend.organization_flags.feature_enabled_or_false", side_effect=evaluate_flag
            ),
            patch("products.experiments.backend.recalculation.admission.posthoganalytics.capture") as mock_capture,
            patch(f"{_DISPATCH_MODULE}._describe_recalculation_workflow", new=_describe(_workflow_not_found())),
            patch("products.experiments.backend.recalculation.admission.cancel_superseded_workflows") as mock_cancel,
            self.captureOnCommitCallbacks(execute=True),
        ):
            over_limit = exceeds_recalculation_age_limit(exp)
            result = request(exp, self.user, "manual")

        assert over_limit is expected_over_limit
        assert result["status"] == expected_status
        assert result["is_existing"] is (active_run_minutes is not None and expected_status == "pending")
        if expected_status == "pending":
            mock_capture.assert_not_called()
            return
        if active is not None:
            active.refresh_from_db()
            assert active.status == "failed"
            mock_cancel.assert_called_once_with([str(active.id)])

        row = ExperimentMetricsRecalculation.objects.get(id=result["id"])
        assert row.completed_at == timezone.now()
        assert row.query_to == previous.query_to
        assert row.metric_errors == {
            "m1": {
                "step": "request",
                "message": RECALCULATION_WINDOW_TOO_LONG_MESSAGE,
                "error_type": "recalculation_window_too_long",
                "retriable": False,
                "timestamp": timezone.now().isoformat(),
            }
        }
        assert get_latest_recalculation(exp) == row
        mock_capture.assert_called_once()
        assert mock_capture.call_args.kwargs["event"] == "experiment recalculation rejected"
        assert mock_capture.call_args.kwargs["properties"] == {
            "experiment_id": exp.id,
            "team_id": self.team.id,
            "organization_id": str(self.organization.id),
            "trigger": "manual",
            "recalculation_id": result["id"],
            "experiment_age_days": 181,
            "max_age_days": 180,
        }

    @parameterized.expand(
        [
            (
                "age_limit_rejects_the_run",
                start_metrics_recalculation,
                MetricsRecalculationStartOutcome.REJECTED,
                "failed",
            ),
            (
                "staff_start_skips_the_age_limit",
                start_metrics_recalculation_without_age_limit,
                MetricsRecalculationStartOutcome.STARTED,
                "pending",
            ),
        ]
    )
    def test_start_on_an_experiment_over_the_age_limit(
        self,
        name: str,
        start: Callable[[Experiment, User | None, str], MetricsRecalculationStart],
        expected_outcome: MetricsRecalculationStartOutcome,
        expected_status: str,
    ):
        exp = self._launched_experiment(flag_key=f"start-{name}")
        exp.start_date = timezone.now() - timedelta(days=181)
        exp.save()

        with (
            patch(
                "products.experiments.backend.organization_flags.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key == RECALCULATION_AGE_LIMIT_FEATURE_FLAG,
            ),
            patch(
                "products.experiments.backend.recalculation.admission.start_metrics_recalculation_workflow"
            ) as dispatch,
        ):
            started = start(exp, self.user, "manual")

        assert started.outcome == expected_outcome
        assert ExperimentMetricsRecalculation.objects.get(id=started.recalculation_id).status == expected_status
        expected_dispatches = (
            [call(started.recalculation_id, team_id=self.team.id, organization_id=str(self.organization.id))]
            if expected_outcome == MetricsRecalculationStartOutcome.STARTED
            else []
        )
        assert dispatch.call_args_list == expected_dispatches

    def test_request_recalculation_is_idempotent(self):
        exp = self._launched_experiment()
        first = request_recalculation(exp, self.user, "manual")
        second = request_recalculation(exp, self.user, "manual")
        assert second["is_existing"] is True
        assert second["id"] == first["id"]
        # Only one job row was created across both calls.
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 1

    @parameterized.expand(
        [
            # (name, status, stale_field, age in minutes, workflow describe outcome, row kept). Both lifecycle
            # anchors must release the experiment when their timestamp is past the staleness threshold and the
            # workflow is gone, or a Temporal-connect failure that also lost its rollback UPDATE locks the
            # experiment out of recalculations. A run whose workflow still runs, or whose state is unknown, keeps
            # its row until the ceiling, because its calcs can wait in a queue with no time budget.
            ("pending_stale_by_created_at", "pending", "created_at", 45, _workflow_not_found(), False),
            ("in_progress_stale_by_started_at", "in_progress", "started_at", 45, _workflow_closed(), False),
            ("pending_workflow_running", "pending", "created_at", 45, _workflow_running(), True),
            ("in_progress_workflow_running", "in_progress", "started_at", 45, _workflow_running(), True),
            ("in_progress_describe_error", "in_progress", "started_at", 45, TimeoutError(), True),
            ("in_progress_describe_rpc_error", "in_progress", "started_at", 45, _temporal_unavailable(), True),
            ("in_progress_past_ceiling", "in_progress", "started_at", 75, _workflow_running(), False),
        ]
    )
    def test_request_recalculation_recovers_from_stale_active_row(
        self,
        name: str,
        status: str,
        stale_field: str,
        age_minutes: int,
        describe_outcome: SimpleNamespace | Exception,
        row_kept: bool,
    ):
        exp = self._launched_experiment(flag_key=f"stale-{name}")
        long_ago = timezone.now() - timedelta(minutes=age_minutes)
        stale_kwargs: dict = {"team": self.team, "experiment": exp, "status": status}
        if stale_field == "created_at":
            # created_at uses auto_now_add so we have to update after create.
            stale_row = ExperimentMetricsRecalculation.objects.create(**stale_kwargs)
            ExperimentMetricsRecalculation.objects.filter(id=stale_row.id).update(created_at=long_ago)
        else:
            stale_row = ExperimentMetricsRecalculation.objects.create(**stale_kwargs, started_at=long_ago)

        with (
            patch(
                f"{_DISPATCH_MODULE}._describe_recalculation_workflow", new=_describe(describe_outcome)
            ) as mock_describe,
            patch(f"{_DISPATCH_MODULE}.capture_exception") as mock_capture_exception,
            patch("products.experiments.backend.recalculation.admission.cancel_superseded_workflows") as mock_cancel,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = request_recalculation(exp, self.user, "manual")

        stale_row.refresh_from_db()
        if row_kept:
            assert result["is_existing"] is True
            assert result["id"] == str(stale_row.id)
            assert stale_row.status == status
            mock_cancel.assert_not_called()
            assert mock_capture_exception.called is isinstance(describe_outcome, Exception)
            return

        # A fresh row was created (NOT the stale one), the stale row was marked FAILED, and its workflow
        # was cancelled so it can't keep executing alongside the replacement run.
        assert result["is_existing"] is False
        assert result["id"] != str(stale_row.id)
        assert stale_row.status == "failed"
        mock_cancel.assert_called_once_with([str(stale_row.id)])
        # Past the ceiling the row is stale whatever Temporal says, so Temporal is not asked.
        assert mock_describe.await_count == (0 if age_minutes > 60 else 1)

    def test_request_recalculation_does_not_recover_recent_active_row(self):
        # Defensive: a row created N minutes ago (well under the threshold) must still block, no matter the
        # status. This pins the threshold is doing real work and we aren't accidentally short-circuiting it.
        exp = self._launched_experiment(flag_key="recent-pending")
        recent_row = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="pending")
        result = request_recalculation(exp, self.user, "manual")
        assert result["is_existing"] is True
        assert result["id"] == str(recent_row.id)

    def test_request_recalculation_without_a_user(self):
        exp = self._launched_experiment(flag_key="no-user")
        result = request_recalculation(exp, None, "stale_refresh")
        assert result["is_existing"] is False
        recalc = ExperimentMetricsRecalculation.objects.get(id=result["id"])
        assert recalc.created_by is None
        assert recalc.trigger == "stale_refresh"

    def test_request_recalculation_rejects_unlaunched(self):
        exp = Experiment.objects.create(
            team=self.team, created_by=self.user, feature_flag=self._flag("unlaunched"), name="draft"
        )
        with pytest.raises(ValidationError):
            request_recalculation(exp, self.user, "manual")

    @parameterized.expand(
        [
            ("manual",),
            ("experiment_launch",),
            ("experiment_stop",),
            ("experiment_update",),
        ]
    )
    def test_request_recalculation_persists_trigger(self, trigger: str):
        exp = self._launched_experiment(flag_key=f"trigger-{trigger}")
        result = request_recalculation(exp, self.user, trigger)
        assert result["trigger"] == trigger
        row = ExperimentMetricsRecalculation.objects.get(id=result["id"])
        assert row.trigger == trigger

    def test_latest_stays_terminal_while_a_run_is_active(self):
        # Reload while recalculating: the terminal results must keep coming back from get_latest_recalculation
        # while get_active_recalculation separately surfaces the executing run for the client to poll.
        exp = self._launched_experiment()
        done = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="completed")
        pending = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="pending")
        latest = get_latest_recalculation(exp)
        active = get_active_recalculation(exp)
        assert latest is not None and latest.id == done.id
        assert active is not None and active.id == pending.id

    def test_get_latest_recalculation_returns_most_recent_completed(self):
        exp = self._launched_experiment(flag_key="latest-terminal")
        first_done = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="completed")
        # A force-failed tombstone (no metric_errors) has nothing to display and must not shadow older results.
        ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="failed")
        second_done = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="completed")
        latest = get_latest_recalculation(exp)
        assert latest is not None
        assert latest.id == second_done.id
        assert latest.id != first_done.id

    @parameterized.expand(
        [
            # (name, row_kwargs, stale_created_at, expect_active, expect_latest)
            ("never_ran", None, False, False, False),
            ("fresh_pending", {"status": "pending"}, False, True, False),
            ("fresh_in_progress", {"status": "in_progress", "started_at": "now"}, False, True, False),
            ("stale_pending", {"status": "pending"}, True, False, False),
            ("stale_in_progress", {"status": "in_progress", "started_at": "old"}, False, False, False),
            # Past the staleness threshold but inside the ceiling, with a running workflow: still the active run.
            ("queued_in_progress", {"status": "in_progress", "started_at": "queued"}, False, True, False),
            ("completed", {"status": "completed"}, False, False, True),
            (
                "failed_finalized_with_errors",
                {"status": "failed", "completed_at": "now", "metric_errors": {"m1": {"message": "boom"}}},
                False,
                False,
                True,
            ),
            # Finalized run whose failures live only in FAILED result rows (crash between the result write
            # and the metric_errors write): still the latest terminal run, must not be hidden.
            ("failed_finalized_without_errors", {"status": "failed", "completed_at": "now"}, False, False, True),
            # No completed_at means the finalize step never ran: a trigger-failure tombstone or a
            # superseded row. Nothing to display, must not shadow older results.
            ("failed_tombstone", {"status": "failed"}, False, False, False),
        ]
    )
    def test_latest_and_active_row_eligibility(
        self, name: str, row_kwargs: dict | None, stale_created_at: bool, expect_active: bool, expect_latest: bool
    ):
        exp = self._launched_experiment(flag_key=f"latest-{name}")
        row = None
        if row_kwargs is not None:
            kwargs = dict(row_kwargs)
            if kwargs.get("started_at") == "now":
                kwargs["started_at"] = timezone.now()
            elif kwargs.get("started_at") == "old":
                kwargs["started_at"] = timezone.now() - timedelta(hours=2)
            elif kwargs.get("started_at") == "queued":
                kwargs["started_at"] = timezone.now() - timedelta(minutes=45)
            if kwargs.get("completed_at") == "now":
                kwargs["completed_at"] = timezone.now()
            row = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, **kwargs)
            if stale_created_at:
                # created_at uses auto_now_add so it has to be moved after create.
                ExperimentMetricsRecalculation.objects.filter(id=row.id).update(
                    created_at=timezone.now() - timedelta(hours=2)
                )

        with patch(f"{_DISPATCH_MODULE}._describe_recalculation_workflow", new=_describe(_workflow_running())):
            active = get_active_recalculation(exp)
        latest = get_latest_recalculation(exp)
        assert (active.id if active else None) == (row.id if row and expect_active else None)
        assert (latest.id if latest else None) == (row.id if row and expect_latest else None)

    def test_get_recalculation_by_id_returns_row(self):
        exp = self._launched_experiment()
        row = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="in_progress")
        result = get_recalculation_by_id(exp, str(row.id))
        assert result is not None
        assert result.id == row.id

    def test_get_recalculation_by_id_none_for_unknown_id(self):
        exp = self._launched_experiment()
        # Valid UUID format but no such row exists.
        assert get_recalculation_by_id(exp, "00000000-0000-0000-0000-000000000001") is None

    def test_get_recalculation_by_id_none_for_other_experiment(self):
        # ID belongs to a different experiment in the same team — must NOT cross experiments.
        exp = self._launched_experiment(flag_key="by-id-mine")
        other = self._launched_experiment(flag_key="by-id-other")
        row = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=other, status="completed")
        assert get_recalculation_by_id(exp, str(row.id)) is None

    def test_get_run_results_scopes_by_recalc_fingerprint(self):
        exp = self._launched_experiment()
        recalc = ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            metric_uuids=["m1"],
            status="completed",
            query_to=timezone.now(),
        )
        # Narrow nullable fields populated above. _launched_experiment always sets metrics + start_date,
        # and we just set query_to on the recalc above.
        assert exp.metrics and exp.start_date is not None
        assert recalc.query_to is not None
        recalc_fp = _recalc_fingerprint(_calculation_key(exp, "m1"))

        # The row from THIS run (recalc-fingerprinted) — must be returned.
        ExperimentMetricResult.objects.create(
            experiment=exp,
            metric_uuid="m1",
            fingerprint=recalc_fp,
            query_from=exp.start_date,
            query_to=recalc.query_to,
            status="completed",
            result={"ok": True},
        )
        # A stale row from another run / different fingerprint — must NOT be returned.
        ExperimentMetricResult.objects.create(
            experiment=exp,
            metric_uuid="m1",
            fingerprint="some-other-fingerprint",
            query_from=exp.start_date,
            query_to=datetime(2026, 4, 1, tzinfo=UTC),
            status="completed",
            result={"stale": True},
        )

        results = get_run_results(recalc)
        assert len(results) == 1
        assert results[0]["metric_uuid"] == "m1"
        assert results[0]["status"] == "completed"
        assert results[0]["result"] == {"ok": True}
        assert results[0]["error_message"] is None

    def test_changing_excluded_variants_invalidates_run_results(self):
        exp = self._launched_experiment(flag_key="reuse-excluded")
        assert exp.start_date is not None  # _launched_experiment always sets it; narrow for the create below
        query_to = datetime(2026, 1, 10, tzinfo=UTC)
        recalc_fp = _recalc_fingerprint(_calculation_key(exp, "m1"))
        ExperimentMetricResult.objects.create(
            experiment=exp,
            metric_uuid="m1",
            fingerprint=recalc_fp,
            query_from=exp.start_date,
            query_to=query_to,
            status=ExperimentMetricResult.Status.COMPLETED,
            result={"some": "result"},
        )
        recalc = ExperimentMetricsRecalculation.objects.create(
            team=self.team, experiment=exp, metric_uuids=["m1"], query_to=query_to
        )
        assert [r["metric_uuid"] for r in get_run_results(recalc)] == ["m1"]

        # Excluding a variant alters what the metric computes, so the cached row must stop matching.
        exp.excluded_variants = ["test"]
        exp.save(update_fields=["excluded_variants"])
        recalc.refresh_from_db()
        assert get_run_results(recalc) == []

    def test_get_run_results_strips_step_sessions(self):
        # step_sessions carries per-step person IDs, session IDs, and event UUIDs. It powers the frontend's
        # "view sessions per step" affordance off a separate per-metric query, so it does not belong in the
        # recalc results payload. Mirrors the same stripping the timeseries-results path applies.
        exp = self._launched_experiment()
        recalc = ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            metric_uuids=["m1"],
            status="completed",
            query_to=timezone.now(),
        )
        assert exp.metrics and exp.start_date is not None
        assert recalc.query_to is not None
        recalc_fp = _recalc_fingerprint(_calculation_key(exp, "m1"))
        ExperimentMetricResult.objects.create(
            experiment=exp,
            metric_uuid="m1",
            fingerprint=recalc_fp,
            query_from=exp.start_date,
            query_to=recalc.query_to,
            status="completed",
            result={
                "step_sessions": [["top-level-leak"]],
                "baseline": {
                    "step_sessions": [["baseline-leak"]],
                    "count": 42,
                },
                "variant_results": [
                    {
                        "key": "test",
                        "step_sessions": [["variant-leak"]],
                        "count": 7,
                    },
                ],
            },
        )

        results = get_run_results(recalc)

        assert len(results) == 1
        result = results[0]["result"]
        assert "step_sessions" not in result
        assert "step_sessions" not in result["baseline"]
        assert result["baseline"]["count"] == 42
        assert "step_sessions" not in result["variant_results"][0]
        assert result["variant_results"][0]["count"] == 7
        assert result["variant_results"][0]["key"] == "test"

    def test_get_run_results_returns_empty_when_no_rows_yet(self):
        exp = self._launched_experiment()
        recalc = ExperimentMetricsRecalculation.objects.create(
            team=self.team, experiment=exp, metric_uuids=["m1"], status="in_progress"
        )
        assert get_run_results(recalc) == []

    def test_get_run_results_returns_empty_when_no_metrics_persisted(self):
        # Discovery hasn't yet persisted metric_uuids onto the job.
        exp = self._launched_experiment()
        recalc = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="pending")
        assert get_run_results(recalc) == []


@pytest.mark.django_db(transaction=True)
@time_machine.travel("2026-09-01T12:00:00Z", tick=False)
class TestTimeseriesColdStartPayload(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch_calculation_key_version(2))

    def _flag(self, key: str) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key=key,
            name=f"Flag for {key}",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

    def _experiment(self, flag_key: str, metric_uuids: list[str]) -> Experiment:
        exp = Experiment.objects.create(
            team=self.team,
            created_by=self.user,
            feature_flag=self._flag(flag_key),
            name="exp",
            start_date=datetime(2026, 1, 1, tzinfo=UTC),
        )
        exp.metrics = [_mean_metric(uuid) for uuid in metric_uuids]
        exp.save()
        return exp

    def _config_fp(self, exp: Experiment, metric_uuid: str) -> str:
        return _calculation_key(exp, metric_uuid)

    def _timeseries_point(
        self,
        exp: Experiment,
        metric_uuid: str,
        query_to: datetime,
        result: dict | None,
        completed_at: datetime | None = None,
    ) -> None:
        assert exp.start_date is not None
        ExperimentMetricResult.objects.create(
            experiment=exp,
            metric_uuid=metric_uuid,
            fingerprint=self._config_fp(exp, metric_uuid),
            query_from=exp.start_date,
            query_to=query_to,
            status="completed" if result is not None else "failed",
            result=result,
            completed_at=completed_at,
        )

    def test_returns_none_when_no_timeseries_data(self):
        exp = self._experiment("ts-none", ["m1"])
        assert build_timeseries_cold_start_payload(exp) is None

    def test_builds_completed_fallback_from_latest_point(self):
        exp = self._experiment("ts-one", ["m1"])
        older = timezone.now() - timedelta(hours=3)
        latest = timezone.now() - timedelta(hours=1)
        self._timeseries_point(exp, "m1", older, {"stale": True})
        self._timeseries_point(exp, "m1", latest, {"ok": True})

        payload = build_timeseries_cold_start_payload(exp)
        assert payload is not None
        assert payload["result_source"] == "timeseries_fallback"
        assert payload["status"] == "completed"
        # query_to and completed_at both pin to the freshest point so the frontend staleness path can fire.
        assert payload["query_to"] == latest
        assert payload["completed_at"] == latest
        assert payload["completed_metrics"] == 1
        results = {r["metric_uuid"]: r for r in payload["results"]}
        assert results["m1"]["status"] == "completed"
        assert results["m1"]["result"] == {"ok": True}

    def test_omits_metrics_without_a_timeseries_point(self):
        exp = self._experiment("ts-partial", ["m1", "m2"])
        self._timeseries_point(exp, "m1", timezone.now() - timedelta(hours=1), {"ok": True})
        # m2 has no point.

        payload = build_timeseries_cold_start_payload(exp)
        assert payload is not None
        assert payload["total_metrics"] == 2
        assert payload["completed_metrics"] == 1
        uuids = {r["metric_uuid"] for r in payload["results"]}
        assert uuids == {"m1"}

    @parameterized.expand(
        [
            ("fresh_point", timedelta(hours=23), None, True),
            ("stale_point", timedelta(hours=25), None, False),
            # The backfill writes end-of-day points, so today's point can sit in the future.
            ("future_point", timedelta(hours=-10), None, False),
            # An ended experiment's point that reaches the end date is its final result, however old.
            ("ended_with_a_point_at_the_end_date", timedelta(days=3), timedelta(days=3), True),
            # A point before the end date misses the final hours, so a cold run must compute them.
            ("ended_with_a_stale_point_before_the_end_date", timedelta(days=4), timedelta(days=3), False),
            # A backfill stamps the end of the day it ran on, so its data stops at completed_at, before the end date.
            (
                "ended_with_a_backfill_point_computed_before_the_end_date",
                timedelta(days=3) - timedelta(hours=6),
                timedelta(days=3),
                False,
                timedelta(days=3) + timedelta(hours=8),
            ),
        ]
    )
    def test_only_points_inside_the_max_age_feed_the_fallback(
        self,
        _name: str,
        age: timedelta,
        ended_ago: timedelta | None,
        included: bool,
        completed_ago: timedelta | None = None,
    ) -> None:
        exp = self._experiment(f"ts-age-{_name}", ["m1"])
        if ended_ago is not None:
            exp.end_date = timezone.now() - ended_ago
            exp.save()
        completed_at = timezone.now() - completed_ago if completed_ago is not None else None
        self._timeseries_point(exp, "m1", timezone.now() - age, {"ok": True}, completed_at=completed_at)

        payload = build_timeseries_cold_start_payload(exp)
        assert (payload is not None) == included

    @parameterized.expand(
        [
            # An exclusion changes both keys, so neither the current nor the version 1 key finds the point.
            ("excluded_variants", {"excluded_variants": ["test"]}),
            # The version 1 key ignores the credible interval, but the point carries the current key of the old
            # settings, so the version 1 fallback does not find it either.
            ("credible_interval", {"stats_config": {"bayesian": {"ci_level": 0.9}}}),
        ]
    )
    def test_a_settings_edit_after_the_point_yields_no_point(self, _name: str, changes: dict) -> None:
        exp = self._experiment(f"ts-drift-{_name}", ["m1"])
        self._timeseries_point(exp, "m1", timezone.now() - timedelta(hours=1), {"ok": True})
        Experiment.objects.filter(pk=exp.pk).update(**changes)
        assert build_timeseries_cold_start_payload(Experiment.objects.get(pk=exp.pk)) is None


@pytest.mark.django_db(transaction=True)
class TestLiveQueryProgress(BaseTest):
    def _recalc(self, status: str) -> ExperimentMetricsRecalculation:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key=f"live-{status}", name="live")
        exp = Experiment.objects.create(team=self.team, created_by=self.user, feature_flag=flag, name="live")
        return ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status=status)

    @parameterized.expand([("pending",), ("completed",), ("failed",)])
    def test_returns_none_without_querying_clickhouse_when_not_in_progress(self, status: str):
        recalc = self._recalc(status)
        with team_scope(self.team.id, canonical=True):
            with patch("products.experiments.backend.recalculation.query_progress.sync_execute") as mock_execute:
                assert get_live_query_progress(recalc) is None
        mock_execute.assert_not_called()

    def test_returns_none_without_querying_clickhouse_when_team_context_mismatches(self):
        # system.processes is cluster-global; the team boundary is the query_id prefix. The team-context guard
        # is the fail-closed backstop against a caller passing a row from a different team than the request scope.
        recalc = self._recalc("in_progress")
        with team_scope(self.team.id + 1, canonical=True):
            with patch("products.experiments.backend.recalculation.query_progress.sync_execute") as mock_execute:
                assert get_live_query_progress(recalc) is None
        mock_execute.assert_not_called()

    def test_maps_system_processes_aggregate_for_in_progress_run(self):
        recalc = self._recalc("in_progress")
        with team_scope(self.team.id, canonical=True):
            with patch(
                "products.experiments.backend.recalculation.query_progress.sync_execute",
                return_value=[(1_284_512, 9_800_000)],
            ):
                progress = get_live_query_progress(recalc)
        assert progress == {
            "rows_read": 1_284_512,
            "estimated_rows_total": 9_800_000,
        }

    def test_maps_all_zero_row_to_zeros_while_in_progress(self):
        # system.processes returns one all-zero row in the ~5s gaps between per-metric queries. That's a real,
        # non-terminal state: return zeros (not None) so the poll can tell "in-flight, idle" from "run finished".
        recalc = self._recalc("in_progress")
        with team_scope(self.team.id, canonical=True):
            with patch(
                "products.experiments.backend.recalculation.query_progress.sync_execute",
                return_value=[(0, 0)],
            ):
                progress = get_live_query_progress(recalc)
        assert progress == {
            "rows_read": 0,
            "estimated_rows_total": 0,
        }

    def test_returns_none_when_clickhouse_read_raises(self):
        # The live read is best-effort on the poll's hot path: a ClickHouse hiccup must degrade to None, never
        # bubble up and 500 the recalculation-detail endpoint (which also carries status + derived counters).
        recalc = self._recalc("in_progress")
        with team_scope(self.team.id, canonical=True):
            with patch(
                "products.experiments.backend.recalculation.query_progress.sync_execute",
                side_effect=Exception("clusterAllReplicas unavailable"),
            ):
                assert get_live_query_progress(recalc) is None


@pytest.mark.django_db(transaction=True)
class TestLiveQueryProgressFinishedQueries(BaseTest, ClickhouseTestMixin):
    def test_counts_rows_from_queries_finished_during_the_run(self):
        # The per-metric queries usually outlive no single 2s poll: a query that finishes between polls must
        # still be visible via system.query_log, otherwise the run's progress reads zero for its whole life.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="live-ql", name="live-ql")
        exp = Experiment.objects.create(team=self.team, created_by=self.user, feature_flag=flag, name="live-ql")
        recalc = ExperimentMetricsRecalculation.objects.create(
            team=self.team, experiment=exp, status="in_progress", started_at=timezone.now()
        )

        with tags_context(
            team_id=self.team.id,
            client_query_id=f"experiment_metric_recalc_{recalc.id}_metric-1_attempt01",
            product=Product.EXPERIMENTS,
            feature=Feature.CACHE_WARMUP,
        ):
            sync_execute("SELECT sum(number) FROM numbers(1000)", team_id=self.team.id)
        sync_execute("SYSTEM FLUSH LOGS")

        with team_scope(self.team.id, canonical=True):
            progress = get_live_query_progress(recalc)

        assert progress is not None
        assert progress["rows_read"] == 1000
        assert progress["estimated_rows_total"] == 1000
