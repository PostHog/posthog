import typing
from abc import ABC
from datetime import UTC, datetime, timedelta
from functools import cached_property
from math import ceil
from time import perf_counter
from typing import Any, Optional, Union
from zoneinfo import ZoneInfo

from django.conf import settings

import structlog
from prometheus_client import Counter
from structlog.contextvars import bound_contextvars

from posthog.schema import (
    ActionConversionGoal,
    CohortPropertyFilter,
    CustomEventConversionGoal,
    EventPropertyFilter,
    PersonPropertyFilter,
    SessionPropertyFilter,
    WebAgentAnalyticsQuery,
    WebBotsTableQuery,
    WebExternalClicksTableQuery,
    WebGoalsQuery,
    WebNotableChangesQuery,
    WebOverviewQuery,
    WebPageDirectoryQuery,
    WebPageURLSearchQuery,
    WebStatsTableQuery,
    WebVitalsPathBreakdownQuery,
)

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.schema.util.where_clause_extractor import (
    SESSION_BUFFER_DAYS,
    SessionMinTimestampWhereClauseExtractorV2,
    SessionMinTimestampWhereClauseExtractorV3,
    flatten_ors,
)
from posthog.hogql.errors import QueryError
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import (
    action_to_expr,
    apply_path_cleaning,
    get_property_key,
    get_property_type,
    property_to_expr,
)
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.visitor import TraversingVisitor, clone_expr

from posthog.caching.insights_api import BASE_MINIMUM_INSIGHT_REFRESH_INTERVAL, REDUCED_MINIMUM_INSIGHT_REFRESH_INTERVAL
from posthog.clickhouse.query_tagging import Feature, Product, get_query_tag_value, tag_queries
from posthog.hogql_queries.query_runner import (
    AnalyticsQueryResponseProtocol,
    AnalyticsQueryRunner,
    CacheKeyIgnoredField,
)
from posthog.hogql_queries.utils.query_compare_to_date_range import QueryCompareToDateRange
from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.hogql_queries.utils.query_previous_period_date_range import QueryPreviousPeriodDateRange
from posthog.models import User
from posthog.models.instance_setting import get_instance_setting
from posthog.schema_enums import SessionTableVersion

from products.access_control.backend.facade.api import team_has_property_access_rules
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.actions.backend.facade.api import get_action
from products.actions.backend.facade.contracts import Action, ActionNotFound
from products.web_analytics.backend.hogql_queries.first_pageview_attribution import first_pageview_session_filter_expr
from products.web_analytics.backend.hogql_queries.first_pageview_flag import (
    evaluate_team_rollout_flag,
    first_pageview_attribution_enabled,
    rewritable_session_filters,
)
from products.web_analytics.backend.hogql_queries.metrics import (
    WEB_ANALYTICS_QUERY_COUNTER,
    WEB_ANALYTICS_QUERY_DURATION,
    WEB_ANALYTICS_QUERY_ERRORS,
)
from products.web_analytics.backend.hogql_queries.session_restriction_preflight import (
    SessionCounts,
    cached_sessions_per_day,
    cached_web_sessions_per_day,
    counts_cache_key,
    hash_filters,
    lookup_session_counts,
    matching_certainly_over_cap,
    range_teaches_estimates,
    range_too_small_to_restrict,
    sessions_per_day_from_counts,
    store_sessions_per_day,
    store_web_sessions_per_day,
    web_sessions_per_day_from_counts,
)
from products.web_analytics.backend.hogql_queries.traffic_type import get_traffic_category_expr, get_traffic_type_expr
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import (
    compute_filters_eligibility_hash,
    compute_shape_key,
    is_background_warming_request,
    is_precompute_enabled_for_team,
    is_team_above_volume_floor,
)
from products.web_analytics.backend.warming.predictive import warming_arm
from products.web_analytics.backend.warming.read_history import record_shape_read

logger = structlog.get_logger(__name__)

# Tracks how often a web analytics query is served without the events↔sessions join,
# so the trial rollout can be monitored per query family against the join path.
WEB_ANALYTICS_NO_JOIN_SERVED = Counter(
    "web_analytics_no_join_served_total",
    "Web analytics queries served by a no-session-join fast path.",
    ["family"],
)

# Ceiling on the number of matching session ids a session-id-set fast path may ship
# to shards via GLOBAL IN. Cross-team prod validation: memory scales ~linearly at
# ~190 MiB per million ids on the sessions side; the id-set shape beats the join at
# 4-5M ids (3.8s/727MiB vs 6.8s/4.5GiB at 3.8M); the extrapolated crossover where
# the shipped set stops paying is ~20M. 10M caps session-id-set memory at ~2 GiB —
# under half the join's typical footprint — with margin before the crossover.
SESSION_ID_SET_MAX_MATCHING_SESSIONS = 10_000_000

# Expands the env allowlist without a deploy: per-team/percent targeting and the
# kill switch live in the flag UI. The allowlist stays as the flag-independent base.
SESSION_ID_SET_FEATURE_FLAG_KEY = "web-analytics-session-id-set"

# Rolls out restricting the sessions side of live queries to the sessions the events side matched.
SESSION_RESTRICTION_FEATURE_FLAG_KEY = "web-analytics-session-restriction"
# The restriction costs one more scan of the matching events, and it saves the aggregation of every session it
# drops. It pays only when the range holds enough sessions for that saving to exceed the extra scan, and when most
# of those sessions have no matching event, as for a team whose sessions also come from server-side or AI events.
SESSION_RESTRICTION_MIN_SESSIONS_IN_RANGE = 2_000_000
SESSION_RESTRICTION_MAX_MATCHING_SHARE = 0.5

# A cached count can be an hour old, and the matching sessions of a range that includes today grow in that
# time. A cached count this close to the cap declines, so only a fresh count is held to the exact cap.
SESSION_RESTRICTION_CACHED_COUNT_CAP_SHARE = 0.8

# Turns on the sessionFilterGlobalJoin modifier for a team. A modifier set on the query itself wins.
SESSION_FILTER_GLOBAL_JOIN_FEATURE_FLAG_KEY = "web-analytics-session-filter-global-join"

# Property filter types that resolve only to PostHog's built-in tables: events, sessions, persons,
# elements and the cohort membership tables. A person property joined in from the warehouse has its
# own type, `data_warehouse_person_property`, so a plain person filter never reads the warehouse.
_POSTHOG_TABLE_PROPERTY_TYPES = frozenset({"event", "session", "person", "cohort", "element"})

WebQueryNode = Union[
    WebOverviewQuery,
    WebStatsTableQuery,
    WebGoalsQuery,
    WebExternalClicksTableQuery,
    WebAgentAnalyticsQuery,
    WebPageDirectoryQuery,
    WebBotsTableQuery,
    WebVitalsPathBreakdownQuery,
    WebPageURLSearchQuery,
    WebNotableChangesQuery,
]

WAR = typing.TypeVar("WAR", bound=AnalyticsQueryResponseProtocol)


def _expr_reads_session_field(expr: ast.Expr) -> bool:
    found = False

    class Visitor(TraversingVisitor):
        def visit_field(self, node: ast.Field) -> None:
            nonlocal found
            # The events table reaches sessions only through its `session` lazy join. A match elsewhere in a chain
            # only declines the restriction, which is safe.
            if "session" in node.chain:
                found = True

    Visitor().visit(expr)
    return found


def session_restriction_pays(
    matching_sessions: Optional[int], sessions_in_range: Optional[int], *, cached: bool = False
) -> bool:
    if matching_sessions is None or not sessions_in_range:
        return False
    max_matching_sessions = SESSION_ID_SET_MAX_MATCHING_SESSIONS * (
        SESSION_RESTRICTION_CACHED_COUNT_CAP_SHARE if cached else 1
    )
    return (
        sessions_in_range >= SESSION_RESTRICTION_MIN_SESSIONS_IN_RANGE
        and matching_sessions <= max_matching_sessions
        and matching_sessions <= SESSION_RESTRICTION_MAX_MATCHING_SHARE * sessions_in_range
    )


class WebAnalyticsQueryRunner(AnalyticsQueryRunner[WAR], ABC):
    # The `sampling`/`samplingFactor` query fields are accepted for API schema
    # compatibility but intentionally ignored: web analytics always returns
    # exact numbers. Sampling was never exposed in the product UI and prod
    # query_log shows zero queries requesting it, so runners neither inject
    # SAMPLE clauses nor scale results.
    query: WebQueryNode
    query_type: type[WebQueryNode]
    cache_key_ignored_fields = (CacheKeyIgnoredField(name="useWebAnalyticsPrecompute", when_value_in=(True,)),)
    bypass_warehouse_access_control: bool = False
    # The oldest `computed_at` across every lazy precompute ensure that this runner served from.
    # A response that combines several windows (current and compare periods) is only as fresh as its stalest window.
    lazy_precompute_computed_at: Optional[datetime] = None

    def __init__(self, *args: Any, bypass_warehouse_access_control: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.bypass_warehouse_access_control = bypass_warehouse_access_control

    def __post_init__(self) -> None:
        super().__post_init__()
        # The legacy web_pre_aggregated_* tables are being dropped, so neither a project's stored modifier nor a
        # query's own value may route a read to them.
        self.modifiers.useWebAnalyticsPreAggregatedTables = False
        # Runs again after dashboard filters are applied, which can add or remove a session filter.
        if not hasattr(self, "_session_filter_global_join_requested"):
            self._session_filter_global_join_requested = self.modifiers.sessionFilterGlobalJoin
        if self._session_filter_global_join_requested is not None:
            return
        has_session_filter = any(
            getattr(prop, "type", None) == "session" for prop in getattr(self.query, "properties", None) or []
        )
        enabled = has_session_filter and evaluate_team_rollout_flag(
            self.team,
            SESSION_FILTER_GLOBAL_JOIN_FEATURE_FLAG_KEY,
            "web_analytics_session_filter_global_join_flag_failed",
        )
        self.modifiers.sessionFilterGlobalJoin = True if enabled else None

    def record_lazy_precompute_computed_at(self, computed_at: datetime) -> None:
        if self.lazy_precompute_computed_at is None or computed_at < self.lazy_precompute_computed_at:
            self.lazy_precompute_computed_at = computed_at

    def lazy_precompute_stale(self) -> Optional[bool]:
        # The lazy modules mark serve-stale reads via tag_queries(precompute_stale=True)
        # before executing the read; surfacing it on the response lets clients (and the
        # frontend's 'query completed' telemetry) see it too. None when served fresh.
        return True if get_query_tag_value("precompute_stale") else None

    def lazy_precompute_computed_at_iso(self) -> Optional[str]:
        if self.lazy_precompute_computed_at is None:
            return None
        return self.lazy_precompute_computed_at.astimezone(UTC).isoformat()

    def get_cache_payload(self) -> dict:
        payload = super().get_cache_payload()
        # The base fingerprint does not see a warehouse table that a test-account filter reads through a join,
        # so a bypass run and a user run would share one cache entry. The separate key stops a user who is
        # denied that table from reading a result that a bypass run computed.
        if self.bypass_warehouse_access_control:
            payload["bypass_warehouse_access_control"] = True
        return payload

    def single_flight_variant(self) -> str:
        variant = super().single_flight_variant()
        if self.bypass_warehouse_access_control:
            return f"{variant}:bypass_warehouse_access_control"
        return variant

    def query_strategy(self) -> str | None:
        return None

    def clickhouse_query_type(self) -> str | None:
        return None

    def validate_query_runner_access(self, user: User) -> bool:
        user_access_control = UserAccessControl(user=user, team=self.team)
        return user_access_control.assert_access_level_for_resource("web_analytics", "viewer")

    def calculate(self) -> WAR:
        # `filters_eligibility_hash` is bound on structlog contextvars here so every
        # structured log emitted inside this request — `web_analytics_query`,
        # each lazy-precompute path's `*_rejected` / `*_eligible`, and the
        # framework's `lazy_computation.executed` — automatically carries it
        # via the `merge_contextvars` processor. Joining log streams by cache
        # key needs no further plumbing. The body is inlined inside the
        # contextvar block (rather than delegated to a helper) so existing
        # tests that call `WebAnalyticsQueryRunner.calculate(<MagicMock>)`
        # exercise it directly.
        with bound_contextvars(filters_eligibility_hash=self.filters_eligibility_hash):
            # Tag everything ClickHouse will see for this request in one call so
            # every downstream `sync_execute` (live, preagg, lazy precompute)
            # inherits a coherent `log_comment` payload.
            #
            # `product`/`feature` are required so DEBUG-mode `sync_execute` doesn't
            # trip `UntaggedQueryError`. `query` is set here because the HTTP
            # layer (`posthog/api/services/query.py`) tags only the wrapping
            # payload — the weekly digest workflow (and any other non-HTTP
            # caller) reaches the runner directly with `log_comment.query`
            # empty, so each runner records its own payload.
            #
            # `filters_eligibility_hash` deliberately stays out of the tag
            # payload: `system.query_log` retention is sub-day on prod ClickHouse,
            # so the hash is only useful on a multi-day source. It lives on the
            # structlog contextvar (Loki, ~14 d retention) only.
            query_kind = getattr(self.query, "kind", "Unknown")
            breakdown_value = getattr(self.query, "breakdownBy", None)
            breakdown_label = breakdown_value.value if breakdown_value is not None else "none"
            has_conversion_goal = "true" if getattr(self.query, "conversionGoal", None) else "false"

            tag_kwargs: dict[str, object] = {
                "product": Product.WEB_ANALYTICS,
                "feature": Feature.QUERY,
                "query": self.query.model_dump(mode="json"),
            }
            if breakdown_value is not None:
                tag_kwargs["breakdown_by"] = [breakdown_value.value]
            tag_queries(**tag_kwargs)

            logger.info(
                "web_analytics_query_started",
                team_id=self.team.pk,
                query_kind=query_kind,
            )

            start = perf_counter()
            response: Optional[WAR] = None
            error_type = ""
            query_strategy: str | None = None
            clickhouse_query_type: str | None = None

            try:
                response = super().calculate()
                return response
            except Exception as exc:
                error_type = type(exc).__name__
                raise
            finally:
                duration_s = perf_counter() - start

                try:
                    query_strategy = self.query_strategy()
                    clickhouse_query_type = self.clickhouse_query_type()
                except Exception:
                    query_strategy = query_strategy or "strategy_resolution_failed"
                    clickhouse_query_type = clickhouse_query_type or None

                pre_compute_strategy_label = "unknown"
                if response is not None:
                    strategy = getattr(response, "preComputeStrategy", None)
                    if strategy is not None:
                        pre_compute_strategy_label = str(strategy)

                query_strategy_label = query_strategy or "none"
                metric_labels = {
                    "query_kind": query_kind,
                    "query_strategy": query_strategy_label,
                    "pre_compute_strategy": pre_compute_strategy_label,
                    "breakdown": breakdown_label,
                    "has_conversion_goal": has_conversion_goal,
                }
                WEB_ANALYTICS_QUERY_DURATION.labels(**metric_labels).observe(duration_s)
                WEB_ANALYTICS_QUERY_COUNTER.labels(**metric_labels).inc()

                if error_type:
                    WEB_ANALYTICS_QUERY_ERRORS.labels(
                        query_kind=query_kind,
                        query_strategy=query_strategy_label,
                        breakdown=breakdown_label,
                        error_type=error_type,
                    ).inc()

                logger.info(
                    "web_analytics_query",
                    team_id=self.team.pk,
                    organization_id=str(self.team.organization_id),
                    user_id=get_query_tag_value("user_id"),
                    query_kind=query_kind,
                    query_strategy=query_strategy,
                    clickhouse_query_type=clickhouse_query_type,
                    breakdown=breakdown_label,
                    has_conversion_goal=has_conversion_goal,
                    pre_compute_strategy=pre_compute_strategy_label,
                    duration_s=round(duration_s, 4),
                    error=bool(error_type),
                    error_type=error_type or None,
                    filter_count=len(self.query.properties),
                    date_from=self.query_date_range.date_from_str,
                    date_to=self.query_date_range.date_to_str,
                )

    @cached_property
    def should_skip_session_join(self) -> bool:
        """Whether this query can be served by independent events/sessions scans.

        The events↔sessions join exists so filters on events can constrain which
        sessions contribute to session-level metrics (duration, bounce rate). When
        nothing in the query constrains session membership, both sides can be
        aggregated independently — the join only multiplies cost, because the
        sessions-side subquery is re-executed on every shard of the events cluster
        (10× read amplification on US prod; measured 5.5-14.7× latency and 8-25×
        memory vs the two-scan variants).

        Runners that support a no-join query shape check this gate; anything not
        covered falls through to the join path untouched.
        """
        if not self._team_in_no_join_rollout():
            return False
        if getattr(self.query, "conversionGoal", None):
            return False
        if getattr(self.query, "properties", None):
            return False
        # Test-account filters are event/person property filters, so they constrain
        # session membership the same way user filters do.
        if self._test_account_filters:
            return False
        return True

    def _team_in_no_join_rollout(self) -> bool:
        if self.team.pk in settings.WEB_ANALYTICS_NO_JOIN_TEAM_IDS:
            return True
        percent = settings.WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT
        # Deterministic per-team bucketing: query results must come from one code
        # path for everyone on a team, so the rollout unit is the team, not the user.
        return percent > 0 and self.team.pk % 100 < percent

    @cached_property
    def _session_id_set_flag_enabled(self) -> bool:
        return evaluate_team_rollout_flag(
            self.team, SESSION_ID_SET_FEATURE_FLAG_KEY, "web_analytics_session_id_set_flag_evaluation_failed"
        )

    def _session_id_set_common_eligibility(self) -> bool:
        """Shared gates for the session-id-set fast paths (filtered two-scan shape).

        A filter is only evaluable events-side when it's an event property filter
        (user filters) or an event/person test-account filter (person props via
        person-on-events). Session/cohort filters can't feed the id collection
        and keep the join path. Runners add their own shape-specific gates on top.
        """
        if self.team.pk not in settings.WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS and not self._session_id_set_flag_enabled:
            return False
        if getattr(self.query, "conversionGoal", None):
            return False
        properties = getattr(self.query, "properties", None) or []
        if not properties and not self._test_account_filters:
            return False
        if not all(isinstance(p, EventPropertyFilter) for p in properties):
            return False
        if not all(f.get("type") in ("event", "person") for f in self._test_account_filters):
            return False
        return True

    def _run_session_id_set_preflight(self, filters: ast.Expr, query_type: str) -> bool:
        """Preflight: is the filtered session-id set small enough to ship to shards?

        A cheap count over the filtered events (materialized columns only) — the
        events scan is work the id collection does anyway, so this bounds the
        worst case at one extra sub-second query for eligible teams. Fails closed
        to the join path on error.
        """
        count_query = parse_select(
            """
SELECT uniq(events.$session_id_uuid) AS matching_sessions
FROM events
WHERE and(
    events.$session_id_uuid IS NOT NULL,
    {event_type_expr},
    {inside_timestamp_period},
    {filters},
)
            """,
            placeholders={
                "event_type_expr": self.event_type_expr,
                "inside_timestamp_period": self._periods_expression("timestamp"),
                "filters": filters,
            },
        )
        try:
            response = execute_hogql_query(
                query_type=query_type,
                query=count_query,
                team=self.team,
                user=self.user,
                bypass_warehouse_access_control=self.bypass_warehouse_access_control,
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
                **self._hogql_context_kwargs(),
            )
            matching = response.results[0][0] if response.results else None
            if matching is None:
                return False
            return matching <= SESSION_ID_SET_MAX_MATCHING_SESSIONS
        except Exception as e:
            logger.exception("web_analytics_session_id_set_preflight_failed", error=e, query_type=query_type)
            return False

    @cached_property
    def _session_restriction_flag_enabled(self) -> bool:
        return evaluate_team_rollout_flag(
            self.team, SESSION_RESTRICTION_FEATURE_FLAG_KEY, "web_analytics_session_restriction_flag_evaluation_failed"
        )

    @cached_property
    def restricts_sessions_to_event_sessions(self) -> bool:
        """Whether the live query reads only the sessions that the events side matched.

        Each sessions subquery this restricts is read only for the sessions of the matching events, so the
        restriction cannot change a result. It only changes cost, so a preflight decides from the session counts.
        """
        if self.modifiers.sessionTableVersion == SessionTableVersion.V1:
            return False
        if not self._session_restriction_flag_enabled:
            return False
        # A conversion goal can read person or session fields that the pushdown drops, so its sessions would
        # differ from the preflight's count, or lose their pageviews (see `_where_has_or_mixing_session_branches`).
        if getattr(self.query, "conversionGoal", None) or self._where_has_or_mixing_session_branches():
            tag_queries(web_analytics_sessions_restricted=False)
            return False
        started = perf_counter()
        restricted = self._run_session_restriction_preflight()
        # Tagged both ways, so query_log tells declined reads (False) apart from reads with the flag off (no tag).
        # The preflight's time goes on the main read, so query_log can add it to that read's own duration.
        tag_queries(
            web_analytics_sessions_restricted=restricted,
            web_analytics_session_restriction_preflight_ms=round((perf_counter() - started) * 1000),
        )
        return restricted

    def _where_has_or_mixing_session_branches(self) -> bool:
        """Whether an OR in the query's filters has branches that read session fields and branches that do not.

        The lazy join's pushdown keeps only the OR branches that read the session, because it assumes the other
        rows never read session columns. A web analytics query reads session columns for every row, so the rows of
        the dropped branches would lose their sessions.
        """
        mixed = False

        class Visitor(TraversingVisitor):
            def _visit_disjuncts(self, exprs: list[ast.Expr]) -> None:
                nonlocal mixed
                reads_session = [_expr_reads_session_field(expr) for expr in flatten_ors(exprs)]
                if any(reads_session) and not all(reads_session):
                    mixed = True
                for expr in exprs:
                    self.visit(expr)

            def visit_or(self, node: ast.Or) -> None:
                self._visit_disjuncts(node.exprs)

            def visit_call(self, node: ast.Call) -> None:
                if node.name == "or":
                    self._visit_disjuncts(node.args)
                else:
                    super().visit_call(node)

        Visitor().visit(self.all_properties())
        return mixed

    def events_evaluable_filters(self) -> ast.Expr:
        """The user and test-account filters on event properties, which the lazy join's pushdown keeps.

        The pushdown drops person, session, cohort and group filters, so the preflight leaves them out too. The
        events these filters match are a superset of the events the full filters match.
        """
        return property_to_expr(self._events_evaluable_property_filters(), team=self.team)

    def _events_evaluable_property_filters(self) -> list[Any]:
        return [
            p
            for p in [*self.effective_query_properties, *self._test_account_filters]
            if get_property_type(p) == "event"
        ]

    def _run_session_restriction_preflight(self) -> bool:
        sessions_table = (
            "raw_sessions_v3" if self.modifiers.sessionTableVersion == SessionTableVersion.V3 else "raw_sessions"
        )
        periods = [self.query_date_range]
        if self.query_compare_to_date_range is not None:
            periods.append(self.query_compare_to_date_range)
        days = (self.query_date_range.date_to().date() - self.query_date_range.date_from().date()).days + 1
        # A range that ends before it starts has no rows to restrict, and no per-day rate to estimate from.
        if days < 1:
            return False

        sessions_per_day = cached_sessions_per_day(self.team.pk, sessions_table)
        if range_too_small_to_restrict(
            sessions_per_day, days, len(periods), min_sessions_in_range=SESSION_RESTRICTION_MIN_SESSIONS_IN_RANGE
        ):
            tag_queries(web_analytics_session_restriction_preflight_skipped="small_range")
            return False
        # A session or person filter does not narrow the count, because the preflight keeps event filters only.
        event_filters = self._events_evaluable_property_filters()
        if not event_filters and matching_certainly_over_cap(
            cached_web_sessions_per_day(self.team.pk),
            days,
            len(periods),
            max_matching_sessions=SESSION_ID_SET_MAX_MATCHING_SESSIONS,
        ):
            tag_queries(web_analytics_session_restriction_preflight_skipped="matching_over_cap")
            return False

        lookup = lookup_session_counts(
            counts_cache_key(
                team_id=self.team.pk,
                sessions_table=sessions_table,
                periods=[(p.date_from(), p.date_to()) for p in periods],
                filters_hash=hash_filters(event_filters),
            ),
            self._count_restriction_sessions,
        )
        if lookup.counts is None:
            if lookup.count_in_flight:
                tag_queries(web_analytics_session_restriction_preflight_skipped="count_in_flight")
            return False
        if not lookup.cached and range_teaches_estimates(
            self.query_date_range.date_from(), self.query_date_range.date_to(), self.query_date_range.now_with_timezone
        ):
            store_sessions_per_day(
                self.team.pk, sessions_table, sessions_per_day_from_counts(lookup.counts.in_range, days, len(periods))
            )
            if not event_filters:
                store_web_sessions_per_day(
                    self.team.pk, web_sessions_per_day_from_counts(lookup.counts.matching, days, len(periods))
                )
        tag_queries(
            web_analytics_session_restriction_matching_sessions=lookup.counts.matching,
            web_analytics_session_restriction_sessions_in_range=lookup.counts.in_range,
            web_analytics_session_restriction_preflight_cached=lookup.cached,
        )
        return session_restriction_pays(lookup.counts.matching, lookup.counts.in_range, cached=lookup.cached)

    def _count_restriction_sessions(self) -> Optional[SessionCounts]:
        v3 = self.modifiers.sessionTableVersion == SessionTableVersion.V3
        raw_table = "raw_sessions_v3" if v3 else "raw_sessions"
        extractor = SessionMinTimestampWhereClauseExtractorV3 if v3 else SessionMinTimestampWhereClauseExtractorV2
        # The sessions subquery reads each period with a buffer, and not the gap between a period and its comparison.
        periods = [self.query_date_range]
        if self.query_compare_to_date_range is not None:
            periods.append(self.query_compare_to_date_range)
        sessions_in_periods = ast.Or(
            exprs=[
                parse_expr(
                    "and({start} >= {date_from} - toIntervalDay({buffer_days}), {start_copy} <= {date_to} + toIntervalDay({buffer_days}))",
                    placeholders={
                        "start": clone_expr(extractor.timestamp_field),
                        "start_copy": clone_expr(extractor.timestamp_field),
                        "date_from": period.date_from_as_hogql(),
                        "date_to": period.date_to_as_hogql(),
                        "buffer_days": ast.Constant(value=SESSION_BUFFER_DAYS),
                    },
                )
                for period in periods
            ]
        )
        count_query = parse_select(
            """
SELECT
    (
        SELECT uniq(events.$session_id_uuid)
        FROM events
        WHERE and(
            events.$session_id_uuid IS NOT NULL,
            {event_type_expr},
            {inside_timestamp_period},
            {filters},
        )
    ) AS matching_sessions,
    (
        SELECT uniq(session_id_v7)
        FROM {raw_table}
        WHERE {sessions_in_periods}
    ) AS sessions_in_range
            """,
            placeholders={
                "raw_table": ast.Field(chain=[raw_table]),
                "event_type_expr": self.event_type_expr,
                "inside_timestamp_period": self._periods_expression("timestamp"),
                "filters": self.events_evaluable_filters(),
                "sessions_in_periods": sessions_in_periods,
            },
        )
        try:
            response = execute_hogql_query(
                query_type="web_analytics_session_restriction_preflight",
                query=count_query,
                team=self.team,
                user=self.user,
                bypass_warehouse_access_control=self.bypass_warehouse_access_control,
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
                **self._hogql_context_kwargs(),
            )
        except Exception as e:
            logger.exception("web_analytics_session_restriction_preflight_failed", error=e)
            return None
        if not response.results:
            return None
        matching, in_range = response.results[0]
        if matching is None or in_range is None:
            return None
        return SessionCounts(matching=matching, in_range=in_range)

    @cached_property
    def filters_eligibility_hash(self) -> Optional[str]:
        """Stable hash of the user-facing query inputs that would fragment a
        precompute cache key. Bound on the structlog contextvars in
        `calculate()` so every log emitted inside the request — including the
        framework's `lazy_computation.executed` — carries it automatically and
        the log streams can be joined for queries-per-distinct-cache-key
        analysis. See `compute_filters_eligibility_hash` for the exact field set."""
        try:
            return compute_filters_eligibility_hash(self.query, self.team.timezone)
        except Exception:
            return None

    @cached_property
    def _timezone_info(self) -> ZoneInfo:
        return self._current_timezone_info()

    def _current_timezone_info(self) -> ZoneInfo:
        # Respect the convertToProjectTimezone modifier for date range calculation
        # When convertToProjectTimezone=False, use UTC for both date boundaries AND column conversion
        if self.modifiers and not self.modifiers.convertToProjectTimezone:
            return ZoneInfo("UTC")
        return self.team.timezone_info

    @cached_property
    def query_date_range(self):
        return self._build_query_date_range()

    @cached_property
    def query_compare_to_date_range(self):
        return self._build_compare_to_date_range()

    def _build_query_date_range(self, timezone_info: ZoneInfo | None = None) -> QueryDateRange:
        timezone_info = timezone_info or self._timezone_info
        return QueryDateRange(
            date_range=self.query.dateRange,
            team=self.team,
            timezone_info=timezone_info,
            interval=self.query.interval,
            now=datetime.now(timezone_info),
        )

    def _build_compare_to_date_range(self, timezone_info: ZoneInfo | None = None) -> QueryDateRange | None:
        timezone_info = timezone_info or self._timezone_info
        if self.query.compareFilter is not None:
            if isinstance(self.query.compareFilter.compare_to, str):
                return QueryCompareToDateRange(
                    date_range=self.query.dateRange,
                    team=self.team,
                    interval=self.query.interval,
                    now=datetime.now(timezone_info),
                    timezone_info=timezone_info,
                    compare_to=self.query.compareFilter.compare_to,
                )
            elif self.query.compareFilter.compare:
                return QueryPreviousPeriodDateRange(
                    date_range=self.query.dateRange,
                    team=self.team,
                    interval=self.query.interval,
                    now=datetime.now(timezone_info),
                    timezone_info=timezone_info,
                )

        return None

    def _sessions_reads_from(self) -> datetime | None:
        if self.query.dateRange is not None and self.query.dateRange.date_from == "all":
            return None
        # Built afresh rather than read from the cached ranges, because the base runner asks before dashboard filters
        # are applied and again after, and a cached range would keep the first answer.
        timezone_info = self._current_timezone_info()
        periods = [self._build_query_date_range(timezone_info), self._build_compare_to_date_range(timezone_info)]
        return min(period.date_from() for period in periods if period is not None)

    def _current_period_expression(self, field="start_timestamp"):
        return ast.Call(
            name="and",
            args=[
                ast.CompareOperation(
                    left=ast.Field(chain=[field]),
                    right=self.query_date_range.date_from_as_hogql(),
                    op=ast.CompareOperationOp.GtEq,
                ),
                ast.CompareOperation(
                    left=ast.Field(chain=[field]),
                    right=self.query_date_range.date_to_as_hogql(),
                    op=ast.CompareOperationOp.LtEq,
                ),
            ],
        )

    def _previous_period_expression(self, field="start_timestamp"):
        # NOTE: Returning `ast.Constant(value=None)` is painfully slow, make sure we return a boolean
        if not self.query_compare_to_date_range:
            return ast.Constant(value=False)

        return ast.Call(
            name="and",
            args=[
                ast.CompareOperation(
                    left=ast.Field(chain=[field]),
                    right=self.query_compare_to_date_range.date_from_as_hogql(),
                    op=ast.CompareOperationOp.GtEq,
                ),
                ast.CompareOperation(
                    left=ast.Field(chain=[field]),
                    right=self.query_compare_to_date_range.date_to_as_hogql(),
                    op=ast.CompareOperationOp.LtEq,
                ),
            ],
        )

    def _periods_expression(self, field="timestamp"):
        return ast.Call(
            name="or",
            args=[
                self._current_period_expression(field),
                self._previous_period_expression(field),
            ],
        )

    @cached_property
    def pathname_property_filter(self) -> Optional[EventPropertyFilter]:
        for p in self.query.properties:
            if isinstance(p, EventPropertyFilter) and p.key == "$pathname":
                return p
        return None

    @cached_property
    def _first_pageview_attribution_enabled(self) -> bool:
        return first_pageview_attribution_enabled(self.team)

    @cached_property
    def rewritten_first_pageview_filters(self) -> list[SessionPropertyFilter]:
        """Session-property filters this query serves with first-pageview semantics.

        Empty unless the flag is on, so every gate keyed on this is a no-op while
        it is off. The list scan runs before the flag so a query carrying no
        drill-down filter never reaches the flag service.
        """
        rewritable = rewritable_session_filters(getattr(self.query, "properties", None))
        if not rewritable or not self._first_pageview_attribution_enabled:
            return []
        return rewritable

    @cached_property
    def effective_query_properties(
        self,
    ) -> list[Union[EventPropertyFilter, PersonPropertyFilter, SessionPropertyFilter, CohortPropertyFilter]]:
        """Rewritten session filters are dropped here because
        `first_pageview_filter_exprs` carries them instead.
        """
        rewritten = {id(p) for p in self.rewritten_first_pageview_filters}
        return [p for p in (getattr(self.query, "properties", None) or []) if id(p) not in rewritten]

    @cached_property
    def property_filters_without_pathname(
        self,
    ) -> list[Union[EventPropertyFilter, PersonPropertyFilter, SessionPropertyFilter, CohortPropertyFilter]]:
        return [p for p in self.query.properties if p.key != "$pathname"]

    @cached_property
    def first_pageview_filter_exprs(self) -> list[ast.Expr]:
        """Events-side predicates replacing the rewritten session filters.

        Every events scan that turns user filters into a WHERE clause must
        include these alongside `effective_query_properties`, or that scan
        silently ignores the drill-down filter the rest of the scene is applying
        and its tile disagrees with the row the user clicked.
        """
        return [
            first_pageview_session_filter_expr(
                p,
                team=self.team,
                inside_periods=self._periods_expression(),
                event_where=self.event_type_expr,
                session_id_present=self.events_session_id_present,
                outer_session_id=ast.Field(chain=["events", "$session_id"]),
                modifiers=self.modifiers,
                timings=self.timings,
            )
            for p in self.rewritten_first_pageview_filters
        ]

    def all_properties(self) -> ast.Expr:
        return property_to_expr(
            [*self.effective_query_properties, *self.first_pageview_filter_exprs, *self._test_account_filters],
            team=self.team,
        )

    def session_properties(self) -> ast.Expr:
        properties = [
            p for p in self.effective_query_properties + self._test_account_filters if get_property_type(p) == "session"
        ]
        return property_to_expr(properties, team=self.team, scope="event")

    @cached_property
    def _conversion_goal_action(self) -> Optional[Action]:
        goal = getattr(self.query, "conversionGoal", None)
        if not isinstance(goal, ActionConversionGoal):
            return None
        try:
            return get_action(action_id=int(goal.actionId), project_id=self.team.project_id)
        except ActionNotFound:
            raise QueryError(f"Conversion goal action with id={goal.actionId} not found in this project.")

    @cached_property
    def conversion_goal_expr(self) -> Optional[ast.Expr]:
        if isinstance(self.query.conversionGoal, ActionConversionGoal):
            assert self._conversion_goal_action is not None
            goal_expr = action_to_expr(self._conversion_goal_action)
        elif isinstance(self.query.conversionGoal, CustomEventConversionGoal):
            goal_expr = ast.CompareOperation(
                left=ast.Field(chain=["events", "event"]),
                op=ast.CompareOperationOp.Eq,
                right=ast.Constant(value=self.query.conversionGoal.customEventName),
            )
        else:
            return None
        if self.query.conversionGoal.properties:
            return ast.And(exprs=[goal_expr, property_to_expr(self.query.conversionGoal.properties, team=self.team)])
        return goal_expr

    @cached_property
    def conversion_count_expr(self) -> Optional[ast.Expr]:
        if self.conversion_goal_expr:
            return ast.Call(name="countIf", args=[self.conversion_goal_expr])
        else:
            return None

    @cached_property
    def conversion_person_id_expr(self) -> Optional[ast.Expr]:
        if self.conversion_goal_expr:
            return ast.Call(
                name="any",
                args=[
                    ast.Call(
                        name="if",
                        args=[
                            self.conversion_goal_expr,
                            ast.Field(chain=["events", "person_id"]),
                            ast.Constant(value=None),
                        ],
                    )
                ],
            )
        else:
            return None

    @cached_property
    def event_type_expr(self) -> ast.Expr:
        exprs: list[ast.Expr] = [
            ast.CompareOperation(
                op=ast.CompareOperationOp.Eq, left=ast.Field(chain=["event"]), right=ast.Constant(value="$pageview")
            ),
            ast.CompareOperation(
                op=ast.CompareOperationOp.Eq, left=ast.Field(chain=["event"]), right=ast.Constant(value="$screen")
            ),
        ]

        if self.conversion_goal_expr:
            exprs.append(self.conversion_goal_expr)

        return ast.Or(exprs=exprs)

    def period_aggregate(
        self,
        function_name: str,
        column_name: str,
        start: ast.Expr,
        end: ast.Expr,
        alias: Optional[str] = None,
        params: Optional[list[ast.Expr]] = None,
    ):
        expr = ast.Call(
            name=function_name + "If",
            params=params,
            args=[
                ast.Field(chain=[column_name]),
                ast.Call(
                    name="and",
                    args=[
                        ast.CompareOperation(
                            op=ast.CompareOperationOp.GtEq,
                            left=ast.Field(chain=["start_timestamp"]),
                            right=start,
                        ),
                        ast.CompareOperation(
                            op=ast.CompareOperationOp.LtEq,
                            left=ast.Field(chain=["start_timestamp"]),
                            right=end,
                        ),
                    ],
                ),
            ],
        )

        if alias is not None:
            return ast.Alias(alias=alias, expr=expr)

        return expr

    def session_where(self, include_previous_period: Optional[bool] = None):
        properties = [
            parse_expr(
                "events.timestamp <= {date_to} AND events.timestamp >= minus({date_from}, toIntervalHour(1))",
                placeholders={
                    "date_from": (
                        self.query_date_range.previous_period_date_from_as_hogql()
                        if include_previous_period
                        else self.query_date_range.date_from_as_hogql()
                    ),
                    "date_to": self.query_date_range.date_to_as_hogql(),
                },
            ),
            *self.property_filters_without_pathname,
            *self._test_account_filters,
        ]
        return property_to_expr(
            properties,
            self.team,
        )

    def session_having(self, include_previous_period: Optional[bool] = None):
        properties: list[Union[ast.Expr, EventPropertyFilter]] = [
            parse_expr(
                "min_timestamp >= {date_from}",
                placeholders={
                    "date_from": (
                        self.query_date_range.previous_period_date_from_as_hogql()
                        if include_previous_period
                        else self.query_date_range.date_from_as_hogql()
                    ),
                },
            )
        ]
        pathname = self.pathname_property_filter
        if pathname:
            properties.append(
                EventPropertyFilter(
                    key="session_initial_pathname",
                    label=pathname.label,
                    operator=pathname.operator,
                    value=pathname.value,
                )
            )
        return property_to_expr(
            properties,
            self.team,
        )

    def sessions_table_properties(self, include_previous_period: Optional[bool] = None):
        properties = [
            parse_expr(
                "sessions.min_timestamp >= {date_from}",
                placeholders={
                    "date_from": (
                        self.query_date_range.previous_period_date_from_as_hogql()
                        if include_previous_period
                        else self.query_date_range.date_from_as_hogql()
                    ),
                },
            )
        ]
        return property_to_expr(
            properties,
            self.team,
        )

    def events_where(self):
        properties = [
            self.events_where_data_range(),
            self.effective_query_properties,
            self.first_pageview_filter_exprs,
            self._test_account_filters,
        ]

        return property_to_expr(
            properties,
            self.team,
        )

    def events_where_data_range(self):
        return property_to_expr(
            [
                parse_expr(
                    "events.timestamp >= {date_from}",
                    placeholders={"date_from": self.query_date_range.date_from_as_hogql()},
                ),
                parse_expr(
                    "events.timestamp <= {date_to}",
                    placeholders={"date_to": self.query_date_range.date_to_as_hogql()},
                ),
            ],
            self.team,
        )

    @cached_property
    def _test_account_filters(self):
        if not self.query.filterTestAccounts:
            return []
        if isinstance(self.team.test_account_filters, list) and len(self.team.test_account_filters) > 0:
            return self.team.test_account_filters
        else:
            return []

    @cached_property
    def shape_key(self) -> str:
        return compute_shape_key(self.query, self.team.timezone, self._test_account_filters)

    def _runner_event_properties(self) -> dict[str, Any]:
        return {"shape_key": self.shape_key, "warming_arm": warming_arm(self.team.pk)}

    def _record_runner_read(self) -> None:
        try:
            if (
                is_background_warming_request()
                or get_query_tag_value("feature") == Feature.DIGEST
                or get_query_tag_value("kind") == "temporal"
                or not get_instance_setting("WEB_ANALYTICS_SHAPE_READ_HISTORY_ENABLED")
            ):
                return
            record_shape_read(team_id=self.team.pk, shape_key=self.shape_key, at=datetime.now(UTC))
        except Exception:
            logger.exception("web_analytics_shape_read_record_failed", team_id=self.team.pk)

    @cached_property
    def _reads_only_posthog_tables(self) -> bool:
        # The full HogQL database loads every warehouse table, view and join, which costs seconds on
        # teams with many warehouse sources.
        if getattr(self.query, "includeRevenue", False):
            return False
        goal = getattr(self.query, "conversionGoal", None)
        filters = [
            *(getattr(self.query, "properties", None) or []),
            *self._test_account_filters,
            *((goal.properties or []) if goal is not None else []),
        ]
        if self._conversion_goal_action is not None:
            for step in self._conversion_goal_action.steps:
                filters.extend(step.properties or [])
        if any(get_property_type(prop) not in _POSTHOG_TABLE_PROPERTY_TYPES for prop in filters):
            return False
        # A saved expression can add a custom field to sessions, and only the full database loads it.
        session_fields = self._posthog_tables_database.get_table("sessions").fields
        if any(
            get_property_type(prop) == "session" and get_property_key(prop) not in session_fields for prop in filters
        ):
            return False
        # The built-in-only database carries no per-user access control.
        return not team_has_property_access_rules(team_id=self.team.pk)

    @cached_property
    def _posthog_tables_database(self) -> Database:
        with self.timings.measure("build_posthog_tables_database"):
            return Database.create_for_posthog_tables(self.team, modifiers=self.modifiers, timings=self.timings)

    def _hogql_context_kwargs(self) -> dict[str, HogQLContext]:
        """`execute_hogql_query` kwargs that reuse one built-in-only database when the query allows it.
        Empty otherwise, so the executor builds the full database as before."""
        if not self._reads_only_posthog_tables:
            return {}
        return {
            "context": HogQLContext(
                team_id=self.team.pk,
                user=self.user,
                database=self._posthog_tables_database,
                bypass_warehouse_access_control=self.bypass_warehouse_access_control,
            )
        }

    def _refresh_frequency(self):
        date_to = self.query_date_range.date_to()
        date_from = self.query_date_range.date_from()
        interval = self.query_date_range.interval_name

        delta_days: Optional[int] = None
        if date_from and date_to:
            delta = date_to - date_from
            delta_days = ceil(delta.total_seconds() / timedelta(days=1).total_seconds())

        refresh_frequency = BASE_MINIMUM_INSIGHT_REFRESH_INTERVAL
        if interval == "hour" or (delta_days is not None and delta_days <= 7):
            # The interval is shorter for short-term insights
            refresh_frequency = REDUCED_MINIMUM_INSIGHT_REFRESH_INTERVAL

        return refresh_frequency

    def _apply_path_cleaning(self, path_expr: ast.Expr) -> ast.Expr:
        if not self.query.doPathCleaning:
            return path_expr

        return apply_path_cleaning(path_expr, self.team)

    def _get_traffic_type_expr(
        self, user_agent_expr: ast.Expr | None = None, ip_expr: ast.Expr | None = None
    ) -> ast.Expr:
        return get_traffic_type_expr(
            user_agent_expr or ast.Field(chain=["events", "properties", "$raw_user_agent"]),
            ip_expr or ast.Field(chain=["events", "properties", "$ip"]),
            modifiers=self.modifiers,
        )

    def _get_traffic_category_expr(
        self, user_agent_expr: ast.Expr | None = None, ip_expr: ast.Expr | None = None
    ) -> ast.Expr:
        return get_traffic_category_expr(
            user_agent_expr or ast.Field(chain=["events", "properties", "$raw_user_agent"]),
            ip_expr or ast.Field(chain=["events", "properties", "$ip"]),
            modifiers=self.modifiers,
        )

    def get_cache_key_variant(self) -> str:
        # Precompute enrollment is part of the key so flipping the rollout flag
        # invalidates cached results: with default-on reads, disabling the flag
        # (the kill switch) must not keep serving cached precompute-produced
        # responses until they stale out.
        precompute = is_precompute_enabled_for_team(self.team)
        # The volume-floor verdict is part of the key too: a team crossing below
        # the floor switches to the live path, so a precompute-produced response
        # under the old key must not keep serving until it stales out. Only read
        # the floor when precompute is on — otherwise it can't change the result.
        above_floor = precompute and is_team_above_volume_floor(self.team.pk)
        variant = f"_{self.team.path_cleaning_filters}_pc{int(precompute)}_vf{int(above_floor)}"
        # A rewritten filter selects a different population for the same query, so
        # rewritten and entry-attributed runs must not share cache entries.
        if self.rewritten_first_pageview_filters:
            variant = f"{variant}_fpfilters"
        return variant

    @cached_property
    def events_session_property(self):
        # we should delete this once SessionsV2JoinMode is always uuid, eventually we will always use $session_id_uuid
        if self.query.modifiers and self.query.modifiers.sessionsV2JoinMode == "uuid":
            return parse_expr("events.$session_id_uuid")
        else:
            return parse_expr("events.$session_id")

    @cached_property
    def events_session_id_present(self) -> ast.Expr:
        """True when the event carries a usable session id.

        Uses the nullable-UUID materialized column in both join modes: a missing
        `$session_id` materializes as an empty string (not NULL) and a malformed
        one isn't a UUID — both become NULL here and are excluded, which is
        exactly what the join path does implicitly (their NULL session start
        fails the period HAVING). The no-join query shapes need the explicit
        guard to match.
        """
        return parse_expr("events.$session_id_uuid IS NOT NULL")


def map_columns(results, mapper: dict[int, typing.Callable]):
    return [[mapper[i](data, row) if i in mapper else data for i, data in enumerate(row)] for row in results]
