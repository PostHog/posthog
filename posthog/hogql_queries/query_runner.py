import hashlib
import inspect
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Iterable, Sequence
from contextlib import ExitStack, suppress
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cache, cached_property, wraps
from time import perf_counter
from types import UnionType
from typing import (
    Any,
    ClassVar,
    Generic,
    Literal,
    NamedTuple,
    Optional,
    Protocol,
    TypeAliasType,
    TypeGuard,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
)

from django.db import OperationalError

import orjson
import structlog
import posthoganalytics
from prometheus_client import Counter, Histogram
from pydantic import BaseModel, ConfigDict
from rest_framework.exceptions import (
    NotFound as DRFNotFound,
    ValidationError as DRFValidationError,
)

from posthog.schema import (
    AccountActivityMatrixQuery,
    AccountsQuery,
    AccountsTableQuery,
    ActorsPropertyTaxonomyQuery,
    ActorsQuery,
    BookActivityFirstsQuery,
    BookActivityMatrixQuery,
    BookActivityPeopleQuery,
    BreakdownType,
    CachedLifecycleQueryResponse,
    CachedStickinessQueryResponse,
    CachedTrendsQueryResponse,
    CacheMissResponse,
    CalendarHeatmapQuery,
    ChartDisplayType,
    DashboardAutoRefreshInterval,
    DashboardFilter,
    DateRange,
    EndpointsUsageOverviewQuery,
    EndpointsUsageTableQuery,
    EndpointsUsageTrendsQuery,
    EventsQuery,
    EventTaxonomyQuery,
    ExperimentExposureQuery,
    FilterLogicalOperator,
    FunnelsActorsQuery,
    FunnelsQuery,
    GenericCachedQueryResponse,
    GroupsQuery,
    HogQLQuery,
    HogQLQueryModifiers,
    HogQLVariable,
    InboxUsageQuery,
    InsightActorsQuery,
    InsightActorsQueryOptions,
    LifecycleQuery,
    LifecycleQueryResponse,
    MarketingAnalyticsAggregatedQuery,
    MarketingAnalyticsRecommendationsQuery,
    MarketingAnalyticsSearchQuery,
    MarketingAnalyticsTableQuery,
    MCPDashboardQuery,
    MCPHarnessBreakdownQuery,
    MCPMissingCapabilitiesQuery,
    MCPModelBreakdownQuery,
    MCPProtocolVersionBreakdownQuery,
    MCPToolCallBreakdownQuery,
    MCPToolCallsAndErrorsQuery,
    MCPToolCategoriesQuery,
    MCPToolCategoryCountsQuery,
    MCPToolCategoryMapQuery,
    MCPToolDailyStatsQuery,
    MCPToolDescriptionsQuery,
    MCPToolFailureOccurrencesQuery,
    MCPToolFailuresQuery,
    MCPToolNeighborsQuery,
    MCPToolQualityDailyStatsQuery,
    MCPToolQualityRowsQuery,
    MCPToolSampleIntentsQuery,
    MCPToolStatsQuery,
    MCPToolTopUsersQuery,
    MetricsQuery,
    NodeKind,
    PathsQuery,
    PathsV2Query,
    PropertyGroupFilter,
    PropertyGroupFilterValue,
    QueryStatus,
    QueryStatusResponse,
    QueryTiming,
    RetentionQuery,
    SamplingRate,
    SessionAttributionExplorerQuery,
    SessionBatchEventsQuery,
    SessionQuery,
    SessionsQuery,
    SessionsTimelineQuery,
    StickinessQuery,
    StickinessQueryResponse,
    SuggestedQuestionsQuery,
    TeamTaxonomyQuery,
    TraceQuery,
    TracesQuery,
    TrendsQuery,
    TrendsQueryResponse,
    UsageMetricsQuery,
    VectorSearchQuery,
    WebAgentAnalyticsQuery,
    WebGoalsQuery,
    WebNotableChangesQuery,
    WebOverviewQuery,
    WebStatsTableQuery,
    WebVitalsQuery,
)

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import (
    NO_PRODUCT_ACCESS_LABEL_VALUE,
    PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX,
    PRODUCT_RESOURCE_TABLES,
    SHARED_LINK_QUERY_STATUS_LABEL_PREFIX,
    SYSTEM_TABLE_READ_PREFIX,
    Database,
    access_controlled_posthog_tables,
    all_system_table_reads,
    current_credential_denied_scopes,
    denied_read_scopes,
    denied_table_name,
    read_posthog_table_scopes,
    readable_product_resources,
    record_read_scopes,
)
from posthog.hogql.database.request_scope import building_alone
from posthog.hogql.errors import TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_user
from posthog.hogql.printer import prepare_and_print_ast, to_printed_hogql
from posthog.hogql.query import create_default_modifiers_for_team
from posthog.hogql.query_stats import (
    QueryStats,
    get_active as get_active_query_stats,
    query_stats_scope,
)
from posthog.hogql.timings import HogQLTimings
from posthog.hogql.warehouse_warnings import accumulator_scope

from posthog import settings
from posthog.api_queries_budget import (
    API_QUERIES_BUDGET_ERRORS_COUNTER,
    BudgetSpec,
    budget_enabled,
    budget_spec_for,
    claim_limited_event,
    refill_and_read,
    seconds_until_positive,
)
from posthog.caching.utils import (
    WARMING_TRIGGER_PREFIX,
    ThresholdMode,
    cache_target_age,
    is_stale,
    last_refresh_from_cached_result,
)
from posthog.clickhouse.client.connection import ClickHouseUser, Workload
from posthog.clickhouse.client.execute_async import QueryNotFoundError, enqueue_process_query_task, get_query_status
from posthog.clickhouse.client.limit import (
    QueryLane,
    QueueWait,
    app_org_concurrency_slot,
    get_api_team_rate_limiter,
    get_app_dashboard_queries_rate_limiter,
    get_app_telemetry_queries_rate_limiter,
    get_materialized_endpoints_rate_limiter,
)
from posthog.clickhouse.query_tagging import (
    AccessMethod,
    add_fallback_query_tags,
    get_query_tag_value,
    get_query_tags,
    is_api_key_access_method,
    is_known_product_tag,
    tag_queries,
)
from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.errors import QueryErrorCategory, classify_query_error, clickhouse_error_type
from posthog.event_usage import AnalyticsProps, EventSource, groups, report_team_action, report_user_or_team_action
from posthog.exceptions import APIQueriesBudgetExceeded, QueryRanConcurrently
from posthog.exceptions_capture import capture_exception
from posthog.git import get_git_commit_short
from posthog.hogql_queries.access_controlled_resources import (
    legacy_result_read_scopes,
    queried_access_controlled_resources,
)
from posthog.hogql_queries.dashboard_v2_batch_scope import DASHBOARD_V2_BATCH_ONLY_KINDS, in_dashboard_v2_batch
from posthog.hogql_queries.phase_times import compute_phase_times
from posthog.hogql_queries.query_failure_handling import (
    budget_for_limit_context,
    build_failure_exception,
    captured_elsewhere,
    classify_failure,
    rebuild_shared_failure,
    shareable_failure,
)
from posthog.hogql_queries.query_metadata import extract_query_metadata
from posthog.hogql_queries.utils.breakdowns import has_multi_breakdown, has_single_breakdown
from posthog.hogql_queries.utils.entities import every_warehouse_series_reads_flag_calls, has_data_warehouse_node
from posthog.hogql_queries.utils.event_usage import (
    PROPERTY_USAGE_TRACKING_FLAG,
    log_event_usage_from_query_metadata,
    resolve_usage_source,
)
from posthog.hogql_queries.utils.properties import has_any_property_filters
from posthog.hogql_queries.utils.result_series import get_response_action_names
from posthog.hogql_queries.validation.validation import (
    QueryValidationContext,
    QueryValidationRule,
    run_validation_rules,
)
from posthog.hogql_queries.warehouse_suggestion_notes import serve_warehouse_suggestions
from posthog.models import Team, User
from posthog.models.event.new_events_schema import (
    events_route_cache_modifiers,
    events_route_scope,
    strip_events_route_modifiers,
    use_new_events_schema,
    with_pinned_events_route,
)
from posthog.models.instance_setting import get_instance_setting
from posthog.models.team import WeekStartDay
from posthog.models.team.event_retention import events_retention_months_for_team
from posthog.models.team.team_event_volume import events_last_year_for
from posthog.query_cache import QueryCache, count_query_cache_hit, retention_ttl
from posthog.query_cache.failures import (
    BUDGET_EXTENDED,
    QUERY_FAILURE_CACHE_COUNTER,
    Budget,
    QueryFailureCache,
    QueryFailureRecord,
    WarmingQueryFailureCache,
)
from posthog.query_cache.single_flight import (
    QUERY_SINGLE_FLIGHT_COUNTER,
    QUERY_SINGLE_FLIGHT_FLAG,
    FlightOutcome,
    FlightWait,
    QuerySingleFlight,
    query_single_flight_skipped,
)
from posthog.query_scan.flag import QueryScanFlag, QueryScanMode, get_query_scan_flag
from posthog.query_scan.serve import hydrate_response_scan
from posthog.query_scan.trigger import (
    SkipReason as QueryScanSkipReason,
    is_analyzable_principal,
    maybe_trigger_query_scan,
)
from posthog.schema_helpers import strip_null_defaults, to_dict
from posthog.scopes.catalog import API_SCOPE_OBJECTS, APIScopeObject
from posthog.shared_link_user import SharedLinkUser
from posthog.slo.context import JsonValue, SloSpec, slo_operation, tag_current_slo
from posthog.slo.types import SloArea, SloOperation, SloOutcome
from posthog.synthetic_user import SyntheticUser
from posthog.utils import generate_cache_key, get_from_dict_or_attr, to_json

from products.access_control.backend.facade.property_access import sort_restricted_properties
from products.access_control.backend.facade.user_access_control import (
    WAREHOUSE_ACCESS_SCOPES,
    UserAccessControl,
    UserAccessControlError,
    default_access_level,
)
from products.web_analytics.backend.hogql_queries.first_pageview_flag import resolve_first_pageview_filters_modifier

logger = structlog.get_logger(__name__)
# Named so posthog/settings/logs.py can opt it into INFO: the posthoganalytics SDK clamps the
# "posthog" logger tree to WARNING, which would drop the budget line under __name__.
budget_logger = structlog.get_logger("posthog.api_queries_budget")

QUERY_EXECUTION_TOTAL = Counter(
    "posthog_query_execution_total",
    "Query executions by category",
    labelnames=["query_type", "category", "error_type", "contains_user_hogql"],
)

QUERY_EXECUTION_DURATION = Histogram(
    "posthog_query_execution_duration_seconds",
    "Query execution duration in seconds",
    labelnames=["query_type"],
    buckets=[0.05, 0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 7.5, 10.0, 15.0, 20.0, 30.0, 60.0, 120.0],
)

SURVEY_QUERY_EXECUTION_TOTAL = Counter(
    "posthog_survey_query_execution_total",
    "Query executions by category",
    labelnames=["query_type", "query_name", "category", "error_type"],
)

SURVEY_QUERY_EXECUTION_DURATION = Histogram(
    "posthog_survey_query_execution_duration_seconds",
    "Query execution duration in seconds",
    labelnames=["query_type", "query_name"],
    buckets=[0.05, 0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 7.5, 10.0, 15.0, 20.0, 30.0, 60.0, 120.0],
)

API_QUERIES_BUDGET_ENFORCEMENT_FLAG = "api-queries-budget-enforcement"

API_QUERIES_BUDGET_LIMITED_COUNTER = Counter(
    "posthog_api_queries_budget_limited_total",
    "Query executions for teams whose hourly api queries read budget is exhausted.",
    labelnames=["outcome"],  # observed | enforced
)

API_QUERIES_BUDGET_BALANCE_HISTOGRAM = Histogram(
    "posthog_api_queries_budget_balance_bytes",
    "Balance of the team's hourly api queries read budget at each admission check. Negative is debt.",
    buckets=[-1e11, -1e10, -1e9, -1e8, 0, 1e8, 1e9, 1e10, 1e11, 1e12],
)


def _contains_user_hogql_label() -> str:
    # Read the tag set by `tag_contains_user_hogql()` at HogQL parse sites; lets
    # observability split user-HogQL failures from query-builder failures on the
    # same metric. The tag is the canonical source — see `posthog.clickhouse.query_tagging`.
    return "true" if get_query_tag_value("contains_user_hogql") else "false"


EXTENDED_CACHE_AGE = timedelta(days=1)
CACHE_ENTRY_FRESHNESS_KEY = "_freshness"
# Resources gating the `posthog.*` tables and the `system.*` tables a cached result read. Stored beside the result,
# never in its key. Versioned: an entry under the old `_read_scopes` key recorded no system reads, so it is judged
# from its query like one that recorded nothing.
CACHE_ENTRY_READ_SCOPES_KEY = "_read_scopes_v2"
# The pre-system-read key. Its product scopes still bind an entry stored under it.
LEGACY_CACHE_ENTRY_READ_SCOPES_KEY = "_read_scopes"
CACHE_ENTRY_COMPUTED_RUN_KEY = "_computed_run"

FOLLOWER_RAN_ALONE_ACTIONS: dict[FlightOutcome, str] = {
    "unavailable": "follower_ran_alone",
    "timeout": "follower_ran_alone_after_timeout",
}

QUERY_HASH_VERSION = 1


@frozen
class QueryIdentity:
    """The two halves of the cache payload, hashed apart: the question a run answered and how it
    answered it. The cache key is unchanged; these only ride on the analytics event."""

    query_hash: str
    runtime_hash: str


@frozen
class CacheKeyIgnoredField:
    name: str
    when_value_in: tuple[object, ...] | None = None

    def strip(self, query: dict[str, Any]) -> None:
        if self.name not in query:
            return
        if self.when_value_in is None or query[self.name] in self.when_value_in:
            del query[self.name]


@frozen
class RunPhase:
    """Where a run is, for the failure event a raise sends: the phase the raise lands in, the
    ClickHouse totals recorded so far, and the calculation time once there is one."""

    name: Literal["prepare", "flight_wait", "rate_limiters", "calculate", "finish"]
    stats: Optional[QueryStats] = None
    query_duration_ms: Optional[float] = None


class ExecutionMode(StrEnum):
    CALCULATE_BLOCKING_ALWAYS = "force_blocking"
    """Always recalculate."""
    CALCULATE_ASYNC_ALWAYS = "force_async"
    """Always kick off async calculation."""
    RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE = "blocking"
    """Use cache, unless the results are missing or stale."""
    RECENT_CACHE_CALCULATE_ASYNC_IF_STALE = "async"
    """Use cache, kick off async calculation when results are missing or stale."""
    RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS = "async_except_on_cache_miss"
    """Use cache, kick off async calculation when results are stale, but block on cache miss."""
    EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE = "lazy_async"
    """Use cache for longer, kick off async calculation when results are missing or stale."""
    CACHE_ONLY_NEVER_CALCULATE = "force_cache"
    """Do not initiate calculation."""


@frozen
class QueryRun:
    """One call of `run`: the identity and ids every event about the run carries, and the caller
    state the reporting helpers share. Built once, so the events for a run cannot disagree."""

    cache_key: str
    query_identity: QueryIdentity
    # The query as the runner received it, serialized as the cache key serializes it (defaults
    # and None dropped, tags removed), so the events can be queried by what was asked.
    query: dict[str, Any]
    query_id: Optional[str]
    execution_mode: ExecutionMode
    query_type: str
    insight_id: Optional[int]
    dashboard_id: Optional[int]
    trigger: Optional[str]
    user: Optional[User]
    start_time: float
    analytics_props: Optional[AnalyticsProps]

    def elapsed_ms(self) -> float:
        return round((perf_counter() - self.start_time) * 1000, 2)

    @property
    def is_warming(self) -> bool:
        return self.trigger is not None and self.trigger.startswith(WARMING_TRIGGER_PREFIX)

    def event_properties(self, modifiers: HogQLQueryModifiers) -> dict[str, Any]:
        return {
            "query_hash": self.query_identity.query_hash,
            "runtime_hash": self.query_identity.runtime_hash,
            "hash_version": QUERY_HASH_VERSION,
            "query_id": self.query_id,
            "commit": get_git_commit_short(),
            "insight_id": self.insight_id,
            "dashboard_id": self.dashboard_id,
            "execution_mode": self.execution_mode.value,
            "query_type": self.query_type,
            "cache_key": self.cache_key,
            "request_trigger": self.trigger,
            "query": self.query,
            # The modifiers in effect for the run, set keys only, the same dict the ClickHouse log
            # comment carries. Passed in rather than stored, because the fresh path adds the user's
            # modifiers after the cache key, and the event has to say what the run actually used.
            "modifiers": {k: v for k, v in modifiers.model_dump(mode="json").items() if v is not None},
        }


BLOCKING_EXECUTION_MODES: set[ExecutionMode] = {
    ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
    ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
    ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS,
}

_REFRESH_TO_EXECUTION_MODE: dict[str | bool, ExecutionMode] = {  # ty: ignore[invalid-assignment]
    **ExecutionMode._value2member_map_,  # type: ignore
    True: ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
}

UNKNOWN_QUERY_METRIC_LABEL = "unknown"
SURVEYS_PRODUCT_KEY = "surveys"

# Matches WebAnalyticsFilterPreset.short_id's max_length. The value is client-supplied,
# so it is truncated rather than trusted before it reaches the query log.
PRESET_ID_MAX_LENGTH = 12


def get_survey_query_metric_labels(query: Any) -> dict[str, str] | None:
    tags = getattr(query, "tags", None)
    if getattr(tags, "productKey", None) != SURVEYS_PRODUCT_KEY:
        return None

    return {
        "query_type": getattr(query, "kind", "Other"),
        "query_name": getattr(tags, "name", None) or UNKNOWN_QUERY_METRIC_LABEL,
    }


def _annotation_mentions_base_model(annotation: Any) -> bool:
    if annotation is None:
        return False
    if isinstance(annotation, type):
        return issubclass(annotation, BaseModel)
    return any(_annotation_mentions_base_model(arg) for arg in get_args(annotation))


@cache
def response_results_contain_models(response_class: type[BaseModel]) -> bool:
    """Whether the class's `results` annotation can hold pydantic models (e.g. list[RetentionResult]).

    Responses are only ever built by validating plain data (a cached JSON blob, or the dict a fresh
    calculation was dumped to), so model instances can appear in `results` exactly where the
    annotation declares a model type — `Any`/`dict[str, Any]` positions stay plain data.
    """
    field = response_class.model_fields.get("results")
    if field is None:
        return False
    return _annotation_mentions_base_model(field.annotation)


def execution_mode_from_refresh(refresh_requested: bool | str | None) -> ExecutionMode:
    if refresh_requested:
        if execution_mode := _REFRESH_TO_EXECUTION_MODE.get(refresh_requested):
            return execution_mode
    return ExecutionMode.CACHE_ONLY_NEVER_CALCULATE


# Staleness threshold for `?refresh=force_blocking` on shared insights: the request runs as
# blocking-if-stale with this cache age, so the cached result's own `last_refresh` is the
# throttle clock. Sourced from the same generated schema as the frontend's auto-refresh
# interval so the two cannot drift. Best-effort throttle, not a hard rate limit.
SHARED_FORCE_BLOCKING_STALENESS_WINDOW = timedelta(seconds=DashboardAutoRefreshInterval().root)


_SHARED_MODE_WHITELIST = {
    ExecutionMode.CACHE_ONLY_NEVER_CALCULATE: ExecutionMode.EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE,
    ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE: ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE,
    # Used by the shared-notebook inline query payload builder. Without this entry the
    # request silently falls through to EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE, which causes
    # the frontend to incorrectly render a "unsupported node" placeholder until the async calc finishes and a later reload picks up the warm cache.
    ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE: ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
}


def _classify_error_for_slo(exc: Exception) -> tuple[QueryErrorCategory, SloOutcome]:
    """Classify a query exception for SLO emission.

    Returns the QueryErrorCategory plus the SloOutcome that should be reported:

    - USER_ERROR / RATE_LIMITED / CANCELLED → SUCCESS. They reflect user input,
      abuse, or normal interaction (cancel-on-navigate-away), not platform
      reliability. The completed event still fires with the error_category tag
      so dashboards can slice by it.
    - QUERY_PERFORMANCE_ERROR and unclassified exceptions → FAILURE. Timeouts
      and OOM dominate that category at scale; the user-input limits inside it
      (EstimatedQueryExecutionTimeTooLong, QuerySizeExceeded) are a minority
      worth living with for now.

    UserAccessControlError, DRF ValidationError and DRF NotFound are folded into
    USER_ERROR locally since classify_query_error doesn't recognise them, but a
    403, a 400 or a 404 is the user's input, not a service failure. A
    ValidationError with an explicit cause is a technical error a runner
    converted for display (e.g. the experiments error handler wrapping a
    ClickHouse OOM) — classify the original so real platform failures keep
    failing the SLO.
    """
    if isinstance(exc, DRFValidationError):
        if isinstance(exc.__cause__, Exception):
            return _classify_error_for_slo(exc.__cause__)
        return QueryErrorCategory.USER_ERROR, SloOutcome.SUCCESS
    if isinstance(exc, UserAccessControlError | DRFNotFound):
        return QueryErrorCategory.USER_ERROR, SloOutcome.SUCCESS
    if isinstance(exc, APIQueriesBudgetExceeded):
        # A team over its budget is refused on purpose, not a platform failure.
        return QueryErrorCategory.RATE_LIMITED, SloOutcome.SUCCESS
    category = classify_query_error(exc)
    if category in (QueryErrorCategory.USER_ERROR, QueryErrorCategory.RATE_LIMITED, QueryErrorCategory.CANCELLED):
        return category, SloOutcome.SUCCESS
    return category, SloOutcome.FAILURE


class SharedExecutionSettings(NamedTuple):
    """Execution mode plus the staleness override that makes it a throttle.

    `cache_age_seconds` is not optional garnish: dropping it when threading the mode into
    `calculate_for_query_based_insight`/`process_query_dict` silently disables the shared
    force-refresh throttle. Named so call sites that discard it have to do so visibly.
    """

    execution_mode: ExecutionMode
    cache_age_seconds: int | None


def shared_insights_execution_mode(execution_mode: ExecutionMode) -> SharedExecutionSettings:
    """Map a requested execution mode to the one allowed on shared/embedded resources.

    Returns the mode plus an optional `cache_age_seconds` override for the query runner.
    force_blocking runs as blocking-if-stale with `SHARED_FORCE_BLOCKING_STALENESS_WINDOW` as the
    staleness threshold: a cached result younger than the window is served as-is, anything
    older (or missing) recomputes synchronously — throttling forced recomputes without a
    separate clock.
    """
    if execution_mode == ExecutionMode.CALCULATE_BLOCKING_ALWAYS:
        return SharedExecutionSettings(
            ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
            int(SHARED_FORCE_BLOCKING_STALENESS_WINDOW.total_seconds()),
        )
    return SharedExecutionSettings(
        _SHARED_MODE_WHITELIST.get(execution_mode, ExecutionMode.EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE), None
    )


def _organization_plan(team: Team) -> str:
    if team.organization.has_active_subscription is None:
        return "unknown"
    return "paid" if team.organization.has_active_subscription else "free"


def _api_queries_budget_enforcement_enabled(team: Team) -> bool:
    org_id = str(team.organization_id)
    try:
        return bool(
            posthoganalytics.feature_enabled(
                API_QUERIES_BUDGET_ENFORCEMENT_FLAG,
                org_id,
                groups={"organization": org_id},
                person_properties={"organization_plan": _organization_plan(team)},
                group_properties={"organization": {"id": org_id}},
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )
    except Exception:
        return False


def _budget_event_product(query: object | None = None) -> str | None:
    """Resolve product fallbacks before execution without changing the live query tags."""
    tags = get_query_tags().model_copy(deep=True)
    if query is not None:
        tags.query = query
    add_fallback_query_tags(tags)
    return str(tags.product) if tags.product else None


def api_queries_budget_enforcement_enabled(team: Team) -> bool:
    """Whether the read-byte budget rejects API requests for this team.

    Kept separate from the query runner so other ClickHouse API proxies use the
    same staged rollout without depending on its private helper.
    """
    return _api_queries_budget_enforcement_enabled(team)


@frozen
class BudgetStatus:
    remaining_bytes: float
    spec: BudgetSpec
    retry_after_seconds: int


def get_api_queries_budget_status(team: Team) -> Optional[BudgetStatus]:
    if not budget_enabled():
        return None
    try:
        spec = budget_spec_for(team.organization, events_last_year_for(team.pk))
        remaining = refill_and_read(str(team.pk), spec)
        if remaining is None:
            return None
        return BudgetStatus(
            remaining_bytes=remaining, spec=spec, retry_after_seconds=seconds_until_positive(remaining, spec)
        )
    except Exception as e:
        API_QUERIES_BUDGET_ERRORS_COUNTER.labels(op="check").inc()
        capture_exception(e)
        return None


def enforce_api_queries_budget(team: Team, query: object | None = None) -> None:
    """Hourly read budget for api key queries. Observe-only until the org is flagged in;
    then an exhausted budget is a 429. The query that crosses the line still runs in full,
    since the budget is debited after the query and the next request is the one refused."""
    status = get_api_queries_budget_status(team)
    if status is None:
        return
    API_QUERIES_BUDGET_BALANCE_HISTOGRAM.observe(status.remaining_bytes)
    if status.remaining_bytes > 0:
        return
    enforced = _api_queries_budget_enforcement_enabled(team)
    outcome = "enforced" if enforced else "observed"
    API_QUERIES_BUDGET_LIMITED_COUNTER.labels(outcome=outcome).inc()
    budget_logger.info(
        "api_queries_budget_limited",
        organization_id=str(team.organization_id),
        team_id=team.pk,
        remaining_bytes=status.remaining_bytes,
        bytes_per_hour=status.spec.bytes_per_hour,
        retry_after_seconds=status.retry_after_seconds,
        outcome=outcome,
    )
    if claim_limited_event(str(team.pk)):
        try:
            access_method = get_query_tag_value("access_method")
            product = _budget_event_product(query)
            report_team_action(
                team,
                "api queries budget limited",
                {
                    "outcome": outcome,
                    "team_id": team.pk,
                    "organization_plan": _organization_plan(team),
                    "bytes_per_hour": status.spec.bytes_per_hour,
                    "remaining_bytes": status.remaining_bytes,
                    "retry_after_seconds": status.retry_after_seconds,
                    "access_method": str(access_method) if access_method else None,
                    "product": product,
                },
            )
        except Exception as e:
            API_QUERIES_BUDGET_ERRORS_COUNTER.labels(op="limited_event").inc()
            capture_exception(e)
    if outcome == "enforced":
        raise APIQueriesBudgetExceeded(wait=status.retry_after_seconds)


RunnableQueryNode = Union[
    InboxUsageQuery,
    TrendsQuery,
    FunnelsQuery,
    RetentionQuery,
    PathsQuery,
    PathsV2Query,
    StickinessQuery,
    LifecycleQuery,
    ActorsQuery,
    EventsQuery,
    SessionBatchEventsQuery,
    SessionQuery,
    HogQLQuery,
    InsightActorsQuery,
    FunnelsActorsQuery,
    InsightActorsQueryOptions,
    SessionsTimelineQuery,
    WebOverviewQuery,
    WebStatsTableQuery,
    WebGoalsQuery,
    WebNotableChangesQuery,
    SessionAttributionExplorerQuery,
    MarketingAnalyticsTableQuery,
    MarketingAnalyticsRecommendationsQuery,
    MarketingAnalyticsSearchQuery,
    MarketingAnalyticsAggregatedQuery,
    ActorsPropertyTaxonomyQuery,
    UsageMetricsQuery,
    AccountsQuery,
    AccountsTableQuery,
    AccountActivityMatrixQuery,
    BookActivityMatrixQuery,
    BookActivityPeopleQuery,
    BookActivityFirstsQuery,
    EndpointsUsageOverviewQuery,
    EndpointsUsageTableQuery,
    EndpointsUsageTrendsQuery,
    MetricsQuery,
    MCPDashboardQuery,
    MCPHarnessBreakdownQuery,
    MCPModelBreakdownQuery,
    MCPProtocolVersionBreakdownQuery,
    MCPToolCallBreakdownQuery,
    MCPToolCallsAndErrorsQuery,
    MCPToolTopUsersQuery,
    MCPToolFailuresQuery,
    MCPToolFailureOccurrencesQuery,
    MCPToolStatsQuery,
    MCPToolDailyStatsQuery,
    MCPToolQualityRowsQuery,
    MCPToolQualityDailyStatsQuery,
    MCPToolCategoryCountsQuery,
    MCPToolCategoriesQuery,
    MCPToolCategoryMapQuery,
    MCPToolDescriptionsQuery,
    MCPToolSampleIntentsQuery,
    MCPToolNeighborsQuery,
    MCPMissingCapabilitiesQuery,
]


def get_query_runner(
    query: dict[str, Any] | RunnableQueryNode | BaseModel,
    team: Team,
    timings: Optional[HogQLTimings] = None,
    limit_context: Optional[LimitContext] = None,
    modifiers: Optional[HogQLQueryModifiers] = None,
    user: Optional[User] = None,
) -> "QueryRunner":
    try:
        kind = get_from_dict_or_attr(query, "kind")
    except AttributeError:
        raise ValueError(f"Can't get a runner for an unknown query type: {query}")

    if kind in ("DataTableNode", "DataVisualizationNode", "BIVisualizationNode", "InsightVizNode"):
        source = get_from_dict_or_attr(query, "source")
        return get_query_runner(
            query=source,
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )

    # Checked here rather than in validate_query_runner_access, which run() skips for share links and userless runs.
    if kind in DASHBOARD_V2_BATCH_ONLY_KINDS and not in_dashboard_v2_batch():
        error = UserAccessControlError("tracing", "viewer")
        if user is not None and not user.is_anonymous:
            posthoganalytics.capture(
                distinct_id=user.distinct_id,
                event="query access control error",
                properties={
                    "query_type": kind,
                    "resource": error.resource,
                    "required_level": error.required_level,
                    "resource_id": error.resource_id,
                },
            )
        raise error

    if kind == "InboxUsageQuery":
        from products.signals.backend.facade.spend import InboxUsageQueryRunner

        return InboxUsageQueryRunner(
            query=query, team=team, timings=timings, limit_context=limit_context, modifiers=modifiers, user=user
        )

    if kind == "TrendsQuery":
        # Check if this should use calendar heatmap runner instead
        query_obj = cast(TrendsQuery | dict[str, Any], query)
        trends_filter = get_from_dict_or_attr(query_obj, "trendsFilter") or {}
        display_type = get_from_dict_or_attr(trends_filter, "display") if trends_filter else None

        if display_type == ChartDisplayType.CALENDAR_HEATMAP:
            query_tags = get_from_dict_or_attr(query_obj, "tags")
            if query_tags and get_from_dict_or_attr(query_tags, "productKey") == "web_analytics":
                from products.web_analytics.backend.hogql_queries.web_trends_lazy_precompute import (
                    is_trends_precompute_enabled_for_team,
                )

                if is_trends_precompute_enabled_for_team(team):
                    from products.web_analytics.backend.hogql_queries.web_calendar_heatmap import (
                        WebCalendarHeatmapTrendsQueryRunner,
                    )

                    return WebCalendarHeatmapTrendsQueryRunner(
                        query=query_obj,
                        team=team,
                        timings=timings,
                        limit_context=limit_context,
                        modifiers=modifiers,
                        user=user,
                    )

            from products.product_analytics.backend.facade.queries import CalendarHeatmapTrendsQueryRunner

            return CalendarHeatmapTrendsQueryRunner(
                query=query_obj,
                team=team,
                timings=timings,
                limit_context=limit_context,
                modifiers=modifiers,
                user=user,
            )

        if display_type == ChartDisplayType.BOX_PLOT:
            from products.product_analytics.backend.facade.queries import BoxPlotTrendsQueryRunner

            return BoxPlotTrendsQueryRunner(
                query=query_obj,
                team=team,
                timings=timings,
                limit_context=limit_context,
                modifiers=modifiers,
                user=user,
            )

        if display_type == ChartDisplayType.SLOPE_GRAPH:
            from products.product_analytics.backend.facade.queries import SlopeGraphTrendsQueryRunner

            return SlopeGraphTrendsQueryRunner(
                query=query_obj,
                team=team,
                timings=timings,
                limit_context=limit_context,
                modifiers=modifiers,
                user=user,
            )

        # Queries originating from the web analytics product take a WA-owned
        # subclass that can serve eligible shapes from precompute buckets and
        # falls back to the standard trends path internally. Tags-only check:
        # all real gating (rollout flag, shape, team enrollment) lives in the
        # runner so dispatch stays free of I/O.
        query_tags = get_from_dict_or_attr(query_obj, "tags")
        if query_tags and get_from_dict_or_attr(query_tags, "productKey") == "web_analytics":
            from products.web_analytics.backend.hogql_queries.web_trends_lazy_precompute import (
                is_trends_precompute_enabled_for_team,
            )

            # Flag-gated at dispatch: with the rollout flag off, WA queries take
            # the vanilla trends path with zero new code in the way. Local flag
            # evaluation only — no network I/O here.
            if is_trends_precompute_enabled_for_team(team):
                from products.web_analytics.backend.hogql_queries.web_trends import WebTrendsQueryRunner

                return WebTrendsQueryRunner(
                    query=query_obj,
                    team=team,
                    timings=timings,
                    limit_context=limit_context,
                    modifiers=modifiers,
                    user=user,
                )

        from products.product_analytics.backend.facade.queries import TrendsQueryRunner

        return TrendsQueryRunner(
            query=query_obj,
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "FunnelsQuery":
        from products.product_analytics.backend.facade.queries import FunnelsQueryRunner

        return FunnelsQueryRunner(
            query=cast(FunnelsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "RetentionQuery":
        from products.product_analytics.backend.facade.queries import RetentionQueryRunner

        return RetentionQueryRunner(
            query=cast(RetentionQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "PathsQuery":
        from products.product_analytics.backend.facade.queries import PathsQueryRunner

        return PathsQueryRunner(
            query=cast(PathsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )

    if kind == "PathsV2Query":
        from products.product_analytics.backend.facade.queries import PathsV2QueryRunner

        return PathsV2QueryRunner(
            query=cast(PathsV2Query | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "CalendarHeatmapQuery":
        from products.product_analytics.backend.facade.queries import CalendarHeatmapQueryRunner

        return CalendarHeatmapQueryRunner(
            query=cast(CalendarHeatmapQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "StickinessQuery":
        from products.product_analytics.backend.facade.queries import StickinessQueryRunner

        return StickinessQueryRunner(
            query=cast(StickinessQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "LifecycleQuery":
        from products.product_analytics.backend.facade.queries import LifecycleQueryRunner

        return LifecycleQueryRunner(
            query=cast(LifecycleQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "EventsQuery":
        from .events_query_runner import EventsQueryRunner

        return EventsQueryRunner(
            query=cast(EventsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "SessionsQuery":
        from .sessions_query_runner import SessionsQueryRunner

        return SessionsQueryRunner(
            query=cast(SessionsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "SessionBatchEventsQuery":
        from .ai.session_batch_events_query_runner import SessionBatchEventsQueryRunner

        return SessionBatchEventsQueryRunner(
            query=cast(SessionBatchEventsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "SessionQuery":
        from .ai.session_query_runner import SessionQueryRunner

        return SessionQueryRunner(
            query=cast(SessionQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "ActorsQuery":
        from .actors_query_runner import ActorsQueryRunner

        return ActorsQueryRunner(
            query=cast(ActorsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )

    if kind == "GroupsQuery":
        from .groups.groups_query_runner import GroupsQueryRunner

        return GroupsQueryRunner(
            query=cast(GroupsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind in (
        "InsightActorsQuery",
        "FunnelsActorsQuery",
        "ExperimentActorsQuery",
        "StickinessActorsQuery",
        "PathsV2ActorsQuery",
    ):
        from .insight_actors_query_runner import InsightActorsQueryRunner

        return InsightActorsQueryRunner(
            query=cast(InsightActorsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "InsightActorsQueryOptions":
        from .insight_actors_query_options_runner import InsightActorsQueryOptionsRunner

        return InsightActorsQueryOptionsRunner(
            query=cast(InsightActorsQueryOptions | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "HogQLQuery":
        from .hogql_query_runner import HogQLQueryRunner

        return HogQLQueryRunner(
            query=cast(HogQLQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "SessionsTimelineQuery":
        from .sessions_timeline_query_runner import SessionsTimelineQueryRunner

        return SessionsTimelineQueryRunner(
            query=cast(SessionsTimelineQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )
    if kind == "WebOverviewQuery":
        from products.web_analytics.backend.hogql_queries.web_overview import WebOverviewQueryRunner

        return WebOverviewQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "WebStatsTableQuery":
        from products.web_analytics.backend.hogql_queries.stats_table import WebStatsTableQueryRunner

        return WebStatsTableQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "WebGoalsQuery":
        from products.web_analytics.backend.hogql_queries.web_goals import WebGoalsQueryRunner

        return WebGoalsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "WebNotableChangesQuery":
        from products.web_analytics.backend.hogql_queries.notable_changes import WebNotableChangesQueryRunner

        return WebNotableChangesQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "WebExternalClicksTableQuery":
        from products.web_analytics.backend.hogql_queries.external_clicks import WebExternalClicksTableQueryRunner

        return WebExternalClicksTableQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "WebBotsTableQuery":
        from products.web_analytics.backend.hogql_queries.web_bots import WebBotsTableQueryRunner

        return WebBotsTableQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "WebAgentAnalyticsQuery":
        from products.web_analytics.backend.hogql_queries.web_agent_analytics import WebAgentAnalyticsQueryRunner

        return WebAgentAnalyticsQueryRunner(
            query=cast(WebAgentAnalyticsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "WebPageDirectoryQuery":
        from products.web_analytics.backend.hogql_queries.web_page_directory import WebPageDirectoryQueryRunner

        return WebPageDirectoryQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "WebVitalsPathBreakdownQuery":
        from products.web_analytics.backend.hogql_queries.web_vitals_path_breakdown import (
            WebVitalsPathBreakdownQueryRunner,
        )

        return WebVitalsPathBreakdownQueryRunner(
            query=query,
            team=team,
        )

    if kind == "WebVitalsQuery":
        from products.web_analytics.backend.hogql_queries.web_vitals_timeseries_lazy_precompute import (
            is_vitals_precompute_enabled_for_team,
        )

        # This runner is a plain TrendsQueryRunner subclass, so it can only
        # handle the canonical line-graph tab shape over a TrendsQuery source.
        # A non-Trends source, or any other display (total-value, cumulative,
        # calendar heatmap, box plot, slope graph), must reach the source's own
        # dispatch below — several map to dedicated runners — so let those fall
        # through and unwrap to the source rather than take this branch.
        # Routing a non-Trends source here would raise in the constructor, and
        # `get_query_runner_or_none` re-raises that instead of unwrapping.
        source = get_from_dict_or_attr(query, "source")
        source_is_trends = source is not None and get_from_dict_or_attr(source, "kind") == "TrendsQuery"
        source_trends_filter = get_from_dict_or_attr(source, "trendsFilter") if source_is_trends else None
        source_display = get_from_dict_or_attr(source_trends_filter, "display") if source_trends_filter else None
        is_canonical_display = source_display is None or source_display == ChartDisplayType.ACTIONS_LINE_GRAPH

        # Flag-gated at dispatch: with the rollout flag off this kind has no
        # runner branch, so `process_query_model` unwraps to the source
        # exactly as before the runner existed. Local flag evaluation only — no
        # network I/O here.
        if source_is_trends and is_canonical_display and is_vitals_precompute_enabled_for_team(team):
            from products.web_analytics.backend.hogql_queries.web_vitals_timeseries import WebVitalsQueryRunner

            return WebVitalsQueryRunner(
                query=cast(WebVitalsQuery | dict[str, Any], query),
                team=team,
                timings=timings,
                limit_context=limit_context,
                modifiers=modifiers,
                user=user,
            )

    if kind == "WebPageURLSearchQuery":
        from products.web_analytics.backend.hogql_queries.page_url_search_query_runner import PageUrlSearchQueryRunner

        return PageUrlSearchQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "SessionAttributionExplorerQuery":
        from products.web_analytics.backend.hogql_queries.session_attribution_explorer_query_runner import (
            SessionAttributionExplorerQueryRunner,
        )

        return SessionAttributionExplorerQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "ErrorTrackingQuery":
        from products.error_tracking.backend.facade.queries import ErrorTrackingQueryRunner

        return ErrorTrackingQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "DocumentSimilarityQuery":
        from .document_embeddings_query_runner import DocumentEmbeddingsQueryRunner

        return DocumentEmbeddingsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "ErrorTrackingIssueCorrelationQuery":
        from products.error_tracking.backend.facade.queries import ErrorTrackingIssueCorrelationQueryRunner

        return ErrorTrackingIssueCorrelationQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "ErrorTrackingIssueEventsQuery":
        from products.error_tracking.backend.facade.queries import ErrorTrackingIssueEventsQueryRunner

        return ErrorTrackingIssueEventsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "ErrorTrackingSimilarIssuesQuery":
        from products.error_tracking.backend.facade.queries import ErrorTrackingSimilarIssuesQueryRunner

        return ErrorTrackingSimilarIssuesQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "ErrorTrackingFingerprintProjectionQuery":
        from products.error_tracking.backend.facade.queries import ErrorTrackingFingerprintProjectionQueryRunner

        return ErrorTrackingFingerprintProjectionQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "ErrorTrackingBreakdownsQuery":
        from products.error_tracking.backend.facade.queries import ErrorTrackingBreakdownsQueryRunner

        return ErrorTrackingBreakdownsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "ErrorTrackingReleasesQuery":
        from products.error_tracking.backend.facade.queries import ErrorTrackingReleasesQueryRunner

        return ErrorTrackingReleasesQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "ExperimentQuery":
        from products.experiments.backend.facade.queries import ExperimentQueryRunner

        return ExperimentQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "ExperimentExposureQuery":
        from products.experiments.backend.facade.queries import ExperimentExposuresQueryRunner

        return ExperimentExposuresQueryRunner(
            query=cast(ExperimentExposureQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )

    if kind == "SuggestedQuestionsQuery":
        from posthog.hogql_queries.ai.suggested_questions_query_runner import SuggestedQuestionsQueryRunner

        return SuggestedQuestionsQueryRunner(
            query=cast(SuggestedQuestionsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "TeamTaxonomyQuery":
        from .ai.team_taxonomy_query_runner import TeamTaxonomyQueryRunner

        return TeamTaxonomyQueryRunner(
            query=cast(TeamTaxonomyQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "EventTaxonomyQuery":
        from .ai.event_taxonomy_query_runner import EventTaxonomyQueryRunner

        return EventTaxonomyQueryRunner(
            query=cast(EventTaxonomyQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "ActorsPropertyTaxonomyQuery":
        from .ai.actors_property_taxonomy_query_runner import ActorsPropertyTaxonomyQueryRunner

        return ActorsPropertyTaxonomyQueryRunner(
            query=cast(ActorsPropertyTaxonomyQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "TracesQuery":
        from .ai.traces_query_runner import TracesQueryRunner

        return TracesQueryRunner(
            query=cast(TracesQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPHarnessBreakdownQuery":
        from products.mcp_analytics.backend.facade.queries import MCPHarnessBreakdownQueryRunner

        return MCPHarnessBreakdownQueryRunner(
            query=cast(MCPHarnessBreakdownQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPModelBreakdownQuery":
        from products.mcp_analytics.backend.facade.queries import MCPModelBreakdownQueryRunner

        return MCPModelBreakdownQueryRunner(
            query=cast(MCPModelBreakdownQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPProtocolVersionBreakdownQuery":
        from products.mcp_analytics.backend.facade.queries import MCPProtocolVersionBreakdownQueryRunner

        return MCPProtocolVersionBreakdownQueryRunner(
            query=cast(MCPProtocolVersionBreakdownQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPDashboardQuery":
        from products.mcp_analytics.backend.facade.queries import MCPDashboardQueryRunner

        return MCPDashboardQueryRunner(
            query=cast(MCPDashboardQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPMissingCapabilitiesQuery":
        from products.mcp_analytics.backend.facade.queries import MCPMissingCapabilitiesQueryRunner

        return MCPMissingCapabilitiesQueryRunner(
            query=cast(MCPMissingCapabilitiesQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolCallBreakdownQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolCallBreakdownQueryRunner

        return MCPToolCallBreakdownQueryRunner(
            query=cast(MCPToolCallBreakdownQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolCallsAndErrorsQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolCallsAndErrorsQueryRunner

        return MCPToolCallsAndErrorsQueryRunner(
            query=cast(MCPToolCallsAndErrorsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolTopUsersQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolTopUsersQueryRunner

        return MCPToolTopUsersQueryRunner(
            query=cast(MCPToolTopUsersQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolFailuresQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolFailuresQueryRunner

        return MCPToolFailuresQueryRunner(
            query=cast(MCPToolFailuresQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolFailureOccurrencesQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolFailureOccurrencesQueryRunner

        return MCPToolFailureOccurrencesQueryRunner(
            query=cast(MCPToolFailureOccurrencesQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolStatsQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolStatsQueryRunner

        return MCPToolStatsQueryRunner(
            query=cast(MCPToolStatsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolDailyStatsQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolDailyStatsQueryRunner

        return MCPToolDailyStatsQueryRunner(
            query=cast(MCPToolDailyStatsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolQualityRowsQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolQualityRowsQueryRunner

        return MCPToolQualityRowsQueryRunner(
            query=cast(MCPToolQualityRowsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolQualityDailyStatsQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolQualityDailyStatsQueryRunner

        return MCPToolQualityDailyStatsQueryRunner(
            query=cast(MCPToolQualityDailyStatsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolCategoryCountsQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolCategoryCountsQueryRunner

        return MCPToolCategoryCountsQueryRunner(
            query=cast(MCPToolCategoryCountsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolCategoriesQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolCategoriesQueryRunner

        return MCPToolCategoriesQueryRunner(
            query=cast(MCPToolCategoriesQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolCategoryMapQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolCategoryMapQueryRunner

        return MCPToolCategoryMapQueryRunner(
            query=cast(MCPToolCategoryMapQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolDescriptionsQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolDescriptionsQueryRunner

        return MCPToolDescriptionsQueryRunner(
            query=cast(MCPToolDescriptionsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolSampleIntentsQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolSampleIntentsQueryRunner

        return MCPToolSampleIntentsQueryRunner(
            query=cast(MCPToolSampleIntentsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "MCPToolNeighborsQuery":
        from products.mcp_analytics.backend.facade.queries import MCPToolNeighborsQueryRunner

        return MCPToolNeighborsQueryRunner(
            query=cast(MCPToolNeighborsQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "TraceQuery":
        from .ai.trace_query_runner import TraceQueryRunner

        return TraceQueryRunner(
            query=cast(TraceQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    if kind == "VectorSearchQuery":
        from .ai.vector_search_query_runner import VectorSearchQueryRunner

        return VectorSearchQueryRunner(
            query=cast(VectorSearchQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )

    if kind == NodeKind.MARKETING_ANALYTICS_TABLE_QUERY:
        from products.marketing_analytics.backend.hogql_queries.marketing_analytics_table_query_runner import (
            MarketingAnalyticsTableQueryRunner,
        )

        return MarketingAnalyticsTableQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == NodeKind.MARKETING_ANALYTICS_AGGREGATED_QUERY:
        from products.marketing_analytics.backend.hogql_queries.marketing_analytics_aggregated_query_runner import (
            MarketingAnalyticsAggregatedQueryRunner,
        )

        return MarketingAnalyticsAggregatedQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == NodeKind.MARKETING_ANALYTICS_ATTRIBUTION_QUERY:
        from products.marketing_analytics.backend.hogql_queries.attribution_table_query_runner import (
            MarketingAnalyticsAttributionQueryRunner,
        )

        return MarketingAnalyticsAttributionQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == NodeKind.MARKETING_ANALYTICS_ATTRIBUTION_PATHS_QUERY:
        from products.marketing_analytics.backend.hogql_queries.attribution_paths_query_runner import (
            MarketingAnalyticsAttributionPathsQueryRunner,
        )

        return MarketingAnalyticsAttributionPathsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == NodeKind.MARKETING_ANALYTICS_RECOMMENDATIONS_QUERY:
        from products.marketing_analytics.backend.hogql_queries.marketing_recommendations_query_runner import (
            MarketingAnalyticsRecommendationsQueryRunner,
        )

        return MarketingAnalyticsRecommendationsQueryRunner(
            query=query, team=team, timings=timings, modifiers=modifiers, limit_context=limit_context, user=user
        )

    if kind == NodeKind.MARKETING_ANALYTICS_SEARCH_QUERY:
        from products.marketing_analytics.backend.hogql_queries.marketing_search_query_runner import (
            MarketingAnalyticsSearchQueryRunner,
        )

        return MarketingAnalyticsSearchQueryRunner(
            query=query, team=team, timings=timings, modifiers=modifiers, limit_context=limit_context, user=user
        )

    if kind == NodeKind.MARKETING_ANALYTICS_RETENTION_QUERY:
        from products.marketing_analytics.backend.hogql_queries.marketing_retention_query_runner import (
            MarketingAnalyticsRetentionQueryRunner,
        )

        return MarketingAnalyticsRetentionQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "UsageMetricsQuery":
        from products.customer_analytics.backend.facade.queries import UsageMetricsQueryRunner

        return UsageMetricsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "AccountsQuery":
        from products.customer_analytics.backend.facade.queries import AccountsQueryRunner

        return AccountsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "AccountActivityMatrixQuery":
        from products.customer_analytics.backend.facade.queries import AccountActivityMatrixQueryRunner

        return AccountActivityMatrixQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "BookActivityMatrixQuery":
        from products.customer_analytics.backend.facade.queries import BookActivityMatrixQueryRunner

        return BookActivityMatrixQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "BookActivityPeopleQuery":
        from products.customer_analytics.backend.facade.queries import BookActivityPeopleQueryRunner

        return BookActivityPeopleQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "BookActivityFirstsQuery":
        from products.customer_analytics.backend.facade.queries import BookActivityFirstsQueryRunner

        return BookActivityFirstsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "AccountUsersQuery":
        from products.customer_analytics.backend.facade.queries import AccountUsersQueryRunner

        return AccountUsersQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "AccountsTableQuery":
        from products.customer_analytics.backend.facade.queries import AccountsTableQueryRunner

        return AccountsTableQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "EndpointsUsageOverviewQuery":
        from .endpoints.endpoints_usage_overview import EndpointsUsageOverviewQueryRunner

        return EndpointsUsageOverviewQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "EndpointsUsageTableQuery":
        from .endpoints.endpoints_usage_table import EndpointsUsageTableQueryRunner

        return EndpointsUsageTableQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "EndpointsUsageTrendsQuery":
        from .endpoints.endpoints_usage_trends import EndpointsUsageTrendsQueryRunner

        return EndpointsUsageTrendsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "RecordingsQuery":
        from products.session_replay.backend.queries.recordings_query_runner import RecordingsQueryRunner

        return RecordingsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )

    if kind == "MetricsQuery":
        from products.metrics.backend.facade.queries import MetricsQueryRunner

        return MetricsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "MetricsHistogramQuery":
        from products.metrics.backend.facade.queries import MetricsHistogramQueryRunner

        return MetricsHistogramQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    # Registered here for server-side CSV export only (ExportedAsset + Celery).
    # Direct queries are blocked by LogsQueryRunner.validate_query_runner_access.
    if kind == "LogsQuery":
        from products.logs.backend.facade.queries import LogsQueryRunner

        return LogsQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "TraceSpansQuery":
        from posthog.schema import TraceSpansQuery

        from products.tracing.backend.logic import span_list_query_runner

        return span_list_query_runner(
            cast(TraceSpansQuery | dict[str, Any], query),
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "TraceSpansAggregationQuery":
        from posthog.schema import TraceSpansAggregationQuery

        from products.tracing.backend.logic import DEFAULT_AGGREGATION_ROW_LIMIT, aggregation_query_runner

        return aggregation_query_runner(
            cast(TraceSpansAggregationQuery | dict[str, Any], query),
            team=team,
            limit=DEFAULT_AGGREGATION_ROW_LIMIT,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    if kind == "PropertyValuesQuery":
        from posthog.hogql_queries.property_values_query_runner import PropertyValuesQueryRunner

        return PropertyValuesQueryRunner(
            query=query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            user=user,
        )

    raise ValueError(f"Can't get a runner for an unknown query kind: {kind}")


def get_query_runner_or_none(
    query: dict[str, Any] | RunnableQueryNode | BaseModel,
    team: Team,
    timings: Optional[HogQLTimings] = None,
    limit_context: Optional[LimitContext] = None,
    modifiers: Optional[HogQLQueryModifiers] = None,
    user: Optional[User] = None,
    user_access_control: Optional[UserAccessControl] = None,
) -> Optional["QueryRunner"]:
    try:
        runner = get_query_runner(
            query=query,
            team=team,
            timings=timings,
            limit_context=limit_context,
            modifiers=modifiers,
            user=user,
        )
    except ValueError as e:
        if "Can't get a runner for an unknown" in str(e):
            return None
        raise
    # Reuse the caller's preloaded snapshot (e.g. one per request shared across a dashboard's
    # insight runners) so the cache fingerprint doesn't bulk-load access control once per runner.
    if user_access_control is not None and isinstance(runner, AnalyticsQueryRunner):
        runner._user_access_control = user_access_control
    return runner


Q = TypeVar("Q", bound=RunnableQueryNode)
# R (for Response) should have a structure similar to QueryResponse
# Due to the way schema.py is generated, we don't have a good inheritance story here
R = TypeVar("R", bound=BaseModel)
# CR (for CachedResponse) must be R extended with CachedQueryResponseMixin
# Unfortunately inheritance is also not a thing here, because we lose this info in the schema.ts->.json->.py journey
CR = TypeVar("CR", bound=GenericCachedQueryResponse)
SourceT = TypeVar("SourceT", bound=BaseModel)
_RunMethod = TypeVar("_RunMethod", bound=Callable[..., Any])


def query_node_modifiers(query: BaseModel) -> Optional[HogQLQueryModifiers]:
    # A wrapper query (actors, correlation, actor options) runs its source insight, so it reads the same
    # events table and person data as that insight. Modifiers set on the wrapper itself take precedence.
    source = getattr(query, "source", None)
    inherited = query_node_modifiers(source) if isinstance(source, BaseModel) else None
    modifiers = getattr(query, "modifiers", None)
    if inherited is not None and modifiers is not None:
        modifiers = inherited.model_copy(update={key: value for key, value in modifiers if value is not None})
    elif modifiers is None:
        modifiers = inherited
    return modifiers


def unwrapped_source(wrapper: BaseModel, source: SourceT) -> SourceT:
    """The source of a wrapper query, for code that runs the source in place of the wrapper.

    It carries the modifiers the wrapper resolves to, so the source runs with the same settings a
    runner for the wrapper would use.
    """
    if getattr(wrapper, "modifiers", None) is None:
        return source
    return source.model_copy(update={"modifiers": query_node_modifiers(wrapper)})


def team_configs_for_cache_key(team: Team) -> dict[str, dict | str]:
    # The team-extension configs are loaded lazily and can hit the DB. Under connection-pool
    # saturation these reads can time out (OperationalError); degrade to a stable "unavailable"
    # marker instead of 500-ing the whole query. Failures then share one cache namespace,
    # separate from the successfully-loaded key.
    def read(name: str) -> dict | str:
        try:
            return getattr(team, name).to_cache_key_dict()
        except OperationalError:
            logger.warning("Failed to read %s for cache key, degrading gracefully", name, exc_info=True)
            return "unavailable"

    return {
        "revenue_analytics": read("revenue_analytics_config"),
        "marketing_analytics": read("marketing_analytics_config"),
        "customer_analytics": read("customer_analytics_config"),
    }


def _pin_events_route(run: _RunMethod) -> _RunMethod:
    @wraps(run)
    def pinned(self: "QueryRunner", *args: Any, **kwargs: Any) -> Any:
        with events_route_scope(self.modifiers):
            return run(self, *args, **kwargs)

    return cast(_RunMethod, pinned)


def _share_run_label(user: Any) -> str | None:
    """The label a share link's async runs carry, or None for every other principal."""
    if isinstance(user, SharedLinkUser):
        return f"{SHARED_LINK_QUERY_STATUS_LABEL_PREFIX}{user.sharing_configuration.pk}"
    return None


class QueryRunner(ABC, Generic[Q, R, CR]):
    query: Q
    response: R
    cached_response: CR
    query_id: Optional[str]

    team: Team
    user: Optional[User]
    timings: HogQLTimings
    modifiers: HogQLQueryModifiers
    limit_context: LimitContext
    # query service means programmatic access and /query endpoint
    is_query_service: bool = False
    workload: Workload
    ch_user: ClickHouseUser = ClickHouseUser.DEFAULT
    # Opt-in (set by process_query_model): on a cache hit, keep the results segment of the
    # cached response as raw JSON bytes in raw_cached_results_bytes instead of parsing it,
    # leaving a `results=[]` placeholder on the returned model.
    serve_raw_cached_results: bool = False
    raw_cached_results_bytes: Optional[bytes] = None
    # What the run that filled the cache reported about itself, read back with the entry for its cache-hit event.
    _cached_computed_run: Optional[dict[str, Any]] = None
    _cached_read_denied_scopes: frozenset[str] = frozenset()
    # Set by plan_cache_key, so the next run reuses the key instead of building it again.
    planned_cache_key: Optional[str] = None
    cache_key_ignored_fields: ClassVar[tuple[CacheKeyIgnoredField, ...]] = ()

    def __init__(
        self,
        query: Q | BaseModel | dict[str, Any],
        team: Team,
        timings: Optional[HogQLTimings] = None,
        modifiers: Optional[HogQLQueryModifiers] = None,
        limit_context: Optional[LimitContext] = None,
        query_id: Optional[str] = None,
        workload: Workload = Workload.DEFAULT,
        extract_modifiers=query_node_modifiers,
        user: Optional[User] = None,
        ch_user: ClickHouseUser = ClickHouseUser.DEFAULT,
    ):
        self.team = team
        self.user = user
        self.timings = timings or HogQLTimings()
        self._shared_database: Optional[Database] = None
        self._shared_database_build_lock = threading.Lock()
        self.limit_context = limit_context or LimitContext.QUERY
        self.query_id = query_id
        self.workload = workload
        self.ch_user = ch_user
        self._modifiers_override_provided = modifiers is not None

        if not self.is_query_node(query):
            if isinstance(self.query_type, UnionType):
                for query_type in get_args(self.query_type):
                    try:
                        query = query_type.model_validate(query)
                        break
                    except ValueError:
                        continue
                if not self.is_query_node(query):
                    raise ValueError(f"Query is not of type {self.query_type}")
            else:
                query = self.query_type.model_validate(query)
                assert isinstance(query, self.query_type)

        _modifiers = modifiers or extract_modifiers(query)
        self.modifiers = create_default_modifiers_for_team(team, _modifiers)
        if self.modifiers.useNewEventsSchema is None:
            self.modifiers.useNewEventsSchema = use_new_events_schema(team.pk, self.modifiers)
        self.query = query
        self.modifiers.webAnalyticsFirstPageviewFilters = resolve_first_pageview_filters_modifier(
            query, team, self.modifiers.webAnalyticsFirstPageviewFilters
        )
        self.__post_init__()

    def __post_init__(self):
        """Called after init, can by overriden by subclasses. Should be idempotent. Also called after dashboard overrides are set."""
        pass

    def set_user(self, user: Optional[User]) -> None:
        """Run as another user from now on, together with every runner this one built."""
        if user is self.user:
            return
        self.user = user
        # The key reads the user's access restrictions, so a key planned for the previous user no longer applies.
        self.planned_cache_key = None
        self._on_user_changed()

    def _child_runners(self) -> Iterable["QueryRunner"]:
        """Runners this one built and runs, so a user change reaches them.

        A lazy child that is not built yet reads the user when it is built, so it is not listed."""
        return ()

    def _on_user_changed(self) -> None:
        """Hook called by set_user() when self.user changes after construction.

        Drops the lazily built shared database so the next access rebuilds it for the new
        user, and passes the user to the child runners. Subclasses that override this to
        rebuild their own user-dependent state (e.g. a cached HogQLContext / Database) must
        call super()._on_user_changed()."""
        self._shared_database = None
        for child in self._child_runners():
            child.set_user(self.user)

    @property
    def user_access_control(self) -> Optional[UserAccessControl]:
        """Access-control snapshot the shared database is built with. None here; overridden by
        AnalyticsQueryRunner with a lazily built, per-run instance so the cache fingerprint and
        the database resolve access from the same rows."""
        return None

    @property
    def shared_database(self) -> Database:
        """One Database for every query this runner executes and for the response SQL printer.

        Building the database is the dominant compile cost on teams with many warehouse
        tables, and it is identical for every query in one run. Built lazily so cache hits
        never pay for it; dropped by _on_user_changed so access control follows the user."""
        if not get_instance_setting("HOGQL_SHARED_INSIGHT_DATABASE_ENABLED"):
            # Kill switch: build per access so query threads never share schema state. No timings
            # measure here because concurrent threads reach this path and HogQLTimings is not
            # thread-safe. Built outside any batch scope too, so the switch also stops a running batch from sharing.
            with building_alone():
                return self._create_database(trigger="shared_kill_switch")
        if self._shared_database is None:
            # Concurrent query threads (funnels compare mode) can first-touch this property at the
            # same time. The lock makes the build run once, and keeps the measure on the single
            # builder thread because HogQLTimings is not thread-safe.
            with self._shared_database_build_lock:
                if self._shared_database is None:
                    with self.timings.measure("build_shared_database"):
                        self._shared_database = self._create_database(timings=self.timings, trigger="shared")
        return self._shared_database

    def _create_database(self, *, timings: HogQLTimings | None = None, trigger: str) -> Database:
        return Database.create_for(
            team=self.team,
            user=self.user,
            user_access_control=self.user_access_control,
            modifiers=self.modifiers,
            timings=timings,
            trigger=trigger,
        )

    def build_hogql_context(self, **kwargs: Any) -> HogQLContext:
        """Context for execute_hogql_query calls this runner makes, wired to the shared database."""
        return HogQLContext(team_id=self.team.pk, user=self.user, database=self.shared_database, **kwargs)

    def response_hogql(self, query: ast.SelectQuery | ast.SelectSetQuery) -> str:
        """Display-only HogQL for the response payload (never executed).

        Prints against the shared database so the printer does not build a second one."""
        return to_printed_hogql(query, self.team, database=self.shared_database)

    def _class_annotation(self, name: str) -> Any:
        # Python 3.14 instances no longer expose their class's `__annotations__` (PEP 649).
        for cls in type(self).__mro__:
            annotations = inspect.get_annotations(cls)
            if name in annotations:
                return annotations[name]
        raise KeyError(name)

    @property
    def query_type(self) -> Any:
        query_type = self._class_annotation("query")  # Enforcing the type annotation of `query` at runtime
        while isinstance(query_type, TypeAliasType):
            query_type = query_type.__value__
        return query_type

    @property
    def cached_response_type(self) -> type[CR]:
        return self._class_annotation("cached_response")

    def is_query_node(self, data) -> TypeGuard[Q]:
        query_type: Any = self.query_type
        query_type = getattr(query_type, "__value__", query_type)
        # Handle both UnionType and typing._UnionGenericAlias
        if isinstance(query_type, UnionType) or (type(query_type).__name__ == "_UnionGenericAlias"):
            return any(isinstance(data, t) for t in get_args(query_type))
        if not isinstance(query_type, type):
            raise TypeError(f"query_type must be a type, got {type(query_type)}: {query_type}")
        return isinstance(data, query_type)

    def is_cached_response(self, data) -> TypeGuard[dict]:
        return hasattr(data, "is_cached") or (  # Duck typing for backwards compatibility with `CachedQueryResponse`
            isinstance(data, dict) and "is_cached" in data
        )

    def _series_custom_names(self) -> list[str | None] | None:
        """Each series' `custom_name`, indexed like the `order` on the query's result rows.

        Returns None when apply_series_custom_names has nothing to patch: another query kind, or a trends formula.
        A formula row takes its `order` and its name from the formula nodes, and the cache key includes those.
        """
        query = self.query
        if isinstance(query, TrendsQuery) and query.trendsFilter is not None:
            if query.trendsFilter.formulaNodes or query.trendsFilter.formula:
                return None
        if not isinstance(query, TrendsQuery | FunnelsQuery | StickinessQuery | LifecycleQuery):
            return None
        return [series.custom_name for series in query.series]

    def _cached_results_need_custom_name_patch(self, results_have_custom_names: bool) -> bool:
        # A named trends formula row sets results_have_custom_names, but _series_custom_names skips formulas,
        # so that flag alone must not force the results off the raw-bytes path.
        custom_names = self._series_custom_names()
        if custom_names is None:
            return False
        return results_have_custom_names or any(name is not None for name in custom_names)

    @property
    def _limit_context_aliased_for_cache(self) -> LimitContext:
        # For caching purposes, QUERY_ASYNC is equivalent to QUERY (max query duration should be the only difference)
        if not self.limit_context or self.limit_context == LimitContext.QUERY_ASYNC:
            return LimitContext.QUERY
        return self.limit_context

    def calculate(self) -> R:
        self.validate()
        response = self._calculate()
        self._fill_action_names(response)
        return response

    def validate(self) -> None:
        run_validation_rules(self.validators(), self.validation_context)

    @abstractmethod
    def _calculate(self) -> R:
        raise NotImplementedError()

    def query_status_labels(self) -> list[str] | None:
        return None

    def async_query_status_labels(self, user: Any) -> list[str] | None:
        """The runner's own labels, plus one for each product (logs, tracing, metrics) whose tables the
        submitter could read. The stored result can hold rows from any of them, so reading it back by id
        needs the same product access. A shared link's results name the share instead, which authorized them."""
        labels = list(self.query_status_labels() or [])
        if isinstance(user, SharedLinkUser):
            labels.append(f"{SHARED_LINK_QUERY_STATUS_LABEL_PREFIX}{user.sharing_configuration.pk}")
        else:
            if isinstance(user, User):
                readable = readable_product_resources(
                    user_id=user.pk, team_id=self.team.pk, user_access_control=self.user_access_control
                )
            else:
                readable = frozenset(PRODUCT_RESOURCE_TABLES)
            labels.extend(
                f"{PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX}{resource}"
                for resource in (sorted(readable) or [NO_PRODUCT_ACCESS_LABEL_VALUE])
            )
        return labels or None

    def _reads_events_route(self) -> bool:
        """True when this query reads the PostHog events table.

        Only then does the events route belong in the query's cache key and in its queued payload.
        """
        return True

    def _query_json_with_events_schema(self) -> dict[str, Any]:
        query_json = self.query.model_dump()
        # A query that reads no events table needs no pin, and pure Trino rejects modifiers the caller did not set.
        if self.modifiers.useNewEventsSchema is not None and self._reads_events_route():
            query_json = with_pinned_events_route(query_json, self.modifiers)
        # Strip after pinning, because the pin goes only into a source whose payload has a `modifiers` key.
        return strip_null_defaults(self.query, query_json)

    def enqueue_async_calculation(
        self,
        *,
        cache_manager: QueryCache,
        refresh_requested: bool = False,
        user: Optional[User] = None,
        analytics_props: Optional[AnalyticsProps] = None,
    ) -> QueryStatus:
        posthoganalytics.capture(
            distinct_id=user.distinct_id if user else str(self.team.uuid),
            event="query async recalculation initiated",
            properties={
                "query_type": getattr(self.query, "kind", "Other"),
                "cache_key": cache_manager.cache_key,
                "insight_id": cache_manager.insight_id,
                "dashboard_id": cache_manager.dashboard_id,
                "refresh_requested": refresh_requested,
                "user_id": user.id if user else None,
            },
            groups=(groups(self.team.organization, self.team)),
        )

        # A shared-link viewer has no user row, so `user_id` is None and the worker would otherwise
        # run userless - denying every warehouse table and fingerprinting the cache differently than
        # this request. Carry the share along so the worker can rebuild the same principal.
        # `user` is typed Optional[User] but shared renders pass a SharedLinkUser at runtime.
        principal = cast("Optional[User | SyntheticUser | SharedLinkUser]", user)
        sharing_configuration_id = principal.sharing_configuration.pk if isinstance(principal, SharedLinkUser) else None
        # A share link may read back only runs it computed, so it neither joins nor shares another principal's run.
        share_label = _share_run_label(user)

        return enqueue_process_query_task(
            team=self.team,
            user_id=user.id if user else None,
            # The worker loads the user by id, which restores stored staff rights this request withholds.
            staff_rights_withheld=isinstance(principal, User) and principal.staff_rights_withheld,
            sharing_configuration_id=sharing_configuration_id,
            insight_id=cache_manager.insight_id,
            dashboard_id=cache_manager.dashboard_id,
            query_json=self._query_json_with_events_schema(),
            query_id=self._async_query_id(cache_manager.cache_key, user),
            join_requires_label=share_label,
            cache_key=cache_manager.cache_key,
            labels=self.async_query_status_labels(user),
            refresh_requested=refresh_requested,
            is_query_service=self.is_query_service,
            is_posthog_ai=self.limit_context == LimitContext.POSTHOG_AI,
            analytics_props=analytics_props,
        )

    def _async_query_id(self, cache_key: str, user: Any) -> str:
        """The id an async run is stored under. The cache key, so callers of the same query share one run,
        except that a share link gets its own run, since it may read back only runs it computed."""
        if self.query_id:
            return self.query_id
        share_label = _share_run_label(user)
        return f"{cache_key}-{share_label}" if share_label else cache_key

    def get_async_query_status(self, *, cache_key: str, user: Any = None) -> Optional[QueryStatus]:
        try:
            query_status = get_query_status(team_id=self.team.pk, query_id=self._async_query_id(cache_key, user))
            if query_status.complete:
                return None
            return query_status

        except QueryNotFoundError:
            return None

    def handle_cache_and_async_logic(
        self,
        execution_mode: ExecutionMode,
        cache_manager: QueryCache,
        user: Optional[User] = None,
        analytics_props: Optional[AnalyticsProps] = None,
    ) -> Optional[CR | CacheMissResponse]:
        CachedResponse: type[CR] = self.cached_response_type
        cached_response: CR | CacheMissResponse
        cached_response_candidate: Optional[dict]
        self.raw_cached_results_bytes = None
        self._cached_computed_run = None
        self._cached_read_denied_scopes = frozenset()
        raw_results: Optional[bytes] = None
        # The breaker record is only needed here to gate async dispatch; blocking execution is
        # gated once, inside _execute_and_cache_blocking.
        include_failure = execution_mode in (
            ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE,
            ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS,
            ExecutionMode.EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE,
        )
        lookup = cache_manager.lookup(include_failure=include_failure)
        entry = lookup.entry
        if self.serve_raw_cached_results:
            # Serving results as raw bytes skips parsing (and later re-serializing) the results
            # payload. Only safe when the caller opted in AND validation of the parsed results
            # wouldn't add protection (the response class types them as plain data — for
            # model-typed results, e.g. retention, validating a `[]` placeholder would bypass
            # the schema-drift check that triggers recomputation) AND apply_series_custom_names
            # below has no series name to patch into the parsed results.
            split_candidate = entry
            if split_candidate is None:
                cached_response_candidate = None
            else:
                cached_response_candidate = split_candidate.header
                if split_candidate.results_bytes is not None:
                    if response_results_contain_models(CachedResponse) or self._cached_results_need_custom_name_patch(
                        split_candidate.results_have_custom_names
                    ):
                        cached_response_candidate["results"] = orjson.loads(split_candidate.results_bytes)
                    else:
                        raw_results = split_candidate.results_bytes
        else:
            cached_response_candidate = entry.as_full_response() if entry else None

        read_scopes: list[str] = []
        legacy_entry = False
        if self.is_cached_response(cached_response_candidate):
            assert cached_response_candidate is not None
            if raw_results is not None:
                cached_response_candidate["results"] = []
            cached_response_candidate["is_cached"] = True
            self._read_cache_entry_freshness(cached_response_candidate.pop(CACHE_ENTRY_FRESHNESS_KEY, None))
            computed_run = cached_response_candidate.pop(CACHE_ENTRY_COMPUTED_RUN_KEY, None)
            self._cached_computed_run = computed_run if isinstance(computed_run, dict) else None
            stored_scopes = cached_response_candidate.pop(CACHE_ENTRY_READ_SCOPES_KEY, None)
            legacy_scopes = cached_response_candidate.pop(LEGACY_CACHE_ENTRY_READ_SCOPES_KEY, None)
            legacy_entry = stored_scopes is None
            read_scopes = (
                self._legacy_cache_entry_read_scopes(legacy_scopes if isinstance(legacy_scopes, list) else ())
                if legacy_entry
                else stored_scopes
            )
            if read_scopes and self._denies_cached_read_scopes(read_scopes):
                # Recomputing raises the access error a fresh run of this query gets.
                self._cached_read_denied_scopes = self._denied_cached_read_scopes(read_scopes)
                cached_response = CacheMissResponse(cache_key=cache_manager.cache_key)
            else:
                # When rolling out schema changes, cached responses may not match the new schema.
                # Trigger recomputation in this case.
                try:
                    cached_response = CachedResponse.model_validate(cached_response_candidate, extra="ignore")
                    if raw_results is not None:
                        self.raw_cached_results_bytes = raw_results
                except Exception as e:
                    capture_exception(Exception(f"Error parsing cached response: {e}"))
                    cached_response = CacheMissResponse(cache_key=cache_manager.cache_key)
        elif cached_response_candidate is None:
            cached_response = CacheMissResponse(cache_key=cache_manager.cache_key)
        else:
            # Whatever's in cache is malformed, so let's treat is as non-existent
            cached_response = CacheMissResponse(cache_key=cache_manager.cache_key)
            capture_exception(
                ValueError(f"Cached response is of unexpected type {type(cached_response)}, ignoring it"),
                {"cache_key": cache_manager.cache_key},
            )

        if isinstance(cached_response, CachedResponse):
            # Whoever publishes this result, such as an async status or an outer runner's entry, labels it too.
            record_read_scopes(read_scopes)
            self._fill_action_names(cached_response)
            # Apply current query's custom_name values to cached response
            # (custom_name is excluded from cache key, so cached values may be stale)
            cached_response, custom_names_modified = self.apply_series_custom_names(cached_response)

            # An entry from before read scopes were stored is not re-stored, so it still expires on its own TTL.
            if custom_names_modified and not legacy_entry:
                # Update cache with patched response so subsequent requests get the updated names
                cache_manager.store_result(
                    response=self._cache_entry(
                        self._with_read_scopes(cached_response.model_dump(), read_scopes),
                        computed_run=self._cached_computed_run,
                    ),
                    target_age=cached_response.cache_target_age,
                )

            if not self._is_cached_result_stale(cached_response):
                count_query_cache_hit(hit="hit", trigger=cached_response.calculation_trigger or "")
                # We have a valid result that's fresh enough, let's return it
                cached_response.query_status = self.get_async_query_status(cache_key=cache_manager.cache_key, user=user)
                return cached_response

            count_query_cache_hit(hit="stale", trigger=cached_response.calculation_trigger or "")
            # We have a stale result. If we aren't allowed to calculate, let's still return it
            # – otherwise let's proceed to calculation
            if execution_mode == ExecutionMode.CACHE_ONLY_NEVER_CALCULATE:
                cached_response.query_status = self.get_async_query_status(cache_key=cache_manager.cache_key, user=user)
                return cached_response

            # An open breaker forbids pointless recalculation: async dispatch is gated here,
            # blocking recalculation is gated in _execute_and_cache_blocking.
            failure = lookup.failure

            if execution_mode in (
                ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE,
                ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS,
            ):
                self._raise_if_failure_fresh_for(failure, BUDGET_EXTENDED, user)
                # We're allowed to calculate, but we'll do it asynchronously and attach the query status
                cached_response.query_status = self.enqueue_async_calculation(
                    cache_manager=cache_manager, user=user, refresh_requested=True, analytics_props=analytics_props
                )
                return cached_response
            elif execution_mode == ExecutionMode.EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE:
                # We're allowed to calculate if the lazy check fails, but we'll do it asynchronously
                assert isinstance(cached_response, CachedResponse)
                if self._is_cached_result_stale(cached_response, lazy=True):
                    self._raise_if_failure_fresh_for(failure, BUDGET_EXTENDED, user)
                    cached_response.query_status = self.enqueue_async_calculation(
                        cache_manager=cache_manager, user=user, analytics_props=analytics_props
                    )
                cached_response.query_status = self.get_async_query_status(cache_key=cache_manager.cache_key, user=user)
                return cached_response
        else:
            count_query_cache_hit(hit="miss", trigger="")
            # We have no cached result. If we aren't allowed to calculate, let's return the cache miss
            # – otherwise let's proceed to calculation
            if execution_mode == ExecutionMode.CACHE_ONLY_NEVER_CALCULATE:
                cached_response.query_status = self.get_async_query_status(cache_key=cache_manager.cache_key, user=user)
                return cached_response

            failure = lookup.failure

            if execution_mode in (
                ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE,
                ExecutionMode.EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE,
            ):
                self._raise_if_failure_fresh_for(failure, BUDGET_EXTENDED, user)
                # We're allowed to calculate, but we'll do it asynchronously
                cached_response.query_status = self.enqueue_async_calculation(
                    cache_manager=cache_manager, user=user, analytics_props=analytics_props
                )
                return cached_response

        # Nothing useful out of cache, nor async query status. A recomputation follows, so the
        # cached raw results (if any) must not leak onto the fresh response.
        self.raw_cached_results_bytes = None
        return None

    @cached_property
    def _query_single_flight_enabled(self) -> bool:
        return self._team_flag_enabled_locally(QUERY_SINGLE_FLIGHT_FLAG)

    @cached_property
    def _property_usage_tracking_enabled(self) -> bool:
        return self._team_flag_enabled_locally(PROPERTY_USAGE_TRACKING_FLAG)

    def _team_flag_enabled_locally(self, flag_key: str) -> bool:
        # only_evaluate_locally keeps this flag check off the network - this runs on the query
        # hot path, so an inconclusive local evaluation must mean "off", never an HTTP call.
        try:
            return bool(
                posthoganalytics.feature_enabled(
                    flag_key,
                    str(self.team.uuid),
                    groups={
                        "organization": str(self.team.organization_id),
                        "project": str(self.team.pk),
                    },
                    group_properties={
                        "organization": {"id": str(self.team.organization_id)},
                        "project": {"id": str(self.team.pk)},
                    },
                    only_evaluate_locally=True,
                    send_feature_flag_events=False,
                )
            )
        except Exception:
            return False

    def _scan_replay_visible(self, failure: QueryFailureRecord, user: Optional[User]) -> bool:
        """Whether a replay may carry the first failure's scan pointer. The reader gate is the fresh
        path's. The flag is read again because the pointer was stored under the flag of the first
        failure, and the error body renders it as scan UI, so a flag since turned off or moved to
        log_only must hide it the way it hides a fresh summary."""
        if failure.query_scan is None or not is_analyzable_principal(user):
            return False
        flag = get_query_scan_flag(self.team)
        return flag is not None and flag.mode == QueryScanMode.SHOW

    def _raise_if_failure_fresh_for(
        self, failure: Optional[QueryFailureRecord], budget: Budget, user: Optional[User]
    ) -> None:
        """The one breaker rule: a failure outcome that is fresh for the given execution budget
        substitutes for the execution it would forbid. The replay carries the first failure's
        pointer to its stored analysis, for the same readers the first failure had, under the
        flag as it is now."""
        if failure is None or not failure.forbids(budget):
            return
        QUERY_FAILURE_CACHE_COUNTER.labels(action="served_error", kind=failure.kind).inc()
        raise build_failure_exception(failure, with_scan=self._scan_replay_visible(failure, user))

    def _query_lane(self, dashboard_id: Optional[int]) -> QueryLane:
        """Which per-organization app limits this run takes its slots from."""
        return QueryLane.ANALYTICS

    def _dashboard_queue_wait(self, dashboard_id: Optional[int], *, is_api_key_access: bool) -> Optional[QueueWait]:
        """On `dashboard-v2`, a dashboard tile that finds the analytics slots full waits briefly for one instead of failing."""
        # Imported here so that loading query runners doesn't load the DRF permission stack.
        from posthog.permissions import dashboard_v2_enabled

        # Shared-link viewers are anonymous, so they fail fast rather than hold a web worker while they wait.
        if (
            dashboard_id is None
            or is_api_key_access
            or get_query_tag_value("access_method") == AccessMethod.SHARING_TOKEN
            or not dashboard_v2_enabled(self.team, self.user)
        ):
            return None
        return QueueWait()

    def _call_with_rate_limits(self, *, dashboard_id: Optional[int]) -> tuple[R, float]:
        """Execute calculate() with all rate limiters applied.

        Returns:
            Tuple of (query_result, query_duration_ms)
        """
        concurrency_limit = self.get_api_queries_concurrency_limit()
        is_materialized_endpoint = get_query_tag_value("workload") == Workload.ENDPOINTS
        is_api_key_access = is_api_key_access_method(get_query_tag_value("access_method"))

        if self.is_query_service:
            tag_queries(chargeable=1)
        # Trusted entry points set api_queries_budgeted. The product tag is caller-supplied
        # via query.tags.productKey, so it cannot opt a query in or out.
        if get_query_tag_value("api_queries_budgeted"):
            self._enforce_api_queries_budget()

        with ExitStack() as limiter_stack:
            # Measure only the wait to acquire the limiters. calculate() runs after this closes, but
            # still inside the stack so the limiters stay held for the whole calculation.
            with self.timings.measure("rate_limiters"):
                limiter_stack.enter_context(
                    get_materialized_endpoints_rate_limiter().run(
                        team_id=self.team.pk,
                        task_id=self.query_id,
                        is_materialized_endpoint=is_materialized_endpoint,
                    )
                )
                limiter_stack.enter_context(
                    get_api_team_rate_limiter().run(
                        is_api=self.is_query_service and not is_materialized_endpoint,
                        team_id=self.team.pk,
                        task_id=self.query_id,
                        limit=concurrency_limit,
                    )
                )
                if self._query_lane(dashboard_id) == QueryLane.TELEMETRY:
                    limiter_stack.enter_context(
                        get_app_telemetry_queries_rate_limiter().run(
                            org_id=self.team.organization_id,
                            task_id=self.query_id,
                            team_id=self.team.id,
                            is_api=is_api_key_access,
                        )
                    )
                elif queue_wait := self._dashboard_queue_wait(dashboard_id, is_api_key_access=is_api_key_access):
                    # The dashboard slot comes first here, so a tile waiting for it holds no organization slot.
                    limiter_stack.enter_context(
                        get_app_dashboard_queries_rate_limiter().run(
                            org_id=self.team.organization_id,
                            dashboard_id=dashboard_id,
                            task_id=self.query_id,
                            team_id=self.team.id,
                            is_api=is_api_key_access,
                            queue_wait=queue_wait,
                        )
                    )
                    limiter_stack.enter_context(
                        app_org_concurrency_slot(self.team, task_id=self.query_id, queue_wait=queue_wait)
                    )
                else:
                    limiter_stack.enter_context(app_org_concurrency_slot(self.team, task_id=self.query_id))
                    limiter_stack.enter_context(
                        get_app_dashboard_queries_rate_limiter().run(
                            org_id=self.team.organization_id,
                            dashboard_id=dashboard_id,
                            task_id=self.query_id,
                            team_id=self.team.id,
                            is_api=is_api_key_access,
                        )
                    )
            self._phase = RunPhase(name="calculate", stats=get_active_query_stats())
            query_start_time = perf_counter()
            query_result = self.calculate()
            query_duration_ms = round((perf_counter() - query_start_time) * 1000, 2)
            return query_result, query_duration_ms

    @_pin_events_route
    def run(
        self,
        execution_mode: ExecutionMode = ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
        user: Optional[User] = None,
        query_id: Optional[str] = None,
        insight_id: Optional[int] = None,
        dashboard_id: Optional[int] = None,
        cache_age_seconds: Optional[int] = None,
        analytics_props: Optional[AnalyticsProps] = None,
    ) -> CR | CacheMissResponse | QueryStatusResponse:
        # Set user for access control during query execution. Some subclasses
        # (e.g. QueryRunnerWithHogQLContext) construct user-dependent state in
        # __init__; let them refresh it now that we know the real user. Only on an
        # actual change - re-running for the same user would needlessly rebuild that
        # state and drop a preloaded access-control snapshot.
        if user is not None:
            self.set_user(user)
        start_time = perf_counter()
        cache_key = self.planned_cache_key if self.planned_cache_key is not None else self.get_cache_key()
        self._phase = RunPhase(name="prepare")
        self._timings_before_run: dict[str, float] = self.timings.to_dict()
        # Resolve per-call state before observability so SLO + analytics agree on the values.
        self.query_id = query_id or self.query_id
        self._cache_age_override = cache_age_seconds

        # Some queries read live, mutable state that must never be served stale — e.g. HogQL against
        # system.information_schema.*, which mirrors data-catalog approval/certification status, so a
        # cached row keeps reporting the pre-change value after a catalog write. Such runners force a
        # blocking recompute here so every entry point (SQL editor, insights, PostHog AI, MCP) sees the
        # current state. Async-only and cache-only modes are left as requested — they explicitly opt
        # out of returning a fresh synchronous result.
        if (
            execution_mode not in (ExecutionMode.CALCULATE_ASYNC_ALWAYS, ExecutionMode.CACHE_ONLY_NEVER_CALCULATE)
            and self.requires_fresh_calculation()
        ):
            execution_mode = ExecutionMode.CALCULATE_BLOCKING_ALWAYS

        # capture_exceptions=False: we capture explicitly at the except boundary below, so benign
        # user-input query errors (USER_ERROR / cancelled / rate-limited) are returned to the user
        # as 4xx without also polluting error tracking with server-side exception noise.
        with posthoganalytics.new_context(capture_exceptions=False):
            query_type = getattr(self.query, "kind", "Other")
            distinct_id = str(user.distinct_id) if user else str(self.team.uuid)

            posthoganalytics.tag("cache_key", cache_key)
            posthoganalytics.tag("query_type", query_type)

            if insight_id:
                posthoganalytics.tag("insight_id", str(insight_id))
            if dashboard_id:
                posthoganalytics.tag("dashboard_id", str(dashboard_id))

            product_key: str | None = None
            if tags := getattr(self.query, "tags", None):
                if tags.name:
                    posthoganalytics.tag("query_name", tags.name)
                    tag_queries(name=tags.name)
                if tags.productKey:
                    product_key = tags.productKey
                    posthoganalytics.tag("product_key", product_key)
                    # Client-supplied: an unknown product must not fail the query.
                    if is_known_product_tag(product_key):
                        tag_queries(product=product_key)
                if tags.scene:
                    posthoganalytics.tag("scene", tags.scene)
                    tag_queries(scene=tags.scene)
                # Dropped, not truncated: truncating an overlong client value could alias it
                # onto a real preset's short id and attribute shapes to someone else's preset.
                if tags.presetId and len(tags.presetId) <= PRESET_ID_MAX_LENGTH:
                    posthoganalytics.tag("preset_id", tags.presetId)
                    tag_queries(preset_id=tags.presetId)

            tag_queries(execution_mode=execution_mode.value)
            tag_queries(cache_key=cache_key)

            slo_properties: dict[str, JsonValue] = {
                "query_type": query_type,
                "execution_mode": execution_mode.value,
            }
            if insight_id is not None:
                slo_properties["insight_id"] = insight_id
            if dashboard_id is not None:
                slo_properties["dashboard_id"] = dashboard_id
            if product_key is not None:
                slo_properties["product_key"] = product_key
            if cache_age_seconds is not None:
                # Makes the staleness override observable: override set + execution_path=cache_hit
                # + is_cache_stale=false means the shared force-refresh throttle (or an endpoint's
                # data freshness window) served cache instead of recomputing.
                slo_properties["cache_age_override"] = cache_age_seconds

            query_run = QueryRun(
                cache_key=cache_key,
                query_identity=self._query_identity,
                query=self._query_for_events,
                query_id=self.query_id,
                execution_mode=execution_mode,
                query_type=query_type,
                insight_id=insight_id,
                dashboard_id=dashboard_id,
                trigger=get_query_tag_value("trigger"),
                user=user,
                start_time=start_time,
                analytics_props=analytics_props,
            )
            with slo_operation(
                spec=SloSpec(
                    distinct_id=distinct_id,
                    area=SloArea.ANALYTIC_PLATFORM,
                    operation=SloOperation.QUERY_SERVICE,
                    team_id=self.team.id,
                    resource_id=self.query_id,
                    sample_rate=settings.QUERY_SERVICE_SLO_SAMPLE_RATE,
                ),
                properties=slo_properties,
            ) as slo:
                try:
                    # Abort early if the user doesn't have access to the query runner.
                    # We'll proceed as usual if there's no user connected to this request, or for an
                    # anonymous principal (SharedLinkUser) - the share link is its authorization.
                    # We're capturing the error for analytics purposes, but we reraise the same one
                    if user is not None and not user.is_anonymous:
                        try:
                            self.validate_query_runner_access(user)
                        except UserAccessControlError as error:
                            posthoganalytics.capture(
                                distinct_id=user.distinct_id,
                                event="query access control error",
                                properties={
                                    "query_runner": self.__class__.__name__,
                                    "query_id": self.query_id,
                                    "insight_id": insight_id,
                                    "dashboard_id": dashboard_id,
                                    "execution_mode": execution_mode.value,
                                    "query_type": query_type,
                                    "resource": error.resource,
                                    "required_level": error.required_level,
                                    "resource_id": error.resource_id,
                                    "cache_key": cache_key,
                                },
                            )

                            raise

                    cache_manager = QueryCache(
                        failure_cache=(
                            WarmingQueryFailureCache(cache_key)
                            if analytics_props is not None
                            and analytics_props.get("source") == EventSource.CACHE_WARMING
                            else QueryFailureCache(cache_key)
                        ),
                        team_id=self.team.pk,
                        cache_key=cache_key,
                        insight_id=insight_id,
                        dashboard_id=dashboard_id,
                        ttl=retention_ttl(
                            insight_id=insight_id,
                            dashboard_id=dashboard_id,
                            access_method=get_query_tag_value("access_method"),
                        ),
                    )
                    if not query_run.is_warming:
                        cache_manager.record_read()
                        self._record_runner_read()

                    if execution_mode == ExecutionMode.CALCULATE_ASYNC_ALWAYS:
                        # The forced dispatch skips the result cache, but not the breaker: the
                        # enqueued job runs under the async budget, so only failures that cover
                        # that budget forbid it.
                        self._raise_if_failure_fresh_for(cache_manager.open_failure(), BUDGET_EXTENDED, user)
                        # We should always kick off async calculation and disregard the cache.
                        # cache_hit is left unset on this path because the cache wasn't consulted.
                        slo.tag(execution_path="async_dispatched")
                        return QueryStatusResponse(
                            query_status=self.enqueue_async_calculation(
                                refresh_requested=True,
                                cache_manager=cache_manager,
                                user=user,
                                analytics_props=analytics_props,
                            )
                        )
                    elif execution_mode != ExecutionMode.CALCULATE_BLOCKING_ALWAYS:
                        # Let's look in the cache first
                        results = self.handle_cache_and_async_logic(
                            execution_mode=execution_mode,
                            cache_manager=cache_manager,
                            user=user,
                            analytics_props=analytics_props,
                        )
                        if results:
                            self._report_result_from_cache(results, query_run=query_run)
                            return results

                    # cache_hit is left unset on this path: either the caller passed
                    # CALCULATE_BLOCKING_ALWAYS (cache skipped) or the cache returned nothing.
                    slo.tag(execution_path="blocking", calculation_trigger=query_run.trigger)
                    fresh_response = self._execute_and_cache_blocking(query_run=query_run, cache_manager=cache_manager)
                    return fresh_response
                except Exception as exc:
                    self._report_query_failed(exc, query_run=query_run)
                    if getattr(exc, "served_from_query_failure_cache", False):
                        # ClickHouse was never touched; the original failure was already
                        # classified and captured when it happened.
                        slo.succeed(error_category="query_failure_cache")
                        raise
                    if getattr(exc, "served_from_query_single_flight", False):
                        # The leader ran the query, and it already classified and captured this failure.
                        slo.succeed(error_category="query_single_flight")
                        raise
                    # Don't pass execution_path here: whichever branch tag was set before the raise
                    # (cache_hit / cache_miss / blocking / async_dispatched) stays intact so
                    # dashboards can attribute errors to the path they happened in. Errors that fire
                    # before any branch tag is set leave execution_path unset, which is honest.
                    category, outcome = _classify_error_for_slo(exc)
                    if outcome == SloOutcome.SUCCESS:
                        slo.succeed(error_category=category.value)
                    else:
                        slo.fail(error_category=category.value)
                        # Capture only what classifies as a FAILURE outcome. User-input query errors
                        # (USER_ERROR / cancelled / rate-limited) classify as SUCCESS above and are
                        # deliberately not captured — they're returned to the user as 4xx. Note this
                        # gate is the SLO outcome, not a strict platform-vs-user split:
                        # QUERY_PERFORMANCE_ERROR is FAILURE (so captured) even though a minority of
                        # those are user-input limits — see _classify_error_for_slo.
                        if not captured_elsewhere(exc):
                            capture_exception(exc)
                    raise

    def _execute_and_cache_blocking(self, *, query_run: QueryRun, cache_manager: QueryCache) -> CR:
        # The single gate for all blocking execution, forced refreshes included: an open
        # breaker that covers this run's execution budget forbids touching ClickHouse.
        self._raise_if_breaker_forbids(cache_manager, query_run.user)

        flight: Optional[QuerySingleFlight] = None
        if self._joins_single_flight():
            flight = cache_manager.flight(budget_for_limit_context(self.limit_context), self.single_flight_variant())
            if flight.acquire():
                QUERY_SINGLE_FLIGHT_COUNTER.labels(action="leader").inc()
            else:
                self._phase = RunPhase(name="flight_wait")
                with self.timings.measure("flight_wait"):
                    wait = flight.wait()
                ran_alone_action = FOLLOWER_RAN_ALONE_ACTIONS.get(wait.outcome)
                if ran_alone_action is None:
                    return self._serve_flight_outcome(wait, cache_manager, query_run=query_run)
                # The flight cannot be read, or its leader held the lock past the follower wait, so this run goes
                # alone, as it does when acquire hits a storage error.
                self._raise_if_breaker_forbids(cache_manager, query_run.user)
                QUERY_SINGLE_FLIGHT_COUNTER.labels(action=ran_alone_action).inc()
                flight = None

        try:
            return self._calculate_and_cache_blocking(query_run=query_run, cache_manager=cache_manager, flight=flight)
        except Exception as exc:
            # Recorded before the release so the next request to take the lead sees this failure.
            self._record_breaker_failure(cache_manager, exc)
            if flight is not None:
                flight.fail(shareable_failure(exc))
            raise
        finally:
            if flight is not None:
                # Releases on every way out that published nothing, such as a result that was not stored.
                flight.release()

    def _joins_single_flight(self) -> bool:
        # A runner that requires a fresh calculation exists so a stored result is never served, which
        # rules out serving a leader's entry too. An export never stores its result, so its leader
        # would have nothing to hand a follower.
        return (
            not query_single_flight_skipped()
            and self._query_single_flight_enabled
            and not self.requires_fresh_calculation()
            and self.limit_context != LimitContext.EXPORT
        )

    def _raise_if_breaker_forbids(self, cache_manager: QueryCache, user: Optional[User]) -> None:
        self._raise_if_failure_fresh_for(
            cache_manager.open_failure(), budget_for_limit_context(self.limit_context), user
        )

    def _record_breaker_failure(self, cache_manager: QueryCache, exc: Exception) -> None:
        # Transient error classes classify to None and are never recorded.
        failure_kind = classify_failure(exc, self.team.pk)
        if failure_kind is not None:
            cache_manager.record_failure(
                failure_kind,
                str(exc),
                budget=budget_for_limit_context(self.limit_context),
                cache_key=getattr(exc, "cache_key", None),
                query_scan=getattr(exc, "query_scan", None),
            )

    def _serve_flight_outcome(self, wait: FlightWait, cache_manager: QueryCache, *, query_run: QueryRun) -> CR:
        """Serve the entry the leader published, or fail the way it failed."""
        if wait.outcome == "done":
            # Only the entry the leader published. Identity is settled by last_refresh, so the
            # read ignores the request's freshness window: an entry a moment old is still the
            # answer, whatever cache age was requested.
            served = self.handle_cache_and_async_logic(
                execution_mode=ExecutionMode.CACHE_ONLY_NEVER_CALCULATE,
                cache_manager=cache_manager,
                user=query_run.user,
                analytics_props=query_run.analytics_props,
            )
            if (
                isinstance(served, self.cached_response_type)
                and last_refresh_from_cached_result(served) == wait.last_refresh
            ):
                QUERY_SINGLE_FLIGHT_COUNTER.labels(action="follower_served_cache").inc()
                self._report_result_from_cache(served, query_run=query_run, execution_path="single_flight_follower")
                return served
        if wait.outcome == "failed" and wait.failure is not None:
            error = rebuild_shared_failure(wait.failure)
            if error is not None:
                QUERY_SINGLE_FLIGHT_COUNTER.labels(action="follower_failed_with_leader").inc()
                raise error
        if wait.outcome == "done" and self._cached_read_denied_scopes:
            # The leader's entry exists but this follower may not read what it was computed from.
            QUERY_SINGLE_FLIGHT_COUNTER.labels(action="follower_denied_cached_read").inc()
            denied = self._cached_read_denied_scopes
            raise TableAccessDeniedError(denied_table_name(denied))
        # The leader failed in a way that cannot be shared, died, held its lock past the limit, or its entry is gone.
        QUERY_SINGLE_FLIGHT_COUNTER.labels(action=f"follower_unresolved_{wait.outcome}").inc()
        raise QueryRanConcurrently()

    def _report_result_from_cache(
        self, results: CR | CacheMissResponse, *, query_run: QueryRun, execution_path: str = "cache_hit"
    ) -> None:
        cache_tracking_props: dict[str, Any] = {}
        # The numbers describe the fresh run that filled the cache, not this hit. Read before serving,
        # which can take the field off the response.
        cached_query_scan = getattr(results, "query_scan", None)
        if isinstance(results, self.cached_response_type):
            if not query_run.is_warming and results.query_metadata:
                log_event_usage_from_query_metadata(
                    results.query_metadata,
                    team_id=self.team.id,
                    user_id=query_run.user.id if query_run.user else None,
                    log_properties=self._property_usage_tracking_enabled,
                    source=resolve_usage_source(query_run.analytics_props, get_query_tag_value("source")),
                )

            last_refresh = last_refresh_from_cached_result(results)
            cache_tracking_props = {
                "is_cache_stale": self._is_cached_result_stale(results),
                "calculation_trigger": results.calculation_trigger,
                "cache_age_seconds": round((datetime.now(UTC) - last_refresh).total_seconds(), 2)
                if last_refresh
                else None,
                "last_refresh": last_refresh.isoformat() if last_refresh else None,
            }
            tag_current_slo(execution_path=execution_path, cache_hit=True, **cache_tracking_props)
            cache_tracking_props.update(self._cached_computed_run or {})
            self._serve_query_scan(results, query_run.user)
        else:
            tag_current_slo(execution_path="cache_miss", cache_hit=False)

        phase_times = compute_phase_times(self.timings.to_dict(), before=self._timings_before_run)
        query_executed_props = {
            **query_run.event_properties(self.modifiers),
            **self._runner_event_properties(),
            "cache_hit": isinstance(results, self.cached_response_type),
            "cache_age_override": self._cache_age_override,
            "execution_path": execution_path if isinstance(results, self.cached_response_type) else "cache_miss",
            **self._staleness_event_properties(),
            "response_time_ms": query_run.elapsed_ms(),
            "clickhouse_rows_read": cached_query_scan.rows_read if cached_query_scan else None,
            "clickhouse_duration_ms": cached_query_scan.duration_ms if cached_query_scan else None,
            "clickhouse_workload": None,
            "clickhouse_query_count": None,
            "warehouse_tables_referenced": None,
            "saved_queries_referenced": None,
            "direct_connection_source_ids": None,
            **cache_tracking_props,
            **phase_times,
        }
        report_user_or_team_action(
            "query executed",
            query_executed_props,
            user=query_run.user,
            team=self.team,
            organization=self.team.organization,
            analytics_props=query_run.analytics_props,
        )

    def _report_query_failed(self, error: Exception, *, query_run: QueryRun) -> None:
        """Send `query execution failed` for a run that raised, with the same identity and ids as
        `query executed`, so a run that got a cache key leaves exactly one of the two events. Never raises and
        never touches the error: the caller re-raises what it caught.
        """
        try:
            phase = self._phase
            stats = phase.stats
            # The breaker and the read budget turn the run away on purpose, before ClickHouse runs it.
            refused = getattr(error, "served_from_query_failure_cache", False) or isinstance(
                error, APIQueriesBudgetExceeded
            )
            query_failed_props = {
                **query_run.event_properties(self.modifiers),
                **self._runner_event_properties(),
                "calculation_trigger": query_run.trigger,
                "failed_in": phase.name,
                "outcome": "refused" if refused else "failed",
                "error_category": _classify_error_for_slo(error)[0].value,
                "error_type": clickhouse_error_type(error),
                "failed_after_ms": query_run.elapsed_ms(),
                "query_duration_ms": phase.query_duration_ms,
                "clickhouse_rows_read": stats.rows_read if stats else None,
                "clickhouse_duration_ms": round(stats.duration_ms) if stats else None,
                "clickhouse_workload": stats.workload() if stats else None,
                "clickhouse_query_count": stats.query_count if stats else None,
                **compute_phase_times(self.timings.to_dict(), before=self._timings_before_run),
            }
            report_user_or_team_action(
                "query execution failed",
                query_failed_props,
                user=query_run.user,
                team=self.team,
                organization=self.team.organization,
                analytics_props=query_run.analytics_props,
            )
        except Exception as report_error:
            with suppress(Exception):
                capture_exception(report_error, {"team_id": self.team.pk, "context": "query_execution_failed_event"})

    def _calculate_and_cache_blocking(
        self, *, query_run: QueryRun, cache_manager: QueryCache, flight: Optional[QuerySingleFlight] = None
    ) -> CR:
        CachedResponse: type[CR] = self.cached_response_type

        last_refresh = datetime.now(UTC)

        # Avoid affecting cache key
        # Add user based modifiers here, primarily for user specific feature flagging
        if query_run.user:
            self.modifiers = create_default_modifiers_for_user(query_run.user, self.team, self.modifiers)
            self.modifiers.useMaterializedViews = True

        query_scan_flag = get_query_scan_flag(self.team)

        # Capture data warehouse sync warnings from every HogQL execution that contributes to this
        # response. Nested calls (one runner invoking another) see the parent's accumulator via
        # ContextVar and contribute to it; the outermost scope is the one that attaches and resets.
        with (
            accumulator_scope() as warnings_accumulator,
            read_posthog_table_scopes() as read_scopes,
            query_stats_scope(retain_ast=query_scan_flag is not None) as query_stats,
        ):
            if flight is not None:
                query_stats.query_start_listeners.append(flight.mark_querying)
            survey_query_metric_labels = get_survey_query_metric_labels(self.query)
            query_start = perf_counter()

            def previous_entry() -> Optional[dict[str, Any]]:
                with self.timings.measure("previous_cache_entry"):
                    entry = cache_manager.lookup().entry
                    return entry.as_full_response() if entry else None

            self._prepare_blocking_calculation(dashboard_id=query_run.dashboard_id, previous_entry=previous_entry)
            self._phase = RunPhase(name="rate_limiters", stats=query_stats)
            try:
                query_result, query_duration_ms = self._call_with_rate_limits(dashboard_id=query_run.dashboard_id)
                QUERY_EXECUTION_TOTAL.labels(
                    query_type=query_run.query_type,
                    category="success",
                    error_type="none",
                    contains_user_hogql=_contains_user_hogql_label(),
                ).inc()
                if survey_query_metric_labels:
                    SURVEY_QUERY_EXECUTION_TOTAL.labels(
                        **survey_query_metric_labels, category="success", error_type="none"
                    ).inc()
            except Exception as e:
                QUERY_EXECUTION_TOTAL.labels(
                    query_type=query_run.query_type,
                    category=classify_query_error(e),
                    error_type=clickhouse_error_type(e),
                    contains_user_hogql=_contains_user_hogql_label(),
                ).inc()
                if survey_query_metric_labels:
                    SURVEY_QUERY_EXECUTION_TOTAL.labels(
                        **survey_query_metric_labels,
                        category=classify_query_error(e),
                        error_type=clickhouse_error_type(e),
                    ).inc()
                if (
                    query_scan_flag is not None
                    and classify_query_error(e) == QueryErrorCategory.QUERY_PERFORMANCE_ERROR
                ):
                    # Every retry of a query ClickHouse stops dies the same way, so this is the
                    # only run that can ever carry the advice to the person.
                    self._analyze_killed_run(
                        e,
                        flag=query_scan_flag,
                        stats=query_stats,
                        cache_key=query_run.cache_key,
                        insight_id=query_run.insight_id,
                        dashboard_id=query_run.dashboard_id,
                        user=query_run.user,
                    )
                raise
            finally:
                query_duration_seconds = perf_counter() - query_start
                QUERY_EXECUTION_DURATION.labels(query_type=query_run.query_type).observe(query_duration_seconds)
                if survey_query_metric_labels:
                    SURVEY_QUERY_EXECUTION_DURATION.labels(**survey_query_metric_labels).observe(query_duration_seconds)

            self._phase = RunPhase(name="finish", stats=query_stats, query_duration_ms=query_duration_ms)
            target_age = self.cache_target_age(last_refresh=last_refresh)
            fresh_response_dict: dict[str, Any] = {
                **query_result.model_dump(),
                "is_cached": False,
                "last_refresh": last_refresh,
                "next_allowed_client_refresh": last_refresh + self._refresh_frequency(),
                "cache_key": query_run.cache_key,
                "timezone": self.team.timezone,
                "cache_target_age": target_age,
            }

            try:
                query_metadata = extract_query_metadata(
                    query=self.query, team=self.team, include_properties=self._property_usage_tracking_enabled
                ).model_dump()
                fresh_response_dict["query_metadata"] = query_metadata

                # Don't log usage for warming queries
                if not query_run.is_warming:
                    log_event_usage_from_query_metadata(
                        query_metadata,
                        team_id=self.team.id,
                        user_id=query_run.user.id if query_run.user else None,
                        log_properties=self._property_usage_tracking_enabled,
                        source=resolve_usage_source(query_run.analytics_props, get_query_tag_value("source")),
                    )
            except Exception as e:
                # fail silently if we can't extract query metadata
                capture_exception(
                    e, {"query": self.query, "team_id": self.team.pk, "context": "query_metadata_extract"}
                )

            if query_run.trigger:
                fresh_response_dict["calculation_trigger"] = query_run.trigger

            # Attach accumulated warehouse sync warnings before caching, so cache hits replay them.
            # Guard against response classes that don't carry the field: every analytics response
            # inherits `warnings` from AnalyticsQueryResponseBase, and several standalone classes
            # add it explicitly — but a future response class that omits it would otherwise crash
            # pydantic validation on the extra key (and poison the cache, which store_result has
            # already written by the time CachedResponse(**dict) raises).
            if warnings_accumulator and "warnings" in CachedResponse.model_fields:
                # The accumulator is authoritative for sync warnings (it collects across every inner
                # execution), but the shared warnings field also carries other kinds — e.g. access
                # control warnings attached by HogQLQueryExecutor — which must survive the replace.
                other_warnings = [
                    w
                    for w in (fresh_response_dict.get("warnings") or [])
                    if (w.get("type") if isinstance(w, dict) else getattr(w, "type", None)) != "warehouse_sync"
                ]
                fresh_response_dict["warnings"] = [
                    w.model_dump() for w in warnings_accumulator.values()
                ] + other_warnings

            # Don't cache debug queries with errors and export queries
            errors: Optional[list[Any]] = fresh_response_dict.get("error", None)
            has_error = errors is not None and len(errors) > 0
            cacheable = not has_error and self.limit_context != LimitContext.EXPORT

            # Stored with the results, so a cache hit carries the numbers of the run that produced
            # them.
            scan_skip: QueryScanSkipReason | None = "flag_off"
            if query_scan_flag is not None:
                if not is_analyzable_principal(query_run.user):
                    # The summary describes the project's data volume, which a shared-link viewer
                    # reads from outside the project, so it stays off their response.
                    scan_skip = "no_principal"
                elif query_stats.query_count == 0:
                    # A warehouse query over a direct connection never reaches ClickHouse, so a
                    # summary would only report a run that read nothing in no time.
                    scan_skip = "no_clickhouse_query"
                else:
                    query_scan: dict[str, Any] = {
                        "rows_read": query_stats.rows_read,
                        "duration_ms": round(query_stats.duration_ms),
                    }
                    fresh_response_dict["query_scan"] = query_scan
                    scan_skip = maybe_trigger_query_scan(
                        flag=query_scan_flag,
                        stats=query_stats,
                        team_id=self.team.pk,
                        # Dashboard and tile overrides are already applied here, so the cache key
                        # is the right identity for the analysis.
                        cache_key=query_run.cache_key,
                        query=self.query,
                        trigger="fresh",
                        cacheable=cacheable,
                        insight_id=query_run.insight_id,
                        dashboard_id=query_run.dashboard_id,
                    )
                    if scan_skip in (None, "slot_exists"):
                        # Says only that there is an analysis to look up, never its state: the
                        # cached copy is not rewritten when the job finishes.
                        query_scan["analysis_requested"] = True

            # Built before the cache entry and the single-flight signal go out, so a response that fails
            # validation is a failed run that published nothing.
            response = CachedResponse(**fresh_response_dict)

            stored = False
            if cacheable:
                with self.timings.measure("cache_write"):
                    stored = cache_manager.store_result(
                        response=self._cache_entry(
                            self._with_read_scopes(fresh_response_dict, read_scopes),
                            computed_run=self._computed_run_record(query_duration_ms),
                        ),
                        # This would be a possible place to decide to not ever keep this cache warm
                        # Example: Not for super quickly calculated insights
                        # Set target_age to None in that case
                        target_age=target_age,
                    )
                if stored and flight is not None:
                    # Published as soon as the entry lands, so followers do not wait on this run's reporting.
                    flight.succeed(last_refresh)

            if not has_error:
                # Deliberately outside the cache-write condition above: a successful export or
                # debug run doesn't cache its result but must still close the failure breaker.
                cache_manager.clear_failure()

            # A fresh run of a query analyzed earlier still has a done slot, so this is
            # where its findings reach the recomputed response. Served before the event, so the
            # response time covers the same work as on a cache hit.
            self._serve_query_scan(response, query_run.user)
            notes_outcome = serve_warehouse_suggestions(
                self.team, response, query_run.user, query_stats.saved_query_ids, query_run.trigger
            )
            phase_times = compute_phase_times(self.timings.to_dict(), before=self._timings_before_run)
            query_executed_props = {
                **query_run.event_properties(self.modifiers),
                **self._runner_event_properties(),
                "cache_hit": False,
                "last_refresh": last_refresh.isoformat(),
                "cache_write_success": stored,
                "cache_age_override": getattr(self, "_cache_age_override", None),
                **self._staleness_event_properties(),
                "calculation_trigger": query_run.trigger,
                "response_time_ms": query_run.elapsed_ms(),
                "query_duration_ms": query_duration_ms,
                "has_error": has_error,
                "clickhouse_rows_read": query_stats.rows_read,
                "clickhouse_duration_ms": round(query_stats.duration_ms),
                "clickhouse_workload": query_stats.workload(),
                "clickhouse_query_count": query_stats.query_count,
                "warehouse_tables_referenced": sorted(query_stats.warehouse_table_ids),
                "saved_queries_referenced": sorted(query_stats.saved_query_ids),
                "direct_connection_source_ids": sorted(query_stats.direct_source_ids),
                "query_scan_triggered": scan_skip is None,
                "query_scan_skipped_reason": scan_skip,
                **notes_outcome.event_properties(),
                **self._query_executed_event_properties(),
                **phase_times,
            }
            report_user_or_team_action(
                "query executed",
                query_executed_props,
                user=query_run.user,
                team=self.team,
                organization=self.team.organization,
                analytics_props=query_run.analytics_props,
            )

            return response

    def _serve_query_scan(self, response: Any, user: Optional[User]) -> None:
        """Put the stored analysis on a response, or take the field off for a shared-link viewer, who
        must not see the project's data volume from the cache.
        """
        if is_analyzable_principal(user):
            hydrate_response_scan(self.team, response)
        elif getattr(response, "query_scan", None) is not None:
            response.query_scan = None

    def _analyze_killed_run(
        self,
        error: Exception,
        *,
        flag: QueryScanFlag,
        stats: Optional[QueryStats],
        cache_key: str,
        insight_id: Optional[int],
        dashboard_id: Optional[int],
        user: Optional[User],
    ) -> None:
        """Enqueue the analysis for a run ClickHouse stopped and put the summary on the exception. The
        error is re-raised unchanged; nothing here may replace it.
        """
        if not is_analyzable_principal(user):
            # Same gate as the fresh path: the summary must not ride out on an error body a
            # shared link renders.
            return
        if stats is None:
            # No stats scope was open, so nothing about the run was recorded to analyze.
            return
        try:
            skip = maybe_trigger_query_scan(
                flag=flag,
                stats=stats,
                team_id=self.team.pk,
                cache_key=cache_key,
                query=self.query,
                trigger="killed",
                # A killed run has no result to cache, so only the export exclusion applies.
                cacheable=self.limit_context != LimitContext.EXPORT,
                insight_id=insight_id,
                dashboard_id=dashboard_id,
                killed=True,
                error_type=clickhouse_error_type(error),
            )
            if flag.mode != QueryScanMode.SHOW or skip not in (None, "slot_exists"):
                # Under `log_only` the analysis runs and nobody sees it, and with no slot behind
                # this cache key the scan endpoint answers 404.
                return
            error.query_scan = {  # type: ignore[attr-defined]
                "rows_read": stats.rows_read,
                "duration_ms": round(stats.duration_ms),
                "killed": True,
                "analysis_requested": True,
            }
            error.cache_key = cache_key  # type: ignore[attr-defined]
        except Exception as scan_error:
            capture_exception(scan_error, {"team_id": self.team.pk, "context": "query_scan_killed_run"})

    def get_api_queries_concurrency_limit(self):
        """
        :return: None - no feature, 1,3,<other> for actual concurrency limit
        """

        # TODO - remove once no longer needed, as per https://posthog.slack.com/archives/C075D3C5HST/p1766275591753869
        if self.team.pk and self.team.pk == 117239:
            return 20  # Matches org-level limit

        if not settings.EE_AVAILABLE or not settings.API_QUERIES_ENABLED:
            return None

        from posthog.constants import AvailableFeature

        feature = self.team.organization.get_available_feature(AvailableFeature.API_QUERIES_CONCURRENCY)
        return feature.get("limit") if feature else None

    def _enforce_api_queries_budget(self) -> None:
        enforce_api_queries_budget(self.team, self.query)

    @abstractmethod
    def to_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        raise NotImplementedError()

    def to_actors_query(self, *args, **kwargs) -> ast.SelectQuery | ast.SelectSetQuery:
        # TODO: add support for selecting and filtering by breakdowns
        raise NotImplementedError()

    def to_hogql(self, **kwargs) -> str:
        with self.timings.measure("to_hogql"):
            return prepare_and_print_ast(
                self.to_query(),
                HogQLContext(
                    team_id=self.team.pk,
                    enable_select_queries=True,
                    timings=self.timings,
                    modifiers=self.modifiers,
                ),
                "hogql",
                **kwargs,
            )[0]

    def get_cache_payload(self) -> dict:
        # remove the tags key, these are used in the query log comment but shouldn't break caching
        # note: to_dict already strips custom_name from series (see schema_helpers.py)
        query = to_dict(self.query)
        query.pop("tags", None)
        for ignored_field in self.cache_key_ignored_fields:
            ignored_field.strip(query)
        # The resolved modifiers key the events route, so requested values that resolve the same share one entry.
        query = strip_events_route_modifiers(query, drop_empty=True)

        cache_modifiers = events_route_cache_modifiers(to_dict(self.modifiers), reads_events=self._reads_events_route())
        payload = {
            "query_runner": self.__class__.__name__,
            "query": query,
            "team_id": self.team.pk,
            "hogql_modifiers": cache_modifiers,
            "products_modifiers": self._products_modifiers_for_cache(),
            "limit_context": self._limit_context_aliased_for_cache,
            "timezone": self.team.timezone,
            "week_start_day": self.team.week_start_day or WeekStartDay.SUNDAY,
            "version": 2,
        }

        # Include property-level access control restrictions in the cache key so that
        # users with different property restrictions get separate cache entries.
        restricted = self._get_property_access_restrictions()
        if restricted:
            payload["restricted_properties"] = restricted
            # A cache hit skips masking. Bump this when masking expands to new tables or mirror columns
            # so restricted results cached before that change are invalidated.
            payload["property_access_control_version"] = 3

        # Vary the cache key by the events-retention floor: a cache hit returns before the printer applies the floor,
        # so without this a result cached pre-enforcement (or at a longer period) would keep surfacing events past
        # retention. Only set when enforced, so non-cohort teams' keys are unchanged.
        retention_months = events_retention_months_for_team(self.team, self.team.pk)
        if retention_months is not None:
            payload["events_retention_floor_months"] = retention_months

        return payload

    def get_query_identity(self) -> QueryIdentity:
        return self._query_identity_for(self.get_cache_payload(), self.get_cache_key_variant())

    def _query_identity_for(self, payload: dict, variant: str) -> QueryIdentity:
        """Split what the cache key hashes into the question and the answer, and hash each half. The
        question is the query without its modifiers, plus the team; the answer is every other payload
        key and the runner's cache key variant. Same serialization as the cache key, so a cache hit
        and a fresh run of one query produce the same pair."""
        question = {
            "query": {k: v for k, v in payload["query"].items() if k != "modifiers"},
            "team_id": payload["team_id"],
        }
        answer = {k: v for k, v in payload.items() if k not in ("query", "team_id")}
        if variant:
            answer["cache_key_variant"] = variant
        return QueryIdentity(
            query_hash=hashlib.sha256(to_json(question)).hexdigest()[:32],
            runtime_hash=hashlib.sha256(to_json(answer)).hexdigest()[:32],
        )

    def _products_modifiers_for_cache(self) -> dict:
        return team_configs_for_cache_key(self.team)

    def _get_property_access_restrictions(self) -> list[dict[str, str | int | None]] | None:
        """Returns sorted restricted property metadata for the current user, or None if unrestricted.

        The underlying ``get_restricted_properties_for_team`` memoizes per request,
        so rendering a dashboard with N insights issues one PropertyAccessControl
        lookup per (team, user) pair instead of N.
        """
        from products.access_control.backend.property_access_control import (
            get_restricted_properties_with_group_type_index_for_team,
        )

        restricted = get_restricted_properties_with_group_type_index_for_team(user=self.user, team=self.team)
        if not restricted:
            return None
        return [
            {
                "name": restriction.name,
                "property_type": restriction.property_type,
                "group_type_index": restriction.group_type_index,
            }
            for restriction in sort_restricted_properties(restricted)
        ]

    def get_cache_key(self) -> str:
        payload = self.get_cache_payload()
        variant = self.get_cache_key_variant()
        # Taken from what the key hashes, before the fresh path adds user modifiers, so a hit and a
        # fresh run agree, and the payload is built once per run.
        self._query_identity = self._query_identity_for(payload, variant)
        self._query_for_events = payload["query"]
        return f"{self._cache_key_for(payload)}{variant}"

    def plan_cache_key(self) -> str:
        """Build the cache key ahead of `run`, which then reuses it. Call it once the runner is fully configured:
        a filter or override applied afterwards would not reach the key."""
        self.planned_cache_key = self.get_cache_key()
        return self.planned_cache_key

    def get_cache_key_variant(self) -> str:
        """State outside the cache payload that changes this runner's results, as a key suffix.
        Override this rather than `get_cache_key`, so the state also reaches `runtime_hash`."""
        return ""

    def _cache_key_for(self, payload: dict) -> str:
        return generate_cache_key(self.team.pk, f"query_{bytes.decode(to_json(payload))}")

    def apply_series_custom_names(self, cached_response: CR) -> tuple[CR, bool]:
        """
        Apply custom_name values from the current query's series to a cached response.

        Since custom_name is excluded from cache keys (it's presentation metadata),
        cached responses may have stale custom_name values. This method patches
        the response with the current query's custom_name values.

        Returns:
            Tuple of (patched_response, was_modified) - was_modified is True if any
            custom_name values were actually changed.
        """
        custom_names = self._series_custom_names()
        if custom_names is None:
            return cached_response, False
        return self._apply_custom_names_by_order(cached_response, custom_names)

    def _fill_action_names(self, response: object) -> None:
        """Set `action_names` on a trends, stickiness or lifecycle response that lacks it.

        This runs on a fresh calculation and on a cache hit. A response cached before the runners returned
        `action_names` carries the names only on each row's `action`, which readers no longer use.
        """
        if not isinstance(
            response,
            TrendsQueryResponse
            | StickinessQueryResponse
            | LifecycleQueryResponse
            | CachedTrendsQueryResponse
            | CachedStickinessQueryResponse
            | CachedLifecycleQueryResponse,
        ):
            return
        if response.action_names is None:
            response.action_names = get_response_action_names(self.team, self.query.model_dump(mode="json"))

    def _apply_custom_names_by_order(self, cached_response: CR, custom_names: list[str | None]) -> tuple[CR, bool]:
        """
        Set the top-level `custom_name` of each result row to the name of the series at the row's `order`.

        Results have two structures:
        - Flat list of rows: trends series, stickiness series, lifecycle statuses, funnel steps without breakdown
        - Funnel steps with breakdown: list of lists [[step1, step2], [step1, step2], ...]
        """
        results = getattr(cached_response, "results", None)
        if not results or not isinstance(results, list):
            return cached_response, False

        rows = [row for group in results for row in group] if isinstance(results[0], list) else results

        was_modified = False
        for row in rows:
            if not isinstance(row, dict):
                continue
            order = row.get("order")
            if not isinstance(order, int) or not 0 <= order < len(custom_names):
                continue
            if row.get("custom_name") != custom_names[order]:
                row["custom_name"] = custom_names[order]
                was_modified = True

        return cached_response, was_modified

    def cache_target_age(self, last_refresh: Optional[datetime], lazy: bool = False) -> Optional[datetime]:
        if last_refresh is None:
            return None

        query_date_range = getattr(self, "query_date_range", None)
        interval = query_date_range.interval_name if query_date_range else "minute"
        mode = ThresholdMode.LAZY if lazy else ThresholdMode.DEFAULT
        return cache_target_age(interval, last_refresh=last_refresh, mode=mode)

    def validate_query_runner_access(self, user: User) -> bool:
        """
        Child query runners can override this to check if the user has access to the query runner
        by using the user_access_control.check_access_level_for_resource method

        It should return `True` if the user has access to the query runner, or raise a `UserAccessControlError` if they don't.

        Example:
        ```
        from products.access_control.backend.facade.user_access_control import UserAccessControl

        def validate_query_runner_access(self, user: User) -> bool:
            user_access_control = UserAccessControl(user=user, team=self.team)
            if not user_access_control.check_access_level_for_resource("revenue_analytics", "viewer"):
                raise UserAccessControlError("revenue_analytics", "viewer")
        ```

        Example using `assert_access_level_for_resource`:
        ```
        from products.access_control.backend.facade.user_access_control import UserAccessControl

        def validate_query_runner_access(self, user: User) -> bool:
            user_access_control = UserAccessControl(user=user, team=self.team)
            return user_access_control.assert_access_level_for_resource("revenue_analytics", "viewer")
        ```

        Args:
            user: The user to check access for

        Returns:
            `True` if the user has access to the query runner

        Raises:
            `UserAccessControlError` if the user does not have access to the query runner
        """
        return True

    @property
    def validation_context(self) -> QueryValidationContext[Q]:
        return QueryValidationContext(query=self.query, team=self.team, user=self.user, runner=self)

    def validators(self) -> Sequence[QueryValidationRule[Q]]:
        """Overridden by subclasses to add validation rules."""
        return ()

    def _is_stale_for_request(self, last_refresh: Optional[datetime], lazy: bool = False) -> bool:
        """Staleness decision for this request, honoring `_cache_age_override` when set.

        The override (shared force refresh, endpoint data freshness) replaces the runner's
        own staleness policy. It is applied here, at the call site, rather than inside the
        polymorphic `_is_stale`/`cache_target_age` hooks, so subclasses overriding those
        cannot silently weaken or tighten the requested window — and it governs this one
        staleness decision only, never the target age persisted on a cache write.
        """
        override = getattr(self, "_cache_age_override", None)
        if override is None:
            return self._is_stale(last_refresh, lazy=lazy)
        if last_refresh is None:
            return True
        return datetime.now(UTC) > last_refresh + timedelta(seconds=override)

    def _is_cached_result_stale(self, cached: GenericCachedQueryResponse, lazy: bool = False) -> bool:
        if self._is_transient_result(cached):
            return True
        return self._is_stale_for_request(last_refresh=last_refresh_from_cached_result(cached), lazy=lazy)

    def _is_transient_result(self, cached: GenericCachedQueryResponse) -> bool:
        # A transient result is still stored, so single-flight followers can read the leader's entry, but no
        # later request is served it as fresh.
        return False

    def _staleness_event_properties(self) -> dict[str, Any]:
        return {}

    def _runner_event_properties(self) -> dict[str, Any]:
        return {}

    def _record_runner_read(self) -> None:
        return None

    def _prepare_blocking_calculation(
        self, *, dashboard_id: Optional[int], previous_entry: Callable[[], Optional[dict[str, Any]]]
    ) -> None:
        """Runs before a blocking calculation that stores its result under this runner's cache key.

        A runner that recomputes only part of a result calls `previous_entry` to read the entry this
        calculation replaces, with any extra keys that `_cache_entry_with_freshness` stored in it.
        """

    def _query_executed_event_properties(self) -> dict[str, Any]:
        """Runner-specific properties for the `query executed` event of a run that computed its result."""
        return {}

    def _computed_run_event_properties(self) -> dict[str, Any]:
        """Properties of the run that computed a result, stored with it and repeated on the `query executed`
        event of each cache hit that serves it. Use the names the computing run's event gives them.
        """
        return {}

    def _computed_run_record(self, query_duration_ms: Optional[float]) -> Optional[dict[str, Any]]:
        properties = self._computed_run_event_properties()
        if not properties:
            return None
        # Not `query_duration_ms`, which on a cache hit would read as the duration of the hit itself.
        return {**properties, "computed_query_duration_ms": query_duration_ms}

    def _cache_entry(self, response: dict[str, Any], *, computed_run: Optional[dict[str, Any]]) -> dict[str, Any]:
        entry = self._cache_entry_with_freshness(response)
        return {**entry, CACHE_ENTRY_COMPUTED_RUN_KEY: computed_run} if computed_run else entry

    def _cache_entry_with_freshness(self, response: dict[str, Any]) -> dict[str, Any]:
        """Adds the runner's freshness decision to a cache entry before it is stored.

        A cache hit returns before the runner compiles its query, so the runner cannot work out
        freshness again on that request. A runner that decides freshness from the compiled query
        stores the decision under CACHE_ENTRY_FRESHNESS_KEY and reads it back on the hit.
        """
        return response

    @staticmethod
    def _with_read_scopes(response: dict[str, Any], read_scopes: Collection[str]) -> dict[str, Any]:
        # The old key keeps the product scopes, so a worker from before the rename still enforces them
        # during a rolling deploy or a rollback.
        product_scopes = sorted(scope for scope in read_scopes if not scope.startswith(SYSTEM_TABLE_READ_PREFIX))
        return {
            **response,
            CACHE_ENTRY_READ_SCOPES_KEY: sorted(read_scopes),
            LEGACY_CACHE_ENTRY_READ_SCOPES_KEY: product_scopes,
        }

    def _legacy_cache_entry_read_scopes(self, recorded: Collection[str] = ()) -> list[str]:
        """What an entry stored before system reads were recorded was computed from, judged from this query.

        Labelling it as reading nothing would let whoever publishes it, such as a notebook run, stamp
        it ungated for good. An unparseable query could read anything, so it is held to every gated resource.
        `recorded` holds the product scopes an entry under the old key stored. They cover reads the query
        text can't show, such as a warehouse lazy join to span data, so they stay on the entry.
        An unanalysable query may also have read any system table. Holding it to all of them only turns a
        hit into the recompute a fresh run would do, for a principal denied one.
        """
        inferred = legacy_result_read_scopes(self.query, self.team, inconclusive_system_reads=all_system_table_reads)
        return sorted(set(inferred) | set(recorded))

    def _denies_cached_read_scopes(self, read_scopes: Collection[str]) -> bool:
        """True when this run's principal may not read a `posthog.*` table the cached result was computed from."""
        return bool(self._denied_cached_read_scopes(read_scopes))

    def _denied_cached_read_scopes(self, read_scopes: Collection[str]) -> frozenset[str]:
        # `user` is typed Optional[User] but shared renders and service tokens pass other principals at runtime.
        user = cast("Optional[User | SyntheticUser | SharedLinkUser]", self.user)
        return frozenset(denied_read_scopes(self.team, user, self.user_access_control) & set(read_scopes))

    def _read_cache_entry_freshness(self, record: Any) -> None:
        """Restores the decision that `_cache_entry_with_freshness` stored, before the response is parsed."""

    def _is_stale(self, last_refresh: Optional[datetime], lazy: bool = False) -> bool:
        query_date_range = getattr(self, "query_date_range", None)
        date_to = query_date_range.date_to() if query_date_range else None
        interval = query_date_range.interval_name if query_date_range else "minute"
        mode = ThresholdMode.LAZY if lazy else ThresholdMode.DEFAULT
        return is_stale(self.team, date_to=date_to, interval=interval, last_refresh=last_refresh, mode=mode)

    def _refresh_frequency(self) -> timedelta:
        return timedelta(minutes=1)

    def single_flight_variant(self) -> str:
        """Separates single flights of runs that share a cache key but not their limits or results.
        Runners add any input that changes either without reaching the cache key."""
        # Each ClickHouse user has its own concurrency limit, and a leader that its user's limit
        # refuses or cancels leaves a follower from another user nothing to serve. The runner's own
        # user wins over the tagged one, as it does when the query executes.
        ch_user = self.ch_user.value if self.ch_user != ClickHouseUser.DEFAULT else get_query_tag_value("ch_user")
        return self.workload.value if ch_user is None else f"{self.workload.value}:ch_user={ch_user}"

    def requires_fresh_calculation(self) -> bool:
        """Runners whose results reflect live, mutable state that must never be served stale
        override this to force a blocking recompute, bypassing cached results. See
        `HogQLQueryRunner` for the `system.information_schema.*` (data-catalog) case."""
        return False

    def apply_variable_overrides(self, variable_overrides: list[HogQLVariable]):
        """Irreversibly update self.query with provided variable overrides."""
        if not hasattr(self.query, "variables") or not self.query.kind == "HogQLQuery" or len(variable_overrides) == 0:
            return

        assert isinstance(self.query, HogQLQuery)

        if not self.query.variables:
            return

        for variable in variable_overrides:
            if self.query.variables.get(variable.variableId):
                self.query.variables[variable.variableId] = variable

    def apply_pagination_cursor(self, cursor: str) -> None:
        """Apply an opaque cursor for paginating through results. Override in subclasses."""
        pass

    def _accepts_dashboard_compare_filter(self) -> bool:
        """Override to keep a dashboard-level compareFilter off displays that cannot render a comparison."""
        return True

    def apply_dashboard_filters(self, dashboard_filter: DashboardFilter):
        """Irreversibly update self.query with provided dashboard filters."""
        if not hasattr(self.query, "properties") or not hasattr(self.query, "dateRange"):
            capture_exception(
                NotImplementedError(
                    f"{self.query.__class__.__name__} does not support dashboard filters out of the box"
                )
            )
            return

        series = getattr(self.query, "series", None)
        series_nodes = series if isinstance(series, list) else []
        has_data_warehouse_series = has_data_warehouse_node(series_nodes)

        dashboard_breakdown_filter = dashboard_filter.breakdown_filter

        should_ignore_dashboard_breakdown = not hasattr(self.query, "breakdownFilter") or (
            isinstance(self.query, TrendsQuery)
            and has_data_warehouse_series
            and (
                has_multi_breakdown(dashboard_breakdown_filter)
                or (
                    has_single_breakdown(dashboard_breakdown_filter)
                    and dashboard_breakdown_filter is not None
                    and dashboard_breakdown_filter.breakdown_type != BreakdownType.DATA_WAREHOUSE
                )
            )
        )

        applies_dashboard_properties = every_warehouse_series_reads_flag_calls(series_nodes)

        if dashboard_filter.properties and applies_dashboard_properties:
            if self.query.properties and has_any_property_filters(self.query.properties):
                # Check if query expects only a list (e.g. WebOverviewQuery) vs union with PropertyGroupFilter
                properties_field = self.query.__class__.model_fields.get("properties")
                expects_only_list = properties_field and get_origin(properties_field.annotation) is list

                if expects_only_list and isinstance(self.query.properties, list):
                    # Concatenate lists to avoid TypeError when query does: properties + other_list
                    self.query.properties = list(self.query.properties) + list(dashboard_filter.properties)
                else:
                    # Wrap in PropertyGroupFilter with AND
                    self.query.properties = PropertyGroupFilter(
                        type=FilterLogicalOperator.AND_,
                        values=[
                            (
                                PropertyGroupFilterValue(type=FilterLogicalOperator.AND_, values=self.query.properties)
                                if isinstance(self.query.properties, list)
                                else PropertyGroupFilterValue(**self.query.properties.model_dump())
                            ),
                            PropertyGroupFilterValue(
                                type=FilterLogicalOperator.AND_, values=dashboard_filter.properties
                            ),
                        ],
                    )
            else:
                self.query.properties = list(dashboard_filter.properties)
        if dashboard_filter.date_from or dashboard_filter.date_to:
            if self.query.dateRange is None:
                self.query.dateRange = DateRange()
            date_range = self.query.dateRange
            assert date_range is not None
            date_range.date_from = dashboard_filter.date_from
            date_range.date_to = dashboard_filter.date_to

            if dashboard_filter.explicitDate is not None:
                date_range.explicitDate = dashboard_filter.explicitDate

        if dashboard_filter.breakdown_filter and not should_ignore_dashboard_breakdown:
            if hasattr(self.query, "breakdownFilter"):  # redundant, but required for mypy
                self.query.breakdownFilter = dashboard_filter.breakdown_filter

        # Interval and test-account overrides apply only to query types that carry the field.
        # Types without it (retention, paths) are silently skipped rather than mutated.
        if dashboard_filter.interval is not None and hasattr(self.query, "interval"):
            self.query.interval = dashboard_filter.interval

        if dashboard_filter.filterTestAccounts is not None and hasattr(self.query, "filterTestAccounts"):
            self.query.filterTestAccounts = dashboard_filter.filterTestAccounts

        if (
            dashboard_filter.compareFilter is not None
            and hasattr(self.query, "compareFilter")
            and self._accepts_dashboard_compare_filter()
        ):
            self.query.compareFilter = dashboard_filter.compareFilter

        if (
            hasattr(self.query, "compareFilter")
            and self.query.compareFilter is not None
            and self.query.compareFilter.compare
            and self.query.dateRange is not None
            and self.query.dateRange.date_from == "all"
        ):
            # "All time" has no earlier period to compare against, so no query kind should run a
            # previous-period comparison once the resolved range is "all" - regardless of whether
            # `compare` was already set before this call or just arrived via `dashboard_filter`.
            self.query.compareFilter = self.query.compareFilter.model_copy(update={"compare": False})

        self.__post_init__()


# Type constraint for analytics query responses
class AnalyticsQueryResponseProtocol(Protocol):
    timings: Optional[list[QueryTiming]]


AR = TypeVar("AR", bound=AnalyticsQueryResponseProtocol)


class AnalyticsQueryRunner(QueryRunner, Generic[AR]):
    """
    QueryRunner subclass that constrains the response type to AnalyticsQueryResponseBase.
    When subclassing this, give it a single generic argument of the Response type
    e.g. class TeamTaxonomyQueryRunner(TaxonomyCacheMixin, AnalyticsQueryRunner[TeamTaxonomyQueryResponse]):
    """

    _user_access_control: Optional[UserAccessControl] = None

    def calculate(self) -> AR:
        response = super().calculate()
        if not self.modifiers.timings:
            response.timings = None
        return response

    def _on_user_changed(self) -> None:
        super()._on_user_changed()
        if (
            self._user_access_control is not None
            and isinstance(self.user, User)
            and self._user_access_control.user.pk == self.user.pk
        ):
            return
        self._user_access_control = None

    @property
    def user_access_control(self) -> Optional[UserAccessControl]:
        """Access-control snapshot for the cache fingerprint. Built lazily - the fingerprint runs
        before any database exists, which a cache hit never reaches. None if the principal is not a
        real User (service tokens and shared-link viewers have no RBAC)."""
        user = self.user
        if not isinstance(user, User):
            return None
        if self._user_access_control is None:
            self._user_access_control = UserAccessControl(user=user, team=self.team)
        return self._user_access_control

    @property
    def _bypassed_access_scopes(self) -> frozenset[str]:
        """Scopes whose access control the principal skips. Service tokens and shared-link viewers bypass
        warehouse access control (see Database.create_for); real users and userless runs bypass nothing."""
        # `user` is typed Optional[User] but shared renders and service tokens pass other principals at runtime.
        user = cast("Optional[User | SyntheticUser | SharedLinkUser]", self.user)
        if user is None or isinstance(user, User):
            return frozenset()
        return WAREHOUSE_ACCESS_SCOPES

    def get_cache_payload(self) -> dict:
        payload = super().get_cache_payload()

        # Partition only by the access-controlled tables this query reads that the user is restricted
        # from - so queries on events, persons and other non-access-controlled tables share one cache
        # entry (incl. userless cache warming).
        queried_resources = queried_access_controlled_resources(
            self.query, self.team, bypassed_scopes=self._bypassed_access_scopes, modifiers=self.modifiers
        )

        # A scoped key and a session of the same user share every RBAC input, so without this a key
        # lacking `tracing:read` can hit an entry that a session filled with rows it would hide.
        credential_denied = current_credential_denied_scopes()
        if queried_resources is not None:
            credential_denied = credential_denied & queried_resources
        if credential_denied:
            payload["credential_denied_resources"] = sorted(credential_denied)

        if isinstance(self.user, User) and not self.team.organization.is_feature_available(
            AvailableFeature.ACCESS_CONTROL
        ):
            # Default-denied resources still distinguish privileged users when configurable access control is unavailable.
            resources = queried_resources if queried_resources is not None else set(API_SCOPE_OBJECTS)
            queried_resources = {
                resource for resource in resources if default_access_level(cast(APIScopeObject, resource)) == "none"
            }

        # Product tables leave the catalog for a member without that product, and a query can reach them in
        # ways the table scan above can't see, so a member's missing product access is always in the key.
        # Only access control can deny a product. The check reuses the rules this runner loads for its key.
        if isinstance(self.user, User) and self.team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
            readable_products = readable_product_resources(
                user_id=self.user.pk, team_id=self.team.pk, user_access_control=self.user_access_control
            )
            if denied_products := sorted(set(PRODUCT_RESOURCE_TABLES) - readable_products):
                payload["restricted_product_resources"] = denied_products

        # Reads no access-controlled table -> skip the access-control preload
        if queried_resources == set():
            return payload

        restricted_objects = self._get_object_access_restrictions(queried_resources)
        allowlisted_objects = self._get_object_access_allowlist(queried_resources)
        restricted_resources = self._get_resource_access_restrictions(queried_resources)
        if restricted_objects:
            payload["restricted_objects"] = restricted_objects
        if allowlisted_objects:
            payload["allowlisted_objects"] = allowlisted_objects
        if restricted_resources:
            payload["restricted_resources"] = restricted_resources
        if (restricted_objects or allowlisted_objects or restricted_resources) and (
            user_access_control := self.user_access_control
        ):
            # Access-control filtering exempts objects the user created (see build_access_control_guard),
            # including when the resource is denied without any object-level rules. Partition by principal
            # whenever access control narrows the query.
            payload["restricted_for_user"] = user_access_control.user.pk

        return payload

    def _get_object_access_restrictions(self, queried_resources: Optional[set[str]]) -> dict[str, list[str]] | None:
        """Per-resource object IDs the user is denied, scoped to the resources this query reads.
        None for admins / no restrictions."""
        user_access_control = self.user_access_control
        if user_access_control is None:
            return None
        blocked = user_access_control.blocked_resource_ids_by_scope
        if queried_resources is not None:
            blocked = {resource: ids for resource, ids in blocked.items() if resource in queried_resources}
        if not blocked:
            return None
        return {resource: sorted(ids) for resource, ids in sorted(blocked.items())}

    def _get_object_access_allowlist(self, queried_resources: Optional[set[str]]) -> dict[str, list[str]] | None:
        """Per-resource object IDs that are the only ones readable, scoped to the resources this query
        reads. Distinct from the deny set: two users can be denied nothing yet be narrowed to
        different grants, which would otherwise collide on one cache entry."""
        user_access_control = self.user_access_control
        if user_access_control is None:
            return None
        allowlisted = user_access_control.allowlisted_resource_ids_by_scope
        if queried_resources is not None:
            allowlisted = {resource: ids for resource, ids in allowlisted.items() if resource in queried_resources}
        if not allowlisted:
            return None
        return {resource: sorted(ids) for resource, ids in sorted(allowlisted.items())}

    def _get_resource_access_restrictions(self, queried_resources: Optional[set[str]]) -> list[str] | None:
        """Resources the user has no resource-level access to, scoped to the resources this query reads."""
        # user is typed Optional[User] but runtime also passes SyntheticUser (project secret keys)
        # and SharedLinkUser (shared renders); broaden for isinstance.
        user = cast("Optional[User | SyntheticUser | SharedLinkUser]", self.user)

        # Userless runs fail closed on every access-controlled table except the `posthog.*` product
        # tables, which they read. Keying those scopes as restricted would hand a userless warm's rows to
        # a denied member or shared link, whose key lists the same scopes.
        if user is None:
            if queried_resources is None:
                return ["*"]
            return sorted(queried_resources - set(access_controlled_posthog_tables().values())) or None

        # Non-real principals (service tokens, shared-link viewers) are scope-gated on system tables;
        # partition on the readable scopes so a narrower token can't be served a broader principal's
        # cached result. `queried_resources` already leaves out the scopes they bypass.
        if not isinstance(user, User):
            if queried_resources is None:
                queried_resources = set(API_SCOPE_OBJECTS)
            restricted = queried_resources - user.readable_system_table_access_scopes()
            return sorted(restricted) or None

        user_access_control = self.user_access_control
        if user_access_control is None:
            return None
        if queried_resources is None:
            queried_resources = set(API_SCOPE_OBJECTS)
        # has_resource_access resolves RESOURCE_INHERITANCE_MAP (same predicate the schema filter uses),
        # so a deny on a parent (e.g. customer_analytics) still partitions a child-scoped table (account).
        # Intersecting the raw blocked_resources list would miss inherited denies and leak the cache.
        return (
            sorted(s for s in queried_resources if not user_access_control.has_resource_access(cast(APIScopeObject, s)))
            or None
        )


class QueryRunnerWithHogQLContext(AnalyticsQueryRunner[AR]):
    database: Database
    hogql_context: HogQLContext

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # We create a new context here because we need to access the database
        # below in the to_query method and creating a database is pretty heavy
        # so we'll reuse this database for the query once it eventually runs.
        # The database / context are built with the user known at construction
        # time; if the user changes later (e.g. via run(user=...)), _on_user_changed()
        # rebuilds them so property-level access control sees the right user.
        self._build_hogql_context_for_user(self.user)

    def _build_hogql_context_for_user(self, user: Optional[User]) -> None:
        self.database = Database.create_for(team=self.team, user=user, trigger="runner_context")
        self.hogql_context = HogQLContext(team_id=self.team.pk, database=self.database, user=user)

    def _on_user_changed(self) -> None:
        if self.hogql_context.user is self.user:
            return
        super()._on_user_changed()
        self._build_hogql_context_for_user(self.user)

    @property
    def user_access_control(self) -> Optional[UserAccessControl]:
        # Reuse the instance create_for already preloaded on the database, so the cache fingerprint
        # and schema filtering resolve access from the same rows.
        return self.database.user_access_control


### START OF BACKWARDS COMPATIBILITY CODE

# In May 2024 we've switched from a single shared `CachedQueryResponse` to a `Cached*QueryResponse` being defined
# for each runnable query kind, so we won't be creating new `CachedQueryResponse`s. Unfortunately, as of May 2024,
# we're pickling cached query responses instead of e.g. serializing to JSON, so we have to unpickle them later.
# Because of that, we need `CachedQueryResponse` to still be defined here till the end of May 2024 - otherwise
# we wouldn't be able to unpickle and therefore use cached results from before this change was merged.

DataT = TypeVar("DataT")


class QueryResponse(BaseModel, Generic[DataT]):
    model_config = ConfigDict(
        extra="forbid",
    )
    results: DataT
    timings: Optional[list[QueryTiming]] = None
    types: Optional[list[Union[tuple[str, str], str]]] = None
    columns: Optional[list[str]] = None
    error: Optional[str] = None
    hogql: Optional[str] = None
    hasMore: Optional[bool] = None
    limit: Optional[int] = None
    offset: Optional[int] = None
    samplingRate: Optional[SamplingRate] = None
    modifiers: Optional[HogQLQueryModifiers] = None


class CachedQueryResponse(QueryResponse):
    model_config = ConfigDict(
        extra="forbid",
    )
    is_cached: bool
    last_refresh: str
    next_allowed_client_refresh: str
    cache_key: str
    timezone: str


### END OF BACKWARDS COMPATIBILITY CODE
