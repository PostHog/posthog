from __future__ import annotations

import io
import copy
import time
import pickle
import threading
import contextlib
import dataclasses
import pickletools
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from functools import cache, lru_cache, partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Optional, Union, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db.models import Q, prefetch_related_objects

import structlog
import posthoganalytics
from opentelemetry import trace
from pydantic import BaseModel, ConfigDict

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.data_catalog_metrics import record_catalog_read, record_catalog_read_failure
from posthog.hogql.database.direct_sql_table import DirectSQLTable
from posthog.hogql.database.lazy_join_tags import (
    DATA_WAREHOUSE,
    DATA_WAREHOUSE_EXPERIMENTS,
    ERROR_TRACKING_FINGERPRINT_ISSUE_STATE,
    ERROR_TRACKING_ISSUE_FINGERPRINT_OVERRIDES,
    EVENTS_TO_SESSIONS_V2,
    EVENTS_TO_SESSIONS_V3,
    PERSON_DISTINCT_ID_OVERRIDES,
    PERSONS,
    REPLAY_TO_SESSIONS_V2,
    REPLAY_TO_SESSIONS_V3,
)
from posthog.hogql.database.models import (
    BooleanDatabaseField,
    DatabaseField,
    DateDatabaseField,
    DateTimeDatabaseField,
    DecimalDatabaseField,
    ExpressionField,
    FieldOrTable,
    FieldTraverser,
    FloatDatabaseField,
    FunctionCallTable,
    IntegerDatabaseField,
    LazyJoin,
    SavedQuery,
    StringArrayDatabaseField,
    StringDatabaseField,
    StringJSONDatabaseField,
    StructDatabaseField,
    Table,
    TableNode,
    UnknownDatabaseField,
    UUIDDatabaseField,
    VirtualTable,
)
from posthog.hogql.database.postgres_table import PostgresTable
from posthog.hogql.database.postgres_utils import add_postgres_foreign_key_lazy_joins
from posthog.hogql.database.request_scope import current_shared_databases, shared_database_key
from posthog.hogql.database.s3_table import S3Table
from posthog.hogql.database.schema.ai_events import AiEventsTable
from posthog.hogql.database.schema.app_metrics2 import AppMetrics2Table
from posthog.hogql.database.schema.billing_usage_records import BillingUsageRecordsTable
from posthog.hogql.database.schema.channel_type import create_initial_channel_type, create_initial_domain_type
from posthog.hogql.database.schema.cohort_people import CohortPeople, RawCohortPeople
from posthog.hogql.database.schema.document_embeddings import (
    HOGQL_MODEL_TABLES,
    DocumentEmbeddingsTable,
    RawDocumentEmbeddingsTable,
)
from posthog.hogql.database.schema.duckdb_table_functions import GenerateSeriesTable, RangeTable
from posthog.hogql.database.schema.error_tracking_fingerprint_issue_state import (
    ErrorTrackingFingerprintIssueStateTable,
    RawErrorTrackingFingerprintIssueStateTable,
)
from posthog.hogql.database.schema.error_tracking_issue_fingerprint_overrides import (
    ErrorTrackingIssueFingerprintOverridesTable,
    RawErrorTrackingIssueFingerprintOverridesTable,
)
from posthog.hogql.database.schema.error_tracking_issue_tags import RawErrorTrackingIssueTagsTable
from posthog.hogql.database.schema.error_tracking_recent_issue_state import ErrorTrackingRecentIssueStateTable
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.database.schema.events_with_flag_calls import EVENTS_WITH_FLAG_CALLS_TABLE, EventsWithFlagCallsTable
from posthog.hogql.database.schema.exchange_rate import ExchangeRateTable
from posthog.hogql.database.schema.experiment_exposures_preaggregated import ExperimentExposuresPreaggregatedTable
from posthog.hogql.database.schema.experiment_metric_events_preaggregated import (
    ExperimentMetricEventsPreaggregatedTable,
)
from posthog.hogql.database.schema.flag_evaluations import FlagEvaluationsTable, follow_persons_on_events_mode
from posthog.hogql.database.schema.groups import GroupsTable, RawGroupsTable
from posthog.hogql.database.schema.groups_revenue_analytics import GroupsRevenueAnalyticsTable
from posthog.hogql.database.schema.heatmaps import HeatmapsTable
from posthog.hogql.database.schema.hog_invocation_results import HogInvocationResultsTable
from posthog.hogql.database.schema.information_schema import direct_connection_information_schema_node
from posthog.hogql.database.schema.log_entries import (
    BatchExportLogEntriesTable,
    LogEntriesTable,
    ReplayConsoleLogsLogEntriesTable,
)
from posthog.hogql.database.schema.logs import (
    LogAttributesTable,
    LogsKafkaMetricsTable,
    LogsPatternBucketsTable,
    LogsTable,
    LogsVolumeBucketsTable,
)
from posthog.hogql.database.schema.marketing_conversions_preaggregated import MarketingConversionsPreaggregatedTable
from posthog.hogql.database.schema.marketing_costs_preaggregated import MarketingCostsPreaggregatedTable
from posthog.hogql.database.schema.marketing_costs_precomputed import MarketingCostsPrecomputedTable
from posthog.hogql.database.schema.marketing_touchpoints_preaggregated import MarketingTouchpointsPreaggregatedTable
from posthog.hogql.database.schema.metrics import (
    MetricAttributesTable,
    MetricNamesTable,
    MetricSamplesTable,
    MetricSeriesTable,
    MetricsKafkaMetricsTable,
    MetricsTable,
)
from posthog.hogql.database.schema.numbers import NumbersTable
from posthog.hogql.database.schema.person_distinct_id_overrides import (
    PersonDistinctIdOverridesTable,
    RawPersonDistinctIdOverridesTable,
)
from posthog.hogql.database.schema.person_distinct_ids import PersonDistinctIdsTable, RawPersonDistinctIdsTable
from posthog.hogql.database.schema.persons import PersonsTable, RawPersonsTable
from posthog.hogql.database.schema.persons_revenue_analytics import PersonsRevenueAnalyticsTable
from posthog.hogql.database.schema.pg_embeddings import PgEmbeddingsTable
from posthog.hogql.database.schema.preaggregation_results import PreaggregationResultsTable
from posthog.hogql.database.schema.precalculated_events import PrecalculatedEventsTable
from posthog.hogql.database.schema.precalculated_person_properties import PrecalculatedPersonPropertiesTable
from posthog.hogql.database.schema.query_log_archive import QueryLogArchiveTable, RawQueryLogArchiveTable
from posthog.hogql.database.schema.series_values_preaggregated import SeriesValuesPreaggregatedTable
from posthog.hogql.database.schema.session_replay_events import RawSessionReplayEventsTable, SessionReplayEventsTable
from posthog.hogql.database.schema.sessions_v1 import RawSessionsTableV1, SessionsTableV1
from posthog.hogql.database.schema.sessions_v2 import RawSessionsTableV2, SessionsTableV2
from posthog.hogql.database.schema.sessions_v3 import RawSessionsTableV3, SessionsTableV3
from posthog.hogql.database.schema.spans import TraceAttributesTable, TraceSpansKafkaMetricsTable, TraceSpansTable
from posthog.hogql.database.schema.static_cohort_people import StaticCohortPeople
from posthog.hogql.database.schema.system import SystemTables
from posthog.hogql.database.schema.web_analytics_preaggregated import (
    WebBouncesDimensionalPreAggregatedTable,
    WebStatsDimensionalPreAggregatedTable,
)
from posthog.hogql.database.schema.web_goals_preaggregated import WebGoalsPreaggregatedTable
from posthog.hogql.database.schema.web_overview_preaggregated import WebOverviewPreaggregatedTable
from posthog.hogql.database.schema.web_sessions_preaggregated import WebSessionsPreaggregatedTable
from posthog.hogql.database.schema.web_stats_frustration_preaggregated import WebStatsFrustrationPreaggregatedTable
from posthog.hogql.database.schema.web_stats_paths_preaggregated import WebStatsPathsPreaggregatedTable
from posthog.hogql.database.schema.web_stats_preaggregated import WebStatsPreaggregatedTable
from posthog.hogql.database.schema.web_vitals_paths_preaggregated import WebVitalsPathsPreaggregatedTable
from posthog.hogql.database.scoped_lazy_table import ScopedLazyTable
from posthog.hogql.database.sources_cache import (
    SOURCES_CACHE_EVENTS,
    SourcesCacheKey,
    get_or_fetch_sources,
    modifiers_fingerprint,
)
from posthog.hogql.database.utils import get_join_field_chain, qualify_join_key_expr
from posthog.hogql.database.warehouse_join_resolvers import data_warehouse_resolver_params
from posthog.hogql.editor_assist_metrics import HOGQL_DATABASE_BUILD_DURATION_SECONDS, HOGQL_DATABASE_BUILD_TOTAL
from posthog.hogql.errors import BaseHogQLError, QueryError, ResolutionError, TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_expr
from posthog.hogql.timings import HogQLTimings

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.otel_metrics import OtelInstrumentFactory
from posthog.ph_client import feature_enabled_or_false
from posthog.schema_enums import (
    DatabaseSerializedFieldType,
    DataWarehouseSavedQueryOrigin,
    PersonsOnEventsMode,
    SessionsV2JoinMode,
    SessionTableVersion,
)
from posthog.scopes.catalog import APIScopeObject
from posthog.synthetic_user import SyntheticUser
from posthog.week_start_day import WeekStartDay

from products.warehouse_sources.backend.facade.types import ExternalDataSourceAccessMethod

# The Django ORM / products models below are imported lazily inside the functions that build a
# Database (Database._fetch_sources / _build_from_sources / serialize and their helpers) so this
# module — and the HogQL resolver/printer that import it — load without django.setup(). The
# type-only references live in TYPE_CHECKING; posthog.schema (pydantic) is likewise runtime-imported
# inside serialize()/serialize_fields().
if TYPE_CHECKING:
    from posthog.schema import (
        DatabaseSchemaDataWarehouseTable,
        DatabaseSchemaEndpointTable,
        DatabaseSchemaField,
        DatabaseSchemaManagedViewTable,
        DatabaseSchemaPostHogTable,
        DatabaseSchemaSystemTable,
        DatabaseSchemaTableCertification,
        DatabaseSchemaViewTable,
        DataWarehouseSyncWarning,
        HogQLQueryModifiers,
    )

    from posthog.hogql_queries.access_controlled_resources import _WarehouseCatalog
    from posthog.models import User
    from posthog.models.team.team import Team
    from posthog.shared_link_user import SharedLinkUser

    from products.access_control.backend.facade.user_access_control import UserAccessControl
    from products.data_modeling.backend.facade.api import MaterializedUpstream
    from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
    from products.data_tools.backend.models.expression import DataWarehouseExpression
    from products.data_tools.backend.models.join import DataWarehouseJoin
    from products.mcp_analytics.backend.facade.contracts import CustomHarnessRule
    from products.revenue_analytics.backend.views import RevenueAnalyticsBaseView
    from products.revenue_analytics.backend.views.core import SourceHandle
    from products.warehouse_sources.backend.facade.models import (
        DataWarehouseCredential,
        DataWarehouseTable,
        DataWarehouseTableColumns,
        ExternalDataSchema,
        ExternalDataSource,
    )

tracer = trace.get_tracer(__name__)
_OTEL_DATABASE = OtelInstrumentFactory("hogql.database")


@dataclasses.dataclass
class SerializedField:
    key: str
    name: str
    type: DatabaseSerializedFieldType
    schema_valid: bool
    fields: list[str] | None = None
    table: str | None = None
    chain: list[str | int] | None = None
    description: str | None = None


@dataclasses.dataclass(frozen=False)
class HogQLDatabaseSources:
    """All I/O Database._build_from_sources needs, fetched up front by Database._fetch_sources so the
    build phase runs without any queries."""

    team: Team
    user: Optional[User | SyntheticUser | SharedLinkUser]
    connection_id: str | None
    modifiers: HogQLQueryModifiers
    is_managed_viewset_enabled: bool
    is_hogql_warehouse_access_control_enabled: bool
    is_billing_usage_records_enabled: bool
    # Not the flag's value: a direct-connection catalog excludes the table whatever the org has.
    include_flag_evaluations_table: bool
    read_flag_calls_from_flag_evaluations: bool
    # The organization reads flag calls only from posthog.flag_evaluations, and ingestion no longer writes them to events.
    flag_calls_only_in_flag_evaluations: bool
    # The catalog has the union table. HogQLContext.reads_flag_calls_with_union decides whether a query reads it.
    flag_calls_union_enabled: bool
    flag_calls_union_opted_in: bool
    # Userless internal contexts that must resolve every warehouse table/view; skips access control
    bypass_warehouse_access_control: bool
    direct_connection_metadata: dict[str, Any] | None
    # Access-control decision, computed from a warmed UserAccessControl so build does no AC queries.
    user_access_control: Optional[UserAccessControl]
    # Node names to remove during build: bare names under "system", qualified names (`posthog.x`) elsewhere
    denied_system_table_names: set[str]
    group_types: list[dict[str, Any]]
    mcp_custom_harness_rules: Sequence[CustomHarnessRule]
    saved_queries: list[DataWarehouseSavedQuery]
    endpoint_saved_queries: list[DataWarehouseSavedQuery]
    revenue_views: list[RevenueAnalyticsBaseView]
    # Deferred mode: the inputs for revenue views instead of the views. Building a view runs the
    # full HogQL printer, so the build waits until a query resolves a revenue table. Fetching the
    # handles warms team.revenue_analytics_config, so the deferred build itself does no I/O.
    revenue_source_handles: list[SourceHandle]
    warehouse_tables: list[DataWarehouseTable]  # filtered to what build needs, schemas preloaded
    data_warehouse_joins: list[DataWarehouseJoin]
    data_warehouse_expressions: list[DataWarehouseExpression]
    # dataWarehouseEventsModifiers path: saved query per modifier table name (None if no matching row).
    event_modifier_saved_queries: dict[str, Optional[DataWarehouseSavedQuery]]
    # Dual-mode: a synced (warehouse) source queried live via connection_id. Its physical rows are
    # synced S3 copies, so the build derives virtual DirectSQLTables from these schema rows instead.
    virtual_source: Optional[ExternalDataSource] = None
    virtual_schemas: list[ExternalDataSchema] = dataclasses.field(default_factory=list)

    def copy_for_request(
        self,
        team: Team,
        user: Optional[User | SyntheticUser | SharedLinkUser],
        *,
        user_access_control: Optional[UserAccessControl],
        denied_system_table_names: set[str],
    ) -> HogQLDatabaseSources:
        """A copy safe to hand out from the sources cache: the request's own team, user, and
        freshly computed access-control decision, a private modifiers copy, and fresh top-level
        containers so an in-place mutation downstream cannot leak into other requests. The
        contained ORM rows stay shared — the build reads them only. Revenue views are the
        exception: they are pre-built table objects the build installs directly and then mutates
        (saved-expression fields land in their `fields` dicts), so each request gets deep copies."""
        return dataclasses.replace(
            self,
            team=team,
            user=user,
            user_access_control=user_access_control,
            denied_system_table_names=denied_system_table_names,
            modifiers=self.modifiers.model_copy(deep=True),
            direct_connection_metadata=(
                dict(self.direct_connection_metadata) if self.direct_connection_metadata is not None else None
            ),
            group_types=list(self.group_types),
            mcp_custom_harness_rules=tuple(self.mcp_custom_harness_rules),
            saved_queries=list(self.saved_queries),
            endpoint_saved_queries=list(self.endpoint_saved_queries),
            revenue_views=[view.model_copy(deep=True) for view in self.revenue_views],
            # Handles are frozen; the deferred build constructs fresh view objects per database.
            revenue_source_handles=list(self.revenue_source_handles),
            warehouse_tables=list(self.warehouse_tables),
            data_warehouse_joins=list(self.data_warehouse_joins),
            data_warehouse_expressions=list(self.data_warehouse_expressions),
            event_modifier_saved_queries=dict(self.event_modifier_saved_queries),
            virtual_schemas=list(self.virtual_schemas),
        )


type DatabaseSchemaTable = (
    DatabaseSchemaPostHogTable
    | DatabaseSchemaSystemTable
    | DatabaseSchemaDataWarehouseTable
    | DatabaseSchemaViewTable
    | DatabaseSchemaManagedViewTable
    | DatabaseSchemaEndpointTable
)

logger = structlog.get_logger(__name__)


def is_reserved_system_name(name: str) -> bool:
    return name == "system" or name.startswith("system.")


MODELS_NAMESPACE_ROOT_ERROR = "The models namespace needs a model name, for example models.revenue."
MODELS_NAMESPACE_QUERY_ERROR = "The models namespace is reserved for data models. Choose a different name."
MODELS_NAMESPACE_TABLE_ERROR = "The models namespace is reserved for data models. Choose a different table name."


def is_reserved_models_name(name: str) -> bool:
    return name == "models" or name.startswith("models.")


def is_authored_model(saved_query: Any) -> bool:
    # `origin` is nullable on old rows, so authored means "not machine-made" rather than an exact origin match.
    origin = getattr(saved_query, "origin", None)
    if origin in (DataWarehouseSavedQueryOrigin.ENDPOINT, DataWarehouseSavedQueryOrigin.MANAGED_VIEWSET):
        return False
    return getattr(saved_query, "managed_viewset_id", None) is None


def models_namespace_chain(saved_query: Any) -> list[str] | None:
    """The `models.` path an authored saved query also resolves under, or None when it gets only its stored name."""
    name: str = saved_query.name
    if not is_authored_model(saved_query) or is_reserved_models_name(name) or is_reserved_system_name(name):
        return None
    return ["models", *name.split(".")]


def _without_table(root: TableNode, path: list[str], table: FieldOrTable | None) -> TableNode:
    """`root` with `table` taken off `path`, copying only the nodes on the path. A table that another
    source put at the path, or the nodes nested under it, stay."""
    first, *rest = path
    child = root.children.get(first)
    if child is None:
        return root
    if rest:
        updated: TableNode | None = _without_table(child, rest, table)
    elif child.table is not table:
        return root
    else:
        updated = child.model_copy(update={"table": None}) if child.children else None
    children = {name: node for name, node in root.children.items() if name != first}
    if updated is not None:
        children[first] = updated
    return root.model_copy(update={"children": children})


def _with_table(root: TableNode, path: list[str], table: FieldOrTable | None) -> TableNode:
    """`root` with `table` at `path`, unless a table already holds the path, as `Database._add_views` merges."""
    first, *rest = path
    child = root.children.get(first) or TableNode(name=first)
    if rest:
        updated = _with_table(child, rest, table)
    elif child.table is not None:
        return root
    else:
        updated = child.model_copy(update={"table": table})
    return root.model_copy(update={"children": {**root.children, first: updated}})


def _revenue_trigger_prefixes(handles: list[SourceHandle]) -> set[str]:
    """Lowercased first segments of the dotted names the handles' views will get."""
    return {"revenue_analytics" if handle.type == "events" else handle.type.lower() for handle in handles}


# READ BEFORE EDITING:
# --------------------
# Do NOT add any new table to this, add them to the `posthog` table node.
# This is so that we don't pollute the global namespace any further than it already is
ROOT_TABLES__DO_NOT_ADD_ANY_MORE: dict[str, TableNode] = {
    "events": TableNode(name="events", table=EventsTable()),
    "groups": TableNode(name="groups", table=GroupsTable()),
    "persons": TableNode(name="persons", table=PersonsTable()),
    "person_distinct_ids": TableNode(name="person_distinct_ids", table=PersonDistinctIdsTable()),
    "person_distinct_id_overrides": TableNode(
        name="person_distinct_id_overrides", table=PersonDistinctIdOverridesTable()
    ),
    "error_tracking_issue_fingerprint_overrides": TableNode(
        name="error_tracking_issue_fingerprint_overrides", table=ErrorTrackingIssueFingerprintOverridesTable()
    ),
    "session_replay_events": TableNode(name="session_replay_events", table=SessionReplayEventsTable()),
    "cohort_people": TableNode(name="cohort_people", table=CohortPeople()),
    "static_cohort_people": TableNode(name="static_cohort_people", table=StaticCohortPeople()),
    "precalculated_events": TableNode(name="precalculated_events", table=PrecalculatedEventsTable()),
    "precalculated_person_properties": TableNode(
        name="precalculated_person_properties", table=PrecalculatedPersonPropertiesTable()
    ),
    "log_entries": TableNode(name="log_entries", table=LogEntriesTable()),
    "query_log": TableNode(name="query_log", table=QueryLogArchiveTable()),
    "app_metrics": TableNode(name="app_metrics", table=AppMetrics2Table()),
    "console_logs_log_entries": TableNode(name="console_logs_log_entries", table=ReplayConsoleLogsLogEntriesTable()),
    "batch_export_log_entries": TableNode(name="batch_export_log_entries", table=BatchExportLogEntriesTable()),
    "sessions": TableNode(name="sessions", table=SessionsTableV1()),
    "heatmaps": TableNode(name="heatmaps", table=HeatmapsTable()),
    "exchange_rate": TableNode(name="exchange_rate", table=ExchangeRateTable()),
    "document_embeddings": TableNode(name="document_embeddings", table=DocumentEmbeddingsTable()),
    **{name: TableNode(name=name, table=table) for name, table in HOGQL_MODEL_TABLES.items()},
    "pg_embeddings": TableNode(name="pg_embeddings", table=PgEmbeddingsTable()),
    "logs": TableNode(name="logs", table=LogsTable()),
    "log_attributes": TableNode(name="log_attributes", table=LogAttributesTable()),
    "logs_kafka_metrics": TableNode(name="logs_kafka_metrics", table=LogsKafkaMetricsTable()),
    # Justified exceptions to the "do not add" rule: the dimensional precompute tables must live in the root
    # namespace because the web-analytics query builder qualifies columns as `table.col` (single-identifier),
    # which only resolves at the root. Namespacing them under `posthog.` would require reworking that builder.
    "web_stats_dimensional_preaggregated": TableNode(
        name="web_stats_dimensional_preaggregated", table=WebStatsDimensionalPreAggregatedTable()
    ),
    "web_bounces_dimensional_preaggregated": TableNode(
        name="web_bounces_dimensional_preaggregated", table=WebBouncesDimensionalPreAggregatedTable()
    ),
    "preaggregation_results": TableNode(name="preaggregation_results", table=PreaggregationResultsTable()),
    "experiment_exposures_preaggregated": TableNode(
        name="experiment_exposures_preaggregated", table=ExperimentExposuresPreaggregatedTable()
    ),
    "experiment_metric_events_preaggregated": TableNode(
        name="experiment_metric_events_preaggregated", table=ExperimentMetricEventsPreaggregatedTable()
    ),
    # Revenue analytics tables
    "persons_revenue_analytics": TableNode(name="persons_revenue_analytics", table=PersonsRevenueAnalyticsTable()),
    "groups_revenue_analytics": TableNode(name="groups_revenue_analytics", table=GroupsRevenueAnalyticsTable()),
    # Raw tables used to support the streamlined tables above
    "raw_session_replay_events": TableNode(name="raw_session_replay_events", table=RawSessionReplayEventsTable()),
    "raw_person_distinct_ids": TableNode(name="raw_person_distinct_ids", table=RawPersonDistinctIdsTable()),
    "raw_persons": TableNode(name="raw_persons", table=RawPersonsTable()),
    "raw_groups": TableNode(name="raw_groups", table=RawGroupsTable()),
    "raw_cohort_people": TableNode(name="raw_cohort_people", table=RawCohortPeople()),
    "raw_person_distinct_id_overrides": TableNode(
        name="raw_person_distinct_id_overrides", table=RawPersonDistinctIdOverridesTable()
    ),
    "raw_error_tracking_issue_fingerprint_overrides": TableNode(
        name="raw_error_tracking_issue_fingerprint_overrides",
        table=RawErrorTrackingIssueFingerprintOverridesTable(),
    ),
    "raw_error_tracking_fingerprint_issue_state": TableNode(
        name="raw_error_tracking_fingerprint_issue_state",
        table=RawErrorTrackingFingerprintIssueStateTable(),
    ),
    "raw_sessions": TableNode(name="raw_sessions", table=RawSessionsTableV1()),
    "raw_sessions_v3": TableNode(name="raw_sessions_v3", table=RawSessionsTableV3()),
    "raw_query_log": TableNode(name="raw_query_log", table=RawQueryLogArchiveTable()),
    "raw_document_embeddings": TableNode(name="raw_document_embeddings", table=RawDocumentEmbeddingsTable()),
}
# Read comment above this block before editing ^
# --------------------


# The static catalog is identical for every team/request, so build + pickle it once and reload per
# request. Each load returns an independent tree (so per-request mutation can't leak between teams);
# the in-process blob can't go stale across deploys. Every catalog node must stay picklable.
_DATABASE_ROOT_NODE_BLOBS: dict[bool, bytes] = {}
_DATABASE_ROOT_NODE_BLOBS_LOCK = threading.Lock()

# Every database build evaluates the same per-team feature-flag decisions, and flag evaluation
# costs property matching per call and can fall back to a network call. A short per-process TTL
# bounds that cost; a flag flip lags at most the TTL. Only flags in the allowlist below are ever
# cached: a flag that gates authorization or enforcement (who can see which data) must stay out,
# because a cached stale False holds enforcement open team-wide for the TTL. Availability flags
# (which schema surfaces exist) tolerate that lag. Entries store their evaluation time, and reads
# check freshness against the live TTL, so lowering the setting immediately shortens every existing
# entry's life and disabling it stops all reads. Expired entries are only replaced on re-request,
# so on a long-lived worker the dict grows with distinct-team count; at the cap, sweep the expired
# entries first and drop everything only if live entries alone still exceed it - simpler than an
# LRU, and fresh entries survive the sweep. Reads are lock-free (dict.get is atomic under the
# GIL); mutations and the sweep hold the lock, because the sweep iterates the dict and concurrent
# inserts would raise RuntimeError mid-iteration.
_CACHEABLE_TEAM_FLAGS = frozenset({"managed-viewsets", "hogql-flag-calls-union"})
_TEAM_FLAG_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}  # key -> (evaluated_at, value)
_TEAM_FLAG_CACHE_LOCK = threading.Lock()
_TEAM_FLAG_CACHE_MAX_ENTRIES = 50_000


def _evaluate_warehouse_access_control_flag(team: Team) -> bool:
    """Never cached, in the flag cache or via cached sources: this flag gates enforcement. A stale
    False (a flag flip, or a transient SDK failure that feature_enabled_or_false reports as False)
    would keep warehouse access control off for every query on the team until a TTL expires."""
    return feature_enabled_or_false(
        "hogql-warehouse-access-control",
        str(team.uuid),
        groups={"organization": str(team.organization_id), "project": str(team.id)},
        group_properties={
            "organization": {"id": str(team.organization_id)},
            "project": {"id": str(team.id)},
        },
        send_feature_flag_events=False,
    )


def _cached_team_flag(flag_key: str, team: Team, evaluate: Callable[[], bool]) -> bool:
    # Not cache_for/CachedFunction: its TTL is fixed at decoration time, and this TTL is a live
    # instance setting so ops can retune or disable the cache without a redeploy.
    # Function-local: keeps the Django model import off the django.setup() path. The instance
    # setting has its own 60s in-process cache, so this read costs one query per worker per
    # minute, not one per build.
    from posthog.models.instance_setting import get_instance_setting  # noqa: PLC0415

    if flag_key not in _CACHEABLE_TEAM_FLAGS:
        return evaluate()
    try:
        # int(): the setting round-trips through InstanceSetting's raw JSON storage, so a value
        # edited in the Django admin can come back as a str, float, or blank string.
        ttl = int(get_instance_setting("HOGQL_TEAM_FLAG_CACHE_TTL_SECONDS"))
    except (TypeError, ValueError):
        ttl = 0
    if ttl <= 0:
        return evaluate()
    cache_key = (str(team.uuid), flag_key)
    now = time.monotonic()
    hit = _TEAM_FLAG_CACHE.get(cache_key)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    value = evaluate()
    with _TEAM_FLAG_CACHE_LOCK:
        if len(_TEAM_FLAG_CACHE) >= _TEAM_FLAG_CACHE_MAX_ENTRIES:
            for stale_key in [key for key, (evaluated_at, _) in _TEAM_FLAG_CACHE.items() if now - evaluated_at >= ttl]:
                _TEAM_FLAG_CACHE.pop(stale_key, None)
            if len(_TEAM_FLAG_CACHE) >= _TEAM_FLAG_CACHE_MAX_ENTRIES:
                _TEAM_FLAG_CACHE.clear()
        _TEAM_FLAG_CACHE[cache_key] = (now, value)
    return value


def _cached_organization_flag(flag_key: str, team: Team) -> bool:
    """`flag_key` for the team's organization, through the team flag cache."""
    return _cached_team_flag(
        flag_key,
        team,
        lambda: feature_enabled_or_false(
            flag_key,
            str(team.uuid),
            groups={"organization": str(team.organization_id)},
            group_properties={"organization": {"id": str(team.organization_id)}},
            send_feature_flag_events=False,
        ),
    )


@frozen
class _FlagCallCatalog:
    """Where the catalog's queries read `$feature_flag_called`. Every database builder resolves it here, so a query
    reads flag calls from the same tables whichever builder compiled it."""

    include_flag_evaluations_table: bool
    read_flag_calls_from_flag_evaluations: bool
    flag_calls_only_in_flag_evaluations: bool
    flag_calls_union_enabled: bool
    flag_calls_union_opted_in: bool


def _resolve_flag_call_catalog(team: Team, *, is_direct_query: bool) -> _FlagCallCatalog:
    # Function-local + facade-only: keeps the products off the django.setup() path.
    from products.feature_flags.backend.facade.enums import FlagEvaluationsMode  # noqa: PLC0415
    from products.feature_flags.backend.facade.flags import (  # noqa: PLC0415
        get_flag_evaluations_read_mode,
        is_flag_calls_union_disabled,
        is_flag_evaluations_table_enabled,
    )

    # A direct-connection catalog has no "posthog" node to hold the table.
    include_flag_evaluations_table = not is_direct_query and is_flag_evaluations_table_enabled(team)
    # This checks the read mode, not is_flag_evaluations_table_enabled. That one is true on Cloud and under
    # DEBUG for an organization still on EVENTS.
    read_mode: int = FlagEvaluationsMode.EVENTS
    if include_flag_evaluations_table:
        read_mode = get_flag_evaluations_read_mode(team.organization_id)
    flag_calls_union_enabled = include_flag_evaluations_table and not is_flag_calls_union_disabled()
    return _FlagCallCatalog(
        include_flag_evaluations_table=include_flag_evaluations_table,
        read_flag_calls_from_flag_evaluations=read_mode != FlagEvaluationsMode.EVENTS,
        flag_calls_only_in_flag_evaluations=read_mode == FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
        flag_calls_union_enabled=flag_calls_union_enabled,
        # On READ_FLAG_EVALUATIONS, events still holds every flag call. The union only adds cost there. The flag
        # lets an organization on that mode read the union, to compare it with events before it moves to mode 2.
        flag_calls_union_opted_in=(
            flag_calls_union_enabled
            and read_mode == FlagEvaluationsMode.READ_FLAG_EVALUATIONS
            and _cached_organization_flag("hogql-flag-calls-union", team)
        ),
    )


# We only ever load our own freshly-built blob, but restrict the unpickler anyway as defense in depth:
# it can reconstruct only the classes the catalog is built from, so even a future change that fed it
# untrusted bytes couldn't instantiate arbitrary code (os.system, etc.). Every catalog class lives
# under posthog.hogql.* except the Workload enum and product-owned facade schema modules
# (allowlisted individually, not by prefix, to keep the surface minimal), so new table/field/AST
# types keep working and anything else fails loudly.
_CATALOG_PICKLE_MODULE_PREFIXES = ("posthog.hogql.",)
_CATALOG_PICKLE_MODULES = frozenset(
    {
        "posthog.clickhouse.workload",
        "products.customer_analytics.backend.facade.customer_tasks_hogql",
        "products.customer_analytics.backend.facade.hogql",
    }
)


class _CatalogUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:
        if module.startswith(_CATALOG_PICKLE_MODULE_PREFIXES) or module in _CATALOG_PICKLE_MODULES:
            return super().find_class(module, name)
        # nosemgrep: python.lang.security.deserialization.pickle.avoid-pickle (allowlist guard rejecting a class, not deserialising untrusted data)
        raise pickle.UnpicklingError(f"refusing to unpickle disallowed catalog global {module}.{name}")


def build_database_root_node(*, include_posthog_tables: bool = True) -> TableNode:
    # Double-checked locking so concurrent first-callers don't each rebuild + pickle the catalog.
    blob = _DATABASE_ROOT_NODE_BLOBS.get(include_posthog_tables)
    if blob is None:
        with _DATABASE_ROOT_NODE_BLOBS_LOCK:
            blob = _DATABASE_ROOT_NODE_BLOBS.get(include_posthog_tables)
            if blob is None:
                # Built lazily, not eager-warmed at import: that would move this cost onto startup for every importer of this module, query-related or not.
                # nosemgrep: python.lang.security.deserialization.pickle.avoid-pickle (serialising our own code-built catalog; loads are restricted by _CatalogUnpickler)
                blob = pickle.dumps(
                    _construct_database_root_node(include_posthog_tables=include_posthog_tables),
                    protocol=pickle.HIGHEST_PROTOCOL,
                )
                blob = pickletools.optimize(blob)  # drop unused memo opcodes: ~10% smaller, faster load
                _DATABASE_ROOT_NODE_BLOBS[include_posthog_tables] = blob
    # nosemgrep: python.lang.security.deserialization.pickle.avoid-pickle (_CatalogUnpickler restricts find_class to catalog classes, so untrusted bytes still can't execute code)
    return _CatalogUnpickler(io.BytesIO(blob)).load()


def _construct_database_root_node(*, include_posthog_tables: bool) -> TableNode:
    children: dict[str, TableNode] = {
        "numbers": TableNode(name="numbers", table=NumbersTable()),
        "range": TableNode(name="range", table=RangeTable()),
        "generate_series": TableNode(name="generate_series", table=GenerateSeriesTable()),
    }

    if not include_posthog_tables:
        # This is a direct-connection catalog: no PostHog tables, only the connection's own. It still
        # needs to be discoverable — otherwise the only way to learn a connection's table names is to
        # already know them. The rows are computed from this Database object, so they describe the
        # connection, not the team's ClickHouse catalog. `_prepare_direct_query` explains why such a
        # query still runs on ClickHouse rather than being sent to the remote engine.
        children["system"] = TableNode(
            name="system", children={"information_schema": direct_connection_information_schema_node()}
        )
    else:
        root_tables = {
            name: table_node.model_copy(deep=True) for name, table_node in ROOT_TABLES__DO_NOT_ADD_ANY_MORE.items()
        }
        children = {
            **root_tables,
            "posthog": TableNode(
                name="posthog",
                children={
                    # `create_for` changes a table through its root name, such as the persons-on-events mode on
                    # `events`. `posthog.<name>` holds the same table object to read those changes. Each namespace
                    # keeps its own node, so a view named `events.x` and a view named `posthog.events.x` stay apart.
                    **{
                        name: TableNode(name=name, table=table_node.table, hidden=table_node.hidden)
                        for name, table_node in root_tables.items()
                    },
                    # Add new tables here
                    "logs_volume_buckets": TableNode(name="logs_volume_buckets", table=LogsVolumeBucketsTable()),
                    "logs_pattern_buckets": TableNode(name="logs_pattern_buckets", table=LogsPatternBucketsTable()),
                    "ai_events": TableNode(name="ai_events", table=AiEventsTable()),
                    # Pruned per org in _build_from_sources; see is_flag_evaluations_table_enabled.
                    # The organization mode check must stay out of this cached, process-global tree.
                    "flag_evaluations": TableNode(name="flag_evaluations", table=FlagEvaluationsTable()),
                    "trace_spans": TableNode(name="trace_spans", table=TraceSpansTable()),
                    "trace_attributes": TableNode(name="trace_attributes", table=TraceAttributesTable()),
                    "trace_spans_kafka_metrics": TableNode(
                        name="trace_spans_kafka_metrics", table=TraceSpansKafkaMetricsTable()
                    ),
                    "hog_invocation_results": TableNode(
                        name="hog_invocation_results", table=HogInvocationResultsTable()
                    ),
                    "billing_usage_records": TableNode(name="billing_usage_records", table=BillingUsageRecordsTable()),
                    "metrics": TableNode(name="metrics", table=MetricsTable()),
                    "metric_samples": TableNode(name="metric_samples", table=MetricSamplesTable()),
                    "metric_names": TableNode(name="metric_names", table=MetricNamesTable()),
                    "metric_series": TableNode(name="metric_series", table=MetricSeriesTable()),
                    "metric_attributes": TableNode(name="metric_attributes", table=MetricAttributesTable()),
                    "metrics_kafka_metrics": TableNode(name="metrics_kafka_metrics", table=MetricsKafkaMetricsTable()),
                    "error_tracking_fingerprint_issue_state": TableNode(
                        name="error_tracking_fingerprint_issue_state",
                        table=ErrorTrackingFingerprintIssueStateTable(),
                    ),
                    "error_tracking_recent_issue_state": TableNode(
                        name="error_tracking_recent_issue_state",
                        table=ErrorTrackingRecentIssueStateTable(),
                        hidden=True,
                    ),
                    "raw_error_tracking_issue_tags": TableNode(
                        name="raw_error_tracking_issue_tags",
                        table=RawErrorTrackingIssueTagsTable(),
                        hidden=True,
                    ),
                    "web_overview_preaggregated": TableNode(
                        name="web_overview_preaggregated", table=WebOverviewPreaggregatedTable()
                    ),
                    "web_sessions_dimensional_preaggregated": TableNode(
                        name="web_sessions_dimensional_preaggregated",
                        table=WebSessionsPreaggregatedTable(),
                    ),
                    "marketing_touchpoints_preaggregated": TableNode(
                        name="marketing_touchpoints_preaggregated",
                        table=MarketingTouchpointsPreaggregatedTable(),
                    ),
                    "marketing_conversions_preaggregated": TableNode(
                        name="marketing_conversions_preaggregated",
                        table=MarketingConversionsPreaggregatedTable(),
                    ),
                    "marketing_costs_preaggregated": TableNode(
                        name="marketing_costs_preaggregated",
                        table=MarketingCostsPreaggregatedTable(),
                    ),
                    "web_stats_paths_preaggregated": TableNode(
                        name="web_stats_paths_preaggregated", table=WebStatsPathsPreaggregatedTable()
                    ),
                    "web_stats_preaggregated": TableNode(
                        name="web_stats_preaggregated", table=WebStatsPreaggregatedTable()
                    ),
                    "web_vitals_paths_preaggregated": TableNode(
                        name="web_vitals_paths_preaggregated", table=WebVitalsPathsPreaggregatedTable()
                    ),
                    "web_stats_frustration_preaggregated": TableNode(
                        name="web_stats_frustration_preaggregated", table=WebStatsFrustrationPreaggregatedTable()
                    ),
                    "web_goals_preaggregated": TableNode(
                        name="web_goals_preaggregated", table=WebGoalsPreaggregatedTable()
                    ),
                    "series_values_preaggregated": TableNode(
                        name="series_values_preaggregated", table=SeriesValuesPreaggregatedTable()
                    ),
                },
            ),
            "system": SystemTables(),
            # Deduplicated read interface over posthog.marketing_costs_preaggregated. Registered at root
            # (like `sessions`) because a lazy/aggregating view only resolves cleanly from the root scope.
            "marketing_costs_precomputed": TableNode(
                name="marketing_costs_precomputed", table=MarketingCostsPrecomputedTable()
            ),
            **children,
        }

    return TableNode(children=children)


# Built-in tables that hold a product's own data, by the access-control resource of that product. A
# member with "none" for the resource can't read these tables, matching the product's own API.
PRODUCT_RESOURCE_TABLES: Mapping[APIScopeObject, tuple[str, ...]] = MappingProxyType(
    {
        "logs": (
            "logs",
            "log_attributes",
            "posthog.logs",
            "posthog.log_attributes",
            "posthog.logs_volume_buckets",
            "posthog.logs_pattern_buckets",
            "logs_kafka_metrics",
            "posthog.logs_kafka_metrics",
        ),
        "tracing": ("posthog.trace_spans", "posthog.trace_attributes", "posthog.trace_spans_kafka_metrics"),
        "metrics": (
            "posthog.metrics",
            "posthog.metric_samples",
            "posthog.metric_names",
            "posthog.metric_series",
            "posthog.metric_attributes",
            "posthog.metrics_kafka_metrics",
        ),
    }
)

# A stored async result carries one of these per product its submitter could read, since the result can hold
# rows from any of them. Reading it back needs access to every product it names.
PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX = "product-access:"
# Stands in for an empty set, so a submitter who could read no product still marks the result as labelled.
NO_PRODUCT_ACCESS_LABEL_VALUE = "none"
# A result a shared link computed names that share, so only the same share can read it back.
SHARED_LINK_QUERY_STATUS_LABEL_PREFIX = "shared-link:"


def readable_product_resources(
    *, user_id: int | None, team_id: int | None, user_access_control: Optional[UserAccessControl] = None
) -> frozenset[str]:
    """The products in PRODUCT_RESOURCE_TABLES whose tables the user may read in the team. A missing user or
    team reads none. Pass the UserAccessControl a caller already loaded to skip loading the rules again."""
    if user_id is None or team_id is None:
        return frozenset()

    from products.authorization.backend.facade import api as authorization  # noqa: PLC0415
    from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject  # noqa: PLC0415
    from products.authorization.backend.facade.enums import Action, ResourceType  # noqa: PLC0415

    resources = list(PRODUCT_RESOURCE_TABLES)
    with authorization.authorization_session():
        if user_access_control is not None:
            authorization.reuse_current_rules(user_access_control)
        allowed = authorization.check(
            [
                CheckRequest(
                    resource=Resource(type=ResourceType(resource), project_id=team_id),
                    action=Action.VIEW,
                    subject=Subject(user_id=user_id),
                )
                for resource in resources
            ]
        )
    return frozenset(resource for resource, is_allowed in zip(resources, allowed) if is_allowed)


@cache
def _scoped_system_tables() -> Mapping[str, PostgresTable | ScopedLazyTable]:
    """Table name -> the access-controlled system table itself, Postgres-backed or a scoped select over them.

    Cached for the process lifetime — this result directly gates table visibility in access-control
    decisions, so every entry here MUST remain process-static. Do NOT make a system table's
    access_scope dynamic (per-team, per-flag, or env-driven at call time): this cache would silently
    serve stale scopes and bypass the restriction. Today SystemTables().children is a static
    class-level dict of module-level PostgresTable constants, which satisfies that invariant.
    Returned read-only so a caller can't mutate the shared cached mapping.
    """
    return MappingProxyType(
        {
            name: table_node.table
            for name, table_node in SystemTables().children.items()
            if isinstance(table_node.table, PostgresTable | ScopedLazyTable)
            and table_node.table.access_scope is not None
        }
    )


@cache
def access_controlled_posthog_tables() -> Mapping[str, APIScopeObject]:
    """`posthog.<name>` table -> the resource that gates it, for ClickHouse tables holding one product's data.

    Unlike scoped system tables, these only deny a user whose access to the resource is none, and stay
    readable without a user: product query runners and alerts run without one, and their own API
    permissions gate the request. Synthetic and shared-link principals read them only when their scopes
    cover the resource. Same process-static invariant as _scoped_system_tables.
    """
    posthog_node = build_database_root_node().children["posthog"]
    return MappingProxyType(
        {
            f"posthog.{name}": access_scope
            for name, table_node in posthog_node.children.items()
            if (access_scope := getattr(table_node.table, "access_scope", None)) is not None
        }
    )


@cache
def _access_controlled_posthog_table_types() -> Mapping[type, APIScopeObject]:
    posthog_node = build_database_root_node().children["posthog"]
    return MappingProxyType(
        {
            type(table_node.table): access_scope
            for table_node in posthog_node.children.values()
            if (access_scope := getattr(table_node.table, "access_scope", None)) is not None
        }
    )


# Marks an async query status whose run read a table gated on this resource.
READ_SCOPE_QUERY_STATUS_LABEL_PREFIX = "read-scope:"
# On every status a worker that records read scopes completes, so a status without it predates them.
READ_SCOPES_RECORDED_QUERY_STATUS_LABEL = "read-scopes-recorded"
# Also on those statuses once `system.*` reads are recorded, so a result stored before then is judged from its query.
SYSTEM_READS_RECORDED_QUERY_STATUS_LABEL = "system-reads-recorded"
# Names the user whose access the run's guard narrowed its rows to, so that user's own result is held to the live rule.
NARROWED_FOR_USER_QUERY_STATUS_LABEL_PREFIX = "narrowed-for-user:"

_read_posthog_table_scopes: ContextVar[set[str] | None] = ContextVar("read_posthog_table_scopes", default=None)


@contextlib.contextmanager
def read_posthog_table_scopes() -> Iterator[set[str]]:
    """Collects the resources gating every `posthog.*` table that queries resolve inside this scope.

    The set is mutated in place, so reads in nested runners and in threads started with a copied
    context (run_in_parallel_threads) reach it. A nested scope joins the outer one.
    """
    current = _read_posthog_table_scopes.get()
    if current is not None:
        yield current
        return
    scopes: set[str] = set()
    token = _read_posthog_table_scopes.set(scopes)
    try:
        yield scopes
    finally:
        _read_posthog_table_scopes.reset(token)


def record_posthog_table_read(table: Table) -> None:
    """Called where a query references a table, so building the schema or its joins records nothing."""
    # A cached result is checked against these on read, because its cache key may not show the table.
    if scope := _access_controlled_posthog_table_types().get(type(table)):
        record_read_scopes([scope])
    elif isinstance(table, PostgresTable | ScopedLazyTable) and table.access_scope is not None:
        record_read_scopes(system_table_read_names(table))


# A `system.*` table is recorded by its own name, not its resource. One resource gates both product and
# system tables, and an object grant keeps some of a resource's system tables queryable but not others.
SYSTEM_TABLE_READ_PREFIX = "system."


def system_table_read_names(table: PostgresTable | ScopedLazyTable) -> list[str]:
    """What a read of this scoped system table records: its name, or every table under its resource if unknown."""
    tables = _scoped_system_tables()
    names = [name for name, candidate in tables.items() if candidate is table] or [
        name for name, candidate in tables.items() if candidate == table
    ]
    if names:
        return [f"{SYSTEM_TABLE_READ_PREFIX}{name}" for name in names]
    # Fails closed: a reader denied any table under the resource is denied the stored result.
    return sorted(system_table_reads_under({cast(str, table.access_scope)}))


def all_system_table_reads() -> set[str]:
    """What reads of every scoped system table record, for a stored result whose reads are unknown."""
    return {f"{SYSTEM_TABLE_READ_PREFIX}{name}" for name in _scoped_system_tables()}


def system_table_reads(table_names: Collection[str]) -> set[str]:
    """The scoped `system.<name>` tables among these qualified table names, as a read of each records."""
    return {
        name
        for name in table_names
        if name.startswith(SYSTEM_TABLE_READ_PREFIX)
        and name.removeprefix(SYSTEM_TABLE_READ_PREFIX) in _scoped_system_tables()
    }


def copyable_system_table_reads() -> frozenset[str]:
    """The system tables a materialized copy can hold: a build reads only the allowlisted ones."""
    from products.data_modeling.backend.facade.system_tables import DATA_MODELING_ALLOWED_SYSTEM_TABLES  # noqa: PLC0415

    return frozenset(
        system_table_reads({f"{SYSTEM_TABLE_READ_PREFIX}{name}" for name in DATA_MODELING_ALLOWED_SYSTEM_TABLES})
    )


def system_table_reads_under(scopes: Collection[str]) -> set[str]:
    """What reads of every scoped system table under these resources record."""
    return {
        f"{SYSTEM_TABLE_READ_PREFIX}{name}"
        for name, table in _scoped_system_tables().items()
        if table.access_scope in scopes
    }


def record_read_scopes(scopes: Collection[str]) -> None:
    """Adds scopes to the active collector, such as those a served cached result was computed from."""
    read_scopes = _read_posthog_table_scopes.get()
    if read_scopes is not None:
        read_scopes.update(scopes)


def is_collecting_read_scopes() -> bool:
    return _read_posthog_table_scopes.get() is not None


def materialized_view_read_scopes(
    table: S3Table, team: Team, lookups: _WarehouseCatalog | None = None
) -> frozenset[str]:
    """The resources gating `posthog.*` tables that a materialized view's definition reads, at any depth.

    The materialized copy holds those rows but resolves as a plain S3 table, so it is gated on what its
    definition reads instead. It fails closed on every gated resource when the walk can't read the definition,
    or when it or a view it reads changed after the copy was built, since the copy may hold what the old one read.
    `lookups` comes from `warehouse_lookups` and shares name lookups between the views one query reads.
    """
    if table.saved_query_id is None:
        return frozenset()
    # Deferred: posthog.schema is heavy, and the walk imports hogql back.
    from posthog.schema import HogQLQuery  # noqa: PLC0415

    from posthog.hogql_queries.access_controlled_resources import (  # noqa: PLC0415
        queried_access_controlled_resources,
        warehouse_lookups,
    )

    gated_tables = access_controlled_posthog_tables()
    copyable_system_reads = copyable_system_table_reads()
    gated = frozenset(gated_tables.values()) | frozenset(PRODUCT_RESOURCE_TABLES) | copyable_system_reads
    # A backing table read under its own name carries the view's id but not its definition.
    definition = table.saved_query_sql or _saved_query_definition(table.saved_query_id, team.pk)
    if definition is None:
        return gated
    catalog = (lookups or warehouse_lookups(team.pk)).for_next_fingerprint()
    scopes = queried_access_controlled_resources(HogQLQuery(query=definition), team, _catalog=catalog)
    if scopes is None:
        return gated
    definitions = [definition]
    for name in catalog.walked_views:
        view_query = catalog.view_queries.get(name)
        if isinstance(view_query, dict) and isinstance(view_query.get("query"), str):
            definitions.append(view_query["query"])
    # The root product tables carry no access scope, so name them too: a join can reach them as well.
    product_tables = frozenset(name for names in PRODUCT_RESOURCE_TABLES.values() for name in names)
    if _reads_tables_the_walk_cannot_name(
        # A warehouse join can reach a system table no definition names.
        definitions,
        catalog.read_names,
        frozenset(gated_tables) | product_tables | copyable_system_reads,
        team.pk,
    ):
        return gated
    if _definition_changed_since_materialized(table.saved_query_id, definition, catalog.view_queries, team.pk):
        return gated
    # The root `logs` tables carry no access scope of their own, so the walk can't map them to a resource.
    read_products = {
        resource for resource, names in PRODUCT_RESOURCE_TABLES.items() if not catalog.read_names.isdisjoint(names)
    }
    # A lazy field or a table's row rules can read system tables the definition never names, such as the tickets
    # behind `system.accounts`, so every copyable table under a resource the walk found counts as read.
    system_reads = (
        system_table_reads(catalog.system_read_names) | system_table_reads_under(scopes)
    ) & copyable_system_reads
    return frozenset((scopes & gated) | read_products | system_reads)


def _saved_query_definition(saved_query_id: str, team_id: int) -> str | None:
    from products.data_modeling.backend.facade.api import get_saved_query_sql  # noqa: PLC0415

    return get_saved_query_sql(team_id, saved_query_id)


def _name_key(name: str) -> str:
    """Use a case-insensitive leaf key for conservative matching across namespaces."""
    return name.rsplit(".", 1)[-1].lower()


def _reads_tables_the_walk_cannot_name(
    definitions: Sequence[str], read_names: Collection[str], gated_tables: frozenset[str], team_id: int
) -> bool:
    """True when a definition may read a table that appears nowhere in its text, which the name walk misses.

    Table-position query tags and stored-filter calls expand only at resolution. Warehouse joins add lazy fields,
    so a definition can read a chain of joined tables or views without naming them.
    """
    from posthog.hogql.errors import BaseHogQLError  # noqa: PLC0415
    from posthog.hogql.metadata import ExpandingCallFinder  # noqa: PLC0415
    from posthog.hogql.parser import parse_select  # noqa: PLC0415

    from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415
    from products.data_tools.backend.facade.models import DataWarehouseJoin  # noqa: PLC0415
    from products.warehouse_sources.backend.facade.api import all_queryable_table_keys  # noqa: PLC0415

    class _TagTableFinder(ExpandingCallFinder):
        def visit_join_expr(self, node: ast.JoinExpr) -> None:
            if isinstance(node.table, ast.HogQLXTag):
                self.found = True
            super().visit_join_expr(node)

    for definition in definitions:
        finder = _TagTableFinder()
        try:
            finder.visit(parse_select(definition))
        except BaseHogQLError:
            return True
        if finder.found:
            return True

    # A synced table answers to its stored name and its dotted name, and a join on either applies to both.
    aliases: dict[str, set[str]] = defaultdict(set)
    for names in all_queryable_table_keys(team_id).values():
        keys = {_name_key(names.row_name), _name_key(names.queryable_key)}
        for key in keys:
            aliases[key] |= keys

    def forms(name: str) -> set[str]:
        key = _name_key(name)
        return {key} | aliases.get(key, set())

    joins: dict[str, set[str]] = defaultdict(set)
    for source, target in (
        DataWarehouseJoin.objects.filter(team_id=team_id)
        .exclude(deleted=True)
        .values_list("source_table_name", "joining_table_name")
    ):
        sources = forms(source)
        # The schema build mirrors a join from `persons` onto `events`, so a read of `events` reaches it too.
        if _root_table_name(source) == "persons":
            sources |= forms("events")
        for key in sources:
            joins[key] |= forms(target)
    gated = {_name_key(name) for name in gated_tables}
    frontier = {key for name in set(read_names) | gated_tables for key in forms(name)}
    reached: set[str] = set()
    joined: set[str] = set()
    while frontier:
        name = frontier.pop()
        reached.add(name)
        targets = joins.get(name, set())
        if targets & gated:
            return True
        joined |= targets
        frontier |= targets - reached
    if not joined:
        return False
    # A joined view can read a gated table itself, so it fails closed instead of being walked too.
    return any(
        _name_key(name) in joined
        for name in DataWarehouseSavedQuery.objects.filter(team_id=team_id)
        .exclude(deleted=True)
        .values_list("name", flat=True)
    )


def _clickhouse_copy_built_at(
    saved_query_id: str, team_id: int, last_run_at: Optional[datetime], *, finished_before: Optional[datetime] = None
) -> Optional[datetime]:
    """When the build of a view's ClickHouse copy began, or None when it has none.

    With `finished_before`, the build whose copy was current then, as a downstream build begun at that time read it.
    """
    from products.data_modeling.backend.facade.models import (  # noqa: PLC0415
        DataModelingJob,
        DataModelingJobEngine,
        DataModelingJobStatus,
    )

    finished_filter = {"last_run_at__lt": finished_before} if finished_before is not None else {}
    built_at = (
        DataModelingJob.objects.filter(
            team_id=team_id,
            saved_query_id=saved_query_id,
            status=DataModelingJobStatus.COMPLETED,
            # Other engines build their own copy and leave the ClickHouse one as it was.
            engine=DataModelingJobEngine.CLICKHOUSE,
            **finished_filter,
        )
        .order_by("-last_run_at")
        .values_list("created_at", flat=True)
        .first()
    )
    if built_at is None and not DataModelingJob.objects.filter(team_id=team_id, saved_query_id=saved_query_id).exists():
        # Views built before jobs were recorded only have the view's own timestamp. Once jobs exist,
        # `last_run_at` may come from another engine's run, which left this copy as it was.
        return last_run_at
    return built_at


def _definition_changed_since_materialized(
    saved_query_id: str, definition: str, view_queries: Mapping[str, object], team_id: int
) -> bool:
    """True when the view, or a view a build of its copy read, was edited, created or deleted after that build began."""
    from django.db.models import Max  # noqa: PLC0415
    from django.db.models.functions import Greatest  # noqa: PLC0415

    from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415

    root = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, id=saved_query_id)
        .values_list("query_updated_at", "last_run_at")
        .first()
    )
    if root is None:
        return True
    query_updated_at, last_run_at = root
    built_at = _clickhouse_copy_built_at(saved_query_id, team_id, last_run_at)
    if built_at is None:
        return True
    if query_updated_at is not None and query_updated_at > built_at:
        return True
    # A materialized upstream is read through its own copy, which holds what its definition read at its build. The
    # copy a build read is the one current when it began, so a copy read through another copy is judged at that
    # copy's build: a later refresh of either doesn't change what the outer copy holds.
    builds: list[tuple[datetime, str]] = [(built_at, definition)]
    judged: set[tuple[str, datetime]] = set()
    while builds:
        read_at, read_definition = builds.pop()
        reads = _views_one_build_reads(read_definition, view_queries, team_id, exclude_saved_query_id=saved_query_id)
        if reads is None:
            return True
        names, upstreams = reads
        for upstream in upstreams:
            upstream_built_at = _clickhouse_copy_built_at(
                upstream.saved_query_id, team_id, upstream.last_run_at, finished_before=read_at
            )
            if upstream_built_at is not None and (
                upstream.query_updated_at is not None and upstream.query_updated_at > upstream_built_at
            ):
                return True
            if upstream.definition is None:
                return True
            # With no copy built before the read, what the upstream reads is judged at the read itself.
            upstream_read_at = upstream_built_at or read_at
            if (upstream.saved_query_id, upstream_read_at) not in judged:
                judged.add((upstream.saved_query_id, upstream_read_at))
                builds.append((upstream_read_at, upstream.definition))
        if not names:
            continue
        # Deleted rows count too: a view removed after the build no longer shows what the copy read through it.
        # Soft deletion moves the name to `deleted_name`.
        latest_upstream_change = (
            DataWarehouseSavedQuery.objects.filter(Q(name__in=names) | Q(deleted_name__in=names), team_id=team_id)
            .exclude(id=saved_query_id)
            .aggregate(latest=Max(Greatest("created_at", "query_updated_at", "deleted_at")))["latest"]
        )
        if latest_upstream_change is not None and latest_upstream_change > read_at:
            return True
    return False


def _views_one_build_reads(
    definition: str, view_queries: Mapping[str, object], team_id: int, *, exclude_saved_query_id: str
) -> Optional[tuple[set[str], list[MaterializedUpstream]]]:
    """The names a build of `definition` read, through the plain views it inlines, and the materialized views among
    them, which it read through their copies. None when a definition can't be parsed."""
    from posthog.hogql.metadata import TableCollector  # noqa: PLC0415
    from posthog.hogql.parser import parse_select  # noqa: PLC0415

    from products.data_modeling.backend.facade.api import materialized_upstreams  # noqa: PLC0415

    names: set[str] = set()
    upstreams: dict[str, MaterializedUpstream] = {}
    pending = [definition]
    while pending:
        try:
            select = parse_select(pending.pop())
        except BaseHogQLError:
            return None
        collector = TableCollector()
        collector.visit(select)
        new_names = {name for name in collector.table_names if not name.startswith("system.")} - names
        if not new_names:
            continue
        names |= new_names
        candidates = {name.removeprefix("models.") for name in new_names} | new_names
        found = {
            upstream.name: upstream
            for upstream in materialized_upstreams(team_id, candidates, exclude_saved_query_id=exclude_saved_query_id)
        }
        upstreams.update(found)
        for name in new_names:
            if name in found or name.removeprefix("models.") in found:
                continue
            view_query = view_queries.get(name)
            if isinstance(view_query, dict) and isinstance(view_query.get("query"), str):
                pending.append(view_query["query"])
    return {name.removeprefix("models.") for name in names} | names, list(upstreams.values())


_credential_denied_scopes: ContextVar[frozenset[str]] = ContextVar("credential_denied_scopes", default=frozenset())


@contextlib.contextmanager
def credential_denied_scopes(scopes: Collection[str]) -> Iterator[None]:
    """Resources whose `posthog.*` tables the request's credential, such as a scoped personal API key, may not
    read, whatever its user may. Access decisions for a real user made inside this scope deny them too."""
    token = _credential_denied_scopes.set(frozenset(scopes))
    try:
        yield
    finally:
        _credential_denied_scopes.reset(token)


def current_credential_denied_scopes() -> frozenset[str]:
    return _credential_denied_scopes.get()


def set_credential_denied_scopes(scopes: Collection[str]) -> Token[frozenset[str]]:
    """The token form of `credential_denied_scopes`, for a request lifecycle that sets and resets in different hooks."""
    return _credential_denied_scopes.set(frozenset(scopes))


def reset_credential_denied_scopes(token: Token[frozenset[str]]) -> None:
    _credential_denied_scopes.reset(token)


def denied_posthog_table_scopes(
    team: Team,
    user: Optional[User | SyntheticUser | SharedLinkUser],
    user_access_control: Optional[UserAccessControl] = None,
) -> set[str]:
    """The resources gating product tables that this principal may not read, decided as create_for decides."""
    # The `posthog.*` tables need no entitlement, so the organization's entitlements are not read.
    warmed, denied = _compute_system_table_access_decision(team, user, user_access_control, unentitled=())
    return _denied_product_scopes(team, warmed, denied)


def _denied_product_scopes(team: Team, warmed: Optional[UserAccessControl], denied: set[str]) -> set[str]:
    scopes: set[str] = {scope for name, scope in access_controlled_posthog_tables().items() if name in denied}
    # The root product tables carry no access scope, so the decision above never names their products.
    # Same rule as _apply_product_table_access: a principal without a UserAccessControl keeps them.
    if warmed is not None:
        scopes |= set(PRODUCT_RESOURCE_TABLES) - readable_product_resources(
            user_id=getattr(warmed.user, "pk", None), team_id=team.id, user_access_control=warmed
        )
    return scopes


def denied_read_scopes(
    team: Team,
    user: Optional[User | SyntheticUser | SharedLinkUser],
    user_access_control: Optional[UserAccessControl] = None,
    *,
    for_stored_rows: bool = True,
) -> set[str]:
    """`denied_posthog_table_scopes`, plus `system.<name>` for each scoped system table whose stored rows this
    principal may not see.

    For checking a stored result against what it was read from. An object grant keeps a system table for a live
    query because the guard narrows its rows to the grant, but a stored result holds every row its submitter could
    read, so here the table needs resource-level access. Entitlement-gated tables are denied once it lapses.
    Pass `for_stored_rows=False` for a result the guard narrowed to this principal, which a live read would return.
    """
    warmed, denied = _compute_system_table_access_decision(
        team, user, user_access_control, for_stored_rows=for_stored_rows
    )
    scopes = _denied_product_scopes(team, warmed, denied)
    scopes |= {f"{SYSTEM_TABLE_READ_PREFIX}{name}" for name in denied & set(_scoped_system_tables())}
    return scopes


def denied_table_name(scopes: Collection[str]) -> str:
    """A table to name in the access error for a read denied on these resources."""
    names = sorted(name for name, scope in access_controlled_posthog_tables().items() if scope in scopes)
    if names:
        return names[0]
    # The root product tables carry no access scope, so name one of the product's own tables instead.
    for resource, table_names in sorted(PRODUCT_RESOURCE_TABLES.items()):
        if resource in scopes:
            return table_names[0]
    system_names = sorted(scope for scope in scopes if scope.startswith(SYSTEM_TABLE_READ_PREFIX))
    if system_names:
        return system_names[0]
    return min(scopes)


@cache
def _system_table_required_features() -> Mapping[str, str]:
    """Table name -> required AvailableFeature for system tables behind a billing entitlement.

    Same process-static invariant as _scoped_system_tables: the entitlement a table *requires*
    is a static property of the table. What varies per organization is whether that entitlement is
    *available*, which is resolved uncached in _unentitled_system_tables. Returned read-only so a
    caller can't mutate the shared cached mapping.
    """
    return MappingProxyType(
        {
            name: table_node.table.required_feature_on_cloud
            for name, table_node in SystemTables().children.items()
            if isinstance(table_node.table, PostgresTable) and table_node.table.required_feature_on_cloud is not None
        }
    )


def _unentitled_system_tables(team: Team) -> set[str]:
    """System tables the team's organization is not entitled to, hidden from the schema.

    Entitlement is organization-wide, so unlike RBAC this applies to every principal including
    organization admins. Cloud-only, mirroring PremiumFeaturePermission's `premium_feature_on_cloud`.
    """
    # Lazy imports keep the Django ORM off this module's import path.
    from posthog.cloud_utils import is_cloud  # noqa: PLC0415

    required_features = _system_table_required_features()
    if not required_features or not is_cloud():
        return set()

    organization = team.organization
    return {name for name, feature in required_features.items() if not organization.is_feature_available(feature)}


def unentitled_system_tables(team: Team) -> frozenset[str]:
    """The system tables this team's organization is not entitled to.

    Organization-wide, so a caller deciding for many principals reads it once and hands it to
    :func:`system_table_denials` for each of them.
    """
    return frozenset(_unentitled_system_tables(team))


def _compute_system_table_access_decision(
    team: Team,
    user: Optional[User | SyntheticUser | SharedLinkUser],
    user_access_control: Optional[UserAccessControl] = None,
    allowed_system_tables: Collection[str] | None = None,
    unentitled: Collection[str] | None = None,
    *,
    for_stored_rows: bool = False,
) -> tuple[Optional[UserAccessControl], set[str]]:
    """Decide which scoped system tables to hide, doing the access-control I/O here so the build phase
    can apply the result without querying. Returns the warmed UserAccessControl (preloaded, so later
    reads are query-free) and the system-node table names to remove.

    Pass user_access_control when it's already preloaded to reuse the instance and avoid an extra query.

    `for_stored_rows` decides for rows stored from someone else's read, which no guard narrowed to this user's
    object grants or blocked objects: a table needs resource-level access and no blocked objects under it."""
    # Lazy imports keep the Django ORM off this module's import path.
    from posthog.models.organization import OrganizationMembership  # noqa: PLC0415
    from posthog.shared_link_user import SharedLinkUser  # noqa: PLC0415

    from products.access_control.backend.facade.user_access_control import (  # noqa: PLC0415
        NO_ACCESS_LEVEL,
        UserAccessControl,
    )

    scoped_tables = _scoped_system_tables()
    allowed_system_table_names = frozenset(allowed_system_tables or ())
    if allowed_system_table_names and (user is not None or user_access_control is not None):
        raise ValueError("allowed_system_tables is restricted to userless database creation")
    invalid_allowed_tables = allowed_system_table_names.difference(scoped_tables)
    if invalid_allowed_tables:
        invalid_names = ", ".join(sorted(invalid_allowed_tables))
        raise ValueError(
            f"allowed_system_tables must contain exact bare names of scoped system tables: {invalid_names}"
        )

    # Applies to every principal below, admins included - an entitlement the organization does not
    # have cannot be granted by a role.
    unentitled = set(unentitled) if unentitled is not None else _unentitled_system_tables(team)

    # The request credential's denials hold for every principal, including a userless worker run it enqueued.
    credential_denied = {
        name for name, scope in access_controlled_posthog_tables().items() if scope in _credential_denied_scopes.get()
    }

    # Anonymous or synthetic principal: keep only access-controlled tables its scopes cover (none for shared link / team token).
    if user is None or isinstance(user, SyntheticUser | SharedLinkUser):
        readable_scopes = user.readable_system_table_access_scopes() if user is not None else set()
        denied_by_access_control = {
            name for name, table in scoped_tables.items() if table.access_scope not in readable_scopes
        }
        if user is None:
            denied_by_access_control.difference_update(allowed_system_table_names)
        else:
            # A shared link runs HogQL its creator wrote, so exempting it would let a member denied the
            # resource read the table through their own share.
            denied_by_access_control |= {
                name for name, scope in access_controlled_posthog_tables().items() if scope not in readable_scopes
            }
        return None, unentitled | denied_by_access_control | credential_denied

    user_access_control = user_access_control or UserAccessControl(user=user, team=team)

    org_membership = user_access_control._organization_membership
    if org_membership and org_membership.effective_level >= OrganizationMembership.Level.ADMIN:
        return user_access_control, unentitled | credential_denied

    # Resources the user holds object-level grants on despite having no resource-level access. REST
    # serves those routes and narrows the rows to the grants; the printer guard does the same, so the
    # table stays queryable here instead of disappearing (see build_access_control_guard).
    allowlisted_scopes = user_access_control.allowlisted_resource_ids_by_scope

    # `posthog.*` tables carry no object ids, so an object grant never keeps them.
    gated_tables = [
        *(
            (name, cast(APIScopeObject, table.access_scope), table.access_control_id is not None)
            for name, table in scoped_tables.items()
        ),
        *((name, access_scope, False) for name, access_scope in access_controlled_posthog_tables().items()),
    ]

    denied: set[str] = unentitled | credential_denied
    team_id = team.id
    for name, access_scope, narrowable_to_grants in gated_tables:
        access = user_access_control.access_level_for_resource(access_scope)
        if access and access.access_level != NO_ACCESS_LEVEL:
            scoped_table = scoped_tables.get(name)
            if (
                for_stored_rows
                and narrowable_to_grants
                and isinstance(scoped_table, PostgresTable)
                and scoped_table.blocked_object_ids(user_access_control, team_id)
            ):
                denied.add(name)
            continue  # User has access, keep it
        # Keep the table only when the guard can actually narrow its rows to the grant, so a table
        # whose ids don't key those grants (resource_level_access_only) still fails closed.
        if access_scope in allowlisted_scopes and narrowable_to_grants and not for_stored_rows:
            continue
        denied.add(name)

    return user_access_control, denied


def system_table_denials(
    team: Team,
    user: User,
    user_access_control: Optional[UserAccessControl] = None,
    *,
    unentitled: Collection[str] | None = None,
) -> frozenset[str]:
    """The tables this user may not read: bare names for ``system.*`` tables, qualified names
    (``posthog.trace_spans``) for product tables under ``posthog.``.

    Runs the access-control and entitlement checks that ``create_for`` would run, and nothing else,
    so a caller that only needs the answer does not pay for a whole database build. Pass
    ``unentitled`` from :func:`unentitled_system_tables` to read the organization's entitlements once
    across many users.
    """
    return frozenset(_compute_system_table_access_decision(team, user, user_access_control, unentitled=unentitled)[1])


def _is_managed_viewset_enabled(team: Team) -> bool:
    return _cached_team_flag(
        "managed-viewsets",
        team,
        lambda: feature_enabled_or_false(
            "managed-viewsets",
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.id)},
            group_properties={"organization": {"id": str(team.organization_id)}, "project": {"id": str(team.id)}},
            send_feature_flag_events=False,
        ),
    )


@tracer.start_as_current_span("denied_table_names")
def denied_table_names(
    team: Team,
    user: User | SyntheticUser | SharedLinkUser,
    user_access_control: Optional[UserAccessControl] = None,
) -> set[str]:
    """The names that `Database.create_for` denies this user in the default catalog, as `_denied_tables` holds them.

    Asks the products that own the tables and views which ones this user may not read, so it skips the
    rest of the build: table definitions, joins, foreign keys and credentials.
    A direct-connection catalog is out of scope.
    """
    # Lazy import keeps the Django ORM off this module's import path.
    from posthog.shared_link_user import SharedLinkUser  # noqa: PLC0415

    # A database with no warehouse sources holds only the system and product table denials.
    database = Database()
    user_access_control, denied_system_table_names = _compute_system_table_access_decision(
        team, user, user_access_control
    )
    database._apply_system_table_access(user_access_control, denied_system_table_names)
    denied = set(database._denied_tables)
    if isinstance(user, SyntheticUser | SharedLinkUser) or not _evaluate_warehouse_access_control_flag(team):
        return denied
    if user_access_control is None:
        raise ValueError("denied_table_names needs a user")
    return denied | _denied_warehouse_names(team, user_access_control)


def _denied_warehouse_names(team: Team, user_access_control: UserAccessControl) -> set[str]:
    # Lazy imports keep the Django ORM off this module's import path.
    from products.data_modeling.backend.facade.api import (  # noqa: PLC0415
        allowed_saved_query_ids,
        backing_table_ids_by_saved_query,
        hogql_referenceable_saved_query_ids,
    )
    from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415
    from products.warehouse_sources.backend.facade.api import (  # noqa: PLC0415
        all_queryable_table_keys,
        denied_table_ids,
        direct_access_table_ids,
    )

    denied: set[str] = set()
    views = {
        view_id: (name, managed_viewset_id is not None, origin)
        for view_id, name, managed_viewset_id, origin in DataWarehouseSavedQuery.objects.filter(team_id=team.pk)
        .exclude(deleted=True)
        .values_list("id", "name", "managed_viewset_id", "origin")
    }
    denied_view_ids = views.keys() - allowed_saved_query_ids(team.pk, user_access_control)
    if denied_view_ids:
        referenceable_ids = hogql_referenceable_saved_query_ids(team.pk)
        is_managed_viewset_enabled = _is_managed_viewset_enabled(team)
        for view_id in denied_view_ids:
            name, is_managed, origin = views[view_id]
            is_in_catalog = (
                view_id in referenceable_ids
                or origin == DataWarehouseSavedQuery.Origin.ENDPOINT
                # `referenceable_ids` leaves out every managed view. PostHog writes those for ClickHouse.
                or (is_managed and is_managed_viewset_enabled)
            )
            if is_in_catalog and not is_reserved_system_name(name):
                denied.add(name)

    table_ids = denied_table_ids(team.pk, user_access_control)
    if table_ids:
        # A live view owns the access to its backing table, so the catalog does not hold that table.
        # The backing table that a deleted view leaves behind stays in the catalog.
        backing_ids = {
            table_id
            for table_id, view_id in backing_table_ids_by_saved_query(team.pk, table_ids=table_ids).items()
            if view_id in views
        }
        keys = all_queryable_table_keys(team.pk)
        for table_id in (table_ids & keys.keys()) - backing_ids - direct_access_table_ids(team.pk):
            denied.update((keys[table_id].row_name, keys[table_id].queryable_key))
    return denied


class Database(BaseModel):
    model_config = ConfigDict(extra="allow")

    # Users can query from the tables below
    tables: TableNode

    _warehouse_table_names: list[str] = []
    _warehouse_self_managed_table_names: list[str] = []
    _view_table_names: list[str] = []
    _table_slot_origins: dict[tuple[str, ...], str] = {}
    _denied_tables: set[str] = set()  # Tables user doesn't have permission to access
    _denied_warehouse_table_ids: set[str] = set()  # Ids of the warehouse tables in _denied_tables
    _denied_saved_query_ids: set[str] = set()  # Ids of the views in _denied_tables
    # `models.<stored name>` -> stored chain, for authored saved queries. Only the deny check reads it.
    _models_aliases: dict[str, list[str]] = {}
    # `models.<stored name>` -> the model's own view node. Resolution uses this and not the stored chain,
    # because a warehouse table merged into the root first can hold the bare stored name.
    _models_alias_nodes: dict[str, TableNode] = {}
    _connection_id: str | None = None
    _read_flag_calls_from_flag_evaluations: bool = False
    _flag_calls_only_in_flag_evaluations: bool = False
    _flag_calls_union_enabled: bool = False
    _flag_calls_union_opted_in: bool = False
    _direct_connection_metadata: dict[str, Any] | None = None
    _direct_access_warehouse_table_names: set[str] = set()
    # Warnings about data warehouse tables (failed/paused/billing-limited/stale syncs),
    # keyed by HogQL DataWarehouseTable.table_id (str(Django table UUID)).
    _data_warehouse_sync_warnings: dict[str, list[DataWarehouseSyncWarning]] = {}

    # Deferred Postgres foreign-key wiring. On teams with many warehouse tables, wiring foreign-key
    # lazy joins for every table dominates database construction, yet a query that touches no
    # warehouse table never needs them. The work is stashed here and built the first time a
    # warehouse table is accessed (see get_table / _ensure_foreign_keys_built).
    _deferred_foreign_key_tables: list[Any] = []
    _foreign_keys_built: bool = True
    # Thread ident of the thread currently running the build pass, for recursion detection. A
    # database can be shared by several query threads (e.g. trends series), so the guard must
    # distinguish same-thread re-entry from a concurrent thread that has to wait.
    _foreign_keys_building_thread: Optional[int] = None
    # Per-instance so unrelated databases built concurrently in one process never contend; nothing
    # copies or pickles a Database, so the lock is safe to hold as instance state.
    _foreign_keys_build_lock: Any = None
    # Lowercased, because Snowflake nodes resolve case-insensitively and a query may name a table with
    # casing that differs from the canonical catalog name.
    _foreign_key_trigger_names: Optional[set[str]] = None
    # Deferred revenue-analytics views. Building each view runs the full HogQL printer, yet most
    # queries never touch one, so the handles are stashed here and the views are built the first
    # time a name under a revenue prefix fails to resolve (see has_table / get_table).
    _deferred_revenue_handles: list[Any] = []
    _revenue_views_built: bool = True
    _revenue_views_building_thread: Optional[int] = None
    _revenue_views_build_lock: Any = None
    # Lowercased first segments of the deferred views' dotted names (e.g. revenue_analytics, stripe).
    _revenue_view_trigger_names: Optional[set[str]] = None
    # The warehouse access-control flag as this build read it. A caller that keys a shared catalog on its own read
    # of the flag compares against this, because the flag can read differently from one call to the next.
    _warehouse_access_control_enforced: Optional[bool] = None
    # ids of the ExpressionField objects saved expressions added at build time. The deferred build
    # lets a foreign key replace only these (see _ensure_foreign_keys_built), never the id/timestamp
    # mappings event modifiers write, which the eager path preserved.
    _deferred_overridable_expression_field_ids: set[int] = set()
    # Team whose not-yet-synced warehouse tables explain an unknown table name. Set only at the end of
    # the build, so build-time lookups never query Postgres. The names load on the first unknown table.
    _first_sync_lookup_team_id: int | None = None
    # Name -> whether the first sync failed. None until loaded.
    _tables_awaiting_first_sync: dict[str, bool] | None = None
    _warehouse_table_models: Optional[list[DataWarehouseTable]] = None

    _timezone: str | None
    _week_start_day: WeekStartDay | None

    def __init__(
        self,
        timezone: str | None = None,
        week_start_day: WeekStartDay | None = None,
        include_posthog_tables: bool = True,
    ):
        super().__init__(tables=build_database_root_node(include_posthog_tables=include_posthog_tables))
        try:
            self._timezone = str(ZoneInfo(timezone)) if timezone else None
        except ZoneInfoNotFoundError:
            raise ValueError(f"Unknown timezone: '{str(timezone)}'")

        # The team model stores a plain integer, and printers read the enum's members.
        self._week_start_day = WeekStartDay(week_start_day) if week_start_day is not None else None
        self._warehouse_table_names = []
        self._warehouse_self_managed_table_names = []
        self._view_table_names = []
        self._table_slot_origins = {}
        self._denied_tables = set()
        self._denied_warehouse_table_ids = set()
        self._denied_saved_query_ids = set()
        self._userless = False
        self._stored_rows_denied_tables: Optional[set[str]] = None
        self._models_aliases = {}
        self._models_alias_nodes = {}
        self._connection_id = None
        self._read_flag_calls_from_flag_evaluations = False
        self._flag_calls_only_in_flag_evaluations = False
        self._flag_calls_union_enabled = False
        self._flag_calls_union_opted_in = False
        self._direct_connection_metadata = None
        self._direct_access_warehouse_table_names = set()
        self._data_warehouse_sync_warnings = {}
        self._deferred_foreign_key_tables = []
        self._foreign_keys_built = True
        self._foreign_keys_building_thread = None
        self._foreign_keys_build_lock = threading.Lock()
        self._foreign_key_trigger_names = None
        self._deferred_revenue_handles = []
        self._revenue_views_built = True
        self._revenue_views_building_thread = None
        self._revenue_views_build_lock = threading.Lock()
        self._revenue_view_trigger_names = None
        self._deferred_overridable_expression_field_ids = set()
        self._first_sync_lookup_team_id = None
        self._tables_awaiting_first_sync = None
        self._serialization_errors: dict[str, str] = {}  # table_key -> error_message
        self.user_access_control: Optional[UserAccessControl] = None
        self.authorization_user_id: int | None = None
        self.authorization_team_id: int | None = None

    def get_timezone(self) -> str:
        return self._timezone or "UTC"

    def get_week_start_day(self) -> WeekStartDay:
        return self._week_start_day or WeekStartDay.SUNDAY

    def get_serialization_errors(self) -> dict[str, str]:
        """Return any errors encountered during serialization."""
        return self._serialization_errors.copy()

    def has_table(self, table_name: str | list[str]) -> bool:
        if isinstance(table_name, str):
            table_name = table_name.split(".")
        if self.tables.has_child(table_name):
            return True
        if ".".join(table_name) in self._models_alias_nodes and not self.is_table_access_denied(table_name):
            return True
        # A miss under a revenue prefix may just mean the deferred views are not built yet.
        if self._should_build_revenue_views_for(table_name):
            self._ensure_revenue_views_built()
            return self.tables.has_child(table_name)
        return False

    def denied_posthog_table_scopes(self) -> set[str]:
        """The resources whose product tables access control removed from this database."""
        scopes: set[str] = {
            scope for name, scope in access_controlled_posthog_tables().items() if name in self._denied_tables
        }
        scopes |= {
            resource for resource, names in PRODUCT_RESOURCE_TABLES.items() if not self._denied_tables.isdisjoint(names)
        }
        return scopes

    def denied_system_table_reads(self) -> set[str]:
        """`system.<name>` for each scoped system table whose rows a copy of it may not show this database's principal.

        Same rule as `denied_read_scopes`: a materialized copy's rows were not narrowed to this principal's grants.
        """
        # A userless run reads a copy as it reads product tables, and what it stores is gated on these reads later.
        if self._userless:
            return set()
        names = {
            name.removeprefix(SYSTEM_TABLE_READ_PREFIX)
            for name in self._denied_tables
            if name.startswith(SYSTEM_TABLE_READ_PREFIX)
        }
        access_control = self.user_access_control
        if access_control is not None and access_control.team is not None:
            if self._stored_rows_denied_tables is None:
                self._stored_rows_denied_tables = _compute_system_table_access_decision(
                    access_control.team, access_control.user, access_control, for_stored_rows=True
                )[1]
            names |= self._stored_rows_denied_tables
        return {f"{SYSTEM_TABLE_READ_PREFIX}{name}" for name in names & set(_scoped_system_tables())}

    def is_table_access_denied(self, table_name: str | list[str]) -> bool:
        """True if access control denied this table when the HogQL database was built.
        Resolution raises the corresponding TableAccessDeniedError from get_table; this is for
        callers that need the boolean without resolving (e.g. gating writes that reference tables)."""
        if isinstance(table_name, list):
            table_name = ".".join(str(part) for part in table_name)
        if table_name in self._denied_tables:
            return True
        alias_target = self._models_aliases.get(table_name)
        return alias_target is not None and ".".join(alias_target) in self._denied_tables

    def _models_alias_node(self, table_name: list[str]) -> TableNode | None:
        # The deny check comes before the alias, so a denied query stored as `models.x` is never
        # answered by the alias of an allowed `x`.
        alias_node = self._models_alias_nodes.get(".".join(table_name))
        if alias_node is None or self.is_table_access_denied(table_name):
            return None
        return alias_node

    def shallow_copy(self) -> Database:
        """A copy that `replace_table` and `move_model` can change without changing this database.
        Every node and table stays shared until one of them replaces it."""
        copied = self.model_copy()
        copied._models_aliases = dict(self._models_aliases)
        copied._models_alias_nodes = dict(self._models_alias_nodes)
        return copied

    def replace_table(self, path: list[str], old: FieldOrTable, new: FieldOrTable) -> None:
        """Puts `new` wherever `old` is: at `path` and in any `models.` alias. Only the nodes on `path` are copied."""
        if self.tables.has_child(path) and self.tables.get_child(path).table is old:
            self.tables = _with_table(_without_table(self.tables, path, old), path, new)
        for alias, node in self._models_alias_nodes.items():
            if node.table is old:
                self._models_alias_nodes[alias] = TableNode(name=node.name, table=new)

    def move_model(self, old_name: str, new_name: str, table: FieldOrTable | None) -> None:
        """Takes the authored model stored as `old_name` off its path and its `models.` alias, and puts `table` at
        `new_name` with the alias the catalog build gives a model stored there. Only the nodes on the two paths
        are copied. Raises KeyError when `old_name` is not an authored model."""
        old_node = self.authored_model_node(old_name)
        if old_node is None:
            raise KeyError(old_name)
        new_chain = new_name.split(".")
        self.tables = _with_table(_without_table(self.tables, old_name.split("."), old_node.table), new_chain, table)
        self._models_aliases.pop(f"models.{old_name}", None)
        self._models_alias_nodes.pop(f"models.{old_name}", None)
        self._register_models_alias(new_name, TableNode(name=new_chain[-1], table=table))

    def _register_models_alias(
        self, name: str, node: TableNode | None, stored_names: Collection[str] = frozenset()
    ) -> None:
        """Gives the authored model stored as `name` its `models.<name>` alias. A reserved name gets none, and a
        model stored as `models.x` owns that name over the alias of `x`."""
        alias_chain = ["models", *name.split(".")]
        alias = ".".join(alias_chain)
        if (
            is_reserved_models_name(name)
            or is_reserved_system_name(name)
            or alias in stored_names
            or self.tables.has_child(alias_chain)
        ):
            return
        self._models_aliases[alias] = name.split(".")
        if node is not None:
            self._models_alias_nodes[alias] = node

    def authored_model_node(self, name: str) -> TableNode | None:
        """The node of the authored model stored as `name`: its `models.` alias, or its stored path when it has none."""
        alias_node = self._models_alias_nodes.get(f"models.{name}")
        if alias_node is not None:
            return alias_node
        try:
            node = self.tables.get_child(name.split("."))
        except ResolutionError:
            return None
        return node if isinstance(node.table, SavedQuery) and node.table.name == name else None

    def get_table_node(self, table_name: str | list[str]) -> TableNode:
        if isinstance(table_name, str):
            table_name = table_name.split(".")

        if isinstance(table_name, list) and len(table_name) == 1 and "." in table_name[0]:
            table_name = table_name[0].split(".")

        try:
            node = self.tables.get_child(table_name)
        except ResolutionError:
            alias_node = self._models_alias_node(table_name)
            if alias_node is None:
                raise
            return alias_node
        # A stored `models.x.y` puts a node with no table at `models.x`. That node must not hide the alias of `x`.
        if node.table is None:
            alias_node = self._models_alias_node(table_name)
            if alias_node is not None:
                return alias_node
        return node

    @property
    def warehouse_access_control_enforced(self) -> Optional[bool]:
        """Whether this build filtered warehouse tables and views by access control. None before a build."""
        return self._warehouse_access_control_enforced

    def get_table(self, table_name: str | list[str]) -> Table:
        try:
            table = cast(Table, self.get_table_node(table_name).get())
        except ResolutionError as e:
            # Unlike deferred foreign keys (whose tables are in the tree from the start), deferred
            # revenue views are absent until built, so the trigger has to fire on the failed lookup.
            if self._should_build_revenue_views_for(table_name):
                self._ensure_revenue_views_built()
                return self.get_table(table_name)
            if isinstance(table_name, list):
                table_name = ".".join(table_name)
            if self.is_table_access_denied(table_name):
                raise TableAccessDeniedError(table_name) from e
            first_sync_failed = self._first_sync_status(table_name)
            if first_sync_failed is not None:
                raise QueryError(_awaiting_first_sync_message(table_name, failed=first_sync_failed)) from e
            suggestions = self._suggest_table_names(table_name)
            suffix = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
            raise QueryError(f"Unknown table `{table_name}`.{suffix}") from e

        # First access to any warehouse table wires the deferred foreign-key joins for the whole graph.
        if not self._foreign_keys_built and self._should_build_foreign_keys_for(table_name):
            self._ensure_foreign_keys_built()

        return table

    def _should_build_foreign_keys_for(self, table_name: str | list[str]) -> bool:
        trigger_names = self._foreign_key_trigger_names
        if not trigger_names:
            return False
        name = ".".join(str(part) for part in table_name) if isinstance(table_name, list) else table_name
        # Fold case so a Snowflake reference that resolved through the case-insensitive fallback still
        # arms the build. Over-triggering only costs the build we deferred; under-triggering would drop
        # foreign-key fields the eager path had.
        return name.lower() in trigger_names

    def _should_build_revenue_views_for(self, table_name: str | list[str]) -> bool:
        if self._revenue_views_built:
            return False
        trigger_names = self._revenue_view_trigger_names
        if not trigger_names:
            return False
        # A chain element may itself contain the dotted name (the resolver passes them through
        # unsplit), so normalize to one dotted string before taking the first segment.
        name = ".".join(str(part) for part in table_name) if isinstance(table_name, list) else table_name
        # First-segment match: every deferred view name starts with its handle's prefix segment.
        # Over-triggering only costs the build we deferred.
        return name.split(".")[0].lower() in trigger_names

    def _ensure_revenue_views_built(self) -> None:
        """Build the deferred revenue-analytics views and graft them into the tree, at most once.

        Building a view resolves no tables, but the guard mirrors _ensure_foreign_keys_built: a
        failure of the pass itself keeps the work pending for retry, and concurrent query threads
        block on the lock until the builder finishes rather than observing a half-grafted tree.
        A view whose own builder raises is skipped and reported, as on the eager path. Runs when
        enumeration surfaces list tables and whenever a name under a revenue prefix fails to
        resolve, including build-time consumers such as warehouse joins and saved expressions,
        which reach the views through has_table / get_table.
        """
        if self._revenue_views_built or self._revenue_views_building_thread == threading.get_ident():
            return
        with self._revenue_views_build_lock:
            if self._revenue_views_built:
                return  # type: ignore[unreachable]
            self._revenue_views_building_thread = threading.get_ident()
            try:
                # Function-local + product import: keeps revenue analytics off the django.setup() path.
                from products.revenue_analytics.backend.views.orchestrator import (  # noqa: PLC0415
                    build_revenue_views_for_handles,
                )

                with tracer.start_as_current_span("revenue_analytics_views_deferred"):
                    views_node: TableNode = TableNode()
                    for view in build_revenue_views_for_handles(self._deferred_revenue_handles):
                        try:
                            views_node.add_child(TableNode.create_nested_for_chain(view.name.split("."), view))
                        except Exception as e:
                            capture_exception(e)
                    self._add_views(views_node)
            finally:
                self._revenue_views_building_thread = None
            self._revenue_views_built = True
            self._deferred_revenue_handles = []

    def _ensure_foreign_keys_built(self) -> None:
        """Wire the deferred Postgres foreign-key lazy joins, at most once.

        The full graph is built in a single pass (not just the accessed table) so reverse joins and
        field precedence match the eager path exactly. Resolving a foreign-key target re-enters
        get_table, so `_foreign_keys_building_thread` guards that recursion rather than the built
        flag — the work stays pending until the pass finishes, so a mid-pass failure doesn't leave a
        half-wired graph behind. Callers that swallow resolution errors retry on their next access
        instead. A database can be shared by concurrent query threads, so a thread that isn't the
        builder blocks on the lock and observes the finished graph rather than a half-wired one.
        Saved expressions were applied at build time (before this runs), so foreign keys are allowed
        to replace a colliding saved-expression field — preserving the eager "saved expressions never
        shadow a join field" invariant. Only fields saved expressions created are overridable; the
        id/timestamp mappings event modifiers write stay put, as they did in the eager order.
        """
        if self._foreign_keys_built or self._foreign_keys_building_thread == threading.get_ident():
            return
        with self._foreign_keys_build_lock:
            # Re-check under the lock: another thread may have finished the build while this one
            # waited. mypy's flow analysis cannot see cross-thread mutation.
            if self._foreign_keys_built:
                return  # type: ignore[unreachable]
            self._foreign_keys_building_thread = threading.get_ident()
            try:
                with tracer.start_as_current_span("warehouse_foreign_keys"):
                    for hogql_table, warehouse_table_model in self._deferred_foreign_key_tables:
                        add_postgres_foreign_key_lazy_joins(
                            hogql_table=hogql_table,
                            warehouse_table=warehouse_table_model,
                            database=self,
                            schemas=_get_active_external_data_schemas(warehouse_table_model),
                            overridable_expression_field_ids=self._deferred_overridable_expression_field_ids,
                        )
            finally:
                self._foreign_keys_building_thread = None
            self._foreign_keys_built = True
            self._deferred_foreign_key_tables = []

    def _first_sync_status(self, name: str) -> bool | None:
        """Whether the first sync of the table under this name failed, or None if no sync will create it.

        Loads the team's not-yet-synced names once per database, so lookups that fail in a loop cost
        one Postgres query at most. A load failure leaves the plain unknown-table error in place.
        """
        if self._first_sync_lookup_team_id is None:
            return None
        if self._tables_awaiting_first_sync is None:
            from products.warehouse_sources.backend.facade.api import tables_awaiting_first_sync  # noqa: PLC0415

            awaiting: dict[str, bool] = {}
            try:
                for table in tables_awaiting_first_sync(self._first_sync_lookup_team_id):
                    for key in (table.names.row_name, table.names.queryable_key):
                        awaiting[key] = awaiting.get(key, False) or table.first_sync_failed
            except Exception as e:
                capture_exception(e)
            self._tables_awaiting_first_sync = awaiting
        return self._tables_awaiting_first_sync.get(name)

    def _suggest_table_names(self, name: str, *, limit: int = 3) -> list[str]:
        """Return up to `limit` close matches for a mistyped table name.

        Uses a relatively strict cutoff so common exact-text assertions on
        'Unknown table `...`.' stay stable when the mistyped name has no
        realistic neighbor in the catalog.

        Builds the candidate list from the raw name caches rather than from
        `get_all_table_names()` — the latter verifies each warehouse entry by
        calling `get_table()`, which would recurse back into this helper when
        a warehouse table fails to resolve.

        A qualified name states which schema the author meant, so candidates
        outside it are dropped no matter how well the leaf scores. When no such
        schema exists, the schema itself is the likely typo, so the closest
        known schema is searched instead.
        """
        import difflib

        try:
            # A typo can miss the deferred-revenue trigger (its first segment matches no prefix),
            # so build the views here to keep them suggestable, as they were on the eager path.
            self._ensure_revenue_views_built()
            candidates = set(self.get_posthog_table_names())
            candidates.update(self._warehouse_table_names)
            candidates.update(self._warehouse_self_managed_table_names)
            candidates.update(self._view_table_names)
        except Exception:
            return []
        # Drop any candidate that matches the input — suggesting `persons` for `persons`
        # is noise, and on a direct connection the same name can exist in the broader
        # catalog without being available on the source we actually queried.
        lowered = name.casefold()
        candidates = {c for c in candidates if c.casefold() != lowered and self.has_table(c)}
        if "." not in name:
            qualified_name = f"posthog.{name}"
            try:
                qualified_node = self.get_table_node(qualified_name)
            except ResolutionError:
                pass
            else:
                if qualified_node.table is not None and not qualified_node.hidden:
                    return [qualified_name]
        prefix, dot, _ = name.rpartition(".")
        if dot:
            schema = prefix.casefold()
            if not any(c.casefold().startswith(f"{schema}.") for c in candidates):
                known = sorted({c.rpartition(".")[0].casefold() for c in candidates if "." in c})
                nearest = difflib.get_close_matches(schema, known, n=1, cutoff=0.89)
                schema = nearest[0] if nearest else schema
            candidates = {c for c in candidates if c.casefold().startswith(f"{schema}.")}
        if not candidates:
            return []
        return difflib.get_close_matches(name, sorted(candidates), n=limit, cutoff=0.7)

    def get_all_table_names(self) -> list[str]:
        # Enumeration surfaces (autocomplete, AI table listings) must see the full catalog.
        self._ensure_revenue_views_built()
        warehouse_table_names: list[str] = []
        for table_name in self._warehouse_table_names:
            try:
                table = self.get_table(table_name)
            except QueryError:
                continue

            if table.name == table_name:
                warehouse_table_names.append(table_name)

        if self._is_direct_query():
            return sorted(set(warehouse_table_names))

        return (
            self.get_posthog_table_names()
            + sorted(set(warehouse_table_names))
            + self._warehouse_self_managed_table_names
            + self._view_table_names
        )

    # These are the tables exposed via SQL editor autocomplete and data management
    def get_posthog_table_names(self, include_hidden: bool = False) -> list[str]:
        # Product tables removed for a member without access to the product are no longer root children.
        root_children = self.tables.children
        if include_hidden:
            root_keys = {name for name in ROOT_TABLES__DO_NOT_ADD_ANY_MORE.keys() if name in root_children}
            posthog_node = root_children.get("posthog")
            if posthog_node and posthog_node.children:
                posthog_only_keys = {f"posthog.{k}" for k in posthog_node.children.keys() if k not in root_keys}
            else:
                posthog_only_keys = set()
            return sorted(root_keys | posthog_only_keys)

        return [
            name for name in ("events", "groups", "persons", "sessions", "logs") if name in root_children
        ] + self.get_system_table_names()

    def get_system_table_names(self) -> list[str]:
        system_tables = self.tables.children.get("system")
        if not isinstance(system_tables, SystemTables):
            return []

        return ["query_log", *system_tables.resolve_visible_table_names()]

    def get_warehouse_table_names(self) -> list[str]:
        return self._warehouse_table_names + self._warehouse_self_managed_table_names

    def get_view_names(self) -> list[str]:
        self._ensure_revenue_views_built()
        return self._view_table_names

    def _add_warehouse_tables(self, node: TableNode):
        self.tables.merge_with(node, table_conflict_mode="override" if self._is_direct_query() else "ignore")
        self._record_table_slot_origins(node, "warehouse_table")
        for name in sorted(node.resolve_all_table_names()):
            self._warehouse_table_names.append(name)

    def _add_warehouse_self_managed_tables(self, node: TableNode):
        self.tables.merge_with(node)
        self._record_table_slot_origins(node, "self_managed_table")
        for name in sorted(node.resolve_all_table_names()):
            self._warehouse_self_managed_table_names.append(name)

    @staticmethod
    def _walk_table_slots(
        node: TableNode, path: tuple[str, ...] = ()
    ) -> Iterator[tuple[tuple[str, ...], FieldOrTable]]:
        if path and node.table is not None:
            yield path, node.table
        for child in node.children.values():
            yield from Database._walk_table_slots(child, (*path, child.name))

    def _node_at_slot(self, path: tuple[str, ...]) -> TableNode | None:
        node = self.tables
        for name in path:
            child = node.children.get(name)
            if child is None:
                return None
            node = child
        return node

    def _record_table_slot_origins(self, node: TableNode, origin: str) -> None:
        for path, table in self._walk_table_slots(node):
            installed = self._node_at_slot(path)
            if installed is not None and installed.table is table:
                self._table_slot_origins[path] = origin

    def _count_views_shadowed_by_tables(self, node: TableNode) -> None:
        shadowed: dict[str, int] = {}
        for path, _ in self._walk_table_slots(node):
            occupant = self._node_at_slot(path)
            if occupant is None or occupant.table is None:
                continue
            shadowed_by = self._table_slot_origins.get(path, "posthog_table")
            if shadowed_by == "view":
                continue
            shadowed[shadowed_by] = shadowed.get(shadowed_by, 0) + 1

        client = posthoganalytics.default_client
        if not shadowed or client is None:
            return
        try:
            for shadowed_by, count in shadowed.items():
                client.metrics.count("hogql.database.views_shadowed", count, attributes={"shadowed_by": shadowed_by})
        except Exception:
            logger.warning("hogql_views_shadowed_metric_failed", exc_info=True)

    def _add_views(self, node: TableNode):
        self._count_views_shadowed_by_tables(node)
        self.tables.merge_with(node, table_conflict_mode="ignore")
        self._record_table_slot_origins(node, "view")
        for name in sorted(node.resolve_all_table_names()):
            self._view_table_names.append(name)

    def _is_direct_query(self) -> bool:
        return self._connection_id is not None

    @property
    def organization_reads_flag_calls_from_flag_evaluations(self) -> bool:
        # create_for(include_flag_evaluations_table=False) removes the table after _fetch_sources chose to read from it.
        return self._read_flag_calls_from_flag_evaluations and self.has_table(["posthog", "flag_evaluations"])

    @property
    def organization_flag_calls_only_in_flag_evaluations(self) -> bool:
        return self._flag_calls_only_in_flag_evaluations and self.organization_reads_flag_calls_from_flag_evaluations

    @property
    def flag_calls_union_enabled(self) -> bool:
        return self._flag_calls_union_enabled and self.has_table(["posthog", "flag_evaluations"])

    @property
    def flag_calls_union_opted_in(self) -> bool:
        return self._flag_calls_union_opted_in and self.flag_calls_union_enabled

    @staticmethod
    def _is_helper_function_table(table: object) -> bool:
        return isinstance(table, FunctionCallTable) and not isinstance(table, (DirectSQLTable, PostgresTable, S3Table))

    def _remove_lazy_joins_to_disallowed_tables(self, allowed_table_names: set[str]) -> None:
        def should_keep_join(field: LazyJoin) -> bool:
            join_table = field.join_table

            if isinstance(join_table, str):
                # A denied target is absent from the schema, but its join is kept on purpose so
                # resolving the field raises TableAccessDeniedError instead of "Field not found".
                return join_table in allowed_table_names or self.is_table_access_denied(join_table)

            if self._is_helper_function_table(join_table):
                return True

            if not isinstance(join_table.name, str):
                return True

            return join_table.name in allowed_table_names

        def visit(node: TableNode) -> None:
            table = node.table
            if isinstance(table, Table):
                for field_name, field in list(table.fields.items()):
                    if isinstance(field, LazyJoin) and not should_keep_join(field):
                        del table.fields[field_name]

            for child in node.children.values():
                visit(child)

        visit(self.tables)

    def prune_to_table_names(self, allowed_table_names: set[str]) -> None:
        def prune_node(node: TableNode, chain: list[str]) -> bool:
            full_name = ".".join(chain)
            keep_table = node.table is not None and (
                full_name in allowed_table_names or (len(chain) > 0 and self._is_helper_function_table(node.table))
            )

            pruned_children: dict[str, TableNode] = {}
            for child_name, child in node.children.items():
                if prune_node(child, [*chain, child_name]):
                    pruned_children[child_name] = child
            node.children = pruned_children

            return node.name == "root" or keep_table or len(node.children) > 0

        prune_node(self.tables, [])
        self._warehouse_table_names = [name for name in self._warehouse_table_names if name in allowed_table_names]
        self._warehouse_self_managed_table_names = [
            name for name in self._warehouse_self_managed_table_names if name in allowed_table_names
        ]
        self._view_table_names = [name for name in self._view_table_names if name in allowed_table_names]
        self._models_alias_nodes = {
            alias: node
            for alias, node in self._models_alias_nodes.items()
            if ".".join(self._models_aliases[alias]) in allowed_table_names
        }
        self._remove_lazy_joins_to_disallowed_tables(allowed_table_names)

    def apply_schema_scope(self) -> None:
        if self._is_direct_query():
            # The connection's own information_schema survives the prune: it describes the connection
            # rather than reading from it, and it is how a caller discovers these table names at all.
            system_node = self.tables.children.get("system")
            catalog_table_names = set(system_node.resolve_visible_table_names()) if system_node is not None else set()
            self.prune_to_table_names(set(self._warehouse_table_names) | catalog_table_names)
            return

        allowed_table_names = set(self.tables.resolve_all_table_names())
        built_in_global_table_names = set(self.get_posthog_table_names(include_hidden=True))
        built_in_global_table_names.update(self.get_system_table_names())
        built_in_global_table_names.add("numbers")

        # Direct connections stay hidden from the default scope, but they must not evict
        # built-in PostHog tables when a direct source reuses names like `events` or `persons`.
        hidden_direct_name_collisions = self._direct_access_warehouse_table_names & built_in_global_table_names
        direct_table_names_to_hide = self._direct_access_warehouse_table_names - built_in_global_table_names
        allowed_table_names.difference_update(direct_table_names_to_hide)
        self.prune_to_table_names(allowed_table_names)
        self._warehouse_table_names = [
            name for name in self._warehouse_table_names if name not in hidden_direct_name_collisions
        ]

    def _apply_system_table_access(
        self, user_access_control: Optional[UserAccessControl], denied_system_table_names: set[str]
    ) -> None:
        """Apply the precomputed access-control decision from _compute_system_table_access_decision,
        without querying."""
        if user_access_control is not None:
            self.user_access_control = user_access_control
            self.authorization_user_id = user_access_control.user.pk
            self.authorization_team_id = user_access_control.team.pk if user_access_control.team is not None else None

        # Record only denials we actually applied, so a database without the namespace node denies nothing.
        # Bare names live under "system"; qualified ones (`posthog.trace_spans`) name their namespace.
        removed: set[str] = set()
        for name in denied_system_table_names:
            namespace, _, table_name = name.rpartition(".")
            namespace = namespace or "system"
            namespace_node = self.tables.children.get(namespace)
            if namespace_node is not None and table_name in namespace_node.children:
                del namespace_node.children[table_name]
                removed.add(f"{namespace}.{table_name}")

        self._denied_tables = removed
        self._apply_product_table_access(user_access_control)

    def _apply_product_table_access(self, user_access_control: Optional[UserAccessControl]) -> None:
        """Remove a product's tables for a user with no access to that product. Builds without a real
        user have no UserAccessControl here and keep every table, as internal product queries need them."""
        if user_access_control is None:
            return

        team = user_access_control.team
        readable = readable_product_resources(
            user_id=getattr(user_access_control.user, "pk", None),
            team_id=team.id if team is not None else None,
            user_access_control=user_access_control,
        )

        for resource, table_names in PRODUCT_RESOURCE_TABLES.items():
            if resource in readable:
                continue
            for table_name in table_names:
                *parent_path, name = table_name.split(".")
                parent: TableNode | None = self.tables
                for part in parent_path:
                    parent = parent.children.get(part) if parent is not None else None
                if parent is not None and parent.children.pop(name, None) is not None:
                    self._denied_tables.add(table_name)

    def _is_warehouse_table_denied(self, table: DataWarehouseTable) -> bool:
        """
        Returns True if the user can't query this warehouse table.
        Userless context (no UserAccessControl) fails closed - every table is denied.
        """
        uac = self.user_access_control
        if uac is not None and (
            uac.is_organization_admin or uac.check_access_level_for_object(table, required_level="viewer")
        ):
            return False

        # Add table names to denied tables so the query raises "You don't have access" instead of "Unknown table"
        self._denied_tables.add(table.name)
        self._denied_warehouse_table_ids.add(str(table.id))
        if table.external_data_source:
            for table_key in _get_warehouse_table_keys(table, direct_query=self._is_direct_query()):
                self._denied_tables.add(table_key)
        return True

    def _is_live_only_table_denied(self, schema: ExternalDataSchema) -> bool:
        """
        `_is_warehouse_table_denied` for a dual-mode table that is queryable live but has no synced table row.
        Userless context (no UserAccessControl) fails closed.
        """
        from products.warehouse_sources.backend.facade.live_queries import live_only_access_ref  # noqa: PLC0415

        uac = self.user_access_control
        if uac is not None and (
            uac.is_organization_admin or uac.check_access_level_for_ref(live_only_access_ref(schema), "viewer")
        ):
            return False

        self._denied_tables.add(schema.name)
        return True

    def _is_warehouse_view_denied(self, saved_query: Any) -> bool:
        """
        View counterpart of `_is_warehouse_table_denied`.
        Closes the gap where a user denied access to a warehouse table could otherwise SELECT
        through a non-materialized view that references it.
        Userless context (no UserAccessControl) fails closed - every view is denied.
        """
        uac = self.user_access_control
        if uac is not None and (
            uac.is_organization_admin or uac.check_access_level_for_object(saved_query, required_level="viewer")
        ):
            return False

        # Add view names to denied tables so the query raises "You don't have access" instead of "Unknown table"
        self._denied_tables.add(saved_query.name)
        self._denied_saved_query_ids.add(str(saved_query.id))
        return True

    def _is_warehouse_expression_denied(self, expression: Any) -> bool:
        """
        Expression counterpart of `_is_warehouse_view_denied`: a user denied access to a saved
        expression doesn't get its virtual field injected, so their queries see "Field not found".
        Userless context (no UserAccessControl) fails closed - every expression is denied.
        """
        uac = self.user_access_control
        return not (
            uac is not None
            and (uac.is_organization_admin or uac.check_access_level_for_object(expression, required_level="viewer"))
        )

    def _warehouse_table_ids_for(self, include_only: set[str]) -> set[str]:
        table_ids: set[str] = set()
        for name in include_only:
            try:
                schema_table = self.get_table_node(name).get()
            except ResolutionError:
                continue
            if isinstance(schema_table, S3Table) and schema_table.table_id is not None:
                table_ids.add(str(schema_table.table_id))
        return table_ids

    def _query_warehouse_tables_to_serialize(
        self, team_id: int, warehouse_table_names: list[str], include_only: set[str] | None
    ) -> list[DataWarehouseTable]:
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable  # noqa: PLC0415

        warehouse_tables_query = (
            DataWarehouseTable.raw_objects.select_related("external_data_source")
            .defer("external_data_source__job_inputs")
            # `queryable()` drops soft-deleted tables and orphans of a soft-deleted source, so an
            # orphan can't shadow the live table sharing its name in the SQL editor catalog.
            .queryable()
            .filter(team_id=team_id)
            # The catalog is built last-write-wins per table key, so order created_at ascending to
            # land the newest row last when two live tables share a name — matching tree resolution.
            .order_by("external_data_source__prefix", "external_data_source__source_type", "name", "created_at")
        )
        if self._is_direct_query():
            warehouse_tables_query = warehouse_tables_query.filter(external_data_source_id=self._connection_id)
        elif warehouse_table_names:
            warehouse_tables_query = warehouse_tables_query.filter(name__in=warehouse_table_names).exclude(
                external_data_source__access_method=ExternalDataSourceAccessMethod.DIRECT
            )
        else:
            warehouse_tables_query = warehouse_tables_query.none()

        if include_only:
            table_ids = self._warehouse_table_ids_for(include_only)
            warehouse_tables_query = warehouse_tables_query.filter(Q(name__in=include_only) | Q(id__in=table_ids))

        warehouse_tables = list(warehouse_tables_query.all())
        _preload_active_external_data_schemas(warehouse_tables)
        return warehouse_tables

    def _built_warehouse_tables_to_serialize(
        self, built_tables: list[DataWarehouseTable], warehouse_table_names: list[str], include_only: set[str] | None
    ) -> list[DataWarehouseTable]:
        names = set(warehouse_table_names)
        table_ids = self._warehouse_table_ids_for(include_only) if include_only else set()
        selected = [
            table
            for table in built_tables
            if table.name in names and (not include_only or table.name in include_only or str(table.id) in table_ids)
        ]
        return sorted(selected, key=_serialization_order)

    @tracer.start_as_current_span("serialize_hogql_database")
    def serialize(
        self,
        context: HogQLContext,
        include_only: set[str] | None = None,
        include_hidden_posthog_tables: bool = False,
        include_fields: bool = True,
    ) -> dict[str, DatabaseSchemaTable]:
        # The schema browser and editor list every table, so deferred revenue views must exist
        # here. A partial request (the sidebar hydrating one table's fields) skips the build
        # unless a requested name falls under a revenue prefix.
        if include_only is None or any(self._should_build_revenue_views_for(name) for name in include_only):
            self._ensure_revenue_views_built()
        from posthog.schema import (  # noqa: PLC0415
            DatabaseSchemaDataWarehouseTable,
            DatabaseSchemaEndpointTable,
            DatabaseSchemaManagedViewTable,
            DatabaseSchemaPostHogTable,
            DatabaseSchemaSchema,
            DatabaseSchemaSource,
            DatabaseSchemaSystemTable,
            DatabaseSchemaViewTable,
            HogQLQuery,
        )

        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415
        from products.revenue_analytics.backend.views import RevenueAnalyticsBaseView  # noqa: PLC0415
        from products.warehouse_sources.backend.facade.models import (  # noqa: PLC0415
            ExternalDataSource,
            latest_completed_job_prefetch,
        )

        tables: dict[str, DatabaseSchemaTable] = {}

        if context.team_id is None:
            raise ResolutionError("Must provide team_id to serialize database")

        certifications_by_table_id, certifications_by_saved_query_id = _settled_catalog_certifications(context)

        # PostHog tables
        posthog_table_names = (
            []
            if self._is_direct_query()
            else self.get_posthog_table_names(include_hidden=include_hidden_posthog_tables)
        )
        for table_name in posthog_table_names:
            # A hidden table stays readable by name, but the schema leaves it out.
            if (include_only and table_name not in include_only) or self.get_table_node(table_name).hidden:
                continue

            fields_dict: dict[str, DatabaseSchemaField] = {}
            table = self.get_table(table_name)
            table_description = table.description if isinstance(table, Table) else None
            if include_fields:
                field_input: dict[str, Any] = {}
                if isinstance(table, Table):
                    field_input = _schema_field_input(table)

                fields = serialize_fields(field_input, context, table_name.split("."), table_type="posthog")
                fields_dict = {field.name: field for field in fields}
            tables[table_name] = DatabaseSchemaPostHogTable(
                fields=fields_dict, id=table_name, name=table_name, description=table_description
            )

        # System tables
        system_tables = [] if self._is_direct_query() else self.get_system_table_names()
        for table_key in system_tables:
            if include_only and table_key not in include_only:
                continue

            fields_dict = {}
            table = self.get_table(table_key)
            table_description = table.description if isinstance(table, Table) else None
            if include_fields:
                system_field_input: dict[str, Any] = {}
                if isinstance(table, Table):
                    system_field_input = _schema_field_input(table)

                fields = serialize_fields(system_field_input, context, table_key.split("."), table_type="posthog")
                fields_dict = {field.name: field for field in fields}
            tables[table_key] = DatabaseSchemaSystemTable(
                fields=fields_dict, id=table_key, name=table_key, description=table_description
            )

        # Data Warehouse Tables and Views - Fetch all related data in one go
        warehouse_table_names = self.get_warehouse_table_names()
        # Raw name cache, not get_view_names(): whether deferred revenue views belong in this
        # serialization was decided once at the top, and get_view_names would force the build.
        views = [] if self._is_direct_query() else list(self._view_table_names)
        if include_only:
            views = [name for name in views if name in include_only]

        if self._warehouse_table_models is None:
            warehouse_tables_with_data = self._query_warehouse_tables_to_serialize(
                context.team_id, warehouse_table_names, include_only
            )
        else:
            warehouse_tables_with_data = self._built_warehouse_tables_to_serialize(
                self._warehouse_table_models, warehouse_table_names, include_only
            )
        prefetch_related_objects(
            warehouse_tables_with_data,
            latest_completed_job_prefetch(
                context.team_id,
                "external_data_source__jobs",
                to_attr="latest_completed_job",
                source_ids={
                    table.external_data_source_id
                    for table in warehouse_tables_with_data
                    if table.external_data_source_id
                },
            ),
        )
        if self._is_direct_query():
            warehouse_tables_with_data = [
                warehouse_table
                for warehouse_table in warehouse_tables_with_data
                if _should_include_connection_table(
                    warehouse_table,
                    connection_id=cast(str, self._connection_id),
                )
            ]
        allowed_warehouse_table_names = set(warehouse_table_names) if self._is_direct_query() else None

        # Process warehouse tables
        for warehouse_table in warehouse_tables_with_data:
            # Get schema from prefetched data
            schema_data = _get_active_external_data_schemas(warehouse_table)
            if not schema_data:
                schema = None
            else:
                db_schema = schema_data[0]
                schema = DatabaseSchemaSchema(
                    id=str(db_schema.id),
                    name=db_schema.name,
                    should_sync=db_schema.should_sync,
                    incremental=db_schema.is_incremental or db_schema.is_webhook,
                    status=db_schema.status,
                    last_synced_at=str(db_schema.last_synced_at) if db_schema.last_synced_at else None,
                )

            # Get source from prefetched data
            if warehouse_table.external_data_source is None:
                source = None
            else:
                db_source = warehouse_table.external_data_source
                latest_completed_run = (
                    db_source.latest_completed_job[0]
                    if hasattr(db_source, "latest_completed_job") and db_source.latest_completed_job
                    else None
                )
                source = DatabaseSchemaSource(
                    id=str(db_source.id),
                    status=db_source.status,
                    source_type=db_source.source_type,
                    access_method=db_source.access_method,
                    prefix=db_source.prefix or "",
                    last_synced_at=str(latest_completed_run.created_at) if latest_completed_run else None,
                )

            for table_key in _get_warehouse_table_keys(warehouse_table, direct_query=self._is_direct_query()):
                if allowed_warehouse_table_names is not None and table_key not in allowed_warehouse_table_names:
                    continue

                # Warehouse tables are queryable by their dotted key (`zendesk.groups`) or their raw
                # underscore name (`zendesk_groups`); honor either form in `include_only`.
                if include_only and table_key not in include_only and warehouse_table.name not in include_only:
                    continue

                try:
                    fields_dict = {}
                    if include_fields:
                        field_input = {}
                        table = self.get_table(table_key)
                        if isinstance(table, Table):
                            field_input = table.fields

                        fields = serialize_fields(
                            field_input, context, table_key.split("."), warehouse_table.columns, table_type="external"
                        )
                        fields_dict = {field.name: field for field in fields}

                    # The table is also queryable by its raw underscore name, which is registered
                    # separately from the dotted `table_key`. Surface it so search matches either form.
                    search_aliases = [warehouse_table.name] if warehouse_table.name != table_key else None

                    tables[table_key] = DatabaseSchemaDataWarehouseTable(
                        fields=fields_dict,
                        id=str(warehouse_table.id),
                        name=table_key,
                        search_aliases=search_aliases,
                        format=warehouse_table.format,
                        url_pattern=warehouse_table.url_pattern,
                        schema=schema,
                        source=source,
                        row_count=warehouse_table.row_count,
                        certification=certifications_by_table_id.get(str(warehouse_table.id)),
                    )
                except (QueryError, ResolutionError) as e:
                    logger.warning(
                        f"Failed to serialize data warehouse table '{table_key}': {str(e)}",
                        exc_info=True,
                    )
                    self._serialization_errors[table_key] = str(e)
                    continue

        # Dual-mode: a synced source queried live has no physical direct rows — the loop above yields
        # nothing for it — so emit one entry per schema row backing a virtual table.
        if self._is_direct_query():
            # Function-local: keeps the direct-SQL driver imports off the django.setup() path.
            from posthog.hogql.direct_sql.capability import is_direct_capable  # noqa: PLC0415

            connection_id = self._connection_id
            assert connection_id is not None  # guaranteed by _is_direct_query()
            dual_source = (
                ExternalDataSource.objects.filter(team_id=context.team_id, id=connection_id)
                .exclude(deleted=True)
                .select_related(None)
                .defer("job_inputs")
                .first()
            )
            if (
                dual_source is not None
                and dual_source.access_method != ExternalDataSourceAccessMethod.DIRECT
                and is_direct_capable(dual_source)
            ):
                latest_completed_job = (
                    dual_source.jobs.filter(team_id=context.team_id, status="Completed").order_by("-created_at").first()
                )
                virtual_source = DatabaseSchemaSource(
                    id=str(dual_source.id),
                    status=dual_source.status,
                    source_type=dual_source.source_type,
                    access_method=dual_source.access_method,
                    prefix=dual_source.prefix or "",
                    last_synced_at=str(latest_completed_job.created_at) if latest_completed_job else None,
                )
                # Same selection as the build path (eligible_direct_query_schemas), so the catalog
                # and the built tables can't drift.
                from products.data_warehouse.backend.facade.direct_query import (  # noqa: PLC0415
                    eligible_direct_query_schemas,
                )

                for schema_row in eligible_direct_query_schemas(context.team_id, connection_id):
                    table_key = schema_row.name
                    if include_only and table_key not in include_only:
                        continue
                    try:
                        table = self.get_table(table_key)
                    except QueryError:
                        # Not built for this connection (unusable columns, or access-denied).
                        continue

                    dual_fields_dict: dict[str, DatabaseSchemaField] = {}
                    if include_fields:
                        fields = serialize_fields(table.fields, context, table_key.split("."), table_type="external")
                        dual_fields_dict = {field.name: field for field in fields}
                    tables[table_key] = DatabaseSchemaDataWarehouseTable(
                        fields=dual_fields_dict,
                        id=str(schema_row.id),
                        name=table_key,
                        schema=DatabaseSchemaSchema(
                            id=str(schema_row.id),
                            name=schema_row.name,
                            should_sync=schema_row.should_sync,
                            incremental=schema_row.is_incremental or schema_row.is_webhook,
                            status=schema_row.status,
                            last_synced_at=str(schema_row.last_synced_at) if schema_row.last_synced_at else None,
                        ),
                        source=virtual_source,
                    )

        # Fetch all views in a single query
        all_views = (
            DataWarehouseSavedQuery.objects.select_related("table")
            .exclude(deleted=True)
            .filter(team_id=context.team_id, name__in=views)
            .all()
            if views
            else []
        )

        # Process views using prefetched data
        views_dict = {view.name: view for view in all_views}
        for view_name in views:
            if include_only and view_name not in include_only:
                continue

            try:
                view = self.get_table(view_name)
            except QueryError:
                continue

            fields_dict = {}
            if include_fields:
                fields = serialize_fields(view.fields, context, view_name.split("."), table_type="external")
                fields_dict = {field.name: field for field in fields}

            if isinstance(view, RevenueAnalyticsBaseView):
                tables[view_name] = DatabaseSchemaManagedViewTable(
                    fields=fields_dict,
                    id=view.name,  # We don't have a UUID for revenue views because they're not saved, just reuse the name
                    name=view.name,
                    kind=view.DATABASE_SCHEMA_TABLE_KIND,
                    source_id=view.source_id,
                    query=HogQLQuery(query=view.query),
                )

                continue

            saved_query = views_dict.get(view_name)

            if not saved_query:
                continue

            row_count: int | None = None
            if saved_query.table:
                row_count = saved_query.table.row_count

            if saved_query and saved_query.origin == DataWarehouseSavedQuery.Origin.ENDPOINT:
                tables[view_name] = DatabaseSchemaEndpointTable(
                    fields=fields_dict,
                    id=str(saved_query.pk),
                    name=view_name,
                    query=HogQLQuery(query=saved_query.query["query"]),  # type: ignore[index]
                    row_count=row_count,
                    status=saved_query.status,
                    certification=certifications_by_saved_query_id.get(str(saved_query.pk)),
                )
                continue

            tables[view_name] = DatabaseSchemaViewTable(
                fields=fields_dict,
                id=str(saved_query.pk),
                name=view_name,
                query=HogQLQuery(query=saved_query.query["query"]),  # type: ignore[index]
                row_count=row_count,
                certification=certifications_by_saved_query_id.get(str(saved_query.pk)),
            )

        return tables

    @staticmethod
    def create_for(
        team_id: int | None = None,
        *,
        team: Optional[Team] = None,
        user: Optional[User | SyntheticUser | SharedLinkUser] = None,
        user_access_control: Optional[UserAccessControl] = None,
        modifiers: HogQLQueryModifiers | None = None,
        timings: HogQLTimings | None = None,
        connection_id: str | None = None,
        bypass_warehouse_access_control: bool = False,
        build_postgres_foreign_keys: bool = True,
        use_cached_sources: bool = False,
        trigger: str = "direct",
        allowed_system_tables: Collection[str] | None = None,
        schema_table_names: set[str] | None = None,
        include_flag_evaluations_table: bool | None = None,
    ) -> Database:
        """Build a query catalog, or a reduced catalog for schema serialization only.

        Inside a `sharing_databases` scope, calls with the same catalog inputs get one shared Database.
        Query execution must omit schema_table_names because it can prune unrelated warehouse tables.
        ``include_flag_evaluations_table`` overrides the organization's flag_evaluations mode, which decides
        whether ``posthog.flag_evaluations`` is in the catalog. None follows the mode.
        """
        build = partial(
            Database._build_for,
            team_id,
            team=team,
            user=user,
            user_access_control=user_access_control,
            modifiers=modifiers,
            timings=timings,
            connection_id=connection_id,
            bypass_warehouse_access_control=bypass_warehouse_access_control,
            build_postgres_foreign_keys=build_postgres_foreign_keys,
            use_cached_sources=use_cached_sources,
            trigger=trigger,
            allowed_system_tables=allowed_system_tables,
            schema_table_names=schema_table_names,
            include_flag_evaluations_table=include_flag_evaluations_table,
        )
        shared = current_shared_databases()
        if shared is None or (team_id is not None and team is not None and team_id != team.pk):
            # A mismatched pair builds alone so _build_for raises, as it would outside a scope.
            return build()
        key = shared_database_key(
            team=team,
            user=user,
            user_access_control=user_access_control,
            # Read per call, as a fresh build does, so a catalog built before enforcement turned on is not reused.
            warehouse_access_control_enforced=team is not None and _evaluate_warehouse_access_control_flag(team),
            modifiers=modifiers,
            connection_id=connection_id,
            bypass_warehouse_access_control=bypass_warehouse_access_control,
            build_postgres_foreign_keys=build_postgres_foreign_keys,
            use_cached_sources=use_cached_sources,
            allowed_system_tables=allowed_system_tables,
            schema_table_names=schema_table_names,
            include_flag_evaluations_table=include_flag_evaluations_table,
        )
        if key is None:
            return build()
        return shared.get_or_build(key, build)

    @staticmethod
    @tracer.start_as_current_span("create_hogql_database")  # Legacy name to keep backwards compatibility
    def _build_for(
        team_id: int | None = None,
        *,
        team: Optional[Team] = None,
        user: Optional[User | SyntheticUser | SharedLinkUser] = None,
        user_access_control: Optional[UserAccessControl] = None,
        modifiers: HogQLQueryModifiers | None = None,
        timings: HogQLTimings | None = None,
        connection_id: str | None = None,
        bypass_warehouse_access_control: bool = False,
        build_postgres_foreign_keys: bool = True,
        use_cached_sources: bool = False,
        trigger: str = "direct",
        allowed_system_tables: Collection[str] | None = None,
        schema_table_names: set[str] | None = None,
        include_flag_evaluations_table: bool | None = None,
    ) -> Database:
        """Build a query catalog. See create_for.

        Query execution must omit schema_table_names because it can prune unrelated warehouse tables.
        ``include_flag_evaluations_table`` overrides the organization's flag_evaluations mode, which decides
        whether ``posthog.flag_evaluations`` is in the catalog. None follows the mode.
        """
        build_started = time.perf_counter()

        if timings is None:
            timings = HogQLTimings()

        HOGQL_DATABASE_BUILD_TOTAL.labels(trigger=trigger).inc()
        trace.get_current_span().set_attribute("trigger", str(trigger))

        cache_key = None
        if use_cached_sources and not schema_table_names:
            cache_key = Database._sources_cache_key(
                team=team,
                user=user,
                user_access_control=user_access_control,
                modifiers=modifiers,
                connection_id=connection_id,
                bypass_warehouse_access_control=bypass_warehouse_access_control,
                allowed_system_tables=allowed_system_tables,
            )
            if cache_key is None:
                SOURCES_CACHE_EVENTS.labels(result="bypass").inc()

        def fetch_fresh() -> HogQLDatabaseSources:
            with _OTEL_DATABASE.timed_histogram_twin(HOGQL_DATABASE_BUILD_DURATION_SECONDS, {"phase": "fetch_sources"}):
                return Database._fetch_sources(
                    team_id,
                    team=team,
                    user=user,
                    user_access_control=user_access_control,
                    modifiers=modifiers,
                    timings=timings,
                    connection_id=connection_id,
                    bypass_warehouse_access_control=bypass_warehouse_access_control,
                    allowed_system_tables=allowed_system_tables,
                    # Cached sources store built views: the cache serves editor assist, which
                    # enumerates every table on each request, so deferral would rebuild the views
                    # per request instead of amortizing them across the TTL.
                    defer_revenue_views=cache_key is None,
                    schema_table_names=schema_table_names,
                )

        if cache_key is None:
            sources = fetch_fresh()
        else:
            cached_sources = get_or_fetch_sources(cache_key, fetch_fresh)
            # Entries are shared across users; the access-control decision is recomputed per
            # request so a permission change applies immediately, never after the TTL.
            fresh_access_control, fresh_denied = _compute_system_table_access_decision(cast("Team", team), user)
            sources = cached_sources.copy_for_request(
                cast("Team", team),
                user,
                user_access_control=fresh_access_control,
                denied_system_table_names=fresh_denied,
            )
            # Enforcement flags must not ride the cached bundle either (see
            # _evaluate_warehouse_access_control_flag); recompute per request.
            sources = dataclasses.replace(
                sources,
                is_hogql_warehouse_access_control_enabled=_evaluate_warehouse_access_control_flag(cast("Team", team)),
            )
        if include_flag_evaluations_table is not None:
            # A direct-connection catalog has no "posthog" node to hold the table.
            sources = dataclasses.replace(
                sources, include_flag_evaluations_table=include_flag_evaluations_table and connection_id is None
            )

        with _OTEL_DATABASE.timed_histogram_twin(
            HOGQL_DATABASE_BUILD_DURATION_SECONDS, {"phase": "build_from_sources"}
        ):
            database = Database._build_from_sources(
                sources, timings=timings, build_postgres_foreign_keys=build_postgres_foreign_keys
            )
        if cache_key is None and connection_id is None:
            database._warehouse_table_models = sources.warehouse_tables

        total_seconds = time.perf_counter() - build_started
        HOGQL_DATABASE_BUILD_DURATION_SECONDS.labels(phase="total").observe(total_seconds)
        _OTEL_DATABASE.record_histogram_twin(HOGQL_DATABASE_BUILD_DURATION_SECONDS, total_seconds, {"phase": "total"})
        return database

    @staticmethod
    def _sources_cache_key(
        *,
        team: Optional[Team],
        user: Optional[User | SyntheticUser | SharedLinkUser],
        user_access_control: Optional[UserAccessControl],
        modifiers: HogQLQueryModifiers | None,
        connection_id: str | None,
        bypass_warehouse_access_control: bool,
        allowed_system_tables: Collection[str] | None,
    ) -> SourcesCacheKey | None:
        """The cache key for this build, or None when the build must fetch fresh sources.

        The key is team-scoped: entries hold only team-level catalog rows, and the per-user
        access-control decision is recomputed on every handout. Only real users (or no user)
        hit the cache: SyntheticUser/SharedLinkUser carry request-specific access semantics.
        A preloaded user_access_control or an allowed_system_tables override is likewise
        per-request state, so those bypass too.
        """
        from posthog.models.user import User  # noqa: PLC0415 — keeps the Django ORM off this module's import path

        if team is None or user_access_control is not None or allowed_system_tables:
            return None
        if user is not None and not isinstance(user, User):
            return None
        normalized_modifiers = create_default_modifiers_for_team(team, modifiers)
        return SourcesCacheKey(
            team_id=team.pk,
            connection_id=connection_id,
            modifiers_fingerprint=modifiers_fingerprint(normalized_modifiers),
            bypass_warehouse_access_control=bypass_warehouse_access_control,
        )

    @staticmethod
    def create_for_posthog_tables(
        team: Team,
        *,
        modifiers: HogQLQueryModifiers | None = None,
        timings: HogQLTimings | None = None,
        group_types: Sequence[dict[str, Any]] = (),
        mcp_custom_harness_rules: Sequence[CustomHarnessRule] = (),
    ) -> Database:
        """PostHog's built-in tables only, wired for the team's modifiers.

        For internal queries that touch only built-in tables. It has no warehouse tables, views, or
        joins, no group-type tables, and no per-user access control, so it must never serve
        user-written HogQL. Every access-controlled or entitlement-gated system table is removed up
        front, so a query that names one fails with TableAccessDeniedError instead of reading rows
        unchecked. create_for runs a dozen Postgres queries and feature-flag checks that such a
        query never uses; on teams with many warehouse tables that costs more than the query.
        This build reads only the organization's flag_evaluations config, so a query reads
        `$feature_flag_called` from the same tables as it would on create_for.
        A caller that needs group-type fields or MCP harness labels fetches them and passes them in."""
        if timings is None:
            timings = HogQLTimings()
        with timings.measure("modifiers"):
            modifiers = create_default_modifiers_for_team(team, modifiers)
        with timings.measure("flag_calls"):
            flag_calls = _resolve_flag_call_catalog(team, is_direct_query=False)
        sources = HogQLDatabaseSources(
            team=team,
            user=None,
            connection_id=None,
            modifiers=modifiers,
            is_managed_viewset_enabled=False,
            is_hogql_warehouse_access_control_enabled=False,
            is_billing_usage_records_enabled=False,
            bypass_warehouse_access_control=False,
            direct_connection_metadata=None,
            user_access_control=None,
            denied_system_table_names=set(_scoped_system_tables()) | set(_system_table_required_features()),
            include_flag_evaluations_table=flag_calls.include_flag_evaluations_table,
            read_flag_calls_from_flag_evaluations=flag_calls.read_flag_calls_from_flag_evaluations,
            flag_calls_only_in_flag_evaluations=flag_calls.flag_calls_only_in_flag_evaluations,
            flag_calls_union_enabled=flag_calls.flag_calls_union_enabled,
            flag_calls_union_opted_in=flag_calls.flag_calls_union_opted_in,
            group_types=list(group_types),
            mcp_custom_harness_rules=tuple(mcp_custom_harness_rules),
            saved_queries=[],
            endpoint_saved_queries=[],
            revenue_views=[],
            revenue_source_handles=[],
            warehouse_tables=[],
            data_warehouse_joins=[],
            data_warehouse_expressions=[],
            event_modifier_saved_queries={},
        )
        return Database._build_from_sources(sources, timings=timings)

    @staticmethod
    def _fetch_sources(
        team_id: int | None = None,
        *,
        team: Optional[Team] = None,
        user: Optional[User | SyntheticUser | SharedLinkUser] = None,
        user_access_control: Optional[UserAccessControl] = None,
        modifiers: HogQLQueryModifiers | None = None,
        timings: HogQLTimings | None = None,
        connection_id: str | None = None,
        bypass_warehouse_access_control: bool = False,
        allowed_system_tables: Collection[str] | None = None,
        defer_revenue_views: bool = True,
        schema_table_names: set[str] | None = None,
    ) -> HogQLDatabaseSources:
        """Run every Postgres query / feature-flag check / external request needed to build the
        database, returning a bundle that Database._build_from_sources turns into tables with no I/O."""
        if timings is None:
            timings = HogQLTimings()

        db_span = trace.get_current_span()

        # Lazy imports keep the Django ORM off this module's import path.
        from posthog.models.group_type_mapping import get_group_types_for_project  # noqa: PLC0415
        from posthog.models.team.team import Team  # noqa: PLC0415
        from posthog.shared_link_user import SharedLinkUser  # noqa: PLC0415

        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415
        from products.data_tools.backend.models.expression import DataWarehouseExpression  # noqa: PLC0415
        from products.data_tools.backend.models.join import DataWarehouseJoin  # noqa: PLC0415
        from products.mcp_analytics.backend.facade.api import custom_harness_rules  # noqa: PLC0415
        from products.warehouse_sources.backend.facade.models import (  # noqa: PLC0415
            DataWarehouseTable,
            ExternalDataSource,
        )
        from products.warehouse_sources.backend.facade.source_inputs import (  # noqa: PLC0415 - avoids the model import cycle
            SourceInputsStore,
        )
        from products.warehouse_sources.backend.facade.types import ManagedWarehouseSQLMode  # noqa: PLC0415

        with timings.measure("team", emit_span=True):
            if team_id is None and team is None:
                raise ValueError("Either team_id or team must be provided")

            if team is not None and team_id is not None and team.pk != team_id:
                raise ValueError("team_id and team must be the same")

            if team is None:
                try:
                    team = Team.objects.get(pk=team_id)
                except Team.DoesNotExist:
                    raise QueryError(f"Team with id {team_id} does not exist") from None

            # Team is definitely not None at this point, make mypy believe that
            team = cast("Team", team)

            db_span.set_attribute("team_id", team.pk)

        is_direct_query = connection_id is not None

        with timings.measure("feature_flags", emit_span=True):
            is_managed_viewset_enabled = _is_managed_viewset_enabled(team)

            flag_calls = _resolve_flag_call_catalog(team, is_direct_query=is_direct_query)

        with timings.measure("database", emit_span=True):
            # Function-local: keeps the direct-SQL driver imports off the django.setup() path.
            from posthog.hogql.direct_sql.capability import is_direct_capable  # noqa: PLC0415

            from products.warehouse_sources.backend.facade.models import (  # noqa: PLC0415
                source_has_column_restricted_schemas,
            )

            direct_connection_metadata: dict[str, Any] | None = None
            is_managed_warehouse_connection = False
            # Dual-mode: a synced source queried live builds virtual tables from schema metadata.
            virtual_source: ExternalDataSource | None = None
            if connection_id is not None:
                direct_source = (
                    ExternalDataSource.objects.filter(
                        team_id=team.pk,
                        id=connection_id,
                    )
                    .exclude(deleted=True)
                    .select_related(None)
                    # job_inputs stays deferred (Fernet decrypt); only the virtual builder reads it.
                    .defer("job_inputs")
                    .first()
                )
                if direct_source is not None and (
                    direct_source.access_method == ExternalDataSourceAccessMethod.DIRECT
                    or is_direct_capable(direct_source)
                ):
                    if direct_source.has_managed_warehouse_prefix:
                        managed_warehouse_sql_mode = direct_source.managed_warehouse_sql_mode
                        if managed_warehouse_sql_mode == ManagedWarehouseSQLMode.UNAVAILABLE:
                            raise QueryError(
                                "This managed warehouse connection isn't available. Select another connection and try again."
                            )
                        is_managed_warehouse_connection = managed_warehouse_sql_mode == ManagedWarehouseSQLMode.BUILT_IN
                    direct_connection_metadata = direct_source.connection_metadata
                    is_pure_direct = direct_source.access_method == ExternalDataSourceAccessMethod.DIRECT
                    # A capable non-DIRECT (synced) source drives the dual-mode virtual-table path.
                    if not is_pure_direct:
                        virtual_source = direct_source
                    # A DIRECT source has full database access by design, unless its column picker hides
                    # columns: an introspected function such as query_to_xml would read them anyway.
                    if not is_pure_direct or source_has_column_restricted_schemas(direct_source.id, team.pk):
                        # Dual-mode live queries run under warehouse table-level access control. The
                        # introspected `available_functions` (scalar passthrough, e.g. query_to_xml) and
                        # `available_table_functions` (FROM func() via OpaqueFunctionCallTable) both let a
                        # user execute arbitrary SQL against the upstream DB, bypassing the table selection /
                        # row-filter / column / warehouse-object checks enforced when virtual tables are
                        # built. Drop both so only built-in safe functions pass through.
                        introspected_function_keys = {"available_functions", "available_table_functions"}
                        if isinstance(direct_connection_metadata, dict) and (
                            introspected_function_keys & direct_connection_metadata.keys()
                        ):
                            direct_connection_metadata = {
                                key: value
                                for key, value in direct_connection_metadata.items()
                                if key not in introspected_function_keys
                            }

        with timings.measure("filter_system_tables_for_user", emit_span=True):
            # System-table access control always applies; Only warehouse table/view support bypass.
            # Pass the caller's user_access_control through: when already preloaded it's reused, so the
            # bulk access-control fetch happens once per run instead of once per database build.
            user_access_control, denied_system_table_names = _compute_system_table_access_decision(
                team, user, user_access_control, allowed_system_tables
            )

        is_hogql_warehouse_access_control_enabled = _evaluate_warehouse_access_control_flag(team)

        with timings.measure("modifiers", emit_span=True):
            modifiers = create_default_modifiers_for_team(team, modifiers)

        with timings.measure("group_type_mapping", emit_span=True):
            group_types: list[dict[str, Any]] = (
                [] if is_direct_query else list(get_group_types_for_project(team.project_id))
            )

        with timings.measure("mcp_custom_harnesses", emit_span=True):
            mcp_custom_harness_rules = () if is_direct_query else custom_harness_rules(team)

        with timings.measure("data_warehouse_saved_query", emit_span=True):
            saved_queries: list[DataWarehouseSavedQuery] = []
            all_saved_queries: list[DataWarehouseSavedQuery] = []
            # Direct-connection queries do not expose saved queries.
            if not is_direct_query:
                with timings.measure("select"):
                    queryset = (
                        DataWarehouseSavedQuery.objects.filter(team_id=team.pk)
                        .exclude(deleted=True)
                        .order_by("name")
                        # credential attached in bulk below, not joined per row; the access-control
                        # creator check compares created_by_id, so created_by is not joined either
                        .select_related("table", "managed_viewset")
                    )
                    all_saved_queries = list(queryset)
                    saved_queries = [
                        sq
                        for sq in all_saved_queries
                        if (is_managed_viewset_enabled or sq.managed_viewset_id is None)
                        and sq.engine.referenceable_from_clickhouse.available
                    ]

        with timings.measure("endpoint_saved_query", emit_span=True):
            # Endpoint-origin rows are a subset of the non-deleted saved queries fetched above,
            # so derive them in memory instead of issuing a second per-request query.
            endpoint_saved_queries: list[DataWarehouseSavedQuery] = [
                sq for sq in all_saved_queries if sq.origin == DataWarehouseSavedQuery.Origin.ENDPOINT
            ]

        with timings.measure("revenue_analytics_views", emit_span=True):
            revenue_views: list[RevenueAnalyticsBaseView] = []
            revenue_source_handles: list[SourceHandle] = []
            if not is_direct_query:
                try:
                    if not is_managed_viewset_enabled:
                        # Building a view runs the full HogQL printer per view kind per source, on
                        # every build, whether or not the query touches a revenue table. Fetch only
                        # the handles here and let the first revenue-table access build the views
                        # (see _ensure_revenue_views_built).
                        # Function-local: keeps the Django model import off the django.setup() path.
                        from posthog.models.instance_setting import get_instance_setting  # noqa: PLC0415

                        from products.revenue_analytics.backend.views.orchestrator import (  # noqa: PLC0415
                            build_all_revenue_analytics_views,
                            list_revenue_source_handles,
                        )

                        if defer_revenue_views and get_instance_setting("HOGQL_DEFERRED_REVENUE_VIEWS_ENABLED"):
                            revenue_source_handles = list_revenue_source_handles(team, timings)
                        else:
                            revenue_views = list(build_all_revenue_analytics_views(team, timings))
                except Exception as e:
                    capture_exception(e)

        # Materialized views store their backing table under the saved-query-specific S3 path.
        # Exclude that private storage table so the view owns access control, even after a rename.
        backing_table_ids = {
            sq.table_id
            for sq in (*all_saved_queries, *endpoint_saved_queries)
            if sq.table_id is not None and sq.table is not None and sq.folder_path in sq.table.url_pattern
        }

        with timings.measure("data_warehouse_joins", emit_span=True):
            data_warehouse_joins = list(DataWarehouseJoin.objects.filter(team_id=team.pk).exclude(deleted=True))

        with timings.measure("data_warehouse_expressions", emit_span=True):
            # canonical=True with the already-loaded team: for_team's own resolution queries the
            # default DB, which some callers (e.g. ClickHouse-backed tests) can't reach.
            expressions_query = DataWarehouseExpression.objects.for_team(
                team.parent_team_id or team.pk, canonical=True
            ).exclude(deleted=True)
            # An expression is scoped either to one connection's direct-query database or to the
            # default warehouse database; never both.
            if is_direct_query:
                expressions_query = expressions_query.filter(connection_id=connection_id)
            else:
                expressions_query = expressions_query.filter(connection_id__isnull=True)
            data_warehouse_expressions = list(expressions_query)

        virtual_schemas: list[ExternalDataSchema] = []
        with timings.measure("data_warehouse_tables", emit_span=True):
            if virtual_source is not None:
                # Dual-mode: the source's physical rows are synced S3 copies, deliberately excluded
                # from the direct catalog. The build derives virtual tables from schema rows instead.
                warehouse_tables: list[DataWarehouseTable] = []
                # The virtual builder reads job_inputs (deferred above); hydrate it here so the
                # build phase stays query-free.
                SourceInputsStore.preload([virtual_source])
                SourceInputsStore.load(virtual_source)
                with timings.measure("select_virtual_schemas", emit_span=True):
                    # Function-local: keeps the direct-SQL driver imports off the django.setup() path.
                    from products.data_warehouse.backend.facade.direct_query import (  # noqa: PLC0415
                        eligible_direct_query_schemas,
                    )

                    virtual_schemas = eligible_direct_query_schemas(team.pk, cast(str, connection_id))
            else:
                with timings.measure("select", emit_span=True):
                    tables_query = (
                        # `queryable()` drops soft-deleted tables and orphans left by a soft-deleted
                        # source, so an orphan can't shadow the live table sharing its name.
                        DataWarehouseTable.raw_objects.filter(team_id=team.pk)
                        .queryable()
                        # created_by is not joined: the access-control creator check compares created_by_id.
                        # credential/external_data_source attached in bulk below, not joined per row; the
                        # access_method filter still joins the source for its WHERE without hydrating it.
                        # Deterministic tiebreak when two live tables share a name: newest wins, since
                        # name collisions resolve first-come-first-served when added to the table tree.
                        .order_by("-created_at")
                    )
                    if backing_table_ids:
                        tables_query = tables_query.exclude(id__in=backing_table_ids)
                    if is_direct_query:
                        tables_query = tables_query.filter(external_data_source_id=connection_id)
                    else:
                        tables_query = tables_query.exclude(
                            external_data_source__access_method=ExternalDataSourceAccessMethod.DIRECT
                        )

                    if schema_table_names and not is_direct_query and not modifiers.dataWarehouseEventsModifiers:
                        catalog = list(
                            tables_query.select_related("external_data_source").only(
                                "id",
                                "name",
                                "external_data_source__id",
                                "external_data_source__source_type",
                                "external_data_source__prefix",
                                "external_data_source__access_method",
                            )
                        )
                        scoped_names = _schema_warehouse_scope(
                            catalog, schema_table_names, [sq.name for sq in all_saved_queries]
                        )
                        if scoped_names is not None:
                            prefixes = {name.split(".")[0] for name in scoped_names}
                            has_dependencies = (
                                any(view.name.split(".")[0] in prefixes for view in revenue_views)
                                or bool(_revenue_trigger_prefixes(revenue_source_handles) & prefixes)
                                or any(join.source_table_name in scoped_names for join in data_warehouse_joins)
                                or any(expr.table_name in scoped_names for expr in data_warehouse_expressions)
                            )
                            if not has_dependencies:
                                tables_query = tables_query.filter(name__in=scoped_names)

                    warehouse_tables = list(tables_query)
                    # Direct-query mode builds the direct-postgres tables, which read source.job_inputs, so
                    # keep it hydrated there instead of lazily reloading it per table.
                    _attach_external_data_sources(
                        warehouse_tables, team_id=team.pk, defer_job_inputs=not is_direct_query
                    )
                    _preload_active_external_data_schemas(warehouse_tables)
                    if is_direct_query:
                        warehouse_tables = [
                            table
                            for table in warehouse_tables
                            if _should_include_connection_table(
                                table,
                                connection_id=cast(str, connection_id),
                            )
                        ]

        with timings.measure("attach_credentials", emit_span=True):
            # Tables and view-backing tables share the credential pool; attach across all of them.
            credentialed_tables: list[DataWarehouseTable] = [*warehouse_tables]
            credentialed_tables.extend(
                sq.table for sq in saved_queries if sq.table_id is not None and sq.table is not None
            )
            credentialed_tables.extend(
                sq.table for sq in endpoint_saved_queries if sq.table_id is not None and sq.table is not None
            )
            _attach_decrypted_credentials(credentialed_tables, team_id=team.pk)

        # Prefetch the saved query each modifier may resolve against; the table models come from the
        # warehouse_tables fetch. One query for all names: (team, name) is unique, so each name maps
        # to at most one row.
        event_modifier_saved_queries: dict[str, Optional[DataWarehouseSavedQuery]] = {}
        if modifiers.dataWarehouseEventsModifiers:
            with timings.measure("data_warehouse_event_modifiers_fetch", emit_span=True):
                names = {warehouse_modifier.table_name for warehouse_modifier in modifiers.dataWarehouseEventsModifiers}
                event_modifier_saved_queries = dict.fromkeys(names)
                for saved_query in DataWarehouseSavedQuery.objects.exclude(deleted=True).filter(
                    team_id=team.pk, name__in=names
                ):
                    event_modifier_saved_queries[saved_query.name] = saved_query

        return HogQLDatabaseSources(
            team=team,
            user=user,
            connection_id=connection_id,
            modifiers=modifiers,
            is_managed_viewset_enabled=is_managed_viewset_enabled,
            is_hogql_warehouse_access_control_enabled=is_hogql_warehouse_access_control_enabled,
            is_billing_usage_records_enabled="*" in settings.BILLING_USAGE_RECORDS_HOGQL_ORGANIZATION_IDS
            or team.organization_id in settings.BILLING_USAGE_RECORDS_HOGQL_ORGANIZATION_IDS,
            include_flag_evaluations_table=flag_calls.include_flag_evaluations_table,
            read_flag_calls_from_flag_evaluations=flag_calls.read_flag_calls_from_flag_evaluations,
            flag_calls_only_in_flag_evaluations=flag_calls.flag_calls_only_in_flag_evaluations,
            flag_calls_union_enabled=flag_calls.flag_calls_union_enabled,
            flag_calls_union_opted_in=flag_calls.flag_calls_union_opted_in,
            # Managed warehouse is a built-in project datastore and has no warehouse-object ACL surface.
            # Principals that skip warehouse access control by design:
            # - synthetic users (project-wide service tokens, bypass object-level RBAC)
            # - shared-link users (publishing is the explicit access grant).
            # System tables stay gated for both.
            bypass_warehouse_access_control=bypass_warehouse_access_control
            or is_managed_warehouse_connection
            or isinstance(user, SyntheticUser | SharedLinkUser),
            direct_connection_metadata=direct_connection_metadata,
            user_access_control=user_access_control,
            denied_system_table_names=denied_system_table_names,
            group_types=group_types,
            mcp_custom_harness_rules=mcp_custom_harness_rules,
            saved_queries=saved_queries,
            endpoint_saved_queries=endpoint_saved_queries,
            revenue_views=revenue_views,
            revenue_source_handles=revenue_source_handles,
            warehouse_tables=warehouse_tables,
            data_warehouse_joins=data_warehouse_joins,
            data_warehouse_expressions=data_warehouse_expressions,
            event_modifier_saved_queries=event_modifier_saved_queries,
            virtual_source=virtual_source,
            virtual_schemas=virtual_schemas,
        )

    @staticmethod
    def _build_from_sources(
        sources: HogQLDatabaseSources,
        timings: HogQLTimings | None = None,
        build_postgres_foreign_keys: bool = True,
    ) -> Database:
        """Construct the HogQL Database purely from already-fetched sources. Performs no I/O: every
        Postgres query and feature-flag check was done up front in Database._fetch_sources."""
        if timings is None:
            timings = HogQLTimings()

        db_span = trace.get_current_span()

        # Lazy imports keep the Django ORM / products models off this module's import path.
        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415
        from products.data_warehouse.backend.facade.hogql import get_warehouse_sync_warnings  # noqa: PLC0415
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable  # noqa: PLC0415
        from products.warehouse_sources.backend.facade.types import ExternalDataSourceType  # noqa: PLC0415

        team = sources.team
        team_id = team.pk
        modifiers = sources.modifiers

        with timings.measure("database", emit_span=True):
            database = Database(
                timezone=team.timezone,
                week_start_day=team.week_start_day,
                include_posthog_tables=sources.connection_id is None,
            )
            database._read_flag_calls_from_flag_evaluations = sources.read_flag_calls_from_flag_evaluations
            database._flag_calls_only_in_flag_evaluations = sources.flag_calls_only_in_flag_evaluations
            database._flag_calls_union_enabled = sources.flag_calls_union_enabled
            database._flag_calls_union_opted_in = sources.flag_calls_union_opted_in
            if sources.connection_id is not None:
                database._connection_id = sources.connection_id
                if sources.direct_connection_metadata is not None:
                    database._direct_connection_metadata = sources.direct_connection_metadata

        with timings.measure("filter_system_tables_for_user", emit_span=True):
            database._apply_system_table_access(sources.user_access_control, sources.denied_system_table_names)
            database._userless = sources.user is None
            if not sources.is_billing_usage_records_enabled:
                posthog_node = database.tables.children.get("posthog")
                if posthog_node is not None:
                    posthog_node.children.pop("billing_usage_records", None)

        # Removing the node, rather than denying the table at query time, keeps an org whose mode
        # hides the table from learning that it exists. serialize(), information_schema and get_table()
        # all read this tree. Must run before apply_schema_scope(), which snapshots the table names.
        # The "posthog" node is absent on a direct-connection catalog.
        if not sources.include_flag_evaluations_table:
            if posthog_node := database.tables.children.get("posthog"):
                posthog_node.children.pop("flag_evaluations", None)
        elif sources.flag_calls_union_enabled and (posthog_node := database.tables.children.get("posthog")):
            union_table = EventsWithFlagCallsTable()
            # Assigned after construction, because pydantic copies a dict passed to the constructor. Sharing the
            # dict makes every later change to the events fields, such as the persons-on-events mode, apply here too.
            union_table.fields = database.get_table("events").fields
            posthog_node.children[EVENTS_WITH_FLAG_CALLS_TABLE] = TableNode(
                name=EVENTS_WITH_FLAG_CALLS_TABLE, table=union_table, hidden=True
            )

        with timings.measure("modifiers", emit_span=True):
            if not database._is_direct_query():
                events_table = database.get_table("events")
                poe = cast(VirtualTable, events_table.fields["poe"])

                if modifiers.personsOnEventsMode == PersonsOnEventsMode.DISABLED:
                    # no change
                    events_table.fields["person"] = FieldTraverser(chain=["pdi", "person"])
                    events_table.fields["person_id"] = FieldTraverser(chain=["pdi", "person_id"])

                elif modifiers.personsOnEventsMode == PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS:
                    events_table.fields["person_id"] = UUIDDatabaseField(name="person_id")
                    _use_person_properties_from_events(database)

                elif modifiers.personsOnEventsMode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS:
                    _use_person_id_from_person_overrides(database)
                    _use_person_properties_from_events(database)
                    poe.fields["id"] = events_table.fields["person_id"]

                elif modifiers.personsOnEventsMode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED:
                    _use_person_id_from_person_overrides(database)
                    events_table.fields["person"] = LazyJoin(
                        from_field=["person_id"],
                        join_table=database.get_table("persons"),
                        resolver=PERSONS,
                    )

                follow_persons_on_events_mode(database, modifiers.personsOnEventsMode)
                _add_error_tracking_fields(database)

        with timings.measure("session_table", emit_span=True):
            if not database._is_direct_query() and (
                modifiers.sessionTableVersion == SessionTableVersion.V2
                or modifiers.sessionTableVersion == SessionTableVersion.AUTO
            ):
                raw_sessions: Union[RawSessionsTableV2, RawSessionsTableV3] = RawSessionsTableV2()
                database.tables.add_child(
                    TableNode(name="raw_sessions", table=raw_sessions), table_conflict_mode="override"
                )

                sessions: Union[SessionsTableV2, SessionsTableV3] = SessionsTableV2()
                database.tables.add_child(TableNode(name="sessions", table=sessions), table_conflict_mode="override")

                events_table = database.get_table("events")
                events_table.fields["session"] = LazyJoin(
                    from_field=["$session_id"],
                    extra_from_fields=[["$session_id_uuid"]]
                    if modifiers.sessionsV2JoinMode == SessionsV2JoinMode.UUID
                    else [],
                    join_table=sessions,
                    resolver=EVENTS_TO_SESSIONS_V2,
                )

                replay_events = database.get_table("session_replay_events")
                replay_events.fields["session"] = LazyJoin(
                    from_field=["session_id"],
                    join_table=sessions,
                    resolver=REPLAY_TO_SESSIONS_V2,
                )
                cast(LazyJoin, replay_events.fields["events"]).join_table = events_table

                raw_replay_events = database.get_table("raw_session_replay_events")
                raw_replay_events.fields["session"] = LazyJoin(
                    from_field=["session_id"],
                    join_table=sessions,
                    resolver=REPLAY_TO_SESSIONS_V2,
                )
                cast(LazyJoin, raw_replay_events.fields["events"]).join_table = events_table
            elif not database._is_direct_query() and modifiers.sessionTableVersion == SessionTableVersion.V3:
                sessions = SessionsTableV3()
                database.tables.add_child(TableNode(name="sessions", table=sessions), table_conflict_mode="override")

                events_table = database.get_table("events")
                events_table.fields["session"] = LazyJoin(
                    from_field=["$session_id"],
                    extra_from_fields=[["$session_id_uuid"]],
                    join_table=sessions,
                    resolver=EVENTS_TO_SESSIONS_V3,
                )

                replay_events = database.get_table("session_replay_events")
                replay_events.fields["session"] = LazyJoin(
                    from_field=["session_id"],
                    join_table=sessions,
                    resolver=REPLAY_TO_SESSIONS_V3,
                )
                cast(LazyJoin, replay_events.fields["events"]).join_table = events_table

                raw_replay_events = database.get_table("raw_session_replay_events")
                raw_replay_events.fields["session"] = LazyJoin(
                    from_field=["session_id"],
                    join_table=sessions,
                    resolver=REPLAY_TO_SESSIONS_V3,
                )
                cast(LazyJoin, raw_replay_events.fields["events"]).join_table = events_table

            _share_root_tables_with_posthog_namespace(database)

            if not database._is_direct_query() and database.has_table(["posthog", "flag_evaluations"]):
                # The events session resolvers ignore from_field and read $session_id and $session_id_uuid from the
                # source table. Copying the events join keeps the sessions table version that the team's modifiers chose.
                database.get_table(["posthog", "flag_evaluations"]).fields["session"] = cast(
                    LazyJoin, database.get_table("events").fields["session"]
                ).model_copy()

        with timings.measure("virtual_fields", emit_span=True):
            if not database._is_direct_query():
                _use_virtual_fields(database, modifiers, timings, sources.mcp_custom_harness_rules)

        with timings.measure("group_type_mapping", emit_span=True):
            if not database._is_direct_query():
                group_types = sources.group_types
                _setup_group_key_fields(database, group_types)
                events_table = database.get_table("events")
                for mapping in group_types:
                    if events_table.fields.get(mapping["group_type"]) is None:
                        events_table.fields[mapping["group_type"]] = FieldTraverser(
                            chain=[f"group_{mapping['group_type_index']}"]
                        )

        warehouse_tables_dot_notation_mapping: dict[str, str] = {}
        warehouse_tables: TableNode = TableNode()
        self_managed_warehouse_tables: TableNode = TableNode()
        views: TableNode = TableNode()
        warehouse_tables_to_process: list[tuple[Table, DataWarehouseTable]] = []
        saved_query_ids_by_table = {
            saved_query.table_id: str(saved_query.pk)
            for saved_query in sources.saved_queries
            if saved_query.table_id is not None
        }

        # Settled before access control drops any row: a stored `models.x` the caller cannot see still
        # owns that name, so the alias of `x` must not answer for it or carry `x`'s denial onto it.
        stored_names = {saved_query.name for saved_query in sources.saved_queries}

        with timings.measure("data_warehouse_saved_query", emit_span=True):
            for saved_query in sources.saved_queries:
                with timings.measure(f"saved_query_{saved_query.name}"):
                    if is_reserved_system_name(saved_query.name):
                        continue
                    if is_authored_model(saved_query):
                        database._register_models_alias(saved_query.name, None, stored_names)
                    if (
                        sources.is_hogql_warehouse_access_control_enabled
                        and not sources.bypass_warehouse_access_control
                        and database._is_warehouse_view_denied(saved_query)
                    ):
                        continue
                    views.add_child(
                        TableNode.create_nested_for_chain(
                            saved_query.name.split("."),
                            table=saved_query.hogql_definition(modifiers),
                        ),
                        table_conflict_mode="ignore",
                    )

        with timings.measure("endpoint_saved_query", emit_span=True):
            if not database._is_direct_query():
                try:
                    for endpoint_saved_query in sources.endpoint_saved_queries:
                        with timings.measure(f"endpoint_saved_query_{endpoint_saved_query.name}"):
                            if is_reserved_system_name(endpoint_saved_query.name):
                                continue
                            # Endpoint-origin saved queries are a separate list, so they're checked too
                            if (
                                sources.is_hogql_warehouse_access_control_enabled
                                and not sources.bypass_warehouse_access_control
                                and database._is_warehouse_view_denied(endpoint_saved_query)
                            ):
                                continue
                            views.add_child(
                                TableNode(
                                    name=endpoint_saved_query.name,
                                    table=endpoint_saved_query.hogql_definition(modifiers),
                                ),
                                table_conflict_mode="ignore",
                            )
                except Exception as e:
                    capture_exception(e)

        with timings.measure("revenue_analytics_views", emit_span=True):
            revenue_views_to_add = list(sources.revenue_views)
            deferred_revenue_handles = list(sources.revenue_source_handles) if not database._is_direct_query() else []
            if deferred_revenue_handles and modifiers.dataWarehouseEventsModifiers:
                trigger_prefixes = _revenue_trigger_prefixes(deferred_revenue_handles)
                if any(
                    wm.table_name.split(".")[0].lower() in trigger_prefixes
                    for wm in modifiers.dataWarehouseEventsModifiers
                ):
                    # A modifier names a revenue view, so this query uses it: deferral saves
                    # nothing, and the define_mappings pass below must see the view or the
                    # configured id/timestamp/distinct_id mappings are silently dropped.
                    from products.revenue_analytics.backend.views.orchestrator import (  # noqa: PLC0415
                        build_revenue_views_for_handles,
                    )

                    revenue_views_to_add = build_revenue_views_for_handles(deferred_revenue_handles, timings)
                    deferred_revenue_handles = []
            if not database._is_direct_query():
                # Each view will have a name similar to `stripe.<prefix>.<table_name>`
                # We want to create a nested table group where `stripe` is the parent,
                # `<prefix>` is the child of `stripe`, and `<table_name>` is the child of `<prefix>`
                # allowing you to access the table as `stripe[prefix][table_name]` in a dict fashion
                # but still allowing the bare `stripe.prefix.table_name` string access
                for view in revenue_views_to_add:
                    try:
                        views.add_child(TableNode.create_nested_for_chain(view.name.split("."), view))
                    except Exception as e:
                        capture_exception(e)
                        continue

        with timings.measure("data_warehouse_tables", emit_span=True):

            class WarehousePropertiesVirtualTable(VirtualTable):
                fields: dict[str, FieldOrTable]
                parent_table: Table

                def to_printed_hogql(self):
                    return self.parent_table.to_printed_hogql()

                def to_printed_clickhouse(self, context):
                    return self.parent_table.to_printed_clickhouse(context)

            with timings.measure("build_tables", emit_span=True):
                sync_warnings_now = datetime.now(UTC)
                for table in sources.warehouse_tables:
                    if (
                        not database._is_direct_query()
                        and table.external_data_source
                        and table.external_data_source.access_method == ExternalDataSourceAccessMethod.DIRECT
                    ):
                        continue

                    if (
                        sources.is_hogql_warehouse_access_control_enabled
                        and not sources.bypass_warehouse_access_control
                        and database._is_warehouse_table_denied(table)
                    ):
                        continue

                    with timings.measure(f"table_{table.name}"):
                        s3_table = table.hogql_definition(modifiers)
                        if isinstance(s3_table, S3Table):
                            s3_table.saved_query_id = saved_query_ids_by_table.get(table.pk)

                        sync_warnings = get_warehouse_sync_warnings(table, now=sync_warnings_now)
                        if sync_warnings:
                            database._data_warehouse_sync_warnings[str(table.id)] = sync_warnings
                        primary_table = s3_table

                        # If the warehouse table has no _properties_ field, then set it as a virtual table
                        if s3_table.fields.get("properties") is None:
                            s3_table.fields["properties"] = WarehousePropertiesVirtualTable(
                                fields=s3_table.fields, parent_table=s3_table, hidden=True
                            )

                        if table.external_data_source:
                            if not database._is_direct_query():
                                warehouse_tables.add_child(TableNode(name=table.name, table=s3_table))
                        else:
                            self_managed_warehouse_tables.add_child(TableNode(name=table.name, table=s3_table))

                        if table.external_data_source:
                            for index, table_key in enumerate(
                                _get_warehouse_table_keys(table, direct_query=database._is_direct_query())
                            ):
                                table_for_key = s3_table if index == 0 else s3_table.model_copy(deep=True)
                                table_chain = table_key.split(".")
                                table_conflict_mode: Literal["override", "ignore"] = (
                                    "override"
                                    if database._is_direct_query()
                                    and table.external_data_source
                                    and table.external_data_source.access_method
                                    == ExternalDataSourceAccessMethod.DIRECT
                                    else "ignore"
                                )

                                # For a chain of type a.b.c, we want to create a nested table node
                                # where a is the parent, b is the child of a, and c is the child of b
                                # where a.b.c will contain the table.
                                # Direct Snowflake and Trino connections resolve unquoted identifiers
                                # case-insensitively. Synced table names are PostHog-generated, so
                                # they stay exact-match.
                                warehouse_tables.add_child(
                                    TableNode.create_nested_for_chain(
                                        table_chain,
                                        table_for_key,
                                        case_insensitive=table.external_data_source.is_direct_query
                                        and (
                                            table.external_data_source.direct_engine in {"snowflake", "trino"}
                                            or table.external_data_source.is_managed_warehouse
                                            and table.url_pattern == "direct://trino"
                                        ),
                                    ),
                                    table_conflict_mode=table_conflict_mode,
                                )

                                joined_table_chain = ".".join(table_chain)
                                table_for_key.name = joined_table_chain
                                warehouse_tables_dot_notation_mapping[joined_table_chain] = table.name
                                if table.external_data_source.access_method == ExternalDataSourceAccessMethod.DIRECT:
                                    database._direct_access_warehouse_table_names.add(joined_table_chain)
                                if index == 0:
                                    primary_table = table_for_key

                        warehouse_tables_to_process.append((primary_table, table))

            if sources.virtual_source is not None and sources.virtual_schemas:
                # Function-local: the builder pulls the engine helper modules, kept off django.setup().
                from products.data_warehouse.backend.facade.direct_query import (  # noqa: PLC0415
                    build_direct_table_for_schema,
                )

                virtual_source = sources.virtual_source
                with timings.measure("build_virtual_tables", emit_span=True):
                    for schema_row in sources.virtual_schemas:
                        # A row with a table row uses that table's rules. A table-less row with live queries on
                        # uses its source's rules. Any other table-less row is denied.
                        if (
                            sources.is_hogql_warehouse_access_control_enabled
                            and not sources.bypass_warehouse_access_control
                        ):
                            if schema_row.table is not None:
                                denied = database._is_warehouse_table_denied(schema_row.table)
                                if denied:
                                    # The table row's names are the synced copy's, so record the live name too.
                                    database._denied_tables.add(schema_row.name)
                            elif schema_row.live_query_enabled:
                                denied = database._is_live_only_table_denied(schema_row)
                            else:
                                denied = True
                            if denied:
                                continue

                        virtual_table = build_direct_table_for_schema(schema_row, virtual_source)
                        if virtual_table is None:
                            continue

                        if virtual_table.fields.get("properties") is None:
                            virtual_table.fields["properties"] = WarehousePropertiesVirtualTable(
                                fields=virtual_table.fields, parent_table=virtual_table, hidden=True
                            )

                        table_key = schema_row.name
                        warehouse_tables.add_child(
                            TableNode.create_nested_for_chain(
                                table_key.split("."),
                                virtual_table,
                                # A dual-mode source queried directly follows its engine's
                                # case-insensitive identifier rules.
                                case_insensitive=(
                                    virtual_source.source_type
                                    in {ExternalDataSourceType.SNOWFLAKE, ExternalDataSourceType.TRINO}
                                ),
                            ),
                            table_conflict_mode="override",
                        )
                        virtual_table.name = table_key
                        database._direct_access_warehouse_table_names.add(table_key)

        db_span.set_attribute("warehouse_table_count", len(sources.warehouse_tables))

        # Index warehouse table models by name, newest wins, mirroring the eager path's `.latest()`.
        warehouse_table_models_by_name: dict[str, DataWarehouseTable] = {}
        for warehouse_table_model in sources.warehouse_tables:
            existing = warehouse_table_models_by_name.get(warehouse_table_model.name)
            if existing is None or warehouse_table_model.created_at > existing.created_at:
                warehouse_table_models_by_name[warehouse_table_model.name] = warehouse_table_model

        def define_mappings(
            root_node: TableNode,
            get_table: Callable[[Any], Union[DataWarehouseTable, DataWarehouseSavedQuery]],
        ) -> TableNode:
            table: Table | None = None

            if root_node.has_child([warehouse_modifier.table_name]):
                _table = root_node.get_child([warehouse_modifier.table_name]).get()
                assert isinstance(_table, Table)

                table = _table

            if "." in warehouse_modifier.table_name:
                table_chain = warehouse_modifier.table_name.split(".")
                if not root_node.has_child(table_chain):
                    return root_node

                _table = root_node.get_child(table_chain).get()
                assert isinstance(_table, Table)

                table = _table

            if table is None:
                return root_node

            # The configured `id_field` must win even when the source table has its own column
            # literally named `id`. Without this guard the virtual mapping is skipped and queries
            # silently resolve to the table's own `id` column instead of the configured field.
            id_field_is_remapped = warehouse_modifier.id_field != "id"
            if id_field_is_remapped or "id" not in table.fields.keys():
                table.fields["id"] = ExpressionField(
                    name="id",
                    expr=parse_expr(warehouse_modifier.id_field),
                )

            table_has_no_timestamp_field = "timestamp" not in table.fields.keys()
            timestamp_field_is_datetime = isinstance(table.fields.get("timestamp"), DateTimeDatabaseField)
            # The configured timestamp_field must win even when the source table has its own DateTime
            # column literally named `timestamp` (e.g. an ingestion timestamp). Without this, the virtual
            # mapping is skipped and queries silently bucket/filter on the wrong column.
            timestamp_field_is_remapped = warehouse_modifier.timestamp_field != "timestamp"

            if timestamp_field_is_remapped or table_has_no_timestamp_field or not timestamp_field_is_datetime:
                # get_table raises (rather than skipping) when no backing row exists — see resolvers below.
                table_model = get_table(warehouse_modifier)
                timestamp_field_type = table_model.get_clickhouse_column_type(warehouse_modifier.timestamp_field)
                modifier_timestamp_field_is_timestamp = warehouse_modifier.timestamp_field == "timestamp"

                # If field type is none or datetime, we can use the field directly
                if timestamp_field_type is None or timestamp_field_type.startswith("DateTime"):
                    if modifier_timestamp_field_is_timestamp:
                        table.fields["timestamp"] = DateTimeDatabaseField(name="timestamp")
                    else:
                        table.fields["timestamp"] = ExpressionField(
                            name="timestamp",
                            expr=ast.Field(chain=[warehouse_modifier.timestamp_field]),
                        )
                else:
                    if modifier_timestamp_field_is_timestamp:
                        table.fields["timestamp"] = UnknownDatabaseField(name="timestamp")
                    else:
                        table.fields["timestamp"] = ExpressionField(
                            name="timestamp",
                            expr=ast.Call(
                                name="toDateTime", args=[ast.Field(chain=[warehouse_modifier.timestamp_field])]
                            ),
                        )

            # As with `id` and `timestamp` above, the configured `distinct_id_field` must win over a
            # source column literally named `distinct_id`; otherwise the virtual mapping is skipped and
            # the wrong column is used silently.
            distinct_id_field_is_remapped = warehouse_modifier.distinct_id_field != "distinct_id"
            if distinct_id_field_is_remapped or "distinct_id" not in table.fields.keys():
                table.fields["distinct_id"] = ExpressionField(
                    name="distinct_id",
                    expr=parse_expr(warehouse_modifier.distinct_id_field),
                )

            # person_id is deliberately left as "inject only when absent": the modifier has no
            # person_id_field to remap from, and a source column literally named `person_id` is
            # plausibly authoritative (e.g. an already-resolved person UUID), so it should win. When
            # the table has no `person_id`, derive it from the events join if one exists, else fall
            # back to the configured distinct_id_field.
            if "person_id" not in table.fields.keys():
                events_join = next(
                    (
                        join
                        for join in sources.data_warehouse_joins
                        if join.source_table_name == warehouse_modifier.table_name
                        and join.joining_table_name == "events"
                    ),
                    None,
                )
                if events_join:
                    table.fields["person_id"] = FieldTraverser(chain=[events_join.field_name, "person_id"])
                else:
                    table.fields["person_id"] = ExpressionField(
                        name="person_id",
                        expr=parse_expr(warehouse_modifier.distinct_id_field),
                    )

            return root_node

        # Resolve a modifier's table model from already-fetched sources, raising DoesNotExist when no
        # row matches just as the eager path's `.latest()` did.
        def _saved_query_model_for(wm: Any) -> DataWarehouseSavedQuery:
            saved_query = sources.event_modifier_saved_queries.get(wm.table_name)
            if saved_query is None:
                raise DataWarehouseSavedQuery.DoesNotExist(
                    f"No DataWarehouseSavedQuery for dataWarehouseEventsModifier table '{wm.table_name}'"
                )
            return saved_query

        def _warehouse_table_model_for(wm: Any) -> DataWarehouseTable:
            name = warehouse_tables_dot_notation_mapping.get(wm.table_name, wm.table_name)
            warehouse_table = warehouse_table_models_by_name.get(name)
            if warehouse_table is None:
                raise DataWarehouseTable.DoesNotExist(
                    f"No DataWarehouseTable for dataWarehouseEventsModifier table '{wm.table_name}'"
                )
            return warehouse_table

        def _self_managed_table_model_for(wm: Any) -> DataWarehouseTable:
            warehouse_table = warehouse_table_models_by_name.get(wm.table_name)
            if warehouse_table is None:
                raise DataWarehouseTable.DoesNotExist(
                    f"No DataWarehouseTable for dataWarehouseEventsModifier table '{wm.table_name}'"
                )
            return warehouse_table

        if modifiers.dataWarehouseEventsModifiers:
            with timings.measure("data_warehouse_event_modifiers", emit_span=True):
                for warehouse_modifier in modifiers.dataWarehouseEventsModifiers:
                    with timings.measure(f"data_warehouse_event_modifier_{warehouse_modifier.table_name}"):
                        # Apply mappings to every matching namespace. A saved query and a warehouse table can share a
                        # name, and the final database may resolve that name to the table even if a view exists too.
                        views = define_mappings(views, _saved_query_model_for)
                        warehouse_tables = define_mappings(warehouse_tables, _warehouse_table_model_for)
                        self_managed_warehouse_tables = define_mappings(
                            self_managed_warehouse_tables, _self_managed_table_model_for
                        )

        database._add_warehouse_tables(warehouse_tables)
        database._add_warehouse_self_managed_tables(self_managed_warehouse_tables)
        database._models_alias_nodes = {
            alias: views.get_child(chain) for alias, chain in database._models_aliases.items() if views.has_child(chain)
        }
        database._add_views(views)

        if deferred_revenue_handles:
            # Armed before the joins and saved-expressions passes below: a join or expression that
            # names a revenue view reaches it through has_table / get_table, which build on demand.
            database._deferred_revenue_handles = deferred_revenue_handles
            database._revenue_view_trigger_names = _revenue_trigger_prefixes(deferred_revenue_handles)
            database._revenue_views_built = False

        if build_postgres_foreign_keys:
            # Stash the work now; _ensure_foreign_keys_built wires it on first warehouse-table access.
            # Arming (below, after apply_schema_scope) is deliberately deferred so build-time
            # get_table calls — e.g. saved expressions — don't trigger the build prematurely.
            database._deferred_foreign_key_tables = warehouse_tables_to_process

        with timings.measure("data_warehouse_joins", emit_span=True):
            for join in sources.data_warehouse_joins:
                # A denied table is absent from the schema just like a deleted one, but the two must
                # not behave the same: dropping the join would surface the denial as "Field not
                # found", indistinguishable from a typo. Keep it, and target the table by name so
                # resolution goes through Database.get_table and raises TableAccessDeniedError.
                joining_table_denied = database.is_table_access_denied(join.joining_table_name)

                # Skip if either table is not present. This can happen if the table was deleted after the join was created.
                # User will be prompted on UI to resolve missing tables underlying the JOIN
                if not database.has_table(join.source_table_name) or (
                    not database.has_table(join.joining_table_name) and not joining_table_denied
                ):
                    continue

                try:
                    source_table = database.get_table(join.source_table_name)
                    joining_table: Table | str = (
                        join.joining_table_name if joining_table_denied else database.get_table(join.joining_table_name)
                    )

                    from_field = get_join_field_chain(join.source_table_key)
                    if from_field is None:
                        continue

                    to_field = get_join_field_chain(join.joining_table_key)
                    if to_field is None:
                        continue

                    join_configuration = join.configuration if isinstance(join.configuration, dict) else {}
                    use_experiments = bool(
                        join.joining_table_name == "events" and join_configuration.get("experiments_optimized")
                    )
                    dw_join_kwargs: dict[str, Any] = {
                        "source_table_key": join.source_table_key,
                        "joining_table_key": join.joining_table_key,
                        "joining_table_name": join.joining_table_name,
                        "configuration": join_configuration,
                    }
                    source_table.fields[join.field_name] = LazyJoin(
                        from_field=from_field,
                        to_field=to_field,
                        join_table=joining_table,
                        resolver=DATA_WAREHOUSE_EXPERIMENTS if use_experiments else DATA_WAREHOUSE,
                        resolver_params=data_warehouse_resolver_params(**dw_join_kwargs),
                    )

                    if not database._is_direct_query() and _root_table_name(join.source_table_name) == "persons":
                        events_table = database.get_table("events")
                        person_field = events_table.fields["person"]
                        if isinstance(person_field, ast.FieldTraverser):
                            table_or_field: ast.FieldOrTable = events_table
                            for chain in person_field.chain:
                                if isinstance(table_or_field, ast.LazyJoin):
                                    table_or_field = table_or_field.resolve_table(
                                        HogQLContext(team_id=team_id, database=database)
                                    )
                                    if table_or_field.has_field(chain):
                                        table_or_field = table_or_field.get_field(chain)
                                        if isinstance(table_or_field, ast.LazyJoin):
                                            table_or_field = table_or_field.resolve_table(
                                                HogQLContext(team_id=team_id, database=database)
                                            )
                                elif isinstance(table_or_field, ast.Table):
                                    table_or_field = table_or_field.get_field(chain)

                            assert isinstance(table_or_field, ast.Table)

                            if isinstance(table_or_field, ast.VirtualTable):
                                table_or_field.fields[join.field_name] = ast.FieldTraverser(
                                    chain=["..", join.field_name]
                                )

                                override_source_table_key = f"person.{join.source_table_key}"

                                source_table_key_node = qualify_join_key_expr(join.source_table_key, "person")
                                if source_table_key_node is not None:
                                    override_source_table_key = source_table_key_node.to_hogql()

                                events_table.fields[join.field_name] = LazyJoin(
                                    from_field=from_field,
                                    to_field=to_field,
                                    join_table=joining_table,
                                    # reusing the data-warehouse resolver but with a different source_table_key
                                    # since we're joining 'directly' on events
                                    resolver=DATA_WAREHOUSE,
                                    resolver_params=data_warehouse_resolver_params(
                                        **dw_join_kwargs, override_source_table_key=override_source_table_key
                                    ),
                                )
                            else:
                                table_or_field.fields[join.field_name] = LazyJoin(
                                    from_field=from_field,
                                    to_field=to_field,
                                    join_table=joining_table,
                                    resolver=DATA_WAREHOUSE,
                                    resolver_params=data_warehouse_resolver_params(**dw_join_kwargs),
                                )
                        elif isinstance(person_field, ast.LazyJoin):
                            person_field.join_table.fields[join.field_name] = LazyJoin(  # type: ignore
                                from_field=from_field,
                                to_field=to_field,
                                join_table=joining_table,
                                resolver=DATA_WAREHOUSE,
                                resolver_params=data_warehouse_resolver_params(**dw_join_kwargs),
                            )

                except Exception as e:
                    capture_exception(e)

        # After joins, so a saved expression can never shadow a join field either.
        with timings.measure("data_warehouse_expressions", emit_span=True):
            for saved_expression in sources.data_warehouse_expressions:
                if (
                    sources.is_hogql_warehouse_access_control_enabled
                    and not sources.bypass_warehouse_access_control
                    and database._is_warehouse_expression_denied(saved_expression)
                ):
                    continue
                if not database.has_table(saved_expression.table_name):
                    continue
                try:
                    expression_table = database.get_table(saved_expression.table_name)
                    # Expressions must never override existing fields; first-come-first-served on the
                    # off chance duplicates exist.
                    if saved_expression.field_name in expression_table.fields:
                        continue
                    saved_expression_field = ExpressionField(
                        name=saved_expression.field_name,
                        expr=copy.deepcopy(_cached_saved_expression(saved_expression.expression)),
                        isolate_scope=True,
                    )
                    expression_table.fields[saved_expression.field_name] = saved_expression_field
                    # A deferred foreign key may replace this saved-expression field (eager order wired
                    # foreign keys first); track it so only these fields, not event-modifier mappings, are
                    # overridable when the deferred build runs.
                    database._deferred_overridable_expression_field_ids.add(id(saved_expression_field))
                except Exception as e:
                    capture_exception(e)

        database.apply_schema_scope()

        # Arm the deferred foreign-key build only once the schema scope is final, so the trigger set
        # reflects the tables that actually survive pruning. Until now _foreign_keys_built stayed
        # True, keeping build-time get_table calls from wiring foreign keys eagerly.
        if build_postgres_foreign_keys and database._deferred_foreign_key_tables:
            trigger_names = (
                set(database._warehouse_table_names)
                | set(database._warehouse_self_managed_table_names)
                | set(database._direct_access_warehouse_table_names)
                | _foreign_key_join_entry_points(database, sources.data_warehouse_joins)
            )
            database._foreign_key_trigger_names = {name.lower() for name in trigger_names}
            database._foreign_keys_built = False

        # Direct connections query the source itself, so no sync creates their tables.
        if not database._is_direct_query():
            database._first_sync_lookup_team_id = team_id

        database._warehouse_access_control_enforced = sources.is_hogql_warehouse_access_control_enabled
        return database


def _awaiting_first_sync_message(table_name: str, *, failed: bool) -> str:
    # Keeps the "Unknown table `x`" prefix, because callers match on it to classify the error.
    if failed:
        return (
            f"Unknown table `{table_name}`: its first sync failed, so the table does not exist yet. "
            "Open the source page to see why."
        )
    return (
        f"Unknown table `{table_name}`: its first sync has not finished, so the table does not exist yet. "
        "Check the sync status on the source page."
    )


def get_data_warehouse_table_name(source: ExternalDataSource | None, table_name: str):
    if source is None:
        return table_name

    if source.access_method == ExternalDataSourceAccessMethod.DIRECT:
        return table_name

    source_type = source.source_type.lower()
    prefix = (source.prefix or "").strip("_").lower()
    table_name_stripped = _strip_external_source_prefix(source, table_name)

    if prefix:
        return f"{source_type}.{prefix}.{table_name_stripped}".lower()

    return f"{source_type}.{table_name_stripped}".lower()


def _use_person_properties_from_events(database: Database) -> None:
    database.get_table("events").fields["person"] = FieldTraverser(chain=["poe"])


@lru_cache(maxsize=4096)
def _cached_saved_expression(expression: str) -> ast.Expr:
    """Parse each stored expression once. Callers copy the result because query resolution can modify the AST."""
    return parse_expr(expression)


def _use_person_id_from_person_overrides(database: Database) -> None:
    table = database.get_table("events")
    table.fields["override"] = LazyJoin(
        from_field=["distinct_id"],
        join_table=database.get_table("person_distinct_id_overrides"),
        resolver=PERSON_DISTINCT_ID_OVERRIDES,
    )
    table.fields["person_id"] = ExpressionField(
        name="person_id",
        expr=parse_expr(
            # NOTE: assumes `join_use_nulls = 0` (the default), as ``override.distinct_id`` is not Nullable
            "if(not(empty(override.distinct_id)), override.person_id, event_person_id)",
            start=None,
        ),
        isolate_scope=True,
    )


@cache
def _error_tracking_event_exprs() -> dict[str, ast.Expr]:
    # Parsed once, copy.deepcopy'd per use (the resolver mutates exprs in place); these fall under
    # the parser's min-cacheable length, so they would otherwise re-parse on every build.
    return {
        "event_issue_id": parse_expr("toUUID(properties.$exception_issue_id)"),
        "issue_id": parse_expr("fingerprint_issue_state.issue_id", start=None),
        "issue_id_v2": parse_expr("fingerprint_issue_state.issue_id", start=None),
        "issue_name": parse_expr("fingerprint_issue_state.issue_name", start=None),
        "issue_description": parse_expr("fingerprint_issue_state.issue_description", start=None),
        "issue_status": parse_expr("fingerprint_issue_state.issue_status", start=None),
        "issue_severity": parse_expr("fingerprint_issue_state.issue_severity", start=None),
        "issue_assigned_user_id": parse_expr("fingerprint_issue_state.assigned_user_id", start=None),
        "issue_assigned_role_id": parse_expr("fingerprint_issue_state.assigned_role_id", start=None),
        "issue_first_seen": parse_expr("fingerprint_issue_state.first_seen", start=None),
    }


def _add_error_tracking_fields(database: Database) -> None:
    exprs = copy.deepcopy(_error_tracking_event_exprs())
    table = database.get_table("events")
    # convert event_issue_id to UUID to match type of `issue_id` on the overrides table
    table.fields["event_issue_id"] = ExpressionField(name="event_issue_id", expr=exprs["event_issue_id"])
    table.fields["exception_issue_override"] = LazyJoin(
        from_field=["fingerprint"],
        join_table=ErrorTrackingIssueFingerprintOverridesTable(),
        resolver=ERROR_TRACKING_ISSUE_FINGERPRINT_OVERRIDES,
    )
    table.fields["issue_id"] = ExpressionField(name="issue_id", expr=exprs["issue_id"])

    # Issue metadata from the fingerprint_issue_state table
    table.fields["fingerprint_issue_state"] = LazyJoin(
        from_field=["fingerprint"],
        join_table=ErrorTrackingFingerprintIssueStateTable(),
        resolver=ERROR_TRACKING_FINGERPRINT_ISSUE_STATE,
    )
    table.fields["issue_id_v2"] = ExpressionField(name="issue_id_v2", expr=exprs["issue_id_v2"])
    table.fields["issue_name"] = ExpressionField(name="issue_name", expr=exprs["issue_name"])
    table.fields["issue_description"] = ExpressionField(name="issue_description", expr=exprs["issue_description"])
    table.fields["issue_status"] = ExpressionField(name="issue_status", expr=exprs["issue_status"])
    table.fields["issue_severity"] = ExpressionField(name="issue_severity", expr=exprs["issue_severity"], hidden=True)
    table.fields["issue_assigned_user_id"] = ExpressionField(
        name="issue_assigned_user_id", expr=exprs["issue_assigned_user_id"]
    )
    table.fields["issue_assigned_role_id"] = ExpressionField(
        name="issue_assigned_role_id", expr=exprs["issue_assigned_role_id"]
    )
    table.fields["issue_first_seen"] = ExpressionField(name="issue_first_seen", expr=exprs["issue_first_seen"])


def _setup_group_key_fields(database: Database, group_types: list[dict[str, Any]]) -> None:
    """
    Set up group key fields as ExpressionFields that handle filtering based on GroupTypeMapping.created_at.
    For $group_N fields, this returns:
    - Empty string if no GroupTypeMapping exists for that index
    - if(timestamp < mapping.created_at, '', $group_N) if GroupTypeMapping exists
    """
    group_mappings = {mapping["group_type_index"]: mapping for mapping in group_types}
    tables = [database.get_table("events")]
    # A flag call query on events can read flag_evaluations instead, so its group keys take the same cutoff.
    if database.has_table(["posthog", "flag_evaluations"]):
        tables.append(database.get_table(["posthog", "flag_evaluations"]))

    for group_index in range(5):
        field_name = f"$group_{group_index}"

        group_mapping = group_mappings.get(group_index, None)
        # If no mapping exists or the mapping predated this feature, leave the original field unchanged
        if group_mapping and group_mapping["created_at"]:
            # Must stay a datetime constant: a naive string literal would be parsed by ClickHouse in the
            # project's timezone (the comparison is against toTimeZone(timestamp, <project tz>)), shifting
            # the cutoff by the project's UTC offset.
            created_at = group_mapping["created_at"]
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)

            for table in tables:
                # Store the original field as a "raw" version before replacing
                original_field = table.fields[field_name]
                raw_field_name = f"_{field_name}_raw"
                table.fields[raw_field_name] = original_field.model_copy(update={"hidden": True})

                table.fields[field_name] = ExpressionField(
                    name=field_name,
                    expr=ast.Call(
                        name="if",
                        args=[
                            ast.CompareOperation(
                                left=ast.Field(chain=["timestamp"]),
                                op=ast.CompareOperationOp.Lt,
                                right=ast.Constant(value=created_at),
                            ),
                            ast.Constant(value=""),
                            ast.Field(chain=[raw_field_name]),
                        ],
                    ),
                    isolate_scope=True,
                    description=original_field.description,
                )


def _use_virtual_fields(
    database: Database,
    modifiers: HogQLQueryModifiers,
    timings: HogQLTimings,
    mcp_custom_harness_rules: Sequence[CustomHarnessRule],
) -> None:
    events_table = database.get_table("events")
    persons_table = database.get_table("persons")
    groups_table = database.get_table("groups")
    poe = cast(VirtualTable, events_table.fields["poe"])
    # A flag call stores the event and person properties blobs that these fields read. A team's test account filters
    # can read them.
    flag_evaluations = (
        database.get_table(["posthog", "flag_evaluations"])
        if database.has_table(["posthog", "flag_evaluations"])
        else None
    )

    with timings.measure("initial_referring_domain_type"):
        field_name = "$virt_initial_referring_domain_type"
        persons_table.fields[field_name] = create_initial_domain_type(name=field_name, timings=timings)
        poe.fields[field_name] = create_initial_domain_type(
            name=field_name,
            timings=timings,
            properties_path=["poe", "properties"],
        )
    with timings.measure("initial_channel_type"):
        field_name = "$virt_initial_channel_type"
        persons_table.fields[field_name] = create_initial_channel_type(
            name=field_name, custom_rules=modifiers.customChannelTypeRules, timings=timings
        )
        poe.fields[field_name] = create_initial_channel_type(
            name=field_name,
            custom_rules=modifiers.customChannelTypeRules,
            timings=timings,
            properties_path=["poe", "properties"],
        )
    if flag_evaluations is not None:
        flag_evaluations_poe = cast(VirtualTable, flag_evaluations.fields["poe"])
        for field_name in ("$virt_initial_referring_domain_type", "$virt_initial_channel_type"):
            flag_evaluations_poe.fields[field_name] = poe.fields[field_name].model_copy()

    with timings.measure("traffic_type_virtual_fields"):
        from posthog.hogql.database.schema.traffic_type import (
            create_bot_name_field,
            create_bot_operator_field,
            create_is_bot_field,
            create_traffic_category_field,
            create_traffic_type_field,
        )

        for field_name, factory_fn in [
            ("$virt_is_bot", create_is_bot_field),
            ("$virt_traffic_type", create_traffic_type_field),
            ("$virt_traffic_category", create_traffic_category_field),
            ("$virt_bot_name", create_bot_name_field),
            ("$virt_bot_operator", create_bot_operator_field),
        ]:
            events_table.fields[field_name] = factory_fn(name=field_name)
            if flag_evaluations is not None:
                flag_evaluations.fields[field_name] = events_table.fields[field_name].model_copy(
                    update={"hidden": True}
                )

    with timings.measure("mcp_harness_virtual_field"):
        from products.mcp_analytics.backend.facade.api import mcp_harness_virtual_field_expr

        events_table.fields["$virt_mcp_harness"] = ExpressionField(
            name="$virt_mcp_harness",
            expr=mcp_harness_virtual_field_expr(mcp_custom_harness_rules),
            isolate_scope=True,
            description="MCP client label computed from this event's client identity signals.",
        )

    revenue_fields = ["revenue", "mrr"]
    with timings.measure("revenue_analytics_virtual_fields"):
        for field in revenue_fields:
            with timings.measure(field):
                field_name = f"$virt_{field}"
                chain = ["revenue_analytics", field]

                persons_table.fields[field_name] = ast.FieldTraverser(chain=chain)
                groups_table.fields[field_name] = ast.FieldTraverser(chain=chain)
                poe.fields[field_name] = ast.FieldTraverser(chain=chain)


def _constant_type_to_serialized_field_type(constant_type: ast.ConstantType) -> DatabaseSerializedFieldType | None:
    if isinstance(constant_type, ast.StringType):
        return DatabaseSerializedFieldType.STRING
    if isinstance(constant_type, ast.BooleanType):
        return DatabaseSerializedFieldType.BOOLEAN
    if isinstance(constant_type, ast.DateType):
        return DatabaseSerializedFieldType.DATE
    if isinstance(constant_type, ast.DateTimeType):
        return DatabaseSerializedFieldType.DATETIME
    if isinstance(constant_type, ast.UUIDType):
        return DatabaseSerializedFieldType.STRING
    if isinstance(constant_type, ast.ArrayType):
        return DatabaseSerializedFieldType.ARRAY
    if isinstance(constant_type, ast.TupleType):
        return DatabaseSerializedFieldType.JSON
    if isinstance(constant_type, ast.IntegerType):
        return DatabaseSerializedFieldType.INTEGER
    if isinstance(constant_type, ast.FloatType):
        return DatabaseSerializedFieldType.FLOAT
    if isinstance(constant_type, ast.DecimalType):
        return DatabaseSerializedFieldType.DECIMAL
    return None


HOGQL_CHARACTERS_TO_BE_WRAPPED = ["@", "-", "!", "$", "+"]


def _not_deleted_q():
    # Built lazily so the Django ORM stays off this module's import path.
    from django.db.models import Q  # noqa: PLC0415

    return Q(deleted=False) | Q(deleted__isnull=True)


def _attach_external_data_sources(
    warehouse_tables: Sequence[DataWarehouseTable], *, team_id: int, defer_job_inputs: bool = True
) -> None:
    """Prime each table's `external_data_source` FK from one bulk fetch of the distinct sources.

    Tables outnumber their sources by ~100x, and `job_inputs` is an `EncryptedJSONField` whose every
    leaf is Fernet-decrypted on hydration — so joining the source per row would decrypt the same few
    sources thousands of times, for data only the direct-postgres branch reads. `job_inputs` is
    deferred by default; callers that build that branch (direct-query mode) pass defer_job_inputs=False
    so the few sources they hydrate keep it loaded rather than lazily reloading it per table.
    """
    from products.warehouse_sources.backend.facade.models import ExternalDataSource  # noqa: PLC0415

    source_ids = {
        table.external_data_source_id for table in warehouse_tables if table.external_data_source_id is not None
    }
    sources_by_id: dict[Any, ExternalDataSource] = {}
    if source_ids:
        query = ExternalDataSource.objects.filter(team_id=team_id, id__in=source_ids)
        if defer_job_inputs:
            query = query.defer("job_inputs")
        sources_by_id = {source.pk: source for source in query}
        if not defer_job_inputs:
            from products.warehouse_sources.backend.facade.source_inputs import (  # noqa: PLC0415 - avoids the model import cycle
                SourceInputsStore,
            )

            # Direct tables call `load` once per table; fetch the credentials rows of all sources up front.
            SourceInputsStore.preload(sources_by_id.values())
    for table in warehouse_tables:
        if table.external_data_source_id is None:
            continue
        # queryable() guarantees a live source row for any set source_id, so the lookup hits; we still
        # guard so a hard-delete race leaves the FK to lazy-load rather than caching a wrong object.
        source = sources_by_id.get(table.external_data_source_id)
        if source is not None:
            table.external_data_source = source


@frozen(order=True)
class _WarehouseTableSortKey:
    prefix_missing: bool
    prefix: str
    source_type_missing: bool
    source_type: str
    name: str
    created_at: datetime


def _serialization_order(table: DataWarehouseTable) -> _WarehouseTableSortKey:
    source = table.external_data_source
    prefix = source.prefix if source else None
    source_type = source.source_type if source else None
    return _WarehouseTableSortKey(
        prefix_missing=prefix is None,
        prefix=prefix or "",
        source_type_missing=source_type is None,
        source_type=source_type or "",
        name=table.name,
        created_at=table.created_at,
    )


def _preload_active_external_data_schemas(warehouse_tables: Sequence[DataWarehouseTable]) -> None:
    tables_by_id = {
        str(warehouse_table.id): warehouse_table
        for warehouse_table in warehouse_tables
        if warehouse_table.external_data_source_id
    }
    if not tables_by_id:
        return

    from products.warehouse_sources.backend.facade.models import ExternalDataSchema  # noqa: PLC0415

    schemas_by_table_id: dict[str, list[ExternalDataSchema]] = defaultdict(list)
    # Reuse the owning table's already-hydrated source instead of joining it per schema, which would
    # re-decrypt job_inputs on the same few sources thousands of times.
    for schema in ExternalDataSchema.objects.filter(_not_deleted_q(), table_id__in=list(tables_by_id.keys())):
        owning_table = tables_by_id.get(str(schema.table_id))
        owning_source = owning_table.external_data_source if owning_table is not None else None
        if owning_source is not None and schema.source_id == owning_source.pk:
            schema.source = owning_source
        schemas_by_table_id[str(schema.table_id)].append(schema)

    for warehouse_table in warehouse_tables:
        warehouse_table.__dict__["_active_external_data_schemas"] = schemas_by_table_id.get(str(warehouse_table.id), [])


def _attach_decrypted_credentials(warehouse_tables: Sequence[DataWarehouseTable], *, team_id: int) -> None:
    """Prime each table's `credential` FK from one bulk fetch of the distinct credentials.

    Tables and views share a handful of credentials, so a bulk fetch keeps Fernet decryption to
    O(credentials) instead of the O(tables) a per-row join would cost.
    """
    from products.warehouse_sources.backend.facade.models import DataWarehouseCredential  # noqa: PLC0415

    credential_ids = {table.credential_id for table in warehouse_tables if table.credential_id is not None}
    credentials_by_id: dict[Any, DataWarehouseCredential] = {}
    if credential_ids:
        credentials_by_id = {
            credential.pk: credential
            for credential in DataWarehouseCredential.objects.filter(team_id=team_id, id__in=credential_ids)
        }
    for table in warehouse_tables:
        # `table.credential = None` also clears `credential_id`, which marks the table as needing a key.
        table._state.fields_cache["credential"] = credentials_by_id.get(table.credential_id)


def _get_active_external_data_schemas(warehouse_table: DataWarehouseTable) -> list[ExternalDataSchema]:
    from products.warehouse_sources.backend.facade.models import ExternalDataSchema  # noqa: PLC0415

    active_external_data_schemas = cast(
        Optional[list[ExternalDataSchema]],
        getattr(warehouse_table, "_active_external_data_schemas", None),
    )
    if active_external_data_schemas is not None:
        return active_external_data_schemas

    if warehouse_table.external_data_source_id is None:
        return []

    return list(ExternalDataSchema.objects.filter(_not_deleted_q(), table_id=warehouse_table.id))


def _share_root_tables_with_posthog_namespace(database: Database) -> None:
    # The session table version replaces the root `sessions` and `raw_sessions` tables with other objects.
    # `posthog.<name>` has to point at the replacement too. Joins and saved expressions written to
    # `posthog.<name>` land on that table, so this runs before they are applied.
    posthog_node = database.tables.children.get("posthog")
    if posthog_node is None:
        return
    for name in ROOT_TABLES__DO_NOT_ADD_ANY_MORE:
        root_node = database.tables.children.get(name)
        qualified_node = posthog_node.children.get(name)
        if root_node is not None and qualified_node is not None:
            qualified_node.table = root_node.table


def _foreign_key_join_entry_points(database: Database, joins: Sequence[DataWarehouseJoin]) -> set[str]:
    """Extra table names that must arm the deferred foreign-key build.

    A data warehouse join holds its joining table as a `Table` object, so resolving
    `persons.orders.customer` reaches `orders` without ever calling `get_table` on it. Arming on the
    join's source table keeps the foreign-key fields behind such a join present.
    """
    deferred_tables = {id(hogql_table) for hogql_table, _ in database._deferred_foreign_key_tables}
    entry_points: set[str] = set()
    for join in joins:
        if not database.has_table(join.joining_table_name):
            continue
        try:
            joining_table = database.get_table(join.joining_table_name)
        except QueryError:
            continue
        if id(joining_table) not in deferred_tables:
            continue
        source_table_name = _root_table_name(join.source_table_name)
        entry_points.add(source_table_name)
        # A join from `persons` is mirrored onto `events` and the person virtual table.
        if source_table_name == "persons":
            entry_points.add("events")
    # `posthog.<name>` holds the root table's object and reaches the same joins.
    return entry_points | {f"posthog.{name}" for name in entry_points if name in ROOT_TABLES__DO_NOT_ADD_ANY_MORE}


def _root_table_name(table_name: str) -> str:
    # `posthog.<name>` and `<name>` hold the same table object for every root table.
    prefix, _, name = table_name.partition(".")
    return name if prefix == "posthog" and name in ROOT_TABLES__DO_NOT_ADD_ANY_MORE else table_name


def _strip_external_source_prefix(source: ExternalDataSource, table_name: str) -> str:
    source_type = source.source_type.lower()
    raw_prefix = (source.prefix or "").lower()
    prefix = raw_prefix.strip("_")

    table_name_stripped = table_name
    known_prefixes = [
        f"{source_type}_{source.pk.hex}_",
        f"{raw_prefix}{source_type}_" if raw_prefix else None,
        f"{prefix}_{source_type}_" if prefix else None,
        f"{prefix}{source_type}_" if prefix else None,
        f"{source_type}_",
    ]

    for known_prefix in filter(None, known_prefixes):
        if table_name_stripped.lower().startswith(known_prefix):
            table_name_stripped = table_name_stripped[len(known_prefix) :]
            break

    return table_name_stripped


def _schema_warehouse_scope(
    tables: Sequence[DataWarehouseTable], requested: set[str], view_names: Collection[str]
) -> set[str] | None:
    names = [(table.name, get_data_warehouse_table_name(table.external_data_source, table.name)) for table in tables]
    matched = {key for raw, key in names if raw in requested or key in requested}
    if not requested.issubset({raw for raw, key in names if key in matched} | matched):
        return None

    # Inferred and explicit foreign keys add reverse fields, including the joined table's field
    # names. Keep the whole namespace so those fields match a full catalog serialization.
    namespaces = {name.rpartition(".")[0] for name in matched if "." in name}
    if any(name in requested or name.rpartition(".")[0] in namespaces for name in view_names):
        return None
    return {
        name
        for raw, key in names
        if key in matched or ("." in key and key.rpartition(".")[0] in namespaces)
        for name in (raw, key)
    }


def _get_warehouse_table_keys(warehouse_table: DataWarehouseTable, *, direct_query: bool) -> list[str]:
    source = warehouse_table.external_data_source
    if source is not None and source.access_method == ExternalDataSourceAccessMethod.DIRECT and direct_query:
        return [warehouse_table.name]

    return [get_data_warehouse_table_name(source, warehouse_table.name)]


def _should_include_connection_table(
    warehouse_table: DataWarehouseTable,
    *,
    connection_id: str,
) -> bool:
    source = warehouse_table.external_data_source
    if source is None or source.access_method != ExternalDataSourceAccessMethod.DIRECT:
        return False

    if str(warehouse_table.external_data_source_id) != connection_id:
        return False

    schemas = _get_active_external_data_schemas(warehouse_table)
    return not schemas or any(schema.should_sync for schema in schemas)


def _schema_field_input(table: Table) -> dict[str, Any]:
    """Fields to surface in the serialized schema (SQL editor sidebar, autocomplete).

    `get_asterisk()` exists for `SELECT *` expansion, so it drops lazy joins, virtual tables,
    and field traversers — but those are exactly the relational fields users need to see in the
    schema. Add them back while preserving `get_asterisk`'s column filtering (`avoid_asterisk_fields`
    and hidden columns), so data warehouse joins show up on `FunctionCallTable`-backed tables like
    the `system.*` Postgres tables.
    """
    if not isinstance(table, FunctionCallTable):
        return table.fields

    field_input = table.get_asterisk()
    for key, field in table.fields.items():
        if key not in field_input and isinstance(field, (LazyJoin, Table, FieldTraverser)):
            field_input[key] = field
    return field_input


def _settled_catalog_certifications(
    context: HogQLContext,
) -> tuple[dict[str, DatabaseSchemaTableCertification], dict[str, DatabaseSchemaTableCertification]]:
    """Settled (certified/deprecated) catalog marks for the team as `(by_table_id, by_saved_query_id)`.

    One bulk query keyed by target id — `(team, name)` is not unique on `DataWarehouseTable`, so a
    name-keyed lookup could let one table's mark clobber another's. Gated on data_catalog read access
    like `information_schema`, and fail-soft: certification must never break schema serialization.
    Contexts without a `team` object (e.g. the AI schema path) get no marks rather than paying a
    Team fetch.
    """
    from posthog.schema import DatabaseSchemaTableCertification  # noqa: PLC0415

    from posthog.hogql.database.schema.information_schema import _can_read_catalog  # noqa: PLC0415

    team = context.team
    team_id = context.team_id

    try:
        from products.data_catalog.backend.facade.enums import CertificationStatus  # noqa: PLC0415
        from products.data_catalog.backend.facade.models import TableCertification  # noqa: PLC0415

        if team is None or team_id is None or not _can_read_catalog(context):
            return {}, {}

        record_catalog_read("schema_serialization")
        by_table_id: dict[str, DatabaseSchemaTableCertification] = {}
        by_saved_query_id: dict[str, DatabaseSchemaTableCertification] = {}
        certifications = (
            TableCertification.objects.for_team(team_id)
            .filter(status__in=(CertificationStatus.CERTIFIED, CertificationStatus.DEPRECATED))
            .exclude(table__deleted=True)
            .exclude(table__external_data_source__deleted=True)
            .exclude(saved_query__deleted=True)
            .select_related("certified_by")
        )
        for certification in certifications:
            serialized = DatabaseSchemaTableCertification(
                status=certification.status,
                notes=certification.notes or None,
                certified_by=certification.certified_by.email if certification.certified_by else None,
                certified_at=certification.certified_at.isoformat() if certification.certified_at else None,
            )
            if certification.table_id is not None:
                by_table_id[str(certification.table_id)] = serialized
            elif certification.saved_query_id is not None:
                by_saved_query_id[str(certification.saved_query_id)] = serialized
        return by_table_id, by_saved_query_id
    except Exception:
        record_catalog_read_failure("schema_serialization")
        logger.exception("serialize_database: failed to load catalog certifications", team_id=team_id)
        return {}, {}


def _resolve_readable_join(join: LazyJoin, context: HogQLContext) -> Table | None:
    """The join's target table, or None when the user cannot read it. The database keeps a join
    to a denied table so that a query that uses the join raises the access error, but the schema
    must not list what the user cannot read."""
    try:
        return join.resolve_table(context)
    except TableAccessDeniedError:
        return None


def serialize_fields(
    field_input,
    context: HogQLContext,
    table_chain: list[str],
    db_columns: DataWarehouseTableColumns | None = None,
    table_type: Literal["posthog"] | Literal["external"] = "posthog",
) -> list[DatabaseSchemaField]:
    from posthog.schema import DatabaseSchemaField  # noqa: PLC0415

    from posthog.hogql.resolver import resolve_types_from_table

    field_output: list[DatabaseSchemaField] = []
    for field_key, field in field_input.items():
        try:
            if db_columns is not None:
                column = db_columns[field_key]
                if isinstance(column, str):
                    schema_valid = True
                else:
                    schema_valid = cast(bool, column.get("valid", True))
            else:
                schema_valid = True
        except KeyError:
            # We redefine fields on some sourced tables, causing the "hogql" and "clickhouse" field names to be intentionally out of sync
            schema_valid = True

        if any(n in field_key for n in HOGQL_CHARACTERS_TO_BE_WRAPPED):
            hogql_value = f"`{field_key}`"
        else:
            hogql_value = str(field_key)

        if isinstance(field, FieldOrTable):
            if field.hidden:
                continue

        if field_key == "team_id" and table_type == "posthog":
            pass
        elif isinstance(field, DatabaseField):
            if isinstance(field, IntegerDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.INTEGER,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, FloatDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.FLOAT,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, DecimalDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.DECIMAL,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, StringDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.STRING,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, UUIDDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.STRING,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, DateTimeDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.DATETIME,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, DateDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.DATE,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, BooleanDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.BOOLEAN,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, StringJSONDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.JSON,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, StructDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.JSON,
                        schema_valid=schema_valid,
                        fields=list(field.fields.keys()),
                    )
                )
            elif isinstance(field, StringArrayDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.ARRAY,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, UnknownDatabaseField):
                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=DatabaseSerializedFieldType.UNKNOWN,
                        schema_valid=schema_valid,
                    )
                )
            elif isinstance(field, ExpressionField):
                # A stale expression (e.g. a saved expression whose referenced column was since
                # removed) must degrade to a generic "expression" field instead of failing the
                # whole schema serialization.
                try:
                    field_expr = resolve_types_from_table(field.expr, table_chain, context, "hogql")
                    assert field_expr.type is not None
                    constant_type = field_expr.type.resolve_constant_type(context)
                    field_type = _constant_type_to_serialized_field_type(constant_type)
                except Exception:
                    field_type = None
                if field_type is None:
                    field_type = DatabaseSerializedFieldType.EXPRESSION

                field_output.append(
                    DatabaseSchemaField(
                        name=field_key,
                        hogql_value=hogql_value,
                        type=field_type,
                        schema_valid=schema_valid,
                    )
                )
        elif isinstance(field, LazyJoin):
            resolved_table = _resolve_readable_join(field, context)
            if resolved_table is None:
                continue

            if isinstance(resolved_table, SavedQuery):
                type = DatabaseSerializedFieldType.VIEW
                id = str(resolved_table.id)
            else:
                type = DatabaseSerializedFieldType.LAZY_TABLE
                id = None

            field_output.append(
                DatabaseSchemaField(
                    name=field_key,
                    hogql_value=hogql_value,
                    type=type,
                    schema_valid=schema_valid,
                    table=resolved_table.to_printed_hogql(),
                    fields=[
                        name
                        for name, nested in resolved_table.fields.items()
                        if not isinstance(nested, LazyJoin) or _resolve_readable_join(nested, context) is not None
                    ],
                    id=id or field_key,
                )
            )
        elif isinstance(field, VirtualTable):
            field_output.append(
                DatabaseSchemaField(
                    name=field_key,
                    hogql_value=hogql_value,
                    type=DatabaseSerializedFieldType.VIRTUAL_TABLE,
                    schema_valid=schema_valid,
                    table=field.to_printed_hogql(),
                    fields=list(field.fields.keys()),
                )
            )
        elif isinstance(field, FieldTraverser):
            field_output.append(
                DatabaseSchemaField(
                    name=field_key,
                    hogql_value=hogql_value,
                    type=DatabaseSerializedFieldType.FIELD_TRAVERSER,
                    schema_valid=schema_valid,
                    chain=field.chain,
                )
            )
    for schema_field in field_output:
        source_field = field_input.get(schema_field.name)
        if isinstance(source_field, FieldOrTable) and source_field.description:
            schema_field.description = source_field.description
    return field_output
