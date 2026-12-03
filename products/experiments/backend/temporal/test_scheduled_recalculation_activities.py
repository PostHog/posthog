import asyncio
import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import time_machine
from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import ActivityEnvironment

from posthog.models.instance_setting import get_instance_setting, override_instance_config
from posthog.models.scoping import team_scope

from products.experiments.backend.models.experiment import (
    Experiment,
    ExperimentMetricsRecalculation,
    ExperimentSavedMetric,
    ExperimentToSavedMetric,
)
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig
from products.experiments.backend.recalculation.kill_switch import RECALCULATION_ENABLED_SETTING
from products.experiments.backend.temporal.models import (
    ScheduledRecalculationRunInputs,
    ScheduledRecalculationStartResult,
)
from products.experiments.backend.temporal.recalculation.dispatch import metrics_recalculation_workflow_id
from products.experiments.backend.temporal.scheduled_recalculation_activities import (
    SKIPPED_EVENT,
    _ActiveRun,
    _check_experiment_exposures_sync,
    _discover_scheduled_recalculation_candidates_sync,
    _own_run_sync,
    _start_scheduled_recalculation_sync,
    run_scheduled_recalculation,
)
from products.experiments.backend.temporal.scheduled_recalculation_logic import (
    SKIP_ACTIVE_RUN,
    SKIP_DISPATCH_UNCERTAIN,
    SKIP_EXPOSURE_BACKOFF,
    SKIP_EXPOSURE_QUERY_FAILED,
    SKIP_INSUFFICIENT_EXPOSURES,
    SKIP_NO_METRICS,
    SKIP_RECALCULATION_PAUSED,
    SKIP_RECENT_RUN,
    SKIP_START_FAILED,
    SKIP_START_WINDOW_ELAPSED,
    SKIP_ZERO_ROLLOUT,
    ScheduledRecalculationDiscovery,
)
from products.experiments.backend.test.utils import pause_team_recalculations
from products.feature_flags.backend.models.feature_flag import FeatureFlag

MODULE = "products.experiments.backend.temporal.scheduled_recalculation_activities"
DISPATCH = "products.experiments.backend.recalculation.admission.start_metrics_recalculation_workflow"

# Unwrap the database_sync_to_async_pool decorator so the bodies run synchronously in the test
# transaction, matching recalculation/test_helpers.py.
_check_exposures_raw = _check_experiment_exposures_sync.func  # type: ignore[attr-defined]
_start_recalculation_raw = _start_scheduled_recalculation_sync.func  # type: ignore[attr-defined]
_discover_raw = _discover_scheduled_recalculation_candidates_sync.func  # type: ignore[attr-defined]
_own_run_raw = _own_run_sync.func  # type: ignore[attr-defined]


def _check_exposures(experiment_id: int, hour: int) -> bool:
    # close_old_connections() would drop the connection this test's transaction runs on.
    with patch(f"{MODULE}.close_old_connections"):
        return _check_exposures_raw(experiment_id, hour)


def _start_recalculation(
    experiment_id: int, hour: int, start_before: datetime | None = None
) -> ScheduledRecalculationStartResult:
    with patch(f"{MODULE}.close_old_connections"):
        return _start_recalculation_raw(experiment_id, hour, start_before)


def _discover() -> ScheduledRecalculationDiscovery:
    with (
        patch(f"{MODULE}.close_old_connections"),
        patch(
            "products.experiments.backend.temporal.scheduled_recalculation_logic.feature_enabled_or_false",
            return_value=True,
        ),
    ):
        return _discover_raw()


def _metric() -> dict:
    return {"kind": "ExperimentMetric", "metric_type": "mean", "uuid": str(uuid4())}


@time_machine.travel("2026-09-15T12:00:00Z", tick=False)
class TestScheduledRecalculationActivities(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        # Discovery selects the teams configured for the current hour, and the class clock is at 12:00.
        TeamExperimentsConfig.objects.update_or_create(
            team=self.team, defaults={"experiment_recalculation_times": ["12:00:00"]}
        )
        self.experiment = self._experiment()

    def _experiment(self, **overrides: object) -> Experiment:
        flag = FeatureFlag.objects.create(
            team=self.team,
            key=f"flag-{uuid4()}",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        defaults: dict = {
            "team": self.team,
            "name": "exp",
            "feature_flag": flag,
            "created_by": self.user,
            "start_date": timezone.now() - timedelta(days=2),
            "metrics": [_metric()],
        }
        return Experiment.objects.create(**{**defaults, **overrides})

    def _add_run(self, experiment: Experiment, **fields: object) -> None:
        with team_scope(self.team.id, canonical=True):
            ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=experiment, **fields)

    def _zero_rollout(self) -> Experiment:
        experiment = self._experiment()
        experiment.feature_flag.filters = {"groups": [{"properties": [], "rollout_percentage": 0}]}
        experiment.feature_flag.save()
        return experiment

    def _active_run(self) -> Experiment:
        experiment = self._experiment()
        self._add_run(experiment, status=ExperimentMetricsRecalculation.Status.IN_PROGRESS, started_at=timezone.now())
        return experiment

    def _recent_run(self) -> Experiment:
        experiment = self._experiment()
        saved = ExperimentSavedMetric.objects.create(team=self.team, name="saved", query=_metric())
        ExperimentToSavedMetric.objects.create(experiment=experiment, saved_metric=saved)
        self._add_run(
            experiment,
            status=ExperimentMetricsRecalculation.Status.COMPLETED,
            completed_at=timezone.now() - timedelta(minutes=5),
        )
        return experiment

    @parameterized.expand(
        [
            ("zero_rollout", lambda test: test._zero_rollout(), SKIP_ZERO_ROLLOUT),
            ("no_metrics", lambda test: test._experiment(metrics=[]), SKIP_NO_METRICS),
            ("active_run", lambda test: test._active_run(), SKIP_ACTIVE_RUN),
            ("recent_run", lambda test: test._recent_run(), SKIP_RECENT_RUN),
        ]
    )
    def test_discovery_sends_a_skipped_event_instead_of_returning_the_experiment(
        self, _name: str, arrange: Callable[["TestScheduledRecalculationActivities"], Experiment], reason: str
    ):
        skipped = arrange(self)
        with patch(f"{MODULE}.posthoganalytics.capture") as capture:
            discovery = _discover()
        assert [c.experiment_id for c in discovery.candidates] == [self.experiment.id]
        capture.assert_called_once()
        assert capture.call_args.kwargs["event"] == SKIPPED_EVENT
        assert capture.call_args.kwargs["properties"]["$update_person_last_seen_at"] is False
        assert capture.call_args.kwargs["properties"]["experiment_id"] == skipped.id
        assert capture.call_args.kwargs["properties"]["reason"] == reason
        assert capture.call_args.kwargs["properties"]["hour"] == 12

    @parameterized.expand(
        [
            ("discovery", lambda test: dataclasses.astuple(_discover()), (12, [])),
            ("exposure_check", lambda test: _check_exposures(test.experiment.id, 12), False),
            ("start", lambda test: _start_recalculation(test.experiment.id, 12).skip_reason, SKIP_RECALCULATION_PAUSED),
        ]
    )
    def test_activity_reads_only_the_setting_while_recalculation_is_paused(
        self, _name: str, run: Callable[["TestScheduledRecalculationActivities"], object], expected: object
    ):
        with (
            override_instance_config(RECALCULATION_ENABLED_SETTING, False),
            patch(f"{MODULE}.count_total_exposures", return_value=120),
            patch(DISPATCH),
            CaptureQueriesContext(connection) as queries,
        ):
            get_instance_setting.cache_clear()  # type: ignore[attr-defined]
            assert run(self) == expected
        assert [q["sql"] for q in queries.captured_queries if "posthog_instancesetting" not in q["sql"]] == []

    @parameterized.expand(
        [
            ("discovery", lambda test: dataclasses.astuple(_discover()), (12, [])),
            ("exposure_check", lambda test: _check_exposures(test.experiment.id, 12), False),
            ("start", lambda test: _start_recalculation(test.experiment.id, 12).skip_reason, SKIP_RECALCULATION_PAUSED),
        ]
    )
    def test_activity_skips_a_team_whose_recalculations_are_paused(
        self, _name: str, run: Callable[["TestScheduledRecalculationActivities"], object], expected: object
    ):
        with (
            pause_team_recalculations(self.team.id),
            patch(f"{MODULE}.count_total_exposures", return_value=120) as exposure_query,
            patch(DISPATCH) as dispatch,
        ):
            assert run(self) == expected
        assert not exposure_query.called
        assert not dispatch.called
        with team_scope(self.team.id, canonical=True):
            assert not ExperimentMetricsRecalculation.objects.filter(experiment=self.experiment).exists()

    def test_discovery_query_count_does_not_grow_with_skips(self):
        # Covers the skipped events too: each one reads the team, organization and creator.
        def discovery_queries() -> int:
            # Without this, only the first discovery reads the kill switch setting, and the counts differ by one.
            get_instance_setting.cache_clear()  # type: ignore[attr-defined]
            with patch(f"{MODULE}.posthoganalytics.capture"), CaptureQueriesContext(connection) as queries:
                _discover()
            return len(queries.captured_queries)

        self._recent_run()
        baseline = discovery_queries()
        for _ in range(5):
            self._recent_run()
            self._zero_rollout()
        assert discovery_queries() == baseline

    def test_exposure_gate_passes_above_threshold(self):
        with patch(f"{MODULE}.count_total_exposures", return_value=120):
            assert _check_exposures(self.experiment.id, 2) is True

    def test_exposure_gate_fails_below_threshold(self):
        with patch(f"{MODULE}.count_total_exposures", return_value=12), patch(f"{MODULE}.capture_skip") as capture:
            assert _check_exposures(self.experiment.id, 2) is False
        assert capture.call_args.kwargs["reason"] == SKIP_INSUFFICIENT_EXPOSURES

    def test_exposure_query_failure_skips(self):
        with (
            patch(f"{MODULE}.count_total_exposures", side_effect=RuntimeError("clickhouse is sad")),
            patch(f"{MODULE}.capture_skip") as capture,
        ):
            assert _check_exposures(self.experiment.id, 2) is False
        assert capture.call_args.kwargs["reason"] == SKIP_EXPOSURE_QUERY_FAILED

    @parameterized.expand(
        [
            ("three_insufficient", [0, 12, 49], 3),
            ("two_insufficient", [0, 0], None),
            ("reset_at_threshold", [0, 0, 50, 0], None),
            ("failed_query_keeps_the_count", [0, 0, RuntimeError("clickhouse is sad"), 0], 3),
            ("failed_query_adds_nothing", [0, 0, RuntimeError("clickhouse is sad")], None),
        ]
    )
    def test_consecutive_insufficient_checks_back_off_the_experiment(
        self, _name: str, outcomes: list[int | Exception], backed_off_count: int | None
    ):
        for outcome in outcomes:
            with (
                patch(f"{MODULE}.count_total_exposures", side_effect=[outcome]),
                patch(f"{MODULE}.posthoganalytics.capture"),
            ):
                _check_exposures(self.experiment.id, 12)
        with patch(f"{MODULE}.posthoganalytics.capture") as capture:
            discovery = _discover()
        if backed_off_count is None:
            assert [c.experiment_id for c in discovery.candidates] == [self.experiment.id]
            capture.assert_not_called()
            return
        assert discovery.candidates == []
        properties = capture.call_args.kwargs["properties"]
        assert capture.call_args.kwargs["event"] == SKIPPED_EVENT
        assert properties["reason"] == SKIP_EXPOSURE_BACKOFF
        assert properties["consecutive_insufficient_checks"] == backed_off_count
        assert properties["days_since_last_check"] == 0

    @parameterized.expand([("enough", 120, True), ("insufficient", 12, False)])
    def test_exposure_gate_ignores_a_redis_failure(self, _name: str, total: int, expected: bool):
        with (
            patch(f"{MODULE}.count_total_exposures", return_value=total),
            patch(f"{MODULE}.capture_skip"),
            patch(
                "products.experiments.backend.temporal.scheduled_recalculation_logic.get_client",
                side_effect=ConnectionError("redis down"),
            ),
        ):
            assert _check_exposures(self.experiment.id, 12) is expected

    @parameterized.expand([("legacy", False), ("within_deadline", True)])
    def test_start_creates_a_row_and_dispatches_the_workflow(self, _name: str, with_deadline: bool):
        with patch(DISPATCH) as dispatch:
            result = _start_recalculation(
                self.experiment.id, 2, timezone.now() + timedelta(minutes=1) if with_deadline else None
            )
        assert result.started is True
        assert result.recalculation_id is not None
        with team_scope(self.team.id, canonical=True):
            recalc = ExperimentMetricsRecalculation.objects.get(id=result.recalculation_id)
        assert recalc.trigger == ExperimentMetricsRecalculation.Trigger.SCHEDULED
        assert recalc.created_by is None
        dispatch.assert_called_once_with(
            result.recalculation_id,
            team_id=self.team.id,
            organization_id=str(self.team.organization_id),
        )

    def test_own_run_is_the_latest_scheduled_run_since_the_first_attempt_finished_runs_included(self):
        since = timezone.now()
        runs = {}
        for name, trigger, created_at in [
            ("earlier_scheduled", ExperimentMetricsRecalculation.Trigger.SCHEDULED, since - timedelta(hours=1)),
            ("own_finished", ExperimentMetricsRecalculation.Trigger.SCHEDULED, since + timedelta(minutes=1)),
            ("later_manual", ExperimentMetricsRecalculation.Trigger.MANUAL, since + timedelta(minutes=2)),
        ]:
            with team_scope(self.team.id, canonical=True):
                run = ExperimentMetricsRecalculation.objects.create(
                    team=self.team,
                    experiment=self.experiment,
                    trigger=trigger,
                    status=ExperimentMetricsRecalculation.Status.COMPLETED,
                )
                ExperimentMetricsRecalculation.objects.filter(id=run.id).update(created_at=created_at)
            runs[name] = str(run.id)
        with patch(f"{MODULE}.close_old_connections"):
            assert _own_run_raw(self.experiment.id, since) == runs["own_finished"]

    def test_start_skips_when_a_run_is_active(self):
        with team_scope(self.team.id, canonical=True):
            ExperimentMetricsRecalculation.objects.create(
                team=self.team,
                experiment=self.experiment,
                status=ExperimentMetricsRecalculation.Status.IN_PROGRESS,
                started_at=timezone.now(),
            )
        with patch(DISPATCH) as dispatch:
            result = _start_recalculation(self.experiment.id, 2)
        assert result.started is False
        assert result.skip_reason == SKIP_ACTIVE_RUN
        dispatch.assert_not_called()

    def test_start_skips_a_run_that_the_pre_check_missed(self):
        with team_scope(self.team.id, canonical=True):
            ExperimentMetricsRecalculation.objects.create(
                team=self.team,
                experiment=self.experiment,
                status=ExperimentMetricsRecalculation.Status.IN_PROGRESS,
                started_at=timezone.now(),
            )
        with (
            patch(f"{MODULE}.recent_recalculation_skip", return_value=None),
            patch(DISPATCH) as dispatch,
        ):
            result = _start_recalculation(self.experiment.id, 2)
        assert result.started is False
        assert result.skip_reason == SKIP_ACTIVE_RUN
        dispatch.assert_not_called()

    def test_start_reports_not_started_when_dispatch_fails(self):
        # The row rollback belongs to start_metrics_recalculation_workflow. What this activity owes
        # is an honest result: no started event for a workflow that never started.
        with (
            patch(DISPATCH, side_effect=RuntimeError("temporal down")),
            patch(f"{MODULE}.capture_started") as started_event,
        ):
            result = _start_recalculation(self.experiment.id, 2)
        assert result.started is False
        assert result.skip_reason == SKIP_DISPATCH_UNCERTAIN
        assert result.recalculation_id is not None
        started_event.assert_not_called()

    def test_deleted_experiment_is_skipped_not_raised(self):
        missing_id = self.experiment.id + 10_000
        assert _check_exposures(missing_id, 2) is False
        result = _start_recalculation(missing_id, 2)
        assert result.started is False

    def test_start_skips_an_experiment_stopped_since_discovery(self):
        # Discovery runs before the exposure query, so the experiment can stop in between.
        self.experiment.end_date = timezone.now()
        self.experiment.save()
        with patch(DISPATCH) as dispatch:
            result = _start_recalculation(self.experiment.id, 2)
        assert result.started is False
        dispatch.assert_not_called()


@pytest.mark.parametrize("seconds_late", [0, 60])
def test_start_picked_up_after_deadline_does_not_create_a_run(seconds_late):
    deadline = datetime(2026, 10, 19, 6, 50, tzinfo=UTC)
    with (
        time_machine.travel(deadline + timedelta(seconds=seconds_late), tick=False),
        patch(f"{MODULE}.close_old_connections"),
        patch(DISPATCH) as dispatch,
    ):
        result = _start_recalculation_raw(1, 2, deadline)
    assert result.started is False
    assert result.skip_reason == SKIP_START_WINDOW_ELAPSED
    dispatch.assert_not_called()


class _FakeTemporal:
    """Temporal client stand-in: each result() call on any handle takes the next scripted outcome."""

    def __init__(self, outcomes: list[str]) -> None:
        self.outcomes = outcomes
        self.polled: list[str] = []

    def get_workflow_handle(self, workflow_id: str) -> "_FakeHandle":
        return _FakeHandle(self, workflow_id)


class _FakeHandle:
    def __init__(self, temporal: _FakeTemporal, workflow_id: str) -> None:
        self.temporal = temporal
        self.workflow_id = workflow_id

    async def result(self) -> None:
        self.temporal.polled.append(self.workflow_id)
        outcome = self.temporal.outcomes.pop(0)
        if outcome == "not_found":
            raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")
        if outcome == "unavailable":
            raise RPCError("temporal unavailable", RPCStatusCode.UNAVAILABLE, b"")
        if outcome == "running":
            await asyncio.Event().wait()


def _workflow(recalculation_id: str) -> str:
    return metrics_recalculation_workflow_id(recalculation_id)


_FIRST_SCHEDULED_AT = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)
_ATTEMPT_SCHEDULED_AT = datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
_IN_BUDGET = timedelta(minutes=30)

_STARTED = ScheduledRecalculationStartResult(experiment_id=1, started=True, recalculation_id="started-run")
_DISPATCH_UNCERTAIN = ScheduledRecalculationStartResult(
    experiment_id=1, started=False, recalculation_id="started-run", skip_reason=SKIP_DISPATCH_UNCERTAIN
)
_START_FAILED = ScheduledRecalculationStartResult(experiment_id=1, started=False, skip_reason=SKIP_START_FAILED)


def _active(recalculation_id: str, trigger: str = "scheduled", created_before_attempt: bool = True) -> _ActiveRun:
    offset = timedelta(minutes=-5) if created_before_attempt else timedelta(seconds=5)
    return _ActiveRun(recalculation_id=recalculation_id, trigger=trigger, created_at=_ATTEMPT_SCHEDULED_AT + offset)


def _waited_on(recalculation_id: str) -> ScheduledRecalculationStartResult:
    return ScheduledRecalculationStartResult(
        experiment_id=1, started=False, recalculation_id=recalculation_id, skip_reason=SKIP_ACTIVE_RUN
    )


@pytest.mark.parametrize(
    "attempt, active_runs, own_run, start_result, outcomes, wait_budget, expected, polled, failed_orphans",
    [
        pytest.param(
            1, [], None, _STARTED, ["closed"], _IN_BUDGET, _STARTED, ["started-run"], [], id="started_then_closed"
        ),
        pytest.param(
            1,
            [],
            None,
            _DISPATCH_UNCERTAIN,
            ["closed"],
            _IN_BUDGET,
            _DISPATCH_UNCERTAIN,
            ["started-run"],
            [],
            id="dispatch_uncertain_run_started_then_closed",
        ),
        pytest.param(
            1,
            [],
            None,
            _DISPATCH_UNCERTAIN,
            ["not_found"],
            _IN_BUDGET,
            ApplicationError,
            ["started-run"],
            [],
            id="dispatch_uncertain_never_started_retries",
        ),
        pytest.param(1, [], None, _START_FAILED, [], _IN_BUDGET, ApplicationError, [], [], id="start_failed_retries"),
        pytest.param(
            2,
            [_active("active-run")],
            None,
            None,
            ["closed"],
            _IN_BUDGET,
            _waited_on("active-run"),
            ["active-run"],
            [],
            id="retry_waits_on_the_active_run",
        ),
        pytest.param(
            2,
            [None],
            None,
            _STARTED,
            ["closed"],
            _IN_BUDGET,
            _STARTED,
            ["started-run"],
            [],
            id="retry_without_a_run_starts_one",
        ),
        pytest.param(
            1,
            [],
            None,
            _STARTED,
            ["unavailable", "unavailable", "closed"],
            _IN_BUDGET,
            _STARTED,
            ["started-run"] * 3,
            [],
            id="transient_error_keeps_waiting_until_closed",
        ),
        pytest.param(
            2,
            [_active("orphan-run")],
            None,
            _STARTED,
            ["not_found", "closed"],
            _IN_BUDGET,
            _STARTED,
            ["orphan-run", "started-run"],
            ["orphan-run"],
            id="orphan_scheduled_row_failed_then_started",
        ),
        pytest.param(
            2,
            [_active("manual-run", trigger="manual")],
            None,
            None,
            ["not_found"],
            _IN_BUDGET,
            _waited_on("manual-run"),
            ["manual-run"],
            [],
            id="manual_row_never_started_is_not_failed",
        ),
        pytest.param(
            2,
            [_active("fresh-run", created_before_attempt=False)],
            None,
            None,
            ["not_found"],
            _IN_BUDGET,
            _waited_on("fresh-run"),
            ["fresh-run"],
            [],
            id="row_created_during_this_attempt_is_not_failed",
        ),
        pytest.param(
            1,
            [_active("started-run"), _active("started-run"), None],
            None,
            _STARTED,
            ["running", "running", "running"],
            timedelta(0),
            _STARTED,
            ["started-run"] * 3,
            [],
            id="run_still_active_past_the_budget_keeps_waiting",
        ),
        pytest.param(
            2,
            [None],
            "own-run",
            None,
            ["closed"],
            _IN_BUDGET,
            _waited_on("own-run"),
            ["own-run"],
            [],
            id="retry_after_own_run_finished_starts_nothing",
        ),
        pytest.param(
            2,
            [None],
            "rolled-back-run",
            _STARTED,
            ["not_found", "closed"],
            _IN_BUDGET,
            _STARTED,
            ["rolled-back-run", "started-run"],
            [],
            id="retry_after_own_run_never_started_starts_one",
        ),
    ],
)
async def test_run_scheduled_recalculation_holds_the_slot_until_the_run_closes(
    attempt: int,
    active_runs: list[_ActiveRun | None],
    own_run: str | None,
    start_result: ScheduledRecalculationStartResult | None,
    outcomes: list[str],
    wait_budget: timedelta,
    expected: ScheduledRecalculationStartResult | type[Exception],
    polled: list[str],
    failed_orphans: list[str],
) -> None:
    temporal = _FakeTemporal(outcomes)
    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info,
        attempt=attempt,
        scheduled_time=_FIRST_SCHEDULED_AT,
        current_attempt_scheduled_time=_ATTEMPT_SCHEDULED_AT,
    )
    own_run_lookup = AsyncMock(return_value=own_run)
    start = AsyncMock(return_value=start_result)
    fail_orphan = AsyncMock()
    with (
        patch(f"{MODULE}.async_connect", AsyncMock(return_value=temporal)),
        patch(f"{MODULE}._active_run_sync", AsyncMock(side_effect=active_runs)),
        patch(f"{MODULE}._own_run_sync", own_run_lookup),
        patch(f"{MODULE}._start_scheduled_recalculation_sync", start),
        patch(f"{MODULE}._fail_never_dispatched_run_sync", fail_orphan),
        patch(f"{MODULE}.RUN_WAIT_BUDGET", wait_budget),
        patch(f"{MODULE}.RUN_POLL_INTERVAL", timedelta(milliseconds=50)),
        patch(f"{MODULE}.RUN_OBSERVE_BACKOFF", timedelta(0)),
    ):
        run = env.run(run_scheduled_recalculation, ScheduledRecalculationRunInputs(experiment_id=1, hour=12))
        if isinstance(expected, ScheduledRecalculationStartResult):
            assert await asyncio.wait_for(run, timeout=5) == expected
        else:
            with pytest.raises(expected):
                await asyncio.wait_for(run, timeout=5)

    assert temporal.polled == [_workflow(recalculation_id) for recalculation_id in polled]
    assert temporal.outcomes == []
    if start_result is None:
        start.assert_not_awaited()
    else:
        start.assert_awaited_once_with(1, 12)
    assert [call.args[0] for call in fail_orphan.await_args_list] == failed_orphans
    assert all(call.args == (1, _FIRST_SCHEDULED_AT) for call in own_run_lookup.await_args_list)
