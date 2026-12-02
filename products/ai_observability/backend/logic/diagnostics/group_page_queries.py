from collections.abc import Sequence
from dataclasses import replace
from typing import Final

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select

from posthog.models import Team
from posthog.paging import PageRequest

from ..traces.lookback import lookback_selection
from ..traces.trace_metrics import BucketSize, has_no_previous_window, previous_window
from ..traces.trace_metrics_queries import last_moment, period_bucket
from ..traces.trace_selection import TraceSelection, TraceWindow
from ..traces.trace_selection_queries import counted_events, period_membership, period_membership_with_items

# ClickHouse refuses a groupArraySorted size above this, so a page read sorts at most this many groups. An offset past
# it reads an empty page, and the counts still cover every group.
MAX_SORTED_GROUPS: Final = 16_777_215


def groups_to_sort(page: PageRequest) -> int:
    """How many of the first groups a page read sorts, from which it keeps the page's own."""
    return min(page.offset + page.limit, MAX_SORTED_GROUPS)


def change_order(current: str, previous: str) -> tuple[str, ...]:
    """The sort keys of the change order, each ascending in the page's sort, over two group columns."""
    # A group absent last period has no percent change. It counts as the largest rise, so these groups lead, the larger
    # count first.
    return (
        f"{previous} != 0",
        f"negate(if({previous} = 0, 0, ({current} - {previous}) / {previous}))",
        f"negate({current})",
    )


def contains_search(value: ast.Expr, search: str | None) -> ast.Expr:
    term = (search or "").strip()
    if not term:
        return ast.Constant(value=True)
    return parse_expr(
        "positionCaseInsensitiveUTF8({value}, {term}) > 0",
        placeholders={"value": value, "term": ast.Constant(value=term)},
    )


def fields(names: Sequence[str]) -> list[ast.Expr]:
    return [ast.Field(chain=[name]) for name in names]


def previous_period(window: TraceWindow) -> TraceWindow | None:
    return None if has_no_previous_window(window) else previous_window(window)


def _in_counted_period(selection: TraceSelection, previous: TraceWindow | None, timestamp: ast.Expr) -> ast.Expr:
    # A row counts for the window whose traces hold it under the traces list's per-trace rules over all their events.
    # A trace in both windows counts only for the current one.
    return parse_expr(
        """
        (traces.in_current AND {timestamp} >= {current_read_start})
            OR (NOT traces.in_current AND traces.in_previous AND {timestamp} <= {previous_read_end})
        """,
        placeholders={
            "timestamp": timestamp,
            "current_read_start": ast.Constant(value=selection.window.read_bounds().start),
            "previous_read_end": ast.Constant(value=(previous or selection.window).read_bounds().end),
        },
    )


def _with_columns(
    query: ast.SelectQuery, columns: Sequence[tuple[str, ast.Expr]], *, with_persons: bool
) -> ast.SelectQuery:
    query.select.extend(ast.Alias(alias=name, expr=expr) for name, expr in columns)
    if with_persons:
        query.select.append(ast.Alias(alias="persons", expr=ast.Field(chain=["traces", "persons"])))
    return query


def rows_in_periods(
    team: Team,
    selection: TraceSelection,
    previous: TraceWindow | None,
    rows: ast.SelectQuery | ast.SelectSetQuery,
    columns: Sequence[str],
    *,
    holding: ast.Expr,
    with_persons: bool = False,
) -> ast.SelectQuery:
    """The `rows` that count for the range or for `previous`, with their `trace_id`, `in_current` and `columns`,
    read only over the traces with an event `holding` matches. `with_persons` adds `persons`, the identified persons
    in each row's trace, as the person scope finds them."""
    query = parse_select(
        """
        SELECT counted.trace_id AS trace_id, traces.in_current AS in_current
        FROM {rows} AS counted
        INNER JOIN {traces} AS traces ON counted.trace_id = traces.trace_id
        WHERE {in_period}
        """,
        placeholders={
            "rows": rows,
            "traces": period_membership(team, selection, previous, holding=holding, with_persons=with_persons),
            "in_period": _in_counted_period(selection, previous, ast.Field(chain=["counted", "timestamp"])),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    return _with_columns(
        query, [(column, ast.Field(chain=["counted", column])) for column in columns], with_persons=with_persons
    )


def items_in_periods(
    team: Team,
    selection: TraceSelection,
    previous: TraceWindow | None,
    *,
    holding: ast.Expr,
    item: ast.Expr,
    columns: Sequence[str],
    with_persons: bool = False,
) -> ast.SelectQuery:
    """`rows_in_periods`' rows for the events `holding` matches, collected as `item` by the read that places their
    traces. `item` is a tuple of the `columns` in order, and one of them is the event's `timestamp`.

    The read holds every collected item in memory, one array per trace, so `holding` must select a small subset of
    the events, as errored rows are."""
    elements = [
        (column, ast.TupleAccess(tuple=ast.Field(chain=["item"]), index=index))
        for index, column in enumerate(columns, start=1)
    ]
    # A trace with no items has no matching event under the test account filters. It is either one a hash collision
    # kept or one whose matching events the filters drop. The ARRAY JOIN drops it with no join back by trace id.
    query = parse_select(
        """
        SELECT traces.trace_id AS trace_id, traces.in_current AS in_current
        FROM {traces} AS traces
        ARRAY JOIN traces.items AS item
        WHERE {in_period}
        """,
        placeholders={
            "traces": period_membership_with_items(
                team, selection, previous, holding=holding, item=item, with_persons=with_persons
            ),
            "in_period": _in_counted_period(selection, previous, dict(elements)["timestamp"]),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    return _with_columns(query, elements, with_persons=with_persons)


def bucket_seconds(size: BucketSize, window: TraceWindow) -> ast.Expr:
    """The Unix seconds of the range's bucket a row's `timestamp` falls in. A row of the previous period, which its
    `in_current` names, moves forward by the period's length first."""
    # So the previous series pairs with the range's bucket by bucket, partial buckets included, and adds up to the
    # previous count.
    previous = window if has_no_previous_window(window) else previous_window(window)
    moment = parse_expr(
        "if(in_current, timestamp, timestamp + toIntervalSecond({offset}))",
        placeholders={"offset": ast.Constant(value=round((window.start - previous.start).total_seconds()))},
    )
    bucket = period_bucket(size, moment, ast.Constant(value=window.start), last_moment(window))
    return ast.Call(name="toUnixTimestamp", args=[bucket])


def since_lookback(team: Team, selection: TraceSelection) -> ast.Expr:
    """The events from the lookback start to the range end with its read buffer, under the lookback's rules, which
    ignore the selection's property filters and scopes and the traces the events belong to."""
    lookback = lookback_selection(selection)
    widened = replace(lookback, window=TraceWindow(start=lookback.window.start, end=selection.window.end))
    return parse_expr(
        "{counted} AND timestamp >= {start}",
        placeholders={"counted": counted_events(team, widened), "start": ast.Constant(value=lookback.window.start)},
    )


def page_of(sorted_groups: ast.Expr, page: PageRequest) -> ast.Expr:
    """The page's own groups of the groups a page read sorts, so that a deep page returns no more rows than a first
    one."""
    return ast.Call(
        name="arraySlice",
        args=[sorted_groups, ast.Constant(value=page.offset + 1), ast.Constant(value=page.limit)],
    )
