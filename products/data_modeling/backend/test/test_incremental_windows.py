import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Optional

from django.test import SimpleTestCase

from parameterized import parameterized

from products.data_modeling.backend.facade.contracts import IncrementalKeyValue
from products.data_modeling.backend.logic.incremental_windows import (
    WindowSpan,
    initial_span,
    restored_span,
    search_lower_bound,
    skip_empty_ranges,
    span_value,
)

AUG_1 = datetime(2026, 8, 1, tzinfo=UTC)


class TestWindowSpans(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "datetime",
                AUG_1,
                AUG_1,
                WindowSpan(size=timedelta(days=1), minimum=timedelta(minutes=1), maximum=timedelta(days=32)),
            ),
            (
                "date",
                date(2026, 8, 1),
                date(2026, 8, 1),
                WindowSpan(size=timedelta(days=1), minimum=timedelta(days=1), maximum=timedelta(days=32)),
            ),
            ("integer_range", 0, 1600, WindowSpan(size=100, minimum=1, maximum=3200)),
            ("integer_range_rounds_up", 0, 17, WindowSpan(size=2, minimum=1, maximum=64)),
            ("integer_single_value", 7, 7, WindowSpan(size=1, minimum=1, maximum=32)),
            ("text", "a", "z", None),
            ("float", 0.5, 9.5, None),
        ]
    )
    def test_initial_span_follows_the_key_type(
        self,
        _name: str,
        key_min: IncrementalKeyValue,
        key_max: IncrementalKeyValue,
        expected: Optional[WindowSpan],
    ) -> None:
        assert initial_span(key_min, key_max) == expected

    def test_a_span_shrinks_to_its_minimum_and_can_grow_back_to_its_maximum(self) -> None:
        span = WindowSpan(size=timedelta(minutes=4), minimum=timedelta(minutes=1), maximum=timedelta(minutes=8))

        assert span.grown().size == timedelta(minutes=8)
        assert span.grown().grown().size == timedelta(minutes=8)

        halved_once = span.halved()
        assert halved_once is not None and halved_once.size == timedelta(minutes=2)
        assert halved_once.grown().grown().size == timedelta(minutes=8)
        at_minimum = halved_once.halved()
        assert at_minimum is not None and at_minimum.size == timedelta(minutes=1)
        assert at_minimum.halved() is None


class TestKeyRangeSearch(SimpleTestCase):
    @parameterized.expand(
        [
            ("ninety_days_of_history", timedelta(days=90), timedelta(days=128), 8),
            ("only_the_last_hours", timedelta(hours=6), timedelta(days=1), 1),
        ]
    )
    def test_the_lower_bound_is_the_first_doubling_with_nothing_below(
        self, _name: str, history: timedelta, expected_offset: timedelta, expected_checks: int
    ) -> None:
        oldest = AUG_1 - history
        checks: list[datetime] = []

        async def has_rows_below(bound: IncrementalKeyValue) -> bool:
            assert isinstance(bound, datetime)
            checks.append(bound)
            return oldest < bound

        assert asyncio.run(search_lower_bound(has_rows_below, AUG_1)) == AUG_1 - expected_offset
        assert len(checks) == expected_checks

    def test_the_search_gives_up_past_its_doubling_limit(self) -> None:
        async def always(bound: IncrementalKeyValue) -> bool:
            return True

        assert asyncio.run(search_lower_bound(always, AUG_1)) is None

    def test_an_empty_stretch_is_skipped_in_a_few_checks_without_passing_data(self) -> None:
        next_rows = AUG_1 + timedelta(days=7000)
        checks: list[tuple[datetime, datetime]] = []

        async def has_rows_between(since: IncrementalKeyValue, until: IncrementalKeyValue) -> bool:
            assert isinstance(since, datetime) and isinstance(until, datetime)
            checks.append((since, until))
            return since <= next_rows < until

        start = asyncio.run(skip_empty_ranges(has_rows_between, AUG_1, timedelta(days=1), AUG_1 + timedelta(days=9000)))

        assert isinstance(start, datetime) and start <= next_rows
        assert checks[-1][0] == start and start <= next_rows < checks[-1][1]
        assert len(checks) <= 14

    def test_a_range_with_rows_right_away_is_not_skipped(self) -> None:
        async def has_rows_between(since: IncrementalKeyValue, until: IncrementalKeyValue) -> bool:
            return True

        assert (
            asyncio.run(skip_empty_ranges(has_rows_between, AUG_1, timedelta(days=1), AUG_1 + timedelta(days=90)))
            == AUG_1
        )


class TestRestoredSpan(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "temporal_halved_once",
                WindowSpan(size=timedelta(days=1), minimum=timedelta(minutes=1), maximum=timedelta(days=32)),
                43200,
                WindowSpan(size=timedelta(hours=12), minimum=timedelta(minutes=1), maximum=timedelta(days=32)),
            ),
            (
                "temporal_never_below_the_minimum",
                WindowSpan(size=timedelta(days=1), minimum=timedelta(days=1), maximum=timedelta(days=32)),
                60,
                WindowSpan(size=timedelta(days=1), minimum=timedelta(days=1), maximum=timedelta(days=32)),
            ),
            (
                "integer",
                WindowSpan(size=100, minimum=1, maximum=3200),
                25,
                WindowSpan(size=25, minimum=1, maximum=3200),
            ),
            (
                "never_above_the_initial_size",
                WindowSpan(size=100, minimum=1, maximum=3200),
                400,
                WindowSpan(size=100, minimum=1, maximum=3200),
            ),
            (
                "nothing_saved",
                WindowSpan(size=100, minimum=1, maximum=3200),
                None,
                WindowSpan(size=100, minimum=1, maximum=3200),
            ),
        ]
    )
    def test_a_saved_size_becomes_the_size_and_the_maximum_stays(
        self, _name: str, span: WindowSpan, saved: Optional[int], expected: WindowSpan
    ) -> None:
        assert restored_span(span, saved) == expected

    def test_a_span_is_saved_in_seconds_or_key_values(self) -> None:
        assert span_value(timedelta(hours=6)) == 21600
        assert span_value(25) == 25
