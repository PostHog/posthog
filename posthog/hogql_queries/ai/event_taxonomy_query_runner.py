import re
import json
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from posthog.schema import (
    CachedEventTaxonomyQueryResponse,
    EventTaxonomyItem,
    EventTaxonomyQuery,
    EventTaxonomyQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings, get_max_limit_for_context
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import action_to_expr
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Product, tags_context
from posthog.hogql_queries.ai.utils import TaxonomyCacheMixin
from posthog.hogql_queries.paginators import HogQLHasMorePaginator
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner
from posthog.models.event.new_events_schema import use_new_events_schema

from products.actions.backend.facade.api import get_action

DEFAULT_LIMIT = 500
SAMPLED_EVENTS = 100

# Properties that are not useful for AI.
_OMITTED_PROPERTY = re.compile(
    "|".join(
        [
            # events
            r"\$set",
            r"\$time",
            r"\$set_once",
            r"\$sent_at",
            "distinct_id",
            # privacy-related
            r"\$ip",
            # feature flags and experiments
            r"\$feature\/",
            # `\Z` ends the match at the end of the key. Python's `$` also matches before a final newline.
            r"^\$feature_flags\Z",
            r"^\$active_feature_flags\Z",
            r"\$feature_enrollment\/",
            r"\$feature_interaction\/",
            # product tours
            r"\$product_tour",
            # flatten-properties-plugin
            "__",
            # surveys
            "survey_dismiss",
            "survey_responded",
            # other metadata
            "phjs",
            "partial_filter_chosen",
            "changed_action",
            "window-id",
            "changed_event",
            "partial_filter",
        ]
    )
)

_JSON_SHORT_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_JSON_ESCAPED_CHARACTER = re.compile(r'["\\\x00-\x1f\u2028\u2029]')
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")
_SURROGATE = re.compile("[\ud800-\udfff]")


def _json_string(value: str) -> str:
    escaped = _JSON_ESCAPED_CHARACTER.sub(
        lambda match: _JSON_SHORT_ESCAPES.get(match[0], f"\\u{ord(match[0]):04X}"), value
    )
    return f'"{escaped}"'


def _json_number(value: float) -> str:
    """The shortest digits that read back as `value`, in exponent form below 1e-6 and from 1e21, as ClickHouse writes."""
    sign, digit_tuple, exponent = Decimal(repr(value)).normalize().as_tuple()
    digits = "".join(map(str, digit_tuple))
    point = len(digits) + cast(int, exponent)
    if len(digits) <= point <= 21:
        text = digits + "0" * (point - len(digits))
    elif 0 < point <= 21:
        text = f"{digits[:point]}.{digits[point:]}"
    elif -6 < point <= 0:
        text = f"0.{'0' * -point}{digits}"
    else:
        mantissa = f"{digits[0]}.{digits[1:]}" if len(digits) > 1 else digits
        text = f"{mantissa}e{point - 1}"
    return f"-{text}" if sign else text


def _json_text(value: Any, nested: bool = False) -> str:
    """A parsed JSON value written back as compact JSON text the way ClickHouse writes it, objects as pairs."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        # Inside an object or array, ClickHouse writes an integer outside the Int64 and UInt64 ranges as a string.
        return f'"{value}"' if nested and not -(2**63) <= value < 2**64 else str(value)
    if isinstance(value, float):
        return _json_number(value)
    if isinstance(value, str):
        return _json_string(value)
    if isinstance(value, list):
        return f"[{','.join(_json_text(member, nested=True) for member in value)}]"
    return "{" + ",".join(f"{_json_string(key)}:{_json_text(member, nested=True)}" for key, member in value) + "}"


def _sampled_taxonomy(rows: list[tuple[str, datetime]], max_values: int) -> list[EventTaxonomyItem]:
    """The properties of the sampled events, each with its most frequent values and its number of distinct values.

    Each value is the text `JSONExtractKeysAndValues(properties, 'String')` returns for it: a string as it is, and any
    other value as compact JSON. That function leaves out a member whose value is null.
    """
    values_by_key: dict[str, dict[str, tuple[int, datetime]]] = {}
    for properties, timestamp in rows:
        # Pairs keep a repeated key, which JSONExtractKeysAndValues returns once for each occurrence.
        document = json.loads(properties, object_pairs_hook=tuple)
        # ClickHouse returns no pairs for a document with a lone surrogate escape such as "\ud83d", and the response
        # cannot be written as JSON with one. json.loads decodes an escaped surrogate pair to one character, so a
        # surrogate left in the decoded document is a lone one. The check on the raw text skips most documents.
        if _SURROGATE_ESCAPE.search(properties) and _SURROGATE.search(_json_text(document)):
            continue
        for key, value in document:
            if value is None or value == "" or _OMITTED_PROPERTY.search(key):
                continue
            text = value if isinstance(value, str) else _json_text(value)
            values = values_by_key.setdefault(key, {})
            count, latest_seen = values.get(text, (0, timestamp))
            values[text] = (count + 1, max(latest_seen, timestamp))

    taxonomy: list[EventTaxonomyItem] = []
    for key, values in sorted(values_by_key.items(), key=lambda item: (-len(item[1]), item[0])):
        ranked = sorted(values, key=lambda text: (*values[text], text), reverse=True)
        taxonomy.append(EventTaxonomyItem(property=key, sample_values=ranked[:max_values], sample_count=len(values)))
    return taxonomy


class EventTaxonomyQueryRunner(TaxonomyCacheMixin, AnalyticsQueryRunner[EventTaxonomyQueryResponse]):
    """
    Retrieves the event or action taxonomy for the last 30 days: properties and N-most
    frequent property values for a property.
    """

    query: EventTaxonomyQuery
    cached_response: CachedEventTaxonomyQueryResponse
    settings: HogQLGlobalSettings | None

    def __init__(self, *args, settings: HogQLGlobalSettings | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.settings = settings
        self._use_new_events_schema = use_new_events_schema(self.team.pk, self.modifiers)
        self.paginator = HogQLHasMorePaginator(
            limit=self.query.limit or DEFAULT_LIMIT,
            offset=self.query.offset or 0,
        )

    def _calculate(self) -> EventTaxonomyQueryResponse:
        query = self.to_query()
        hogql = self.response_hogql(query)

        with tags_context(product=Product.MAX_AI):
            if self.query.properties:
                response = self.paginator.execute_hogql_query(
                    query_type="EventTaxonomyQuery",
                    query=query,
                    team=self.team,
                    user=self.user,
                    timings=self.timings,
                    modifiers=self.modifiers,
                    limit_context=self.limit_context,
                    context=self.build_hogql_context(use_new_events_schema=self._use_new_events_schema),
                )
                results = [
                    EventTaxonomyItem(property=prop, sample_values=sample_values, sample_count=sample_count)
                    for prop, sample_values, sample_count in self.paginator.results
                ]
                has_more = self.paginator.has_more()
            else:
                response = execute_hogql_query(
                    query_type="EventTaxonomyQuery",
                    query=query,
                    team=self.team,
                    user=self.user,
                    timings=self.timings,
                    modifiers=self.modifiers,
                    limit_context=self.limit_context,
                    context=self.build_hogql_context(use_new_events_schema=self._use_new_events_schema),
                )
                taxonomy = _sampled_taxonomy(response.results, self.query.maxPropertyValues or 5)
                # Page the way HogQLHasMorePaginator pages a query: one row past the limit shows that more exist, and
                # HogQL caps a top-level LIMIT at the limit context's maximum row count.
                fetched = min(self.paginator.limit + 1, get_max_limit_for_context(self.limit_context))
                page = taxonomy[self.paginator.offset : self.paginator.offset + fetched]
                results = page[: self.paginator.limit]
                has_more = len(page) > self.paginator.limit

        return EventTaxonomyQueryResponse(
            results=results,
            timings=response.timings,
            hogql=hogql,
            modifiers=self.modifiers,
            hasMore=has_more,
            limit=self.paginator.limit,
            offset=self.paginator.offset,
        )

    def to_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        if not self.query.properties:
            return self._get_sampled_events_query()

        count_expr = ast.Constant(value=self.query.maxPropertyValues or 5)

        return parse_select(
            """
                SELECT
                    key,
                    arrayMap(item -> item.3, arraySlice(reverse(arraySort(item -> (item.1, item.2, item.3), groupArray((value_count, latest_seen, value)))), 1, {count})) AS values,
                    count(DISTINCT value) AS total_count
                FROM {from_query}
                GROUP BY key
                ORDER BY total_count DESC, key ASC
            """,
            placeholders={
                "from_query": self._get_subquery(self.query.properties),
                "count": count_expr,
            },
        )

    def _get_subquery_filter(self) -> ast.Expr:
        date_filter = parse_expr("timestamp >= now() - INTERVAL 30 DAY")
        filter_expr: list[ast.Expr] = [date_filter]
        if self.query.event:
            filter_expr.append(
                ast.CompareOperation(
                    left=ast.Field(chain=["event"]),
                    op=ast.CompareOperationOp.Eq,
                    right=ast.Constant(value=self.query.event),
                )
            )
        elif self.query.actionId:
            action = get_action(action_id=self.query.actionId, project_id=self.team.project_id)
            filter_expr.append(action_to_expr(action))
        else:
            raise ValueError("Either event or action ID must be provided.")

        if self.query.properties:
            filter_expr.append(
                ast.Or(
                    exprs=[
                        ast.CompareOperation(
                            left=ast.Call(
                                name="JSONExtractString",
                                args=[ast.Field(chain=["properties"]), ast.Constant(value=prop)],
                            ),
                            op=ast.CompareOperationOp.NotEq,
                            right=ast.Constant(value=""),
                        )
                        for prop in self.query.properties
                    ]
                )
            )

        return ast.And(exprs=filter_expr)

    def _get_subquery(self, properties: list[str]) -> ast.SelectQuery:
        query = parse_select(
            """
                SELECT
                    key,
                    value,
                    count() as value_count,
                    max(timestamp) as latest_seen
                FROM (
                    SELECT
                        {props} as kv,
                        timestamp
                    FROM
                        events
                    WHERE {filter}
                )
                ARRAY JOIN kv.1 AS key, kv.2 AS value
                WHERE value IS NOT NULL AND value != ''
                GROUP BY key, value
            """,
            placeholders={
                "props": ast.Array(
                    exprs=[
                        ast.Tuple(
                            exprs=[
                                ast.Constant(value=prop),
                                ast.Call(
                                    name="JSONExtractString",
                                    args=[ast.Field(chain=["properties"]), ast.Constant(value=prop)],
                                ),
                            ]
                        )
                        for prop in properties
                    ]
                ),
                "filter": self._get_subquery_filter(),
            },
        )

        return cast(ast.SelectQuery, query)

    def _get_sampled_events_query(self) -> ast.SelectQuery:
        # ClickHouse evaluates the properties document for every row that passes WHERE, before it sorts and
        # applies LIMIT. The native events table builds that document from separate columns, which is expensive
        # for each row. The lower bound on the timestamp excludes the events that are older than the sample.
        query = parse_select(
            """
                SELECT
                    properties,
                    timestamp
                FROM
                    events
                WHERE {subquery_filter} AND timestamp >= (
                    SELECT min(timestamp)
                    FROM (
                        SELECT timestamp
                        FROM events
                        WHERE {subquery_filter}
                        ORDER BY timestamp desc
                        LIMIT {sampled_events}
                    )
                )
                ORDER BY timestamp desc
                LIMIT {sampled_events}
            """,
            placeholders={
                "subquery_filter": self._get_subquery_filter(),
                "sampled_events": ast.Constant(value=SAMPLED_EVENTS),
            },
        )

        return cast(ast.SelectQuery, query)
