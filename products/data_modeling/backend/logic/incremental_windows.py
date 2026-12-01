"""How wide each bounded window of an incremental build is, and whether a team builds in windows at all.

A window covers ``[start, start + span)`` of the incremental key. Temporal keys (date, datetime)
step by a timedelta and integer keys by an integer. Every other key type builds in one query.
"""

import dataclasses
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Generic, Optional, TypeVar

import structlog

from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.ph_client import feature_enabled_or_false

from products.data_modeling.backend.facade.contracts import IncrementalKeyValue

LOGGER = structlog.get_logger(__name__)

WINDOWED_MATERIALIZATION_FLAG = "data-modeling-windowed-materialization"

TEMPORAL_INITIAL_SPAN = timedelta(days=1)
DATETIME_MINIMUM_SPAN = timedelta(minutes=1)
DATE_MINIMUM_SPAN = timedelta(days=1)
INTEGER_INITIAL_SPLITS = 16
INTEGER_MINIMUM_SPAN = 1
MAXIMUM_SPAN_MULTIPLE = 32
# A window that finishes faster than this doubles the next one. The ClickHouse limit is ten times
# longer, so a doubled window still has room before it times out.
FAST_WINDOW = timedelta(seconds=60)
LOWER_BOUND_SEARCH_DOUBLINGS = 16

Size = TypeVar("Size", timedelta, int)
SpanSize = timedelta | int


@frozen
class WindowSpan(Generic[Size]):
    size: Size
    minimum: Size
    maximum: Size

    def halved(self) -> Optional["WindowSpan[Size]"]:
        """None at the minimum. The halved size is also the new maximum, so a window never grows
        back to a size that already failed."""
        if self.size <= self.minimum:
            return None
        smaller = max(self.size // 2, self.minimum)
        return dataclasses.replace(self, size=smaller, maximum=smaller)

    def grown(self) -> "WindowSpan[Size]":
        return dataclasses.replace(self, size=min(self.size * 2, self.maximum))


def restored_span(span: WindowSpan, saved: Optional[int]) -> WindowSpan:
    """``span`` at the size an earlier attempt halved it to, which is also its new maximum."""
    if saved is None:
        return span
    size = timedelta(seconds=saved) if isinstance(span.size, timedelta) else saved
    size = max(min(size, span.size), span.minimum)
    return dataclasses.replace(span, size=size, maximum=size)


def span_value(size: SpanSize) -> int:
    return int(size.total_seconds()) if isinstance(size, timedelta) else size


def advance(key: IncrementalKeyValue, step: SpanSize) -> IncrementalKeyValue:
    if isinstance(key, date) and isinstance(step, timedelta):
        return key + step
    if _is_integer(key) and isinstance(step, int):
        assert isinstance(key, int)
        return key + step
    raise TypeError(f"Cannot step a {type(key).__name__} key by a {type(step).__name__}")


def precedes(earlier: IncrementalKeyValue, later: IncrementalKeyValue) -> bool:
    if isinstance(earlier, date) and isinstance(later, date):
        return earlier < later
    if _is_integer(earlier) and _is_integer(later):
        assert isinstance(earlier, int) and isinstance(later, int)
        return earlier < later
    raise TypeError(f"Cannot compare a {type(earlier).__name__} key with a {type(later).__name__}")


def initial_span(key_min: IncrementalKeyValue, key_max: IncrementalKeyValue) -> Optional[WindowSpan]:
    temporal = temporal_span_for(key_min)
    if temporal is not None:
        return temporal
    if _is_integer(key_min) and _is_integer(key_max):
        assert isinstance(key_min, int) and isinstance(key_max, int)
        # Ceiling division, so a narrow range still gets a span of at least one key.
        return integer_span(max(-(-(key_max - key_min) // INTEGER_INITIAL_SPLITS), INTEGER_MINIMUM_SPAN))
    return None


def integer_span(initial_size: int) -> WindowSpan[int]:
    return WindowSpan(size=initial_size, minimum=INTEGER_MINIMUM_SPAN, maximum=initial_size * MAXIMUM_SPAN_MULTIPLE)


def temporal_span_for(key: IncrementalKeyValue | None) -> Optional[WindowSpan[timedelta]]:
    # datetime subclasses date, so it is tested first.
    if isinstance(key, datetime):
        return _temporal_span(DATETIME_MINIMUM_SPAN)
    if isinstance(key, date):
        return _temporal_span(DATE_MINIMUM_SPAN)
    return None


def fits_in_one_window(start: IncrementalKeyValue, end: IncrementalKeyValue, span: WindowSpan) -> bool:
    return not precedes(advance(start, span.size), end)


async def search_lower_bound(
    has_rows_below: Callable[[IncrementalKeyValue], Awaitable[bool]], end: datetime | date
) -> Optional[IncrementalKeyValue]:
    """The first of ``end - 1 day``, ``end - 2 days``, ``end - 4 days``... with no row below it, or
    None past the doubling limit. Each check is a ``LIMIT 1`` query, which stops at the first row it
    finds, so the search costs a few short queries instead of one scan of the whole source."""
    offset = TEMPORAL_INITIAL_SPAN
    for _ in range(LOWER_BOUND_SEARCH_DOUBLINGS + 1):
        bound = end - offset
        if not await has_rows_below(bound):
            return bound
        offset *= 2
    return None


async def skip_empty_ranges(
    has_rows_between: Callable[[IncrementalKeyValue, IncrementalKeyValue], Awaitable[bool]],
    start: IncrementalKeyValue,
    step: SpanSize,
    end: IncrementalKeyValue,
) -> IncrementalKeyValue:
    """Move ``start`` past empty ranges with doubling checks, so one stray old key does not make a
    build query every empty window between it and the rest of the data."""
    while precedes(advance(start, step), end) and not await has_rows_between(start, advance(start, step)):
        start = advance(start, step)
        step = step * 2
    return start


def windowed_materialization_enabled(team_id: int) -> bool:
    try:
        team = Team.objects.only("organization_id").get(id=team_id)
        return feature_enabled_or_false(
            WINDOWED_MATERIALIZATION_FLAG,
            str(team_id),
            groups={"organization": str(team.organization_id), "project": str(team_id)},
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team_id)},
            },
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )
    except Exception:
        LOGGER.warning("Failed to evaluate the windowed materialization flag; building in one query", team_id=team_id)
        return False


def _temporal_span(minimum: timedelta) -> WindowSpan[timedelta]:
    return WindowSpan(
        size=TEMPORAL_INITIAL_SPAN, minimum=minimum, maximum=TEMPORAL_INITIAL_SPAN * MAXIMUM_SPAN_MULTIPLE
    )


def _is_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
