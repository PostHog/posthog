import sys
from collections import defaultdict
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any, cast
from uuid import UUID

import structlog

from posthog.schema import (
    CachedTracesQueryResponse,
    DateRange,
    IntervalType,
    LLMTrace,
    LLMTraceEvent,
    NodeKind,
    TracesQuery,
    TracesQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.constants import MAX_SELECT_TRACES_LIMIT_EXPORT, LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.parser import parse_select
from posthog.hogql.property import property_to_expr
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Product, tags_context
from posthog.dataclasses import frozen
from posthog.hogql_queries.ai.sentiment_evaluations import (
    EMPTY_SENTIMENT_EVALUATION_LOOKUP,
    SentimentEvaluationLookup,
    get_generation_sentiment_lookup_ids,
    get_sentiment_for_generation,
    load_trace_sentiment_evaluations,
)
from posthog.hogql_queries.ai.utils import (
    filled_property_filters,
    parse_ai_properties,
    parse_ai_property_value,
    timestamp_bound_as_hogql,
)
from posthog.hogql_queries.paginators import HogQLHasMorePaginator
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner
from posthog.hogql_queries.utils.query_date_range import QueryDateRange

logger = structlog.get_logger(__name__)

# Recency-ordered cap on the filtered candidate set: matches beyond it drop on deep
# pages or when a group filter (not pushed into the subquery) discards most candidates.
SEARCH_CANDIDATE_TRACE_LIMIT = 100_000

TraceEventRow = tuple[UUID, str, datetime, str]


def _escape_like_pattern(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class TracesQueryDateRange(QueryDateRange):
    """
    Extends the QueryDateRange to include a capture range of 10 minutes before and after the date range.
    It's a naive assumption that a trace finishes generating within 10 minutes of the first event so we can apply the date filters.
    """

    CAPTURE_RANGE_MINUTES = 10
    # Callers name calendar days: the trace list tool takes a date-only `date_to`.
    CALENDAR_DAY_DATE_TO_IS_INCLUSIVE = True

    def date_from_for_filtering(self) -> datetime:
        return super().date_from()

    def date_to_for_filtering(self) -> datetime:
        return super().date_to()

    def date_from_for_filtering_as_hogql(self) -> ast.Expr:
        return ast.Call(
            name="assumeNotNull",
            args=[
                ast.Call(name="toDateTime", args=[ast.Constant(value=self.format_date(self.date_from_for_filtering()))])
            ],
        )

    def date_to_for_filtering_as_hogql(self) -> ast.Expr:
        return timestamp_bound_as_hogql(self.date_to_for_filtering())

    def date_from(self) -> datetime:
        return super().date_from() - timedelta(minutes=self.CAPTURE_RANGE_MINUTES)

    def date_to(self) -> datetime:
        return super().date_to() + timedelta(minutes=self.CAPTURE_RANGE_MINUTES)


@frozen
class TraceIdsResult:
    trace_ids: list[str]
    min_timestamp: datetime | None
    max_timestamp: datetime | None


class TracesQueryRunner(AnalyticsQueryRunner[TracesQueryResponse]):
    query: TracesQuery
    cached_response: CachedTracesQueryResponse
    paginator: HogQLHasMorePaginator
    _trace_ids: list[str] | None = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        limit = self.query.limit
        if self.limit_context == LimitContext.EXPORT:
            limit = min(limit or MAX_SELECT_TRACES_LIMIT_EXPORT, MAX_SELECT_TRACES_LIMIT_EXPORT)
        self.paginator = HogQLHasMorePaginator.from_limit_context(
            limit_context=self.limit_context,
            limit=limit,
            offset=self.query.offset,
        )

    def _build_trace_ids_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        # Calculate max number of events needed with current offset and limit
        limit_value = self.paginator.limit
        offset_value = self.paginator.offset
        pagination_limit = limit_value + offset_value + 1

        # The subquery ordering must match the main query's ORDER BY first_timestamp DESC
        # (where first_timestamp = min(timestamp)). Using a different ordering here (e.g.
        # max(timestamp)) causes pagination bugs: the subquery selects trace IDs in one
        # order but the main query re-sorts them differently, so OFFSET-based slicing
        # produces overlapping or missing traces across pages.
        order_clause = "rand()" if self.query.randomOrder else "min(timestamp) DESC"

        # The HAVING clause enforces the same overlap semantics as the post-filter
        # in `_map_results` (a trace counts if any of its events overlap the user
        # window). Without it, the LIMIT runs over the buffered window — so for a
        # high-volume team a `date_to`-anchored filter (e.g. "yesterday") can have
        # its entire LIMIT consumed by traces in the trailing +10 min capture buffer,
        # which the post-filter then drops, producing an empty page.
        return parse_select(
            f"""
            SELECT
                groupArray(trace_id) as trace_ids,
                min(first_ts) as min_timestamp,
                max(last_ts) as max_timestamp
            FROM (
                SELECT
                    properties.$ai_trace_id as trace_id,
                    min(timestamp) as first_ts,
                    max(timestamp) as last_ts
                FROM events
                WHERE event IN ('$ai_span', '$ai_generation', '$ai_embedding', '$ai_metric', '$ai_feedback', '$ai_trace')
                  AND {{conditions}}
                GROUP BY trace_id
                HAVING min(timestamp) <= {{unbuffered_date_to}}
                   AND max(timestamp) >= {{unbuffered_date_from}}
                ORDER BY {order_clause}
                LIMIT {{limit}}
            )
            """,
            placeholders={
                "conditions": self._get_subquery_filter(),
                "limit": ast.Constant(value=pagination_limit),
                "unbuffered_date_from": self._date_range.date_from_for_filtering_as_hogql(),
                "unbuffered_date_to": self._date_range.date_to_for_filtering_as_hogql(),
            },
        )

    def _get_trace_ids(self) -> TraceIdsResult:
        """Execute a separate query to get relevant trace IDs and their time range."""
        with self.timings.measure("traces_query_trace_ids_execute"), tags_context(product=Product.LLM_ANALYTICS):
            trace_ids_result = execute_hogql_query(
                query_type="TracesQuery_TraceIds",
                query=self._build_trace_ids_query(),
                team=self.team,
                user=self.user,
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
            )

            # Extract trace IDs and time range from results
            if not trace_ids_result.results or not trace_ids_result.results[0]:
                return TraceIdsResult(trace_ids=[], min_timestamp=None, max_timestamp=None)

            trace_ids_array, min_timestamp, max_timestamp = trace_ids_result.results[0]

            # Filter out any null/empty trace IDs and convert to strings
            trace_ids = [str(tid) for tid in (trace_ids_array or []) if tid]

            return TraceIdsResult(trace_ids=trace_ids, min_timestamp=min_timestamp, max_timestamp=max_timestamp)

    def _calculate(self) -> TracesQueryResponse:
        # First, get the trace IDs and time range
        trace_ids_result = self._get_trace_ids()

        # If no trace IDs found, return empty results
        if not trace_ids_result.trace_ids:
            return TracesQueryResponse(
                columns=[],
                results=[],
                timings=self.timings.to_list(),
                hogql="",
                modifiers=self.modifiers,
                **self.paginator.response_params(),
            )

        # Store trace_ids for use in to_query
        self._trace_ids = trace_ids_result.trace_ids

        # Create a narrowed date range if we have timestamps
        narrowed_date_range = self._create_narrowed_date_range(trace_ids_result=trace_ids_result)

        with self.timings.measure("traces_query_hogql_execute"), tags_context(product=Product.LLM_ANALYTICS):
            query_result = self.paginator.execute_hogql_query(
                query=self._to_query_with_trace_ids(trace_ids_result.trace_ids),
                placeholders={
                    "filter_conditions": self._get_where_clause(date_range=narrowed_date_range),
                },
                team=self.team,
                user=self.user,
                query_type=NodeKind.TRACES_QUERY,
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
            )

        columns: list[str] = query_result.columns or []
        # `paginator.results` drops the extra row the paginator fetches to compute `hasMore`,
        # so the response never carries more traces than the caller asked for.
        rows = [dict(zip(columns, value)) for value in self.paginator.results]
        events_by_trace = self._get_events_by_trace(
            trace_ids=[row["id"] for row in rows], date_range=narrowed_date_range
        )

        sentiment_lookup = EMPTY_SENTIMENT_EVALUATION_LOOKUP
        if self.query.includeSentiment and self.paginator.results and columns:
            id_index = columns.index("id") if "id" in columns else -1
            result_trace_ids = [str(row[id_index]) for row in self.paginator.results if id_index >= 0 and row[id_index]]
            sentiment_lookup = SentimentEvaluationLookup(
                by_trace_id=load_trace_sentiment_evaluations(
                    team=self.team,
                    user=self.user,
                    trace_ids=result_trace_ids,
                    timings=self.timings,
                    modifiers=self.modifiers,
                    limit_context=self.limit_context,
                    query_type="TracesQuerySentimentEvaluations",
                ),
                by_generation_id={},
            )

        results = self._map_results(rows, events_by_trace, sentiment_lookup)

        return TracesQueryResponse(
            columns=columns,
            results=results,
            timings=query_result.timings,
            hogql=query_result.hogql,
            modifiers=self.modifiers,
            **self.paginator.response_params(),
        )

    def to_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        """Public method matching the base class signature."""
        if self._trace_ids is None:
            # If called before _calculate, run the trace_ids query
            trace_ids_result = self._get_trace_ids()
            self._trace_ids = trace_ids_result.trace_ids if trace_ids_result.trace_ids else []

        return self._to_query_with_trace_ids(self._trace_ids)

    def _to_query_with_trace_ids(self, trace_ids: list[str]) -> ast.SelectQuery | ast.SelectSetQuery:
        """Internal method that builds the query with specific trace IDs."""
        # Separate query to build the trace IDs tuple for the IN clause
        # Without using a tuple, the data skipping index is not used
        trace_ids_tuple = ast.Tuple(exprs=[ast.Constant(value=tid) for tid in trace_ids])

        query = parse_select(
            """
            SELECT
                properties.$ai_trace_id AS id,
                any(properties.$ai_session_id) AS ai_session_id,
                min(timestamp) AS first_timestamp,
                max(timestamp) AS last_timestamp,
                ifNull(
                    nullIf(argMinIf(distinct_id, timestamp, event = '$ai_trace'), ''),
                    argMin(distinct_id, timestamp)
                ) AS first_distinct_id,
                round(
                    coalesce(
                        -- The root $ai_trace event reports the wall-clock latency of the whole
                        -- trace, so its children are already inside that number. Same rule as
                        -- products/ai_observability/backend/queries/sessions.sql.
                        nullIf(maxIf(toFloat(properties.$ai_latency),
                                     event = '$ai_trace' AND toFloat(properties.$ai_latency) > 0
                               ), 0),
                        CASE
                            -- If all events with latency are generations, sum them all
                            WHEN countIf(toFloat(properties.$ai_latency) > 0 AND event != '$ai_generation') = 0
                                 AND countIf(toFloat(properties.$ai_latency) > 0 AND event = '$ai_generation') > 0
                            THEN sumIf(toFloat(properties.$ai_latency),
                                       event = '$ai_generation' AND toFloat(properties.$ai_latency) > 0
                                 )
                            -- Otherwise sum the direct children of the trace
                            ELSE sumIf(toFloat(properties.$ai_latency),
                                       properties.$ai_parent_id IS NULL
                                       OR toString(properties.$ai_parent_id) = toString(properties.$ai_trace_id)
                                 )
                        END
                    ), 2
                ) AS total_latency,
                sumIf(toFloat(properties.$ai_input_tokens),
                      event IN ('$ai_generation', '$ai_embedding')
                ) AS input_tokens,
                sumIf(toFloat(properties.$ai_output_tokens),
                      event IN ('$ai_generation', '$ai_embedding')
                ) AS output_tokens,
                round(
                    sumIf(toFloat(properties.$ai_input_cost_usd),
                          event IN ('$ai_generation', '$ai_embedding')
                    ), 10
                ) AS input_cost,
                round(
                    sumIf(toFloat(properties.$ai_output_cost_usd),
                          event IN ('$ai_generation', '$ai_embedding')
                    ), 10
                ) AS output_cost,
                round(
                    sumIf(toFloat(properties.$ai_request_cost_usd),
                          event IN ('$ai_generation', '$ai_embedding')
                    ), 10
                ) AS request_cost,
                round(
                    sumIf(toFloat(properties.$ai_web_search_cost_usd),
                          event IN ('$ai_generation', '$ai_embedding')
                    ), 10
                ) AS web_search_cost,
                round(
                    sumIf(toFloat(properties.$ai_total_cost_usd),
                          event IN ('$ai_generation', '$ai_embedding')
                    ), 10
                ) AS total_cost,
                argMinIf(properties.$ai_input_state,
                         timestamp, event = '$ai_trace'
                ) AS input_state,
                argMinIf(properties.$ai_output_state,
                         timestamp, event = '$ai_trace'
                ) AS output_state,
                ifNull(
                    argMinIf(
                        ifNull(properties.$ai_span_name, properties.$ai_trace_name),
                        timestamp,
                        event = '$ai_trace'
                    ),
                    argMin(
                        ifNull(properties.$ai_span_name, properties.$ai_trace_name),
                        timestamp,
                    )
                ) AS trace_name,
                countIf(
                    isNotNull(properties.$ai_error) OR properties.$ai_is_error = 'true'
                ) AS error_count,
                any(properties.ai_support_impersonated) AS is_support_trace,
                arrayFilter(
                    x -> x != '',
                    arrayDistinct(
                        splitByChar(',',
                            arrayStringConcat(
                                groupArrayIf(
                                    toString(properties.$ai_tools_called),
                                    event = '$ai_generation'
                                    AND isNotNull(properties.$ai_tools_called)
                                    AND toString(properties.$ai_tools_called) != ''
                                ),
                                ','
                            )
                        )
                    )
                ) AS tools
            FROM events
            WHERE event IN (
                '$ai_span', '$ai_generation', '$ai_embedding', '$ai_metric', '$ai_feedback', '$ai_trace'
            )
              AND {filter_conditions}
            GROUP BY properties.$ai_trace_id
            ORDER BY first_timestamp DESC
            """,
        )

        # Add the trace IDs filter to the WHERE clause
        query = cast(ast.SelectQuery, query)

        trace_id_filter = ast.CompareOperation(
            op=ast.CompareOperationOp.In,
            left=ast.Field(chain=["properties", "$ai_trace_id"]),
            right=trace_ids_tuple,
        )

        if query.where:
            query.where = ast.And(exprs=[query.where, trace_id_filter])
        else:
            query.where = trace_id_filter

        return query

    def _build_events_query(self, trace_ids: list[str], date_range: TracesQueryDateRange | None) -> ast.SelectQuery:
        return cast(
            ast.SelectQuery,
            parse_select(
                """
                SELECT properties.$ai_trace_id AS trace_id, uuid, event, timestamp, properties
                FROM events
                WHERE event IN (
                    '$ai_span', '$ai_generation', '$ai_embedding', '$ai_metric', '$ai_feedback', '$ai_trace'
                )
                  AND (
                    event IN ('$ai_metric', '$ai_feedback')
                    OR toString(properties.$ai_parent_id) = toString(properties.$ai_trace_id)
                  )
                  AND {filter_conditions}
                  AND properties.$ai_trace_id IN {trace_ids}
                ORDER BY timestamp
                LIMIT {limit}
                """,
                placeholders={
                    "filter_conditions": self._get_where_clause(date_range=date_range),
                    "trace_ids": ast.Tuple(exprs=[ast.Constant(value=tid) for tid in trace_ids]),
                    "limit": ast.Constant(value=sys.maxsize),
                },
            ),
        )

    def _get_events_by_trace(
        self, *, trace_ids: list[str], date_range: TracesQueryDateRange | None
    ) -> dict[str, list[TraceEventRow]]:
        """The metric, feedback and root-level events of each trace, oldest first.

        They come back as plain rows instead of one array per trace, because an aggregate over the
        whole properties column makes the JSON events table rebuild the document of every row.
        """
        if not trace_ids:
            return {}

        with self.timings.measure("traces_query_events_execute"), tags_context(product=Product.LLM_ANALYTICS):
            events_result = execute_hogql_query(
                query_type="TracesQuery_Events",
                query=self._build_events_query(trace_ids, date_range),
                team=self.team,
                user=self.user,
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
                workload=self.workload,
                # The trace IDs of the page bound this read, so it has no row limit of its own. The
                # limit context caps the rows of a top-level select, which would drop events of the page.
                context=HogQLContext(team_id=self.team.pk, user=self.user, limit_top_select=False),
            )

        events_by_trace: dict[str, list[TraceEventRow]] = defaultdict(list)
        for trace_id, event_uuid, event_name, timestamp, properties in events_result.results:
            events_by_trace[trace_id].append((event_uuid, event_name, timestamp, properties))
        # Unmerged parts of the events table can return the same event twice.
        return {trace_id: list(dict.fromkeys(events)) for trace_id, events in events_by_trace.items()}

    def get_cache_payload(self):
        return {
            **super().get_cache_payload(),
            # When the response schema changes, increment this version to invalidate the cache.
            "schema_version": 11,
        }

    @cached_property
    def _date_range(self):
        # Minute-level precision for 10m capture range
        return TracesQueryDateRange(self.query.dateRange, self.team, IntervalType.MINUTE, datetime.now())

    def _create_narrowed_date_range(self, *, trace_ids_result: TraceIdsResult) -> TracesQueryDateRange | None:
        """Create a narrowed date range based on the actual data timestamps."""
        if trace_ids_result.min_timestamp is None or trace_ids_result.max_timestamp is None:
            return None

        # Create a custom date range with the min/max timestamps
        # The TracesQueryDateRange class will automatically add the 10-minute capture range buffer
        # through its overridden date_from() and date_to() methods
        narrowed_range = TracesQueryDateRange(
            DateRange(
                date_from=trace_ids_result.min_timestamp.isoformat(),
                date_to=trace_ids_result.max_timestamp.isoformat(),
                explicitDate=True,
            ),
            self.team,
            IntervalType.MINUTE,
            datetime.now(),
        )

        return narrowed_range

    def _map_results(
        self,
        rows: list[dict[str, Any]],
        events_by_trace: dict[str, list[TraceEventRow]],
        sentiment_lookup: SentimentEvaluationLookup,
    ) -> list[LLMTrace]:
        traces = []

        date_from = self._date_range.date_from_for_filtering()
        date_to = self._date_range.date_to_for_filtering()

        for result in rows:
            # Overlap semantics: match sessions list behavior where a trace
            # is counted if ANY of its events fall in the date window.
            first_timestamp = cast(datetime, result["first_timestamp"])
            last_timestamp = cast(datetime, result["last_timestamp"])
            if first_timestamp > date_to or last_timestamp < date_from:
                continue

            events = events_by_trace.get(result["id"], [])
            traces.append(self._map_trace(result, first_timestamp, events, sentiment_lookup))

        return traces

    def _map_trace(
        self,
        result: dict[str, Any],
        created_at: datetime,
        events: list[TraceEventRow],
        sentiment_lookup: SentimentEvaluationLookup,
    ) -> LLMTrace:
        TRACE_FIELDS_MAPPING = {
            "id": "id",
            "ai_session_id": "aiSessionId",
            "created_at": "createdAt",
            "first_distinct_id": "distinctId",
            "total_latency": "totalLatency",
            "input_state_parsed": "inputState",
            "output_state_parsed": "outputState",
            "input_tokens": "inputTokens",
            "output_tokens": "outputTokens",
            "input_cost": "inputCost",
            "output_cost": "outputCost",
            "request_cost": "requestCost",
            "web_search_cost": "webSearchCost",
            "total_cost": "totalCost",
            "events": "events",
            "trace_name": "traceName",
            "error_count": "errorCount",
            "is_support_trace": "isSupportTrace",
            "tools": "tools",
            "sentiment": "sentiment",
        }

        generations = []
        for uuid, event_name, timestamp, properties in events:
            generations.append(self._map_event(uuid, event_name, timestamp, properties, sentiment_lookup))

        trace_dict = {
            **result,
            "created_at": created_at.isoformat(),
            "events": generations,
        }
        sentiment = sentiment_lookup.by_trace_id.get(str(result["id"]))
        if sentiment is not None:
            trace_dict["sentiment"] = sentiment
        for raw_key, parsed_key in [("input_state", "input_state_parsed"), ("output_state", "output_state_parsed")]:
            raw = trace_dict.get(raw_key)
            if raw is not None:
                trace_dict[parsed_key] = parse_ai_property_value(raw)
        # Remap keys from snake case to camel case
        trace = LLMTrace.model_validate(
            {TRACE_FIELDS_MAPPING[key]: value for key, value in trace_dict.items() if key in TRACE_FIELDS_MAPPING}
        )
        return trace

    def _map_event(
        self,
        event_uuid: UUID,
        event_name: str,
        event_timestamp: datetime,
        event_properties: str,
        sentiment_lookup: SentimentEvaluationLookup,
    ) -> LLMTraceEvent:
        event_id = str(event_uuid)
        properties = parse_ai_properties(event_properties)
        generation: dict[str, Any] = {
            "id": event_id,
            "event": event_name,
            "createdAt": event_timestamp.isoformat(),
            "properties": properties,
        }
        sentiment_lookup_ids = get_generation_sentiment_lookup_ids(event_id, event_name, properties)
        sentiment = get_sentiment_for_generation(sentiment_lookup, sentiment_lookup_ids)
        if sentiment is not None:
            generation["sentiment"] = sentiment
        return LLMTraceEvent.model_validate(generation)

    def _get_subquery_filter(self) -> ast.Expr:
        exprs: list[ast.Expr] = [
            ast.Call(name="isNotNull", args=[ast.Field(chain=["properties", "$ai_trace_id"])]),
            ast.CompareOperation(
                op=ast.CompareOperationOp.NotEq,
                left=ast.Field(chain=["properties", "$ai_trace_id"]),
                right=ast.Constant(value=""),
            ),
            self._get_where_clause(),
        ]

        properties_filter = self._get_properties_filter()
        if properties_filter is not None:
            exprs.append(properties_filter)

        if self.query.personId:
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.Eq,
                    left=ast.Field(chain=["person_id"]),
                    right=ast.Constant(value=self.query.personId),
                )
            )

        if self.query.groupKey and self.query.groupTypeIndex is not None:
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.Eq,
                    left=ast.Field(chain=[f"$group_{self.query.groupTypeIndex}"]),
                    right=ast.Constant(value=self.query.groupKey),
                )
            )

        search_filter = self._get_search_filter()
        if search_filter is not None:
            exprs.append(search_filter)

        return ast.And(exprs=exprs)

    def _get_search_filter(self) -> ast.Expr | None:
        """Content columns live only in ai_events (a satellite cluster), so this
        semijoins with GLOBAL IN. Person/property filters are pushed in too so the
        recency cap is drawn from the already-filtered set, not from raw text matches
        the outer scan later discards; group filters stay outer ($group_N isn't a
        column here). Each condition is a trace-level countIf so a term and a filter
        matching different events of the same trace still count.
        """
        search_term = (self.query.searchTerm or "").strip()
        if not search_term:
            return None

        pattern = ast.Constant(value=f"%{_escape_like_pattern(search_term)}%")
        search_subquery = cast(
            ast.SelectQuery,
            parse_select(
                """
                SELECT trace_id
                FROM posthog.ai_events
                WHERE timestamp >= {date_from} AND timestamp <= {date_to}
                GROUP BY trace_id
                HAVING countIf(
                    event IN ('$ai_generation', '$ai_embedding')
                    AND (input ILIKE {pattern} OR output ILIKE {pattern} OR output_choices ILIKE {pattern})
                ) > 0
                ORDER BY max(timestamp) DESC
                LIMIT {candidate_limit}
                """,
                placeholders={
                    "date_from": self._date_range.date_from_as_hogql(),
                    "date_to": self._date_range.date_to_as_hogql(),
                    "pattern": pattern,
                    "candidate_limit": ast.Constant(value=SEARCH_CANDIDATE_TRACE_LIMIT),
                },
            ),
        )

        candidate_filters = self._search_candidate_filters()
        if candidate_filters:
            base_having = search_subquery.having
            assert base_having is not None, "parsed search subquery always has a HAVING clause"
            search_subquery.having = ast.And(
                exprs=[
                    base_having,
                    *(
                        ast.CompareOperation(
                            op=ast.CompareOperationOp.Gt,
                            left=ast.Call(name="countIf", args=[expr]),
                            right=ast.Constant(value=0),
                        )
                        for expr in candidate_filters
                    ),
                ]
            )

        return ast.CompareOperation(
            op=ast.CompareOperationOp.GlobalIn,
            left=ast.Field(chain=["properties", "$ai_trace_id"]),
            right=search_subquery,
        )

    def _search_candidate_filters(self) -> list[ast.Expr]:
        filters: list[ast.Expr] = []
        properties_filter = self._get_properties_filter()
        if properties_filter is not None:
            filters.append(properties_filter)
        if self.query.personId:
            filters.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.Eq,
                    left=ast.Field(chain=["person_id"]),
                    right=ast.Constant(value=self.query.personId),
                )
            )
        return filters

    def _get_properties_filter(self) -> ast.Expr | None:
        property_filters: list[ast.Expr] = []
        properties = filled_property_filters(self.query.properties)
        if properties:
            with self.timings.measure("property_filters"):
                for prop in properties:
                    property_filters.append(property_to_expr(prop, self.team))

        if not property_filters:
            return None

        return ast.And(exprs=property_filters)

    def _get_where_clause(self, date_range: TracesQueryDateRange | None = None) -> ast.Expr:
        # Use the provided date range or fall back to the default
        effective_date_range = date_range if date_range is not None else self._date_range

        where_exprs: list[ast.Expr] = [
            ast.CompareOperation(
                op=ast.CompareOperationOp.GtEq,
                left=ast.Field(chain=["events", "timestamp"]),
                right=effective_date_range.date_from_as_hogql(),
            ),
            ast.CompareOperation(
                op=ast.CompareOperationOp.LtEq,
                left=ast.Field(chain=["events", "timestamp"]),
                right=effective_date_range.date_to_as_hogql(),
            ),
        ]

        if self.query.filterTestAccounts:
            with self.timings.measure("test_account_filters"):
                for prop in self.team.test_account_filters or []:
                    where_exprs.append(property_to_expr(prop, self.team))

        if self.query.filterSupportTraces:
            where_exprs.append(
                ast.Or(
                    exprs=[
                        ast.Call(name="isNull", args=[ast.Field(chain=["properties", "ai_support_impersonated"])]),
                        ast.CompareOperation(
                            op=ast.CompareOperationOp.NotEq,
                            left=ast.Field(chain=["properties", "ai_support_impersonated"]),
                            right=ast.Constant(value="true"),
                        ),
                    ]
                )
            )

        return ast.And(exprs=where_exprs)

    def _get_order_by_clause(self):
        return [ast.OrderExpr(expr=ast.Field(chain=["trace_timestamp"]), order="DESC")]
