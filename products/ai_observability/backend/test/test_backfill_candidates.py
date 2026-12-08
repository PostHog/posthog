import uuid
import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import patch

from parameterized import parameterized

from posthog.hogql.query import execute_hogql_query

from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.hogql_queries.ai.ai_table_resolver import query_ai_events
from posthog.models.ai_events.test_util import bulk_create_ai_events

from products.ai_observability.backend.backfill_candidates import (
    MAX_CANDIDATE_ID_BYTES,
    UNIT_ID_COVERAGE_QUERY_TYPE,
    count_backfill_candidates,
    fetch_backfill_candidates,
)
from products.ai_observability.backend.models.evaluations import Evaluation

CANDIDATES_MODULE = "products.ai_observability.backend.backfill_candidates"

BASE = datetime(2026, 8, 1, 12, tzinfo=UTC)
WINDOW_START = BASE - timedelta(hours=1)
WINDOW_END = BASE + timedelta(days=1)
# A day of generations that carry no unit id, clear of the fixture's.
NO_UNIT_IDS_START = BASE + timedelta(days=10)
NO_UNIT_IDS_END = NO_UNIT_IDS_START + timedelta(days=1)


def _generation_uuid(index: int) -> str:
    return str(uuid.UUID(int=index))


def _write_generations(payloads: list[dict[str, Any]]) -> None:
    """Write generations the way ingestion does, to `events` and to `ai_events` alike.

    Units are discovered on `events` and heavy properties are read from `ai_events`, so a fixture
    that lands in only one table exercises neither path as production runs it.
    """
    bulk_create_ai_events(payloads)
    for payload in payloads:
        _create_event(
            team=payload["team"],
            event=payload["event"],
            distinct_id=payload["distinct_id"],
            timestamp=payload["timestamp"],
            event_uuid=payload["event_uuid"],
            properties=payload["properties"],
        )
    flush_persons_and_events()


class TestBackfillCandidates(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.evaluation = Evaluation.objects.create(
            team=self.team,
            name="e",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            output_config={},
            conditions=[],
        )
        # (label, trace, offset, model). One trace carries two generations, so trace and session
        # grouping collapses where the generation target does not.
        self.fixture = [
            ("g1", "t1", timedelta(0), "gpt-4o"),
            ("g2", "t1", timedelta(minutes=1), "gpt-4o"),
            ("g3", "t2", timedelta(hours=1), "gpt-4o-mini"),
            ("g4", "t3", timedelta(hours=2), "gpt-4o"),
        ]
        self.uuids = {label: _generation_uuid(index + 1) for index, (label, _, _, _) in enumerate(self.fixture)}
        _write_generations(
            [
                {
                    "event": "$ai_generation",
                    "distinct_id": f"d-{trace_id}",
                    "team": self.team,
                    "timestamp": BASE + offset,
                    "event_uuid": self.uuids[label],
                    "properties": {
                        "$ai_trace_id": trace_id,
                        "$ai_session_id": f"s-{trace_id}",
                        "$ai_model": model,
                        "$ai_input": "hello there",
                        "$session_id": f"web-{trace_id}",
                    },
                }
                for label, trace_id, offset, model in self.fixture
            ]
        )

    def _create_generations(self, *specs: tuple[int, str, timedelta]) -> None:
        _write_generations(
            [
                {
                    "event": "$ai_generation",
                    "distinct_id": f"d-{trace_id}",
                    "team": self.team,
                    "timestamp": BASE + offset,
                    "event_uuid": _generation_uuid(index),
                    "properties": {"$ai_trace_id": trace_id, "$ai_session_id": f"s-{trace_id}"},
                }
                for index, trace_id, offset in specs
            ]
        )

    def _create_generation_without_unit_ids(self) -> None:
        # Only the web `$session_id` is set: it is not the unit id, so a project that sends nothing else has no sessions.
        _write_generations(
            [
                {
                    "event": "$ai_generation",
                    "distinct_id": "d-web",
                    "team": self.team,
                    "timestamp": NO_UNIT_IDS_START,
                    "event_uuid": _generation_uuid(50),
                    "properties": {"$session_id": "web-only", "$ai_input": "hello there"},
                }
            ]
        )

    def _walk(self, *, limit: int, **overrides: Any) -> list[Any]:
        walked: list[Any] = []
        cursor_timestamp: datetime | None = None
        cursor_unit_id = ""
        while True:
            page = self._fetch(
                cursor_timestamp=cursor_timestamp, cursor_unit_id=cursor_unit_id, limit=limit, **overrides
            )
            walked.extend(page.candidates)
            if page.exhausted:
                break
            cursor_timestamp, cursor_unit_id = page.next_cursor_timestamp, page.next_cursor_unit_id
        return walked

    def _scope(self, **overrides: Any) -> Any:
        kwargs: dict[str, Any] = {
            "team": self.team,
            "evaluation_id": str(self.evaluation.id),
            "target": "trace",
            "settle_horizon": timedelta(0),
            "conditions": [],
            "window_start": WINDOW_START,
            "window_end": WINDOW_END,
            "rerun_existing": True,
        }
        kwargs.update(overrides)
        return count_backfill_candidates(**kwargs)

    def _count(self, **overrides: Any) -> int:
        return self._scope(**overrides).to_evaluate

    def _fetch(self, **overrides: Any) -> Any:
        kwargs: dict[str, Any] = {
            "team": self.team,
            "evaluation_id": str(self.evaluation.id),
            "target": "generation",
            "settle_horizon": timedelta(0),
            "conditions": [],
            "window_start": WINDOW_START,
            "window_end": WINDOW_END,
            "rerun_existing": True,
            "cursor_timestamp": None,
            "cursor_unit_id": "",
            "limit": 3,
        }
        kwargs.update(overrides)
        return fetch_backfill_candidates(**kwargs)

    @parameterized.expand([("generation", 4), ("trace", 3), ("session", 3)])
    def test_counts_every_unit_in_window_without_conditions(self, target: str, expected: int) -> None:
        assert self._count(target=target) == expected

    def test_window_bounds_exclude_units_outside_the_range(self) -> None:
        assert self._count(target="generation", window_end=BASE + timedelta(minutes=1)) == 1
        assert self._count(target="generation", window_start=BASE + timedelta(hours=1)) == 2

    @parameterized.expand(
        [
            (
                "event_property",
                {"key": "$ai_model", "value": "gpt-4o", "operator": "exact", "type": "event"},
                ["t1", "t3"],
            ),
            # `distinct_id` is an events column, so a select alias of the same name would capture it in WHERE.
            (
                "distinct_id_column",
                {"key": "distinct_id", "value": "d-t1", "operator": "exact", "type": "person"},
                ["t1"],
            ),
        ]
    )
    def test_property_condition_filters_units_and_full_rollout_keeps_them_all(
        self, _case: str, property_filter: dict[str, Any], expected: list[str]
    ) -> None:
        conditions = [{"properties": [property_filter], "rollout_percentage": 100}]
        assert self._count(target="trace", conditions=conditions) == len(expected)
        page = self._fetch(target="trace", conditions=conditions, limit=10)
        assert sorted(candidate.unit_id for candidate in page.candidates) == expected

    @parameterized.expand([("a tenth", 10), ("two fifths", 40), ("just under the first bucket", 8)])
    def test_sampling_picks_the_units_the_live_scheduler_would_pick(self, _case: str, rollout: int) -> None:
        # `checkRolloutPercentage` in the evaluation scheduler reads the first four bytes of the
        # key's md5 as a big-endian integer, modulo 10000. Sampling on any other hash would take a
        # share of the population disjoint from the live one, so a backfill over a window the live
        # path already covered would grade about twice the rollout the user set.
        def live_bucket(unit_id: str) -> int:
            return int(hashlib.md5(unit_id.encode()).hexdigest()[:8], 16) % 10000

        expected = sorted(trace for trace in ("t1", "t2", "t3") if live_bucket(trace) < rollout * 100)

        page = self._fetch(
            target="trace",
            conditions=[{"properties": [], "rollout_percentage": rollout}],
            limit=10,
        )

        assert sorted(candidate.unit_id for candidate in page.candidates) == expected

    def test_zero_rollout_matches_nothing_and_condition_sets_are_ored(self) -> None:
        conditions = [
            {
                "properties": [{"key": "$ai_model", "value": "gpt-4o", "operator": "exact", "type": "event"}],
                "rollout_percentage": 0,
            },
            {
                "properties": [{"key": "$ai_model", "value": "gpt-4o-mini", "operator": "exact", "type": "event"}],
                "rollout_percentage": 100,
            },
        ]
        assert self._count(target="trace", conditions=conditions) == 1

    @parameterized.expand(
        [
            ("trace", "trace", "trace_id", "t1", 2),
            ("generation", "generation", "generation_uuid", _generation_uuid(1), 3),
            ("session", "session", "session_id", "s-t1", 2),
            # Verdicts emitted before $ai_target_type existed are generation verdicts.
            ("generation_without_target_type", "generation", None, _generation_uuid(1), 3),
        ]
    )
    def test_already_evaluated_units_are_excluded_unless_rerun(
        self, _case: str, target: str, target_type: str | None, target_id: str, expected: int
    ) -> None:
        properties: dict[str, Any] = {"$ai_evaluation_id": str(self.evaluation.id), "$ai_target_id": target_id}
        if target_type is not None:
            properties["$ai_target_type"] = target_type
        _create_event(
            team=self.team,
            event="$ai_evaluation",
            distinct_id="d",
            timestamp=BASE + timedelta(minutes=5),
            properties=properties,
        )
        flush_persons_and_events()
        deduped = self._scope(target=target, rerun_existing=False)
        rerun = self._scope(target=target, rerun_existing=True)
        assert (deduped.to_evaluate, deduped.already_judged) == (expected, 1)
        assert (rerun.to_evaluate, rerun.already_judged) == (expected + 1, 1)

    @parameterized.expand(
        [
            # A later run can succeed for these, so the unit is still owed a verdict.
            ("unparsable_response", 4),
            ("output_limit_exceeded", 4),
            ("rate_limit_retries_exhausted", 4),
            # These skip the same way every run, so re-offering them would never produce a verdict.
            ("context_window_exceeded", 3),
            ("trace_errored", 3),
            ("content_filtered", 3),
        ]
    )
    def test_only_a_transient_skip_leaves_the_unit_a_candidate(self, skip_reason: str, expected: int) -> None:
        _create_event(
            team=self.team,
            event="$ai_evaluation",
            distinct_id="d",
            timestamp=BASE + timedelta(minutes=5),
            properties={
                "$ai_evaluation_id": str(self.evaluation.id),
                "$ai_target_id": _generation_uuid(1),
                "$ai_target_type": "generation_uuid",
                "$ai_evaluation_skipped": True,
                "$ai_evaluation_skip_reason": skip_reason,
            },
        )
        flush_persons_and_events()

        assert self._count(target="generation", rerun_existing=False) == expected

    @parameterized.expand(
        [
            # A generation is graded when it lands, so a verdict three days later belongs to
            # something else and the unit is still a candidate.
            ("a settle horizon this evaluation does not have", timedelta(0), 3),
            # A session evaluation can wait a week before it grades, so the same verdict is the
            # one this backfill would otherwise duplicate.
            ("the horizon a long session evaluation waits", timedelta(days=7), 2),
        ]
    )
    def test_a_verdict_is_deduped_when_the_evaluation_could_still_have_been_settling(
        self, _case: str, horizon: timedelta, expected: int
    ) -> None:
        _create_event(
            team=self.team,
            event="$ai_evaluation",
            distinct_id="d",
            timestamp=WINDOW_END + timedelta(days=3),
            properties={
                "$ai_evaluation_id": str(self.evaluation.id),
                "$ai_target_id": "t1",
                "$ai_target_type": "trace_id",
            },
        )
        flush_persons_and_events()

        assert self._count(target="trace", settle_horizon=horizon, rerun_existing=False) == expected

    def test_pages_descend_by_timestamp_then_id_and_report_exhaustion(self) -> None:
        page1 = self._fetch(limit=3)
        assert [c.unit_id for c in page1.candidates] == [self.uuids["g4"], self.uuids["g3"], self.uuids["g2"]]
        assert page1.exhausted is False

        page2 = self._fetch(
            cursor_timestamp=page1.next_cursor_timestamp,
            cursor_unit_id=page1.next_cursor_unit_id,
            limit=3,
        )
        assert [c.unit_id for c in page2.candidates] == [self.uuids["g1"]]
        assert page2.exhausted is True

    def test_a_page_break_on_tied_timestamps_neither_drops_nor_repeats_a_unit(self) -> None:
        self._create_generations((6, "t5", timedelta(hours=1)))

        # limit=2 puts the break inside the pair sharing BASE + 1h, so paging depends on the
        # unit_id tiebreak rather than on the timestamp alone.
        walked = [candidate.unit_id for candidate in self._walk(limit=2)]

        tied = _generation_uuid(6)
        assert walked == [
            self.uuids["g4"],
            tied,
            self.uuids["g3"],
            self.uuids["g2"],
            self.uuids["g1"],
        ]
        assert len(set(walked)) == len(walked)

    def test_candidate_carries_the_fields_the_dispatcher_needs(self) -> None:
        page = self._fetch(target="trace", limit=1)
        candidate = page.candidates[0]
        assert candidate.unit_id == "t3"
        assert candidate.unit_timestamp == BASE + timedelta(hours=2)
        assert candidate.distinct_id == "d-t3"
        assert candidate.session_id == "web-t3"
        assert candidate.trace_id == "t3"

        generation = self._fetch(target="generation", limit=1).candidates[0]
        assert generation.unit_id == self.uuids["g4"]
        assert generation.trace_id == "t3"

    def test_candidate_without_a_web_session_reports_none(self) -> None:
        self._create_generations((5, "t4", timedelta(hours=3)))
        page = self._fetch(target="trace", limit=1)
        assert page.candidates[0].unit_id == "t4"
        assert page.candidates[0].session_id is None

    def test_an_oversized_unit_id_is_left_out_of_the_walk(self) -> None:
        # Capture takes a trace id as large as the event carrying it, and a Temporal payload stops
        # near 2 MiB, so a unit this wide can never be dispatched.
        oversized = "t" * (MAX_CANDIDATE_ID_BYTES + 1)
        _write_generations(
            [
                {
                    "event": "$ai_generation",
                    "distinct_id": "d-wide",
                    "team": self.team,
                    "timestamp": BASE + timedelta(hours=3),
                    "event_uuid": _generation_uuid(90),
                    "properties": {"$ai_trace_id": oversized, "$ai_session_id": "s-wide"},
                }
            ]
        )

        page = self._fetch(target="trace", limit=10)

        assert oversized not in [candidate.unit_id for candidate in page.candidates]
        assert self._count(target="trace") == len(page.candidates)

    def test_an_oversized_id_beside_the_unit_is_dropped_rather_than_shipped(self) -> None:
        # The trace id only narrows the child's scan and the session id only tags the verdict, so
        # a candidate keeps its place without them.
        oversized = "s" * (MAX_CANDIDATE_ID_BYTES + 1)
        _write_generations(
            [
                {
                    "event": "$ai_generation",
                    "distinct_id": "d-t5",
                    "team": self.team,
                    "timestamp": BASE + timedelta(hours=4),
                    "event_uuid": _generation_uuid(91),
                    "properties": {
                        "$ai_trace_id": "t5",
                        "$ai_session_id": "s-t5",
                        "$session_id": oversized,
                    },
                }
            ]
        )

        candidate = self._fetch(target="trace", limit=1).candidates[0]

        assert candidate.unit_id == "t5"
        assert candidate.session_id is None

    def test_a_condition_on_a_heavy_property_reads_the_native_ai_events_column(self) -> None:
        # `properties.$ai_input` is stripped from ai_events, so a filter that survives into the
        # SQL as a property read matches nothing on the real table.
        conditions = [
            {
                "properties": [{"key": "$ai_input", "value": "hello", "operator": "icontains", "type": "event"}],
                "rollout_percentage": 100,
            }
        ]
        executed: list[Any] = []

        def _capture(**kwargs: Any) -> Any:
            response = query_ai_events(**kwargs)
            executed.append(response)
            return response

        with patch(f"{CANDIDATES_MODULE}.query_ai_events", side_effect=_capture):
            self._count(target="generation", conditions=conditions)

        assert executed, "the count never reached ClickHouse"
        # The native column, not a JSONExtract on `properties`, which holds no heavy property.
        assert "ai_events.input" in (executed[0].clickhouse or "")

    def test_a_unit_spanning_the_cursor_is_returned_once_at_its_first_generation(self) -> None:
        self._create_generations((7, "t6", timedelta(minutes=30)), (8, "t6", timedelta(hours=3)))

        walked = [(candidate.unit_id, candidate.unit_timestamp) for candidate in self._walk(target="trace", limit=1)]

        # t6 spans the cursor: its later generation sits above every cursor the walk passes, and
        # the unit must still surface once, at the timestamp of its first generation.
        assert walked == [
            ("t3", BASE + timedelta(hours=2)),
            ("t2", BASE + timedelta(hours=1)),
            ("t6", BASE + timedelta(minutes=30)),
            ("t1", BASE),
        ]

    def test_a_unit_with_no_trace_id_is_still_judged_by_a_heavy_filter(self) -> None:
        # The heavy lookup reaches ai_events by trace id, which a generation is not obliged to
        # carry. Reaching that unit by its own id keeps it judged rather than silently dropped.
        untraced = _generation_uuid(30)
        _write_generations(
            [
                {
                    "event": "$ai_generation",
                    "distinct_id": "d-untraced",
                    "team": self.team,
                    "timestamp": BASE + timedelta(hours=5),
                    "event_uuid": untraced,
                    "properties": {"$ai_input": "hello there"},
                }
            ]
        )
        conditions = [
            {
                "properties": [{"key": "$ai_input", "value": "hello", "operator": "icontains", "type": "event"}],
                "rollout_percentage": 100,
            }
        ]

        page = self._fetch(target="generation", conditions=conditions, limit=10)

        assert untraced in [candidate.unit_id for candidate in page.candidates]

    def test_the_walk_crosses_a_quiet_stretch_wider_than_its_lookback(self) -> None:
        # Each page reads only as far below its cursor as a unit's events can reach, so a gap
        # wider than that returns nothing. The walk has to step down to the slice floor and carry
        # on, or a backfill would report itself complete at the first quiet day.
        far_start = BASE - timedelta(days=5)
        self._create_generations((20, "t-old", far_start - BASE))

        walked = [candidate.unit_id for candidate in self._walk(target="trace", limit=2, window_start=far_start)]

        assert "t-old" in walked
        assert walked[-1] == "t-old"

    def test_a_heavy_filter_settles_on_ai_events_and_drops_what_does_not_match(self) -> None:
        # `events` carries no $ai_input, so the units query cannot judge this filter. It finds the
        # traces and the second query decides, which must not leave the whole page in.
        conditions = [
            {
                "properties": [{"key": "$ai_input", "value": "hello", "operator": "icontains", "type": "event"}],
                "rollout_percentage": 100,
            }
        ]
        self._create_generations((21, "t-silent", timedelta(hours=4)))

        page = self._fetch(target="trace", conditions=conditions, limit=10)

        unit_ids = [candidate.unit_id for candidate in page.candidates]
        # Every fixture generation carries "hello there"; the one added here carries no input.
        assert "t-silent" not in unit_ids
        assert "t1" in unit_ids

    def test_empty_window_returns_no_candidates_and_a_zero_count(self) -> None:
        far_start = BASE + timedelta(days=30)
        far_end = far_start + timedelta(days=1)
        assert self._count(target="trace", window_start=far_start, window_end=far_end) == 0
        page = self._fetch(target="trace", window_start=far_start, window_end=far_end)
        assert page.candidates == []
        assert page.exhausted is True

    @parameterized.expand(
        [
            ("without conditions", []),
            (
                "under a heavy filter",
                [
                    {
                        "properties": [
                            {"key": "$ai_input", "value": "hello", "operator": "icontains", "type": "event"}
                        ],
                        "rollout_percentage": 100,
                    }
                ],
            ),
        ]
    )
    def test_a_session_window_with_no_session_id_reports_unit_ids_missing(
        self, _case: str, conditions: list[dict[str, Any]]
    ) -> None:
        self._create_generation_without_unit_ids()

        scope = self._scope(
            target="session",
            conditions=conditions,
            window_start=NO_UNIT_IDS_START,
            window_end=NO_UNIT_IDS_END,
            report_unit_ids_missing=True,
        )

        assert scope.unit_ids_missing is True

    def test_a_filter_that_matches_nothing_does_not_report_unit_ids_missing(self) -> None:
        conditions = [
            {
                "properties": [{"key": "$ai_model", "value": "nope", "operator": "exact", "type": "event"}],
                "rollout_percentage": 100,
            }
        ]

        scope = self._scope(target="session", conditions=conditions, report_unit_ids_missing=True)

        assert scope.unit_ids_missing is False

    def test_an_empty_window_does_not_report_unit_ids_missing(self) -> None:
        far_start = BASE + timedelta(days=30)
        far_end = far_start + timedelta(days=1)

        scope = self._scope(target="session", window_start=far_start, window_end=far_end, report_unit_ids_missing=True)

        assert scope.unit_ids_missing is False

    def test_a_trace_window_with_no_trace_id_does_not_report_unit_ids_missing(self) -> None:
        self._create_generation_without_unit_ids()

        scope = self._scope(
            target="trace",
            window_start=NO_UNIT_IDS_START,
            window_end=NO_UNIT_IDS_END,
            report_unit_ids_missing=True,
        )

        assert scope.unit_ids_missing is False

    def test_a_count_without_the_opt_in_runs_no_session_id_read(self) -> None:
        self._create_generation_without_unit_ids()
        executed: list[str] = []

        def _capture(**kwargs: Any) -> Any:
            executed.append(kwargs["query_type"])
            return execute_hogql_query(**kwargs)

        with patch(f"{CANDIDATES_MODULE}.execute_hogql_query", side_effect=_capture):
            scope = self._scope(target="session", window_start=NO_UNIT_IDS_START, window_end=NO_UNIT_IDS_END)

        assert scope.unit_ids_missing is False
        assert UNIT_ID_COVERAGE_QUERY_TYPE not in executed

    def test_a_timeout_on_the_session_id_read_leaves_the_count_unchanged(self) -> None:
        self._create_generation_without_unit_ids()

        def _time_out(**kwargs: Any) -> Any:
            if kwargs["query_type"] == UNIT_ID_COVERAGE_QUERY_TYPE:
                raise ClickHouseQueryTimeOut()
            return execute_hogql_query(**kwargs)

        with patch(f"{CANDIDATES_MODULE}.execute_hogql_query", side_effect=_time_out):
            scope = self._scope(
                target="session",
                window_start=NO_UNIT_IDS_START,
                window_end=NO_UNIT_IDS_END,
                report_unit_ids_missing=True,
            )

        assert scope.unit_ids_missing is False
