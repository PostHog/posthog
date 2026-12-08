import re
import dataclasses
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from datetime import datetime
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Optional, Union, cast

from django.utils import timezone

from clickhouse_driver.errors import (
    Error as ClickHouseDriverError,
    SocketTimeoutError,
)
from opentelemetry import trace

from posthog.schema import (
    DataWarehouseSourceUsage,
    HogLanguage,
    HogQLFilters,
    HogQLMetadata,
    HogQLMetadataResponse,
    HogQLQueryModifiers,
    HogQLQueryResponse,
    HogQLVariable,
)

from posthog.hogql import ast, query_stats
from posthog.hogql.compilation import bounded_compilation
from posthog.hogql.constants import (
    HogQLDialect,
    HogQLGlobalSettings,
    LimitContext,
    get_default_hogql_global_settings,
    get_default_limit_for_context,
)
from posthog.hogql.cost.fingerprint import fingerprint_query
from posthog.hogql.cost.read_signature import read_signature
from posthog.hogql.database.database import Database
from posthog.hogql.database.direct_sql_table import DirectSQLTable
from posthog.hogql.database.request_scope import invalidate_shared_databases
from posthog.hogql.database.schema.duckdb_table_functions import (
    GenerateSeriesTable,
    OpaqueFunctionCallTable,
    RangeTable,
)
from posthog.hogql.database.schema.information_schema import InformationSchemaTable
from posthog.hogql.database.schema.logs import get_hogql_max_bytes_to_read_for_logs_user_queries
from posthog.hogql.database.warehouse_usage import (
    WarehouseSourceUsage,
    extract_warehouse_sources,
    merge_warehouse_sources,
)
from posthog.hogql.direct_connection import (
    INVALID_CONNECTION_ID_ERROR,
    RAW_QUERY_COLUMN_RESTRICTED_ERROR,
    RAW_QUERY_TABLE_DENIED_ERROR,
    get_direct_connection_source,
    get_direct_connection_source_none_or_raise,
    raw_query_denied_by_column_restriction,
    raw_query_denied_by_table_access,
)
from posthog.hogql.direct_sql import (
    DirectQueryPrincipal,
    DirectQueryRequest,
    DirectSQLAdapter,
    ensure_single_direct_statement,
    get_adapter_for_source,
    get_raw_adapter_for_source,
)
from posthog.hogql.direct_sql.result_limit import execute_with_result_limit
from posthog.hogql.errors import (
    FIELD_NOT_FOUND_MESSAGE,
    UNRESOLVED_FIELD_MESSAGE,
    BaseHogQLError,
    ExposedHogQLError,
    InternalHogQLError,
    QueryError,
    ResolutionError,
)
from posthog.hogql.feature_extractor import extract_hogql_features
from posthog.hogql.filters import replace_filters
from posthog.hogql.functions.prompt_jev import PromptJevFinder
from posthog.hogql.hogql import HogQLContext
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.multi_query import SharingQuery, is_query_sharing_enabled
from posthog.hogql.parser import parse_select, sanitize_client_parser_mode
from posthog.hogql.placeholders import find_placeholders, replace_placeholders
from posthog.hogql.printer import prepare_ast_for_printing, print_prepared_ast
from posthog.hogql.printer.access_control import build_access_control_warning
from posthog.hogql.property_access_types import RestrictedProperty
from posthog.hogql.resolver import Resolver, ResolverFactory, resolve_types
from posthog.hogql.resolver_utils import extract_base_table_types, extract_lazy_table_types, extract_select_queries
from posthog.hogql.team_first_prewhere import should_check_team_first_in_prewhere
from posthog.hogql.timings import HogQLTimings
from posthog.hogql.variables import replace_variables
from posthog.hogql.visitor import TraversingVisitor, clone_expr
from posthog.hogql.warehouse_warnings import record_warnings

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import ClickHouseUser, Workload
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.clickhouse.query_tagging import get_query_tag_value, get_query_tags, tag_queries
from posthog.clickhouse.workload import PINNED_CLUSTER_WORKLOADS
from posthog.dataclasses import frozen
from posthog.direct_query_cancellation import build_direct_query_cancellation_token
from posthog.errors import (
    CHQueryErrorS3Error,
    CHQueryErrorS3FileChangedDuringRead,
    CHQueryErrorUnknownIdentifier,
    CHQueryErrorUnknownType,
    clickhouse_error_message,
    unknown_type_error,
)
from posthog.exceptions import (
    ClickHouseAtCapacity,
    ClickHouseEstimatedQueryExecutionTimeTooLong,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQuerySizeExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.exceptions_capture import capture_exception
from posthog.models.event.new_events_schema import events_route_scope
from posthog.models.team import Team
from posthog.models.user import User
from posthog.settings import HOGQL_INCREASED_MAX_EXECUTION_TIME

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade import api as authorization
from products.data_modeling.backend.facade import api as data_modeling_api
from products.warehouse_sources.backend.facade.types import ManagedWarehouseSQLMode

if TYPE_CHECKING:
    from posthog.hogql.transforms.prompt_jev import PromptJevTable

    from products.warehouse_sources.backend.facade.models import ExternalDataSource

tracer = trace.get_tracer(__name__)

TRANSIENT_S3_ERROR_RETRY_DELAY_SECONDS = 1.0
DESCRIBE_UNREADABLE_COLUMNS_TIMEOUT_SECONDS = 5
QUERY_AST_LIMIT_SETTINGS = {"max_ast_elements", "max_expanded_ast_elements"}
MAIN_CLUSTER_WORKLOADS = (Workload.DEFAULT, Workload.ONLINE, Workload.OFFLINE)

SelectRewrite = Callable[[ast.SelectQuery | ast.SelectSetQuery, HogQLContext], ast.SelectQuery | ast.SelectSetQuery]
# A caller sets this to rewrite the queries it runs, after the executor's own optimizers and before the
# query is printed. It is a context variable and not a modifier, so a request cannot turn a rewrite on.
hogql_select_rewrite: ContextVar[SelectRewrite | None] = ContextVar("hogql_select_rewrite", default=None)


def _contains_raw_bytes(value: object) -> bool:
    if value is None or isinstance(value, str):
        return False
    if isinstance(value, bytes):
        return True
    if isinstance(value, list):
        return any(_contains_raw_bytes(item) for item in value)
    if isinstance(value, tuple):
        return any(_contains_raw_bytes(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_raw_bytes(key) or _contains_raw_bytes(item) for key, item in value.items())
    return False


def columns_with_type(names: Sequence[str], column_types: Sequence[str], wanted_type: str) -> list[str]:
    whole_type = re.compile(rf"(?<!\w){re.escape(wanted_type)}(?!\w)")
    return [name for name, column_type in zip(names, column_types) if whole_type.search(column_type)]


def _raise_for_raw_bytes_in_string_results(
    rows: Sequence[Sequence[object]], types: Sequence[tuple[str, str]], query_type: str
) -> None:
    """Reject raw bytes in String results because query responses and their cache use JSON."""
    columns_with_bytes: list[str] = []
    for column, (column_name, column_type) in enumerate(types):
        if "String" not in column_type:
            continue
        if any(_contains_raw_bytes(row[column]) for row in rows):
            columns_with_bytes.append(column_name)

    if not columns_with_bytes:
        return

    if query_type == "HogQLQuery":
        column_names = ", ".join(repr(column_name) for column_name in columns_with_bytes)
        raise QueryError(
            f"Query result column(s) {column_names} contain raw bytes that cannot be returned as JSON. "
            "Encode the affected values with `hex()` or `base64Encode()` in your query to preserve the original bytes."
        )

    error = QueryError(
        "Some values in these results aren't valid text, so the results can't be shown. "
        "Check the event and person properties used here for values with invalid characters."
    )
    capture_exception(error, {"query_type": query_type, "columns": columns_with_bytes})
    raise error


@frozen
class EmbeddedClickHouseQuery:
    sql: str
    context: HogQLContext
    settings: dict[str, object]


class _EmbeddedSelectSettingsValidator(TraversingVisitor):
    def visit_select_query(self, node: ast.SelectQuery) -> None:
        if node.settings is not None:
            raise ExposedHogQLError("SETTINGS are not allowed when embedding a HogQL query.")
        super().visit_select_query(node)


@dataclasses.dataclass(frozen=False)
class HogQLQueryExecutor:
    query: Union[str, ast.SelectQuery, ast.SelectSetQuery] | None
    team: Team
    _: dataclasses.KW_ONLY
    query_type: str = "hogql_query"
    filters: Optional[HogQLFilters] = None
    placeholders: Optional[dict[str, ast.Expr]] = None
    variables: Optional[dict[str, HogQLVariable]] = None
    workload: Workload = Workload.DEFAULT
    ch_user: ClickHouseUser = ClickHouseUser.DEFAULT
    settings: Optional[HogQLGlobalSettings] = None
    modifiers: Optional[HogQLQueryModifiers] = None
    limit_context: Optional[LimitContext] = LimitContext.QUERY
    timings: HogQLTimings = dataclasses.field(default_factory=HogQLTimings)
    pretty: Optional[bool] = True
    context: HogQLContext = dataclasses.field(default_factory=lambda: HogQLQueryExecutor.__uninitialized_context)
    hogql_context: Optional[HogQLContext] = None
    _sharing_ast: ast.SelectQuery | ast.SelectSetQuery | None = dataclasses.field(default=None, init=False, repr=False)
    _capture_sharing_ast: bool = dataclasses.field(default=False, init=False, repr=False)
    _sharing_default_top_level_limit: bool = dataclasses.field(default=False, init=False, repr=False)
    _sharing_removed_limit: int | None = dataclasses.field(default=None, init=False, repr=False)
    clickhouse_prepared_ast: Optional[ast.AST] = None
    clickhouse_context: Optional[HogQLContext] = None
    clickhouse_sql: Optional[str] = None
    clickhouse_settings: Optional[HogQLGlobalSettings] = None
    direct_context: Optional[HogQLContext] = None
    direct_sql: Optional[str] = None
    direct_source_id: Optional[str] = None
    direct_values: dict[str, object] | None = None
    direct_dialect: Optional[HogQLDialect] = None
    connection_id: Optional[str] = None
    expected_direct_engine: str | None = None
    trino_canary: bool = False
    send_raw_query: bool = False
    user: Optional[User] = None
    bypass_warehouse_access_control: bool = False
    user_access_control: Optional[UserAccessControl] = None
    resolver_factory: Optional[ResolverFactory] = None
    refresh_stale_view_columns: bool = True
    returned_row_limit: int | None = None
    send_receive_timeout: int | None = None
    execution_deadline: float | None = None

    __uninitialized_context: ClassVar[HogQLContext] = HogQLContext()

    @dataclasses.dataclass(frozen=True)
    class _PreparedExecution:
        sql: str
        context: HogQLContext
        engine: Literal["clickhouse", "direct_sql"]

    @tracer.start_as_current_span("HogQLQueryExecutor.__post_init__")
    def __post_init__(self):
        if self.context is self.__uninitialized_context:
            self.context = HogQLContext(
                team_id=self.team.pk,
                user=self.user,
                user_access_control=self.user_access_control,
                bypass_warehouse_access_control=self.bypass_warehouse_access_control,
            )
        elif self.context.user_access_control is None:
            self.context.user_access_control = self.user_access_control

        self.query_modifiers = create_default_modifiers_for_team(self.team, self.modifiers)
        self.debug = self.modifiers is not None and self.modifiers.debug
        self.error: Optional[str] = None
        self.explain: Optional[list[str]] = None
        self.results = None
        self.types = None
        self.metadata: Optional[HogQLMetadataResponse] = None
        self.hogql: Optional[str] = None
        self.print_columns: list[str] = []
        self.has_more: Optional[bool] = None
        self.limit: Optional[int] = None
        self.offset: Optional[int] = None
        self.used_data_warehouse_sources: list[WarehouseSourceUsage] = []
        self._direct_source: Optional[ExternalDataSource] = None
        self._direct_source_resolved = False
        self._compilation_adapter: DirectSQLAdapter | None = None
        self._prompt_jev_tables: list[PromptJevTable] = []
        self._prompt_jev_warehouse_sources: list[WarehouseSourceUsage] = []
        self._executing = False

    @tracer.start_as_current_span("HogQLQueryExecutor._parse_query")
    def _parse_query(self):
        with self.timings.measure("query"):
            if isinstance(self.query, ast.SelectQuery) or isinstance(self.query, ast.SelectSetQuery):
                self.select_query = self.query
                self.query = None
            else:
                self.select_query = parse_select(
                    str(self.query),
                    timings=self.timings,
                    # Client-supplied `parserMode` can't force the best-effort-guarded cpp backend.
                    parser_mode=sanitize_client_parser_mode(self.query_modifiers.parserMode),
                )

    @tracer.start_as_current_span("HogQLQueryExecutor._process_variables")
    def _process_variables(self):
        with self.timings.measure("variables"):
            if self.variables or find_placeholders(self.select_query).has_variables:
                self.select_query = replace_variables(
                    node=self.select_query, variables=list((self.variables or {}).values()), team=self.team
                )

    @tracer.start_as_current_span("HogQLQueryExecutor._process_placeholders")
    def _process_placeholders(self):
        with self.timings.measure("replace_placeholders"):
            if not self.placeholders:
                self.placeholders = {}
            finder = find_placeholders(self.select_query)

            if finder.has_filters:
                if "filters" in self.placeholders and self.filters is not None:
                    raise ValueError("Query contains 'filters' both as placeholder and as a query parameter.")
                # Build the database once with the executor's modifiers and cache it on the context
                # so that _generate_hogql reuses it instead of building a second Database.
                # Skip for direct-connection queries, whose database needs a connection_id resolved later.
                if self.context.database is None and self.connection_id is None:
                    self.context.database = Database.create_for(
                        team=self.team,
                        user=self.user,
                        user_access_control=self.context.user_access_control,
                        modifiers=self.query_modifiers,
                        timings=self.timings,
                        bypass_warehouse_access_control=self.context.bypass_warehouse_access_control,
                        trigger="executor",
                    )
                self.select_query = replace_filters(
                    self.select_query, self.filters, self.team, database=self.context.database
                )

            if finder.placeholder_fields or finder.placeholder_expressions:
                self.select_query = cast(ast.SelectQuery, replace_placeholders(self.select_query, self.placeholders))

    @tracer.start_as_current_span("HogQLQueryExecutor._apply_limit")
    def _apply_limit(self):
        if self.limit_context in (LimitContext.COHORT_CALCULATION, LimitContext.SAVED_QUERY):
            self.context.limit_top_select = False

        with self.timings.measure("max_limit"):
            for one_query in extract_select_queries(self.select_query):
                if one_query.limit is None:
                    one_query.limit = ast.Constant(
                        value=get_default_limit_for_context(self.limit_context or LimitContext.QUERY)
                    )

    @tracer.start_as_current_span("HogQLQueryExecutor._apply_optimizers")
    def _apply_optimizers(self) -> None:
        if self.query_modifiers.usePreaggregatedIntermediateResults:
            with self.timings.measure("daily_unique_persons_pageviews_transform"):
                assert self.hogql_context is not None
                assert self.hogql_context.team is not None
                from products.analytics_platform.backend.lazy_computation.lazy_computation_transformer import (
                    Transformer as DailyUniquePersonsPageviewsTransformer,
                )

                transformer = DailyUniquePersonsPageviewsTransformer(self.hogql_context)
                transformed_node = transformer.visit(self.select_query)
                if isinstance(transformed_node, ast.SelectQuery) or isinstance(transformed_node, ast.SelectSetQuery):
                    self.select_query = transformed_node

        rewrite = hogql_select_rewrite.get()
        if rewrite is not None:
            with self.timings.measure("select_rewrite"):
                assert self.hogql_context is not None
                self.select_query = rewrite(self.select_query, self.hogql_context)

    @tracer.start_as_current_span("HogQLQueryExecutor._resolve_direct_source")
    def _resolve_direct_source(self) -> Optional["ExternalDataSource"]:
        if self._direct_source_resolved:
            return self._direct_source

        source = get_direct_connection_source_none_or_raise(
            self.team,
            self.connection_id,
            user=self.user,
            error_factory=ExposedHogQLError,
        )
        self.connection_id = str(source.id) if source else None
        self._direct_source = source
        self._direct_source_resolved = True
        return source

    @tracer.start_as_current_span("HogQLQueryExecutor._generate_hogql")
    def _generate_hogql(self):
        self._resolve_direct_source()

        database = self.context.database
        if database is None or self.connection_id is not None:
            database = Database.create_for(
                team=self.team,
                user=self.user,
                user_access_control=self.context.user_access_control,
                modifiers=self.query_modifiers,
                timings=self.timings,
                connection_id=self.connection_id,
                bypass_warehouse_access_control=self.context.bypass_warehouse_access_control,
                trigger="executor",
            )

        # Reset between executions: the resolver/printer append per query, and dataclasses.replace
        # below shares these by reference. Without reset, callers reusing a HogQLContext across
        # executors would see warnings from prior runs — and a stale external_tables entry would skip
        # re-registering the hidden table against the rebuilt database, leaving a dangling reference.
        self.context.data_warehouse_sync_warnings.clear()
        self.context.external_tables.clear()
        self.context.information_schema_introspection = None

        self.hogql_context = dataclasses.replace(
            self.context,
            team_id=self.team.pk,
            team=self.team,
            user=self.user,
            enable_select_queries=True,
            timings=self.timings,
            modifiers=self.query_modifiers,
            limit_context=self.limit_context,
            database=database,
        )
        for table in self._prompt_jev_tables:
            table.register(self.hogql_context)

        self._apply_optimizers()

        with self.timings.measure("clone"):
            cloned_query = clone_expr(self.select_query, True)

        with self.timings.measure("prepare_ast_for_printing"):
            select_query_hogql = cast(
                ast.SelectQuery | ast.SelectSetQuery,
                prepare_ast_for_printing(node=cloned_query, context=self.hogql_context, dialect="hogql"),
            )

        with self.timings.measure("print_prepared_ast"):
            if self._capture_sharing_ast:
                self._sharing_ast = select_query_hogql
                # The executor injects a safety limit for ordinary queries. It does not affect a
                # top-level count, but must not make it look like the caller supplied LIMIT.
                if self._sharing_default_top_level_limit and isinstance(self._sharing_ast, ast.SelectQuery):
                    if isinstance(self._sharing_ast.limit, ast.Constant) and type(self._sharing_ast.limit.value) is int:
                        self._sharing_removed_limit = self._sharing_ast.limit.value
                    self._sharing_ast.limit = None
            self.hogql = print_prepared_ast(
                select_query_hogql,
                self.hogql_context,
                "hogql",
                pretty=self.pretty if self.pretty is not None else True,
            )
            self.print_columns = []
            columns_query = (
                next(extract_select_queries(select_query_hogql))
                if isinstance(select_query_hogql, ast.SelectSetQuery)
                else select_query_hogql
            )
            for node in columns_query.select:
                if isinstance(node, ast.Alias):
                    self.print_columns.append(node.alias)
                else:
                    stack = [select_query_hogql] if isinstance(select_query_hogql, ast.SelectQuery) else None
                    self.print_columns.append(
                        print_prepared_ast(
                            node=node,
                            context=self.hogql_context,
                            dialect="hogql",
                            stack=stack,
                        )
                    )

    def _effective_direct_settings(self) -> HogQLGlobalSettings:
        settings = get_default_hogql_global_settings(
            self.team.pk,
            self.settings,
        )

        if self.limit_context in (
            LimitContext.EXPORT,
            LimitContext.COHORT_CALCULATION,
            LimitContext.NOTEBOOK_MATERIALIZE,
            LimitContext.QUERY_ASYNC,
            LimitContext.SQL_ALERT,
            LimitContext.SAVED_QUERY,
            LimitContext.RETENTION,
            LimitContext.POSTHOG_AI,
        ):
            settings.max_execution_time = max(settings.max_execution_time or 0, HOGQL_INCREASED_MAX_EXECUTION_TIME)

        return settings

    def _prepare_direct_query(self) -> _PreparedExecution | None:
        try:
            query_type = self._get_select_query_type()
        except (QueryError, ResolutionError, AttributeError):
            if self.connection_id is None:
                return None
            raise

        if query_type is None:
            return None

        # Dialect-level table functions (range, generate_series, introspected opaque calls)
        # aren't bound to any source — they're standalone SQL any direct connection can run,
        # so they shouldn't influence source dispatching or block table-less execution.
        base_table_types = [
            table_type
            for table_type in extract_base_table_types(query_type)
            if not isinstance(table_type.table, (RangeTable, GenerateSeriesTable, OpaqueFunctionCallTable))
        ]

        # Catalog introspection describes the connection but reads nothing from it: the rows are built
        # in Python from the resolved Database and shipped to ClickHouse as external data. Send such a
        # query down the ClickHouse path rather than translating it into the remote engine's dialect,
        # where these tables do not exist.
        if any(
            isinstance(lazy_table_type.table, InformationSchemaTable)
            for lazy_table_type in extract_lazy_table_types(query_type)
        ):
            if base_table_types:
                raise ExposedHogQLError("Direct queries cannot be joined with the information schema.")
            return None

        direct_source_ids = {
            table_type.table.external_data_source_id
            for table_type in base_table_types
            if isinstance(table_type.table, DirectSQLTable)
        }

        direct_source_id: str | None = None

        if len(direct_source_ids) == 0:
            if self.connection_id is None:
                return None

            if len(base_table_types) > 0:
                raise ExposedHogQLError("Table not found in the selected connection.")

            direct_source_id = self.connection_id

        if len(direct_source_ids) > 1:
            raise ExposedHogQLError("Direct queries can only reference a single source.")

        has_non_direct_tables = any(not isinstance(table_type.table, DirectSQLTable) for table_type in base_table_types)
        if has_non_direct_tables:
            if self.connection_id is None:
                return None
            raise ExposedHogQLError("Direct queries cannot be joined with PostHog or warehouse-synced tables.")

        if self.connection_id is None:
            raise ExposedHogQLError("Direct queries require selecting a connection.")

        if direct_source_id is None:
            direct_source_id = next(iter(direct_source_ids))

        if self.connection_id != direct_source_id:
            raise ExposedHogQLError("The query references a different source than the selected connection.")

        adapter = self._compilation_adapter
        if adapter is not None and adapter.dialect is None:
            # A raw-only engine (BigQuery) has no HogQL printer; falling back to another
            # dialect would send SQL the engine cannot parse.
            raise ExposedHogQLError("This connection supports raw SQL queries only (sendRawQuery).")
        dialect: HogQLDialect = adapter.dialect if adapter is not None and adapter.dialect is not None else "postgres"

        direct_context = dataclasses.replace(
            self.context,
            is_direct_query=True,
            team_id=self.team.pk,
            team=self.team,
            enable_select_queries=True,
            timings=self.timings,
            modifiers=self.query_modifiers,
            limit_context=self.limit_context,
            database=self.hogql_context.database if self.hogql_context else None,
        )

        direct_prepared_ast = prepare_ast_for_printing(
            node=self.select_query,
            context=direct_context,
            dialect=dialect,
        )

        self.direct_sql = ensure_single_direct_statement(
            print_prepared_ast(
                node=cast(ast.SelectQuery | ast.SelectSetQuery, direct_prepared_ast),
                context=direct_context,
                dialect=dialect,
                pretty=self.pretty if self.pretty is not None else True,
            ),
            dialect=dialect,
        )
        self.direct_context = direct_context
        self.direct_values = direct_context.values
        self.direct_source_id = direct_source_id
        self.direct_dialect = dialect

        return self._PreparedExecution(
            sql=self.direct_sql,
            context=direct_context,
            engine="direct_sql",
        )

    def _references_information_schema(self, context: HogQLContext) -> bool:
        try:
            resolved = Resolver(context=context, dialect="hogql").visit(clone_expr(self.select_query, True))
            query_type = getattr(resolved, "type", None)
        except Exception:
            # The transpiler reports its own resolution errors; only a resolvable
            # introspection query changes the route.
            return False
        if query_type is None:
            return False
        return any(
            isinstance(lazy_table_type.table, InformationSchemaTable)
            for lazy_table_type in extract_lazy_table_types(query_type)
        )

    def _prepare_pure_trino_query(self) -> _PreparedExecution | None:
        source = self._resolve_direct_source()
        if source is None or self.connection_id is None:
            raise InternalHogQLError("Pure Trino compilation requires a selected connection.")

        database = Database.create_for(
            team=self.team,
            user=self.user,
            user_access_control=self.context.user_access_control,
            modifiers=self.query_modifiers,
            timings=self.timings,
            connection_id=self.connection_id,
            bypass_warehouse_access_control=self.context.bypass_warehouse_access_control,
            trigger="executor",
        )

        limit_context = self.limit_context or LimitContext.QUERY
        direct_context = dataclasses.replace(
            self.context,
            is_direct_query=True,
            team_id=self.team.pk,
            team=self.team,
            enable_select_queries=True,
            timings=self.timings,
            modifiers=self.query_modifiers,
            limit_context=limit_context,
            database=database,
        )

        # Catalog introspection describes the connection but reads nothing from it. Route such a
        # query to the ClickHouse path in _prepare_execution, where these tables exist.
        if self._references_information_schema(direct_context):
            return None

        from posthog.hogql.transforms.trino.manifest import (
            transpile_hogql_to_trino_with_database,  # noqa: PLC0415 -- load the optional backend only for Trino queries
        )

        transpiled = transpile_hogql_to_trino_with_database(
            self.select_query,
            database=database,
            filters=self.filters,
            variables=self.variables,
            modifiers=self.modifiers,
            # The team-effective value, so a team-level timezone setting is honored even when the
            # caller sets no modifiers of its own.
            convert_to_project_timezone=self.query_modifiers.convertToProjectTimezone,
            limit_top_select=limit_context not in (LimitContext.COHORT_CALCULATION, LimitContext.SAVED_QUERY),
            limit_context=limit_context,
            default_limit=get_default_limit_for_context(limit_context),
            pretty=self.pretty if self.pretty is not None else True,
            include_hogql=True,
        )

        self.hogql = transpiled.hogql
        self.print_columns = list(transpiled.print_columns)
        self.direct_sql = ensure_single_direct_statement(transpiled.sql, dialect="trino")
        self.direct_values = transpiled.values
        self.direct_source_id = str(source.id)
        self.direct_dialect = "trino"
        self.direct_context = dataclasses.replace(direct_context, values=dict(transpiled.values))
        return self._PreparedExecution(sql=self.direct_sql, context=self.direct_context, engine="direct_sql")

    def _get_select_query_type(self) -> ast.SelectQueryType | ast.SelectSetQueryType | None:
        if self.select_query.type is not None:
            return self.select_query.type

        resolved_query = Resolver(context=self.hogql_context or self.context, dialect="hogql").visit(
            clone_expr(self.select_query, True)
        )

        if isinstance(resolved_query, ast.SelectQuery) or isinstance(resolved_query, ast.SelectSetQuery):
            return resolved_query.type

        return None

    def _resolved_column_types(self) -> dict[str, ast.ConstantType]:
        """HogQL types of the executed query's columns, for a caller that has to keep a column's
        logical type after materializing its rows. A column whose type cannot be resolved is left out,
        because the caller has the ClickHouse type to fall back on."""
        context = self.hogql_context or self.context
        types: dict[str, ast.ConstantType] = {}
        try:
            query_type = self._get_select_query_type()
            if query_type is None:
                return types
            for name, column in query_type.columns.items():
                try:
                    types[name] = column.resolve_constant_type(context)
                except BaseHogQLError:
                    continue
        except BaseHogQLError:
            return {}
        return types

    def _modifiers_tag(self) -> dict[str, Any]:
        tag = {k: v for k, v in self.modifiers.model_dump().items() if v is not None} if self.modifiers else {}
        if (
            isinstance(self.clickhouse_settings, HogQLGlobalSettings)
            and self.clickhouse_settings.move_primary_key_columns_to_end_of_prewhere is False
        ):
            # Not a real modifier. It marks the queries that ran with the setting, so the query log can tell them apart.
            # It goes here because `query_log_archive` keeps `modifiers` and drops unknown top-level tags.
            tag["teamFirstPrewhere"] = True
        return tag

    def _column_formats(self) -> list[str | None] | None:
        if self.send_raw_query and self.connection_id is not None:
            return None
        select = next(extract_select_queries(self.select_query), None)
        if select is None:
            return None
        formats: list[str | None] = [None] * len(self.print_columns)
        column_positions = {name: index for index, name in enumerate(self.print_columns)}
        for index, expression in enumerate(select.select):
            alias = expression.alias if isinstance(expression, ast.Alias) else None
            if isinstance(expression, ast.Alias):
                expression = expression.expr
            if isinstance(expression, ast.Field) and expression.chain[-1] == "$virt_mcp_harness":
                if len(select.select) == len(self.print_columns):
                    formats[index] = "mcp_harness"
                else:
                    column_name = alias or str(expression.chain[-1])
                    column_position = column_positions.get(column_name)
                    if column_position is not None:
                        formats[column_position] = "mcp_harness"
        return formats if any(formats) else None

    def _detect_warehouse_sources(self) -> list[WarehouseSourceUsage]:
        """Detect connector-synced data warehouse sources referenced by the (resolved) query and
        store them for the query response. Never raises — telemetry must not break query execution."""
        try:
            sources = extract_warehouse_sources(self._get_select_query_type())
        except Exception:
            sources = []
        # jev source queries read their tables in separate executions.
        sources = merge_warehouse_sources([*sources, *self._prompt_jev_warehouse_sources])
        self.used_data_warehouse_sources = sources
        return sources

    def _plan_fingerprint(self) -> str | None:
        # The tag is advisory. A query that compiles must never fail because fingerprinting it did.
        try:
            return fingerprint_query(self.select_query)
        except Exception:
            return None

    def _read_signature(self) -> str | None:
        # Advisory for the same reason as the plan fingerprint.
        try:
            return read_signature(self.select_query)
        except Exception:
            return None

    @tracer.start_as_current_span("HogQLQueryExecutor._execute_direct_sql_query")
    def _execute_direct_sql_query(self, adapter: DirectSQLAdapter | None = None) -> None:
        assert self.direct_sql is not None
        assert self.direct_source_id is not None

        source = get_direct_connection_source(self.team, self.direct_source_id, user=self.user)
        if source is None:
            raise ExposedHogQLError("Connection not found or has been deleted")

        adapter = adapter or get_adapter_for_source(source, team=self.team)
        if adapter is None:
            raise InternalHogQLError(f"No direct SQL adapter registered for engine: {source.direct_engine}")
        if self.expected_direct_engine is not None and (
            (self.expected_direct_engine == "trino") != (adapter.engine == "trino")
        ):
            raise ExposedHogQLError("The warehouse engine changed. Run the query again.")
        if source.managed_warehouse_sql_mode == ManagedWarehouseSQLMode.BUILT_IN and (
            (self.direct_dialect == "trino") != (adapter.engine == "trino")
        ):
            raise ExposedHogQLError("The warehouse engine changed. Run the query again.")

        stats = query_stats.get_active()
        if stats is not None:
            stats.add_direct_source(str(source.id))

        query_tags = get_query_tags()
        cancellation_token = (
            build_direct_query_cancellation_token(query_tags.client_query_id, str(query_tags.celery_task_id))
            if query_tags.client_query_id is not None and query_tags.celery_task_id is not None
            else None
        )

        query_stats.notify_query_started()
        result = execute_with_result_limit(
            adapter,
            DirectQueryRequest(
                source=source,
                team=self.team,
                sql=self.direct_sql,
                values=self.direct_values,
                settings=self._effective_direct_settings(),
                timings=self.timings,
                query_type=self.query_type,
                debug=bool(self.debug),
                principal=(
                    DirectQueryPrincipal(
                        value=f"posthog:sql-editor:team:{self.team.pk}:user:{self.user.pk}",
                        trino_canary=self.trino_canary,
                    )
                    if isinstance(self.user, User) and self.user.pk is not None
                    else None
                ),
                cancellation_token=cancellation_token,
            ),
        )

        self.results = result.results
        self.types = result.types
        self.error = result.error
        # A literal `SELECT *` on a direct connection is expanded by the external server, so the
        # driver response is the only source of truth for the columns. Detect that by the count
        # disagreeing with HogQL's own column list (and cover the empty case) — then take the
        # driver's names, keeping them consistent with `self.types`, which is always driver-derived
        # above. When counts match (ordinary explicit-column queries) HogQL's names are left as-is.
        if result.print_columns and (not self.print_columns or len(result.print_columns) != len(self.print_columns)):
            self.print_columns = result.print_columns

    @tracer.start_as_current_span("HogQLQueryExecutor._generate_clickhouse_sql")
    def _defer_execution_limit(self, settings: HogQLGlobalSettings, context: HogQLContext) -> None:
        if self.execution_deadline is None:
            return
        # Dispatch caps this limit after compilation, so SQL must not override it.
        context.execution_only_settings["max_execution_time"] = str(settings.max_execution_time or 0)
        settings.max_execution_time = None

    def _remaining_execution_seconds(self) -> int | None:
        if self.execution_deadline is None:
            return None
        remaining = int(self.execution_deadline - monotonic())
        if remaining <= 0:
            raise TimeoutError("HogQL query execution deadline exceeded")
        return remaining

    def _apply_execution_deadline(self, settings: dict[str, Any], execution_budget: dict[str, Any]) -> None:
        remaining = self._remaining_execution_seconds()
        if remaining is None:
            return
        settings["max_execution_time"] = min(int(settings.get("max_execution_time", remaining)) or remaining, remaining)
        execution_budget["send_receive_timeout"] = min(
            execution_budget.get("send_receive_timeout") or remaining, remaining
        )

    def _generate_clickhouse_sql(self, *, include_settings: bool = True) -> None:
        settings = get_default_hogql_global_settings(self.team.pk, self.settings)
        self.clickhouse_settings = settings
        if self.limit_context in (
            LimitContext.EXPORT,
            LimitContext.COHORT_CALCULATION,
            LimitContext.NOTEBOOK_MATERIALIZE,
            LimitContext.QUERY_ASYNC,
            LimitContext.SQL_ALERT,
            LimitContext.SAVED_QUERY,
            LimitContext.RETENTION,
            LimitContext.POSTHOG_AI,
        ):
            settings.max_execution_time = max(settings.max_execution_time or 0, HOGQL_INCREASED_MAX_EXECUTION_TIME)

        if self.query_modifiers.formatCsvAllowDoubleQuotes is not None:
            settings.format_csv_allow_double_quotes = self.query_modifiers.formatCsvAllowDoubleQuotes
        if self.query_modifiers.forceClickhouseDataSkippingIndexes:
            settings.force_data_skipping_indices = self.query_modifiers.forceClickhouseDataSkippingIndexes

        try:
            self.clickhouse_context = dataclasses.replace(
                self.context,
                team_id=self.team.pk,
                team=self.team,
                user=self.user,
                enable_select_queries=True,
                timings=self.timings,
                modifiers=self.query_modifiers,
                limit_context=self.limit_context,
                database=self.hogql_context.database if self.hogql_context else None,
                emit_top_level_settings=include_settings,
            )
            with self.timings.measure("prepare_ast_for_printing"):
                self.clickhouse_prepared_ast = prepare_ast_for_printing(
                    node=self.select_query,
                    context=self.clickhouse_context,
                    dialect="clickhouse",
                    settings=settings,
                )

            if self.clickhouse_context.workload in PINNED_CLUSTER_WORKLOADS and self.query_type == "HogQLQuery":
                if settings.max_bytes_to_read is None:
                    settings.max_bytes_to_read = get_hogql_max_bytes_to_read_for_logs_user_queries(
                        self.team.organization
                    )
                if settings.read_overflow_mode is None:
                    settings.read_overflow_mode = "throw"

            # Batch exports pass a `HogQLQuerySettings` subclass, which has no field for this setting.
            if isinstance(settings, HogQLGlobalSettings) and should_check_team_first_in_prewhere(
                self.team, self.clickhouse_prepared_ast
            ):
                # ON can help when index selection is precise; OFF can help when it leaves lots of irrelevant
                # rows inside the selected granules. Small teams can share granules with many other teams,
                # so an early team_id check can avoid expensive property evaluation on other teams' rows.
                # OFF allows the optimizer to check team_id earlier; it does not force it first.
                settings.move_primary_key_columns_to_end_of_prewhere = False

            self._defer_execution_limit(settings, self.clickhouse_context)

            with self.timings.measure("print_prepared_ast"):
                if self.clickhouse_prepared_ast is None:
                    self.clickhouse_sql = ""
                else:
                    self.clickhouse_sql = print_prepared_ast(
                        node=self.clickhouse_prepared_ast,
                        context=self.clickhouse_context,
                        dialect="clickhouse",
                        settings=settings,
                        pretty=self.pretty if self.pretty is not None else True,
                    )
        except Exception as e:
            if self.debug:
                self.clickhouse_sql = ""
                self.error = _debug_error_message(e)
            else:
                raise

    def _evaluate_prompt_jev(self) -> None:
        from posthog.hogql.transforms.prompt_jev import (  # noqa: PLC0415 -- keep the optional model clients off ordinary query imports
            PromptJevBudget,
            PromptJevPlanner,
            PromptJevRunner,
            PromptJevSource,
            validate_prompt_jev_access,
        )

        validate_prompt_jev_access(self.team)
        PromptJevBudget().visit(self.select_query)
        # The resolver types jev calls without model output, so an invalid query fails before any model call.
        resolve_types(
            clone_expr(self.select_query, True),
            dataclasses.replace(
                self.context,
                team_id=self.team.pk,
                team=self.team,
                user=self.user,
                enable_select_queries=True,
                modifiers=self.query_modifiers,
                database=self.context.database
                or Database.create_for(
                    team=self.team,
                    user=self.user,
                    user_access_control=self.context.user_access_control,
                    modifiers=self.query_modifiers,
                    timings=self.timings,
                    bypass_warehouse_access_control=self.context.bypass_warehouse_access_control,
                    trigger="executor",
                ),
                warnings=[],
                notices=[],
                errors=[],
            ),
            "clickhouse",
            resolver_factory=self.resolver_factory,
        )
        self._prompt_jev_tables = []
        runner = PromptJevRunner(team_id=self.team.pk, distinct_id=self.user.distinct_id if self.user else None)

        def execute_source(query: ast.SelectQuery) -> PromptJevSource:
            settings = get_default_hogql_global_settings(self.team.pk, self.settings)
            timeout = runner.source_timeout()
            settings.max_execution_time = min(settings.max_execution_time or timeout, timeout)
            executor = dataclasses.replace(
                self,
                query=query,
                settings=settings,
                # The source query gets its own set, so its flag-call reads do not tag the query that embeds its rows.
                context=dataclasses.replace(self.context, limit_top_select=False, flag_calls_read=set()),
                limit_context=LimitContext.QUERY,
            )
            executor._prompt_jev_tables = self._prompt_jev_tables
            response = executor.execute()
            self._prompt_jev_warehouse_sources.extend(executor.used_data_warehouse_sources)
            return PromptJevSource(response=response, column_types=executor._resolved_column_types())

        planner = PromptJevPlanner(execute=execute_source, runner=runner, tables=self._prompt_jev_tables)
        with self.timings.measure("jev"):
            self.select_query = planner.visit(self.select_query)
        if PromptJevFinder.contains(self.select_query):
            raise QueryError("Use jev in a named SELECT column and filter its results in an outer query.")

    def plan_prompt_jev(self) -> "tuple[ast.SelectQuery | ast.SelectSetQuery, list[PromptJevTable]]":
        """Run every jev call in the query and return the query rewritten to read the results.

        For callers that print and run the query themselves, such as a materialization. They must
        register the returned tables on their context and send them with the query.
        """
        self._parse_query()
        self._process_variables()
        self._process_placeholders()
        self._evaluate_prompt_jev()
        return self.select_query, self._prompt_jev_tables

    @bounded_compilation
    @authorization.authorization_session()
    def _prepare_execution(self, *, embedded_select: bool = False) -> _PreparedExecution:
        self.context.clear_reads()
        self._parse_query()

        if embedded_select:
            self.context.limit_top_select = False

        source = self._resolve_direct_source()
        adapter = get_adapter_for_source(source, team=self.team) if source is not None else None
        self._compilation_adapter = adapter
        if adapter is not None and adapter.engine == "trino":
            trino_execution = self._prepare_pure_trino_query()
            if trino_execution is not None:
                return trino_execution

        self._process_variables()
        self._process_placeholders()
        if PromptJevFinder.contains(self.select_query):
            if embedded_select or not self._executing or self.connection_id is not None:
                raise QueryError("jev requires a ClickHouse-backed query execution and cannot be embedded.")
            self._evaluate_prompt_jev()
        if embedded_select:
            _EmbeddedSelectSettingsValidator().visit(self.select_query)
        if not embedded_select:
            self._sharing_default_top_level_limit = (
                self._capture_sharing_ast
                and isinstance(self.select_query, ast.SelectQuery)
                and self.select_query.limit is None
            )
            self._apply_limit()
        with self.timings.measure("_generate_hogql"):
            self._generate_hogql()

        direct_execution = self._prepare_direct_query()
        if direct_execution is not None:
            return direct_execution

        with self.timings.measure("_generate_clickhouse_sql"):
            self._generate_clickhouse_sql(include_settings=not embedded_select)

        assert self.clickhouse_sql is not None
        assert self.clickhouse_context is not None
        return self._PreparedExecution(
            sql=self.clickhouse_sql,
            context=self.clickhouse_context,
            engine="clickhouse",
        )

    def _execute_raw_direct_query(self) -> None:
        if not isinstance(self.query, str):
            raise ExposedHogQLError("Sending a raw query requires a raw query string.")

        source = get_direct_connection_source_none_or_raise(
            self.team,
            self.connection_id,
            user=self.user,
            error_factory=ExposedHogQLError,
            require_pure_direct=True,
        )
        if source is None:
            raise ExposedHogQLError("Sending a raw query requires a valid connection.")
        self.connection_id = str(source.id)
        self.direct_source_id = self.connection_id
        managed_warehouse_mode = source.managed_warehouse_sql_mode if source.has_managed_warehouse_prefix else None
        adapter = get_raw_adapter_for_source(source, team=self.team)
        if adapter is None:
            raise ExposedHogQLError(INVALID_CONNECTION_ID_ERROR)
        if managed_warehouse_mode != ManagedWarehouseSQLMode.BUILT_IN and raw_query_denied_by_table_access(
            self.team,
            source,
            user=self.user,
            user_access_control=self.context.user_access_control if self.context else None,
            bypass_warehouse_access_control=self.context.bypass_warehouse_access_control if self.context else False,
        ):
            raise ExposedHogQLError(RAW_QUERY_TABLE_DENIED_ERROR)
        if raw_query_denied_by_column_restriction(source):
            raise ExposedHogQLError(RAW_QUERY_COLUMN_RESTRICTED_ERROR)
        self.direct_dialect = adapter.dialect
        self.direct_sql = adapter.prepare_raw_sql(str(self.query))
        self._execute_direct_sql_query(adapter)

    @tracer.start_as_current_span("HogQLQueryExecutor._execute_clickhouse_query")
    def _execute_clickhouse_query(self) -> None:
        # A None prepared AST compiles to empty SQL: nothing to run, so return empty results.
        # execute() guards this, but direct callers (e.g. web-analytics events prefilter) don't.
        # A None (vs "") clickhouse_sql means _prepare_execution() never ran — surface that.
        if self.clickhouse_sql == "":
            self.results = []
            self.types = []
            return
        if self.clickhouse_sql is None:
            raise ValueError("Cannot execute ClickHouse query: SQL was not prepared")
        clickhouse_sql = self.clickhouse_sql
        clickhouse_context = self.clickhouse_context
        if clickhouse_context is None:
            raise ValueError("Cannot execute ClickHouse query: ClickHouse context was not prepared")
        timings_dict = self.timings.to_dict()
        # The connection host follows the events table the SQL was printed against, which a query modifier can
        # set differently from the project's switch.
        printed_events_route = HogQLQueryModifiers(useNewEventsSchema=clickhouse_context.uses_new_events_schema())
        with self.timings.measure("clickhouse_execute"):
            with self.timings.measure("extract_hogql_features"):
                hogql_features = extract_hogql_features(self.select_query)
            with self.timings.measure("plan_fingerprint"):
                plan_fingerprint = self._plan_fingerprint()
            with self.timings.measure("read_signature"):
                query_read_signature = self._read_signature()
            self._detect_warehouse_sources()
            tag_queries(
                team_id=self.team.pk,
                query_type=self.query_type,
                has_joins="JOIN" in self.clickhouse_sql,
                has_json_operations="JSONExtract" in self.clickhouse_sql or "JSONHas" in self.clickhouse_sql,
                hogql_features=hogql_features,
                **self.context.read_tags(),
                plan_fingerprint=plan_fingerprint,
                read_signature=query_read_signature,
                timings=timings_dict,
                modifiers=self._modifiers_tag(),
            )

            workload = self.workload
            table_workload = clickhouse_context.workload
            if table_workload is not None and table_workload != Workload.DEFAULT and workload in MAIN_CLUSTER_WORKLOADS:
                workload = table_workload

            def run_on_clickhouse(
                sql: str,
                *,
                with_column_types: bool,
                settings: dict[str, Any] | None = None,
                **execution_budget: Any,
            ) -> Any:
                merged_settings = {**clickhouse_context.execution_only_settings, **(settings or {})}
                self._apply_execution_deadline(merged_settings, execution_budget)
                if merged_settings:
                    execution_budget["settings"] = merged_settings
                with events_route_scope(printed_events_route):
                    return sync_execute(
                        sql,
                        clickhouse_context.values,
                        with_column_types=with_column_types,
                        workload=workload,
                        team_id=self.team.pk,
                        readonly=True,
                        ch_user=self.ch_user,
                        external_tables=list(clickhouse_context.external_tables.values()) or None,
                        **execution_budget,
                    )

            def run_clickhouse_query() -> Any:
                return run_on_clickhouse(
                    clickhouse_sql, with_column_types=True, send_receive_timeout=self.send_receive_timeout
                )

            def describe_column_types() -> list[str]:
                ast_limits = (
                    self.clickhouse_settings.model_dump(include=QUERY_AST_LIMIT_SETTINGS, exclude_none=True)
                    if self.clickhouse_settings is not None
                    else {}
                )
                rows = run_on_clickhouse(
                    f"DESCRIBE TABLE ({clickhouse_sql})",
                    with_column_types=False,
                    settings={**ast_limits, "max_execution_time": DESCRIBE_UNREADABLE_COLUMNS_TIMEOUT_SECONDS},
                    send_receive_timeout=DESCRIBE_UNREADABLE_COLUMNS_TIMEOUT_SECONDS,
                )
                return [column_type for _, column_type, *_ in rows]

            stats = query_stats.get_active()
            if stats is not None:
                stats.add_reads(
                    warehouse_table_ids=self.context.referenced_warehouse_table_ids,
                    saved_query_ids=self.context.referenced_saved_query_ids,
                )
            # The rows are read back per thread after the run, so a run ClickHouse stops is still
            # recorded with what it read, and a series running in another thread is not charged here.
            query_stats.reset_last_rows_read()
            try:
                try:
                    self.results, self.types = run_clickhouse_query()
                except (CHQueryErrorS3Error, CHQueryErrorS3FileChangedDuringRead):
                    # Files backing a warehouse table can be replaced mid-read; one retry re-lists them
                    sleep(TRANSIENT_S3_ERROR_RETRY_DELAY_SECONDS)
                    self.results, self.types = run_clickhouse_query()
                except CHQueryErrorUnknownType as error:
                    named_error = self._name_unreadable_columns(error, describe_column_types)
                    if named_error is None:
                        raise
                    raise named_error from error
                _raise_for_raw_bytes_in_string_results(
                    self.results[: self.returned_row_limit], self.types, self.query_type
                )
            except Exception as e:
                if self.debug:
                    self.results = []
                    self.error = _debug_error_message(e)
                else:
                    raise
            finally:
                if stats is not None and isinstance(self.clickhouse_prepared_ast, ast.Expr):
                    stats.record_execution(
                        tree=self.clickhouse_prepared_ast,
                        context=clickhouse_context,
                        rows_read=query_stats.last_rows_read(),
                        lookup=get_query_tag_value("lookup"),
                        settings=self.clickhouse_settings,
                    )

        if self.debug and self.error is None:
            with self.timings.measure("explain"):
                with events_route_scope(printed_events_route):
                    # nosemgrep: clickhouse-injection-taint - self.clickhouse_sql is HogQL-compiled from AST, not raw user input; values remain parameterized in clickhouse_context.values
                    explain_results = sync_execute(
                        f"EXPLAIN {self.clickhouse_sql}",
                        clickhouse_context.values,
                        with_column_types=True,
                        workload=workload,
                        team_id=self.team.pk,
                        readonly=True,
                        ch_user=self.ch_user,
                        external_tables=list(clickhouse_context.external_tables.values()) or None,
                    )
                self.explain = [str(r[0]) for r in explain_results[0]]
            with self.timings.measure("metadata"):
                from posthog.hogql.metadata import get_hogql_metadata

                self.metadata = get_hogql_metadata(
                    HogQLMetadata(language=HogLanguage.HOG_QL, query=self.hogql, debug=True),
                    self.team,
                    user=self.user,
                    hogql_ast=self.select_query,
                    prepared_ast=self.clickhouse_prepared_ast,
                    printed_sql=self.clickhouse_sql,
                )

    def _name_unreadable_columns(
        self, error: CHQueryErrorUnknownType, describe_column_types: Callable[[], list[str]]
    ) -> CHQueryErrorUnknownType | None:
        try:
            column_types = describe_column_types()
        except (ClickHouseQueryTimeOut, SocketTimeoutError):
            return None
        except Exception as describe_error:
            capture_exception(describe_error, {"team_id": self.team.pk})
            return None
        if not error.unreadable_type or len(column_types) != len(self.print_columns):
            return None
        unreadable_names = columns_with_type(self.print_columns, column_types, error.unreadable_type)
        if not unreadable_names:
            return None
        return unknown_type_error(error.unreadable_type, unreadable_names, code=error.code)

    @tracer.start_as_current_span("HogQLQueryExecutor.prepare_for_sharing")
    def prepare_for_sharing(self, *, query_id: str, scope_key: str) -> SharingQuery:
        """Compile without execution, scoped to one caller-validated request.

        The returned logical AST owns its literals, so it can be rewritten and compiled
        again without merging independently allocated ClickHouse parameter names.
        """
        if self.connection_id is not None or self.send_raw_query:
            raise ExposedHogQLError("Only ClickHouse-backed HogQL queries can share execution.")
        self._capture_sharing_ast = True
        self._sharing_default_top_level_limit = False
        self._sharing_removed_limit = None
        try:
            prepared = self._prepare_execution()
            sharing_ast = self._sharing_ast
            default_limit = self._sharing_removed_limit
        finally:
            self._capture_sharing_ast = False
            self._sharing_default_top_level_limit = False
            self._sharing_removed_limit = None
            self._sharing_ast = None
        if prepared.engine != "clickhouse" or sharing_ast is None:
            raise ExposedHogQLError("Only ClickHouse-backed HogQL queries can share execution.")
        context_key = repr(
            (
                scope_key,
                self.team.pk,
                self.user.pk if self.user else None,
                id(self.context.user_access_control),
                self.context.bypass_warehouse_access_control,
                self.context.apply_events_retention_floor,
                _restriction_key(prepared.context.restricted_properties),
                self.query_modifiers,
                self.clickhouse_settings,
                self.workload,
                self.ch_user,
                self.limit_context,
                prepared.context.timezone,
                prepared.context.database.get_timezone() if prepared.context.database else None,
                prepared.context.database.get_week_start_day() if prepared.context.database else None,
            )
        )
        return SharingQuery(
            query_id=query_id,
            query=clone_expr(sharing_ast, clear_types=True, clear_locations=True),
            context_key=context_key,
            output_columns=tuple(self.print_columns),
            sharing_enabled=is_query_sharing_enabled(self.team),
            default_limit=default_limit,
        )

    @tracer.start_as_current_span("HogQLQueryExecutor.generate_clickhouse_sql")
    def generate_clickhouse_sql(self) -> tuple[str, HogQLContext]:
        prepared_execution = self._prepare_execution()
        return prepared_execution.sql, prepared_execution.context

    @tracer.start_as_current_span("HogQLQueryExecutor.generate_clickhouse_subquery_sql")
    def generate_clickhouse_subquery_sql(self) -> EmbeddedClickHouseQuery:
        prepared_execution = self._prepare_execution(embedded_select=True)
        if prepared_execution.engine != "clickhouse":
            raise ExposedHogQLError("Only ClickHouse-backed HogQL queries can be embedded.")
        return EmbeddedClickHouseQuery(
            sql=prepared_execution.sql,
            context=prepared_execution.context,
            settings=prepared_execution.context.top_level_settings,
        )

    @tracer.start_as_current_span("HogQLQueryExecutor.execute")
    def execute(self) -> HogQLQueryResponse:
        query = self.query
        started_at = timezone.now()
        try:
            return self._execute()
        except (CHQueryErrorUnknownIdentifier, QueryError) as error:
            if not names_a_missing_column(error) or not self._refreshed_stale_view_columns(started_at):
                raise
            # Shared catalogs were built from the columns the refresh just replaced, so the retry and later queries in a
            # batch must not reuse them.
            invalidate_shared_databases()
            return self._with_fresh_database(query).execute()

    def _refreshed_stale_view_columns(self, started_at: datetime) -> bool:
        view_ids = self.context.referenced_saved_query_ids
        if not self.refresh_stale_view_columns or not view_ids or self.user is None:
            return False
        try:
            if data_modeling_api.refresh_view_columns(self.team, view_ids, self.user):
                return True
            return data_modeling_api.views_updated_since(self.team, view_ids, started_at)
        except ConcurrencyLimitExceeded:
            return False
        except Exception as e:
            capture_exception(e, {"team_id": self.team.pk})
            return False

    def _add_view_freshness_warnings(self) -> None:
        if not self.context or not self.context.materialized_saved_query_ids:
            return
        try:
            warnings = data_modeling_api.view_freshness_warnings(
                self.team.pk, self.context.materialized_saved_query_ids, now=timezone.now()
            )
        except Exception as e:
            # A freshness lookup must never fail the query whose results it annotates.
            capture_exception(e, {"team_id": self.team.pk})
            return
        for saved_query_id, warning in warnings.items():
            self.context.add_data_warehouse_sync_warning(saved_query_id, warning)

    def _with_fresh_database(
        self, query: Union[str, ast.SelectQuery, ast.SelectSetQuery] | None
    ) -> "HogQLQueryExecutor":
        return dataclasses.replace(
            self,
            query=query,
            context=dataclasses.replace(self.context, database=None),
            refresh_stale_view_columns=False,
        )

    def _execute(self) -> HogQLQueryResponse:
        self._executing = True
        trace.get_current_span().set_attribute("team_id", self.team.pk)
        try:
            if self.send_raw_query and self.connection_id is not None:
                self._execute_raw_direct_query()
            else:
                prepared_execution = self._prepare_execution()

                if prepared_execution.engine == "direct_sql":
                    self._execute_direct_sql_query()
                    self._detect_warehouse_sources()
                elif self.clickhouse_sql is not None:
                    if self.clickhouse_sql == "":
                        self.results = []
                        self.types = []
                        if self.error is None:
                            self.error = "Unknown error"
                    else:
                        self._execute_clickhouse_query()
        finally:
            # Side-channel: push collected warnings to the query-runner-level accumulator even on
            # failure. The warning is often the actual explanation for the query error (e.g. a
            # FAILED warehouse sync left the table unreadable); throwing it away when execution
            # raises would hide the most useful signal.
            self._add_view_freshness_warnings()
            if self.context and self.context.data_warehouse_sync_warnings:
                record_warnings(self.context.data_warehouse_sync_warnings.values())

        warnings: list = []
        if self.context:
            warnings = list(self.context.data_warehouse_sync_warnings.values())
            access_control_warning = build_access_control_warning(self.context.access_control_restricted_resources)
            if access_control_warning:
                warnings.append(access_control_warning)
        return HogQLQueryResponse(
            query=self.query,
            hogql=self.hogql,
            clickhouse=self.direct_sql or self.clickhouse_sql,
            error=self.error,
            timings=self.timings.to_list(),
            results=self.results,
            columns=self.print_columns,
            column_formats=self._column_formats(),
            types=self.types,
            modifiers=self.query_modifiers,
            explain=self.explain,
            metadata=self.metadata,
            warnings=warnings or None,
            hasMore=self.has_more,
            limit=self.limit,
            offset=self.offset,
            used_data_warehouse_sources=self._serialized_warehouse_sources(),
        )

    def _serialized_warehouse_sources(self) -> Optional[list[DataWarehouseSourceUsage]]:
        """Warehouse source attribution is telemetry for authenticated app users only. It carries
        connector ids, connector types, and underlying table names, so it must never reach an
        anonymous/shared-link viewer — resolving a saved view exposes the tables behind it."""
        if not self.used_data_warehouse_sources:
            return None
        if self.user is None or not self.user.is_authenticated:
            return None
        return [
            DataWarehouseSourceUsage(
                id=s.id,
                source_type=s.source_type,
                table_name=s.table_name,
                uses_history_table=s.uses_history_table or None,
            )
            for s in self.used_data_warehouse_sources
        ]


hogql_execution_override: ContextVar[Callable[[HogQLQueryExecutor], HogQLQueryResponse] | None] = ContextVar(
    "hogql_execution_override", default=None
)


def _restriction_key(restricted: set[RestrictedProperty] | None) -> tuple[str, ...] | None:
    return tuple(sorted(repr(prop) for prop in restricted)) if restricted is not None else None


_MISSING_COLUMN_MESSAGES = (UNRESOLVED_FIELD_MESSAGE, FIELD_NOT_FOUND_MESSAGE)


def _debug_error_message(error: Exception) -> str:
    if isinstance(error, ClickHouseDriverError):
        return clickhouse_error_message(error)
    if isinstance(
        error,
        (
            ExposedHogQLError,
            ClickHouseAtCapacity,
            ClickHouseEstimatedQueryExecutionTimeTooLong,
            ClickHouseQueryMemoryLimitExceeded,
            ClickHouseQuerySizeExceeded,
            ClickHouseQueryTimeOut,
        ),
    ):
        return str(error)
    return "Unknown error"


def names_a_missing_column(error: Exception) -> bool:
    return isinstance(error, CHQueryErrorUnknownIdentifier) or str(error).startswith(_MISSING_COLUMN_MESSAGES)


def execute_hogql_query(*args, **kwargs) -> HogQLQueryResponse:
    from posthog.hogql_client.execute import (  # noqa: PLC0415 — the client imports this module, so a module-level import is circular
        execute_hogql_query as moved,
    )

    return moved(*args, **kwargs)
