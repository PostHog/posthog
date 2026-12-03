import re
import json
import base64
import binascii
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from posthog.schema import (
    AnyPropertyFilterDiscriminated,
    CohortPropertyFilter,
    DataWarehousePersonPropertyFilter,
    DataWarehousePropertyFilter,
    DateRange,
    ElementPropertyFilter,
    EventMetadataPropertyFilter,
    EventPropertyFilter,
    GroupPropertyFilter,
    HogQLPropertyFilter,
    IntervalType,
    PersonPropertyFilter,
    SessionPropertyFilter,
)

from posthog.dataclasses import frozen
from posthog.hogql_queries.ai.utils import HEAVY_PROPERTY_NAMES
from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models import Team
from posthog.utils import get_delta_mapping_for, relative_date_parse_with_delta_mapping

QuickFilter = Literal["errors", "feedback", "slow", "needs_review"]
QUICK_FILTERS: tuple[QuickFilter, ...] = ("errors", "feedback", "slow", "needs_review")

TraceOrder = Literal["newest_first", "oldest_first"]

CAPTURE_BUFFER = timedelta(minutes=10)
DEFAULT_WINDOW = timedelta(days=7)
ALL_TIME_LOOKBACK = timedelta(days=365)
MAX_PROPERTY_FILTERS = 50

_TRACE_EVENT_FILTERS = (
    EventPropertyFilter,
    EventMetadataPropertyFilter,
    PersonPropertyFilter,
    SessionPropertyFilter,
    GroupPropertyFilter,
    CohortPropertyFilter,
    ElementPropertyFilter,
)
# A custom expression can name any table, and a warehouse filter reads one, so neither is bounded by the traces' scope.
QUERY_SCOPED_FILTERS = (HogQLPropertyFilter, DataWarehousePropertyFilter, DataWarehousePersonPropertyFilter)
SUPPORTED_FILTERS = (*_TRACE_EVENT_FILTERS, *QUERY_SCOPED_FILTERS)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_RELATIVE_DATE = re.compile(r"-?(?P<number>\d+)?(?P<kind>[hdwmqysHDWMQY])(?P<position>Start|End)?")
# The date parser snaps these kinds to their Start or End outside the delta it computes.
_KINDS_POSITIONED_OUTSIDE_THE_DELTA = frozenset({"w", "q"})


class InvalidTraceWindowError(ValueError):
    pass


class InvalidTraceCursorError(ValueError):
    pass


class InvalidTraceSelectionError(ValueError):
    pass


def shift(moment: datetime, delta: timedelta) -> datetime:
    # Python adds a timedelta to the wall-clock time and resets fold, so in a repeated DST hour the result lands an
    # hour off. UTC has no repeated hour. The result goes back to the moment's zone because HogQL prints a bound in the
    # project's zone, and a bound past the last datetime there must fail here, not while the query is built.
    return (moment.astimezone(UTC) + delta).astimezone(moment.tzinfo)


@frozen
class TraceWindow:
    start: datetime
    end: datetime

    def read_bounds(self) -> "TraceWindow":
        return TraceWindow(start=shift(self.start, -CAPTURE_BUFFER), end=shift(self.end, CAPTURE_BUFFER))


@frozen
class TraceGroupScope:
    key: str
    type_index: int


@frozen
class TraceSelection:
    window: TraceWindow
    properties: tuple[AnyPropertyFilterDiscriminated, ...] = ()
    filter_test_accounts: bool | None = None
    include_support_traces: bool = False
    search: str | None = None
    # A trace is in the person, error, tool or failed tool scope when any of its events matches, and it stays whole:
    # the scope keeps the events that do not match, so the trace's totals and its place in the list do not change.
    person_id: str | None = None
    error: str | None = None
    tool: str | None = None
    failed_tool: str | None = None
    group: TraceGroupScope | None = None
    quick_filter: QuickFilter | None = None
    session_id: str | None = None
    order: TraceOrder = "newest_first"

    def __post_init__(self) -> None:
        _check_filters(self.properties)
        self._check_scopes()
        self._check_session_scope()

    def _check_scopes(self) -> None:
        # Text a scope can never match is refused: an empty message, or a tool name that is only spaces, which the
        # tool names lose when ClickHouse trims them. A message or a name of other whitespace can be listed and scoped.
        for label, value, matchable in (
            ("error", self.error, self.error),
            ("tool", self.tool, self.tool and self.tool.strip(" ")),
            ("failed tool", self.failed_tool, self.failed_tool and self.failed_tool.strip(" ")),
        ):
            if value is not None and not matchable:
                raise InvalidTraceSelectionError(f"The {label} scope can't be blank. Send a value or leave it out.")

    @property
    def narrowed(self) -> bool:
        """Whether a list filter, the search, a scope or a quick filter narrows the window's traces. The test-account
        switch does not count."""
        return any(
            (
                self.properties,
                self.search,
                self.person_id,
                self.error,
                self.tool,
                self.failed_tool,
                self.group,
                self.quick_filter,
            )
        )

    def _check_session_scope(self) -> None:
        if self.session_id is None:
            return
        if self.narrowed or self.filter_test_accounts:
            raise InvalidTraceSelectionError("A session reads on its own. Remove the list filters.")


@frozen
class TracePosition:
    trace_id: str
    first_timestamp: datetime

    @property
    def sort_key(self) -> int:
        return _microseconds_since_epoch(self.first_timestamp) // 1000


def filters_test_accounts(team: Team, selection: TraceSelection) -> bool:
    if selection.session_id is not None:
        return False
    if selection.filter_test_accounts is None:
        return bool(team.test_account_filters_default_checked)
    return selection.filter_test_accounts


def _check_filters(filters: Sequence[AnyPropertyFilterDiscriminated]) -> None:
    if len(filters) > MAX_PROPERTY_FILTERS:
        raise InvalidTraceSelectionError(f"Send at most {MAX_PROPERTY_FILTERS} property filters.")
    for prop in filters:
        if not isinstance(prop, SUPPORTED_FILTERS):
            raise InvalidTraceSelectionError(f"Filters of type {prop.type} don't apply to traces. Remove them.")
        # The key is split into a person table join and a property, and anything else fails deep inside the query build.
        if isinstance(prop, DataWarehousePersonPropertyFilter) and prop.key.count(".") != 1:
            raise InvalidTraceSelectionError(
                "A data warehouse person property filter needs a key of the form table.property, with one dot."
            )
        if isinstance(prop, GroupPropertyFilter) and prop.group_type_index is None:
            raise InvalidTraceSelectionError("A group property filter needs a group type index.")
        # Traces are selected on the shared events table, which ingestion stores without these properties.
        if isinstance(prop, EventPropertyFilter) and prop.key in HEAVY_PROPERTY_NAMES:
            raise InvalidTraceSelectionError(f"Filters on the {prop.key} property don't apply to traces. Remove them.")


class _CalendarDayInclusiveDateRange(QueryDateRange):
    CALENDAR_DAY_DATE_TO_IS_INCLUSIVE = True


def _names_a_date(bound: str) -> bool:
    # QueryDateRange reads any bound its parser cannot place as "now", so only bounds the parser places get through.
    try:
        _, delta_mapping, _ = relative_date_parse_with_delta_mapping(bound, ZoneInfo("UTC"))
    except (ValueError, OverflowError):
        return False
    if delta_mapping is None:
        return True
    relative = _RELATIVE_DATE.fullmatch(bound)
    if relative is None:
        return False
    kind, number, position = relative["kind"], relative["number"], relative["position"]
    return bool(get_delta_mapping_for(kind=kind, number=number, position=position)) or (
        position is not None and kind in _KINDS_POSITIONED_OUTSIDE_THE_DELTA
    )


def resolve_window(team: Team, date_from: str | None, date_to: str | None, now: datetime) -> TraceWindow:
    reaches_back_to_all_time = date_from == "all"
    checked_bounds = (None if reaches_back_to_all_time else date_from, date_to)
    for bound in checked_bounds:
        if bound is not None and not _names_a_date(bound):
            raise InvalidTraceWindowError(f"The date bound {bound!r} could not be parsed")
    date_range = DateRange(
        date_from=None if reaches_back_to_all_time else (date_from or f"-{DEFAULT_WINDOW.days}d"),
        date_to=date_to,
    )
    try:
        parsed = _CalendarDayInclusiveDateRange(date_range, team, IntervalType.MINUTE, now)
        end = parsed.date_to()
        start = end - ALL_TIME_LOOKBACK if reaches_back_to_all_time else parsed.date_from()
        window = TraceWindow(start=start, end=end)
        # A window at the edge of the datetime range overflows here rather than while the query is built.
        window.read_bounds()
    except (ValueError, OverflowError) as error:
        raise InvalidTraceWindowError("The date range is outside the dates that can be read") from error
    # Python compares two datetimes in the same zone by wall-clock time, and the hour clocks go back repeats.
    if end.astimezone(UTC) < start.astimezone(UTC):
        raise InvalidTraceWindowError("The date range ends before it starts")
    return window


def _microseconds_since_epoch(moment: datetime) -> int:
    return (moment.astimezone(UTC) - _EPOCH) // timedelta(microseconds=1)


@frozen
class CursorPoint:
    """A place in a list ordered by a moment, with a key that breaks ties."""

    moment: datetime
    key: str


def encode_point(point: CursorPoint, *, kind: str | None = None) -> str:
    """A cursor for `point`. A `kind` tags it, so that a list only reads back the cursors it handed out."""
    fields = [_microseconds_since_epoch(point.moment), point.key]
    payload = json.dumps([kind, *fields] if kind is not None else fields, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_point(cursor: str, *, kind: str | None = None) -> CursorPoint:
    """Raises `InvalidTraceCursorError` for a cursor `encode_point` did not make with the same `kind`."""
    tag = [kind] if kind is not None else []
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(payload, list) or payload[: len(tag)] != tag:
            raise ValueError("Unexpected cursor kind")
        microseconds, key = payload[len(tag) :]
        if type(microseconds) is not int or not isinstance(key, str):
            raise ValueError("Unexpected cursor contents")
        return CursorPoint(moment=_EPOCH + timedelta(microseconds=microseconds), key=key)
    except (ValueError, TypeError, binascii.Error, OverflowError) as error:
        raise InvalidTraceCursorError("The cursor is not valid") from error


def encode_cursor(position: TracePosition) -> str:
    return encode_point(CursorPoint(moment=position.first_timestamp, key=position.trace_id))


def decode_cursor(cursor: str) -> TracePosition:
    point = decode_point(cursor)
    return TracePosition(trace_id=point.key, first_timestamp=point.moment)
