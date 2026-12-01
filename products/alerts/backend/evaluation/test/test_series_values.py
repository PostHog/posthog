import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime
from typing import Any
from uuid import uuid4

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import MagicMock, patch

from django.db import OperationalError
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
from posthog.models.team import Team

from products.actions.backend.facade.testing import create_action
from products.alerts.backend.evaluation.dispatcher import check_alert_for_insight
from products.alerts.backend.evaluation.query_slot import QuerySlotFull
from products.alerts.backend.evaluation.series_values_shadow import (
    SERIES_VALUES_PRECOMPUTE_FLAG,
    SERIES_VALUES_SERVE_FLAG,
    SHADOW_COMPARISON_EVENT,
    _served_features,
    collecting_shadow_comparisons,
    compare_after_check,
    compare_precomputed_values,
    compare_series_values_shadow,
)
from products.alerts.backend.models.alert import AlertConfiguration, Threshold
from products.alerts.backend.platform_series_values_shadow_detail import (
    SHADOW_BUILD_BUDGET_SECONDS,
    SHADOW_READ_MAX_SECONDS,
    SeriesValuesShadowRequest,
)
from products.alerts.backend.platform_source_cycle import QUERY_ID_PREFIX
from products.analytics_platform.backend.models.preaggregation_job import PreaggregationJob
from products.product_analytics.backend.facade.contracts import (
    PrecomputedSeriesValues,
    SeriesValuesBlocker,
    SeriesValuesBuildError,
    SeriesValuesFeature,
    SeriesValuesUnavailable,
)
from products.product_analytics.backend.facade.models import Insight

_NOW = "2024-01-15T12:00:00Z"
_SHADOW = "products.alerts.backend.evaluation.series_values_shadow"
_REWRITE = "products.product_analytics.backend.hogql_queries.trends.series_values_rewrite"
_EXECUTOR_SYNC_EXECUTE = "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute"
_LIVE_DURATION_MS = 25

_THRESHOLD_DETECTOR = {"type": "threshold", "upper_bound": 100.0}
_ZSCORE_DETECTOR = {"type": "zscore", "window": 24}
_ALL_KINDS = tuple(kind.value for kind in SeriesValuesFeature)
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


@contextmanager
def _failing_queries(error: Exception, reading: str) -> Iterator[list[str]]:
    failed: list[str] = []

    def execute(sql: str, *args: Any, **kwargs: Any) -> Any:
        if reading in sql:
            failed.append(sql)
            raise error
        return sync_execute(sql, *args, **kwargs)

    with patch("posthog.hogql.query.sync_execute", side_effect=execute):
        yield failed


def _platform_check(
    alert: AlertConfiguration, query_slot: Callable[[], AbstractContextManager[object]] = nullcontext
) -> Any:
    with collecting_shadow_comparisons() as comparisons:
        result = check_alert_for_insight(alert)
    for comparison in comparisons:
        request = comparison.deferred(live_duration_ms=_LIVE_DURATION_MS)
        if request is not None:
            carried = value_to_type(SeriesValuesShadowRequest, json.loads(json.dumps(asdict(request))))
            compare_after_check(alert.team, carried, query_slot)
    return result


def _trends_query(interval: str) -> dict[str, Any]:
    return {
        "kind": "TrendsQuery",
        "series": [{"kind": "EventsNode", "event": "signed_up", "math": "total"}],
        "interval": interval,
        "dateRange": {"date_from": "-7d" if interval == "day" else "-24h"},
    }


@override_settings(IN_UNIT_TESTING=True)
@time_machine.travel(_NOW, tick=False)
class TestSeriesValuesShadowForAlerts(ClickhouseTestMixin, APIBaseTest):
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

    def _alert(self, *, detector: dict[str, Any] | None, interval: str = "day") -> AlertConfiguration:
        return self._alert_on(
            _trends_query(interval),
            {"type": "TrendsAlertConfig", "series_index": 0},
            detector=detector,
            calculation_interval="daily" if interval == "day" else "hourly",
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
    ) -> AlertConfiguration:
        insight = Insight.objects.create(team=self.team, query=query)
        return AlertConfiguration.objects.create(
            team=self.team,
            insight=insight,
            created_by=self.user,
            name="signups",
            condition={"type": "absolute_value"},
            config=config,
            calculation_interval=calculation_interval,
            detector_config=detector,
            threshold=None
            if detector
            else Threshold.objects.create(
                team=self.team, insight=insight, name="t", configuration={"type": "absolute", "bounds": {"upper": 100}}
            ),
        )

    @contextmanager
    def _enrolled(self, *flags: str, served: tuple[str, ...] = _ALL_KINDS) -> Iterator[None]:
        enabled = flags or (SERIES_VALUES_PRECOMPUTE_FLAG,)
        serve = FeatureFlagResult.from_value_and_payload(
            SERIES_VALUES_SERVE_FLAG, SERIES_VALUES_SERVE_FLAG in enabled, list(served)
        )
        with (
            patch(
                f"{_SHADOW}.posthoganalytics.feature_enabled", side_effect=lambda key, *args, **kwargs: key in enabled
            ),
            patch(f"{_SHADOW}.posthoganalytics.get_feature_flag_result", return_value=serve),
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
        assert (warm_properties["outcome"], warm_properties["freshly_built"]) == ("match", False)
        assert cold_properties["buckets_compared"] > 0
        assert cold_properties["live_duration_ms"] == warm_properties["live_duration_ms"] == _LIVE_DURATION_MS
        assert cold_properties["alert_kind"] == ("detector" if detector else "threshold")
        assert cold_properties["insight_kind"] == "trends"
        limits = self._insert_execution_limits()
        assert limits and all(1 <= int(limit) <= SHADOW_BUILD_BUDGET_SECONDS for limit in limits)
        assert self._stored_read_execution_limits() == {str(SHADOW_READ_MAX_SECONDS)}

    @parameterized.expand([("threshold", None), ("detector", _THRESHOLD_DETECTOR)])
    def test_a_mismatch_never_changes_the_check(self, _name: str, detector: dict[str, Any] | None) -> None:
        alert = self._alert(detector=detector)
        live = check_alert_for_insight(alert)
        self._shadowed_check(alert)
        job = PreaggregationJob.objects.get(
            team_id=self.team.pk,
            time_range_start__lte="2024-01-14T00:00:00Z",
            time_range_end__gt="2024-01-14T00:00:00Z",
        )
        sync_execute(
            """
            INSERT INTO sharded_series_values_preaggregated
                (team_id, job_id, time_window_start, time_window_end, series_key, value)
            VALUES (%(team_id)s, %(job_id)s, '2024-01-14 10:00:00', '2024-01-14 11:00:00', '', 1)
            """,
            {"team_id": self.team.pk, "job_id": str(job.id)},
        )

        shadowed, properties = self._shadowed_check(alert)

        assert shadowed == live
        assert (properties["outcome"], properties["max_abs_difference"]) == ("mismatch", 1.0)

    def test_cold_serving_does_not_start_a_precomputation(self) -> None:
        alert = self._alert(detector=None)
        with self._enrolled(SERIES_VALUES_SERVE_FLAG):
            assert _platform_check(alert).value == 3
        assert self._jobs() == 0

    @parameterized.expand(
        [
            ("threshold", None, False, _ALL_KINDS, 203, False),
            ("detector", _THRESHOLD_DETECTOR, False, _ALL_KINDS, 203, False),
            ("single_event_action", None, True, _ALL_KINDS, 203, False),
            ("kind_not_in_payload", None, False, (SeriesValuesFeature.EVENT_PROPERTY_FILTERS.value,), 3, True),
        ]
    )
    def test_serving_changes_the_alert_verdict_only_while_enrolled(
        self,
        _name: str,
        detector: dict[str, Any] | None,
        use_action: bool,
        served_kinds: tuple[str, ...],
        value: int,
        shadowed: bool,
    ) -> None:
        alert = self._alert(detector=detector)
        self._shadowed_check(alert)
        if use_action:
            action = create_action(team=self.team, name="Signups", steps_json=[{"event": "signed_up"}])
            query = _trends_query("day")
            query["series"] = [{"kind": "ActionsNode", "id": action.id, "math": "total"}]
            alert = self._alert_on(
                query, {"type": "TrendsAlertConfig", "series_index": 0}, detector=detector, calculation_interval="daily"
            )
        job = PreaggregationJob.objects.get(
            team=self.team, time_range_start__lte="2024-01-14T00:00:00Z", time_range_end__gt="2024-01-14T00:00:00Z"
        )
        sync_execute(
            """
            INSERT INTO sharded_series_values_preaggregated
                (team_id, job_id, time_window_start, time_window_end, series_key, value)
            VALUES (%(team_id)s, %(job_id)s, '2024-01-14 10:00:00', '2024-01-14 11:00:00', '', 200)
            """,
            {"team_id": self.team.pk, "job_id": str(job.pk)},
        )
        with (
            self._enrolled(SERIES_VALUES_SERVE_FLAG, SERIES_VALUES_PRECOMPUTE_FLAG, served=served_kinds),
            patch(f"{_SHADOW}.posthoganalytics.capture") as capture,
        ):
            checked = _platform_check(alert)
            shadow_events = _shadow_events(capture)
        assert (checked.value, bool(checked.breaches), bool(shadow_events)) == (value, value > 100, shadowed)
        raw, comparison = self._shadowed_check(alert)
        assert not raw.breaches
        assert raw.value == 3
        assert comparison["outcome"] == "mismatch"

    def test_serving_reads_the_live_value_when_the_readiness_lookup_fails(self) -> None:
        alert = self._alert(detector=None)
        with (
            self._enrolled(SERIES_VALUES_SERVE_FLAG),
            patch(f"{_REWRITE}.ensure_precomputed") as ensure,
        ):
            ensure.side_effect = OperationalError("connection lost")
            checked = _platform_check(alert)
        ensure.assert_called_once()
        assert ensure.call_args.kwargs["run_inserts"] is False
        assert checked.value == 3
        assert self._jobs() == 0

    def test_serving_reads_the_live_value_when_the_rewrite_fails(self) -> None:
        alert = self._alert(detector=None)
        with (
            self._enrolled(SERIES_VALUES_SERVE_FLAG),
            patch(f"{_REWRITE}.team_has_property_access_rules", side_effect=OperationalError("connection lost")),
            patch(f"{_SHADOW}.capture_exception") as capture,
        ):
            checked = _platform_check(alert)
        assert checked.value == 3
        [(error, context)] = [call.args for call in capture.call_args_list]
        assert isinstance(error, OperationalError)
        assert context["phase"] == "series_values_serve"

    @parameterized.expand(
        [
            (
                "stored_read_fails",
                _ALL_KINDS,
                "series_values_preaggregated",
                ServerException("no table", code=60),
                True,
            ),
            (
                "stored_read_refused_for_load",
                _ALL_KINDS,
                "series_values_preaggregated",
                ServerException("busy", code=202),
            ),
            ("stored_read_out_of_time", _ALL_KINDS, "series_values_preaggregated", ServerException("slow", code=159)),
            (
                "stored_read_cancelled",
                _ALL_KINDS,
                "series_values_preaggregated",
                CHQueryErrorQueryWasCancelled("killed", code=394),
            ),
            (
                "attempt_out_of_time",
                _ALL_KINDS,
                "series_values_preaggregated",
                ServerException("no table", code=60),
                False,
                False,
            ),
            (
                "live_read_while_serving_declines",
                (SeriesValuesFeature.EVENT_PROPERTY_FILTERS.value,),
                "events",
                ServerException("no table", code=60),
            ),
        ]
    )
    def test_a_failed_served_query_reruns_live_once_only_when_serving_changed_it(
        self,
        _name: str,
        served_kinds: tuple[str, ...],
        reading: str,
        error: Exception,
        reruns_live: bool = False,
        attempt_live: bool = True,
    ) -> None:
        alert = self._alert(detector=None)
        self._shadowed_check(alert)
        with (
            self._enrolled(SERIES_VALUES_SERVE_FLAG, served=served_kinds),
            patch(f"{_SHADOW}.attempt_outlasts", return_value=attempt_live),
            patch(f"{_SHADOW}.capture_exception") as capture,
            _failing_queries(error, reading) as failed,
            nullcontext() if reruns_live else self.assertRaises(type(error)),
        ):
            checked = _platform_check(alert)

        assert len(failed) == 1
        if reruns_live:
            assert checked.value == 3
            capture.assert_called_once_with(
                error,
                {
                    "feature": "alerts",
                    "phase": "series_values_serve",
                    "team_id": self.team.pk,
                    "alert_id": str(alert.pk),
                    "served_features": sorted(served_kinds),
                },
            )
        else:
            capture.assert_not_called()

    @parameterized.expand(
        [("preparing_the_request", "payload_bytes"), ("reading_stored_values", "precomputed_series_values")]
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
        assert (properties["outcome"], properties["reason"]) == ("error", "SeriesValuesBuildError")
        capture.assert_called_once()
        error, context = capture.call_args.args
        assert isinstance(error, SeriesValuesBuildError)
        assert "INSERT grant missing" in str(error)
        assert context["alert_id"] == str(alert.pk)

    @parameterized.expand(
        [
            ("insert_out_of_time", _EXECUTOR_SYNC_EXECUTE, 159, "not_ready"),
            ("insert_refused_for_load", _EXECUTOR_SYNC_EXECUTE, 202, "capacity"),
            ("read_refused_for_load", f"{_SHADOW}.precomputed_series_values", 202, "capacity"),
        ]
    )
    def test_a_shadow_query_out_of_time_or_refused_for_load_is_unavailable_and_not_captured(
        self, _name: str, failing: str, code: int, reason: str
    ) -> None:
        alert = self._alert(detector=None)
        live = check_alert_for_insight(alert)
        with (
            patch(failing, side_effect=ServerException("query did not run", code=code)),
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

    def test_a_result_with_several_series_is_not_compared(self) -> None:
        count = {"kind": "EventsNode", "event": "signed_up", "math": "total"}
        alert = self._alert_on(
            {**_trends_query("day"), "series": [count, {**count, "event": "other"}]},
            {"type": "TrendsAlertConfig", "series_index": 1},
            detector=None,
            calculation_interval="daily",
        )

        _, properties = self._shadowed_check(alert)

        assert (properties["outcome"], properties["reason"]) == ("unavailable", "multiple_series")
        assert self._jobs() == 0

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
            patch(f"{_SHADOW}.precomputed_series_values", side_effect=cancelled),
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
                compare_series_values_shadow(
                    alert,
                    TrendsQuery.model_validate(_trends_query("day")),
                    None,
                    InsightResult(result=live, last_refresh=None, cache_key=None, is_cached=is_cached, timezone=None),
                    alert_kind="threshold",
                )
            deferred = [comparison.deferred(live_duration_ms=_LIVE_DURATION_MS) for comparison in requested]

        assert deferred == [None]
        [properties] = _shadow_events(capture)
        assert (properties["outcome"], properties["reason"]) == ("unavailable", "no_live_result")
        assert properties["live_cached"] is is_cached
        assert self._jobs() == 0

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
            patch(f"{_SHADOW}.posthoganalytics.feature_enabled", **flag),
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
            patch(f"{_SHADOW}.posthoganalytics.feature_enabled", return_value=enrolled),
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
                f"{_SHADOW}.posthoganalytics.feature_enabled",
                side_effect=CancelledError() if cancelled_in == "feature_enabled" else None,
                return_value=True,
            ),
            patch(f"{_SHADOW}.posthoganalytics.capture", side_effect=cancel_on_shadow_event),
            self.assertRaises(CancelledError),
        ):
            _platform_check(alert)


class TestServedFeatures(SimpleTestCase):
    @parameterized.expand(
        [
            ("listed", ["event_name"], frozenset({SeriesValuesFeature.EVENT_NAME})),
            ("missing", None, frozenset()),
            ("not_a_list", {"event_name": True}, frozenset()),
            ("unknown_kind", ["event_name", "event_names"], frozenset()),
        ]
    )
    def test_only_a_readable_payload_serves(
        self, _name: str, payload: object, served: frozenset[SeriesValuesFeature]
    ) -> None:
        team = Team(id=1, uuid=uuid4(), organization_id=uuid4())
        flag = FeatureFlagResult.from_value_and_payload(SERIES_VALUES_SERVE_FLAG, True, payload)

        with patch(f"{_SHADOW}.posthoganalytics.get_feature_flag_result", return_value=flag):
            assert _served_features(team) == served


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
        precomputed = PrecomputedSeriesValues(values={datetime(2024, 1, 13): 5, datetime(2024, 1, 14): stored})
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
            ("query_not_served", SeriesValuesUnavailable(reason=SeriesValuesBlocker.BREAKDOWN), "breakdown", 0),
            (
                "no_shared_day",
                PrecomputedSeriesValues(values={datetime(2024, 1, 10): 5, datetime(2024, 1, 11): 5}),
                "no_overlapping_buckets",
                2,
            ),
        ]
    )
    def test_a_comparison_of_no_bucket_is_unavailable_not_a_match(
        self,
        _name: str,
        precomputed: PrecomputedSeriesValues | SeriesValuesUnavailable,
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
