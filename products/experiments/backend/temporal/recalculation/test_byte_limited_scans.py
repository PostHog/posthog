"""Tests for the calculation of one metric after its direct scan reached the ClickHouse byte limit."""

from datetime import datetime, timedelta
from typing import NoReturn
from uuid import uuid4

import pytest
import time_machine
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from clickhouse_driver.errors import ServerException
from parameterized import param, parameterized
from temporalio.exceptions import ApplicationError

from posthog.schema import HogQLQueryResponse, PrecomputationMode

from posthog.errors import wrap_clickhouse_query_error

from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import LazyComputationResult
from products.experiments.backend.facade.enums import ExposuresPath
from products.experiments.backend.hogql_queries.experiment_query_runner import ExperimentQueryRunner
from products.experiments.backend.metric_calculation.byte_limited_scans import BYTE_LIMITED_SCAN_MAX_AGE
from products.experiments.backend.models.experiment import Experiment, ExperimentMetricsRecalculation

from . import test_helpers

_RUNNER_MODULE = "products.experiments.backend.hogql_queries.experiment_query_runner"

_MEMO_MODULE = "products.experiments.backend.metric_calculation.byte_limited_scans"

_PRECOMPUTED = LazyComputationResult(ready=True, job_ids=[uuid4()])

_LOWERED_BYTE_LIMIT = {"max_bytes_to_read": 1_000_000_000_000}


def _read_byte_limit() -> Exception:
    return wrap_clickhouse_query_error(
        ServerException(
            "Limit for (uncompressed) bytes to read exceeded, max bytes: 1.00 TiB, current bytes: 1.02 TiB", code=307
        )
    )


def _cuped_stats_config(lookback_days: int) -> dict:
    return {"cuped": {"enabled": True, "lookback_days": lookback_days}}


@pytest.mark.django_db(transaction=True)
class TestByteLimitedScans(test_helpers.CalculationRowsMixin, BaseTest):
    def _byte_limited_experiment(self, flag_key: str) -> Experiment:
        exp = self._experiment(flag_key=flag_key, metrics=[test_helpers._mean_metric("m1")])
        exp.start_date = datetime.fromisoformat(test_helpers._QUERY_TO) - timedelta(days=14)
        exp.save()
        return exp

    def _calculate_run(
        self,
        exp: Experiment,
        *,
        window: datetime,
        trigger: str = ExperimentMetricsRecalculation.Trigger.MANUAL,
        precomputation_mode: PrecomputationMode | None = None,
    ) -> ExperimentMetricsRecalculation:
        run = self._recalc(exp, metric_uuids=["m1"], query_to=window, trigger=trigger)
        try:
            test_helpers._calculate(
                exp.id, "m1", str(run.id), window.isoformat(), precomputation_mode=precomputation_mode
            )
        except ApplicationError as error:
            assert error.non_retryable is True
        # The next run of the experiment can start only after this one ends.
        ExperimentMetricsRecalculation.objects.filter(id=run.id).update(
            status=ExperimentMetricsRecalculation.Status.COMPLETED
        )
        run.refresh_from_db()
        return run

    @parameterized.expand(
        [
            param("same_metric_at_a_later_window", scans_again=False),
            param("retry_button", second_trigger=ExperimentMetricsRecalculation.Trigger.MANUAL_RETRY),
            param("changed_metric", second_event="signup"),
            param("expired", elapsed=BYTE_LIMITED_SCAN_MAX_AGE),
            param("earlier_window", window_shift=-timedelta(days=1)),
            param("failure_on_precomputed_data", first_mode=PrecomputationMode.PRECOMPUTED),
            param("kill_switch_ended_while_the_query_ran", kill_switch=(_LOWERED_BYTE_LIMIT, {})),
            param("kill_switch_started_while_the_query_ran", kill_switch=({}, _LOWERED_BYTE_LIMIT)),
            param("shorter_cuped_lookback", stats_configs=(_cuped_stats_config(30), _cuped_stats_config(7))),
        ]
    )
    def test_a_direct_scan_at_the_byte_limit_fails_at_once_on_later_runs(
        self,
        name: str,
        scans_again: bool = True,
        second_trigger: str = ExperimentMetricsRecalculation.Trigger.MANUAL,
        second_event: str = "purchase",
        elapsed: timedelta = BYTE_LIMITED_SCAN_MAX_AGE - timedelta(minutes=1),
        window_shift: timedelta = timedelta(days=1),
        first_mode: PrecomputationMode | None = None,
        kill_switch: tuple[dict[str, int], dict[str, int]] = ({}, {}),
        stats_configs: tuple[dict, dict] = ({}, {}),
    ) -> None:
        exp = self._byte_limited_experiment(f"calc-byte-limited-{name}")
        kill_switch_overrides = MagicMock(return_value=kill_switch[0])

        def read_past_the_byte_limit(*args: object, **kwargs: object) -> NoReturn:
            kill_switch_overrides.return_value = kill_switch[1]
            raise _read_byte_limit()

        direct_scan = self.enterContext(
            patch(f"{_RUNNER_MODULE}.execute_hogql_query", side_effect=read_past_the_byte_limit)
        )
        # Only a run in the PRECOMPUTED mode builds, because precompute is off for the team.
        for build in ("_ensure_exposures_precomputed", "_ensure_metric_events_precomputed"):
            self.enterContext(patch.object(ExperimentQueryRunner, build, return_value=_PRECOMPUTED))
        first_window = datetime.fromisoformat(test_helpers._QUERY_TO)

        exp.stats_config = stats_configs[0]
        exp.save()
        with patch(f"{_MEMO_MODULE}.kill_switch_overrides", kill_switch_overrides):
            first_run = self._calculate_run(exp, window=first_window, precomputation_mode=first_mode)
        exp.metrics = [{**test_helpers._mean_metric("m1"), "source": {"kind": "EventsNode", "event": second_event}}]
        exp.stats_config = stats_configs[1]
        exp.save()
        with time_machine.travel(timezone.now() + elapsed, tick=False):
            second_run = self._calculate_run(exp, window=first_window + window_shift, trigger=second_trigger)

        assert direct_scan.call_count == (2 if scans_again else 1)
        assert {key: second_run.metric_errors["m1"][key] for key in ("error_type", "message", "retriable")} == {
            "error_type": "byte_limit",
            "message": first_run.metric_errors["m1"]["message"],
            "retriable": False,
        }
        assert second_run.metric_errors["m1"]["exposures_path"] == ExposuresPath.DIRECT_SCAN

    def test_a_retry_right_after_a_skipped_scan_scans_and_a_completed_retry_lets_later_runs_scan(self) -> None:
        exp = self._byte_limited_experiment("calc-byte-limited-retry")
        completed_scan = HogQLQueryResponse(
            results=[("control", 100, 50, 60), ("test", 100, 55, 70)],
            columns=["variant", "num_users", "total_sum", "total_sum_of_squares"],
        )
        direct_scan = self.enterContext(
            patch(
                f"{_RUNNER_MODULE}.execute_hogql_query",
                side_effect=[_read_byte_limit(), completed_scan, _read_byte_limit()],
            )
        )
        window = datetime.fromisoformat(test_helpers._QUERY_TO)

        self._calculate_run(exp, window=window)
        # A day later the query runner's own failure breaker no longer turns the query away.
        with time_machine.travel(timezone.now() + timedelta(days=1), tick=False):
            skipped = self._calculate_run(exp, window=window + timedelta(days=1))
            retry = self._calculate_run(
                exp, window=window + timedelta(days=1), trigger=ExperimentMetricsRecalculation.Trigger.MANUAL_RETRY
            )
            self._calculate_run(exp, window=window + timedelta(days=2))

        assert skipped.metric_errors["m1"]["error_type"] == "byte_limit"
        assert retry.metric_errors == {}
        assert direct_scan.call_count == 3
