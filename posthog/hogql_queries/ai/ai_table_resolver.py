from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

from prometheus_client import Counter, Histogram

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Product, tag_queries, tags_context
from posthog.hogql_queries.ai.ai_column_rewriter import (
    EVENTS_FALLBACK_PROPERTY_TYPE_OVERRIDES,
    rewrite_expr_for_events_table,
    rewrite_query_for_events_table,
)
from posthog.hogql_queries.ai.ai_property_rewriter import rewrite_expr_for_ai_events_table
from posthog.models.event.new_events_schema import use_new_events_schema
from posthog.ph_client import feature_enabled_or_false

AI_EVENTS_QUERY_TOTAL = Counter(
    "posthog_ai_events_query_total",
    "AI observability queries routed by query_ai_events, by read-path outcome.",
    labelnames=["source"],
)

AI_EVENTS_QUERY_DURATION_SECONDS = Histogram(
    "posthog_ai_events_query_duration_seconds",
    "Wall-clock duration of AI observability query executions, by read-path source.",
    labelnames=["source"],
    buckets=(0.025, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)

if TYPE_CHECKING:
    from posthog.schema import HogQLQueryResponse

    from posthog.hogql.constants import HogQLGlobalSettings, LimitContext
    from posthog.hogql.modifiers import HogQLQueryModifiers
    from posthog.hogql.timings import HogQLTimings

    from posthog.clickhouse.client.connection import Workload
    from posthog.models import Team, User


class AIEventsUnavailableError(Exception):
    """The requested AI events could not be served from the dedicated ai_events table
    and the caller opted out of the events fallback (``fall_back_to_events=False``)."""


def is_ai_events_enabled(team: Team) -> bool:
    """Kill switch for ai_events table reads.

    When disabled, all single-trace runners skip the ai_events attempt
    and query the events table directly.
    """
    return feature_enabled_or_false(
        "ai-events-table-rollout",
        str(team.id),
        groups={"organization": str(team.organization_id)},
        group_properties={"organization": {"id": str(team.organization_id)}},
        send_feature_flag_events=False,
    )


class AIEventsExpiredError(AIEventsUnavailableError):
    """The requested AI events exist in the shared events table but have aged out of
    ai_events (past its retention TTL)."""


class AIEventsNotFoundError(AIEventsUnavailableError):
    """The requested AI events were not found in either ai_events or the shared events table."""


class EventsTableRead(Protocol):
    def __call__(
        self, query: ast.SelectQuery | ast.SelectSetQuery, /, *, limit_top_select: bool = True
    ) -> HogQLQueryResponse: ...


def query_ai_events(
    query: ast.SelectQuery | ast.SelectSetQuery,
    placeholders: dict[str, ast.Expr],
    team: Team,
    query_type: str,
    *,
    user: User | None = None,
    fall_back_to_events: bool = False,
    fallback_placeholders: dict[str, ast.Expr] | None = None,
    events_fallback: Callable[[EventsTableRead], HogQLQueryResponse] | None = None,
    timings: HogQLTimings | None = None,
    modifiers: HogQLQueryModifiers | None = None,
    limit_context: LimitContext | None = None,
    settings: HogQLGlobalSettings | None = None,
    workload: Workload | None = None,
    posthog_tables_only: bool = False,
    bypass_property_access_control: bool = False,
) -> Any:
    """Execute a query written against the dedicated ai_events table.

    Queries should be written against ai_events using native column names. Placeholders
    may contain properties.$ai_* references (e.g. from property filters); they are
    rewritten to native columns for ai_events and back to properties.$ai_* when the query
    runs against the shared events table.

    ai_events has a retention TTL, 30 days unless the team's is extended; the shared events table
    is long-lived but has the heavy AI columns stripped. When ai_events returns no rows:

    - ``fall_back_to_events=True``: re-run against events and return that result. Use this
      for paths that stay useful without the heavy columns (trace shape, costs, navigation).
    - ``fall_back_to_events=False`` (default): an events row would be useless to the caller,
      so events is probed only to classify the miss — raising :class:`AIEventsExpiredError`
      (the data aged past the TTL) or :class:`AIEventsNotFoundError` (it never existed).

    ``fallback_placeholders`` lets callers keep predicates required by shared events out of
    the dedicated table query. They use the ai_events schema and are rewritten before execution.

    ``events_fallback`` replaces the rerun when ``fall_back_to_events=True``. It receives a function
    that runs a query written against ai_events on the shared events table, with the fallback
    placeholders, and it returns a result shaped like the result of ``query``. A caller needs it when
    ``query`` computes on the whole ``properties`` column, because the JSON events table rejects that.

    Pass the requesting ``user`` for interactive reads so member and role property rules
    apply on every read path. Userless background reads apply the project's default rules.
    Online evaluations opt into ``bypass_property_access_control`` to grade complete events
    as a project workflow, independently of user permissions.

    `workload` should be specified explicitly for batch / scheduled callers (e.g. usage
    reports). Inside a Celery task the `task_prerun` signal sets `Workload.OFFLINE` on
    the thread default, but outside Celery (Django shell, pytest, management commands)
    that signal does not fire — so callers that must run on a specific pool should not
    rely on it implicitly.

    ``posthog_tables_only=True`` compiles against PostHog's built-in tables only. Pass it when the
    query and its placeholders reference no warehouse table, view or group type. Without it, every
    call builds the team's full HogQL catalog, and on a team with thousands of warehouse tables
    that build holds the GIL for longer than the query itself takes.
    """
    optional_kwargs = {
        "timings": timings,
        "modifiers": modifiers,
        "limit_context": limit_context,
        "settings": settings,
        "workload": workload,
    }
    kwargs: dict[str, Any] = {
        "query_type": query_type,
        "team": team,
        "user": user,
        **{key: value for key, value in optional_kwargs.items() if value is not None},
    }
    if posthog_tables_only or bypass_property_access_control:
        kwargs["context"] = HogQLContext(
            team_id=team.pk,
            team=team,
            user=user,
            database=Database.create_for_posthog_tables(team, modifiers=modifiers) if posthog_tables_only else None,
            restricted_properties=set() if bypass_property_access_control else None,
        )

    with tags_context(product=Product.LLM_ANALYTICS):
        tag_queries(ai_query_source="dedicated_table")
        ai_placeholders = {k: rewrite_expr_for_ai_events_table(v) for k, v in placeholders.items()}
        with AI_EVENTS_QUERY_DURATION_SECONDS.labels(source="dedicated_table").time():
            result = execute_hogql_query(query=query, placeholders=ai_placeholders, **kwargs)
        if result.results:
            AI_EVENTS_QUERY_TOTAL.labels(source="dedicated_table").inc()
            return result

        read_events_table = _events_table_reader(
            team,
            user,
            modifiers,
            fallback_placeholders if fallback_placeholders is not None else placeholders,
            kwargs,
            posthog_tables_only=posthog_tables_only,
            bypass_property_access_control=bypass_property_access_control,
        )

        if fall_back_to_events:
            tag_queries(ai_query_source="shared_table_fallback")
            AI_EVENTS_QUERY_TOTAL.labels(source="shared_table_fallback").inc()
            with AI_EVENTS_QUERY_DURATION_SECONDS.labels(source="shared_table_fallback").time():
                if events_fallback is not None:
                    return events_fallback(read_events_table)
                return read_events_table(query)

        # The caller can't use heavy-column-stripped events rows, so probe events solely to
        # tell "aged past the TTL" apart from "never existed" and raise the matching error.
        with AI_EVENTS_QUERY_DURATION_SECONDS.labels(source="retention_probe").time():
            probe = read_events_table(query)
        if probe.results:
            tag_queries(ai_query_source="expired")
            AI_EVENTS_QUERY_TOTAL.labels(source="expired").inc()
            raise AIEventsExpiredError(f"AI events for {query_type} have aged past the ai_events retention window")
        tag_queries(ai_query_source="not_found")
        AI_EVENTS_QUERY_TOTAL.labels(source="not_found").inc()
        raise AIEventsNotFoundError(f"AI events for {query_type} were not found")


def _events_table_reader(
    team: Team,
    user: User | None,
    modifiers: HogQLQueryModifiers | None,
    placeholders: dict[str, ast.Expr],
    execute_kwargs: dict[str, Any],
    *,
    posthog_tables_only: bool,
    bypass_property_access_control: bool,
) -> EventsTableRead:
    events_schema = use_new_events_schema(team.pk, modifiers)
    database = (
        Database.create_for_posthog_tables(team, modifiers=modifiers)
        if posthog_tables_only
        else Database.create_for(team=team, user=user, modifiers=modifiers)
    )

    def read(query: ast.SelectQuery | ast.SelectSetQuery, /, *, limit_top_select: bool = True) -> HogQLQueryResponse:
        context = HogQLContext(
            team_id=team.pk,
            user=user,
            use_new_events_schema=events_schema,
            property_type_overrides=EVENTS_FALLBACK_PROPERTY_TYPE_OVERRIDES,
            restricted_properties=set() if bypass_property_access_control else None,
            database=database,
            limit_top_select=limit_top_select,
        )
        return execute_hogql_query(
            query=rewrite_query_for_events_table(query),
            placeholders={key: rewrite_expr_for_events_table(value) for key, value in placeholders.items()},
            **{**execute_kwargs, "context": context},
        )

    return read


# Query-routing list: event types whose full history lives in the dedicated ai_events table.
# The ingestion list (nodejs/src/ingestion/common/ai-event-types.ts) additionally
# contains the AI meta-events ($ai_tag, summaries, eval reports); they are excluded here
# because ai_events lacks their full history, so their queries must stay on the shared
# events table to avoid misreading the missing rows as expired data.
AI_EVENT_NAMES = frozenset(
    {
        "$ai_generation",
        "$ai_span",
        "$ai_trace",
        "$ai_embedding",
        "$ai_metric",
        "$ai_feedback",
        "$ai_evaluation",
    }
)
