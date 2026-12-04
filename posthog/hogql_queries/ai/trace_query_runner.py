import sys
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any, Optional, cast

from posthog.schema import (
    CachedTraceQueryResponse,
    HogQLQueryResponse,
    IntervalType,
    LLMTrace,
    LLMTraceEvent,
    NodeKind,
    TraceQuery,
    TraceQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import property_to_expr

from posthog.hogql_queries.ai.ai_table_resolver import EventsTableRead, query_ai_events
from posthog.hogql_queries.ai.sentiment_evaluations import (
    EMPTY_SENTIMENT_EVALUATION_LOOKUP,
    SentimentEvaluationLookup,
    get_generation_sentiment_lookup_ids,
    get_sentiment_for_generation,
    load_generation_sentiment_evaluations_for_traces,
)
from posthog.hogql_queries.ai.utils import (
    filled_property_filters,
    merge_heavy_properties,
    parse_ai_property_value,
    timestamp_bound_as_hogql,
)
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner
from posthog.hogql_queries.utils.query_date_range import QueryDateRange

TRACE_FIELDS_MAPPING: dict[str, str] = {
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
    "total_cost": "totalCost",
    "events": "events",
    "trace_name": "traceName",
    "sentiment": "sentiment",
}

EVENT_ONLY_COLUMNS = frozenset({"properties", "input", "output", "output_choices", "tools"})


class TraceQueryDateRange(QueryDateRange):
    """
    Provides a bounded capture range for the shared-events fallback.

    The dedicated table is ordered by `(team_id, trace_id, timestamp)`, so an exact trace lookup
    does not need timestamp bounds. Shared events is ordered by day and event, so its fallback
    stays time-bounded.
    """

    # Backward buffer: clock skew / the small negative anchor the frontend applies to date_from.
    CAPTURE_RANGE_MINUTES = 10
    # Forward buffer: an upper bound on a single trace's duration. A trace that maps to a chat can
    # stay open across days, so a sub-day bound silently truncates it.
    FORWARD_CAPTURE_RANGE_MINUTES = 7 * 24 * 60
    # Callers name calendar days: the trace detail tool takes a date-only `date_to`.
    CALENDAR_DAY_DATE_TO_IS_INCLUSIVE = True

    def date_from_for_filtering(self) -> datetime:
        return super().date_from()

    def date_to_for_filtering(self) -> datetime:
        return super().date_to()

    def date_from(self) -> datetime:
        return super().date_from() - timedelta(minutes=self.CAPTURE_RANGE_MINUTES)

    def date_to(self) -> datetime:
        return super().date_to() + timedelta(minutes=self.FORWARD_CAPTURE_RANGE_MINUTES)

    def date_to_for_filtering_as_hogql(self) -> ast.Expr:
        return timestamp_bound_as_hogql(self.date_to_for_filtering())


class TraceQueryRunner(AnalyticsQueryRunner[TraceQueryResponse]):
    query: TraceQuery
    cached_response: CachedTraceQueryResponse

    def __init__(
        self,
        *args: Any,
        bound_events_to_date_range: bool = False,
        posthog_tables_only: bool = False,
        bypass_property_access_control: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        # The trace view wants the whole trace whatever the date picker says, so the default reads
        # `ai_events` unbounded. A caller that grades a trace "as of" an instant opts in here, which
        # holds the event rows to `dateRange.date_to` before the SQL aggregates the totals.
        self._bound_events_to_date_range = bound_events_to_date_range
        # See query_ai_events. The trace view keeps the full catalog because its property filters
        # and modifiers can reference warehouse tables and group types.
        self._posthog_tables_only = posthog_tables_only
        self._bypass_property_access_control = bypass_property_access_control

    def _calculate(self) -> TraceQueryResponse:
        query_result = query_ai_events(
            query=self._build_query(),
            placeholders={"filter_conditions": self._get_where_clause(include_timestamp_bounds=False)},
            team=self.team,
            user=self.user,
            query_type=NodeKind.TRACE_QUERY,
            fall_back_to_events=True,
            fallback_placeholders={"filter_conditions": self._get_where_clause()},
            events_fallback=self._read_events_table,
            timings=self.timings,
            modifiers=self.modifiers,
            limit_context=self.limit_context,
            posthog_tables_only=self._posthog_tables_only,
            bypass_property_access_control=self._bypass_property_access_control,
        )

        columns: list[str] = query_result.columns or []
        sentiment_lookup = EMPTY_SENTIMENT_EVALUATION_LOOKUP
        if self.query.includeSentiment and query_result.results:
            sentiment_lookup = load_generation_sentiment_evaluations_for_traces(
                team=self.team,
                user=self.user,
                trace_ids=[self.query.traceId],
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
                query_type="TraceQuerySentimentEvaluations",
            )

        results = self._map_results(columns, query_result.results, sentiment_lookup)

        has_more = None
        events_limit = self.query.eventsLimit
        if events_limit is not None:
            # The query keeps one event past the limit, so a trace that still has it has more events.
            has_more = any(len(trace.events) > events_limit for trace in results)
            for trace in results:
                trace.events = trace.events[:events_limit]

        return TraceQueryResponse(
            columns=columns,
            results=results,
            hasMore=has_more,
            timings=query_result.timings,
            hogql=query_result.hogql,
            modifiers=self.modifiers,
        )

    def to_query(self):
        return self._build_query()

    def _build_query(self) -> ast.SelectQuery:
        # ai_events is a plain MergeTree fed by at-least-once ingestion, so one logical event
        # can land as several rows (the shared events table absorbs this via ReplacingMergeTree,
        # this table cannot). Collapse to one row per uuid before aggregating: otherwise sumIf
        # double-counts tokens/cost and the tree renders a node per duplicate row.
        query = parse_select(
            """
            SELECT
                deduped.trace_id AS id,
                any(deduped.session_id) AS ai_session_id,
                min(deduped.timestamp) AS first_timestamp,
                max(deduped.timestamp) AS last_timestamp,
                ifNull(
                    nullIf(argMinIf(deduped.distinct_id, deduped.timestamp, deduped.event = '$ai_trace'), ''),
                    argMin(deduped.distinct_id, deduped.timestamp)
                ) AS first_distinct_id,
                round(
                    coalesce(
                        -- The root $ai_trace event reports the wall-clock latency of the whole
                        -- trace, so its children are already inside that number. Same rule as
                        -- products/ai_observability/backend/queries/sessions.sql.
                        nullIf(maxIf(deduped.latency, deduped.event = '$ai_trace' AND deduped.latency > 0), 0),
                        CASE
                            -- If all events with latency are generations, sum them all
                            WHEN countIf(deduped.latency > 0 AND deduped.event != '$ai_generation') = 0
                                 AND countIf(deduped.latency > 0 AND deduped.event = '$ai_generation') > 0
                            THEN sumIf(deduped.latency,
                                       deduped.event = '$ai_generation' AND deduped.latency > 0
                                 )
                            -- Otherwise sum the direct children of the trace
                            ELSE sumIf(deduped.latency,
                                       deduped.parent_id IS NULL
                                       OR deduped.parent_id = deduped.trace_id
                                 )
                        END
                    ), 2
                ) AS total_latency,
                -- NULL means no event carried the field, 0 is a reported zero.
                -- nullIf(sum, 0) would collapse a real zero into NULL.
                if(countIf(isNotNull(deduped.input_tokens)
                           AND deduped.event IN ('$ai_generation', '$ai_embedding')) > 0,
                   sumIf(deduped.input_tokens,
                         deduped.event IN ('$ai_generation', '$ai_embedding')
                   ),
                   NULL
                ) AS input_tokens,
                if(countIf(isNotNull(deduped.output_tokens)
                           AND deduped.event IN ('$ai_generation', '$ai_embedding')) > 0,
                   sumIf(deduped.output_tokens,
                         deduped.event IN ('$ai_generation', '$ai_embedding')
                   ),
                   NULL
                ) AS output_tokens,
                if(countIf(isNotNull(deduped.input_cost_usd)
                           AND deduped.event IN ('$ai_generation', '$ai_embedding')) > 0,
                   round(sumIf(deduped.input_cost_usd,
                               deduped.event IN ('$ai_generation', '$ai_embedding')
                   ), 10),
                   NULL
                ) AS input_cost,
                if(countIf(isNotNull(deduped.output_cost_usd)
                           AND deduped.event IN ('$ai_generation', '$ai_embedding')) > 0,
                   round(sumIf(deduped.output_cost_usd,
                               deduped.event IN ('$ai_generation', '$ai_embedding')
                   ), 10),
                   NULL
                ) AS output_cost,
                if(countIf(isNotNull(deduped.total_cost_usd)
                           AND deduped.event IN ('$ai_generation', '$ai_embedding')) > 0,
                   round(sumIf(deduped.total_cost_usd,
                               deduped.event IN ('$ai_generation', '$ai_embedding')
                   ), 10),
                   NULL
                ) AS total_cost,
                arrayDistinct(
                    arraySort(
                        x -> x.3,
                        groupArrayIf(
                            tuple(deduped.uuid, deduped.event, deduped.timestamp, deduped.properties,
                                  deduped.input, deduped.output, deduped.output_choices,
                                  deduped.input_state, deduped.output_state, deduped.tools),
                            deduped.event != '$ai_trace'
                        )
                    )
                ) AS events,
                argMinIf(deduped.input_state,
                         deduped.timestamp, deduped.event = '$ai_trace'
                ) AS input_state,
                argMinIf(deduped.output_state,
                         deduped.timestamp, deduped.event = '$ai_trace'
                ) AS output_state,
                ifNull(
                    argMinIf(
                        ifNull(nullIf(deduped.span_name, ''), nullIf(deduped.trace_name, '')),
                        deduped.timestamp,
                        deduped.event = '$ai_trace'
                    ),
                    argMin(
                        ifNull(nullIf(deduped.span_name, ''), nullIf(deduped.trace_name, '')),
                        deduped.timestamp,
                    )
                ) AS trace_name
            FROM (
                SELECT
                    uuid, event, timestamp, distinct_id, properties,
                    trace_id, session_id, parent_id, span_name, trace_name,
                    latency, input_tokens, output_tokens,
                    input_cost_usd, output_cost_usd, total_cost_usd,
                    input, output, output_choices, input_state, output_state, tools
                FROM posthog.ai_events AS ai_events
                WHERE event IN (
                    '$ai_span', '$ai_generation', '$ai_embedding', '$ai_metric', '$ai_feedback', '$ai_trace'
                )
                  AND {filter_conditions}
                LIMIT 1 BY uuid
            ) AS deduped
            GROUP BY deduped.trace_id
            LIMIT 1
            """,
        )
        query = cast(ast.SelectQuery, query)
        if self.query.eventsLimit is not None:
            self._keep_earliest_events(query, self.query.eventsLimit + 1)
        return query

    @staticmethod
    def _keep_earliest_events(query: ast.SelectQuery, take: int) -> None:
        # The sort key leads with timestamp so the content columns are not compared.
        # The inner tuple has the same shape as the unlimited one, so _map_event reads both.
        events = next(item for item in query.select if isinstance(item, ast.Alias) and item.alias == "events")
        events.expr = parse_expr(
            """
            arrayMap(
                x -> x.3,
                groupArraySortedIf({take})(
                    tuple(deduped.timestamp, deduped.uuid,
                          tuple(deduped.uuid, deduped.event, deduped.timestamp, deduped.properties,
                                deduped.input, deduped.output, deduped.output_choices,
                                deduped.input_state, deduped.output_state, deduped.tools)),
                    deduped.event != '$ai_trace'
                )
            )
            """,
            placeholders={"take": ast.Constant(value=take)},
        )

    def _read_events_table(self, read: EventsTableRead) -> HogQLQueryResponse:
        """Read the trace from the shared events table, in the shape of the result of `_build_query`.

        The JSON events table rejects an aggregate over the whole properties column, so the totals
        come from the trace query without its events, and the events come from a read of plain rows.
        """
        totals = read(self._build_totals_query())
        if not totals.results:
            return totals
        # The rows query sets its own limit, and the limit context would cut the events of a long trace.
        rows = read(self._build_events_query(), limit_top_select=False)
        events = [tuple(row) for row in rows.results]
        events_index = (totals.columns or []).index("events")
        return totals.model_copy(
            update={"results": [[*row[:events_index], events, *row[events_index + 1 :]] for row in totals.results]}
        )

    def _build_totals_query(self) -> ast.SelectQuery:
        query = self._build_query()
        # The column stays, empty, so the response keeps the same columns. `_read_events_table` fills it.
        events = next(item for item in query.select if isinstance(item, ast.Alias) and item.alias == "events")
        events.expr = ast.Array(exprs=[])
        deduped = cast(ast.SelectQuery, cast(ast.JoinExpr, query.select_from).table)
        deduped.select = [
            column for column in deduped.select if cast(ast.Field, column).chain[0] not in EVENT_ONLY_COLUMNS
        ]
        return query

    def _build_events_query(self) -> ast.SelectQuery:
        # The same events, order and deduplication as the events column of `_build_query`.
        query = cast(
            ast.SelectQuery,
            parse_select(
                """
                SELECT uuid, event, timestamp, properties,
                       input, output, output_choices, input_state, output_state, tools
                FROM posthog.ai_events AS ai_events
                WHERE event IN ('$ai_span', '$ai_generation', '$ai_embedding', '$ai_metric', '$ai_feedback')
                  AND {filter_conditions}
                ORDER BY timestamp, uuid
                LIMIT 1 BY uuid
                """
            ),
        )
        events_limit = self.query.eventsLimit
        query.limit = ast.Constant(value=sys.maxsize if events_limit is None else events_limit + 1)
        return query

    def get_cache_payload(self) -> dict[str, Any]:
        payload = {
            **super().get_cache_payload(),
            # When the response schema changes, increment this version to invalidate the cache.
            "schema_version": 11,
            # Not part of the query schema, but it changes the rows the response is built from, so
            # a bounded and an unbounded read of the same trace must not share a cache entry.
            "bound_events_to_date_range": self._bound_events_to_date_range,
        }
        if self._bypass_property_access_control:
            payload["bypass_property_access_control"] = True
        return payload

    @cached_property
    def _date_range(self):
        # Minute-level precision for the capture range buffers
        return TraceQueryDateRange(self.query.dateRange, self.team, IntervalType.MINUTE, datetime.now())

    def cache_target_age(self, last_refresh: Optional[datetime], lazy: bool = False) -> Optional[datetime]:
        if last_refresh is None:
            return None

        return last_refresh + timedelta(minutes=1)

    def _get_where_clause(self, *, include_timestamp_bounds: bool = True) -> ast.Expr:
        where_exprs: list[ast.Expr] = []
        if include_timestamp_bounds:
            where_exprs.extend(
                [
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.GtEq,
                        left=ast.Field(chain=["ai_events", "timestamp"]),
                        right=self._date_range.date_from_as_hogql(),
                    ),
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.LtEq,
                        left=ast.Field(chain=["ai_events", "timestamp"]),
                        right=self._date_range.date_to_as_hogql(),
                    ),
                ]
            )

        if self._bound_events_to_date_range:
            # `date_to_as_hogql` above carries the 7 day forward buffer, which is wider than the
            # caller's bound, so the exact upper bound is added as its own clause. Only the upper
            # bound: a lower bound would drop the early events of the trace.
            where_exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.LtEq,
                    left=ast.Field(chain=["ai_events", "timestamp"]),
                    right=self._date_range.date_to_for_filtering_as_hogql(),
                )
            )

        where_exprs.append(
            ast.CompareOperation(
                left=ast.Field(chain=["trace_id"]),
                op=ast.CompareOperationOp.Eq,
                right=ast.Constant(value=self.query.traceId),
            ),
        )

        properties = filled_property_filters(self.query.properties)
        if properties:
            with self.timings.measure("property_filters"):
                for prop in properties:
                    where_exprs.append(property_to_expr(prop, self.team))

        return ast.And(exprs=where_exprs)

    def _map_event(self, event_tuple: tuple, sentiment_lookup: SentimentEvaluationLookup) -> LLMTraceEvent:
        event_uuid, event_name, event_timestamp, event_properties, *heavy = event_tuple
        heavy_columns = dict(zip(("input", "output", "output_choices", "input_state", "output_state", "tools"), heavy))
        event_id = str(event_uuid)
        properties = merge_heavy_properties(event_properties, heavy_columns)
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

    def _map_trace(
        self, result: dict[str, Any], created_at: datetime, sentiment_lookup: SentimentEvaluationLookup
    ) -> LLMTrace:
        generations = []
        for event_tuple in result["events"]:
            generations.append(self._map_event(event_tuple, sentiment_lookup))

        trace_dict = {
            **result,
            "created_at": created_at.isoformat(),
            "events": generations,
        }
        sentiment = sentiment_lookup.by_trace_id.get(str(result["id"]))
        if sentiment is not None:
            trace_dict["sentiment"] = sentiment
        for raw_key, parsed_key in [
            ("input_state", "input_state_parsed"),
            ("output_state", "output_state_parsed"),
        ]:
            raw = trace_dict.get(raw_key) or None
            trace_dict[raw_key] = raw
            if raw is not None:
                trace_dict[parsed_key] = parse_ai_property_value(raw)
        trace = LLMTrace.model_validate(
            {TRACE_FIELDS_MAPPING[key]: value for key, value in trace_dict.items() if key in TRACE_FIELDS_MAPPING}
        )
        return trace

    def _map_results(
        self, columns: list[str], query_results: list, sentiment_lookup: SentimentEvaluationLookup
    ) -> list[LLMTrace]:
        mapped_results = [dict(zip(columns, value)) for value in query_results]
        traces = []

        date_from = self._date_range.date_from_for_filtering()
        date_to = self._date_range.date_to_for_filtering()

        for result in mapped_results:
            # Overlap semantics: match sessions list behavior where a trace
            # is counted if ANY of its events fall in the date window.
            first_timestamp = cast(datetime, result["first_timestamp"])
            last_timestamp = cast(datetime, result["last_timestamp"])
            if first_timestamp > date_to or last_timestamp < date_from:
                continue

            traces.append(self._map_trace(result, first_timestamp, sentiment_lookup))

        return traces
