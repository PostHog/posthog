from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin

from django.core.cache import cache

from parameterized import parameterized
from pydantic import TypeAdapter

from posthog.paging import PageRequest

from products.ai_observability.backend.facade import api, diagnostics
from products.ai_observability.backend.facade.diagnostics_contracts import (
    ErrorFirstSeen,
    ErrorFirstSeenList,
    ErrorListCounts,
    ErrorNewCount,
    ErrorTrend,
    ToolFailureState,
    ToolListCounts,
)
from products.ai_observability.backend.logic.diagnostics.entity_keys import entity_key
from products.ai_observability.backend.logic.traces.lookback import LOOKBACK
from products.ai_observability.backend.logic.traces.trace_metrics import NO_TRACES, bucket_size_for, zoned_selection
from products.ai_observability.backend.logic.traces.trace_metrics_queries import TraceMetricsRows
from products.ai_observability.backend.logic.traces.trace_metrics_store import metrics_cache_key
from products.ai_observability.backend.logic.traces.trace_selection import TraceSelection, TraceWindow

from .logic.diagnostics.test_error_group_queries import DAY, PERSON_A, _flagged
from .logic.diagnostics.test_tool_group_queries import _generation, _repeated
from .logic.traces.test_trace_selection_queries import at, seed, to_selection

TIMED_OUT = "Request timed out after <n> ms"
SCHEMA_REJECTED = "Tool schema rejected by provider"
REFUSED = "Upstream refused the request"
FETCH_PAGE = "fetch_page"
LOOKUP = "lookup"


def _bucket(hour: int) -> datetime:
    # The team's zone is UTC+05:30, so its hours start at half past in UTC.
    return datetime(2026, 9, 1, 9, 30, tzinfo=UTC) + timedelta(hours=hour)


class TestErrorsFacade(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.team.timezone = "Asia/Kolkata"
        self.team.save()
        # A UTC window, so the facade must move it to the project's zone to start buckets at local hours.
        self.selection = TraceSelection(window=TraceWindow(start=at(0), end=at(120)))

    def _seed_rising_and_new(self) -> None:
        seed(
            self.team,
            [
                *(
                    _flagged(TIMED_OUT, minute, f"timeout-{index}", person_id=PERSON_A)
                    for index, minute in enumerate(range(15, 111, 8))
                ),
                *(
                    _flagged(TIMED_OUT, minute, f"timeout-before-{index}", person_id=PERSON_A)
                    for index, minute in enumerate((-100, -90, -80, -70, -20))
                ),
                *(
                    _flagged(
                        SCHEMA_REJECTED,
                        minute,
                        f"schema-{minute}",
                        person_id=PERSON_A,
                        properties={"$ai_model": "gpt-4.1-mini"},
                    )
                    for minute in (10, 70)
                ),
            ],
        )

    def _list(self, *, offset: int = 0, order: diagnostics.ErrorOrder | None = None) -> diagnostics.ErrorPage:
        return diagnostics.load_error_list(
            self.team,
            self.user,
            self.selection,
            search=None,
            view=None,
            order=order,
            page=PageRequest(limit=50, offset=offset),
        )()

    @parameterized.expand(
        [
            ("asked_for_none", None, diagnostics.ErrorOrder.OCCURRENCES, [TIMED_OUT, SCHEMA_REJECTED]),
            (
                "asked_for_change",
                diagnostics.ErrorOrder.CHANGE,
                diagnostics.ErrorOrder.CHANGE,
                [SCHEMA_REJECTED, TIMED_OUT],
            ),
        ]
    )
    def test_list_reports_the_order_it_applied(
        self, _name: str, order: diagnostics.ErrorOrder | None, applied: diagnostics.ErrorOrder, messages: list[str]
    ) -> None:
        self._seed_rising_and_new()

        page = self._list(order=order)

        assert (page.order, [item.message for item in page.page.results]) == (applied, messages)

    def test_list_builds_a_page_of_error_groups_with_counts_and_buckets_in_the_project_zone(self) -> None:
        self._seed_rising_and_new()

        page = self._list()

        assert page.page.count == 2
        assert [item.message for item in page.page.results] == [TIMED_OUT, SCHEMA_REJECTED]
        rising, new = page.page.results
        assert (rising.change_label, rising.change_tone, rising.trend) == ("+140%", "bad", ErrorTrend.INCREASING)
        assert new.model_dump(by_alias=True) == {
            "key": entity_key(SCHEMA_REJECTED),
            "message": SCHEMA_REJECTED,
            "occurrences": 2,
            "changeLabel": "was 0",
            "changeTone": "neutral",
            "trend": "steady",
            "traces": 2,
            "users": 1,
            "models": ["gpt-4.1-mini"],
            "lastSeen": at(70),
            "series": [1, 1, 0],
        }
        assert page.counts == ErrorListCounts(total=2, increasing=1, decreasing=0, max_occurrences=12)
        assert page.bucket_starts == [_bucket(0), _bucket(1), _bucket(2)]
        assert page.last_bucket_partial is True
        assert page.nothing_captured is False

    @parameterized.expand(
        [
            ("ends_inside_the_last_bucket", at(150), True),
            ("ends_on_the_last_microsecond_of_the_last_bucket", _bucket(3) - timedelta(microseconds=1), False),
        ]
    )
    def test_list_flags_whether_the_last_bucket_is_partial(self, _name: str, end: datetime, expected: bool) -> None:
        self.selection = TraceSelection(window=TraceWindow(start=at(0), end=end))

        assert self._list().last_bucket_partial is expected

    @parameterized.expand([("first_page", 0, True), ("later_page", 50, False)])
    def test_nothing_captured_when_the_only_error_is_past_the_lookback(
        self, _name: str, offset: int, expected: bool
    ) -> None:
        seed(self.team, [_flagged(REFUSED, -40 * DAY, "refused")])

        page = self._list(offset=offset)

        assert (page.page.count, page.nothing_captured) == (0, expected)

    def test_get_error_builds_the_list_item_with_both_periods_series(self) -> None:
        self._seed_rising_and_new()

        detail = diagnostics.get_error(self.team, self.user, self.selection, entity_key(TIMED_OUT))()

        assert detail.item == self._list().page.results[0]
        assert detail.item.series == [2, 8, 2]
        assert detail.bucket_starts == [_bucket(0), _bucket(1), _bucket(2)]
        assert detail.last_bucket_partial is True
        assert detail.previous_series == [1, 3, 1]

    def test_get_error_keeps_every_previous_occurrence_on_the_range_buckets(self) -> None:
        # From 06:00 for two and a half days in the project's zone, so the previous period starts at 18:00 and spans one
        # more day than the range. Each previous occurrence lands on the range's bucket a period later.
        start = 870
        seed(
            self.team,
            [
                _flagged(TIMED_OUT, start + 30, "in-range"),
                _flagged(TIMED_OUT, start - 50 * 60, "previous-second-day"),
                _flagged(TIMED_OUT, start - 60, "previous-extra-day"),
            ],
        )
        selection = TraceSelection(window=TraceWindow(start=at(start), end=at(start + 3600)))

        detail = diagnostics.get_error(self.team, self.user, selection, entity_key(TIMED_OUT))()

        assert (len(detail.bucket_starts), detail.previous_series) == (3, [1, 0, 1])
        assert detail.item.change_label == "−50%"

    @parameterized.expand(
        [
            ("a property filter matched on another event", {}, {}, 2),
            ("the test account filters", {"deployment": "staging"}, {"filter_test_accounts": True}, 1),
            ("the support rule", {"ai_support_impersonated": True}, {}, 1),
            ("a group scope", {}, {"group": {"key": "acme", "type_index": 0}}, 1),
        ]
    )
    def test_an_errors_traces_is_the_total_of_the_traces_list_scoped_to_it(
        self, _name: str, excluded: dict[str, Any], rules: dict[str, Any], traces: int
    ) -> None:
        self.team.test_account_filters = [
            {"key": "deployment", "value": ["staging"], "operator": "is_not", "type": "event"}
        ]
        self.team.save()
        gpt_a, gpt_b = {"$ai_model": "gpt-a"}, {"$ai_model": "gpt-b"}
        in_group = {"$group_0": "acme"}
        seed(
            self.team,
            [
                _flagged(TIMED_OUT, 10, "matching", properties={**gpt_b, **in_group}),
                # The error is on model A, and the trace's only model B event is one the rules can drop.
                _flagged(TIMED_OUT, 20, "model-b-elsewhere", properties=gpt_a),
                {
                    "event": "$ai_span",
                    "trace_id": "model-b-elsewhere",
                    "minutes": 21,
                    "properties": {**gpt_b, **in_group, **excluded},
                },
                _flagged(TIMED_OUT, 40, "filtered-out", properties=gpt_a),
            ],
        )
        selection = to_selection(
            self.team,
            {
                "date_from": 0,
                "date_to": 120,
                "properties": [{"key": "$ai_model", "value": "gpt-b", "operator": "exact", "type": "event"}],
                **rules,
            },
        )

        [row] = diagnostics.load_error_list(
            self.team,
            self.user,
            selection,
            search=None,
            view=None,
            order=diagnostics.ErrorOrder.OCCURRENCES,
            page=PageRequest(limit=50),
        )().page.results
        scoped = api.load_trace_list(
            self.team, self.user, replace(selection, error=row.message), cursor=None, limit=50
        )()

        assert scoped.counts is not None
        assert row.traces == scoped.counts.total == traces

    def test_an_errors_users_are_the_people_the_person_scope_finds_it_with(self) -> None:
        seed(
            self.team,
            [
                {
                    "event": "$ai_trace",
                    "trace_id": "root-by-a",
                    "minutes": 9,
                    "distinct_id": "user-a",
                    "person_id": PERSON_A,
                },
                _flagged(TIMED_OUT, 10, "root-by-a", distinct_id="root-by-a"),
            ],
        )

        [row] = self._list().page.results
        scoped = api.load_trace_list(
            self.team, self.user, replace(self.selection, error=row.message, person_id=PERSON_A), cursor=None, limit=50
        )()

        assert scoped.counts is not None
        assert row.users == scoped.counts.total == 1

    @parameterized.expand(
        [
            ("never_raised", entity_key("Never raised"), diagnostics.ErrorNotFoundError),
            ("malformed", "not a key!", diagnostics.MalformedEntityKeyError),
        ]
    )
    def test_get_error_refuses_a_key_with_no_group(self, _name: str, key: str, error: type[Exception]) -> None:
        self._seed_rising_and_new()

        with pytest.raises(error):
            diagnostics.get_error(self.team, self.user, self.selection, key)

    def test_new_count_counts_the_errors_first_seen_in_the_range(self) -> None:
        self._seed_rising_and_new()

        assert diagnostics.count_new_errors(self.team, self.user, self.selection, search=None) == ErrorNewCount(count=1)

    def test_first_seen_has_one_item_per_key_in_request_order_with_the_checked_date_and_newness(self) -> None:
        stale = "Stale cache entry"
        seed(
            self.team,
            [
                _flagged(stale, -int(LOOKBACK / timedelta(minutes=1)), "stale-before"),
                _flagged(stale, 5, "stale-now"),
                _flagged(SCHEMA_REJECTED, -5 * DAY, "schema-before"),
                _flagged(SCHEMA_REJECTED, 6, "schema-now"),
                _flagged(REFUSED, 0, "refused-now"),
            ],
        )
        keys = [entity_key(message) for message in (stale, SCHEMA_REJECTED, REFUSED, "Never raised")]

        first_seen = diagnostics.load_error_first_seen(self.team, self.user, self.selection, [*keys, keys[0]])

        assert first_seen == ErrorFirstSeenList(
            items=[
                ErrorFirstSeen(key=keys[0], first_seen=at(0) - LOOKBACK, is_new=False),
                ErrorFirstSeen(key=keys[1], first_seen=at(-5 * DAY), is_new=False),
                ErrorFirstSeen(key=keys[2], first_seen=at(0), is_new=True),
                ErrorFirstSeen(key=keys[3], first_seen=None, is_new=False),
            ],
            checked_from=(at(0) - LOOKBACK).astimezone(self.team.timezone_info).date(),
        )

    def test_first_seen_refuses_more_keys_than_the_limit(self) -> None:
        keys = [entity_key(f"Error {index}") for index in range(diagnostics.ERROR_FIRST_SEEN_MAX_KEYS + 1)]

        with pytest.raises(diagnostics.ErrorFirstSeenTooManyKeysError):
            diagnostics.load_error_first_seen(self.team, self.user, self.selection, keys)


class TestToolsFacade(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.team.timezone = "Asia/Kolkata"
        self.team.save()
        self.selection = TraceSelection(window=TraceWindow(start=at(0), end=at(120)))

    def _seed_captured_and_not_captured(self) -> None:
        seed(
            self.team,
            [
                _generation(10, "fetch-0", called=FETCH_PAGE),
                _generation(11, "fetch-0", results=_repeated(FETCH_PAGE, 20), errors=FETCH_PAGE),
                _generation(20, "fetch-1", called=FETCH_PAGE),
                _generation(30, "fetch-2", called=f"{FETCH_PAGE},{LOOKUP}"),
                _generation(-100, "fetch-before", called=FETCH_PAGE),
                _generation(-90, "fetch-before", called=FETCH_PAGE),
                _generation(80, "lookup-0", called=LOOKUP),
                _generation(50, "no-tools-0"),
            ],
        )

    def _list(self, *, offset: int = 0, order: diagnostics.ToolOrder | None = None) -> diagnostics.ToolPage:
        return diagnostics.load_tool_list(
            self.team,
            self.user,
            self.selection,
            search=None,
            view=None,
            order=order,
            page=PageRequest(limit=50, offset=offset),
        )()

    @parameterized.expand(
        [
            ("asked_for_none", None, diagnostics.ToolOrder.CALLS, [FETCH_PAGE, LOOKUP]),
            ("asked_for_change", diagnostics.ToolOrder.CHANGE, diagnostics.ToolOrder.CHANGE, [LOOKUP, FETCH_PAGE]),
        ]
    )
    def test_list_reports_the_order_it_applied(
        self, _name: str, order: diagnostics.ToolOrder | None, applied: diagnostics.ToolOrder, names: list[str]
    ) -> None:
        self._seed_captured_and_not_captured()

        page = self._list(order=order)

        assert (page.order, [item.name for item in page.page.results]) == (applied, names)

    def test_list_builds_a_page_of_tools_with_failure_states(self) -> None:
        self._seed_captured_and_not_captured()

        page = self._list()

        assert page.page.count == 2
        captured, not_captured = page.page.results
        assert (
            captured.name,
            captured.change_label,
            captured.failure_rate,
            captured.failures,
            captured.failure_state,
            captured.is_failing,
            captured.only_tool_share,
        ) == (FETCH_PAGE, "+50%", 0.05, 1, ToolFailureState.CAPTURED, True, 2 / 3)
        assert not_captured.model_dump(by_alias=True) == {
            "key": entity_key(LOOKUP),
            "name": LOOKUP,
            "calls": 2,
            "changeLabel": "was 0",
            "changeTone": "neutral",
            "traces": 2,
            "failureRate": None,
            "failures": None,
            "failureState": "not_captured",
            "isFailing": False,
            "onlyToolShare": 0.5,
            "lastSeen": at(80),
            "series": [0, 2, 0],
        }
        assert page.counts == ToolListCounts(total=2, failing=1, max_calls=3)
        assert page.bucket_starts == [_bucket(0), _bucket(1), _bucket(2)]
        assert page.last_bucket_partial is True
        assert page.nothing_captured is False

    def _trace_shares(self, *names: str) -> list[float]:
        keys = [entity_key(name) for name in names]
        shares = diagnostics.load_tool_trace_shares(self.team, self.user, self.selection, keys)
        assert [item.key for item in shares.items] == keys
        return [item.trace_share for item in shares.items]

    def _cache_trace_metrics(self, entry: TraceMetricsRows | str) -> None:
        zoned = zoned_selection(self.selection, self.team.timezone_info)
        key = metrics_cache_key(self.team, self.user, zoned, bucket_size_for(zoned.window))
        cache.set(key, TypeAdapter(TraceMetricsRows | str).dump_json(entry))

    def test_trace_shares_divide_each_tools_traces_by_the_ranges(self) -> None:
        self._seed_captured_and_not_captured()

        assert self._trace_shares(FETCH_PAGE, LOOKUP, "never_called") == [0.6, 0.4, 0.0]

    def test_trace_shares_divide_by_the_cached_trace_count(self) -> None:
        self._seed_captured_and_not_captured()
        self._cache_trace_metrics(
            TraceMetricsRows(current=replace(NO_TRACES, traces=10), previous=NO_TRACES, buckets={})
        )

        assert self._trace_shares(FETCH_PAGE, LOOKUP) == [0.3, 0.2]

    def test_a_range_too_heavy_for_the_metrics_still_gets_its_trace_shares(self) -> None:
        self._seed_captured_and_not_captured()
        self._cache_trace_metrics("too_heavy")

        assert self._trace_shares(FETCH_PAGE, LOOKUP) == [0.6, 0.4]

    def test_trace_shares_reuse_the_trace_count_they_cached_and_count_each_tool_afresh(self) -> None:
        self._seed_captured_and_not_captured()
        assert self._trace_shares(FETCH_PAGE) == [0.6]

        # A second seed restarts the event ids, so another distinct id keeps this event from replacing the first one.
        seed(self.team, [{**_generation(40, "fetch-3", called=FETCH_PAGE), "distinct_id": "distinct-2"}])

        assert self._trace_shares(FETCH_PAGE) == [0.8]

    def test_trace_shares_hold_a_trace_only_by_the_events_the_traces_list_keeps(self) -> None:
        self.team.test_account_filters = [
            {"key": "deployment", "value": ["staging"], "operator": "is_not", "type": "event"}
        ]
        self.team.save()
        self.selection = replace(self.selection, filter_test_accounts=True)
        seed(
            self.team,
            [
                _generation(-5, "staging-in-range", called=FETCH_PAGE),
                {
                    "event": "$ai_span",
                    "trace_id": "staging-in-range",
                    "minutes": 10,
                    "properties": {"deployment": "staging"},
                },
                _generation(20, "fetch-0", called=FETCH_PAGE),
                _generation(30, "no-tools-0"),
            ],
        )

        assert self._trace_shares(FETCH_PAGE) == [0.5]

    @parameterized.expand(
        [
            ("a property filter matched on another event", {}, {}, 2),
            ("the test account filters", {"deployment": "staging"}, {"filter_test_accounts": True}, 1),
            ("the support rule", {"ai_support_impersonated": True}, {}, 1),
            ("a group scope", {}, {"group": {"key": "acme", "type_index": 0}}, 1),
            ("a name after a tab", {}, {}, 2),
        ]
    )
    def test_a_tools_traces_is_the_total_of_the_traces_list_scoped_to_it(
        self, name: str, excluded: dict[str, Any], rules: dict[str, Any], traces: int
    ) -> None:
        self.team.test_account_filters = [
            {"key": "deployment", "value": ["staging"], "operator": "is_not", "type": "event"}
        ]
        self.team.save()
        tool = "\tfetch_page" if name == "a name after a tab" else FETCH_PAGE

        def call(minute: int, trace_id: str, properties: dict[str, Any]) -> dict[str, Any]:
            event = _generation(minute, trace_id, called=f"search,{tool}")
            return {**event, "properties": {**event["properties"], **properties}}

        gpt_a, gpt_b = {"$ai_model": "gpt-a"}, {"$ai_model": "gpt-b"}
        in_group = {"$group_0": "acme"}
        seed(
            self.team,
            [
                call(10, "matching", {**gpt_b, **in_group}),
                # The call is on model A, and the trace's only model B event is one the rules can drop.
                call(20, "model-b-elsewhere", gpt_a),
                {
                    "event": "$ai_span",
                    "trace_id": "model-b-elsewhere",
                    "minutes": 21,
                    "properties": {**gpt_b, **in_group, **excluded},
                },
                call(40, "filtered-out", gpt_a),
                # With a tab in the name, a trace calling the name without it calls another tool.
                *(
                    [
                        _generation(50, "without-the-tab", called=f" {FETCH_PAGE} ")
                        | {"properties": {"$ai_tools_called": f" {FETCH_PAGE} ", **gpt_b}}
                    ]
                    if tool != FETCH_PAGE
                    else []
                ),
            ],
        )
        selection = to_selection(
            self.team,
            {
                "date_from": 0,
                "date_to": 120,
                "properties": [{"key": "$ai_model", "value": "gpt-b", "operator": "exact", "type": "event"}],
                **rules,
            },
        )

        rows = diagnostics.load_tool_list(
            self.team,
            self.user,
            selection,
            search=None,
            view=None,
            order=diagnostics.ToolOrder.CALLS,
            page=PageRequest(limit=50),
        )().page.results
        [row] = [row for row in rows if row.name == tool]
        scoped = api.load_trace_list(self.team, self.user, replace(selection, tool=row.name), cursor=None, limit=50)()

        assert scoped.counts is not None
        assert row.traces == scoped.counts.total == traces

    @parameterized.expand([("called_in_the_lookback", -5 * DAY, False), ("called_past_the_lookback", -40 * DAY, True)])
    def test_nothing_captured_only_when_no_tool_was_called_since_the_lookback_start(
        self, _name: str, minute: int, expected: bool
    ) -> None:
        seed(self.team, [_generation(minute, "lookup-before", called=LOOKUP)])

        page = self._list()

        assert (page.page.count, page.nothing_captured) == (0, expected)

    def test_get_tool_builds_the_list_item_with_both_periods_series(self) -> None:
        self._seed_captured_and_not_captured()

        detail = diagnostics.get_tool(self.team, self.user, self.selection, entity_key(FETCH_PAGE))()

        assert detail.item == self._list().page.results[0]
        assert detail.item.series == [2, 1, 0]
        assert detail.bucket_starts == [_bucket(0), _bucket(1), _bucket(2)]
        assert detail.last_bucket_partial is True
        assert detail.previous_series == [1, 1, 0]

    @parameterized.expand(
        [
            ("never_called", entity_key("never_called"), diagnostics.ToolNotFoundError),
            ("malformed", "not a key!", diagnostics.MalformedEntityKeyError),
        ]
    )
    def test_get_tool_refuses_a_key_with_no_tool(self, _name: str, key: str, error: type[Exception]) -> None:
        self._seed_captured_and_not_captured()

        with pytest.raises(error):
            diagnostics.get_tool(self.team, self.user, self.selection, key)


_LOADERS: list[tuple[str, Callable[..., Any]]] = [
    (
        "list",
        lambda team, user, selection: diagnostics.load_error_list(
            team,
            user,
            selection,
            search=None,
            view=None,
            order=diagnostics.ErrorOrder.OCCURRENCES,
            page=PageRequest(limit=50),
        ),
    ),
    ("detail", lambda team, user, selection: diagnostics.get_error(team, user, selection, entity_key("E"))),
    ("new_count", lambda team, user, selection: diagnostics.count_new_errors(team, user, selection, search=None)),
    (
        "first_seen",
        lambda team, user, selection: diagnostics.load_error_first_seen(team, user, selection, [entity_key("E")]),
    ),
    (
        "tool_list",
        lambda team, user, selection: diagnostics.load_tool_list(
            team,
            user,
            selection,
            search=None,
            view=None,
            order=diagnostics.ToolOrder.CALLS,
            page=PageRequest(limit=50),
        ),
    ),
    ("tool_detail", lambda team, user, selection: diagnostics.get_tool(team, user, selection, entity_key("T"))),
    (
        "tool_trace_shares",
        lambda team, user, selection: diagnostics.load_tool_trace_shares(team, user, selection, [entity_key("T")]),
    ),
]
_REFUSED_WINDOWS: list[tuple[str, TraceWindow, type[Exception]]] = [
    (
        "too_many_buckets",
        TraceWindow(start=datetime(1900, 1, 1, tzinfo=UTC), end=datetime(2026, 9, 1, tzinfo=UTC)),
        diagnostics.DiagnosticsRangeTooLongError,
    ),
    (
        "lookback_before_the_first_date",
        TraceWindow(start=datetime(1, 1, 20, tzinfo=UTC), end=datetime(1, 1, 21, tzinfo=UTC)),
        diagnostics.InvalidTraceWindowError,
    ),
]


class TestDiagnosticsFacadeRefusals(BaseTest):
    @parameterized.expand(
        [
            (f"{loader_name}_{window_name}", load, window, error)
            for loader_name, load in _LOADERS
            for window_name, window, error in _REFUSED_WINDOWS
        ]
    )
    def test_refuses_a_window_it_cannot_read_before_reading(
        self, _name: str, load: Callable[..., Any], window: TraceWindow, error: type[Exception]
    ) -> None:
        with pytest.raises(error):
            load(self.team, self.user, TraceSelection(window=window))
