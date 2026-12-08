import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime
from typing import Any

import time_machine
from posthog.test.base import APIBaseTest, BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from clickhouse_driver.errors import ServerException
from parameterized import parameterized
from posthoganalytics.types import FeatureFlagResult
from temporalio.converter import value_to_type
from temporalio.exceptions import CancelledError

from posthog.schema import TrendsQuery

from posthog.caching.insight_result import InsightResult
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.query_tagging import tags_context
from posthog.errors import CHQueryErrorQueryWasCancelled
from posthog.exceptions import ClickHouseQueryTimeOut

from products.alerts.backend.evaluation.dispatcher import check_alert_for_insight
from products.alerts.backend.evaluation.precompute_comparison import (
    SHADOW_COMPARISON_EVENT,
    calculate_alert_trends,
    collecting_shadow_comparisons,
    compare_after_check,
    compare_precomputed_values,
)
from products.alerts.backend.evaluation.query_slot import QuerySlotFull
from products.alerts.backend.models.alert import AlertConfiguration, Threshold
from products.alerts.backend.platform_source_cycle import QUERY_ID_PREFIX
from products.alerts.backend.precompute_comparison_request import (
    SHADOW_BUILD_BUDGET_SECONDS,
    SHADOW_READ_MAX_SECONDS,
    PrecomputeComparisonRequest,
    PrecomputeComparisonThreshold,
)
from products.analytics_platform.backend.models.preaggregation_job import PreaggregationJob
from products.product_analytics.backend.facade.contracts import (
    PrecomputeAsServed,
    PrecomputeBlocker,
    PrecomputeBuildError,
    PrecomputedValues,
    PrecomputeUnavailable,
)
from products.product_analytics.backend.facade.models import Insight

_NOW = "2024-01-15T12:00:00Z"
_SHADOW = "products.alerts.backend.evaluation.precompute_comparison"
_SERVING = "products.product_analytics.backend.hogql_queries.trends.precompute.serving"
_EXECUTOR_SYNC_EXECUTE = "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute"
_STORED_READ = f"{_SHADOW}.compared_precomputed_values"
_LIVE_DURATION_MS = 25

_THRESHOLD_DETECTOR = {"type": "threshold", "upper_bound": 100.0}
_ZSCORE_DETECTOR = {"type": "zscore", "window": 24}
_COUNT = {"kind": "EventsNode", "event": "signed_up", "math": "total"}
_DAILY_SQL = {
    "kind": "HogQLQuery",
    "query": "SELECT toStartOfDay(timestamp) AS day, count() AS value FROM events GROUP BY day ORDER BY day",
}


def _shadow_events(capture: MagicMock) -> list[dict[str, Any]]:
    return [
        call.kwargs["properties"]
        for call in capture.call_args_list
        if call.kwargs.get("event") == SHADOW_COMPARISON_EVENT
    ]


def _platform_check(
    alert: AlertConfiguration, query_slot: Callable[[], AbstractContextManager[object]] = nullcontext
) -> Any:
    with collecting_shadow_comparisons() as comparisons:
        result = check_alert_for_insight(alert)
    for comparison in comparisons:
        request = comparison.deferred(live_duration_ms=_LIVE_DURATION_MS)
        if request is not None:
            carried = value_to_type(PrecomputeComparisonRequest, json.loads(json.dumps(asdict(request))))
            compare_after_check(alert.team, carried, query_slot)
    return result


def _trends_query(interval: str) -> dict[str, Any]:
    return {
        "kind": "TrendsQuery",
        "series": [_COUNT],
        "interval": interval,
        "dateRange": {"date_from": "-7d" if interval == "day" else "-24h"},
    }


@override_settings(IN_UNIT_TESTING=True)
@time_machine.travel(_NOW, tick=False)
class TestPrecomputeComparisonForAlerts(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        PreaggregationJob.objects.filter(team_id=self.team.pk).delete()
        sync_execute("SYSTEM STOP TTL MERGES sharded_series_values_preaggregated")
        self.addCleanup(sync_execute, "SYSTEM START TTL MERGES sharded_series_values_preaggregated")
        for timestamp in (
            "2024-01-13T05:00:00Z",
            "2024-01-14T07:00:00Z",
            "2024-01-14T08:00:00Z",
            "2024-01-14T20:15:00Z",
            "2024-01-15T09:00:00Z",
            "2024-01-15T10:20:00Z",
            "2024-01-15T11:10:00Z",
        ):
            _create_event(team=self.team, event="signed_up", distinct_id="p1", timestamp=timestamp)
        flush_persons_and_events()

    def _alert(
        self,
        *,
        detector: dict[str, Any] | None,
        interval: str = "day",
        condition: str = "absolute_value",
        bounds: dict[str, float] | None = None,
    ) -> AlertConfiguration:
        return self._alert_on(
            _trends_query(interval),
            {"type": "TrendsAlertConfig", "series_index": 0},
            detector=detector,
            calculation_interval="daily" if interval == "day" else "hourly",
            condition=condition,
            bounds=bounds,
        )

    def _sql_alert(self, *, detector: dict[str, Any] | None) -> AlertConfiguration:
        return self._alert_on(
            _DAILY_SQL,
            {"type": "HogQLAlertConfig", "evaluation": "last_row", "column": "value"},
            detector=detector,
            calculation_interval="daily",
        )

    def _alert_on(
        self,
        query: dict[str, Any],
        config: dict[str, Any],
        *,
        detector: dict[str, Any] | None,
        calculation_interval: str,
        condition: str = "absolute_value",
        bounds: dict[str, float] | None = None,
    ) -> AlertConfiguration:
        insight = Insight.objects.create(team=self.team, query=query)
        return AlertConfiguration.objects.create(
            team=self.team,
            insight=insight,
            created_by=self.user,
            name="signups",
            condition={"type": condition},
            config=config,
            calculation_interval=calculation_interval,
            detector_config=detector,
            threshold=None
            if detector
            else Threshold.objects.create(
                team=self.team,
                insight=insight,
                name="t",
                configuration={"type": "absolute", "bounds": bounds or {"upper": 100}},
            ),
        )

    @contextmanager
    def _enrolled(
        self, *, shadow: bool = True, serving: tuple[str, ...] = (), settled_hours: int = 1
    ) -> Iterator[None]:
        serve = FeatureFlagResult.from_value_and_payload(
            "series-values-serve",
            "trusted" if serving else False,
            {"kinds": list(serving), "settled_hours": settled_hours},
        )
        with (
            patch(f"{_SERVING}.posthoganalytics.feature_enabled", return_value=shadow),
            patch(f"{_SERVING}.posthoganalytics.get_feature_flag_result", return_value=serve),
        ):
            yield

    def _jobs(self) -> int:
        return PreaggregationJob.objects.filter(team_id=self.team.pk).count()

    def _insert_execution_limits(self) -> set[str]:
        sync_execute("SYSTEM FLUSH LOGS")
        rows = sync_execute(
            """
            SELECT DISTINCT Settings['max_execution_time']
            FROM system.query_log
            WHERE type = 'QueryFinish'
              AND query_kind = 'Insert'
              AND JSONExtractString(log_comment, 'client_query_id') IN %(job_ids)s
            """,
            {
                "job_ids": [
                    str(job_id)
                    for job_id in PreaggregationJob.objects.filter(team_id=self.team.pk).values_list("id", flat=True)
                ]
            },
        )
        return {row[0] for row in rows}

    def _stored_read_execution_limits(self) -> set[str]:
        sync_execute("SYSTEM FLUSH LOGS")
        rows = sync_execute(
            """
            SELECT DISTINCT Settings['max_execution_time']
            FROM system.query_log
            WHERE type = 'QueryFinish'
              AND query_kind = 'Select'
              AND query LIKE '%%series_values_preaggregated%%'
              AND query LIKE '%%day_start%%'
              AND JSONExtractInt(log_comment, 'team_id') = %(team_id)s
            """,
            {"team_id": self.team.pk},
        )
        return {row[0] for row in rows}

    def _add_to_stored_day(self, value: int) -> None:
        job = PreaggregationJob.objects.get(
            team_id=self.team.pk,
            time_range_start__lte="2024-01-14T00:00:00Z",
            time_range_end__gt="2024-01-14T00:00:00Z",
        )
        sync_execute(
            """
            INSERT INTO sharded_series_values_preaggregated
                (team_id, job_id, time_window_start, time_window_end, series_key, value)
            VALUES (%(team_id)s, %(job_id)s, '2024-01-14 10:00:00', '2024-01-14 11:00:00', '', %(value)s)
            """,
            {"team_id": self.team.pk, "job_id": str(job.id), "value": value},
        )

    def _shadowed_check(self, alert: AlertConfiguration) -> tuple[Any, dict[str, Any]]:
        with self._enrolled(), patch(f"{_SHADOW}.posthoganalytics.capture") as capture:
            result = _platform_check(alert)
        [properties] = _shadow_events(capture)
        return result, properties

    @parameterized.expand(
        [
            ("threshold_daily", None, "day", _NOW),
            ("detector_daily", _THRESHOLD_DETECTOR, "day", _NOW),
            ("detector_hourly_off_the_hour", _ZSCORE_DETECTOR, "hour", "2024-01-15T12:37:00Z"),
        ]
    )
    def test_first_check_builds_stored_values_and_later_checks_reuse_them(
        self, _name: str, detector: dict[str, Any] | None, interval: str, now: str
    ) -> None:
        alert = self._alert(detector=detector, interval=interval)
        with time_machine.travel(now, tick=False):
            live = check_alert_for_insight(alert)
            assert self._jobs() == 0

            with tags_context(team_id=self.team.pk, client_query_id=f"{QUERY_ID_PREFIX}{alert.pk}:1"):
                cold, cold_properties = self._shadowed_check(alert)
            jobs_after_build = self._jobs()
            warm, warm_properties = self._shadowed_check(alert)

        assert cold == live
        assert warm == live
        assert jobs_after_build > 0
        assert self._jobs() == jobs_after_build
        assert (cold_properties["outcome"], cold_properties["freshly_built"]) == ("match", True)
        assert (cold_properties["decision_changed"], warm_properties["decision_changed"]) == (
            (None, None) if detector else (None, False)
        )
        assert (cold_properties["as_served_buckets"], warm_properties["as_served_buckets"]) == (
            (None, None) if detector else (0, warm_properties["buckets_compared"])
        )
        assert (warm_properties["outcome"], warm_properties["freshly_built"]) == ("match", False)
        assert cold_properties["buckets_compared"] > 0
        assert cold_properties["live_duration_ms"] == warm_properties["live_duration_ms"] == _LIVE_DURATION_MS
        assert cold_properties["alert_kind"] == ("detector" if detector else "threshold")
        assert cold_properties["insight_kind"] == "trends"
        limits = self._insert_execution_limits()
        assert limits and all(1 <= int(limit) <= SHADOW_BUILD_BUDGET_SECONDS for limit in limits)
        assert self._stored_read_execution_limits() == {str(SHADOW_READ_MAX_SECONDS)}

    @parameterized.expand(
        [
            ("stored_values_inside_the_limit", None, "absolute_value", {"upper": 100}, 1, False),
            ("stored_values_past_the_upper_limit", None, "absolute_value", {"upper": 100}, 200, True),
            ("stored_values_back_above_the_lower_limit", None, "absolute_value", {"lower": 4}, 1, True),
            ("stored_values_make_a_rise_larger", None, "relative_increase", {"upper": 2}, 1, True),
            ("detector", _THRESHOLD_DETECTOR, "absolute_value", {"upper": 100}, 1, None),
        ]
    )
    def test_a_mismatch_never_changes_the_check_and_records_whether_stored_values_would(
        self,
        _name: str,
        detector: dict[str, Any] | None,
        condition: str,
        bounds: dict[str, float],
        added_to_stored_day: int,
        decision_changed: bool | None,
    ) -> None:
        alert = self._alert(detector=detector, condition=condition, bounds=bounds)
        live = check_alert_for_insight(alert)
        self._shadowed_check(alert)
        self._add_to_stored_day(added_to_stored_day)

        shadowed, properties = self._shadowed_check(alert)

        assert shadowed == live
        assert (properties["outcome"], properties["max_abs_difference"]) == ("mismatch", float(added_to_stored_day))
        assert properties["decision_changed"] == decision_changed
        assert "live_breached" not in properties

    def test_a_failing_decision_replay_still_records_the_comparison(self) -> None:
        alert = self._alert(detector=None)
        self._shadowed_check(alert)
        self._add_to_stored_day(1)

        with (
            patch("products.alerts.backend.evaluation.trends.threshold_decision", side_effect=RuntimeError("replay")),
            patch(f"{_SHADOW}.capture_exception") as captured,
        ):
            _, properties = self._shadowed_check(alert)

        assert (
            properties["outcome"],
            properties["decision_changed"],
            properties["decision_unknown"],
        ) == ("mismatch", None, "RuntimeError")
        assert captured.call_count == 1

    @parameterized.expand(
        [
            ("threshold", None, ("event_name",), 1, True, 203, [("served", None, False, False)]),
            (
                "detector_stays_on_events",
                _THRESHOLD_DETECTOR,
                ("event_name",),
                1,
                True,
                3,
                [("mismatch", None, False, True)],
            ),
            (
                "kind_not_trusted",
                None,
                ("event_property_filters",),
                1,
                True,
                3,
                [("mismatch", "not_trusted", False, True)],
            ),
            ("day_not_settled", None, ("event_name",), 24, True, 3, [("served", "not_settled", True, True)]),
            (
                "day_not_settled_without_shadow",
                None,
                ("event_name",),
                24,
                False,
                3,
                [("served", "not_settled", True, False)],
            ),
        ]
    )
    def test_stored_values_decide_the_check_only_for_a_trusted_kind_and_a_settled_day(
        self,
        _name: str,
        detector: dict[str, Any] | None,
        serving: tuple[str, ...],
        settled_hours: int,
        shadow: bool,
        value: int,
        recorded: list[tuple[str, str | None, bool, bool]],
    ) -> None:
        alert = self._alert(detector=detector)
        self._shadowed_check(alert)
        self._add_to_stored_day(200)

        with (
            self._enrolled(shadow=shadow, serving=serving, settled_hours=settled_hours),
            patch(f"{_SHADOW}.posthoganalytics.capture") as capture,
        ):
            checked = _platform_check(alert)

        assert (checked.value, bool(checked.breaches)) == (value, value > 100)
        assert [
            (event["outcome"], event["not_served_reason"], event["partly_served"], event["duration_ms"] is not None)
            for event in _shadow_events(capture)
        ] == recorded

    def test_a_check_is_not_run_again_on_events_once_its_attempt_is_out_of_time(self) -> None:
        alert = self._alert(detector=None)
        replayed = ServerException("slow", code=159)
        replayed.served_from_query_failure_cache = True
        runs: list[int] = []

        def calculate() -> InsightResult:
            runs.append(len(runs))
            raise replayed

        with (
            self._enrolled(serving=("event_name",)),
            patch(f"{_SHADOW}.attempt_outlasts", return_value=False),
            collecting_shadow_comparisons(),
            self.assertRaises(CancelledError),
        ):
            calculate_alert_trends(
                alert,
                TrendsQuery.model_validate(_trends_query("day")),
                None,
                alert_kind="threshold",
                calculate=calculate,
            )

        assert runs == [0]

    @parameterized.expand(
        [("preparing_the_request", "payload_bytes"), ("reading_stored_values", "compared_precomputed_values")]
    )
    def test_a_failing_shadow_step_records_an_error_and_never_changes_the_check(self, _name: str, step: str) -> None:
        alert = self._alert(detector=_THRESHOLD_DETECTOR)
        live = check_alert_for_insight(alert)

        with patch(f"{_SHADOW}.{step}", side_effect=RuntimeError("boom")):
            shadowed, properties = self._shadowed_check(alert)

        assert shadowed == live
        assert (properties["outcome"], properties["reason"]) == ("error", "RuntimeError")

    def test_an_insert_failure_is_captured_and_the_live_check_stands(self) -> None:
        alert = self._alert(detector=None)
        live = check_alert_for_insight(alert)
        with (
            patch(_EXECUTOR_SYNC_EXECUTE, side_effect=ServerException("INSERT grant missing", code=497)),
            patch(f"{_SHADOW}.capture_exception") as capture,
        ):
            shadowed, properties = self._shadowed_check(alert)

        assert shadowed == live
        assert (properties["outcome"], properties["reason"]) == ("error", "PrecomputeBuildError")
        capture.assert_called_once()
        error, context = capture.call_args.args
        assert isinstance(error, PrecomputeBuildError)
        assert "INSERT grant missing" in str(error)
        assert context["alert_id"] == str(alert.pk)

    @parameterized.expand(
        [
            ("insert_out_of_time", _EXECUTOR_SYNC_EXECUTE, ServerException("out of time", code=159), "not_ready"),
            ("insert_refused_for_load", _EXECUTOR_SYNC_EXECUTE, ServerException("refused", code=202), "capacity"),
            ("read_refused_for_load", _STORED_READ, ServerException("refused", code=202), "capacity"),
            ("read_out_of_time", _STORED_READ, ServerException("out of time", code=159), "query_timed_out"),
            ("read_out_of_time_as_the_client_reports_it", _STORED_READ, ClickHouseQueryTimeOut(), "query_timed_out"),
        ]
    )
    def test_a_shadow_query_out_of_time_or_refused_for_load_is_unavailable_and_not_captured(
        self, _name: str, failing: str, error: Exception, reason: str
    ) -> None:
        alert = self._alert(detector=None)
        live = check_alert_for_insight(alert)
        with (
            patch(failing, side_effect=error),
            patch(f"{_SHADOW}.capture_exception") as capture,
        ):
            shadowed, properties = self._shadowed_check(alert)

        assert shadowed == live
        assert (properties["outcome"], properties["reason"]) == ("unavailable", reason)
        capture.assert_not_called()

    @parameterized.expand(
        [
            ("attempt_out_of_time", "attempt_outlasts", {"return_value": False}),
            ("request_too_large", "SHADOW_REQUEST_MAX_BYTES", {"new": 1}),
        ]
    )
    def test_a_comparison_skipped_before_the_build_never_changes_the_check(
        self, reason: str, patched: str, patch_kwargs: dict[str, Any]
    ) -> None:
        alert = self._alert(detector=None)
        live = check_alert_for_insight(alert)

        with patch(f"{_SHADOW}.{patched}", **patch_kwargs):
            shadowed, properties = self._shadowed_check(alert)

        assert shadowed == live
        assert (properties["outcome"], properties["reason"]) == ("unavailable", reason)
        assert self._jobs() == 0

    def test_a_compared_check_records_the_features_its_query_used(self) -> None:
        plan_filter = {"key": "plan", "value": "pro", "operator": "exact", "type": "event"}
        alert = self._alert_on(
            {**_trends_query("day"), "properties": [plan_filter]},
            {"type": "TrendsAlertConfig", "series_index": 0},
            detector=None,
            calculation_interval="daily",
        )

        _, properties = self._shadowed_check(alert)

        assert properties["features"] == ["event_name", "event_property_filters"]

    @parameterized.expand([("trends", False), ("sql", True)])
    def test_a_check_that_nobody_collects_for_is_not_shadowed(self, _name: str, sql: bool) -> None:
        alert = self._sql_alert(detector=None) if sql else self._alert(detector=None)

        with self._enrolled(), patch(f"{_SHADOW}.posthoganalytics.capture") as capture:
            check_alert_for_insight(alert)

        assert _shadow_events(capture) == []
        assert self._jobs() == 0

    def test_the_build_and_the_read_run_inside_the_slot_the_comparison_is_given(self) -> None:
        alert = self._alert(detector=None)
        jobs_while_held: list[tuple[int, int]] = []

        @contextmanager
        def query_slot() -> Iterator[None]:
            taken_with = self._jobs()
            yield
            jobs_while_held.append((taken_with, self._jobs()))

        with self._enrolled():
            _platform_check(alert, query_slot)

        [(taken_with, released_with)] = jobs_while_held
        assert taken_with == 0
        assert released_with > 0

    def test_a_full_query_pool_skips_the_comparison(self) -> None:
        alert = self._alert(detector=None)

        def full_pool() -> AbstractContextManager[object]:
            raise QuerySlotFull()

        with self._enrolled(), patch(f"{_SHADOW}.posthoganalytics.capture") as capture:
            _platform_check(alert, full_pool)

        [properties] = _shadow_events(capture)
        assert (properties["outcome"], properties["reason"]) == ("unavailable", "no_query_slot")
        assert self._jobs() == 0

    @parameterized.expand(
        [
            ("several_series", {"series": [_COUNT, {**_COUNT, "event": "other"}]}, 1, "unavailable", "multiple_series"),
            ("compare", {"compareFilter": {"compare": True}}, 0, "unavailable", "compare"),
            ("all_time_insight_narrowed_by_the_alert", {"dateRange": {"date_from": "all"}}, 0, "match", None),
        ]
    )
    def test_the_query_the_check_runs_decides_whether_it_is_compared(
        self, _name: str, overrides: dict[str, Any], series_index: int, outcome: str, reason: str | None
    ) -> None:
        alert = self._alert_on(
            {**_trends_query("day"), **overrides},
            {"type": "TrendsAlertConfig", "series_index": series_index},
            detector=None,
            calculation_interval="daily",
        )

        _, properties = self._shadowed_check(alert)

        assert (properties["outcome"], properties["reason"]) == (outcome, reason)
        assert (self._jobs() > 0) is (outcome == "match")

    @parameterized.expand(
        [
            ("query_of_a_stopped_attempt", CHQueryErrorQueryWasCancelled("killed", code=394), True, []),
            ("cancelled_activity", CancelledError(), True, []),
            (
                "query_killed_while_the_attempt_runs",
                CHQueryErrorQueryWasCancelled("killed", code=394),
                False,
                [("unavailable", "query_cancelled")],
            ),
        ]
    )
    def test_a_cancelled_shadow_query_stops_the_comparison_only_when_its_attempt_stops(
        self, _name: str, cancellation: Exception, attempt_stops: bool, recorded: list[tuple[str, str]]
    ) -> None:
        alert = self._alert(detector=_THRESHOLD_DETECTOR)
        stopped = False

        def cancelled(*args: Any, **kwargs: Any) -> Any:
            nonlocal stopped
            stopped = attempt_stops
            raise cancellation

        with (
            self._enrolled(),
            patch(f"{_SHADOW}.attempt_outlasts", side_effect=lambda seconds: not stopped),
            patch(_STORED_READ, side_effect=cancelled),
            patch(f"{_SHADOW}.posthoganalytics.capture") as capture,
            self.assertRaises(type(cancellation)) if attempt_stops else nullcontext(),
        ):
            _platform_check(alert)

        assert [(event["outcome"], event["reason"]) for event in _shadow_events(capture)] == recorded

    @parameterized.expand([("no_results", None, False), ("empty_results", [], True)])
    def test_an_empty_live_result_builds_nothing(self, _name: str, live: list | None, is_cached: bool) -> None:
        alert = self._alert(detector=None)

        with self._enrolled(), patch(f"{_SHADOW}.posthoganalytics.capture") as capture:
            with collecting_shadow_comparisons() as requested:
                calculate_alert_trends(
                    alert,
                    TrendsQuery.model_validate(_trends_query("day")),
                    None,
                    alert_kind="threshold",
                    calculate=lambda: InsightResult(
                        result=live, last_refresh=None, cache_key=None, is_cached=is_cached, timezone=None
                    ),
                )
            deferred = [comparison.deferred(live_duration_ms=_LIVE_DURATION_MS) for comparison in requested]

        assert deferred == [None]
        [properties] = _shadow_events(capture)
        assert (properties["outcome"], properties["reason"]) == ("unavailable", "no_live_result")
        assert properties["live_cached"] is is_cached
        assert self._jobs() == 0

    def test_a_comparison_carries_the_threshold_the_check_parsed_not_the_saved_text(self) -> None:
        alert = self._alert(detector=None)
        assert alert.threshold is not None
        alert.threshold.configuration = {"type": "absolute", "bounds": {"upper": f"{' ' * 1000}100"}}
        alert.threshold.save()

        with self._enrolled(), collecting_shadow_comparisons() as requested:
            calculate_alert_trends(
                alert,
                TrendsQuery.model_validate(_trends_query("day")),
                None,
                alert_kind="threshold",
                calculate=lambda: InsightResult(
                    result=[{"days": ["2024-01-14"], "data": [1.0]}],
                    last_refresh=None,
                    cache_key=None,
                    is_cached=False,
                    timezone=None,
                ),
            )
        [request] = [comparison.deferred(live_duration_ms=_LIVE_DURATION_MS) for comparison in requested]

        assert request is not None and request.threshold is not None
        assert request.threshold.configuration == {"type": "absolute", "bounds": {"lower": None, "upper": 100.0}}

    @parameterized.expand(
        [
            ("flag_off", {"return_value": False}, 0),
            ("flag_check_raises", {"side_effect": RuntimeError("flags down")}, 0),
            ("flag_on", {"return_value": True}, 1),
        ]
    )
    def test_enrollment_by_flag(self, _name: str, flag: dict[str, Any], shadow_events: int) -> None:
        alert = self._alert(detector=None)
        live = check_alert_for_insight(alert)

        with (
            patch(f"{_SERVING}.posthoganalytics.feature_enabled", **flag),
            patch(f"{_SHADOW}.posthoganalytics.capture") as capture,
        ):
            checked = _platform_check(alert)

        assert checked == live
        assert len(_shadow_events(capture)) == shadow_events
        assert (self._jobs() > 0) == bool(shadow_events)

    @parameterized.expand(
        [
            ("enrolled_threshold", True, None, "threshold"),
            ("enrolled_detector", True, _THRESHOLD_DETECTOR, "detector"),
            ("unenrolled", False, None, None),
        ]
    )
    def test_a_sql_alert_check_records_it_is_not_covered(
        self, _name: str, enrolled: bool, detector: dict[str, Any] | None, alert_kind: str | None
    ) -> None:
        alert = self._sql_alert(detector=detector)
        live = check_alert_for_insight(alert)

        with (
            patch(f"{_SERVING}.posthoganalytics.feature_enabled", return_value=enrolled),
            patch(f"{_SHADOW}.posthoganalytics.capture") as capture,
        ):
            checked = _platform_check(alert)

        assert checked == live
        assert [
            {key: properties[key] for key in ("outcome", "reason", "insight_kind", "alert_kind", "alert_id")}
            for properties in _shadow_events(capture)
        ] == (
            [
                {
                    "outcome": "unavailable",
                    "reason": "unsupported_insight_kind",
                    "insight_kind": "HogQLQuery",
                    "alert_kind": alert_kind,
                    "alert_id": str(alert.id),
                }
            ]
            if enrolled
            else []
        )
        assert self._jobs() == 0

    @parameterized.expand([("while_checking_enrollment", "feature_enabled"), ("while_recording", "capture")])
    def test_a_cancelled_sql_alert_check_stops(self, _name: str, cancelled_in: str) -> None:
        alert = self._sql_alert(detector=None)

        def cancel_on_shadow_event(**kwargs: Any) -> None:
            if kwargs.get("event") == SHADOW_COMPARISON_EVENT:
                raise CancelledError()

        with (
            patch(
                f"{_SERVING}.posthoganalytics.feature_enabled",
                side_effect=CancelledError() if cancelled_in == "feature_enabled" else None,
                return_value=True,
            ),
            patch(f"{_SHADOW}.posthoganalytics.capture", side_effect=cancel_on_shadow_event),
            self.assertRaises(CancelledError),
        ):
            _platform_check(alert)


_EARLIER, _LATER = datetime(2024, 1, 13), datetime(2024, 1, 14)
_STORED = {_EARLIER: 8.0, _LATER: 20.0}
_RISE_OVER_15 = {"type": "absolute", "bounds": {"upper": 15}}
_BETWEEN_20_AND_25 = {"type": "absolute", "bounds": {"lower": 20, "upper": 25}}


def _stored(as_served: PrecomputeAsServed | None, values: dict[datetime, float] | None = None) -> PrecomputedValues:
    return PrecomputedValues(values=values or _STORED, as_served=as_served)


class TestAsServedDecision(BaseTest):
    @parameterized.expand(
        [
            (
                "stored_start_and_events_end",
                _stored(PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER}))),
                (True, None, 1),
            ),
            (
                "every_bucket_stored",
                _stored(PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER, _LATER}))),
                (False, None, 2),
            ),
            (
                "bucket_read_partly_from_stored_values",
                _stored(PrecomputeAsServed(settled_hours=6, split_bucket=_EARLIER)),
                (True, None, 1),
            ),
            (
                "stored_bucket_before_one_read_partly_from_stored_values",
                _stored(
                    PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER}), split_bucket=_LATER),
                    {_EARLIER: 18.0, _LATER: 40.0},
                ),
                (True, None, 2),
            ),
            (
                "stored_values_equal_events_where_served",
                _stored(
                    PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER})),
                    {_EARLIER: 18.0, _LATER: 20.0},
                ),
                (False, None, 1),
            ),
            (
                "stored_day_missing_from_the_live_result",
                _stored(
                    PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER})),
                    {datetime(2024, 1, 12): 5.0, _EARLIER: 18.0, _LATER: 30.0},
                ),
                (False, None, 1),
            ),
            ("nothing_would_be_served", _stored(PrecomputeAsServed(settled_hours=6)), (None, "not_served", 0)),
            (
                "stored_buckets_only_before_the_checked_days",
                _stored(PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({datetime(2024, 1, 12)}))),
                (None, "not_served", 0),
            ),
            (
                "bucket_read_partly_from_stored_values_that_the_check_did_not_return",
                _stored(PrecomputeAsServed(settled_hours=6, split_bucket=datetime(2024, 1, 15))),
                (None, "not_served", 0),
            ),
            (
                "events_side_of_the_partly_stored_bucket_decides",
                _stored(
                    PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER}), split_bucket=_LATER),
                    {_EARLIER: 8.0, _LATER: 23.0},
                ),
                (True, None, 2),
            ),
            (
                "stored_values_breach_the_other_bound",
                _stored(
                    PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER, _LATER})),
                    {_EARLIER: 18.0, _LATER: 10.0},
                ),
                (True, None, 2),
                _BETWEEN_20_AND_25,
                "absolute_value",
            ),
            (
                "partly_stored_bucket_tried_both_ways_breaches_opposite_bounds",
                _stored(
                    PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER}), split_bucket=_LATER),
                    {_EARLIER: 18.0, _LATER: 10.0},
                ),
                (True, None, 2),
                _BETWEEN_20_AND_25,
                "absolute_value",
            ),
            (
                "compared_bucket_read_partly_from_stored_values_without_a_stored_value",
                _stored(
                    PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER}), split_bucket=_LATER),
                    {_EARLIER: 8.0},
                ),
                (None, "split_bucket", 2),
            ),
            (
                "bucket_without_a_stored_value_that_the_check_does_not_compare",
                _stored(PrecomputeAsServed(settled_hours=6, split_bucket=_EARLIER), {_LATER: 20.0}),
                (False, None, 1),
                {"type": "absolute", "bounds": {"upper": 100}},
                "absolute_value",
            ),
            ("no_serving_asked_about", _stored(None), (None, None, None)),
            (
                "settings_the_check_fails_on",
                _stored(
                    PrecomputeAsServed(settled_hours=6, stored_buckets=frozenset({_EARLIER})),
                    {_EARLIER: 18.0, _LATER: 20.0},
                ),
                (None, "AlertExtractionError", 1),
                {"type": "percentage", "bounds": {"upper": 0.5}},
                "absolute_value",
            ),
            (
                "stored_values_unavailable",
                PrecomputeUnavailable(reason=PrecomputeBlocker.NOT_READY),
                (None, None, None),
            ),
        ]
    )
    def test_a_decision_is_replayed_on_what_a_served_check_would_have_read(
        self,
        _name: str,
        precomputed: PrecomputedValues | PrecomputeUnavailable,
        recorded: tuple[bool | None, str | None, int | None],
        threshold: dict[str, Any] = _RISE_OVER_15,
        condition: str = "relative_increase",
    ) -> None:
        request = PrecomputeComparisonRequest(
            alert_id="alert",
            calculation_interval="daily",
            created_by_id=None,
            alert_kind="threshold",
            query={**_trends_query("day"), "dateRange": {"date_from": "-7d", "excludeIncompletePeriods": True}},
            filters_override=None,
            live_days=("2024-01-13", "2024-01-14"),
            live_values=(18.0, 30.0),
            live_cached=False,
            live_duration_ms=_LIVE_DURATION_MS,
            threshold=PrecomputeComparisonThreshold(
                config={"type": "TrendsAlertConfig", "series_index": 0},
                condition={"type": condition},
                configuration=threshold,
                evaluation_delay_intervals=0,
            ),
        )

        with (
            patch(_STORED_READ, return_value=precomputed),
            patch(f"{_SHADOW}.posthoganalytics.capture") as capture,
        ):
            compare_after_check(self.team, request, nullcontext)

        [properties] = _shadow_events(capture)
        assert (
            properties["decision_changed"],
            properties["decision_unknown"],
            properties["as_served_buckets"],
        ) == recorded
        assert (properties["calculation_interval"], properties["live_cached"]) == ("daily", False)


class TestComparePrecomputedValues(SimpleTestCase):
    @parameterized.expand(
        [
            ("stored_values_agree", 2, "partial", 0.0),
            ("stored_values_differ", 3, "mismatch", 1.0),
        ]
    )
    def test_a_stored_day_missing_from_the_live_result_is_not_a_match(
        self, _name: str, stored: int, outcome: str, max_abs_difference: float
    ) -> None:
        precomputed = PrecomputedValues(values={datetime(2024, 1, 13): 5, datetime(2024, 1, 14): stored})
        live = [{"days": ["2024-01-14", "2024-01-15"], "data": [2, 3]}]

        comparison = compare_precomputed_values(precomputed, live)

        assert (
            comparison.outcome,
            comparison.buckets_compared,
            comparison.buckets_missing,
            comparison.max_abs_difference,
        ) == (outcome, 1, 1, max_abs_difference)

    @parameterized.expand(
        [
            ("late_events_on_an_older_day", [6, 2, 3], 3, (1, 0, 1.0, 1 / 6, 48)),
            ("stored_above_a_live_zero_on_the_newest_day", [6, 2, 0], 2, (2, 1, 2.0, 2.0, 0)),
            ("age_counted_from_a_newer_live_day_without_a_stored_value", [6, 2, 3, 4], 3, (1, 0, 1.0, 1 / 6, 72)),
        ]
    )
    def test_a_mismatch_records_the_size_and_age_of_its_differences(
        self, _name: str, live_values: list[int], stored_newest: int, expected: tuple[int, int, float, float, int]
    ) -> None:
        precomputed = PrecomputedValues(
            values={datetime(2024, 1, 13): 5, datetime(2024, 1, 14): 2, datetime(2024, 1, 15): stored_newest}
        )
        live = [{"days": [f"2024-01-{13 + day}" for day in range(len(live_values))], "data": live_values}]

        comparison = compare_precomputed_values(precomputed, live)

        assert comparison.outcome == "mismatch"
        assert (
            comparison.buckets_differing,
            comparison.buckets_live_below_stored,
            comparison.max_abs_difference,
            comparison.max_rel_difference,
            comparison.newest_difference_hours_back,
        ) == expected

    @parameterized.expand(
        [
            ("query_not_served", PrecomputeUnavailable(reason=PrecomputeBlocker.BREAKDOWN), "breakdown", 0),
            (
                "no_shared_day",
                PrecomputedValues(values={datetime(2024, 1, 10): 5, datetime(2024, 1, 11): 5}),
                "no_overlapping_buckets",
                2,
            ),
        ]
    )
    def test_a_comparison_of_no_bucket_is_unavailable_not_a_match(
        self,
        _name: str,
        precomputed: PrecomputedValues | PrecomputeUnavailable,
        reason: str,
        buckets_missing: int,
    ) -> None:
        live = [{"days": ["2024-01-14", "2024-01-15"], "data": [2, 3]}]

        comparison = compare_precomputed_values(precomputed, live)

        assert (comparison.outcome, comparison.reason, comparison.buckets_compared, comparison.buckets_missing) == (
            "unavailable",
            reason,
            0,
            buckets_missing,
        )
