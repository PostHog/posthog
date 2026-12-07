from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import Any, Optional, cast

from posthog.schema import (
    CachedHogQLQueryResponse,
    CacheMissResponse,
    DashboardFilter,
    DateRange,
    ExecutionTarget,
    HogQLFilters,
    HogQLPropertyFilter,
    HogQLQuery,
    HogQLQueryModifiers,
    HogQLQueryResponse,
    QueryStatusResponse,
)

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings, LimitContext
from posthog.hogql.database.schema.activity_log_visibility import activity_log_visibility_policy_version
from posthog.hogql.database.schema.app_metrics2 import APP_METRICS_HIDDEN_SOURCES
from posthog.hogql.direct_connection import (
    INVALID_CONNECTION_ID_ERROR,
    get_direct_connection_source,
    raw_query_uses_organization_grant,
    require_browser_session_for_organization_grant,
)
from posthog.hogql.direct_sql import get_adapter_for_source
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.filters import replace_filters
from posthog.hogql.metadata import get_table_names
from posthog.hogql.parser import CacheOrigin, parse_select
from posthog.hogql.placeholders import find_placeholders, replace_placeholders
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.resolver import resolve_types
from posthog.hogql.user_query_validator import validate_user_query
from posthog.hogql.variables import replace_variables
from posthog.hogql.visitor import clone_expr

from posthog import settings as app_settings
from posthog.caching.utils import ThresholdMode, staleness_threshold_map
from posthog.clickhouse.query_tagging import get_query_tag_value, is_api_key_access_method, tag_contains_user_hogql
from posthog.constants import AvailableFeature
from posthog.event_usage import AnalyticsProps
from posthog.hogql_queries.access_controlled_resources import (
    table_names_in,
    table_names_reached,
    warehouse_lookups_shared_with_caller,
)
from posthog.hogql_queries.paginators import OFFSET_NEEDS_DEFAULT_ROW_LIMIT_MESSAGE, HogQLHasMorePaginator
from posthog.hogql_queries.query_runner import CACHE_ENTRY_FRESHNESS_KEY, AnalyticsQueryRunner, ExecutionMode
from posthog.hogql_queries.sql_freshness.classifier import (
    SqlFreshness,
    classify,
    freshness_from_record,
    freshness_record,
)
from posthog.hogql_queries.sql_freshness.rules import FreshnessReason, Reject
from posthog.models import User
from posthog.models.activity_logging.retention import get_activity_log_lookback_restriction
from posthog.utils import relative_date_parse

from products.managed_warehouse.backend.facade import query_labels as managed_warehouse_query_labels
from products.managed_warehouse.backend.facade.query_execution import (
    execute_managed_trino_query,
    use_trino_canary,
    validate_managed_trino_query,
)
from products.warehouse_sources.backend.facade.types import ManagedWarehouseSQLMode

_INFORMATION_SCHEMA_PREFIX = "system.information_schema."
_ACTIVITY_LOGS_TABLE = "system.activity_logs"
_APP_METRICS_TABLES = frozenset({"app_metrics", "posthog.app_metrics"})
API_SQL_WINDOW_CACHE_AGE_FLAG = "api-sql-window-cache-age"

_range_freshness: ContextVar[bool] = ContextVar("hogql_range_freshness", default=False)

# A relative range is as fresh as the interval Trends would chart it at, by the range's length:
# up to an hour by minute (5 min), up to two days by hour (1 h), up to 90 days by day (6 h), longer by week (1 day).
_RANGE_FRESHNESS_INTERVALS: tuple[tuple[timedelta, str], ...] = (
    (timedelta(hours=1), "minute"),
    (timedelta(days=2), "hour"),
    (timedelta(days=90), "day"),
)


@contextmanager
def range_based_freshness() -> Iterator[None]:
    """HogQL runners built inside this block take their staleness from `filters.dateRange` when it is relative."""
    token = _range_freshness.set(True)
    try:
        yield
    finally:
        _range_freshness.reset(token)


class HogQLQueryRunner(AnalyticsQueryRunner[HogQLQueryResponse]):
    query: HogQLQuery
    cached_response: CachedHogQLQueryResponse
    settings: Optional[HogQLGlobalSettings]
    _sql_classification: SqlFreshness | Reject | None = None
    # p95 duration of a query service HogQL query is 2.78sec
    QUERY_SERVICE_MAX_EXECUTION_TIME = 10

    def __init__(
        self,
        *args,
        settings: Optional[HogQLGlobalSettings] = None,
        **kwargs,
    ):
        self.settings = settings or HogQLGlobalSettings()
        self._direct_connection_validated = False
        self._direct_engine: str | None = None
        self._managed_warehouse_sql_mode: ManagedWarehouseSQLMode | None = None
        self._raw_query_on_organization_grant = False
        self._trino_canary = False
        # Read at construction: the runner can be planned in one thread and run or read in another.
        self._range_freshness_requested = _range_freshness.get()
        super().__init__(*args, **kwargs)

    def _reads_events_route(self) -> bool:
        # A direct connection runs on another database, so the events route never applies to it.
        return not self.query.connectionId

    def cache_target_age(self, last_refresh: Optional[datetime], lazy: bool = False) -> Optional[datetime]:
        if last_refresh is None:
            return None
        freshness = self._sql_classification
        if freshness is not None and self._api_sql_freshness_enabled:
            expiry = super().cache_target_age(last_refresh, lazy=lazy)
            if isinstance(freshness, SqlFreshness) and expiry is not None:
                return max(expiry, freshness.fresh_until)
            return expiry
        return last_refresh + staleness_threshold_map[ThresholdMode.LAZY if lazy else ThresholdMode.DEFAULT]["day"]

    def range_target_age(self, last_refresh: datetime, lazy: bool = False) -> Optional[datetime]:
        """When the entry goes stale under the range rule. Kept out of `cache_target_age`, which is stored with the
        entry and read by callers that share its cache key without opting in."""
        if self.range_freshness_interval is None or self._api_sql_freshness_applies:
            return self.cache_target_age(last_refresh, lazy=lazy)
        mode = ThresholdMode.LAZY if lazy else ThresholdMode.DEFAULT
        return last_refresh + staleness_threshold_map[mode][self.range_freshness_interval]

    def _runner_event_properties(self) -> dict[str, Any]:
        if self.range_freshness_interval is None:
            return {}
        return {"range_freshness_interval": self.range_freshness_interval}

    @cached_property
    def range_freshness_interval(self) -> Optional[str]:
        """The interval whose staleness rule applies, when built under `range_based_freshness` with a relative range."""
        if not self._range_freshness_requested or self.query.filters is None or self.query.filters.dateRange is None:
            return None
        date_from, date_to = self.query.filters.dateRange.date_from, self.query.filters.dateRange.date_to
        if not date_from or not date_from.startswith("-") or (date_to and not date_to.startswith("-")):
            return None
        now = datetime.now(UTC)
        timezone_info = self.team.timezone_info
        try:
            start = relative_date_parse(date_from, timezone_info, now=now)
            end = relative_date_parse(date_to, timezone_info, now=now) if date_to else now
        except (ValueError, OverflowError):
            return None
        span = end - start
        return next((interval for limit, interval in _RANGE_FRESHNESS_INTERVALS if span <= limit), "week")

    @cached_property
    def _api_sql_freshness_enabled(self) -> bool:
        return (
            self._reads_events_route()
            and is_api_key_access_method(get_query_tag_value("access_method"))
            and self._team_flag_enabled_locally(API_SQL_WINDOW_CACHE_AGE_FLAG)
        )

    @property
    def _api_sql_freshness_applies(self) -> bool:
        return self._sql_classification is not None and self._api_sql_freshness_enabled

    def _is_stale(self, last_refresh: Optional[datetime], lazy: bool = False) -> bool:
        freshness = self._sql_classification
        if (
            self.range_freshness_interval is not None
            and last_refresh is not None
            and not self._api_sql_freshness_applies
        ):
            target_age = self.range_target_age(last_refresh, lazy=lazy)
            return target_age is None or datetime.now(UTC) > target_age
        default_stale = super()._is_stale(last_refresh, lazy=lazy)
        if isinstance(freshness, SqlFreshness) and last_refresh is not None and self._api_sql_freshness_enabled:
            return default_stale and datetime.now(UTC) > freshness.fresh_until
        return default_stale

    def _cache_entry_with_freshness(self, response: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(self._sql_classification, SqlFreshness):
            return response
        return {**response, CACHE_ENTRY_FRESHNESS_KEY: freshness_record(self._sql_classification)}

    def _read_cache_entry_freshness(self, record: Any) -> None:
        self._sql_classification = freshness_from_record(record)

    def _staleness_event_properties(self) -> dict[str, Any]:
        classification = self._sql_classification
        if (
            classification is None
            or getattr(self, "_cache_age_override", None) is not None
            or not self._api_sql_freshness_enabled
        ):
            return {}
        if isinstance(classification, Reject):
            return {"sql_cache_reason": classification.reason.value}
        return {f"sql_cache_{key}": value for key, value in freshness_record(classification).items()}

    def _classify_sql_freshness(self, query: ast.SelectQuery | ast.SelectSetQuery) -> SqlFreshness | Reject:
        if "events" not in {name.lower() for name in self._queried_table_names}:
            return Reject(reason=FreshnessReason.NO_EVENTS)
        try:
            placeholders = find_placeholders(parse_select(self.query.query))
            if (
                placeholders.has_filters
                or placeholders.placeholder_expressions
                or any(chain[:1] == ["variables"] for chain in placeholders.placeholder_fields)
            ):
                return Reject(reason=FreshnessReason.UNSUPPORTED_PLACEHOLDER)
            context = self.build_hogql_context(enable_select_queries=True, modifiers=self.modifiers)
            resolved = resolve_types(clone_expr(query), context, dialect="hogql")
        except Exception:
            return Reject(reason=FreshnessReason.UNPARSEABLE)
        return classify(
            resolved,
            now=datetime.now(UTC),
            timezone=UTC if self.modifiers.convertToProjectTimezone is False else self.team.timezone_info,
        )

    def _validate_direct_connection(self, *, user: Optional[User] = None, force: bool = False) -> None:
        if not force and self._direct_connection_validated:
            return
        if self.query.executionTarget == ExecutionTarget.MANAGED_TRINO:
            validate_managed_trino_query(self.query, self.team, user if user is not None else self.user)
        managed_warehouse_sql_mode: ManagedWarehouseSQLMode | None = None
        direct_engine: str | None = None
        raw_query_on_organization_grant = False
        if self.query.connectionId:
            source = get_direct_connection_source(
                self.team,
                self.query.connectionId,
                user=user if user is not None else self.user,
            )
            if source is None:
                raise ExposedHogQLError(INVALID_CONNECTION_ID_ERROR)
            direct_engine = source.direct_engine
            if source.has_managed_warehouse_prefix:
                managed_warehouse_sql_mode = source.managed_warehouse_sql_mode
                if managed_warehouse_sql_mode == ManagedWarehouseSQLMode.UNAVAILABLE:
                    raise ExposedHogQLError(INVALID_CONNECTION_ID_ERROR)
                if managed_warehouse_sql_mode == ManagedWarehouseSQLMode.BUILT_IN:
                    adapter = get_adapter_for_source(source, team=self.team)
                    direct_engine = adapter.engine if adapter is not None else None
                raw_query_on_organization_grant = bool(self.query.sendRawQuery) and raw_query_uses_organization_grant(
                    source
                )
                if raw_query_on_organization_grant:
                    require_browser_session_for_organization_grant()
        self._managed_warehouse_sql_mode = managed_warehouse_sql_mode
        self._raw_query_on_organization_grant = raw_query_on_organization_grant
        self._direct_engine = direct_engine
        self._trino_canary = self._decide_trino_canary(user if user is not None else self.user)
        self._direct_connection_validated = True

    def _decide_trino_canary(self, user: Optional[User]) -> bool:
        """Decide the Trino lane once per validation. The cache key and the connection both read the result, so
        a flag change between the two steps cannot store a result under the key of the other lane."""
        runs_on_managed_trino = self.query.executionTarget == ExecutionTarget.MANAGED_TRINO or (
            self._managed_warehouse_sql_mode == ManagedWarehouseSQLMode.BUILT_IN and self._direct_engine == "trino"
        )
        return (
            runs_on_managed_trino
            and user is not None
            and use_trino_canary(user.distinct_id, str(self.team.organization_id), limit_context=self.limit_context)
        )

    def get_cache_payload(self) -> dict:
        self._validate_direct_connection()
        # The permission fingerprint and the saved-view walk below read the same view definitions.
        with warehouse_lookups_shared_with_caller():
            payload = super().get_cache_payload()
            _ = self._table_names_reached
        if self._managed_warehouse_sql_mode == ManagedWarehouseSQLMode.BUILT_IN:
            payload["managed_warehouse_sql_mode"] = self._managed_warehouse_sql_mode.value
            if self._direct_engine == "trino":
                payload["managed_warehouse_engine"] = "trino"
        if self._modifiers_override_provided and self.query.modifiers is not None:
            # Old workers preferred query modifiers while new workers prefer the constructor override.
            # Keep their cached results apart during a rolling deploy.
            payload["hogql_modifier_precedence"] = "runner"

        # Both activity-log guards print into the query, so a cache lookup returns before either runs.
        # `requires_fresh_calculation` below keeps a stored result from being served in every mode that may
        # calculate. CACHE_ONLY_NEVER_CALCULATE is the mode it cannot reach: that one returns a stored
        # result however stale it is, so the key carries what the guards depend on.
        if _ACTIVITY_LOGS_TABLE in self._queried_table_names:
            # Nothing else in the key tracks the visibility rules. Varying on their fingerprint means a
            # result stored under the previous rules stops being served once they change.
            payload["activity_log_visibility_policy"] = activity_log_visibility_policy_version()

            # The retention floor moves with the clock, so a result stored inside the window would outlive
            # it. Bucketing by the hour bounds a cache-only read to rows at most an hour past the floor,
            # rather than for as long as the entry lives, and a downgrade moves the floor by days, so this
            # covers a plan change too.
            floor = get_activity_log_lookback_restriction(self.team.organization)
            if floor is not None:
                payload["activity_log_retention_floor_hour"] = floor.strftime("%Y-%m-%dT%H")

        # A result stored before `app_metrics` hid a source still holds that source's rows, and a cache hit returns
        # before the table's predicate prints.
        if self._reaches("app_metrics"):
            payload["app_metrics_hidden_sources"] = list(APP_METRICS_HIDDEN_SOURCES)

        # The plan decides whether `system.metalytics` is readable at all, and a cache hit returns before that check.
        if self._reaches("metalytics"):
            payload["audit_logs_available"] = self.team.organization.is_feature_available(AvailableFeature.AUDIT_LOGS)

        return payload

    def get_cache_key_variant(self) -> str:
        variant = super().get_cache_key_variant()
        self._validate_direct_connection()
        # The canary lane can return different results, so they never share a cache entry with the normal lane.
        return f"{variant}_trino_canary" if self._trino_canary else variant

    def query_status_labels(self) -> list[str] | None:
        self._validate_direct_connection()
        if self.query.executionTarget == ExecutionTarget.MANAGED_TRINO and self.query.sendRawQuery:
            return [managed_warehouse_query_labels.MANAGED_TRINO_RAW_QUERY_STATUS_LABEL]
        labels: list[str] = []
        if self._managed_warehouse_sql_mode == ManagedWarehouseSQLMode.BUILT_IN:
            labels.append(
                f"{managed_warehouse_query_labels.MANAGED_WAREHOUSE_QUERY_STATUS_LABEL_PREFIX}{self.query.connectionId}"
            )
        if self._raw_query_on_organization_grant:
            # A query status read with this label rechecks the browser session and project access.
            labels.append(managed_warehouse_query_labels.MANAGED_TRINO_RAW_QUERY_STATUS_LABEL)
        return labels or None

    def run(
        self,
        execution_mode: ExecutionMode = ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
        user: Optional[User] = None,
        query_id: Optional[str] = None,
        insight_id: Optional[int] = None,
        dashboard_id: Optional[int] = None,
        cache_age_seconds: Optional[int] = None,
        analytics_props: Optional[AnalyticsProps] = None,
    ) -> HogQLQueryResponse | CachedHogQLQueryResponse | CacheMissResponse | QueryStatusResponse:
        self._validate_direct_connection(user=user, force=True)
        return super().run(
            execution_mode=execution_mode,
            user=user,
            query_id=query_id,
            insight_id=insight_id,
            dashboard_id=dashboard_id,
            cache_age_seconds=cache_age_seconds,
            analytics_props=analytics_props,
        )

    def requires_fresh_calculation(self) -> bool:
        # system.information_schema.* mirrors mutable data-catalog state (metric approval, relationship
        # acceptance, source certification). A cached row keeps reporting the pre-change status after a
        # catalog write, so recompute these queries rather than trust the query cache. Cheap to detect:
        # the schema metadata itself is fast to compute. External-connection queries never touch it.
        #
        # system.activity_logs is floored to the organization's retention window, which moves with the
        # clock, so a stored row outlives the entitlement that let it be read. Recompute rather than
        # serve one back.
        table_names = self._queried_table_names
        # system.metalytics hides canvases by their space, which no cache key tracks, so it is recomputed as well.
        return (
            any(name.lower().startswith(_INFORMATION_SCHEMA_PREFIX) for name in table_names)
            or _ACTIVITY_LOGS_TABLE in table_names
            or self._reaches("metalytics")
        )

    def blocks_cache_only_reads(self) -> bool:
        # A canvas that moves into a private space hides its metalytics rows, and no cache key tracks
        # spaces, so a stored result would still show them.
        return self._reaches("metalytics")

    @cached_property
    def _table_names_reached(self) -> set[str] | None:
        """Every table the query reads, directly or through saved views and warehouse joins, or None when a saved
        view's definition cannot be read.

        A saved view, a join and a HogQL property filter enter the query after the cache lookup, so a check that must
        hold before the lookup reads them too. Names come from the parsed query, so an escaped name counts as the
        table it reads, and a word inside a string or a comment does not count.
        """
        if self.query.connectionId:
            return set()
        filter_expressions = [
            prop.key
            for prop in (self.query.filters.properties or [] if self.query.filters else [])
            if isinstance(prop, HogQLPropertyFilter)
        ]
        try:
            names = table_names_in(self.query.query or "")
            for filter_expression in filter_expressions:
                names |= table_names_in(filter_expression, expression=True)
        # Broad on purpose: the parser can raise ValueError or RecursionError. A query that does not parse has never
        # produced a result to store.
        except Exception:
            return set()
        return table_names_reached(self.team.pk, names)

    def _reaches(self, table_name: str) -> bool:
        names = self._table_names_reached
        return names is None or any(name.lower().rsplit(".", 1)[-1] == table_name for name in names)

    @cached_property
    def _queried_table_names(self) -> set[str]:
        """Tables this query names, or empty when it is unparseable or reads an external connection.

        Names only, so a table reached through a saved view is absent: the resolver inlines the view's
        definition after the cache lookup. The printed guards still apply on that path, so what a read
        through a view misses is the cache partitioning, not the enforcement. Following view definitions
        here would put a saved-query lookup in front of every HogQL query's cache key, and the rest of
        the fingerprinting in `queried_access_controlled_resources` stops at the same boundary.

        Cached because the freshness check and the cache key both need it, and neither rewrites the query
        text (dashboard filters and variables are applied at `to_query` time).
        """
        if self.query.connectionId:
            return set()
        try:
            return set(get_table_names(parse_select(self.query.query)))
        except Exception:
            return set()

    def _parse_query(self) -> tuple[ast.SelectQuery | ast.SelectSetQuery, Optional[dict[str, ast.Expr]]]:
        values: Optional[dict[str, ast.Expr]] = (
            {key: ast.Constant(value=value) for key, value in self.query.values.items()} if self.query.values else None
        )
        with self.timings.measure("parse_select"):
            parsed_select = parse_select(
                self.query.query,
                timings=self.timings,
                placeholders=values,
                cache_origin=CacheOrigin.USER,
            )
        return parsed_select, values

    def to_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        parsed_select, values = self._parse_query()

        finder = find_placeholders(parsed_select)
        with self.timings.measure("filters"):
            if self.query.filters and finder.has_filters:
                # Resolve {filters} against the shared database so a filtered query builds the schema
                # once, instead of replace_filters building a throwaway one. With a connection id the
                # schema is the external connection's, so keep the per-call build there.
                database = self.shared_database if self.query.connectionId is None else None
                parsed_select = replace_filters(parsed_select, self.query.filters, self.team, database)
        if self.query.variables:
            with self.timings.measure("replace_variables"):
                parsed_select = replace_variables(parsed_select, list(self.query.variables.values()), self.team)
        if finder.placeholder_fields or finder.placeholder_expressions:
            with self.timings.measure("replace_placeholders"):
                var_dict: dict[str, Any] = {}
                var_values: dict[str, Any] = {"variables": var_dict, **values} if values else {"variables": var_dict}
                if self.query.variables:
                    for var in list(self.query.variables.values()):
                        var_dict[var.code_name] = var.value
                    parsed_select = cast(ast.SelectQuery, replace_placeholders(parsed_select, var_values))

        return parsed_select

    def to_actors_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        return self.to_query()

    def single_flight_variant(self) -> str:
        # The API key cap and custom settings change the execution time without reaching the cache key.
        max_execution_time: Optional[int] = (
            self.QUERY_SERVICE_MAX_EXECUTION_TIME
            if self._capped_for_api_key()
            else (self.settings.max_execution_time if self.settings else None)
        )
        return f"{super().single_flight_variant()}:max_execution_time={max_execution_time}"

    def _capped_for_api_key(self) -> bool:
        return bool(
            (self.is_query_service or self._is_api_key_run_without_extended_time())
            and app_settings.API_QUERIES_LEGACY_TEAM_LIST
            and self.team.pk not in app_settings.API_QUERIES_LEGACY_TEAM_LIST
        )

    def _is_api_key_run_without_extended_time(self) -> bool:
        return self.limit_context == LimitContext.QUERY and is_api_key_access_method(
            get_query_tag_value("access_method")
        )

    def _build_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        query = self._parse_query()[0] if self._direct_engine == "trino" else self.to_query()
        if self._api_sql_freshness_enabled:
            with self.timings.measure("sql_freshness"):
                self._sql_classification = self._classify_sql_freshness(query)
        return query

    def _calculate(self) -> HogQLQueryResponse:
        tag_contains_user_hogql()
        self._sql_classification = None
        if self._capped_for_api_key():
            assert self.settings is not None
            # p95 threads is 102, limiting to 60 (below global max_threads of 64)
            self.settings.max_threads = 60
            self.settings.max_execution_time = self.QUERY_SERVICE_MAX_EXECUTION_TIME

        if self.query.offset and self.query.sendRawQuery:
            raise ExposedHogQLError(OFFSET_NEEDS_DEFAULT_ROW_LIMIT_MESSAGE)
        self._validate_direct_connection()

        if self.query.executionTarget == ExecutionTarget.MANAGED_TRINO:
            if self.is_query_service and not self.query.sendRawQuery:
                validate_user_query(self._parse_query()[0], team=self.team, requested_offset=self.query.offset)
            return execute_managed_trino_query(
                self.query.model_copy(update={"modifiers": self.modifiers}),
                team=self.team,
                user=self.user,
                user_access_control=self.user_access_control,
                settings=self.settings or HogQLGlobalSettings(),
                timings=self.timings,
                limit_context=self.limit_context,
                canary=self._trino_canary,
            )

        if self.query.sendRawQuery and self.query.connectionId:
            return execute_hogql_query(
                query_type="HogQLQuery",
                query=self.query.query,
                filters=self.query.filters,
                modifiers=self.query.modifiers or self.modifiers,
                team=self.team,
                user=self.user,
                user_access_control=self.user_access_control,
                timings=self.timings,
                variables=self.query.variables,
                connection_id=self.query.connectionId,
                limit_context=self.limit_context,
                workload=self.workload,
                ch_user=self.ch_user,
                settings=self.settings,
                send_raw_query=True,
                expected_direct_engine=self._direct_engine,
                trino_canary=self._trino_canary,
            )

        query = self._build_query()

        if self.is_query_service:
            validate_user_query(query, team=self.team, requested_offset=self.query.offset)

        paginator = HogQLHasMorePaginator.for_hogql_query(
            query, limit_context=self.limit_context, offset=self.query.offset, limit=self.query.limit
        )
        func = cast(
            Callable[..., HogQLQueryResponse],
            execute_hogql_query if paginator is None else paginator.execute_hogql_query,
        )

        context_kwargs: dict[str, Any] = {}
        if self.query.connectionId is None:
            # With a connection id the executor builds its own connection-scoped database,
            # so the shared one would be built for nothing.
            context_kwargs["context"] = self.build_hogql_context()
        # Non-direct queries must print with the same effective modifiers that built the shared database.
        execution_modifiers: Optional[HogQLQueryModifiers] = self.modifiers
        if self._direct_engine == "trino":
            # Pure compilation validates only the modifiers the caller supplied. Team defaults
            # contain Django-only settings and must not make an otherwise pure query fail.
            execution_modifiers = self.query.modifiers
        response = func(
            query_type="HogQLQuery",
            query=query,
            filters=self.query.filters,
            modifiers=execution_modifiers,
            team=self.team,
            user=self.user,
            user_access_control=self.user_access_control,
            timings=self.timings,
            variables=self.query.variables,
            connection_id=self.query.connectionId,
            limit_context=self.limit_context,
            workload=self.workload,
            ch_user=self.ch_user,
            settings=self.settings,
            expected_direct_engine=self._direct_engine,
            trino_canary=self._trino_canary,
            **context_kwargs,
        )
        if paginator:
            response = response.model_copy(update={**paginator.response_params(), "results": paginator.results})
        return response

    def apply_dashboard_filters(self, dashboard_filter: DashboardFilter):
        self.query.filters = self.query.filters or HogQLFilters()

        if dashboard_filter.date_to or dashboard_filter.date_from:
            if self.query.filters.dateRange is None:
                self.query.filters.dateRange = DateRange()
            self.query.filters.dateRange.date_to = dashboard_filter.date_to
            self.query.filters.dateRange.date_from = dashboard_filter.date_from
            # The date range is one unit, so never pair the dashboard's bounds with the insight's own
            # explicitDate (matching apply_dashboard_filters.py; the base QueryRunner still keeps the
            # insight's flag when the dashboard's is None). Coerced to bool to keep the serialized
            # value at false rather than null.
            self.query.filters.dateRange.explicitDate = bool(dashboard_filter.explicitDate)

        if dashboard_filter.properties:
            self.query.filters.properties = (self.query.filters.properties or []) + dashboard_filter.properties

        if dashboard_filter.interval is not None:
            self.query.filters.interval = dashboard_filter.interval

        if dashboard_filter.breakdown_filter is not None:
            self.query.filters.breakdownFilter = dashboard_filter.breakdown_filter

        # Tri-state override: None means inherit the insight's own setting.
        if dashboard_filter.filterTestAccounts is not None:
            self.query.filters.filterTestAccounts = dashboard_filter.filterTestAccounts
