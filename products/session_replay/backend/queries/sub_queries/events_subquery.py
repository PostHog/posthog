from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Optional, cast

import posthoganalytics
from dateutil.relativedelta import relativedelta
from prometheus_client import Counter
from rest_framework.exceptions import ValidationError

from posthog.schema import (
    ActionsNode,
    DataWarehouseNode,
    EventMatchScope,
    EventPropertyFilter,
    EventsNode,
    HogQLPropertyFilter,
    HogQLQueryModifiers,
    PersonsOnEventsMode,
    PropertyOperator,
    RecordingsQuery,
)

from posthog.hogql import ast
from posthog.hogql.database.schema.util.where_clause_extractor import is_nondeterministic_function
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import property_to_expr
from posthog.hogql.query import execute_hogql_query, tracer
from posthog.hogql.visitor import TraversingVisitor, clone_expr

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.constants import TREND_FILTER_TYPE_ACTIONS, TREND_FILTER_TYPE_DATA_WAREHOUSE, TREND_FILTER_TYPE_EVENTS
from posthog.dataclasses import frozen
from posthog.models import Team, User
from posthog.ph_client import feature_enabled_or_false, get_feature_flag_or_none
from posthog.types import AnyPropertyFilter
from posthog.utils import get_instance_region

from products.actions.backend.facade.api import get_action
from products.actions.backend.facade.contracts import ActionNotFound
from products.event_definitions.backend.models import EventProperty
from products.session_replay.backend.queries.sub_queries.base_query import SessionRecordingsListingBaseQuery
from products.session_replay.backend.queries.sub_queries.group_key_resolver import (
    GroupKeyLookupBudget,
    resolved_group_key_expr,
    resolved_hogql_group_key_expr,
)
from products.session_replay.backend.queries.utils import (
    INVERSE_OPERATOR_FOR,
    SessionRecordingQueryResult,
    _entity_to_expr,
    _node_from_entity,
    is_anonymous_cohort_fix_enabled,
    is_cohort_property,
    is_event_property,
    is_group_property,
    is_negative_prop,
    is_person_property,
)

ENTITY_TYPES_WITH_NODES = frozenset(
    {TREND_FILTER_TYPE_ACTIONS, TREND_FILTER_TYPE_DATA_WAREHOUSE, TREND_FILTER_TYPE_EVENTS}
)

# Cap on the negative blocklist subquery, kept for memory safety. Sessions past the cap
# are silently not excluded, so hitting it is observed by check_negative_blocklist_truncation.
NEGATIVE_BLOCKLIST_LIMIT = 1_000_000

REPLAY_NEGATIVE_BLOCKLIST_TRUNCATED_COUNTER = Counter(
    "replay_negative_blocklist_truncated",
    "A replay exclusion blocklist hit its row cap, so some sessions were not excluded from the results",
)

# Allow for the delay between an event and the recorder's first or last snapshot.
RECORDING_MATCH_MARGIN_MINUTES = 1
COMBINED_EVENT_FILTERS_FLAG = "replay-combined-event-filters"
# Matches an event filter to a recording through the event's person and time when the event
# carries no $session_id, as server-side events usually do.
UNSESSIONED_EVENTS_FLAG = "replay-match-unsessioned-events"
# The match reads the distinct id mapping of every recorded person and their events in range,
# so a listing over a longer range does not use it.
UNSESSIONED_EVENTS_MAX_RANGE_DAYS = 7
# Explicit session ids bound the match to one page or one recording. A pinned playlist loads up to
# 100 at once, and some callers, such as the comment search, pass every id they find.
UNSESSIONED_EVENTS_MAX_SESSION_IDS = 100
# The SDK caps a session at 24 hours, plus an hour for clock skew. A bad end time far in the
# future would otherwise expand one recording into a row for each hour up to it.
UNSESSIONED_RECORDING_MAX_HOURS = 25
EVENTS_SUBQUERY_ROW_LIMIT = 1_000_000
MATCHING_EVENTS_LIMIT = 10_000


class _CandidateUnsafeFinder(TraversingVisitor):
    """Finds a part of a filter the candidate scan should not evaluate.

    That is a part that is random or row-unstable, so a second evaluation could disagree with the
    events scan, or one that reads a team-wide person or cohort table, which the events scan
    already reads once. Person properties only count when they are joined: on a persons-on-events
    team they are an events column, the cheapest selective part of the filter.
    """

    def __init__(self, person_properties_joined: bool) -> None:
        super().__init__()
        self.found = False
        self.person_properties_joined = person_properties_joined

    def visit_call(self, node: ast.Call) -> None:
        # matchesAction expands in the resolver, after this visit, so its action's predicate is unseen.
        if is_nondeterministic_function(node.name) or node.name == "matchesAction":
            self.found = True
        super().visit_call(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        # A subquery can pick rows unstably, for example LIMIT without ORDER BY.
        self.found = True

    def visit_field(self, node: ast.Field) -> None:
        if self.person_properties_joined and node.chain and node.chain[0] == "person":
            self.found = True
        super().visit_field(node)

    def visit_compare_operation(self, node: ast.CompareOperation) -> None:
        if node.op in (ast.CompareOperationOp.InCohort, ast.CompareOperationOp.NotInCohort):
            self.found = True
        super().visit_compare_operation(node)


def _stable_superset(expr: ast.Expr, person_properties_joined: bool = True) -> ast.Expr:
    """A filter that keeps every row `expr` can keep, with the parts the candidate scan should skip made true.

    Only those parts widen, so an action's event name still bounds the scan. The events scan
    applies the whole filter, so a wider candidate set does not change which events match.
    """
    if isinstance(expr, ast.And | ast.Or):
        parts = [_stable_superset(part, person_properties_joined) for part in expr.exprs]
        is_true = [isinstance(part, ast.Constant) and part.value is True for part in parts]
        if isinstance(expr, ast.Or):
            return ast.Constant(value=True) if any(is_true) else ast.Or(exprs=parts)
        kept = [part for part, true in zip(parts, is_true) if not true]
        if not kept:
            return ast.Constant(value=True)
        return kept[0] if len(kept) == 1 else ast.And(exprs=kept)
    unsafe = _CandidateUnsafeFinder(person_properties_joined)
    unsafe.visit(expr)
    return ast.Constant(value=True) if unsafe.found else expr


# Modes where events.person_id is resolved through person_distinct_id_overrides, so it follows
# a person merge instead of reporting whoever the event was attributed to at ingest.
PERSON_ID_OVERRIDE_MODES = frozenset(
    {
        PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
        PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
    }
)

# Person properties eligible for hybrid query optimization
# These are high-selectivity identity properties where the three-stage query provides value
HYBRID_QUERY_ELIGIBLE_PROPERTIES = {
    "email",
    "name",
    "username",
    "user_id",
    "external_id",
    "distinct_id",
}


def _event_session_id_field() -> ast.Field:
    return ast.Field(chain=["properties", "$session_id"])


def get_negative_entity_properties(
    entities: list[EventsNode | ActionsNode | DataWarehouseNode],
) -> list[AnyPropertyFilter]:
    negative_props: list[AnyPropertyFilter] = []
    for entity in entities:
        if isinstance(entity, DataWarehouseNode) or not entity.properties:
            continue
        for prop in entity.properties:
            if is_negative_prop(prop):
                negative_props.append(prop)
    return negative_props


@frozen
class UnsessionedFilter:
    # A filter's predicate as the sessioned scan uses it, compared by identity.
    gathered: ast.Expr
    unsessioned: ast.Expr


@frozen
class NamedEventPredicate:
    named_event: ast.Expr
    predicate: ast.Expr


@frozen
class GatheredExprs:
    exprs: list[ast.Expr]
    hybrid_query: Optional[ast.SelectQuery]
    unsessioned_filters: list[UnsessionedFilter]


@frozen
class SessionIdMatchPlan:
    queries: list[ast.SelectQuery]
    strategy: Literal["separate", "combined"]
    filter_count: int
    # Filters that carry an event property. When 0 < this < filter_count, the combined scan also
    # reads properties for the plain event filters, which the separate scans never needed.
    property_filter_count: int
    combined_eligible: bool
    # Event filters and top-level event property filters that also match events without a
    # session id, by person and time.
    unsessioned_filter_count: int


class ReplayFiltersEventsSubQuery(SessionRecordingsListingBaseQuery):
    def __init__(
        self,
        team: Team,
        query: RecordingsQuery,
        allow_event_property_expansion: bool = False,
        hogql_query_modifiers: Optional[HogQLQueryModifiers] = None,
        sample_factor: Optional[float] = None,
        events_timestamp_floor: Optional[datetime] = None,
        resolve_group_properties: ClickHouseUser | None = None,
        user: User | None = None,
        group_key_budget: GroupKeyLookupBudget | None = None,
    ):
        super().__init__(team, query)
        self._hogql_query_modifiers = hogql_query_modifiers
        self._allow_event_property_expansion = allow_event_property_expansion
        self._sample_factor = sample_factor
        # Extra lower bound on positive events scans; only ever narrows the date-range bound. For
        # callers that re-run often over a wide session window. Exclusion blocklists never apply it,
        # since a truncated blocklist would under-exclude.
        self._events_timestamp_floor = events_timestamp_floor
        self._resolve_group_properties = resolve_group_properties
        self._user = user
        self._group_key_budget = group_key_budget
        self.emitted_sampled_subquery = False

    def _events_join(self, sample: bool = True, scope_session_ids: list[str] | None = None) -> ast.JoinExpr:
        join = ast.JoinExpr(table=ast.Field(chain=["events"]))
        # Only positive session-selectors sample; a sampled exclusion blocklist would under-exclude.
        if sample and self._sample_factor is not None:
            join.sample = ast.SampleExpr(sample_value=ast.RatioExpr(left=ast.Constant(value=self._sample_factor)))
            self.emitted_sampled_subquery = True
        if self._query.event_match_scope == EventMatchScope.RECORDING:
            join.next_join = ast.JoinExpr(
                # GLOBAL: the initiator builds the per-recording bounds once and ships them to each
                # shard. Without it every shard would fan the replay scan out across the cluster again.
                join_type="GLOBAL INNER JOIN",
                table=self._recording_bounds_query(scope_session_ids=scope_session_ids),
                alias="recording_bounds",
                constraint=ast.JoinConstraint(
                    expr=parse_expr("recording_bounds.session_id = events.properties.$session_id"),
                    constraint_type="ON",
                ),
            )
        return join

    def _recording_scope(self, scope_session_ids: list[str] | None = None) -> ast.Expr:
        session_ids = scope_session_ids if scope_session_ids is not None else self._query.session_ids
        if session_ids is not None:
            return parse_expr(
                "s.session_id IN {session_ids} AND s.min_first_timestamp >= {date_from}",
                placeholders={
                    "session_ids": ast.Constant(value=session_ids),
                    "date_from": ast.Constant(value=datetime.now(UTC) - relativedelta(years=5)),
                },
            )
        # Include adjacent segments because a recording can cross either date boundary. One day of
        # slack covers the SDK's 24-hour session cap; a wider window would grow the GLOBAL-shipped
        # bounds set for every query to cover only sessions no conforming SDK records.
        return parse_expr(
            "s.min_first_timestamp >= {date_from} AND s.min_first_timestamp <= {date_to}",
            placeholders={
                "date_from": ast.Constant(value=self.query_date_range.date_from() - timedelta(days=1)),
                "date_to": ast.Constant(value=self.query_date_range.date_to() + timedelta(days=1)),
            },
        )

    def _recording_bounds_query(self, scope_session_ids: list[str] | None = None) -> ast.SelectQuery:
        query = parse_select(
            """
            SELECT s.session_id AS session_id,
                   min(s.min_first_timestamp) AS window_start,
                   max(s.max_last_timestamp) AS window_end
            FROM raw_session_replay_events AS s
            WHERE {scope}
            GROUP BY s.session_id
            """,
            placeholders={"scope": self._recording_scope(scope_session_ids)},
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _matches_unsessioned_events(self) -> bool:
        if (
            # Recording scope already bounds each event by its own session's recording window.
            self._query.event_match_scope == EventMatchScope.RECORDING
            # Sampling protects large teams, and this match does not sample.
            or self._sample_factor is not None
            # Exclusions remove sessions by session id only, so a time match could keep a recording
            # that an excluded event without a session id should remove.
            or self.negated_entities
            or self._collect_negative_properties()
            # A HogQL filter has no operator, so whether it excludes events can't be read from it.
            or self._has_hogql_property()
            # Without an event or action filter there is no event to match by time.
            or not self.entities
            or all(isinstance(entity, DataWarehouseNode) for entity in self.entities)
            or (self._query.session_ids is None and self._date_range_days() > UNSESSIONED_EVENTS_MAX_RANGE_DAYS)
            or (
                self._query.session_ids is not None
                and len(self._query.session_ids) > UNSESSIONED_EVENTS_MAX_SESSION_IDS
            )
        ):
            return False
        return feature_enabled_or_false(
            UNSESSIONED_EVENTS_FLAG, str(self._team.id), only_evaluate_locally=True, send_feature_flag_events=False
        ) and (
            # Checked after the flag, because it loads each action from Postgres. A filter that names
            # no event would scan every event of the team in the window.
            self._entities_name_their_events()
        )

    def _entities_name_their_events(self) -> bool:
        for entity in self.entities:
            if isinstance(entity, EventsNode) and entity.event is None:
                return False
            if isinstance(entity, ActionsNode):
                try:
                    action = get_action(action_id=entity.id, project_id=self._team.project_id)
                except ActionNotFound:
                    return False
                step_events = action.get_step_events()
                if not step_events or not all(step_events):
                    return False
        return True

    def _has_hogql_property(self) -> bool:
        entity_properties = [
            prop
            for entity in self.entities
            if not isinstance(entity, DataWarehouseNode)
            for prop in entity.properties or []
        ]
        return any(
            getattr(prop, "type", None) == "hogql" for prop in [*(self._query.properties or []), *entity_properties]
        )

    def _date_range_days(self) -> int:
        return (self.query_date_range.date_to().date() - self.query_date_range.date_from().date()).days

    @staticmethod
    def _global_in(field: str, subquery: ast.SelectQuery | ast.SelectSetQuery) -> ast.CompareOperation:
        # GLOBAL: the initiator builds each set once and ships it, so no shard runs the scan of
        # a distributed table again.
        return ast.CompareOperation(op=ast.CompareOperationOp.GlobalIn, left=ast.Field(chain=[field]), right=subquery)

    def _recorded_distinct_ids(self) -> ast.SelectQuery:
        return cast(
            ast.SelectQuery,
            parse_select(
                "SELECT s.distinct_id FROM raw_session_replay_events AS s WHERE {scope}",
                placeholders={"scope": self._recording_scope()},
            ),
        )

    def _person_keys(self, distinct_ids: ast.SelectQuery | ast.SelectSetQuery) -> ast.SelectQuery | ast.SelectSetQuery:
        """A key for the current person of each of `distinct_ids`, and one for each recorded distinct id.

        The lookup is by distinct id, which leads the mapping's sort key. A recorded distinct id
        also keys on itself, so a distinct id without a person (for example with
        `$process_person_profile` off) still matches its own events. A distinct id has one person
        at a time, so the extra key never matches a different person. The column names are unique,
        so a join to the events table does not make the event filter's `distinct_id` or
        `person_id` ambiguous.
        """
        current_persons = parse_select(
            """
            SELECT distinct_id AS mapped_distinct_id, toString(argMax(person_id, version)) AS mapped_person_key
            FROM raw_person_distinct_ids
            WHERE {distinct_ids}
            GROUP BY distinct_id
            HAVING argMax(is_deleted, version) = 0
            """,
            placeholders={"distinct_ids": self._global_in("distinct_id", distinct_ids)},
        )
        recorded_distinct_ids = parse_select(
            """
            SELECT s.distinct_id AS mapped_distinct_id, concat('distinct_id:', s.distinct_id) AS mapped_person_key
            FROM raw_session_replay_events AS s
            WHERE {scope}
            GROUP BY s.distinct_id
            """,
            placeholders={"scope": self._recording_scope()},
        )
        return ast.SelectSetQuery.create_from_queries(
            [cast(ast.SelectQuery, current_persons), cast(ast.SelectQuery, recorded_distinct_ids)], "UNION ALL"
        )

    def _unsessioned_candidate_distinct_ids(self, filter_expr: ast.Expr) -> ast.SelectQuery:
        """The distinct ids that sent a matching event without a session id inside the recording time bounds.

        Starting from the events, not from the recorded persons, keeps the mapping lookups keyed by
        distinct id: no table is sorted by person id, so finding every alias of a recorded person
        reads the team's whole mapping.
        """
        # Evaluated twice, a random or block-dependent filter could drop an id here that matches
        # in the events scan, and a person or cohort filter would read its team-wide table twice.
        # Those parts of the filter are widened to true.
        candidate_filter = _stable_superset(
            filter_expr,
            person_properties_joined=self._team.person_on_events_mode
            in (PersonsOnEventsMode.DISABLED, PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED),
        )
        return ast.SelectQuery(
            select=[ast.Field(chain=["distinct_id"])],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
            where=self._unsessioned_event_predicates(candidate_filter),
            group_by=[ast.Field(chain=["distinct_id"])],
        )

    def _unsessioned_person_mapping(self, filter_expr: ast.Expr) -> ast.SelectQuery:
        """The person key of each candidate distinct id whose person has a recording in scope."""
        query = parse_select(
            """
            SELECT event_person.mapped_distinct_id AS mapped_distinct_id,
                   event_person.mapped_person_key AS mapped_person_key
            FROM {event_persons} AS event_person
            WHERE {recorded}
            """,
            placeholders={
                "event_persons": self._person_keys(self._unsessioned_candidate_distinct_ids(filter_expr)),
                "recorded": ast.CompareOperation(
                    op=ast.CompareOperationOp.GlobalIn,
                    left=ast.Field(chain=["event_person", "mapped_person_key"]),
                    right=cast(
                        ast.SelectQuery,
                        parse_select(
                            "SELECT recording_person.mapped_person_key FROM {recording_persons} AS recording_person",
                            placeholders={"recording_persons": self._person_keys(self._recorded_distinct_ids())},
                        ),
                    ),
                ),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _recording_time_bounds(self) -> list[ast.Expr]:
        """Bound the events scan to the recordings in scope, plus the margin.

        A query with explicit session ids can have no date range, and then nothing else bounds the
        scan. ClickHouse runs each scalar subquery once, so the bounds reach the primary key.
        """
        bounds: list[ast.Expr] = []
        for op, query in (
            (
                ast.CompareOperationOp.GtEq,
                "SELECT subtractMinutes(min(s.min_first_timestamp), {margin}) FROM raw_session_replay_events AS s WHERE {scope}",
            ),
            (
                ast.CompareOperationOp.LtEq,
                "SELECT addMinutes(max(least(s.max_last_timestamp, addHours(s.min_first_timestamp, {max_hours}))), {margin}) FROM raw_session_replay_events AS s WHERE {scope}",
            ),
        ):
            bound = parse_select(
                query,
                placeholders={
                    "margin": ast.Constant(value=RECORDING_MATCH_MARGIN_MINUTES),
                    "max_hours": ast.Constant(value=UNSESSIONED_RECORDING_MAX_HOURS),
                    "scope": self._recording_scope(),
                },
            )
            bounds.append(ast.CompareOperation(op=op, left=ast.Field(chain=["timestamp"]), right=bound))
        return bounds

    def _unsessioned_events_join(self, filter_expr: ast.Expr) -> ast.JoinExpr:
        return ast.JoinExpr(
            table=ast.Field(chain=["events"]),
            next_join=ast.JoinExpr(
                # GLOBAL: the initiator builds the mapping once and ships it to each shard.
                join_type="GLOBAL INNER JOIN",
                table=self._unsessioned_person_mapping(filter_expr),
                alias="event_person",
                constraint=ast.JoinConstraint(
                    expr=parse_expr("event_person.mapped_distinct_id = events.distinct_id"),
                    constraint_type="ON",
                ),
            ),
        )

    def _unsessioned_event_predicates(self, filter_expr: ast.Expr) -> ast.And:
        """Events without a session id that match `filter_expr`, inside the recording time bounds."""
        exprs: list[ast.Expr] = [
            # coalesce, because an absent session id reads as NULL and empty(NULL) is not true.
            parse_expr("coalesce(properties.$session_id, '') = ''"),
            parse_expr("timestamp <= now()"),
            *self._recording_time_bounds(),
            clone_expr(filter_expr),
        ]
        events_date_from = self._events_date_from()
        if events_date_from is not None:
            exprs.append(
                parse_expr("timestamp >= {date_from}", placeholders={"date_from": ast.Constant(value=events_date_from)})
            )
        if self._query.date_to:
            exprs.append(
                parse_expr(
                    "timestamp <= {date_to}",
                    placeholders={"date_to": ast.Constant(value=self.query_date_range.date_to() + timedelta(days=1))},
                )
            )
        return ast.And(exprs=exprs)

    def _unsessioned_events_query(self, filter_expr: ast.Expr) -> ast.SelectQuery:
        """One row per person and minute with matching events that carry no session id.

        The join to the person mapping resolves the event's current person. The minute grouping
        bounds the join to the recording windows for busy persons. There is no row cap here: the
        only cap applies to matched sessions.
        """
        return ast.SelectQuery(
            select=[
                ast.Alias(alias="event_person_key", expr=ast.Field(chain=["event_person", "mapped_person_key"])),
                ast.Alias(alias="first_timestamp", expr=parse_expr("min(timestamp)")),
                ast.Alias(alias="last_timestamp", expr=parse_expr("max(timestamp)")),
                # A row covers one minute, so it falls in one hour.
                ast.Alias(alias="hour_bucket", expr=parse_expr("intDiv(toUnixTimestamp(min(timestamp)), 3600)")),
            ],
            select_from=self._unsessioned_events_join(filter_expr),
            where=self._unsessioned_event_predicates(filter_expr),
            group_by=[
                ast.Field(chain=["event_person", "mapped_person_key"]),
                parse_expr("toStartOfMinute(timestamp)"),
            ],
        )

    def _unsessioned_recording_windows(self) -> ast.SelectQuery:
        """One row per recording in scope and person, with the recording window."""
        windows = parse_select(
            """
            SELECT s.session_id AS session_id,
                   recording_person.mapped_person_key AS person_key,
                   min(s.min_first_timestamp) AS window_start,
                   least(max(s.max_last_timestamp), addHours(min(s.min_first_timestamp), {max_hours})) AS window_end
            FROM raw_session_replay_events AS s
            INNER JOIN {recording_person} AS recording_person ON recording_person.mapped_distinct_id = s.distinct_id
            WHERE {scope}
            GROUP BY s.session_id, recording_person.mapped_person_key
            """,
            placeholders={
                "recording_person": self._person_keys(self._recorded_distinct_ids()),
                "scope": self._recording_scope(),
                "max_hours": ast.Constant(value=UNSESSIONED_RECORDING_MAX_HOURS),
            },
        )
        assert isinstance(windows, ast.SelectQuery)
        assert windows.select_from is not None and windows.select_from.next_join is not None
        # GLOBAL: the initiator builds the mapping once and ships it to each shard.
        windows.select_from.next_join.join_type = "GLOBAL INNER JOIN"
        return windows

    def _unsessioned_recordings_query(self) -> ast.SelectQuery:
        """One row per recording, person, and hour that its window (plus the margin) touches.

        The hour key bounds the join to the event minutes: a person with many recordings and
        many event minutes only pairs the ones in the same hour.
        """
        query = parse_select(
            """
            SELECT session_id, person_key, window_start, window_end,
                   arrayJoin(range(
                       intDiv(toUnixTimestamp(subtractMinutes(window_start, {margin})), 3600),
                       intDiv(toUnixTimestamp(addMinutes(window_end, {margin})), 3600) + 1
                   )) AS hour_bucket
            FROM {windows}
            """,
            placeholders={
                "windows": self._unsessioned_recording_windows(),
                "margin": ast.Constant(value=RECORDING_MATCH_MARGIN_MINUTES),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _unsessioned_sessions_query(self, filter_expr: ast.Expr) -> ast.SelectQuery:
        """Recordings of the person who sent a matching event without a session id, around its time.

        A recording matches when the event falls inside the recording window of one of that
        person's distinct ids. Both sides resolve the person through the current distinct id
        mapping, so a merge after the event is followed in every persons-on-events mode. The
        events join the recording windows before any cap, so only matched sessions count toward
        the limit. The minute grouping can widen the match by up to one minute past the margin.
        """
        query = parse_select(
            """
            SELECT recording.session_id AS session_id
            FROM {unsessioned} AS unsessioned
            INNER JOIN {recording} AS recording
                ON recording.person_key = unsessioned.event_person_key AND recording.hour_bucket = unsessioned.hour_bucket
            WHERE unsessioned.last_timestamp >= subtractMinutes(recording.window_start, {margin})
              AND unsessioned.first_timestamp <= addMinutes(recording.window_end, {margin})
            GROUP BY recording.session_id
            LIMIT {limit}
            """,
            placeholders={
                "unsessioned": self._unsessioned_events_query(filter_expr),
                "recording": self._unsessioned_recordings_query(),
                "margin": ast.Constant(value=RECORDING_MATCH_MARGIN_MINUTES),
                "limit": ast.Constant(value=EVENTS_SUBQUERY_ROW_LIMIT),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _unsessioned_matching_events_query(self, filter_expr: ast.Expr) -> ast.SelectQuery:
        """The ids of events without a session id that put a recording in scope in the listing.

        An event qualifies when it falls inside the recording window (plus the margin) of the
        same person, as in `_unsessioned_sessions_query`.
        """
        events = ast.SelectQuery(
            select=[
                ast.Alias(alias="uuid", expr=ast.Field(chain=["events", "uuid"])),
                ast.Alias(alias="timestamp", expr=ast.Field(chain=["events", "timestamp"])),
                ast.Alias(alias="event_person_key", expr=ast.Field(chain=["event_person", "mapped_person_key"])),
            ],
            select_from=self._unsessioned_events_join(filter_expr),
            where=self._unsessioned_event_predicates(filter_expr),
        )
        query = parse_select(
            """
            SELECT unsessioned.uuid AS uuid, any(unsessioned.timestamp) AS timestamp
            FROM {events} AS unsessioned
            INNER JOIN {recording} AS recording ON recording.person_key = unsessioned.event_person_key
            WHERE unsessioned.timestamp >= subtractMinutes(recording.window_start, {margin})
              AND unsessioned.timestamp <= addMinutes(recording.window_end, {margin})
            GROUP BY unsessioned.uuid
            LIMIT {limit}
            """,
            placeholders={
                "events": events,
                "recording": self._unsessioned_recording_windows(),
                "margin": ast.Constant(value=RECORDING_MATCH_MARGIN_MINUTES),
                "limit": ast.Constant(value=MATCHING_EVENTS_LIMIT),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _with_unsessioned_sessions(self, sessioned: ast.SelectQuery, filter_expr: ast.Expr) -> ast.SelectQuery:
        return ast.SelectQuery(
            select=[ast.Field(chain=["session_id"])],
            select_from=ast.JoinExpr(
                table=ast.SelectSetQuery.create_from_queries(
                    [sessioned, self._unsessioned_sessions_query(filter_expr)], "UNION ALL"
                )
            ),
        )

    def _recording_window_predicates(self) -> list[ast.Expr]:
        if self._query.event_match_scope != EventMatchScope.RECORDING:
            return []
        return [
            parse_expr(
                "events.timestamp >= subtractMinutes(recording_bounds.window_start, {margin})",
                placeholders={"margin": ast.Constant(value=RECORDING_MATCH_MARGIN_MINUTES)},
            ),
            parse_expr(
                "events.timestamp <= addMinutes(recording_bounds.window_end, {margin})",
                placeholders={"margin": ast.Constant(value=RECORDING_MATCH_MARGIN_MINUTES)},
            ),
        ]

    @staticmethod
    def _event_predicates(
        entities: Iterable[EventsNode | ActionsNode | DataWarehouseNode], team: Team
    ) -> list[ast.Expr]:
        return [pair.predicate for pair in ReplayFiltersEventsSubQuery._named_event_predicates(entities, team)]

    @staticmethod
    def _named_event_predicates(
        entities: Iterable[EventsNode | ActionsNode | DataWarehouseNode], team: Team
    ) -> list[NamedEventPredicate]:
        """Each entity's event or action match, next to that match with the entity's own properties."""
        pairs: list[NamedEventPredicate] = []

        for entity in entities:
            if isinstance(entity, DataWarehouseNode):
                continue

            # this is always _positive_ operations
            named_event = _entity_to_expr(entity=entity, team=team)
            entity_exprs = [named_event]

            if entity.properties:
                entity_exprs.append(property_to_expr(entity.properties, team=team, scope="replay_entity"))

            pairs.append(NamedEventPredicate(named_event=named_event, predicate=ast.And(exprs=entity_exprs)))

        return pairs

    def _select_from_events(
        self,
        select_expr: ast.Expr | list[ast.Expr],
        where_expr: ast.Expr | list[ast.Expr],
        group_by: list[ast.Expr],
        limit_expr: ast.Expr,
    ) -> ast.SelectQuery:
        return ast.SelectQuery(
            select=select_expr if isinstance(select_expr, list) else [select_expr],
            select_from=self._events_join(),
            where=self._where_predicates(where_expr),
            having=self._having_predicates(),
            group_by=group_by,
            limit=limit_expr,
        )

    def _is_hybrid_query_mode_enabled(self) -> bool:
        """
        Hybrid mode uses a three-stage query to find all sessions for persons matching properties,
        including sessions from before the person was identified.

        This solves the "late identification problem" where filtering by person properties
        in standard PoE mode only finds sessions where those properties existed at event time.

        The flag is the only switch. Turn it off and this path is dead, whatever mode the
        project is in.
        """
        return feature_enabled_or_false(
            "enable-hybrid-poe-replay-filtering",
            str(self._team.id),
            send_feature_flag_events=False,
        )

    def _should_use_hybrid_query(self, person_properties: list) -> bool:
        """
        Determine if hybrid query is appropriate for the given person properties.

        Returns:
            True if at least one property is in the allowlist and feature flag is enabled
        """
        if not self._is_hybrid_query_mode_enabled():
            return False

        # Don't use hybrid query if there are negative operators
        # Negative operators (IS_NOT, NOT_ICONTAINS, NOT_IN, etc.) would match too many people
        # For example, "email doesn't contain @company.com" matches almost everyone
        # Or "user not in cohort X" matches everyone except cohort members
        # This would load 100-1000 random people and miss the actual recordings we want
        HYBRID_QUERY_UNSAFE_OPERATORS = [
            PropertyOperator.IS_NOT_SET,
            PropertyOperator.IS_NOT,
            PropertyOperator.NOT_REGEX,
            PropertyOperator.NOT_ICONTAINS,
            PropertyOperator.NOT_STARTS_WITH,
            PropertyOperator.NOT_ENDS_WITH,
            PropertyOperator.NOT_IN,  # Cohort negation (e.g., user not in cohort X)
        ]
        for prop in person_properties:
            if hasattr(prop, "operator") and prop.operator in HYBRID_QUERY_UNSAFE_OPERATORS:
                return False

        # Check if at least one property is eligible for hybrid query
        for prop in person_properties:
            if hasattr(prop, "key") and prop.key in HYBRID_QUERY_ELIGIBLE_PROPERTIES:
                return True

        return False

    def _build_persons_query(
        self,
        person_properties: list,
        person_id_limit: int,
    ) -> ast.SelectQuery:
        """
        Stage 1: Build query to find person_ids from persons table.

        Returns:
            SelectQuery that finds person_ids matching the property filters
        """
        # Build person property filter expression
        person_filter_expr = property_to_expr(
            person_properties,
            team=self._team,
            scope="person",
        )

        # Query persons table directly
        return ast.SelectQuery(
            select=[ast.Alias(alias="person_id", expr=ast.Field(chain=["id"]))],
            select_from=ast.JoinExpr(table=ast.Field(chain=["persons"])),
            where=person_filter_expr,
            limit=ast.Constant(value=person_id_limit),
        )

    def _build_distinct_ids_query(
        self,
        persons_subquery: ast.SelectQuery,
    ) -> ast.SelectQuery:
        """
        Stage 2: Build query to find all distinct_ids for the person_ids from Stage 1.

        This expands from person_ids to all distinct_ids associated with those persons,
        including distinct_ids from before the person was identified.

        Args:
            persons_subquery: The query from Stage 1 that returns person_ids

        Returns:
            SelectQuery that finds all distinct_ids for those person_ids
        """
        return ast.SelectQuery(
            select=[ast.Field(chain=["distinct_id"])],
            select_from=ast.JoinExpr(
                table=ast.Field(chain=["person_distinct_ids"])  # HogQL virtual table
            ),
            where=ast.CompareOperation(
                op=ast.CompareOperationOp.In,
                left=ast.Field(chain=["person_id"]),
                right=persons_subquery,  # Nested subquery
            ),
        )

    def _build_sessions_query(
        self,
        person_match: ast.Expr,
    ) -> ast.SelectQuery:
        """
        Final stage: every session an event attributes to the matching persons, within the
        query date range (with buffers).

        Args:
            person_match: how an event is tied back to those persons, either by resolved
                person id or by one of their distinct ids

        Returns:
            SelectQuery that finds all session_ids for those persons
        """
        # Calculate date range with ±1 day buffer to match events_subquery behavior
        # Events can arrive before session starts or after it ends
        date_from_buffered = self._events_date_from() or self.query_date_range.date_from() - timedelta(days=1)
        date_to_buffered = self.query_date_range.date_to() + timedelta(days=1)

        return ast.SelectQuery(
            select=[ast.Alias(alias="session_id", expr=_event_session_id_field())],
            select_from=self._events_join(),
            where=ast.And(
                exprs=[
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.Eq,
                        left=ast.Field(chain=["team_id"]),
                        right=ast.Constant(value=self._team.pk),
                    ),
                    person_match,
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.GtEq,
                        left=ast.Field(chain=["timestamp"]),
                        right=ast.Constant(value=date_from_buffered),
                    ),
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.LtEq,
                        left=ast.Field(chain=["timestamp"]),
                        right=ast.Constant(value=date_to_buffered),
                    ),
                    # notEmpty, not `empty(...) != 1`: an absent session id reads as NULL, and
                    # HogQL prints `!=` as ifNull(notEquals(...), 1), so the NULL would compare
                    # true and reach the GROUP BY. The caller matches this against the replay
                    # table's non-nullable session_id, which rejects a NULL in the set.
                    ast.Call(name="notEmpty", args=[_event_session_id_field()]),
                    *self._recording_window_predicates(),
                ]
            ),
            group_by=[_event_session_id_field()],  # DISTINCT session_id
            limit=ast.Constant(value=1000000),
        )

    def _get_person_id_based_sessions_query(
        self,
        person_properties: list,
    ) -> ast.SelectQuery:
        """
        Build three-stage hybrid query for person properties in PoE mode.

        This is the Pure AST implementation that:
        1. Queries persons table for person_ids (Phase 1 optimization - 100x faster)
        2. Finds all distinct_ids for those person_ids
        3. Finds all sessions for those distinct_ids

        The three-stage approach ensures we find ALL sessions for a person,
        including sessions from before they were identified (solves late identification problem).

        Example timeline:
            Day 1: User browses anonymously → session "abc" with distinct_id "anon123"
            Day 3: User signs up with email → person gets email property, merges with "anon123"

            Standard PoE: Filtering by email only finds Day 3+ sessions
            Hybrid query: Finds ALL sessions (Day 1+) because we find all distinct_ids for the person

        Returns:
            SelectQuery that returns session_ids for persons matching the properties
        """
        # Detect if we're using fuzzy operators that might match many people
        has_fuzzy_operators = False
        for prop in person_properties:
            if hasattr(prop, "operator") and prop.operator in [
                PropertyOperator.ICONTAINS,
                PropertyOperator.NOT_ICONTAINS,
                PropertyOperator.STARTS_WITH,
                PropertyOperator.NOT_STARTS_WITH,
                PropertyOperator.ENDS_WITH,
                PropertyOperator.NOT_ENDS_WITH,
                PropertyOperator.REGEX,
                PropertyOperator.NOT_REGEX,
                PropertyOperator.IS_SET,
                PropertyOperator.IS_NOT_SET,
            ]:
                has_fuzzy_operators = True
                break

        # Exact operators (email="user@example.com") typically match 1-10 people
        # Fuzzy operators (email icontains "gmail") might match thousands
        person_id_limit = 1000 if has_fuzzy_operators else 100

        # Track hybrid query usage for monitoring
        try:
            from opentelemetry import trace

            property_keys = [p.key if hasattr(p, "key") else "unknown" for p in person_properties]
            operators = [str(p.operator) if hasattr(p, "operator") else "unknown" for p in person_properties]

            # Check which properties are in the allowlist
            eligible_properties = [
                p.key for p in person_properties if hasattr(p, "key") and p.key in HYBRID_QUERY_ELIGIBLE_PROPERTIES
            ]
            ineligible_properties = [
                p.key for p in person_properties if hasattr(p, "key") and p.key not in HYBRID_QUERY_ELIGIBLE_PROPERTIES
            ]

            posthoganalytics.capture(
                distinct_id=str(self._team.id),
                event="hybrid_poe_replay_query_executed",
                properties={
                    "team_id": self._team.id,
                    "property_count": len(person_properties),
                    "property_keys": property_keys,
                    "eligible_property_keys": eligible_properties,
                    "ineligible_property_keys": ineligible_properties,
                    "operators": operators,
                    "has_fuzzy_operators": has_fuzzy_operators,
                    "person_id_limit": person_id_limit,
                    "date_range_days": (self.query_date_range.date_to() - self.query_date_range.date_from()).days,
                    "$feature/hybrid-poe-replay-filtering": True,
                },
            )

            # Add OpenTelemetry span attributes for tracing
            span = trace.get_current_span()
            if span:
                span.set_attribute("replay.hybrid_query.property_count", len(person_properties))
                span.set_attribute("replay.hybrid_query.eligible_property_count", len(eligible_properties))
                span.set_attribute("replay.hybrid_query.has_fuzzy_operators", has_fuzzy_operators)
                span.set_attribute("replay.hybrid_query.person_id_limit", person_id_limit)

        except Exception as e:
            posthoganalytics.capture_exception(e, properties={"context": "hybrid_query_monitoring"})

        # Stage 1: the persons whose properties match
        persons_query = self._build_persons_query(person_properties, person_id_limit)

        if self._team.person_on_events_mode in PERSON_ID_OVERRIDE_MODES:
            # events.person_id already resolves through the overrides table in these modes, so it
            # follows a merge: an event sent under an anonymous distinct id reports the person it
            # was later merged into. Matching on it reaches pre-identification sessions directly,
            # the same way the person profile's replay tab does.
            #
            # This trusts person_distinct_id_overrides to hold the merge. A merge that reached
            # person_distinct_ids but not the overrides table would be missed here and found by
            # the distinct-id expansion below, which reads the other table. The two are written
            # by the same merge path, so they only diverge while one lags.
            return self._build_sessions_query(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=ast.Field(chain=["person_id"]),
                    right=persons_query,
                )
            )

        # Otherwise events.person_id is the value frozen at ingest and does not follow a merge,
        # so the persons have to be expanded to their distinct ids first.
        return self._build_sessions_query(
            ast.CompareOperation(
                op=ast.CompareOperationOp.In,
                left=ast.Field(chain=["distinct_id"]),
                right=self._build_distinct_ids_query(persons_query),
            )
        )

    def _can_combine_session_filters(self, filter_count: int) -> bool:
        if (
            filter_count < 2
            or self._sample_factor is not None
            or self._events_timestamp_floor is not None
            or self._query.actions
            or any(not isinstance(entity, EventsNode) for entity in self.entities)
            or self.negated_entities
            or self.person_properties
            or self.group_properties
            or self.cohort_properties
        ):
            return False

        properties = self.event_properties + [p for entity in self.entities for p in entity.properties or []]
        return all(isinstance(prop, EventPropertyFilter) and not is_negative_prop(prop) for prop in properties)

    def _emitted_event_properties(self) -> list[AnyPropertyFilter]:
        # With operand AND, _negative_blocklist_query handles the negative event properties.
        if self._query.operand == "AND":
            return [p for p in self.event_properties if not is_negative_prop(p)]
        return self.event_properties

    def _property_filter_count(self) -> int:
        return len(self._emitted_event_properties()) + sum(1 for entity in self.entities if entity.properties)

    def _combined_filters_enabled(self) -> bool:
        return (
            get_feature_flag_or_none(
                COMBINED_EVENT_FILTERS_FLAG,
                str(self._team.pk),
                person_properties={"region": get_instance_region()},
                only_evaluate_locally=True,
                send_feature_flag_events=False,
            )
            is True
        )

    def _combined_session_query(self, predicates: list[ast.Expr]) -> ast.SelectQuery:
        is_or = self.property_operand == "OR"
        return ast.SelectQuery(
            select=[ast.Alias(alias="session_id", expr=_event_session_id_field())],
            select_from=self._events_join(),
            where=self._where_predicates(ast.Or(exprs=predicates)),
            group_by=[_event_session_id_field()],
            # For OR, the WHERE already requires one matching predicate per row.
            having=None
            if is_or
            else ast.And(
                exprs=[
                    parse_expr("max(ifNull({predicate}, false))", placeholders={"predicate": predicate})
                    for predicate in predicates
                ]
            ),
            # The separate path caps each filter's set. An OR union of those sets can hold up to one cap
            # per filter, so the combined OR gets the same total. Capped results can still differ.
            limit=ast.Constant(value=EVENTS_SUBQUERY_ROW_LIMIT * (len(predicates) if is_or else 1)),
        )

    def _gathered_exprs(self, union_entities: bool) -> GatheredExprs:
        """
        `union_entities` merges the event/action filters into a single subquery, for callers that
        intersect the subqueries by event id rather than by session id (see
        `get_query_for_event_id_matching`).

        The third value pairs each filter that can also match events without a session id with the
        predicate for those events. Under AND, a top-level event property only matches such an event
        when the event is one of the filtered events or actions, so that scan reads named events only.
        """
        gathered_exprs: list[ast.Expr] = []
        unsessioned_filters: list[UnsessionedFilter] = []
        named_event_predicates = self._named_event_predicates(self.entities, self._team)
        event_where_exprs = [pair.predicate for pair in named_event_predicates]
        # The entity's own properties are left out: under AND, the entity and the top-level property can
        # match different events. Under OR, the entity's own scan already finds these events, except those
        # that fail its own properties, which isn't worth one more scan per property.
        named_event_exprs = (
            [pair.named_event for pair in named_event_predicates] if self.property_operand == "AND" else []
        )
        if event_where_exprs:
            entity_exprs = (
                [ast.Or(exprs=event_where_exprs)]
                if union_entities and len(event_where_exprs) > 1
                else event_where_exprs
            )
            gathered_exprs += entity_exprs
            unsessioned_filters += [UnsessionedFilter(gathered=expr, unsessioned=expr) for expr in entity_exprs]

        def add_event_property_expr(expr: ast.Expr) -> None:
            gathered_exprs.append(expr)
            if named_event_exprs:
                named_events = ast.Or(exprs=[clone_expr(e) for e in named_event_exprs])
                unsessioned_filters.append(
                    UnsessionedFilter(gathered=expr, unsessioned=ast.And(exprs=[named_events, clone_expr(expr)]))
                )

        # With operand AND, _negative_blocklist_query handles negative group and person properties
        skip_negative_properties = self._query.operand == "AND"

        for p in self._emitted_event_properties():
            if (resolved_hogql := self._resolved_hogql_group_filter(p)) is not None:
                add_event_property_expr(resolved_hogql)
                continue
            if self._allow_event_property_expansion:
                events_seen_with_this_property, property_expr = self.with_team_events_added(p, self._team)
                add_event_property_expr(
                    ast.And(
                        # we can include with the property the events it was seen with
                        # this should recruit the table's order by and speeed things up
                        exprs=[
                            ast.CompareOperation(
                                op=ast.CompareOperationOp.In,
                                left=ast.Field(chain=["events", "event"]),
                                # sort them only so the snapshot tests don't flap
                                right=ast.Constant(value=sorted(events_seen_with_this_property)),
                            ),
                            property_expr,
                        ]
                    )
                    if events_seen_with_this_property
                    else property_expr
                )
            else:
                add_event_property_expr(
                    property_to_expr(
                        p,
                        team=self._team,
                        scope="replay",
                    )
                )

        for p in self.group_properties:
            if skip_negative_properties and is_negative_prop(p):
                continue
            resolved = (
                resolved_group_key_expr(
                    self._team, p, self._resolve_group_properties, self._user, self._group_key_budget
                )
                if self._resolve_group_properties is not None
                else None
            )
            gathered_exprs.append(resolved if resolved is not None else property_to_expr(p, team=self._team))

        # Handle person properties with hybrid query mode if enabled and appropriate
        hybrid_query: Optional[ast.SelectQuery] = None
        if self._team.person_on_events_mode and self.person_properties:
            if self._should_use_hybrid_query(self.person_properties):
                hybrid_query = self._get_person_id_based_sessions_query(self.person_properties)
                # Don't add person properties to gathered_exprs - we've handled them via hybrid query
            else:
                # Use standard PoE approach (fast but potentially incomplete)
                # Used for all non-identity properties or when feature flag is off
                for p in self.person_properties:
                    if skip_negative_properties and is_negative_prop(p):
                        continue
                    gathered_exprs.append(property_to_expr(p, team=self._team, scope="event"))

        # Positive cohort filters (IN cohort) become events-table predicates here,
        # same shape as a PoE person-property filter. Negative cohort filters (NOT IN
        # cohort) are skipped on this path — they're picked up by _collect_negative_properties
        # and emitted by _negative_blocklist_query as `NOT GlobalIn (sessions where some
        # event IS in the cohort)`. Anonymous events can't be in a cohort, so their
        # sessions don't enter the blocklist and aren't filtered out.
        if self._should_push_cohorts_to_events_query():
            for p in self.cohort_properties:
                if skip_negative_properties and is_negative_prop(p):
                    continue
                gathered_exprs.append(property_to_expr(p, team=self._team, scope="event"))

        return GatheredExprs(exprs=gathered_exprs, hybrid_query=hybrid_query, unsessioned_filters=unsessioned_filters)

    def _separate_queries(
        self,
        select_expr: ast.Expr,
        group_by: list[ast.Expr],
        gathered_exprs: list[ast.Expr],
        hybrid_query: Optional[ast.SelectQuery],
        unsessioned_filters: Iterable[UnsessionedFilter] = (),
    ) -> list[ast.SelectQuery]:
        """
        takes each filter in the query that can be queried from the events table
        and makes a separate query for each
        this might be slower than the previous approach of having one huge event query
        but that approach is horribly complex, and we keep getting bug reports
        that are avoidable with a simpler approach
        `get_session_id_match_plan` can combine a narrow set of positive filters behind a release flag.
        """
        queries: list[ast.SelectQuery] = []

        # Add hybrid query first if we used it for person properties
        if hybrid_query:
            queries.append(hybrid_query)
        for expr in gathered_exprs:
            # Increased LIMIT from 10000 to 1000000 to handle cases where:
            # 1. Session recording sampling is enabled (only small % of sessions have recordings)
            # 2. Replay was recently disabled (recent sessions have no recordings)
            # With the original 10000 limit, we might miss all sessions that actually have recordings.
            query = self._select_from_events(
                select_expr, expr, group_by=group_by, limit_expr=ast.Constant(value=EVENTS_SUBQUERY_ROW_LIMIT)
            )
            unsessioned = next((f.unsessioned for f in unsessioned_filters if f.gathered is expr), None)
            queries.append(query if unsessioned is None else self._with_unsessioned_sessions(query, unsessioned))

        return queries

    def get_queries_for_session_id_matching(self) -> list[ast.SelectQuery]:
        return self.get_session_id_match_plan().queries

    def get_session_id_match_plan(self, allow_combined_filters: bool = False) -> SessionIdMatchPlan:
        gathered = self._gathered_exprs(union_entities=False)
        gathered_exprs, hybrid_query = gathered.exprs, gathered.hybrid_query
        match_unsessioned = self._matches_unsessioned_events()
        unsessioned_filters = gathered.unsessioned_filters if match_unsessioned else []
        # The combined scan has no slot for a per-filter person and time match.
        eligible = (
            allow_combined_filters and not match_unsessioned and self._can_combine_session_filters(len(gathered_exprs))
        )
        # Recording scope adds a GLOBAL JOIN on the per-recording bounds to every events subquery, and
        # ClickHouse ships and builds that bounds set once per subquery. Separate queries would ship it
        # once per filter, so eligible filters always take the single combined scan under this scope.
        # The combined flag still A/B-tests the strategies where almost all traffic is: session scope.
        combined = eligible and (
            self._query.event_match_scope == EventMatchScope.RECORDING or self._combined_filters_enabled()
        )
        queries = (
            [self._combined_session_query(gathered_exprs)]
            if combined
            else self._separate_queries(
                ast.Alias(alias="session_id", expr=_event_session_id_field()),
                [_event_session_id_field()],
                gathered_exprs,
                hybrid_query,
                unsessioned_filters,
            )
        )
        return SessionIdMatchPlan(
            queries=queries,
            strategy="combined" if combined else "separate",
            filter_count=len(gathered_exprs),
            property_filter_count=self._property_filter_count(),
            combined_eligible=eligible,
            unsessioned_filter_count=len(unsessioned_filters),
        )

    def get_negative_blocklist_query(self) -> ast.SelectQuery | None:
        return self._negative_blocklist_query()

    def get_excluded_sessions_query(self, session_ids: list[str]) -> ast.SelectQuery | None:
        """Which of `session_ids` carry an event that a negative filter excludes.

        Same predicates as the in-query blocklist, asked the other way round. That form builds every
        blocked session in the lookback so it can be anti-joined during selection; this one starts
        from candidates the caller already holds, so naming them lets the scan prune on session id
        instead of sweeping the window. It returns nothing when the query has no negative filters.

        The `timestamp <= now()` bound is dropped here. Senders choose the timestamp, and a
        future-dated event would otherwise let its session through.
        """
        if not session_ids:
            return None
        where_expr = self._inverted_negative_expr()
        if where_expr is None:
            return None

        where = ast.And(
            exprs=[
                self._where_predicates(where_expr, apply_timestamp_floor=False, apply_future_bound=False),
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=_event_session_id_field(),
                    right=ast.Constant(value=session_ids),
                ),
            ]
        )
        return ast.SelectQuery(
            select=[ast.Alias(alias="session_id", expr=_event_session_id_field())],
            select_from=self._events_join(sample=False, scope_session_ids=session_ids),
            where=where,
            group_by=[_event_session_id_field()],
            # A session id can only be returned once, so the input bounds the output.
            limit=ast.Constant(value=len(session_ids)),
        )

    def _inverted_negative_expr(self) -> ast.Expr | None:
        """Everything that disqualifies a session, as a positive predicate over its events.

        Shared by the in-query blocklist and the scoped exclusion so the two cannot cover different
        filters. None when this query excludes nothing.
        """
        # a negated entity's predicate is already the positive form: sessions performing it get blocked
        blocklist_exprs: list[ast.Expr] = self._event_predicates(self.negated_entities, self._team)

        if self._query.operand != "OR":
            for prop in self._collect_negative_properties():
                operator = cast(PropertyOperator, prop.operator)  # type: ignore[union-attr]
                inverted = prop.model_copy(update={"operator": INVERSE_OPERATOR_FOR[operator]})
                blocklist_exprs.append(property_to_expr(inverted, team=self._team, scope="event"))

        if not blocklist_exprs:
            return None
        # Any event matching any positive condition → session goes in blocklist
        return ast.Or(exprs=blocklist_exprs) if len(blocklist_exprs) > 1 else blocklist_exprs[0]

    def get_query_for_event_id_matching(self) -> ast.SelectQuery | ast.SelectSetQuery:
        """
        The ids of a session's events that matched ANY ONE of the query's event/action filters,
        still combined with the query's property filters under its operand. Deliberately weaker
        than the session-id matching path: it does not prove the session satisfied every filter
        (that's a question about the session, which `get_queries_for_session_id_matching`
        answers), it names the events that made the session relevant.
        """
        # The subqueries are intersected by event id below, and an event has exactly one name,
        # so keeping one subquery per entity would match nothing as soon as there are two.
        gathered = self._gathered_exprs(union_entities=True)
        gathered_exprs, hybrid_query, unsessioned_filters = (
            gathered.exprs,
            gathered.hybrid_query,
            gathered.unsessioned_filters,
        )
        # Subqueries only need to return uuid for the GlobalIn comparison
        select_queries: list[ast.SelectQuery] = self._separate_queries(
            select_expr=ast.Field(chain=["uuid"]),
            # when matching we want to select flag lists of event UUIds so we group by session_id, and then uuid
            group_by=[_event_session_id_field(), ast.Field(chain=["uuid"])],
            gathered_exprs=gathered_exprs,
            hybrid_query=hybrid_query,
        )
        select_exprs: list[ast.Expr] = []
        for q in select_queries:
            select_exprs.append(
                ast.CompareOperation(
                    # this hits the distributed events table from the distributed events table
                    # so we should use GlobalIn
                    # see https://clickhouse.com/docs/en/sql-reference/operators/in#distributed-subqueries
                    op=ast.CompareOperationOp.GlobalIn,
                    left=ast.Field(chain=["uuid"]),
                    right=q,
                )
            )
        # Exclusion-only filter sets (every entity negated) produce no positive predicates.
        # Wrapping an empty list prints as `and()`, which ClickHouse rejects, so match nothing:
        # there are no positive events to highlight in the player.
        where_expr: ast.Expr = (
            self.wrapped_with_query_operand(exprs=select_exprs) if select_exprs else ast.Constant(value=False)
        )
        query = self._select_from_events(
            select_expr=[ast.Field(chain=["uuid"]), ast.Call(name="any", args=[ast.Field(chain=["timestamp"])])],
            where_expr=where_expr,
            # when matching we want to select flag lists of event UUIds so we group by session_id, and then uuid
            group_by=[_event_session_id_field(), ast.Field(chain=["uuid"])],
            limit_expr=ast.Constant(value=MATCHING_EVENTS_LIMIT),
        )
        if not self._matches_unsessioned_events():
            return query
        # Match is off with any negative property, so these are all positive. Under AND the event must
        # also match the group, person, and cohort filters, as in the sessioned branch. Under OR those
        # filters do not match by time in the listing, so only the filters that do are kept.
        unsessioned_exprs = (
            gathered_exprs if self.property_operand == "AND" else [f.unsessioned for f in unsessioned_filters]
        )
        unsessioned = self._unsessioned_matching_events_query(self.wrapped_with_query_operand(exprs=unsessioned_exprs))
        return ast.SelectSetQuery.create_from_queries([query, unsessioned], "UNION ALL")

    def get_event_ids_for_session(self) -> SessionRecordingQueryResult:
        query = self.get_query_for_event_id_matching()

        tag_queries(product=Product.REPLAY, feature=Feature.QUERY, team_id=self._team.id)
        hogql_query_response = execute_hogql_query(
            query=query,
            team=self._team,
            query_type="SessionRecordingMatchingEventsForSessionQuery",
            modifiers=self._hogql_query_modifiers,
        )

        return SessionRecordingQueryResult(
            results=hogql_query_response.results,
            has_more_recording=False,
            timings=hogql_query_response.timings,
        )

    def _events_date_from(self, apply_floor: bool = True) -> Optional[datetime]:
        """Lower bound for an events scan, or None when nothing bounds it.

        The recording date range is pushed a day earlier because events can arrive before the
        recording starts. A floor tightens that bound, and can only ever narrow it.
        """
        bounds: list[datetime] = []
        if self._query.date_from:
            bounds.append(self.query_date_range.date_from() - timedelta(days=1))
        if apply_floor and self._events_timestamp_floor is not None:
            bounds.append(self._events_timestamp_floor)
        return max(bounds) if bounds else None

    def _where_predicates(
        self,
        where_expr: ast.Expr | list[ast.Expr] | None,
        apply_timestamp_floor: bool = True,
        apply_future_bound: bool = True,
    ) -> ast.Expr:
        exprs: list[ast.Expr] = [
            ast.Call(
                name="notEmpty",
                args=[_event_session_id_field()],
            ),
        ]
        if apply_future_bound:
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.LtEq,
                    left=ast.Field(chain=["timestamp"]),
                    right=ast.Call(name="now", args=[]),
                )
            )

        if isinstance(where_expr, ast.Expr):
            exprs.append(where_expr)
        elif isinstance(where_expr, list):
            exprs += where_expr

        # TRICKY: we're adding a buffer to the date range to ensure we get all the events
        # you can start sending us events before the session starts
        events_date_from = self._events_date_from(apply_floor=apply_timestamp_floor)
        if events_date_from is not None:
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.GtEq,
                    left=ast.Field(chain=["timestamp"]),
                    # TRICKY: technically you could start sending us events
                    # almost 24 hours before the session recording starts
                    # so we push the events date range a day earlier
                    right=ast.Constant(value=events_date_from),
                )
            )

        # and the events can end almost 24 hours after the session recording ends
        # so we push the events date range a day later
        if self._query.date_to:
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.LtEq,
                    left=ast.Field(chain=["timestamp"]),
                    right=ast.Constant(value=self.query_date_range.date_to() + timedelta(days=1)),
                )
            )

        if self._query.session_ids:
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=_event_session_id_field(),
                    right=ast.Constant(value=self._query.session_ids),
                )
            )

        exprs += self._recording_window_predicates()

        return ast.And(exprs=exprs)

    def _having_predicates(self) -> ast.Expr:
        if self._query.operand == "OR":
            return ast.Constant(value=True)

        def countif_zero(prop: AnyPropertyFilter) -> ast.Expr:
            operator = cast(PropertyOperator, prop.operator)  # type: ignore[union-attr]
            inverted = prop.model_copy(update={"operator": INVERSE_OPERATOR_FOR[operator]})
            return ast.CompareOperation(
                op=ast.CompareOperationOp.Eq,
                left=ast.Call(name="countIf", args=[property_to_expr(inverted, team=self._team, scope="event")]),
                right=ast.Constant(value=0),
            )

        exprs = [countif_zero(p) for p in self._collect_negative_properties()]
        return self.wrapped_with_query_operand(exprs=exprs) if exprs else ast.Constant(value=True)

    @staticmethod
    def _is_negated_entity(raw_entity: dict[str, Any]) -> bool:
        return bool(raw_entity.get("negation"))

    @staticmethod
    def _entity_node(raw_entity: dict[str, Any], default_type: str) -> EventsNode | ActionsNode | DataWarehouseNode:
        # RecordingsQuery accepts untyped entity dicts, and _node_from_entity rejects any type it
        # does not know, so fall back to the type the source list implies.
        entity = (
            raw_entity if raw_entity.get("type") in ENTITY_TYPES_WITH_NODES else {**raw_entity, "type": default_type}
        )
        try:
            return _node_from_entity(entity)
        except ValueError as e:
            # _node_from_entity and the node models raise plain ValueErrors for a dict they can't build from
            # (pydantic's ValidationError subclasses it), and those escape as a 500. The dict is
            # caller input, so report it as a bad request. DRF's ValidationError is not a
            # ValueError, so a field that already validates itself still reports its own message.
            raise ValidationError(f"Invalid {entity['type']} filter for id {raw_entity.get('id')!r}") from e

    @property
    def action_entities(self):
        return [
            self._entity_node(e, TREND_FILTER_TYPE_ACTIONS)
            for e in self._query.actions or []
            if not self._is_negated_entity(e)
        ]

    @property
    def event_entities(self):
        return [
            self._entity_node(e, TREND_FILTER_TYPE_EVENTS)
            for e in self._query.events or []
            if not self._is_negated_entity(e)
        ]

    @property
    def entities(self):
        return self.action_entities + self.event_entities

    @property
    def negated_entities(self) -> list[EventsNode | ActionsNode | DataWarehouseNode]:
        # the legacy Entity class drops unknown keys, so negation is read off the raw dicts
        return [
            self._entity_node(e, TREND_FILTER_TYPE_ACTIONS)
            for e in self._query.actions or []
            if self._is_negated_entity(e)
        ] + [
            self._entity_node(e, TREND_FILTER_TYPE_EVENTS)
            for e in self._query.events or []
            if self._is_negated_entity(e)
        ]

    def _resolved_hogql_group_filter(self, p: AnyPropertyFilter) -> ast.Expr | None:
        if self._resolve_group_properties is None or not isinstance(p, HogQLPropertyFilter):
            return None
        return resolved_hogql_group_key_expr(
            self._team, p, self._resolve_group_properties, self._user, self._group_key_budget
        )

    @property
    def event_properties(self):
        return [g for g in (self._query.properties or []) if is_event_property(g)]

    @property
    def group_properties(self):
        return [g for g in (self._query.properties or []) if is_group_property(g)]

    @property
    def person_properties(self) -> list[AnyPropertyFilter] | None:
        return [g for g in (self._query.properties or []) if is_person_property(g)]

    @property
    def cohort_properties(self) -> list[AnyPropertyFilter]:
        return [g for g in (self._query.properties or []) if is_cohort_property(g)]

    def _should_push_cohorts_to_events_query(self) -> bool:
        """True when this subquery should handle cohort filters instead of CohortPropertyGroupsSubQuery.

        Scoped to PoE teams with the feature flag enabled, and only for operand=AND where
        the _negative_blocklist_query path exists. Non-PoE and OR-operand queries continue
        to use the separate cohort subquery.
        """
        return bool(
            self._team.person_on_events_mode
            and self._query.operand != "OR"
            and self.cohort_properties
            and is_anonymous_cohort_fix_enabled(self._team)
        )

    def _collect_negative_properties(self) -> list[AnyPropertyFilter]:
        negative_props = [p for p in self.event_properties if is_negative_prop(p)]
        negative_props += get_negative_entity_properties(self.entities)
        negative_props += [p for p in self.group_properties if is_negative_prop(p)]
        if self._team.person_on_events_mode and self.person_properties:
            negative_props += [p for p in self.person_properties if is_negative_prop(p)]
        if self._should_push_cohorts_to_events_query():
            negative_props += [p for p in self.cohort_properties if is_negative_prop(p)]
        return negative_props

    def _negative_blocklist_query(self) -> ast.SelectQuery | None:
        """Returns session IDs that should be EXCLUDED because they contain events
        matching at least one inverted negative condition or one negated entity.

        This is a blocklist approach: instead of scanning ALL events and keeping sessions
        where no events match (allowlist), we find the small set of sessions that DO match
        the positive form of negative filters. The main query then excludes these with NOT GlobalIn.

        The blocklist is much smaller than the allowlist for typical negative filters
        (e.g. "host is not internal IP" → blocklist contains only internal IP sessions).
        This avoids hitting the LIMIT on high-traffic teams with millions of event-sessions.

        Negated entities ("did not perform X") are global constraints and apply under both
        operands. Negative property filters stay AND-only because inverting them under OR
        would change existing semantics.
        """
        where_expr = self._inverted_negative_expr()
        if where_expr is None:
            return None

        return ast.SelectQuery(
            select=[ast.Alias(alias="session_id", expr=_event_session_id_field())],
            select_from=self._events_join(sample=False),
            where=self._where_predicates(where_expr, apply_timestamp_floor=False),
            group_by=[_event_session_id_field()],
            # Negating a very common event (e.g. $pageview) can push the blocklist past this cap on
            # high-traffic teams, silently under-excluding sessions beyond it. Typical negatives (rare
            # events, property filters) stay well under it, so the bound is kept for memory safety.
            limit=ast.Constant(value=NEGATIVE_BLOCKLIST_LIMIT),
        )

    def check_negative_blocklist_truncation(self) -> None:
        """The blocklist is embedded as a NOT GlobalIn subquery, so the main query never sees
        its row count. Probe it separately and record when it hit its cap, because past the cap
        sessions that DID perform the excluded event come back in the results. Only runs when
        negated entities are present, to bound the extra query cost to the exclusion feature."""
        if not self.negated_entities:
            return
        blocklist = self._negative_blocklist_query()
        if blocklist is None:
            return
        try:
            with tracer.start_as_current_span(
                "ReplayFiltersEventsSubQuery.check_negative_blocklist_truncation"
            ) as span:
                response = execute_hogql_query(
                    query=ast.SelectQuery(
                        select=[ast.Call(name="count", args=[])],
                        select_from=ast.JoinExpr(table=blocklist),
                    ),
                    team=self._team,
                    query_type="ReplayNegativeBlocklistTruncationProbe",
                    modifiers=self._hogql_query_modifiers,
                )
                blocklist_size = response.results[0][0] if response.results else 0
                truncated = blocklist_size >= NEGATIVE_BLOCKLIST_LIMIT
                span.set_attribute("replay.negative_blocklist.size", blocklist_size)
                span.set_attribute("replay.negative_blocklist.truncated", truncated)
                if truncated:
                    REPLAY_NEGATIVE_BLOCKLIST_TRUNCATED_COUNTER.inc()
        except Exception as e:
            posthoganalytics.capture_exception(e, properties={"replay_feature": "negative_blocklist_truncation_probe"})

    @staticmethod
    @tracer.start_as_current_span("ReplayFiltersEventsSubQuery.with_team_events_added")
    def with_team_events_added(p: AnyPropertyFilter, team: Team) -> tuple[list[str], ast.Expr]:
        """
        We support property only filters because users expect it, but unlike insights
        we don't have event series to help us hit the good-spot of an events table query
        and these can get slow fast.
        this should be fixed elsewhere but in the short term,
        we can load the events for a given property from postgres and return the event properties used and the property expression
        """
        try:
            if not isinstance(p, EventPropertyFilter):
                # something unexpected has been passed to us,
                # but we would always have called property_to_expr before
                # so let's just do that
                return [], property_to_expr(p, team=team, scope="replay")

            events_that_have_the_property: list[str] = list(
                EventProperty.objects.filter(team_id=team.id, property=p.key).values_list("event", flat=True)[:101]
            )

            if len(events_that_have_the_property) > 100:
                # Skip expansion when too many events have this property (e.g. $current_url).
                # Inlining thousands of event names into WHERE event IN (...) can exceed
                # ClickHouse's max_query_size limit without providing meaningful optimization.
                return [], property_to_expr(p, team=team, scope="replay")

            return events_that_have_the_property, property_to_expr(p, team=team, scope="replay")
        except Exception as e:
            posthoganalytics.capture_exception(e, properties={"replay_feature": "with_team_events_added"})
            # we can return this transformation here because this is what was always run in the past
            # so if _that_ is going to fail nothing this method can do could change it
            return [], property_to_expr(p, team=team, scope="replay")
