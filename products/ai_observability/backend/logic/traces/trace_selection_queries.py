import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from posthog.schema import AnyPropertyFilterDiscriminated, EventPropertyFilter, PersonsOnEventsMode

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import NotImplementedError as HogQLNotImplementedError
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import property_to_expr
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.visitor import CloningVisitor

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_tagging import Product, tag_queries, tags_context
from posthog.dataclasses import frozen
from posthog.hogql_queries.ai.ai_column_rewriter import EVENTS_FALLBACK_PROPERTY_TYPE_OVERRIDES
from posthog.hogql_queries.ai.utils import filled_property_filters
from posthog.models import Team, User
from posthog.models.group_type_mapping import get_group_types_for_project

from .trace_expression_queries import (
    EVENTS_COLUMNS,
    TRACE_EVENT_NAMES,
    Aggregate,
    error_message,
    event_anonymous,
    event_errored,
    grouped,
    grouped_within,
    names_session,
    not_impersonated,
    tool_names,
    trace_errored,
    trace_first_timestamp,
    trace_has,
)
from .trace_paging import AroundTakes, RowsAfter, RowsAround, RowsBefore
from .trace_queries import FEEDBACK_EVENT_NAMES
from .trace_selection import (
    QUERY_SCOPED_FILTERS,
    InvalidTraceSelectionError,
    QuickFilter,
    TracePosition,
    TraceSelection,
    TraceWindow,
    filters_test_accounts,
)

SELECTION_QUERY_NAME = "ai_traces_selection"
SESSION_SELECTION_QUERY_NAME = "ai_session_traces_selection"
TRACE_COUNT_QUERY_NAME = "ai_traces_count"
BEFORE_QUERY_SUFFIX = "_before"
AROUND_QUERY_SUFFIX = "_around"
# Recency-ordered cap on the traces a search matches: older matches drop once a search hits more than this.
SEARCH_CANDIDATE_TRACE_LIMIT = 100_000
AI_TRACE_EVENTS = (*TRACE_EVENT_NAMES, *FEEDBACK_EVENT_NAMES)
_SELECTION_QUERY_SECONDS = 30
_QUICK_FILTER_FACTS: dict[QuickFilter, str] = {
    "errors": "has_error",
    "feedback": "has_feedback",
    "needs_review": "has_issue",
}
_QUERY_SCOPED_FILTER_TYPES = frozenset(cls.model_fields["type"].default for cls in QUERY_SCOPED_FILTERS)
_VIRTUAL_PROPERTY_PREFIX = "$virt_"
_GROUP_TABLE = re.compile(r"group_(\d+)")


@frozen
class SelectionCounts:
    total: int
    errors: int
    feedback: int
    needs_review: int


@frozen
class SelectionRead:
    rows: RowsAfter
    counts: SelectionCounts | None


def _all(exprs: Sequence[ast.Expr]) -> ast.Expr:
    return ast.And(exprs=list(exprs)) if exprs else ast.Constant(value=True)


def _escape_like_pattern(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _named_in(property_name: str, name: str) -> ast.Expr:
    return parse_expr(
        "event = '$ai_generation' AND has({names}, {name})",
        placeholders={"names": tool_names(EVENTS_COLUMNS, property_name), "name": ast.Constant(value=name)},
    )


def _trace_scope_events(selection: TraceSelection) -> list[ast.Expr]:
    events: list[ast.Expr] = []
    if selection.person_id is not None:
        events.append(
            parse_expr("person_id = {person_id}", placeholders={"person_id": ast.Constant(value=selection.person_id)})
        )
    if selection.error is not None:
        events.append(
            parse_expr(
                "{errored} AND {message} = {error}",
                placeholders={
                    "errored": event_errored(EVENTS_COLUMNS),
                    "message": error_message(EVENTS_COLUMNS),
                    "error": ast.Constant(value=selection.error),
                },
            )
        )
    if selection.tool is not None:
        events.append(_named_in("$ai_tools_called", selection.tool))
    if selection.failed_tool is not None:
        events.append(_named_in("$ai_tool_errors", selection.failed_tool))
    return events


def _trace_scopes(selection: TraceSelection) -> list[ast.Expr]:
    # The scopes test the grouped events and not each event read, because an event filter would drop the trace's other
    # events and so change its totals and its place in the list.
    return [
        parse_expr("countIf({event}) > 0", placeholders={"event": event}) for event in _trace_scope_events(selection)
    ]


def _group_scope(selection: TraceSelection) -> list[ast.Expr]:
    if selection.group is None:
        return []
    return [
        ast.CompareOperation(
            op=ast.CompareOperationOp.Eq,
            left=ast.Field(chain=[f"$group_{selection.group.type_index}"]),
            right=ast.Constant(value=selection.group.key),
        )
    ]


def _events_in(names: Sequence[str]) -> ast.Tuple:
    return ast.Tuple(exprs=[ast.Constant(value=name) for name in names])


_OVERRIDDEN_PERSON_MODES = frozenset(
    {
        PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
        PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
    }
)


def reads_person_overrides(team: Team) -> bool:
    """Whether HogQL reads an event's person as the override of its distinct id when there is one, else as the person
    the event stored, through a join on `person_distinct_id_overrides`."""
    return team.person_on_events_mode in _OVERRIDDEN_PERSON_MODES


class _JoinFreeFilters(CloningVisitor):
    """Rewrites the filter reads that join a table onto every event into reads of the event's own columns and a set,
    with the same answers. A group's key is the event's `$group_N` when the groups table holds that group, else empty,
    as through the `group_N` join. A cohort holds the event's person when it holds the override of the event's distinct
    id, or, with no override, the person the event stored."""

    def __init__(self, reads_person_overrides: bool) -> None:
        super().__init__()
        self._reads_person_overrides = reads_person_overrides

    def visit_field(self, node: ast.Field) -> ast.Expr:
        match node.chain:
            case [str(table), "key"] if (group := _GROUP_TABLE.fullmatch(table)) is not None:
                index = int(group.group(1))
                return parse_expr(
                    "if({key} IN (SELECT key FROM groups WHERE index = {index}), {key}, '')",
                    placeholders={"key": ast.Field(chain=[f"$group_{index}"]), "index": ast.Constant(value=index)},
                )
        return super().visit_field(node)

    def visit_compare_operation(self, node: ast.CompareOperation) -> ast.Expr:
        cohort_ops = (ast.CompareOperationOp.InCohort, ast.CompareOperationOp.NotInCohort)
        if not (
            self._reads_person_overrides
            and node.op in cohort_ops
            and isinstance(node.left, ast.Field)
            and node.left.chain == ["person_id"]
        ):
            return super().visit_compare_operation(node)

        def in_cohort(person: str) -> ast.CompareOperation:
            return ast.CompareOperation(
                op=ast.CompareOperationOp.InCohort, left=ast.Field(chain=[person]), right=self.visit(node.right)
            )

        member = parse_expr(
            """
            if(
                distinct_id IN (SELECT distinct_id FROM person_distinct_id_overrides),
                distinct_id IN (SELECT distinct_id FROM person_distinct_id_overrides WHERE {overridden_in_cohort}),
                {stored_in_cohort}
            )
            """,
            placeholders={
                "overridden_in_cohort": in_cohort("person_id"),
                "stored_in_cohort": in_cohort("event_person_id"),
            },
        )
        return member if node.op == ast.CompareOperationOp.InCohort else ast.Not(expr=member)


def _filter_expr(team: Team, prop: AnyPropertyFilterDiscriminated) -> ast.Expr:
    # A join under the per-trace grouping makes ClickHouse gather every shard's events on one node before it groups
    # them, so a long range runs out of memory. Group properties other than the key, and person properties a project
    # joins rather than reads from the event, still join.
    try:
        expr = property_to_expr(prop, team)
    except HogQLNotImplementedError as error:
        raise InvalidTraceSelectionError(
            "One of the property filters can't be applied to traces. Change its operator or remove it."
        ) from error
    return _JoinFreeFilters(reads_person_overrides(team)).visit(expr)


def _property_filters(team: Team, selection: TraceSelection) -> list[ast.Expr]:
    return [_filter_expr(team, prop) for prop in filled_property_filters(selection.properties)]


def _search_filter(team: Team, selection: TraceSelection, search: str) -> ast.Expr:
    # Content lives only in ai_events. Event property filters narrow the candidates too, so the cap keeps traces that
    # can still select; other filters and the person scope need joins and person overrides only the events read has.
    bounds = selection.window.read_bounds()
    event_filters = [
        _filter_expr(team, prop)
        for prop in filled_property_filters(selection.properties)
        if isinstance(prop, EventPropertyFilter)
    ]
    candidates = parse_select(
        """
        SELECT trace_id
        FROM posthog.ai_events
        WHERE timestamp >= {start} AND timestamp <= {end}
        GROUP BY trace_id
        HAVING countIf(
            event IN ('$ai_generation', '$ai_embedding')
            AND (input ILIKE {pattern} OR output ILIKE {pattern} OR output_choices ILIKE {pattern})
        ) > 0 AND countIf({event_filters}) > 0
        ORDER BY max(timestamp) DESC
        LIMIT {candidate_limit}
        """,
        placeholders={
            "start": ast.Constant(value=bounds.start),
            "end": ast.Constant(value=bounds.end),
            "pattern": ast.Constant(value=f"%{_escape_like_pattern(search)}%"),
            "event_filters": _all(event_filters),
            "candidate_limit": ast.Constant(value=SEARCH_CANDIDATE_TRACE_LIMIT),
        },
    )
    return ast.CompareOperation(
        op=ast.CompareOperationOp.GlobalIn,
        left=ast.Field(chain=["properties", "$ai_trace_id"]),
        right=candidates,
    )


def _event_condition(team: Team, selection: TraceSelection) -> ast.Expr:
    bounds = selection.window.read_bounds()
    exprs: list[ast.Expr] = [
        parse_expr(
            """
            event IN {events}
            AND timestamp >= {start} AND timestamp <= {end}
            AND isNotNull(properties.$ai_trace_id) AND properties.$ai_trace_id != ''
            """,
            placeholders={
                "events": _events_in(AI_TRACE_EVENTS),
                "start": ast.Constant(value=bounds.start),
                "end": ast.Constant(value=bounds.end),
            },
        )
    ]
    if filters_test_accounts(team, selection):
        exprs.extend(_filter_expr(team, prop) for prop in team.test_account_filters or [])
    if not selection.include_support_traces:
        exprs.append(not_impersonated())
    exprs.extend(_group_scope(selection))
    if selection.session_id is not None:
        exprs.append(names_session(EVENTS_COLUMNS, [selection.session_id]))
    search = (selection.search or "").strip()
    if search:
        exprs.append(_search_filter(team, selection, search))
    return _all(exprs)


def counted_events(team: Team, selection: TraceSelection) -> ast.Expr:
    """The events of the selection's window, with its read buffer, that a read over the selection counts: the AI
    events of traces past the test account filters and the support rule, in the group and session it names. Which
    trace each one counts for is `period_membership`'s. Leaves out the trace search."""
    return _event_condition(team, replace(selection, search=None))


def _membership_events(team: Team, selection: TraceSelection, window: TraceWindow) -> ast.Expr:
    return counted_events(team, replace(selection, window=window))


def trace_hash() -> ast.Expr:
    """A 64-bit hash of the event's trace id."""
    return parse_expr("cityHash64(properties.$ai_trace_id)")


def _in_traces_holding(events: ast.Expr, holding: ast.Expr) -> ast.Expr:
    """The events of the traces with an event that both `events` and `holding` match, matched by a hash of the trace
    id, so a trace whose hash collides with a matching trace's passes too."""
    # A trace's events can sit on several shards, so the shards all match against one set the initiator reads.
    # Probing every event against a hash set costs far less than against a set of trace id strings.
    return ast.CompareOperation(
        op=ast.CompareOperationOp.GlobalIn,
        left=trace_hash(),
        right=parse_select(
            "SELECT DISTINCT {trace_hash} FROM events WHERE {events} AND {holding}",
            placeholders={"trace_hash": trace_hash(), "events": events, "holding": holding},
        ),
    )


def _in_period(team: Team, selection: TraceSelection, window: TraceWindow, in_bounds: ast.Expr) -> ast.Expr:
    aggregate = grouped_within(in_bounds)
    filters = _property_filters(team, selection)
    return _all(
        [
            trace_has(
                aggregate, parse_expr("event IN {events}", placeholders={"events": _events_in(TRACE_EVENT_NAMES)})
            ),
            *([trace_has(aggregate, _all(filters))] if filters else []),
            *(trace_has(aggregate, event) for event in _trace_scope_events(selection)),
            parse_expr(
                "{first} <= {end} AND {last} >= {start}",
                placeholders={
                    "first": trace_first_timestamp(EVENTS_COLUMNS, aggregate),
                    "last": aggregate("maxIf", [EVENTS_COLUMNS.timestamp, ast.Constant(value=True)]),
                    "start": ast.Constant(value=window.start),
                    "end": ast.Constant(value=window.end),
                },
            ),
        ]
    )


def _in_current_read(window: TraceWindow) -> ast.Expr:
    return parse_expr("timestamp >= {start}", placeholders={"start": ast.Constant(value=window.read_bounds().start)})


def _in_previous_read(previous: TraceWindow) -> ast.Expr:
    return parse_expr("timestamp <= {end}", placeholders={"end": ast.Constant(value=previous.read_bounds().end)})


def period_traces(
    team: Team,
    selection: TraceSelection,
    previous: TraceWindow | None,
    *,
    key: ast.Alias,
    holding: ast.Expr | None,
    values: Callable[[Aggregate], Mapping[str, ast.Expr]] = lambda _aggregate: {},
) -> ast.SelectQuery:
    """One row per trace of the selection's window or of `previous`, grouped by `key`, with `in_current`,
    `in_previous` and the trace's `values`, each over the events of the one period it counts for, the current period
    when it is in both. Each period holds its traces under the traces list's rules. With `holding`, only the traces with
    an event `holding` matches, matched by a hash of the trace id.

    The test account filters and the support rule drop events before anything else, as in the traces list, so only
    the events the list keeps set a trace's span and match its filters. Leaves out the trace search."""
    window = selection.window
    span = window if previous is None else TraceWindow(start=previous.start, end=window.end)
    events = [_membership_events(team, selection, span)]
    if holding is not None:
        events.append(_in_traces_holding(events[0], holding))
    current_read = _in_current_read(window)
    query = parse_select(
        """
        SELECT {key}, {in_current} AS in_current, {in_previous} AS in_previous
        FROM events
        WHERE {events}
        GROUP BY {key_name}
        HAVING in_current OR in_previous
        """,
        placeholders={
            "key": key,
            "key_name": ast.Field(chain=[key.alias]),
            "in_current": _in_period(team, selection, window, current_read),
            "in_previous": ast.Constant(value=False)
            if previous is None
            else _in_period(team, selection, previous, _in_previous_read(previous)),
            "events": _all(events),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    current_values = values(grouped_within(current_read))
    previous_values = {} if previous is None else values(grouped_within(_in_previous_read(previous)))
    query.select.extend(
        ast.Alias(
            alias=name,
            expr=parse_expr(
                "if(in_current, {current}, {previous})",
                placeholders={"current": value, "previous": previous_values[name]},
            )
            if previous_values
            else value,
        )
        for name, value in current_values.items()
    )
    return query


def period_membership(
    team: Team,
    selection: TraceSelection,
    previous: TraceWindow | None,
    *,
    holding: ast.Expr | None,
    with_persons: bool = False,
) -> ast.SelectQuery:
    """`period_traces` by trace id, so a caller joins the rows back by the trace id itself. `with_persons` adds
    `persons`: the identified persons with an event of the trace in the selection's window, the persons the person
    scope holds the trace for."""
    query = period_traces(
        team,
        selection,
        previous,
        key=ast.Alias(alias="trace_id", expr=ast.Field(chain=["properties", "$ai_trace_id"])),
        holding=holding,
    )
    if with_persons:
        query.select.append(
            ast.Alias(
                alias="persons",
                expr=parse_expr(
                    "groupUniqArrayIf(person_id, {in_current_read} AND NOT {anonymous})",
                    placeholders={
                        "in_current_read": _in_current_read(selection.window),
                        "anonymous": event_anonymous(EVENTS_COLUMNS),
                    },
                ),
            )
        )
    return query


def matching_events_condition(team: Team, selection: TraceSelection) -> ast.Expr:
    """The events that match the selection each on their own: AI trace events in the window's read bounds, under the
    selection's test-account switch, support rule and event-level narrowing, that match every property filter and
    every scope. A read that groups events by something other than the trace applies the filters and scopes with it."""
    return _all(
        [_event_condition(team, selection), *_property_filters(team, selection), *_trace_scope_events(selection)]
    )


def grouped_traces(team: Team, selection: TraceSelection, extra: dict[str, ast.Expr]) -> ast.SelectQuery:
    """One row per trace the selection holds, with `trace_id`, `first_timestamp`, `last_timestamp` and the `extra`
    per-trace aggregates. A trace belongs when it overlaps the window, so every read over it counts the same traces.

    One session's selection groups only the events that name the session, so its traces sit at the earliest of those
    and a page of the session never groups the rest of its traces' events."""
    event_condition = _event_condition(team, selection)
    scope_events = _trace_scope_events(selection)
    if scope_events:
        # Grouping only the traces one scope holds reads far less than grouping every trace in the window. The scope
        # tests below still decide: they drop a trace a hash collision lets through, and one another scope misses.
        event_condition = _all([event_condition, _in_traces_holding(counted_events(team, selection), scope_events[0])])
    query = parse_select(
        """
        SELECT
            properties.$ai_trace_id AS trace_id,
            min(timestamp) AS first_timestamp,
            max(timestamp) AS last_timestamp
        FROM events
        WHERE {event_condition}
        GROUP BY trace_id
        HAVING countIf(event IN {trace_events}) > 0
            AND countIf({filters}) > 0
            AND {trace_scopes}
            AND first_timestamp <= {window_end}
            AND last_timestamp >= {window_start}
        """,
        placeholders={
            "event_condition": event_condition,
            "trace_events": _events_in(TRACE_EVENT_NAMES),
            "filters": _all(_property_filters(team, selection)),
            "trace_scopes": _all(_trace_scopes(selection)),
            "window_start": ast.Constant(value=selection.window.start),
            "window_end": ast.Constant(value=selection.window.end),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    query.select.extend(ast.Alias(alias=name, expr=expr) for name, expr in extra.items())
    return query


def load_trace_count(team: Team, user: User | None, selection: TraceSelection) -> int:
    """How many traces the traces list holds for the selection, before its quick filter."""
    query = parse_select("SELECT count() FROM {traces}", {"traces": grouped_traces(team, selection, {})})
    [[count]] = execute_selection(team, user, selection, query, TRACE_COUNT_QUERY_NAME)
    return count


def _page_source(team: Team, selection: TraceSelection, reviewed_trace_ids: frozenset[str]) -> ast.SelectQuery:
    if selection.session_id is not None:
        return grouped_traces(team, selection, {})
    return grouped_traces(
        team,
        selection,
        {
            "has_error": trace_errored(EVENTS_COLUMNS, grouped),
            "has_feedback": parse_expr(
                "countIf(event IN {feedback_events}) > 0",
                placeholders={"feedback_events": _events_in(FEEDBACK_EVENT_NAMES)},
            ),
            # Not named `needs_review`: the outer query's count alias of that name would shadow this column in ClickHouse.
            "has_issue": parse_expr(
                "has_error AND trace_id NOT IN {reviewed}",
                placeholders={"reviewed": ast.Constant(value=sorted(reviewed_trace_ids))},
            ),
        },
    )


def _sort_key_ms(selection: TraceSelection) -> ast.Expr:
    # HogQL has no microsecond epoch function, so a page orders by the millisecond of the first event and breaks ties
    # by trace id, and the cursor compares on the same key.
    first_ms = parse_expr("toUnixTimestamp64Milli(first_timestamp)")
    if selection.order == "oldest_first":
        return first_ms
    return ast.Call(name="negate", args=[first_ms])


def _key(selection: TraceSelection) -> ast.Tuple:
    return ast.Tuple(exprs=[_sort_key_ms(selection), ast.Field(chain=["trace_id"])])


def _position_key(selection: TraceSelection, position: TracePosition) -> ast.Tuple:
    sort_key = position.sort_key if selection.order == "oldest_first" else -position.sort_key
    return ast.Tuple(exprs=[ast.Constant(value=sort_key), ast.Constant(value=position.trace_id)])


def _compare_key(selection: TraceSelection, op: ast.CompareOperationOp, bound: ast.Expr) -> ast.CompareOperation:
    return ast.CompareOperation(op=op, left=_key(selection), right=bound)


def _quick_filter_fact(selection: TraceSelection) -> list[ast.Expr]:
    if selection.quick_filter is None:
        return []
    return [ast.Field(chain=[_QUICK_FILTER_FACTS[selection.quick_filter]])]


def _counted(selection: TraceSelection) -> bool:
    return selection.session_id is None


def _rows_after_query(
    team: Team,
    selection: TraceSelection,
    after: TracePosition | None,
    take: int,
    reviewed_trace_ids: frozenset[str],
) -> ast.SelectQuery | ast.SelectSetQuery:
    counted = _counted(selection)
    in_page = _quick_filter_fact(selection)
    at_or_before_bound: ast.Expr = ast.Constant(value=False)
    if after is not None:
        bound = _position_key(selection, after)
        in_page.append(_compare_key(selection, ast.CompareOperationOp.Gt, bound))
        at_or_before_bound = _all(
            [*_quick_filter_fact(selection), _compare_key(selection, ast.CompareOperationOp.LtEq, bound)]
        )
    return parse_select(
        """
        SELECT
            groupArraySortedIf({take})(tuple({sort_key_ms}, trace_id, first_timestamp), {in_page}) AS page,
            {total} AS total,
            {errors} AS errors,
            {feedback} AS feedback,
            {needs_review} AS needs_review,
            argMaxIf(tuple(trace_id, first_timestamp), {key}, {at_or_before_bound}) AS previous,
            countIf({at_or_before_bound}) > 0 AS has_previous
        FROM {traces}
        """,
        placeholders={
            "take": ast.Constant(value=take),
            "sort_key_ms": _sort_key_ms(selection),
            "key": _key(selection),
            "in_page": _all(in_page),
            "total": parse_expr("count()") if counted else ast.Constant(value=None),
            "errors": parse_expr("countIf(has_error)") if counted else ast.Constant(value=None),
            "feedback": parse_expr("countIf(has_feedback)") if counted else ast.Constant(value=None),
            "needs_review": parse_expr("countIf(has_issue)") if counted else ast.Constant(value=None),
            "at_or_before_bound": at_or_before_bound,
            "traces": _page_source(team, selection, reviewed_trace_ids),
        },
    )


def _rows_before_query(
    team: Team, selection: TraceSelection, before: TracePosition, take: int, reviewed_trace_ids: frozenset[str]
) -> ast.SelectQuery:
    query = parse_select(
        """
        SELECT trace_id, first_timestamp
        FROM {traces}
        WHERE {before_bound}
        ORDER BY {sort_key_ms} DESC, trace_id DESC
        LIMIT {take}
        """,
        placeholders={
            "traces": _page_source(team, selection, reviewed_trace_ids),
            "before_bound": _all(
                [
                    *_quick_filter_fact(selection),
                    _compare_key(selection, ast.CompareOperationOp.Lt, _position_key(selection, before)),
                ]
            ),
            "sort_key_ms": _sort_key_ms(selection),
            "take": ast.Constant(value=take),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    return query


def _keyed_traces(team: Team, selection: TraceSelection, reviewed_trace_ids: frozenset[str]) -> ast.SelectQuery:
    query = parse_select(
        "SELECT trace_id, first_timestamp, {sort_key_ms} AS sort_key FROM {traces} WHERE {quick_filter}",
        placeholders={
            "sort_key_ms": _sort_key_ms(selection),
            "traces": _page_source(team, selection, reviewed_trace_ids),
            "quick_filter": _all(_quick_filter_fact(selection)),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    return query


def _rows_around_query(
    team: Team, selection: TraceSelection, trace_id: str, takes: AroundTakes, reviewed_trace_ids: frozenset[str]
) -> ast.SelectQuery:
    # The anchor's key is read first, so each side is a top-N read and no side sorts the whole selection. A missing
    # anchor has a null key, which leaves the before side empty.
    anchor = ast.Constant(value=trace_id)
    anchor_sort_key = parse_select(
        "SELECT sort_key FROM {keyed} WHERE trace_id = {anchor}",
        placeholders={"keyed": _keyed_traces(team, selection, reviewed_trace_ids), "anchor": anchor},
    )
    query = parse_select(
        """
        SELECT before_anchor, trace_id, first_timestamp, sort_key
        FROM (
            SELECT * FROM (
                SELECT true AS before_anchor, trace_id, first_timestamp, sort_key
                FROM {keyed}
                WHERE tuple(sort_key, trace_id) < tuple({anchor_sort_key}, {anchor})
                ORDER BY sort_key DESC, trace_id DESC
                LIMIT {before}
            )
            UNION ALL
            SELECT * FROM (
                SELECT false AS before_anchor, trace_id, first_timestamp, sort_key
                FROM {keyed}
                WHERE isNull({anchor_sort_key}) OR tuple(sort_key, trace_id) >= tuple({anchor_sort_key}, {anchor})
                ORDER BY sort_key ASC, trace_id ASC
                LIMIT {from_anchor}
            )
        )
        LIMIT {both_sides}
        """,
        placeholders={
            "keyed": _keyed_traces(team, selection, reviewed_trace_ids),
            "anchor_sort_key": anchor_sort_key,
            "anchor": anchor,
            "before": ast.Constant(value=takes.before),
            "from_anchor": ast.Constant(value=takes.from_anchor),
            "both_sides": ast.Constant(value=takes.before + takes.from_anchor),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    return query


def _reads_beyond_posthog_tables(prop: Mapping[str, Any]) -> bool:
    # A virtual revenue property is computed from the project's revenue views, which only the full catalog holds.
    return prop.get("type") in _QUERY_SCOPED_FILTER_TYPES or str(prop.get("key", "")).startswith(
        _VIRTUAL_PROPERTY_PREFIX
    )


def selection_database(team: Team, selection: TraceSelection) -> Database | None:
    """The catalog of PostHog's own tables, which skips loading every warehouse table, when no filter of the selection
    reads beyond them. None when one does, so the read loads the full catalog."""
    test_account_filters = (team.test_account_filters or []) if filters_test_accounts(team, selection) else []
    filters = [prop.model_dump() for prop in selection.properties] + list(test_account_filters)
    if any(_reads_beyond_posthog_tables(prop) for prop in filters):
        return None
    return Database.create_for_posthog_tables(team, group_types=get_group_types_for_project(team.project_id))


def execute_selection(
    team: Team,
    user: User | None,
    selection: TraceSelection,
    query: ast.SelectQuery | ast.SelectSetQuery,
    name: str,
    *,
    list_time_limit: bool = True,
) -> list[Any]:
    """Runs a read over the selection's traces with the catalog its filters need. A list's read stops at the lists'
    time limit, and any other read at the general query time limit."""
    with tags_context(product=Product.LLM_ANALYTICS):
        tag_queries(name=name)
        response = execute_hogql_query(
            query=query,
            team=team,
            user=user,
            query_type=name,
            workload=Workload.ONLINE,
            context=HogQLContext(
                team_id=team.pk,
                user=user,
                database=selection_database(team, selection),
                property_type_overrides=EVENTS_FALLBACK_PROPERTY_TYPE_OVERRIDES,
            ),
            settings=HogQLGlobalSettings(max_execution_time=_SELECTION_QUERY_SECONDS, timeout_overflow_mode="throw")
            if list_time_limit
            else HogQLGlobalSettings(timeout_overflow_mode="throw"),
        )
    return list(response.results or [])


def _query_name(selection: TraceSelection, suffix: str = "") -> str:
    base = SESSION_SELECTION_QUERY_NAME if selection.session_id is not None else SELECTION_QUERY_NAME
    return f"{base}{suffix}"


def _position(trace_id: str, first_timestamp: datetime) -> TracePosition:
    return TracePosition(trace_id=trace_id, first_timestamp=first_timestamp.astimezone(UTC))


def load_rows_after(
    team: Team,
    user: User | None,
    selection: TraceSelection,
    *,
    after: TracePosition | None,
    take: int,
    reviewed_trace_ids: frozenset[str] = frozenset(),
) -> SelectionRead:
    """Up to `take` of the selection's rows after `after` in its order, or from its first row, with the nearest row at
    or before `after` and the selection's counts. One session's selection reads no counts. Needs review, as a view and
    as a count, leaves out the traces in `reviewed_trace_ids`."""
    [[page, total, errors, feedback, needs_review, (previous_id, previous_first), has_previous]] = execute_selection(
        team,
        user,
        selection,
        _rows_after_query(team, selection, after, take, reviewed_trace_ids),
        _query_name(selection),
    )
    return SelectionRead(
        rows=RowsAfter(
            positions=tuple(_position(trace_id, first_timestamp) for _, trace_id, first_timestamp in page),
            previous=_position(previous_id, previous_first) if has_previous else None,
        ),
        counts=SelectionCounts(total=total, errors=errors, feedback=feedback, needs_review=needs_review)
        if _counted(selection)
        else None,
    )


def load_rows_before(
    team: Team,
    user: User | None,
    selection: TraceSelection,
    *,
    before: TracePosition,
    take: int,
    reviewed_trace_ids: frozenset[str] = frozenset(),
) -> RowsBefore:
    """Up to `take` of the selection's rows before `before` in its order, the nearest first."""
    results = execute_selection(
        team,
        user,
        selection,
        _rows_before_query(team, selection, before, take, reviewed_trace_ids),
        _query_name(selection, BEFORE_QUERY_SUFFIX),
    )
    return RowsBefore(positions=tuple(_position(trace_id, first_timestamp) for trace_id, first_timestamp in results))


def load_rows_around(
    team: Team,
    user: User | None,
    selection: TraceSelection,
    *,
    trace_id: str,
    takes: AroundTakes,
    reviewed_trace_ids: frozenset[str] = frozenset(),
) -> RowsAround:
    """Up to `takes.before` of the selection's rows before the trace, the nearest first, and up to `takes.from_anchor`
    rows from the trace on, in one read that finds the trace by its id. Without the trace in the selection, the rows
    from the selection's first row on."""
    results = execute_selection(
        team,
        user,
        selection,
        _rows_around_query(team, selection, trace_id, takes, reviewed_trace_ids),
        _query_name(selection, AROUND_QUERY_SUFFIX),
    )
    # Rows arrive in no set order, so each side is put back in key order.
    before = sorted((row for row in results if row[0]), key=lambda row: (row[3], row[1]), reverse=True)
    from_anchor = sorted((row for row in results if not row[0]), key=lambda row: (row[3], row[1]))
    return RowsAround(
        before=tuple(_position(row[1], row[2]) for row in before),
        from_anchor=tuple(_position(row[1], row[2]) for row in from_anchor),
    )
