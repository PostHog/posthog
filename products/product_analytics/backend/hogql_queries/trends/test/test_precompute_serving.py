import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime
from typing import Any

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import patch

from django.db import OperationalError
from django.test import SimpleTestCase, override_settings

from clickhouse_driver.errors import ServerException
from parameterized import parameterized
from posthoganalytics.types import FeatureFlagResult

from posthog.schema import (
    CachedTrendsQueryResponse,
    ChartDisplayType,
    DateRange,
    EventPropertyFilter,
    EventsNode,
    HogQLPropertyFilter,
    HogQLQueryModifiers,
    IntervalType,
    PropertyOperator,
    TrendsFilter,
    TrendsQuery,
)

from posthog.clickhouse.client import sync_execute
from posthog.errors import CHQueryErrorQueryWasCancelled
from posthog.exceptions import QueryRanConcurrently
from posthog.hogql_queries.query_runner import ExecutionMode

from products.analytics_platform.backend.models.preaggregation_job import PreaggregationJob
from products.event_definitions.backend.facade.enums import PropertyType
from products.event_definitions.backend.facade.testing import create_property_definition, set_property_type
from products.product_analytics.backend.facade.contracts import (
    PrecomputeAsServed,
    PrecomputeBlocker as Blocker,
    PrecomputedValues,
)
from products.product_analytics.backend.hogql_queries.trends.precompute.serving import (
    PRECOMPUTE_SERVE_FLAG,
    PROPOSED_SETTLED_HOURS,
    _outcome,
    calculate_with_precompute,
    compared_precomputed_values,
)
from products.product_analytics.backend.hogql_queries.trends.precompute.trends_counts import precomputed_values
from products.product_analytics.backend.hogql_queries.trends.trends_query_runner import TrendsQueryRunner

_NOW = "2024-01-15T12:00:00Z"
_REWRITE = "products.product_analytics.backend.hogql_queries.trends.precompute.trends_counts"
_SERVING = "products.product_analytics.backend.hogql_queries.trends.precompute.serving"

_PRO = EventPropertyFilter(key="plan", value="pro", operator=PropertyOperator.EXACT)
_COUNT = EventsNode(event="signed_up", math="total")
_EVENT_NAME = {"kinds": ["event_name"], "settled_hours": 1}
_BOTH_KINDS = {"kinds": ["event_name", "event_property_filters"], "settled_hours": 1}
_FILTERS_ONLY = {"kinds": ["event_property_filters"], "settled_hours": 1}
_SETTLED_AFTER_A_DAY = {"kinds": ["event_name"], "settled_hours": 24}


def _query(**overrides: Any) -> TrendsQuery:
    fields: dict[str, Any] = {
        "series": [_COUNT],
        "dateRange": DateRange(date_from="-7d"),
        "interval": IntervalType.DAY,
        **overrides,
    }
    return TrendsQuery(**fields)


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


@override_settings(IN_UNIT_TESTING=True)
@time_machine.travel(_NOW, tick=False)
class TestPrecomputeServing(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        PreaggregationJob.objects.filter(team_id=self.team.pk).delete()
        sync_execute("SYSTEM STOP TTL MERGES sharded_series_values_preaggregated")
        self.addCleanup(sync_execute, "SYSTEM START TTL MERGES sharded_series_values_preaggregated")
        for timestamp, plan in (
            ("2024-01-13T05:00:00Z", "pro"),
            ("2024-01-14T07:00:00Z", "pro"),
            ("2024-01-14T08:00:00Z", "free"),
            ("2024-01-15T09:00:00Z", "pro"),
        ):
            _create_event(
                team=self.team, event="signed_up", distinct_id="p1", timestamp=timestamp, properties={"plan": plan}
            )
        flush_persons_and_events()

    @contextmanager
    def _flags(self, payload: object, *, shadow: bool = True) -> Iterator[None]:
        serve = FeatureFlagResult.from_value_and_payload(PRECOMPUTE_SERVE_FLAG, "trusted", payload)
        with (
            patch(f"{_SERVING}.posthoganalytics.feature_enabled", return_value=shadow),
            patch(f"{_SERVING}.posthoganalytics.get_feature_flag_result", return_value=serve),
        ):
            yield

    def _run(
        self, query: TrendsQuery, mode: ExecutionMode = ExecutionMode.CALCULATE_BLOCKING_ALWAYS
    ) -> CachedTrendsQueryResponse:
        response = TrendsQueryRunner(team=self.team, query=query).run(execution_mode=mode)
        assert isinstance(response, CachedTrendsQueryResponse)
        return response

    def _store(self, query: TrendsQuery) -> None:
        precomputed_values(TrendsQueryRunner(team=self.team, query=query))

    def _jobs(self) -> int:
        return PreaggregationJob.objects.filter(team_id=self.team.pk).count()

    @parameterized.expand(
        [
            ("trusted_kind", _EVENT_NAME, {}, True, True, "served", None),
            ("filter_kind_not_trusted", _EVENT_NAME, {"properties": [_PRO]}, True, True, "shadow", Blocker.NOT_TRUSTED),
            ("both_kinds_trusted", _BOTH_KINDS, {"properties": [_PRO]}, True, True, "served", None),
            (
                "all_events_has_no_kind",
                _EVENT_NAME,
                {"series": [EventsNode(event=None, math="total")]},
                True,
                True,
                "shadow",
                Blocker.NOT_TRUSTED,
            ),
            ("nothing_stored", _EVENT_NAME, {}, False, True, "shadow", Blocker.NOT_READY),
            ("nothing_stored_and_no_shadow", _EVENT_NAME, {}, False, False, "live", Blocker.NOT_READY),
            (
                "query_modifiers",
                _EVENT_NAME,
                {"modifiers": HogQLQueryModifiers(debug=True)},
                True,
                True,
                "shadow",
                Blocker.MODIFIERS,
            ),
            (
                "several_series",
                _EVENT_NAME,
                {"series": [_COUNT, EventsNode(event="other", math="total")]},
                False,
                True,
                "live",
                Blocker.MULTIPLE_SERIES,
            ),
            ("no_payload", None, {}, True, True, "shadow", None),
            (
                "unknown_kind",
                {"kinds": ["event_name", "event_names"], "settled_hours": 1},
                {},
                True,
                True,
                "shadow",
                None,
            ),
            ("no_settled_hours", {"kinds": ["event_name"]}, {}, True, True, "shadow", None),
            ("newest_day_built_too_soon", _SETTLED_AFTER_A_DAY, {}, True, True, "served", Blocker.NOT_SETTLED),
            (
                "every_day_built_too_soon",
                {"kinds": ["event_name"], "settled_hours": 1000},
                {},
                True,
                True,
                "shadow",
                Blocker.NOT_SETTLED,
            ),
            ("no_kinds_and_no_shadow", None, {}, True, False, "live", None),
            ("caller_that_may_not_be_served", _EVENT_NAME, {}, True, True, "shadow", None, False),
        ]
    )
    def test_a_query_reads_stored_values_only_when_its_kinds_are_trusted_and_stored(
        self,
        _name: str,
        payload: object,
        overrides: dict[str, Any],
        stored: bool,
        shadow: bool,
        mode: str,
        reason: Blocker | None,
        may_serve: bool = True,
    ) -> None:
        query = _query(**overrides)
        if stored:
            self._store(query)
        jobs = self._jobs()
        live = self._run(query)

        with self._flags(payload, shadow=shadow), self.capture_select_queries() as selects:
            result, outcome = calculate_with_precompute(self.team, query, lambda: self._run(query), may_serve=may_serve)

        assert (outcome.mode, outcome.reason) == (mode, reason)
        assert json.dumps(result.results, default=str) == json.dumps(live.results, default=str)
        assert any("series_values_preaggregated" in select for select in selects) is (mode == "served")
        assert self._jobs() == jobs

    @parameterized.expand(
        [
            ("proposed_settling_without_a_serve_flag", None, True, (PROPOSED_SETTLED_HOURS, "2024-01-14", None)),
            ("settling_of_the_serve_flag", _SETTLED_AFTER_A_DAY, True, (24, "2024-01-13", None)),
            ("nothing_stored_before_the_read", None, False, (PROPOSED_SETTLED_HOURS, None, None)),
            (
                "day_that_the_stored_hours_end_inside",
                None,
                True,
                (PROPOSED_SETTLED_HOURS, "2024-01-14", "2024-01-15"),
                "Asia/Tokyo",
            ),
            (
                "day_that_the_stored_hours_end_inside_behind_utc",
                None,
                True,
                (PROPOSED_SETTLED_HOURS, "2024-01-13", "2024-01-14"),
                "America/New_York",
            ),
            (
                "kind_the_serve_flag_does_not_trust_yet",
                _SETTLED_AFTER_A_DAY,
                True,
                (24, "2024-01-13", None),
                "UTC",
                {"properties": [_PRO]},
            ),
            (
                "all_events_has_no_kind",
                None,
                True,
                (PROPOSED_SETTLED_HOURS, None, None),
                "UTC",
                {"series": [EventsNode(event=None, math="total")]},
            ),
            ("query_modifiers", None, True, None, "UTC", {"modifiers": HogQLQueryModifiers(debug=True)}),
            (
                "cumulative_values",
                None,
                True,
                None,
                "UTC",
                {"trendsFilter": TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE)},
            ),
            ("smoothed_values", None, True, None, "UTC", {"trendsFilter": TrendsFilter(smoothingIntervals=3)}),
        ]
    )
    def test_a_comparison_learns_which_buckets_a_served_query_would_have_read(
        self,
        _name: str,
        payload: object,
        stored: bool,
        as_served: tuple[float, str | None, str | None] | None,
        timezone: str = "UTC",
        overrides: dict[str, Any] | None = None,
    ) -> None:
        self.team.timezone = timezone
        self.team.save()
        query = _query(**(overrides or {}))
        if stored:
            self._store(query)

        with self._flags(payload):
            precomputed = compared_precomputed_values(TrendsQueryRunner(team=self.team, query=query))

        assert isinstance(precomputed, PrecomputedValues)
        if as_served is None:
            assert precomputed.as_served is None
            return
        settled_hours, last_stored, split = as_served
        assert precomputed.as_served == PrecomputeAsServed(
            settled_hours=settled_hours,
            stored_buckets=frozenset(
                bucket for bucket in precomputed.values if last_stored and bucket <= datetime.fromisoformat(last_stored)
            ),
            split_bucket=datetime.fromisoformat(split) if split else None,
        )
        assert bool(precomputed.as_served.stored_buckets) is bool(last_stored)

    @parameterized.expand([("newest", -1), ("in_the_middle", 1)])
    def test_the_stored_days_before_a_day_that_is_not_stored_are_served(self, _name: str, missing: int) -> None:
        query = _query()
        self._store(query)
        stored = list(PreaggregationJob.objects.filter(team_id=self.team.pk).order_by("time_range_start"))
        assert len(stored) >= 3
        stored[missing].delete()
        jobs = self._jobs()
        live = self._run(query)

        with self._flags(_EVENT_NAME), self.capture_select_queries() as selects:
            result, outcome = calculate_with_precompute(self.team, query, lambda: self._run(query))

        assert (outcome.mode, outcome.reason) == ("served", Blocker.NOT_READY)
        assert json.dumps(result.results, default=str) == json.dumps(live.results, default=str)
        assert any("series_values_preaggregated" in select for select in selects)
        assert self._jobs() == jobs

    @parameterized.expand(
        [
            ("read_by_a_property_filter", EventPropertyFilter(key="plan", operator=PropertyOperator.IS_SET)),
            ("read_with_brackets_in_sql", HogQLPropertyFilter(key="isNotNull(properties['plan'])")),
        ]
    )
    def test_a_stored_count_is_not_read_after_a_filtered_property_changes_type(
        self, _name: str, property_filter: EventPropertyFilter | HogQLPropertyFilter
    ) -> None:
        query = _query(properties=[property_filter])
        create_property_definition(team_id=self.team.pk, name="plan", property_type=PropertyType.String)
        as_text = self._run(query)
        self._store(query)
        set_property_type(team_id=self.team.pk, name="plan", property_type=PropertyType.Numeric)
        as_number = self._run(query)

        with self._flags(_BOTH_KINDS):
            result, outcome = calculate_with_precompute(self.team, query, lambda: self._run(query))

        assert json.dumps(as_number.results, default=str) != json.dumps(as_text.results, default=str)
        assert (outcome.mode, outcome.reason) == ("shadow", Blocker.NOT_READY)
        assert json.dumps(result.results, default=str) == json.dumps(as_number.results, default=str)

    @parameterized.expand(
        [
            ("served", _EVENT_NAME, "served", None),
            ("partly_served", _SETTLED_AFTER_A_DAY, "served", Blocker.NOT_SETTLED),
            ("left_on_events", _FILTERS_ONLY, "shadow", Blocker.NOT_TRUSTED),
        ]
    )
    def test_a_result_from_the_serving_cache_keeps_its_outcome_and_stays_out_of_the_events_cache(
        self, _name: str, payload: object, mode: str, reason: Blocker | None
    ) -> None:
        query = _query()
        self._store(query)
        cached = ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE

        with self._flags(payload):
            first, first_outcome = calculate_with_precompute(self.team, query, lambda: self._run(query, cached))
            second, second_outcome = calculate_with_precompute(self.team, query, lambda: self._run(query, cached))
        on_events = self._run(query, cached)

        assert (first_outcome.mode, first_outcome.reason, first.is_cached) == (mode, reason, False)
        assert (second_outcome.mode, second_outcome.reason, second.is_cached) == (mode, reason, True)
        assert on_events.is_cached is False

    @parameterized.expand(
        [
            ("stored_read_fails", _EVENT_NAME, "series_values_preaggregated", ServerException("gone", code=60), True),
            (
                "a_stored_read_out_of_time_is_not_a_stop",
                _EVENT_NAME,
                "series_values_preaggregated",
                ServerException("slow", code=159),
                True,
            ),
            (
                "stored_read_refused_for_load",
                _EVENT_NAME,
                "series_values_preaggregated",
                ServerException("busy", code=202),
                False,
            ),
            (
                "stored_read_cancelled",
                _EVENT_NAME,
                "series_values_preaggregated",
                CHQueryErrorQueryWasCancelled("killed", code=394),
                False,
            ),
            (
                "events_read_that_serving_left_alone",
                _FILTERS_ONLY,
                "events",
                ServerException("gone", code=60),
                False,
            ),
        ]
    )
    def test_a_failed_read_runs_again_on_events_only_when_serving_changed_the_query(
        self, _name: str, payload: object, reading: str, error: Exception, runs_again: bool
    ) -> None:
        query = _query()
        self._store(query)
        live = self._run(query)

        with (
            self._flags(payload),
            _failing_queries(error, reading) as failed,
            nullcontext() if runs_again else self.assertRaises(type(error)),
        ):
            result, outcome = calculate_with_precompute(self.team, query, lambda: self._run(query))

        assert len(failed) == 1
        if runs_again:
            assert (outcome.mode, outcome.reason) == ("shadow", Blocker.SERVE_FAILED)
            assert json.dumps(result.results, default=str) == json.dumps(live.results, default=str)

    def test_a_rewrite_that_raises_runs_the_query_again_on_events(self) -> None:
        query = _query()
        live = self._run(query)

        with (
            self._flags(_EVENT_NAME),
            patch(f"{_REWRITE}.team_has_property_access_rules", side_effect=OperationalError("connection lost")),
        ):
            result, outcome = calculate_with_precompute(self.team, query, lambda: self._run(query))

        assert (outcome.mode, outcome.reason) == ("shadow", Blocker.SERVE_FAILED)
        assert json.dumps(result.results, default=str) == json.dumps(live.results, default=str)

    def test_a_cached_result_stored_without_its_outcome_is_not_compared(self) -> None:
        query = _query()
        self._store(query)
        cached = ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE

        with self._flags(_EVENT_NAME):
            with patch.object(TrendsQueryRunner, "_computed_run_event_properties", return_value={}):
                first, first_outcome = calculate_with_precompute(self.team, query, lambda: self._run(query, cached))
            second, second_outcome = calculate_with_precompute(self.team, query, lambda: self._run(query, cached))

        assert (first_outcome.mode, first.is_cached) == ("served", False)
        assert (second_outcome.mode, second_outcome.reason, second.is_cached) == ("live", Blocker.UNKNOWN_OUTCOME, True)
        assert json.dumps(second.results, default=str) == json.dumps(first.results, default=str)

    def test_a_cached_result_reports_the_calculation_that_filled_it_last(self) -> None:
        query = _query()
        cached = ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE

        with self._flags(_EVENT_NAME):
            _, on_events = calculate_with_precompute(self.team, query, lambda: self._run(query, cached))
            self._store(query)
            _, refreshed = calculate_with_precompute(self.team, query, lambda: self._run(query))
            hit, hit_outcome = calculate_with_precompute(self.team, query, lambda: self._run(query, cached))

        assert (on_events.mode, on_events.reason) == ("shadow", Blocker.NOT_READY)
        assert refreshed.mode == "served"
        assert (hit_outcome.mode, hit_outcome.reason, hit.is_cached) == ("served", None, True)

    def test_a_follower_whose_leader_left_nothing_to_share_does_not_run_again(self) -> None:
        runs: list[int] = []

        def calculate() -> CachedTrendsQueryResponse:
            runs.append(len(runs))
            raise QueryRanConcurrently()

        with self._flags(_EVENT_NAME), self.assertRaises(QueryRanConcurrently):
            calculate_with_precompute(self.team, _query(), calculate)

        assert runs == [0]

    @parameterized.expand(
        [
            ("an_open_breaker", "served_from_query_failure_cache"),
            ("a_leader_that_ran_the_same_query", "served_from_query_single_flight"),
        ]
    )
    def test_a_failure_replayed_from_the_served_query_runs_the_query_again_on_events(
        self, _name: str, replayed_from: str
    ) -> None:
        query = _query()
        live = self._run(query)
        replayed = ServerException("slow", code=159)
        setattr(replayed, replayed_from, True)
        runs = iter([replayed, live])

        def calculate() -> CachedTrendsQueryResponse:
            run = next(runs)
            if isinstance(run, Exception):
                raise run
            return run

        with self._flags(_EVENT_NAME):
            result, outcome = calculate_with_precompute(self.team, query, calculate)

        assert (outcome.mode, outcome.reason, result) == ("shadow", Blocker.SERVE_FAILED, live)


class TestPrecomputeStoredOutcome(SimpleTestCase):
    @parameterized.expand(
        [
            ("served", "served", "served", None),
            ("partly_served", "served:not_settled", "served", Blocker.NOT_SETTLED),
            ("on_events_with_a_reason", "not_ready", "shadow", Blocker.NOT_READY),
            ("on_events_without_a_reason", "", "shadow", None),
            ("nothing_stored", None, "live", Blocker.UNKNOWN_OUTCOME),
            ("a_reason_this_version_does_not_know", "served:made_up", "live", Blocker.UNKNOWN_OUTCOME),
            ("not_text", 3, "live", Blocker.UNKNOWN_OUTCOME),
        ]
    )
    def test_a_stored_outcome_reads_back_or_is_unknown(
        self, _name: str, stored: object, mode: str, reason: Blocker | None
    ) -> None:
        outcome = _outcome(stored, "shadow")

        assert (outcome.mode, outcome.reason) == (mode, reason)
