import string
import dataclasses
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Optional, cast
from uuid import UUID

import re2

from posthog.hogql import ast
from posthog.hogql.ast import ConstantType, FieldTraverserType
from posthog.hogql.base import _T_AST
from posthog.hogql.compilation import MAX_VIEW_DEPTH, CompilationBudget, bounded_compilation, compilation_budget
from posthog.hogql.constants import SQL_TARGET_DIALECTS, HogQLDialect
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.direct_clickhouse_table import DirectClickHouseTable
from posthog.hogql.database.models import (
    DateDatabaseField,
    DateTimeDatabaseField,
    FieldTraverser,
    FunctionCallTable,
    LazyTable,
    SavedQuery,
    StringJSONDatabaseField,
    Table,
)
from posthog.hogql.database.s3_table import (
    DataWarehouseTable as HogQLDataWarehouseTable,
    S3Table,
)
from posthog.hogql.database.schema.document_embeddings import DocumentEmbeddingsTable, ModelSpecificEmbeddingTable
from posthog.hogql.database.schema.duckdb_table_functions import (
    build_opaque_function_call_table,
    is_dangerous_table_function,
)
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.database.schema.events_with_flag_calls import EventsWithFlagCallsTable
from posthog.hogql.database.schema.flag_evaluations import FlagEvaluationsTable
from posthog.hogql.database.schema.log_entries import (
    BatchExportLogEntriesTable,
    LogEntriesTable,
    ReplayConsoleLogsLogEntriesTable,
)
from posthog.hogql.database.schema.persons import PersonsTable
from posthog.hogql.database.trino_unnest_table import resolve_internal_trino_table_function
from posthog.hogql.errors import (
    UNRESOLVED_FIELD_MESSAGE,
    ImpossibleASTError,
    NotImplementedError,
    QueryError,
    ResolutionCycleError,
    ResolutionDepthExceededError,
    ResolutionError,
)
from posthog.hogql.escape_sql import quote_hogql_identifier, safe_identifier
from posthog.hogql.functions import find_hogql_posthog_function
from posthog.hogql.functions.action import matches_action
from posthog.hogql.functions.cohort import cohort_query_node
from posthog.hogql.functions.core import validate_function_args
from posthog.hogql.functions.explain_csp_report import explain_csp_report
from posthog.hogql.functions.mapping import FUNCTION_ALIASES, HOGQL_CLICKHOUSE_FUNCTIONS
from posthog.hogql.functions.posthog import BOT_DETECTION_FUNCTIONS
from posthog.hogql.functions.prompt_jev import PromptJevCall, is_decision_call
from posthog.hogql.functions.recording_button import recording_button
from posthog.hogql.functions.sparkline import sparkline
from posthog.hogql.functions.survey import get_survey_response, unique_survey_submissions_filter
from posthog.hogql.functions.traffic_type import (
    get_bot_name,
    get_bot_operator,
    get_bot_type,
    get_traffic_category,
    get_traffic_type,
    has_user_agent_rule,
    is_bot,
)
from posthog.hogql.functions.with_icon import with_icon
from posthog.hogql.hogqlx import HOGQLX_COMPONENTS, HOGQLX_TAGS, convert_to_hx
from posthog.hogql.join_sources import JoinSources
from posthog.hogql.parser import parse_select
from posthog.hogql.resolver_utils import (
    available_fields_suffix,
    expand_hogqlx_query,
    lookup_field_by_name,
    lookup_table_by_name,
    lookup_table_by_nested_name,
    suggest_field_names,
    suggested_field_fix,
    zero_argument_function_call,
)
from posthog.hogql.transforms.flag_calls_from_flag_evaluations import FlagCallScope, swap_flag_calls, swaps_flag_calls
from posthog.hogql.transforms.grouped_clauses import raise_on_whole_document_grouping
from posthog.hogql.transforms.trino.persons import (
    lower_trino_table,
    resolve_internal_trino_logical_table,
    resolve_trino_table_reference,
)
from posthog.hogql.transforms.trino.pivot import TrinoPivotLowerer
from posthog.hogql.type_system import (
    constant_type_from_runtime_type,
    infer_array_access_constant_type,
    infer_array_constant_type,
    infer_array_slice_constant_type,
    infer_cast_constant_type,
    infer_function_return_type,
    infer_try_cast_constant_type,
    infer_tuple_access_constant_type,
    least_common_supertype,
    parse_clickhouse_type,
)
from posthog.hogql.utils import map_virtual_properties
from posthog.hogql.visitor import CloningVisitor, TraversingVisitor, clone_expr

from posthog.dataclasses import frozen
from posthog.uuidt import UUIDT

# https://github.com/ClickHouse/ClickHouse/issues/23194 - "Describe how identifiers in SELECT queries are resolved"

# To quickly disable global joins, switch this to False
USE_GLOBAL_JOINS = False

_SAFE_TABLE_FUNCTION_NAME_RE = re2.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_UUID_GUARDED_COMPARE_OPS = (
    ast.CompareOperationOp.Eq,
    ast.CompareOperationOp.NotEq,
    ast.CompareOperationOp.In,
    ast.CompareOperationOp.NotIn,
    ast.CompareOperationOp.GlobalIn,
    ast.CompareOperationOp.GlobalNotIn,
)

_DATE_GUARDED_COMPARE_OPS = (
    *_UUID_GUARDED_COMPARE_OPS,
    ast.CompareOperationOp.Lt,
    ast.CompareOperationOp.LtEq,
    ast.CompareOperationOp.Gt,
    ast.CompareOperationOp.GtEq,
)


def _canonical_uuid(value: str) -> str | None:
    """The canonical dashed-hex form ClickHouse can parse, or None if the value isn't a UUID at all.

    Python's parser is deliberately more forgiving than ClickHouse's — surrounding whitespace,
    braces, a `urn:uuid:` prefix and the undashed 32-hex form all describe the same UUID, so they
    get normalized rather than rejected.
    """
    try:
        return str(UUID(value.strip()))
    except ValueError:
        return None


def _compared_field_name(node: ast.Expr) -> str | None:
    """The field as it would be written in HogQL, quoted where needed, such as `Ordered At`."""
    # The resolver wraps each field it resolves in a hidden alias that carries the field's name.
    if isinstance(node, ast.Alias):
        return quote_hogql_identifier(node.alias)
    if isinstance(node, ast.Field):
        return ".".join(str(part) if isinstance(part, int) else quote_hogql_identifier(part) for part in node.chain)
    return None


def _string_constants(node: ast.Expr) -> list[ast.Constant]:
    if isinstance(node, ast.Constant):
        return [node] if isinstance(node.value, str) else []
    if isinstance(node, (ast.Tuple, ast.Array)):
        return [expr for expr in node.exprs if isinstance(expr, ast.Constant) and isinstance(expr.value, str)]
    return []


# Tables whose IN-subqueries should be built once on the initiator (GLOBAL IN) rather than
# re-executed per shard of a distributed outer scan: sharded tables, and tables on another
# cluster (log_entries is a Distributed over the aux cluster, so a plain IN makes every shard
# of the outer query issue its own remote read against aux).
_GLOBAL_IN_TABLES: tuple[type, ...] = (
    EventsTable,
    FlagEvaluationsTable,
    LogEntriesTable,
    ModelSpecificEmbeddingTable,
)
_GLOBAL_IN_LAZY_TABLES: tuple[type, ...] = (
    ReplayConsoleLogsLogEntriesTable,
    BatchExportLogEntriesTable,
    EventsWithFlagCallsTable,
    DocumentEmbeddingsTable,
)


class _ShardedTableFinder(TraversingVisitor):
    def __init__(self) -> None:
        self.found = False

    def visit_table_type(self, node: ast.TableType) -> None:
        if isinstance(node.table, _GLOBAL_IN_TABLES):
            self.found = True

    def visit_lazy_table_type(self, node: ast.LazyTableType) -> None:
        if isinstance(node.table, _GLOBAL_IN_LAZY_TABLES):
            self.found = True


def _select_reads_sharded_table(node: ast.Expr) -> bool:
    finder = _ShardedTableFinder()
    finder.visit(node)
    return finder.found


EMPTY_SCOPE = ast.SelectQueryType()

type PostgresKeywordType = type[ast.DateType] | type[ast.DateTimeType]

POSTGRES_KEYWORD_TYPES: dict[str, PostgresKeywordType] = {
    "current_date": ast.DateType,
    "current_time": ast.DateTimeType,
    "current_timestamp": ast.DateTimeType,
    "localtime": ast.DateTimeType,
    "localtimestamp": ast.DateTimeType,
}

_HIGHER_ORDER_ARRAY_FUNCTIONS = frozenset(
    {
        "arrayall",
        "arraycount",
        "arrayexists",
        "arrayfill",
        "arrayfilter",
        "arrayfold",
        "arrayfirst",
        "arrayfirstindex",
        "arraylast",
        "arraylastindex",
        "arraymap",
        "arrayreversefill",
        "arrayreversesort",
        "arrayreversesplit",
        "arraysort",
        "arraysplit",
    }
)
_HIGHER_ORDER_MAP_FUNCTIONS = frozenset({"mapapply", "mapfilter"})

# Lock the resolver's keyword catalog to `ast.Keyword.__post_init__`'s allowlist; drift in either direction is a silent injection vector or a construction-time crash, so the two sets must move together.
assert POSTGRES_KEYWORD_TYPES.keys() == ast.VALID_KEYWORD_NAMES, (
    "POSTGRES_KEYWORD_TYPES and ast.VALID_KEYWORD_NAMES are out of sync — update both."
)

# Dialects that share Postgres's SQL surface (feature support, keyword set, syntax quirks).
# DuckDB is Postgres-wire compatible and accepts nearly all PG-specific constructs, so it
# takes the PG code path in the resolver.
_POSTGRES_FAMILY: frozenset[HogQLDialect] = frozenset({"postgres", "duckdb"})

# Dialects with native PIVOT/UNPIVOT support. Snowflake speaks the same standard-SQL
# `PIVOT (agg FOR col IN (...))` shape, so it joins the Postgres family here even though it
# isn't Postgres-wire compatible for the other gated constructs. `hogql` is included so the
# canonical round-trip (the re-printed `self.hogql`) doesn't reject a query the target dialect
# accepts.
_PIVOT_ONLY_DIALECTS: frozenset[HogQLDialect] = frozenset({"snowflake", "hogql"})
_PIVOT_DIALECTS: frozenset[HogQLDialect] = _POSTGRES_FAMILY | _PIVOT_ONLY_DIALECTS


def _select_from_is_pivot(select_from: "ast.JoinExpr | None") -> bool:
    return select_from is not None and isinstance(select_from.table, ast.PivotExpr)


def resolve_constant_data_type(constant: Any) -> ConstantType:
    if constant is None:
        return ast.UnknownType()
    if isinstance(constant, bool):
        return ast.BooleanType(nullable=False)
    if isinstance(constant, int):
        return ast.IntegerType(nullable=False)
    if isinstance(constant, float):
        return ast.FloatType(nullable=False)
    if isinstance(constant, str):
        return ast.StringType(nullable=False)
    if isinstance(constant, list):
        unique_types = {str(resolve_constant_data_type(item)) for item in constant}
        return ast.ArrayType(
            nullable=False,
            item_type=resolve_constant_data_type(constant[0]) if len(unique_types) == 1 else ast.UnknownType(),
        )
    if isinstance(constant, tuple):
        return ast.TupleType(nullable=False, item_types=[resolve_constant_data_type(item) for item in constant])
    if isinstance(constant, datetime) or type(constant).__name__ == "FakeDatetime":
        return ast.DateTimeType(nullable=False)
    if isinstance(constant, date) or type(constant).__name__ == "FakeDate":
        return ast.DateType(nullable=False)
    if isinstance(constant, UUID) or isinstance(constant, UUIDT):
        return ast.UUIDType(nullable=False)
    raise ImpossibleASTError(f"Unsupported constant type: {type(constant)}")


def resolve_table_scope(table_chain: list[str], context: HogQLContext, dialect: HogQLDialect) -> ast.SelectQueryType:
    """Resolve `SELECT * FROM <table_chain>` and return its query scope — the type other expressions
    resolve against to reference the table's columns. Raises `QueryError` if the database/table is
    unavailable. Caching, if wanted, is the caller's concern."""
    if context.database is None:
        raise QueryError("Database needs to be defined")

    if not context.database.has_table(table_chain):
        raise QueryError(f'Table "{".".join(table_chain)}" does not exist')

    select_node = ast.SelectQuery(
        select=[ast.Field(chain=["*"])],
        select_from=ast.JoinExpr(table=ast.Field(chain=cast(list[str | int], table_chain))),
    )
    select_node_with_types = cast(ast.SelectQuery, resolve_types(select_node, context, dialect))
    assert select_node_with_types.type is not None
    return select_node_with_types.type


def resolve_types_from_table(
    expr: ast.Expr, table_chain: list[str], context: HogQLContext, dialect: HogQLDialect
) -> ast.Expr:
    scope = resolve_table_scope(table_chain, context, dialect)
    return resolve_types(expr, context, dialect, [scope], resolver_factory=_signature_typing_resolver)


def _signature_typing_resolver(
    context: HogQLContext, dialect: HogQLDialect, scopes: Optional[list[ast.SelectQueryType]]
) -> "Resolver":
    resolver = Resolver(scopes=scopes, context=context, dialect=dialect)
    resolver.type_posthog_calls_by_signature = True
    return resolver


ResolverFactory = Callable[
    [HogQLContext, HogQLDialect, Optional[list["ast.SelectQueryType"]]],
    "Resolver",
]


def _mark_view_body(query: ast.SelectQuery | ast.SelectSetQuery, view_name: str) -> None:
    if isinstance(query, ast.SelectQuery):
        query.view_name = view_name
        return
    for branch in query.select_queries():
        _mark_view_body(branch, view_name)


@bounded_compilation
def resolve_types(
    node: _T_AST,
    context: HogQLContext,
    dialect: HogQLDialect,
    scopes: Optional[list[ast.SelectQueryType]] = None,
    resolver_factory: ResolverFactory | None = None,
    join_sources: JoinSources | None = None,
) -> _T_AST:
    """`node` with every type resolved. With `join_sources`, this records the `JoinExpr` that each resolved
    `JoinExpr` came from, and which joins the resolver added itself, such as one in a saved view's body or an inline
    cohort."""
    if resolver_factory is None:
        resolver = Resolver(scopes=scopes, context=context, dialect=dialect)
    else:
        resolver = resolver_factory(context, dialect, scopes)
    resolver.join_sources = join_sources
    return resolver.visit(node)


def swapping_flag_calls_in_views(resolver_factory: ResolverFactory | None) -> ResolverFactory:
    """A factory whose resolvers run `swap_flag_calls` on the body of each saved view they
    inline. Each resolver is otherwise the one `resolver_factory` builds."""

    def factory(
        context: HogQLContext, dialect: HogQLDialect, scopes: Optional[list[ast.SelectQueryType]]
    ) -> "Resolver":
        if resolver_factory is None:
            resolver = Resolver(scopes=scopes, context=context, dialect=dialect)
        else:
            resolver = resolver_factory(context, dialect, scopes)
        resolver.swap_flag_calls_in_views = True
        return resolver

    return factory


def _select_type_columns(
    select_type: ast.SelectQueryType | ast.SelectSetQueryType,
) -> list[tuple[str, ast.Type]]:
    if isinstance(select_type, ast.SelectSetQueryType):
        if select_type.columns:
            return list(select_type.columns.items())
        return _select_type_columns(select_type.types[0])
    return list(select_type.columns.items())


def unify_select_set_columns(
    select_types: list[ast.SelectQueryType | ast.SelectSetQueryType],
    dialect: HogQLDialect,
    context: HogQLContext,
    select_queries: list[ast.SelectQuery | ast.SelectSetQuery] | None = None,
) -> dict[str, ast.Type]:
    if not select_types:
        return {}

    branch_columns_per_select = [_select_type_columns(select_type) for select_type in select_types]
    first_columns = branch_columns_per_select[0]
    columns: dict[str, ast.Type] = {}
    for index, (column_name, _) in enumerate(first_columns):
        projection_index = index
        if dialect == "trino" and select_queries and isinstance(select_queries[0], ast.SelectQuery):
            for candidate_index, projection in enumerate(select_queries[0].select):
                if (isinstance(projection, ast.Alias) and projection.alias == column_name) or (
                    isinstance(projection, ast.Field) and projection.chain[-1] == column_name
                ):
                    projection_index = candidate_index
                    break
        branch_types: list[ast.ConstantType] = []
        for branch_index, branch_columns in enumerate(branch_columns_per_select):
            query = select_queries[branch_index] if select_queries else None
            if dialect == "trino" and isinstance(query, ast.SelectQuery) and projection_index < len(query.select):
                projection_type = query.select[projection_index].type
                branch_types.append(
                    projection_type.resolve_constant_type(context) if projection_type is not None else ast.UnknownType()
                )
                continue
            if index >= len(branch_columns):
                branch_types.append(ast.UnknownType())
                continue
            branch_type = branch_columns[index][1]
            branch_types.append(branch_type.resolve_constant_type(context))
        columns[column_name] = least_common_supertype(branch_types, dialect=dialect)
    return columns


_BY_NAME_SUFFIX = " BY NAME"


def _by_name_column_mismatch_error(canonical: list[str], names: list[str]) -> QueryError:
    canonical_set, names_set = set(canonical), set(names)
    details: list[str] = []
    if missing := [name for name in canonical if name not in names_set]:
        details.append(f"missing: {', '.join(missing)}")
    if extra := [name for name in names if name not in canonical_set]:
        details.append(f"unexpected: {', '.join(extra)}")
    return QueryError(
        f"BY NAME requires every branch of the set operation to have the same columns ({'; '.join(details)}). "
        "Add the missing columns to each branch explicitly, e.g. `NULL AS column_name`."
    )


def _remap_positional_ordinals(leaf: ast.SelectQuery, new_index_by_old: dict[int, int], dialect: HogQLDialect) -> None:
    # ClickHouse resolves bare integer literals in these clauses positionally (enable_positional_arguments
    # defaults to on), so a reordered select list must carry the ordinals along or `ORDER BY 2` silently
    # comes to mean a different column.
    referencing: list[ast.Expr] = [order.expr for order in leaf.order_by or []]
    referencing.extend(leaf.group_by or [])
    if leaf.limit_by:
        referencing.extend(leaf.limit_by.exprs)
    for expr in referencing:
        if dialect == "trino" and isinstance(expr, ast.PositionalRef):
            new_index = new_index_by_old.get(expr.index - 1)
            if new_index is not None:
                expr.index = new_index + 1
        elif isinstance(expr, ast.Constant) and isinstance(expr.value, int) and not isinstance(expr.value, bool):
            new_index = new_index_by_old.get(expr.value - 1)
            if new_index is not None:
                expr.value = new_index + 1


def _permute_set_operand(
    branch: ast.SelectQuery | ast.SelectSetQuery, permutation: list[int], dialect: HogQLDialect
) -> None:
    """Apply one positional permutation (new position -> old position) to every SELECT leaf of a set
    operand. Each leaf is validated on the way down, so a nested branch whose select list does not line
    up with the operand's columns raises instead of being silently truncated."""
    if isinstance(branch, ast.SelectSetQuery):
        for sub in branch.select_queries():
            _permute_set_operand(sub, permutation, dialect)
        branch_type = branch.type
        if isinstance(branch_type, ast.SelectSetQueryType) and branch_type.columns:
            names = list(branch_type.columns.keys())
            branch_type.columns = {names[old]: branch_type.columns[names[old]] for old in permutation}
        return
    if len(branch.select) != len(permutation):
        raise QueryError(
            "BY NAME requires every branch of the set operation to have the same number of columns "
            f"(expected {len(permutation)}, got {len(branch.select)})"
        )
    leaf_type = branch.type
    if not isinstance(leaf_type, ast.SelectQueryType) or len(leaf_type.columns) != len(branch.select):
        raise QueryError("BY NAME requires uniquely named columns in every branch of the set operation")
    _remap_positional_ordinals(branch, {old: new for new, old in enumerate(permutation)}, dialect)
    branch.select = [branch.select[old] for old in permutation]
    names = list(leaf_type.columns.keys())
    leaf_type.columns = {names[old]: leaf_type.columns[names[old]] for old in permutation}


class AliasCollector(TraversingVisitor):
    def __init__(self):
        super().__init__()
        self.aliases: list[str] = []

    def visit_alias(self, node: ast.Alias):
        self.aliases.append(node.alias)
        return node


class FieldCollector(TraversingVisitor):
    def __init__(self):
        super().__init__()
        self.fields: list[ast.Field] = []

    def visit_field(self, node: ast.Field):
        self.fields.append(node)
        return node


class CteReferenceBinder(TraversingVisitor):
    def __init__(self, names: set[str]) -> None:
        self.names = names

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        if isinstance(node.table, ast.Field) and node.table_schema is None:
            name = ".".join(str(part) for part in node.table.chain)
            if name in self.names:
                node.cte_name = name
        super().visit_join_expr(node)


class _FieldRootCollector(TraversingVisitor):
    """Collects the first chain segment of each field, ignoring lambda arguments.

    With `deep=False` it stops at nested SELECTs, because their names resolve against their own FROM."""

    def __init__(self, deep: bool = False) -> None:
        super().__init__()
        self.deep = deep
        self.roots: set[str] = set()
        self._lambda_args: list[set[str]] = []
        self._local_ctes: list[set[str]] = []

    def visit_lambda(self, node: ast.Lambda):
        self._lambda_args.append(set(node.args))
        try:
            super().visit_lambda(node)
        finally:
            self._lambda_args.pop()

    def visit_select_query(self, node: ast.SelectQuery):
        if self.deep:
            self._local_ctes.append(set(node.ctes or {}))
            try:
                super().visit_select_query(node)
            finally:
                self._local_ctes.pop()

    def visit_select_set_query(self, node: ast.SelectSetQuery):
        if self.deep:
            super().visit_select_set_query(node)

    def visit_field(self, node: ast.Field):
        if node.chain:
            root = str(node.chain[0])
            if not any(root in args for args in self._lambda_args) and not any(
                root in names for names in self._local_ctes
            ):
                self.roots.add(root)


class _OwnScopeVisitor(TraversingVisitor):
    """Skips nested SELECTs that read their own FROM, because their fields belong to that FROM."""

    def visit_select_query(self, node: ast.SelectQuery):
        if node.select_from is None:
            super().visit_select_query(node)


class _TableColumnFinder(_OwnScopeVisitor):
    """Finds a field bound to a table column."""

    def __init__(self, bound_names: Callable[[str], bool | None]) -> None:
        super().__init__()
        self.found = False
        self.bound_names = bound_names
        self.aliases: list[str] = []

    def visit_alias(self, node: ast.Alias):
        self.aliases.append(node.alias)
        super().visit_alias(node)

    def visit_field(self, node: ast.Field):
        field_type = node.type
        if isinstance(field_type, ast.FieldAliasType):
            # A read of another alias is table-bound exactly when that alias is.
            bound = self.bound_names(field_type.alias)
            if bound is not None:
                self.found = self.found or bound
                return
        while isinstance(field_type, ast.FieldAliasType):
            field_type = field_type.type
        if isinstance(field_type, (ast.FieldType, ast.PropertyType)):
            self.found = True


class _JoinDependencyFinder(_OwnScopeVisitor):
    """Finds a field bound to one of the given later JOIN tables, and the aliases read on the way."""

    def __init__(self, later: set[int]) -> None:
        super().__init__()
        self.later = later
        self.found = False
        self.aliases: set[str] = set()

    def visit_field(self, node: ast.Field):
        field_type = node.type
        while isinstance(field_type, ast.FieldAliasType):
            self.aliases.add(field_type.alias)
            field_type = field_type.type
        if isinstance(field_type, ast.PropertyType):
            field_type = field_type.field_type
        if isinstance(field_type, ast.FieldType) and id(field_type.table_type) in self.later:
            self.found = True


def _field_roots(node: ast.AST, deep: bool = False) -> set[str]:
    collector = _FieldRootCollector(deep=deep)
    collector.visit(node)
    return collector.roots


@frozen
class _PendingAliases:
    """A SELECT's scalar aliases that wait for its FROM."""

    pending: dict[str, ast.CTE]
    # The SELECT's resolved CTEs, in the order it attaches them to the resolved node.
    resolved: dict[str, ast.CTE]
    # The SELECT's CTE namespace, which nested SELECTs copy.
    namespace: dict[str, ast.CTE]


class Resolver(CloningVisitor):
    """The Resolver visits an AST and 1) resolves all fields, 2) assigns types to nodes, 3) expands all CTEs."""

    def __init__(
        self,
        context: HogQLContext,
        dialect: HogQLDialect = "clickhouse",
        scopes: Optional[list[ast.SelectQueryType]] = None,
        *,
        initial_view_name: str | None = None,
    ):
        super().__init__()
        # Each SELECT query creates a new scope (type). Store all of them in a list as we traverse the tree.
        self.scopes: list[ast.SelectQueryType] = scopes or []
        self.ctes: dict[str, ast.CTE] = {}
        self.current_view_depth: int = 0
        self._compilation_budget = compilation_budget.get() or CompilationBudget()
        # Seed unsaved queries so a body that reads its own name is a cycle.
        self.initial_view_name = initial_view_name
        self._resolving_saved_views: set[str] = {initial_view_name} if initial_view_name else set()
        # SelectSetQuery has no `view_name`, so track the source view by object identity.
        self.union_view_name_by_id: dict[int, str] = {}
        self._pending_saved_view: str | None = None
        self.swap_flag_calls_in_views = False
        self.type_posthog_calls_by_signature = False
        # The unresolved body that the flag call swap chose for each view, by the CTEs in scope where it was read. A
        # CTE's body can change the swap's decision, so the key holds each CTE's text. The text stays the same when
        # the resolver visits the same CTE again and builds a new node for it.
        self._flag_call_view_bodies: dict[
            tuple[str, frozenset[tuple[str, str]]], ast.SelectQuery | ast.SelectSetQuery
        ] = {}
        self.context = context
        self.dialect = dialect
        self.join_sources: JoinSources | None = None
        self.database = context.database
        self.cte_counter = 0
        self._scope_table_names: dict[int, dict[str, str]] = {}
        self._scope_table_column_aliases: dict[int, dict[str, list[str]]] = {}
        self._synthetic_using_join_aliases: set[str] = set()
        # Re-entrancy guard for argument-duplicating bot-lookup macros (see _expand_duplicating_macro).
        self._inside_posthog_macro_expansion: bool = False
        self._inside_insight_selection: bool = False
        # Marks whether the outermost SELECT has been entered. Used to keep a top-level `SELECT *`
        # on a direct-connection table literal (so the external server expands the star); nested and
        # CTE-body stars still expand to explicit columns so enclosing queries can read them.
        self._entered_root_select: bool = False
        # Unresolved scalar aliases that read the FROM clause, by id() of their SELECT's type.
        # UNION branches resolve their own copy against their own tables.
        self._from_scalar_aliases: dict[int, dict[str, ast.CTE]] = {}
        # Aliases still waiting for FROM, by id() of their SELECT's type.
        self._pending_from_aliases: dict[int, _PendingAliases] = {}
        # Resolved aliases that read their SELECT's tables, by id() of the CTE node, with that SELECT's type.
        # The tuple holds the CTE so its id() is not reused while the entry exists.
        self._table_bound_aliases: dict[int, tuple[ast.CTE, ast.SelectQueryType]] = {}
        # Keyed by id() of the owning SELECT's type. The type is stored too, so its id() stays unique.
        self._table_bound_expr_aliases: dict[int, tuple[ast.SelectQueryType, set[str]]] = {}
        # Each JOIN constraint being resolved, with its SELECT's scope and the first JOIN after it.
        # The resolver visits later joins before a constraint, but a scalar alias read there must not use them.
        self._join_constraints: list[tuple[ast.SelectQueryType, ast.JoinExpr | None]] = []
        # A declared FROM is a boundary even before its tables have been visited.
        self._unresolved_from_scopes: set[int] = set()

    def _get_scope_table_names(self, scope: ast.SelectQueryType) -> dict[str, str]:
        return self._scope_table_names.setdefault(id(scope), {})

    def _get_scope_table_column_aliases(self, scope: ast.SelectQueryType) -> dict[str, list[str]]:
        return self._scope_table_column_aliases.setdefault(id(scope), {})

    def visit(self, node: ast.AST | None):
        self._compilation_budget.check_time()
        if isinstance(node, ast.Expr) and node.type is not None:
            raise ResolutionError(
                f"Type already resolved for {type(node).__name__} ({type(node.type).__name__}). Can't run again."
            )
        resolved = super().visit(node)
        if self.join_sources is not None and isinstance(node, ast.JoinExpr):
            self.join_sources.record(resolved, node)
        return resolved

    def visit_select_set_query(self, node: ast.SelectSetQuery):
        parent_ctes = self.ctes
        self.ctes = dict(parent_ctes)

        initial = self.visit(node.initial_select_query)

        # Root WITH propagates to all subsequent branches. Branch-level CTEs shadow root CTEs.
        if isinstance(initial, ast.SelectQuery) and initial.ctes:
            for name, cte in initial.ctes.items():
                self.ctes[name] = cte

        # A root alias bound to the first branch's tables is re-resolved against each branch's own tables.
        from_scalar_aliases = (
            self._from_scalar_aliases.pop(id(initial.type), {}) if isinstance(initial, ast.SelectQuery) else {}
        )

        subsequent: list[ast.SelectSetNode] = []
        for expr in node.subsequent_select_queries:
            select_query = self._with_inherited_scalar_aliases(expr.select_query, from_scalar_aliases)
            subsequent.append(ast.SelectSetNode(set_operator=expr.set_operator, select_query=self.visit(select_query)))

        result = ast.SelectSetQuery(
            start=node.start,
            end=node.end,
            initial_select_query=initial,
            subsequent_select_queries=subsequent,
            limit=self.visit(node.limit) if node.limit is not None else None,
            offset=self.visit(node.offset) if node.offset is not None else None,
            limit_percent=node.limit_percent,
            limit_with_ties=node.limit_with_ties,
        )
        self._lower_by_name_operators(result)

        select_types = [
            result.initial_select_query.type,
            *(x.select_query.type for x in result.subsequent_select_queries),
        ]
        result.type = ast.SelectSetQueryType(
            types=select_types,  # type: ignore[arg-type]
            columns=unify_select_set_columns(select_types, self.dialect, self.context, result.select_queries()),  # type: ignore[arg-type]
        )

        self.ctes = parent_ctes

        return result

    def _lower_by_name_operators(self, node: ast.SelectSetQuery) -> None:
        """Align named set operands before positional type unification.

        ClickHouse accepts UNION rewrites. Trino also accepts chains from one
        INTERSECT or EXCEPT family. Mixed-precedence chains keep an explicit error.
        Other dialects retain their native syntax. Every input must have the same
        unique column names; the compiler does not invent missing columns.
        """
        if self.dialect not in {"clickhouse", "trino"}:
            return
        families = {sub.set_operator.split()[0] for sub in node.subsequent_select_queries}
        if (
            self.dialect == "trino"
            and len(families) > 1
            and any(sub.set_operator.endswith(_BY_NAME_SUFFIX) for sub in node.subsequent_select_queries)
        ):
            raise QueryError("Mixed set operators with BY NAME require explicit subqueries in the 'trino' dialect")
        for sub in node.subsequent_select_queries:
            if sub.set_operator.endswith(_BY_NAME_SUFFIX) and not sub.set_operator.startswith("UNION "):
                if self.dialect != "trino" or len(families) != 1:
                    raise QueryError(f"{sub.set_operator} is not supported in the '{self.dialect}' dialect")
        if not any(sub.set_operator.endswith(_BY_NAME_SUFFIX) for sub in node.subsequent_select_queries):
            return
        initial = node.initial_select_query
        if initial.type is None:
            raise ImpossibleASTError("Set operation branch has no resolved type")
        canonical = [name for name, _ in _select_type_columns(initial.type)]
        if len(set(canonical)) != len(canonical) or (
            isinstance(initial, ast.SelectQuery) and len(initial.select) != len(canonical)
        ):
            raise QueryError("BY NAME requires uniquely named columns in every branch of the set operation")
        index_by_name = {name: index for index, name in enumerate(canonical)}
        for sub in node.subsequent_select_queries:
            if not sub.set_operator.endswith(_BY_NAME_SUFFIX):
                continue
            branch = sub.select_query
            if branch.type is None:
                raise ImpossibleASTError("Set operation branch has no resolved type")
            names = [name for name, _ in _select_type_columns(branch.type)]
            if len(set(names)) != len(names):
                raise QueryError("BY NAME requires uniquely named columns in every branch of the set operation")
            if set(names) != set(index_by_name):
                raise _by_name_column_mismatch_error(canonical, names)
            branch_index_by_name = {name: index for index, name in enumerate(names)}
            _permute_set_operand(branch, [branch_index_by_name[name] for name in canonical], self.dialect)
            sub.set_operator = cast(ast.SetOperator, sub.set_operator[: -len(_BY_NAME_SUFFIX)])

    def visit_values_query(self, node: ast.ValuesQuery):
        resolved_rows: list[list[ast.Expr]] = []
        for row in node.rows:
            resolved_rows.append([self.visit(expr) for expr in row])

        if resolved_rows:
            expected_len = len(resolved_rows[0])
            for i, row in enumerate(resolved_rows):
                if len(row) != expected_len:
                    raise QueryError(f"VALUES row {i + 1} has {len(row)} columns, expected {expected_len}")

        columns: dict[str, ast.Type] = {}
        if resolved_rows:
            for j, expr in enumerate(resolved_rows[0]):
                col_name = f"col{j}"
                columns[col_name] = expr.type or ast.UnknownType()

        result = ast.ValuesQuery(
            start=node.start,
            end=node.end,
            rows=resolved_rows,
        )
        result.type = ast.SelectQueryType(columns=columns)
        return result

    def visit_unpivot_expr(self, node: ast.UnpivotExpr):
        if self.dialect not in _PIVOT_DIALECTS and self.dialect != "trino":
            raise QueryError(f"UNPIVOT is not allowed in {self.dialect} dialect")

        node = self._copy(node)

        # Resolve the source table in an isolated scope so we can use its columns.
        temp_scope = ast.SelectQueryType()
        self.scopes.append(temp_scope)
        try:
            if isinstance(node.table, ast.JoinExpr):
                temp_join = self.visit_join_expr(node.table)
                node.table = temp_join
            else:
                temp_join = self.visit_join_expr(ast.JoinExpr(table=cast(ast.Field, node.table)))
                node.table = cast(ast.Expr, temp_join.table)
            base_type = temp_join.type

            resolved_columns: list[ast.UnpivotColumn] = []
            unpivoted_names: set[str] = set()

            def _extract_unpivot_field(expr: ast.Expr) -> ast.Field | None:
                if isinstance(expr, ast.Field):
                    return expr
                if isinstance(expr, ast.Alias) and isinstance(expr.expr, ast.Field):
                    return expr.expr
                return None

            def resolve_unpivot_value(expr: ast.Expr) -> ast.Expr:
                resolved = self.visit(expr)
                field = _extract_unpivot_field(resolved)
                if field and field.chain:
                    unpivoted_names.add(str(field.chain[-1]))
                return field if field is not None else resolved

            for col in node.columns:
                resolved_values = [resolve_unpivot_value(val) for val in col.unpivot_values]
                resolved_columns.append(
                    ast.UnpivotColumn(
                        value_columns=self._copy(col.value_columns),
                        name_columns=self._copy(col.name_columns),
                        unpivot_values=resolved_values,
                    )
                )

            node.columns = resolved_columns

            for col in node.columns:
                value_is_tuple = isinstance(col.value_columns, ast.Tuple)
                name_is_tuple = isinstance(col.name_columns, ast.Tuple)
                value_len = len(cast(ast.Tuple, col.value_columns).exprs) if value_is_tuple else 1
                name_len = len(cast(ast.Tuple, col.name_columns).exprs) if name_is_tuple else 1

                if value_is_tuple != name_is_tuple:
                    raise QueryError("UNPIVOT value and name columns must both be tuples or both be single columns")
                if value_len != name_len:
                    raise QueryError(f"UNPIVOT value/name column tuple lengths must match ({value_len} vs {name_len})")

                for value in col.unpivot_values:
                    value_is_value_tuple = isinstance(value, ast.Tuple)
                    if value_is_tuple:
                        if not value_is_value_tuple:
                            raise QueryError(f"UNPIVOT IN values must be tuples of length {value_len}")
                        if len(cast(ast.Tuple, value).exprs) != value_len:
                            raise QueryError(f"UNPIVOT IN values must be tuples of length {value_len}")
                    else:
                        if value_is_value_tuple:
                            raise QueryError("UNPIVOT IN values must be single columns")

            columns: dict[str, ast.Type] = {}

            def add_column(name: str, column_type: ast.Type | None) -> None:
                if name in columns:
                    return
                columns[name] = column_type or ast.UnknownType()

            base_field_names: set[str] = set()
            if isinstance(base_type, ast.SelectQueryAliasType):
                base_type = base_type.select_query_type

            if isinstance(base_type, ast.SelectSetQueryType):
                base_type = base_type.types[0]

            if isinstance(base_type, ast.SelectQueryType):
                base_field_names = set(base_type.columns.keys())
                for name, col_type in base_type.columns.items():
                    if name not in unpivoted_names:
                        add_column(name, col_type)
            elif isinstance(base_type, ast.BaseTableType):
                base_field_names = set(base_type.resolve_database_table(self.context).get_asterisk().keys())
                for name in base_field_names:
                    if name not in unpivoted_names:
                        add_column(name, None)

            # Ensure unpivoted columns are not exposed from the base table.
            fallback_unpivoted: set[str] = set()
            for col in node.columns:
                for value in col.unpivot_values:
                    if isinstance(value, ast.Field) and value.chain:
                        fallback_unpivoted.add(str(value.chain[-1]))
            for name in unpivoted_names.union(fallback_unpivoted):
                columns.pop(name, None)

            def normalize_output_columns(expr: ast.Expr) -> tuple[ast.Expr, list[str]]:
                if isinstance(expr, ast.Tuple):
                    exprs = expr.exprs
                else:
                    exprs = [expr]
                names: list[str] = []
                normalized: list[ast.Expr] = []
                for item in exprs:
                    if isinstance(item, ast.Field) and len(item.chain) == 1:
                        name = str(item.chain[0])
                        names.append(name)
                        field = cast(ast.Field, clone_expr(item))
                        field.type = field.type or ast.UnknownType()
                        normalized.append(field)
                    else:
                        raise QueryError("UNPIVOT columns must be identifiers")
                if isinstance(expr, ast.Tuple):
                    return ast.Tuple(exprs=normalized), names
                return normalized[0], names

            def ensure_unpivot_value_valid(expr: ast.Expr) -> None:
                field = _extract_unpivot_field(expr)
                if not field or not field.chain:
                    return
                name = str(field.chain[-1])
                if base_field_names and name not in base_field_names:
                    raise QueryError(f'UNPIVOT value column "{name}" was not found in the source table')

            normalized_columns: list[ast.UnpivotColumn] = []
            for col in node.columns:
                value_expr, value_names = normalize_output_columns(col.value_columns)
                name_expr, name_names = normalize_output_columns(col.name_columns)
                for name in value_names:
                    add_column(name, None)
                for name in name_names:
                    add_column(name, None)
                for value in col.unpivot_values:
                    ensure_unpivot_value_valid(value)
                normalized_columns.append(
                    ast.UnpivotColumn(
                        value_columns=value_expr,
                        name_columns=name_expr,
                        unpivot_values=col.unpivot_values,
                    )
                )

            node.columns = normalized_columns

            select_query_type = ast.SelectQueryType(columns=columns)
            node.type = select_query_type

            # Final safety: ensure unpivoted value columns are removed from output columns.
            to_remove: set[str] = set()
            for col in node.columns:
                for value in col.unpivot_values:
                    field = _extract_unpivot_field(value)
                    if field and field.chain:
                        to_remove.add(str(field.chain[-1]))
            for name in to_remove:
                select_query_type.columns.pop(name, None)

            # Remove unpivoted columns by name from the original source list as well.
            for col in node.columns:
                for value in col.unpivot_values:
                    field = _extract_unpivot_field(value)
                    if field and field.chain:
                        select_query_type.columns.pop(str(field.chain[-1]), None)

            def attach_unpivot_types(expr: ast.Expr) -> None:
                if isinstance(expr, ast.Tuple):
                    for item in expr.exprs:
                        attach_unpivot_types(item)
                    return
                if isinstance(expr, ast.Field) and len(expr.chain) == 1:
                    name = str(expr.chain[0])
                    expr.type = ast.FieldType(name=name, table_type=select_query_type)

            for col in node.columns:
                attach_unpivot_types(col.value_columns)
                attach_unpivot_types(col.name_columns)
            return node
        finally:
            self.scopes.pop()

    def visit_pivot_expr(self, node: ast.PivotExpr):
        if self.dialect not in _PIVOT_DIALECTS and self.dialect != "trino":
            raise QueryError(f"PIVOT is not allowed in {self.dialect} dialect")

        node = self._copy(node)

        # Resolve the source table in an isolated scope so we can use its columns.
        temp_scope = ast.SelectQueryType()
        self.scopes.append(temp_scope)
        try:
            if isinstance(node.table, ast.JoinExpr):
                temp_join = self.visit_join_expr(node.table)
                node.table = temp_join
            else:
                temp_join = self.visit_join_expr(ast.JoinExpr(table=cast(ast.Field, node.table)))
                node.table = cast(ast.Expr, temp_join.table)
            base_type = temp_join.type

            node.aggregates = [self.visit(expr) for expr in node.aggregates]
            node.columns = [self.visit(col) for col in node.columns]
            if node.group_by:
                node.group_by = [self.visit(expr) for expr in node.group_by]

            columns: dict[str, ast.Type] = {}
            base_field_names: set[str] = set()
            if isinstance(base_type, ast.SelectQueryAliasType):
                base_type = base_type.select_query_type
            if isinstance(base_type, ast.SelectSetQueryType):
                base_type = base_type.types[0]

            if isinstance(base_type, ast.SelectQueryType):
                columns = dict(base_type.columns)
                base_field_names = set(base_type.columns.keys())
            elif isinstance(base_type, ast.BaseTableType):
                base_field_names = set(base_type.resolve_database_table(self.context).get_asterisk().keys())
                for name in base_field_names:
                    columns[name] = ast.UnknownType()
            allowed_prefixes: set[str] = set()
            if isinstance(temp_join, ast.JoinExpr):
                if temp_join.alias is not None:
                    allowed_prefixes.add(temp_join.alias)
                if isinstance(temp_join.table, ast.Field) and temp_join.table.chain:
                    allowed_prefixes.add(str(temp_join.table.chain[0]))

            def ensure_pivot_column_valid(expr: ast.Expr) -> None:
                collector = FieldCollector()
                collector.visit(expr)
                for field in collector.fields:
                    if not field.chain:
                        raise QueryError("PIVOT columns must be identifiers")
                    if field.chain == ["*"]:
                        continue
                    if len(field.chain) == 1:
                        column_name = str(field.chain[0])
                    elif len(field.chain) == 2 and str(field.chain[0]) in allowed_prefixes:
                        column_name = str(field.chain[1])
                    else:
                        raise QueryError("PIVOT columns must be identifiers")
                    if base_field_names and column_name not in base_field_names:
                        raise QueryError(f'PIVOT column "{column_name}" was not found in the source table')

            for col in node.columns:
                ensure_pivot_column_valid(col.column)
            for agg in node.aggregates:
                ensure_pivot_column_valid(agg)
            if node.group_by:
                for expr in node.group_by:
                    ensure_pivot_column_valid(expr)

            if self.dialect == "trino":
                source_columns = (
                    list(base_type.resolve_database_table(self.context).get_asterisk())
                    if isinstance(base_type, ast.BaseTableType)
                    else list(columns)
                )
                return self.visit(clone_expr(TrinoPivotLowerer().lower(node, source_columns), clear_types=True))
            node.type = ast.SelectQueryType(columns=columns)
            return node
        finally:
            self.scopes.pop()

    def visit_cte(self, node: ast.CTE):
        self.cte_counter += 1

        cte_expr = self._copy(node.expr)

        if node.recursive and isinstance(cte_expr, ast.SelectSetQuery):
            # For recursive CTEs, resolve the base case first to determine column types,
            # then register the CTE so the recursive branch can self-reference it.
            base_select = self._copy(cte_expr.initial_select_query)
            base_select = self.visit(base_select)

            placeholder = ast.CTE(
                name=node.name,
                expr=base_select,
                cte_type=node.cte_type,
                recursive=True,
                type=ast.CTETableType(name=node.name, select_query_type=base_select.type),
                materialized=node.materialized,
                using_key=node.using_key,
            )
            self.ctes[node.name] = placeholder

        cte_expr = self.visit(cte_expr)

        # If the CTE has a column name list, remap the type's columns
        if node.columns:
            if isinstance(cte_expr, ast.SelectQuery):
                if len(node.columns) != len(cte_expr.select):
                    raise QueryError(
                        f"CTE '{node.name}' has {len(cte_expr.select)} column(s) but {len(node.columns)} column name(s) were provided"
                    )

                # Remap the columns in the CTE's type to use the provided column names instead of the original ones.
                if cte_expr.type is not None:
                    cte_expr.type.columns = {
                        new_name: cte_expr.select[i].type or ast.UnknownType()
                        for i, new_name in enumerate(node.columns)
                    }
            elif isinstance(cte_expr, ast.SelectSetQuery):
                initial = cte_expr.initial_select_query
                while isinstance(initial, ast.SelectSetQuery):
                    initial = initial.initial_select_query
                if len(node.columns) != len(initial.select):
                    raise QueryError(
                        f"CTE '{node.name}' has {len(initial.select)} column(s) but {len(node.columns)} column name(s) were provided"
                    )

                # Remap the columns in the first type of the set query's type list.
                if cte_expr.type is not None:
                    first_type = cte_expr.type.types[0]
                    while isinstance(first_type, ast.SelectSetQueryType):
                        first_type = first_type.types[0]
                    first_type.columns = {
                        new_name: initial.select[i].type or ast.UnknownType() for i, new_name in enumerate(node.columns)
                    }
                    if cte_expr.type.columns:
                        cte_expr.type.columns = dict(zip(node.columns, cte_expr.type.columns.values()))

        if node.using_key is not None:
            if node.columns:
                valid_columns = set(node.columns)
            elif isinstance(cte_expr, ast.SelectQuery) and cte_expr.type:
                valid_columns = set(cte_expr.type.columns.keys())
            elif isinstance(cte_expr, ast.SelectSetQuery) and cte_expr.type:
                first_type = cte_expr.type.types[0]
                while isinstance(first_type, ast.SelectSetQueryType):
                    first_type = first_type.types[0]
                valid_columns = set(first_type.columns.keys())
            else:
                valid_columns = set()

            if valid_columns:
                invalid = [k for k in node.using_key if k not in valid_columns]
                if invalid:
                    raise QueryError(
                        f"USING KEY column(s) {', '.join(repr(k) for k in invalid)} not found in CTE '{node.name}'. "
                        f"Available columns: {', '.join(sorted(valid_columns))}"
                    )

        # Create a new CTE node instead of modifying the input
        # This ensures we can resolve CTEs even if they appear multiple times
        new_node = ast.CTE(
            start=node.start,
            end=node.end,
            type=ast.CTETableType(name=node.name, select_query_type=cast(ast.SelectQueryType, cte_expr.type)),
            name=node.name,
            expr=cte_expr,
            cte_type=node.cte_type,
            recursive=node.recursive,
            materialized=node.materialized,
            using_key=node.using_key,
            columns=node.columns,
        )

        self.cte_counter -= 1

        # Add this CTE to the current scope so subsequent CTEs can reference it
        self.ctes[node.name] = new_node

        return new_node

    def _with_inherited_scalar_aliases(
        self, node: ast.SelectQuery | ast.SelectSetQuery, inherited: dict[str, ast.CTE]
    ) -> ast.SelectQuery | ast.SelectSetQuery:
        """Copy into a UNION branch the inherited aliases it reads, directly or through another alias."""
        if not inherited:
            return node
        if isinstance(node, ast.SelectSetQuery):
            node = clone_expr(node)
            node.initial_select_query = self._with_inherited_scalar_aliases(node.initial_select_query, inherited)
            for branch in node.subsequent_select_queries:
                branch.select_query = self._with_inherited_scalar_aliases(branch.select_query, inherited)
            return node
        own = node.ctes or {}
        needed: set[str] = set()
        queue = [name for name in _field_roots(node, deep=True) if name in inherited and name not in own]
        while queue:
            name = queue.pop()
            if name not in needed:
                self._compilation_budget.inherit_scalar_alias()
                needed.add(name)
                # Deep, because a scalar subquery like `(SELECT n)` reads the enclosing scope's aliases.
                queue.extend(
                    dep for dep in _field_roots(inherited[name].expr, deep=True) if dep in inherited and dep not in own
                )
        if not needed:
            return node
        node = clone_expr(node)
        node.ctes = {**{name: cte for name, cte in inherited.items() if name in needed}, **own}
        return node

    def _resolve_pending_alias(self, owner: ast.SelectQueryType, name: str) -> ast.CTE:
        """Resolve a scalar alias against its own SELECT's scope, as if written where it is first read."""
        pending = self._pending_from_aliases[id(owner)].pending
        # Straight alias chains do not need a Python call frame per link. Leave other
        # expressions to normal resolution, where table and lambda precedence is known.
        chain: list[str] = []
        seen: set[str] = set()
        current = name
        while current in pending and current not in seen:
            seen.add(current)
            chain.append(current)
            expr = pending[current].expr
            if not isinstance(expr, ast.Field) or len(expr.chain) != 1:
                break
            dependency = str(expr.chain[0])
            if dependency not in pending:
                break
            # A FROM column takes precedence, so do not pre-resolve a same-named alias.
            with self._later_joins_hidden(owner):
                is_column = lookup_field_by_name(owner, dependency, self.context)
            if is_column:
                break
            current = dependency
        for dependency in reversed(chain):
            if dependency in pending:
                self._resolve_one_pending_alias(owner, dependency)
        return self._pending_from_aliases[id(owner)].namespace[name]

    def _resolve_one_pending_alias(self, owner: ast.SelectQueryType, name: str) -> ast.CTE:
        state = self._pending_from_aliases[id(owner)]
        cte = state.pending.pop(name)
        owner_index = next(i for i, scope in enumerate(self.scopes) if scope is owner)
        saved_scopes, saved_ctes = self.scopes, self.ctes
        self.scopes, self.ctes = self.scopes[: owner_index + 1], state.namespace
        try:
            hidden_error: QueryError | None = None
            with self._later_joins_hidden(owner) as hid_later_joins:
                try:
                    resolved = self.visit(cte)
                except QueryError as error:
                    if not hid_later_joins:
                        raise
                    hidden_error = error
            if hidden_error is not None:
                # Resolve again with every table visible, to report a later JOIN only when it is the cause.
                try:
                    self.visit(cte)
                except QueryError:
                    raise hidden_error
                raise self._later_join_alias_error(name) from hidden_error
        finally:
            self.scopes, self.ctes = saved_scopes, saved_ctes
        state.resolved[name] = resolved
        self._mark_if_table_bound(resolved, owner, state.namespace)
        return resolved

    def _later_join_tables(self, owner: ast.SelectQueryType) -> set[int]:
        """The id() of each table joined after the owner's JOIN constraint being resolved, if one is."""
        if not self._join_constraints or self._join_constraints[-1][0] is not owner:
            return set()
        later: set[int] = set()
        join = self._join_constraints[-1][1]
        while join is not None:
            if join.type is not None:
                later.add(id(join.type))
            join = join.next_join
        return later

    @contextmanager
    def _later_joins_hidden(self, owner: ast.SelectQueryType) -> Iterator[bool]:
        """Remove the later JOIN tables from the owner's scope, and restore them in their order on exit."""
        later = self._later_join_tables(owner)
        if not later:
            yield False
            return
        saved_tables, saved_anonymous = dict(owner.tables), list(owner.anonymous_tables)
        for alias in [alias for alias, table in owner.tables.items() if id(table) in later]:
            del owner.tables[alias]
        owner.anonymous_tables[:] = [table for table in owner.anonymous_tables if id(table) not in later]
        try:
            yield True
        finally:
            owner.tables.clear()
            owner.tables.update(saved_tables)
            owner.anonymous_tables[:] = saved_anonymous

    def _check_later_join_dependency(self, name: str, cte: ast.CTE, owner: ast.SelectQueryType) -> None:
        """Reject a resolved alias read in a JOIN constraint when it, or an alias it reads, needs a later JOIN.

        A later constraint can resolve the alias first, because the resolver visits later joins first."""
        later = self._later_join_tables(owner)
        if not later:
            return
        state = self._pending_from_aliases.get(id(owner))
        aliases = state.namespace if state is not None else self.ctes
        queue = [cte]
        seen: set[int] = set()
        while queue:
            current = queue.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            finder = _JoinDependencyFinder(later)
            finder.visit(current.expr)
            if finder.found:
                raise self._later_join_alias_error(name)
            queue.extend(aliases[dep] for dep in finder.aliases if dep in aliases)

    def _check_scalar_alias_scope(self, name: str) -> None:
        """Reject a read of a table-bound alias from another SELECT's FROM scope."""
        self._find_scalar_alias(name)

    def _find_scalar_alias(self, name: str) -> ast.CTE | None:
        """Find a scalar alias by name, rejecting a table-bound one read from inside another SELECT's FROM scope."""
        cte = self.ctes.get(name)
        bound = self._table_bound_aliases.get(id(cte)) if cte is not None else None
        if bound is None and (cte is not None or not self._pending_from_aliases):
            # Only a pending or a table-bound alias needs the scope walk below.
            return cte
        crossed_from = False
        for scope in reversed(self.scopes):
            if scope.is_lambda_type:
                continue
            state = self._pending_from_aliases.get(id(scope))
            is_owner_pending = cte is None and state is not None and name in state.pending
            if is_owner_pending or (bound is not None and bound[1] is scope):
                if crossed_from:
                    raise self._cross_scope_alias_error(name)
                if is_owner_pending:
                    return self._resolve_pending_alias(scope, name)
                assert cte is not None
                self._check_later_join_dependency(name, cte, scope)
                return cte
            if scope.tables or scope.anonymous_tables or id(scope) in self._unresolved_from_scopes:
                crossed_from = True
        if bound is not None and crossed_from:
            # The owner is a sibling UNION branch. ClickHouse copies that branch's WITH into this one.
            raise self._cross_scope_alias_error(name)
        return cte

    @staticmethod
    def _later_join_alias_error(name: str) -> QueryError:
        return QueryError(
            f"{UNRESOLVED_FIELD_MESSAGE}: {name}. A JOIN constraint can't read an alias that needs a later JOIN."
        )

    @staticmethod
    def _cross_scope_alias_error(name: str) -> QueryError:
        # ClickHouse evaluates the alias's text against the reading SELECT's tables, not the tables it was resolved against.
        return QueryError(
            f"Scalar WITH alias '{name}' references another SELECT's tables. "
            "Define it inside this SELECT, or rename any column that has the same name."
        )

    def _mark_if_table_bound(self, cte: ast.CTE, owner: ast.SelectQueryType, ctes: dict[str, ast.CTE]) -> None:
        if cte.cte_type != "column":
            return

        visible_scopes = [*self.scopes, owner]

        def bound_names(name: str) -> bool | None:
            alias = ctes.get(name)
            if alias is not None:
                return id(alias) in self._table_bound_aliases
            # A sibling SELECT can define an inline alias with the same name, so only enclosing SELECTs count.
            if any(name in self._table_bound_expr_aliases.get(id(scope), (None, ()))[1] for scope in visible_scopes):
                return True
            return None

        finder = _TableColumnFinder(bound_names)
        finder.visit(cte.expr)
        if finder.found:
            self._table_bound_aliases[id(cte)] = (cte, owner)
            # Inline aliases like `concat(t.x, '') AS z` inside the expression can be read on their own.
            _, inline_aliases = self._table_bound_expr_aliases.setdefault(id(owner), (owner, set()))
            inline_aliases.update(finder.aliases)

    def _scalar_alias_reads_from(
        self,
        cte: ast.CTE,
        from_scalar_aliases: dict[str, ast.CTE],
        local_names: set[str],
        deep_roots: Callable[[ast.CTE], set[str]],
    ) -> bool:
        """True when a scalar alias reads a name that this query's FROM can supply.

        An outer alias counts, because a column of the same name in FROM takes precedence over it."""
        if cte.cte_type != "column":
            return False
        if from_scalar_aliases and not deep_roots(cte).isdisjoint(from_scalar_aliases):
            return True
        for root in _field_roots(cte.expr):
            if root in local_names:
                continue
            if self.context.globals is not None and root in self.context.globals:
                continue
            if self.dialect in SQL_TARGET_DIALECTS and root.lower() in POSTGRES_KEYWORD_TYPES:
                continue
            return True
        return False

    def visit_select_query(self, node: ast.SelectQuery) -> ast.SelectQuery:
        """Visit each SELECT query or subquery."""
        with self.context.entering_select(node.view_name):
            return self._resolve_select_query(node)

    def _resolve_select_query(self, node: ast.SelectQuery) -> ast.SelectQuery:
        # Capture before visiting CTEs/subqueries (which re-enter here), so only the outermost query
        # counts as root — a top-level `SELECT *` on a direct table is kept literal below.
        is_root_select = not self._entered_root_select
        self._entered_root_select = True

        # This "SelectQueryType" is also a new scope for variables in the SELECT query.
        # We will add fields to it when we encounter them. This is used to resolve fields later.
        node_type = ast.SelectQueryType()

        parent_ctes = self.ctes

        # Track CTEs defined at this level (will be attached to new_node)
        current_level_ctes: dict[str, ast.CTE] | None = None

        # The scope goes on the stack before WITH, so aliases inside WITH expressions stay in this SELECT.
        self.scopes.append(node_type)
        if node.select_from is not None:
            self._unresolved_from_scopes.add(id(node_type))

        # First step: resolve all the "WITH" CTEs onto "self.ctes" if there are any.
        # A scalar alias that can read this query's columns waits until FROM has put its tables in scope,
        # because ClickHouse binds a name to the SELECT's own columns before an outer WITH alias.
        from_scalar_aliases: dict[str, ast.CTE] = {}
        if node.ctes:
            self.ctes = dict(parent_ctes)
            current_level_ctes = {}
            if node.select_from is not None:
                local_names = set(node.ctes)
                # Walk each expression's nested SELECTs at most once, and only when a check needs it.
                deep_roots_cache: dict[str, set[str]] = {}

                def deep_roots(cte: ast.CTE) -> set[str]:
                    if cte.name not in deep_roots_cache:
                        deep_roots_cache[cte.name] = _field_roots(cte.expr, deep=True)
                    return deep_roots_cache[cte.name]

                for cte in node.ctes.values():
                    if self._scalar_alias_reads_from(cte, from_scalar_aliases, local_names, deep_roots):
                        from_scalar_aliases[cte.name] = cte
                # Forward references to a deferred alias must also wait for FROM. Otherwise an
                # inherited alias of the same name could be captured with the wrong table type.
                dependents: dict[str, set[str]] = {}
                for cte in node.ctes.values():
                    if cte.cte_type == "column" and cte.name not in from_scalar_aliases:
                        for dependency in deep_roots(cte) & local_names:
                            dependents.setdefault(dependency, set()).add(cte.name)
                queue = list(from_scalar_aliases)
                while queue:
                    for name in dependents.get(queue.pop(), ()):
                        if name not in from_scalar_aliases:
                            from_scalar_aliases[name] = node.ctes[name]
                            queue.append(name)
                if from_scalar_aliases:
                    for name in from_scalar_aliases:
                        self.ctes.pop(name, None)
                    # Something read before FROM finishes resolves its alias on first use, see _resolve_pending_alias.
                    self._pending_from_aliases[id(node_type)] = _PendingAliases(
                        pending=dict(from_scalar_aliases),
                        resolved=current_level_ctes,
                        namespace=self.ctes,
                    )
            for cte in node.ctes.values():
                if cte.name in from_scalar_aliases:
                    continue
                resolved_cte = self.visit(cte)
                self._mark_if_table_bound(resolved_cte, node_type, self.ctes)
                current_level_ctes[cte.name] = resolved_cte
            node_type.ctes = current_level_ctes
        else:
            self.ctes = dict(parent_ctes)

        # Clone the select query, piece by piece
        new_node = ast.SelectQuery(
            start=node.start,
            end=node.end,
            type=node_type,
            # Set CTEs only if they were defined at this level (use resolved CTEs)
            ctes=current_level_ctes,
            # "select" needs a default value, so [] it is
            select=[],
        )

        # Visit the FROM clauses first. This resolves all table aliases onto self.scopes[-1]
        new_node.select_from = self.visit(node.select_from)
        self._unresolved_from_scopes.discard(id(node_type))

        if from_scalar_aliases:
            assert node.ctes is not None and current_level_ctes is not None
            pending = self._pending_from_aliases[id(node_type)].pending
            while pending:
                self._resolve_pending_alias(node_type, next(iter(pending)))
            del self._pending_from_aliases[id(node_type)]
            # Keep the written order, so the printed WITH defines each alias before its first use.
            ordered = {name: current_level_ctes[name] for name in node.ctes}
            current_level_ctes.clear()
            current_level_ctes.update(ordered)
            self._from_scalar_aliases[id(node_type)] = from_scalar_aliases

        if node.limit_percent and self.dialect not in _POSTGRES_FAMILY and self.dialect != "trino":
            if self.dialect == "clickhouse":
                if not (isinstance(node.limit, ast.Constant) and isinstance(node.limit.value, (int, float))):
                    raise QueryError("LIMIT percent with expressions is not supported in clickhouse dialect")
            else:
                raise QueryError(f"LIMIT percent is not allowed in {self.dialect} dialect")
        # TODO: Consider constant folding to catch out-of-range percent expressions.
        if node.limit_percent and isinstance(node.limit, ast.Constant) and isinstance(node.limit.value, (int, float)):
            limit_value = float(node.limit.value)
            if limit_value < 0 or limit_value > 100:
                raise QueryError("Limit percent must be between 0 and 100")

        # Array joins (pass 1 - so we can use aliases from the array join in columns)
        new_node.array_join_op = node.array_join_op
        ac = AliasCollector()
        array_join_aliases = []
        array_join_placeholders: dict[str, ast.FieldAliasType] = {}
        if node.array_join_list:
            for expr in node.array_join_list:
                ac.visit(expr)
            array_join_aliases = ac.aliases
            for key in array_join_aliases:
                if key in node_type.aliases:
                    raise QueryError(f"Cannot redefine an alias with the name: {key}")
                array_join_placeholders[key] = ast.FieldAliasType(alias=key, type=ast.UnknownType())
                node_type.aliases[key] = array_join_placeholders[key]

        # Visit all the "SELECT a,b,c" columns. Mark each for export in "columns".
        select_nodes = []
        for expr in node.select or []:
            if isinstance(expr, ast.SpreadExpr):
                raise QueryError("*COLUMNS(...) is not valid as a top-level SELECT item. Use COLUMNS(...) instead.")
            if isinstance(expr, ast.ColumnsExpr):
                expanded = self._columns_expr_exprs(expr)
                for col in expanded:
                    visited_col = self.visit(col)
                    select_nodes.append(visited_col)
                continue
            new_expr = self.visit(expr)
            if isinstance(new_expr.type, ast.AsteriskType):
                # A PIVOT produces output columns named after its IN-list values, which we can't
                # enumerate at resolve time. Snowflake names them in ways HogQL can't express, so
                # keep `*` literal and let Snowflake expand it. (UNPIVOT output IS knowable, so it
                # still expands normally.)
                if self.dialect == "snowflake" and _select_from_is_pivot(new_node.select_from):
                    select_nodes.append(new_expr)
                    continue
                # Direct-connect: keep a top-level `SELECT *` on a direct table literal so the
                # external server expands the star natively, matching its live schema and skipping
                # materialized/alias columns that a HogQL-expanded list would break on (CH error 47).
                # Restricted to the root select (is_direct_query is only set in the direct render
                # pass) so nested/CTE stars still expand and remain readable by enclosing queries.
                # Gated on has_complete_columns: a column-picker restriction makes the table's fields
                # a subset, so the star must expand from them — letting the server expand against the
                # unrestricted physical table would leak the columns the restriction hides.
                asterisk_direct_table = (
                    new_expr.type.table_type.resolve_database_table(self.context)
                    if isinstance(new_expr.type.table_type, ast.BaseTableType)
                    else None
                )
                if (
                    self.context.is_direct_query
                    and is_root_select
                    and isinstance(asterisk_direct_table, DirectClickHouseTable)
                    and asterisk_direct_table.has_complete_columns
                ):
                    select_nodes.append(new_expr)
                    continue
                columns = self._asterisk_columns(new_expr.type, chain_prefix=new_expr.chain[:-1])
                for col in columns:
                    visited_col = self.visit(col)
                    if isinstance(visited_col, ast.Field):
                        visited_col.from_asterisk = True
                    elif isinstance(visited_col, ast.Alias) and isinstance(visited_col.expr, ast.Field):
                        visited_col.expr.from_asterisk = True
                    select_nodes.append(visited_col)
            else:
                select_nodes.append(new_expr)

        columns_with_visible_alias: dict[str, bool] = {}
        for new_expr in select_nodes:
            if isinstance(new_expr.type, ast.FieldAliasType):
                alias = new_expr.type.alias
            elif isinstance(new_expr.type, ast.FieldType):
                alias = new_expr.type.name
            elif isinstance(new_expr.type, ast.ExpressionFieldType):
                alias = new_expr.type.name
            elif isinstance(new_expr, ast.Alias):
                alias = new_expr.alias
            elif isinstance(new_expr.type, ast.CallType):
                from posthog.hogql.printer import print_prepared_ast

                if self.dialect == "trino":
                    from posthog.hogql.printer.trino_hogql import (  # noqa: PLC0415 -- breaks printer/resolver import cycle
                        TrinoHogQLPrinter,
                    )

                    alias = safe_identifier(TrinoHogQLPrinter(context=self.context).visit(new_expr))
                else:
                    alias = safe_identifier(print_prepared_ast(node=new_expr, context=self.context, dialect="hogql"))
            else:
                alias = None

            if alias:
                # Make a reference of the first visible or last hidden expr for each unique alias name.
                if isinstance(new_expr, ast.Alias) and new_expr.hidden:
                    if alias not in node_type.columns or not columns_with_visible_alias.get(alias, False):
                        node_type.columns[alias] = new_expr.type or ast.UnknownType()
                        columns_with_visible_alias[alias] = False
                else:
                    node_type.columns[alias] = new_expr.type or ast.UnknownType()
                    columns_with_visible_alias[alias] = True

            # add the column to the new select query
            new_node.select.append(new_expr)

        # Array joins (pass 2 - so we can use aliases from columns in the array join)
        if node.array_join_list:
            for key in array_join_aliases:
                if key in node_type.aliases:
                    # delete the keys we added in the first pass to avoid "can't redefine" errors
                    del node_type.aliases[key]
            new_node.array_join_list = [self.visit(expr) for expr in node.array_join_list]
            for array_join_expr in new_node.array_join_list:
                if isinstance(array_join_expr, ast.Alias) and isinstance(array_join_expr.type, ast.FieldAliasType):
                    array_join_expr.type = ast.ArrayJoinAliasType(
                        alias=array_join_expr.alias, type=array_join_expr.type.type
                    )
                    if not array_join_expr.hidden:
                        node_type.aliases[array_join_expr.alias] = array_join_expr.type
                    # SELECT columns resolved against the pass 1 placeholder, so give it the item type.
                    placeholder = array_join_placeholders.get(array_join_expr.alias)
                    if placeholder is not None:
                        placeholder.type = array_join_expr.type.resolve_constant_type(self.context)

        # :TRICKY: Make sure to clone and visit _all_ SelectQuery nodes.
        new_node.where = self.visit(node.where)
        new_node.prewhere = self.visit(node.prewhere)
        new_node.having = self.visit(node.having)
        new_node.qualify = self.visit(node.qualify)
        if node.group_by:
            new_node.group_by = [self.visit(expr) for expr in node.group_by]
        new_node.group_by_mode = node.group_by_mode
        raise_on_whole_document_grouping(new_node, self.context)
        if node.order_by:
            new_node.order_by = [self.visit(expr) for expr in node.order_by]
        if node.interpolate is not None:
            new_node.interpolate = [self.visit(expr) for expr in node.interpolate]
        new_node.limit_by = self.visit(node.limit_by)
        new_node.limit = self.visit(node.limit)
        new_node.limit_with_ties = node.limit_with_ties
        new_node.limit_percent = node.limit_percent
        new_node.offset = self.visit(node.offset)
        new_node.distinct = node.distinct
        new_node.window_exprs = (
            {name: self.visit(expr) for name, expr in node.window_exprs.items()} if node.window_exprs else None
        )
        new_node.settings = node.settings.model_copy() if node.settings is not None else None
        new_node.view_name = node.view_name

        self.scopes.pop()

        self.ctes = parent_ctes

        return new_node

    def _asterisk_columns(self, asterisk: ast.AsteriskType, chain_prefix: list[str]) -> list[ast.Field]:
        """Expand an asterisk. Mutates `select_query.select` and `select_query.type.columns` with the new fields.

        If we have a chain prefix (for example, in the case of a table alias), we prepend it to the chain of the new fields.
        """
        if isinstance(asterisk.table_type, ast.ColumnAliasedTableType):
            return [ast.Field(chain=[*chain_prefix, key]) for key in asterisk.table_type.alias_to_original]
        if isinstance(asterisk.table_type, ast.BaseTableType):
            table = asterisk.table_type.resolve_database_table(self.context)
            database_fields = table.get_asterisk()
            return [ast.Field(chain=[*chain_prefix, key]) for key in database_fields.keys()]
        elif (
            isinstance(asterisk.table_type, ast.SelectSetQueryType)
            or isinstance(asterisk.table_type, ast.SelectQueryType)
            or isinstance(asterisk.table_type, ast.SelectQueryAliasType)
        ):
            select = asterisk.table_type

            # Recursion because might be an `ast.BaseTableType` such as `ast.SelectViewType`
            if isinstance(select, ast.SelectQueryAliasType):
                return self._asterisk_columns(ast.AsteriskType(table_type=select.select_query_type), chain_prefix)

            if isinstance(select, ast.SelectSetQueryType):
                select = select.types[0]

            if isinstance(select, ast.SelectQueryType):
                return [ast.Field(chain=[*chain_prefix, key]) for key in select.columns.keys()]
            else:
                raise QueryError("Can't expand asterisk (*) on subquery")
        else:
            raise QueryError(f"Can't expand asterisk (*) on a type of type {type(asterisk.table_type).__name__}")

    def _columns_expr_exprs(self, node: ast.ColumnsExpr) -> list[ast.Expr]:
        """Expand a COLUMNS() expression into individual fields or expressions."""
        if node.all_columns:
            scope = self.scopes[-1]
            table_names = self._get_scope_table_names(scope)
            table_column_aliases = self._get_scope_table_column_aliases(scope)
            table_fields: list[tuple[Optional[str], ast.Expr]] = []
            excluded_entries: list[tuple[Optional[str], str]] = []

            for alias, table_type in scope.tables.items():
                asterisk_type = ast.AsteriskType(table_type=table_type)
                try:
                    raw_fields = self._asterisk_columns(asterisk_type, chain_prefix=[])
                except QueryError:
                    continue
                resolved_fields: list[ast.Expr] = list(raw_fields)
                # For ColumnAliasedTableType, _asterisk_columns already returns
                # aliased names. Only apply manual remapping for other types.
                if not isinstance(table_type, ast.ColumnAliasedTableType):
                    column_aliases = table_column_aliases.get(alias)
                    if column_aliases:
                        resolved_fields = self._apply_column_aliases(resolved_fields, column_aliases)
                for field in resolved_fields:
                    table_fields.append((alias, field))

            for table_type in scope.anonymous_tables:
                asterisk_type = ast.AsteriskType(table_type=table_type)
                try:
                    all_fields = self._asterisk_columns(asterisk_type, chain_prefix=[])
                except QueryError:
                    continue
                for field in all_fields:
                    table_fields.append((None, field))

            if node.exclude:
                remaining_fields = list(table_fields)
                for raw_name in node.exclude:
                    name = str(raw_name)
                    parts = name.split(".")
                    column_name = parts[-1]
                    qualifier = ".".join(parts[:-1]) if len(parts) > 1 else None
                    excluded_entries.append((qualifier, column_name))

                    if len(parts) > 1:
                        qualifier = ".".join(parts[:-1])
                        candidate_aliases = [
                            alias
                            for alias in scope.tables.keys()
                            if alias == qualifier or table_names.get(alias) == qualifier
                        ]

                        if not candidate_aliases:
                            raise QueryError(f'Column "{column_name}" in EXCLUDE list was not found in {qualifier}')

                        found = False
                        filtered_fields: list[tuple[Optional[str], ast.Expr]] = []
                        for tbl_alias, tbl_field in remaining_fields:
                            field_name = str(tbl_field.chain[-1]) if isinstance(tbl_field, ast.Field) else None
                            if tbl_alias in candidate_aliases and field_name == column_name:
                                found = True
                                continue
                            filtered_fields.append((tbl_alias, tbl_field))

                        if not found:
                            raise QueryError(f'Column "{column_name}" in EXCLUDE list was not found in {qualifier}')

                        remaining_fields = filtered_fields
                        continue

                    unqualified_filtered: list[tuple[Optional[str], ast.Expr]] = []
                    found = False
                    for tbl_alias, tbl_field in remaining_fields:
                        field_name = str(tbl_field.chain[-1]) if isinstance(tbl_field, ast.Field) else None
                        if field_name == column_name:
                            found = True
                            continue
                        unqualified_filtered.append((tbl_alias, tbl_field))

                    if not found:
                        if len(scope.tables) == 1 and len(scope.anonymous_tables) == 0:
                            [only_alias] = list(scope.tables.keys())
                            table_label = table_names.get(only_alias, only_alias)
                        else:
                            table_label = "the selected tables"
                        raise QueryError(f'Column "{column_name}" in EXCLUDE list was not found in {table_label}')

                    remaining_fields = unqualified_filtered

                table_fields = remaining_fields

            if node.replace:
                excluded_column_names = {column_name for _, column_name in excluded_entries}
                for replace_name in node.replace.keys():
                    if replace_name in excluded_column_names:
                        raise QueryError(f'Column "{replace_name}" cannot occur in both EXCLUDE and REPLACE list')

                def matches_excluded(field: ast.Field) -> Optional[str]:
                    if not all(isinstance(part, str) for part in field.chain):
                        return None
                    column_name = cast(str, field.chain[-1])
                    qualifier = ".".join(cast(list[str], field.chain[:-1])) if len(field.chain) > 1 else None
                    for excluded_qualifier, excluded_column in excluded_entries:
                        if excluded_column != column_name:
                            continue
                        if excluded_qualifier is None:
                            return column_name
                        candidate_aliases = [
                            alias
                            for alias in scope.tables.keys()
                            if alias == excluded_qualifier or table_names.get(alias) == excluded_qualifier
                        ]
                        if qualifier in candidate_aliases:
                            return column_name
                    return None

                for replace_name, replace_expr in node.replace.items():
                    collector = FieldCollector()
                    collector.visit(replace_expr)
                    for field in collector.fields:
                        excluded_match = matches_excluded(field)
                        if excluded_match is not None:
                            raise QueryError(
                                f'Replace expression for "{replace_name}" cannot reference excluded column "{excluded_match}"'
                            )

                replace_match_counts = dict.fromkeys(node.replace.keys(), 0)
                replaced_fields: list[tuple[Optional[str], ast.Expr]] = []
                for tbl_alias, tbl_field in table_fields:
                    field_name = str(tbl_field.chain[-1]) if isinstance(tbl_field, ast.Field) else None
                    if field_name is not None and field_name in node.replace:
                        replacement = self._copy(node.replace[field_name])
                        replace_match_counts[field_name] += 1
                        replaced_fields.append((tbl_alias, ast.Alias(expr=replacement, alias=field_name)))
                    else:
                        replaced_fields.append((tbl_alias, tbl_field))

                missing = [name for name, count in replace_match_counts.items() if count == 0]
                if missing:
                    if len(scope.tables) == 1 and len(scope.anonymous_tables) == 0:
                        [only_alias] = list(scope.tables.keys())
                        table_label = table_names.get(only_alias, only_alias)
                    else:
                        table_label = "the selected tables"
                    raise QueryError(f'Column "{missing[0]}" in REPLACE list was not found in {table_label}')

                table_fields = replaced_fields

            matched_fields = [field for _, field in table_fields]
            if not matched_fields:
                raise QueryError("No columns matched the EXCLUDE list")
            return matched_fields

        if node.columns is not None:
            return list(node.columns)

        regex = node.regex or ""
        try:
            pattern = re2.compile(regex)
        except re2.error as e:
            raise QueryError(f"COLUMNS() has an invalid regex pattern: {e}")
        scope = self.scopes[-1]
        all_table_types: list[ast.TableOrSelectType] = list(scope.tables.values()) + list(scope.anonymous_tables)
        regex_matched_fields: list[ast.Expr] = []
        for table_type in all_table_types:
            asterisk_type = ast.AsteriskType(table_type=table_type)
            try:
                all_fields = self._asterisk_columns(asterisk_type, chain_prefix=[])
            except QueryError:
                continue
            for field in all_fields:
                col_name = field.chain[-1] if isinstance(field.chain[-1], str) else str(field.chain[-1])
                if pattern.search(col_name):
                    regex_matched_fields.append(field)
        if not regex_matched_fields:
            raise QueryError(f"No columns matched the COLUMNS('{node.regex}') expression")
        return regex_matched_fields

    def _apply_column_aliases(self, fields: list[ast.Expr], column_aliases: list[str]) -> list[ast.Expr]:
        if not column_aliases:
            return fields

        aliased_fields: list[ast.Expr] = []
        for index, field in enumerate(fields):
            if index >= len(column_aliases):
                aliased_fields.append(field)
                continue
            if not isinstance(field, ast.Field):
                aliased_fields.append(field)
                continue
            aliased = cast(ast.Field, clone_expr(field))
            aliased.chain = [*aliased.chain[:-1], column_aliases[index]]
            aliased_fields.append(aliased)

        return aliased_fields

    def _copy(self, node: _T_AST, clear_types: bool = False) -> _T_AST:
        # :TRICKY: Copy input subtrees with this, not clone_expr. A join copied without it has no source in
        # join_sources, and the flag call transform then refuses the query on mode 2.
        copy = clone_expr(node, clear_types=clear_types)
        if self.join_sources is not None:
            self.join_sources.record_copied_tree(copy, node)
        return copy

    def _check_saved_view_expansion(self, view_name: str) -> None:
        """Refuses to expand a view that is already being resolved, or one nested past the hard depth limit."""
        if view_name in self._resolving_saved_views:
            raise ResolutionCycleError(view_name, initial_view=self.initial_view_name)
        if self.current_view_depth >= MAX_VIEW_DEPTH:
            raise ResolutionDepthExceededError(
                self.current_view_depth + 1, MAX_VIEW_DEPTH, initial_view=self.initial_view_name
            )

    def _swap_flag_calls_in_view_body(
        self, body: ast.SelectQuery | ast.SelectSetQuery, view_name: str
    ) -> ast.SelectQuery | ast.SelectSetQuery:
        """`body`, unresolved, with each `events` scan of flag calls that the swap accepts reading
        `posthog.flag_evaluations`. The swap checks the body as a query of its own."""
        # The enclosing query's CTEs are in scope in the body. The swap reads `FROM events` as the table.
        if (
            not self.swap_flag_calls_in_views
            or "events" in self.ctes
            or not swaps_flag_calls(body, self.context, self.ctes)
        ):
            return body
        # Each resolve below visits the views that this body reads. Without the cache, each of those views would rerun
        # its own swap. A chain of views would then cost twice as much at each level.
        key = (view_name, frozenset((name, cte.expr.to_hogql()) for name, cte in self.ctes.items()))
        cached = self._flag_call_view_bodies.get(key)
        if cached is not None:
            return clone_expr(cached)

        def resolve(
            query: ast.SelectQuery | ast.SelectSetQuery, *, join_sources: JoinSources | None = None
        ) -> ast.SelectQuery | ast.SelectSetQuery:
            # The swap catches a resolution error and keeps the original body. A visit that raises leaves its scope
            # and CTEs on this resolver, so this function restores them.
            scopes, ctes, view_depth, cte_counter, outer_join_sources = (
                list(self.scopes),
                self.ctes,
                self.current_view_depth,
                self.cte_counter,
                self.join_sources,
            )
            # This visit skips the join that marks the view as being resolved, so it marks the view itself. Without
            # the mark, a view that reads itself would start a new swap of its own body at each level.
            self._resolving_saved_views.add(view_name)
            self.current_view_depth += 1
            # The swap's check reads `join_sources` for the joins of this body. A trial tree is not part of the
            # enclosing query, so the enclosing query's record does not get its joins.
            self.join_sources = join_sources
            try:
                resolved = self.visit(self._copy(query))
            finally:
                self._resolving_saved_views.remove(view_name)
                self.scopes[:] = scopes
                self.ctes, self.current_view_depth, self.cte_counter = ctes, view_depth, cte_counter
                self.join_sources = outer_join_sources
            return resolved

        chosen_body = swap_flag_calls(
            body, self.context, resolve, scope=FlagCallScope.view(view_name), enclosing_ctes=self.ctes
        ).source
        self._flag_call_view_bodies[key] = chosen_body
        return clone_expr(chosen_body)

    def visit_join_expr(self, node: ast.JoinExpr):
        """Visit each FROM and JOIN table or subquery."""

        if len(self.scopes) == 0:
            raise ImpossibleASTError("Unexpected JoinExpr outside a SELECT query")

        scope = self._get_scope()

        if isinstance(node.table, ast.HogQLXTag):
            node.table = expand_hogqlx_query(node.table, self.context.team_id)

        # Capture the bare column names of a USING constraint before resolution qualifies its
        # fields, so the constraint can be desugared into an ON constraint once the joined
        # table is in scope. SQL dialects require unqualified, both-sided column names inside
        # USING, but we resolve and print fields fully qualified.
        using_column_names: Optional[list[str]] = None
        if node.constraint and node.constraint.constraint_type == "USING":
            using_column_names = self._using_constraint_column_names(node.constraint)

        if isinstance(node.table, ast.Field):
            table_name_chain = [str(n) for n in node.table.chain]
            table_name_alias = "__".join(table_name_chain)
            table_alias: str = node.alias or table_name_alias
            if table_alias in scope.tables:
                raise QueryError(f'Already have joined a table called "{table_alias}". Can\'t redefine.')

            internal_table_function = (
                resolve_internal_trino_table_function(table_name_chain)
                if self.dialect == "trino" and node.table_args is not None
                else None
            )
            cte_table = (
                self.ctes.get(".".join(table_name_chain))
                if internal_table_function is None and node.table_schema is None
                else None
            )
            # Only bound references can carry an outer CTE into a generated lazy query.
            if cte_table is None and node.cte_name is not None:
                for inherited_scope in reversed(self.scopes):
                    cte_table = (inherited_scope.ctes or {}).get(node.cte_name)
                    if cte_table is not None:
                        break
            if cte_table:
                if cte_table.cte_type != "subquery":
                    # `expr AS name` aliases a value, so the database reads `FROM name` as the physical table
                    # of that name, which the printer does not guard because it treats the name as a CTE.
                    raise QueryError(
                        f"Cannot use scalar CTE {cte_table.name} as a table. "
                        f"Define it as `{cte_table.name} AS (SELECT ...)` to use it in a FROM clause."
                    )
                assert isinstance(cte_table.expr.type, ast.SelectQueryType | ast.SelectSetQueryType)
                # Use CTETableType so that fields are properly qualified with the CTE name when printed
                cte_table_type = ast.CTETableType(name=cte_table.name, select_query_type=cte_table.expr.type)
                node_type: ast.TableOrSelectType = cte_table_type
                if table_alias != table_name_alias:
                    # Use CTETableAliasType for aliased CTEs (e.g., FROM my_cte AS alias)
                    node_type = ast.CTETableAliasType(alias=table_alias, cte_table_type=cte_table_type)

                node = self._copy(node)
                if node.constraint and node.constraint.constraint_type == "USING":
                    # visit USING constraint before adding the table to avoid ambiguous names
                    node.constraint = self.visit_join_constraint(node.constraint)

                scope.tables[table_alias or cte_table.name] = node_type
                scope_table_names = self._get_scope_table_names(scope)
                scope_table_names[table_alias or cte_table.name] = cte_table.name
                if node.column_aliases:
                    scope_table_column_aliases = self._get_scope_table_column_aliases(scope)
                    scope_table_column_aliases[table_alias or cte_table.name] = node.column_aliases

                # :TRICKY: Make sure to clone and visit _all_ JoinExpr fields/nodes.
                node.type = node_type
                node.table = clone_expr(cast(ast.Field, node.table))
                node.table.type = cte_table_type
                node.cte_name = cte_table.name
                node.next_join = self.visit(node.next_join)
                node.alias = table_alias

                node.constraint = self._resolve_join_constraint(node, using_column_names)
                node.sample = self.visit(node.sample)

                return node

            if self.dialect == "trino":
                database_table = (
                    internal_table_function
                    or resolve_trino_table_reference(cast(ast.Field, node.table), self.context)
                    or resolve_internal_trino_logical_table(table_name_chain, self.context)
                )
            else:
                database_table = node.table_schema

            if database_table is None:
                try:
                    database_table = cast(Database, self.database).get_table(table_name_chain)
                except QueryError:
                    # Direct Postgres/DuckDB sources expose introspected table-valued functions
                    # (range, generate_series, unnest, …) via connection metadata. If the lookup
                    # failed but the name matches one of those, synthesize an opaque single-column
                    # table so the call resolves and the printer emits it as a passthrough.
                    opaque_table = self._build_opaque_table_function(table_name_chain, node)
                    if opaque_table is None:
                        raise
                    database_table = opaque_table

            self._record_read(database_table, ".".join(table_name_chain))

            if self.dialect == "trino":
                database_table = lower_trino_table(database_table, self.context)

            if isinstance(database_table, SavedQuery):
                self._check_saved_view_expansion(database_table.name)
                view_query = str(database_table.query)
                self._compilation_budget.expand_view(view_query)
                view_body = parse_select(view_query)
                _mark_view_body(view_body, database_table.name)
                node.table = self._swap_flag_calls_in_view_body(view_body, database_table.name)
                if self.join_sources is not None:
                    self.join_sources.record_added(node.table)
                node.alias = table_alias or database_table.name
                previous_pending = self._pending_saved_view
                self._pending_saved_view = database_table.name
                try:
                    return self.visit(node)
                finally:
                    self._pending_saved_view = previous_pending

            if isinstance(database_table, LazyTable):
                if isinstance(database_table, PersonsTable):
                    database_table = database_table.create_new_table_with_filter(node)
                    # The held copy is resolved later, outside this scope, so bind its CTE references now.
                    if database_table.filter is not None:
                        self.context.holds_join_filters = True
                        CteReferenceBinder(set(self.ctes)).visit(database_table.filter)
                node_table_type: ast.TableType | ast.LazyTableType = ast.LazyTableType(table=database_table)

            else:
                assert isinstance(database_table, ast.Table)
                node_table_type = ast.TableType(table=database_table)

            for scope_alias, scope_type in scope.tables.items():
                # An unaliased scan of a non-lazy table prints as its bare table name. `FROM posthog.events JOIN
                # events` would print both scans as `events`. ClickHouse then cannot tell them apart.
                if (
                    isinstance(scope_type, ast.TableType)
                    and scope_type == node_table_type
                    and scope_alias != table_alias
                    and database_table.to_printed_clickhouse(self.context) == table_alias
                ):
                    raise QueryError(
                        f'"{self._get_scope_table_names(scope)[scope_alias]}" and "{".".join(table_name_chain)}" '
                        "read the same table. Give one of them an alias."
                    )

            if isinstance(database_table, HogQLDataWarehouseTable) and database_table.table_id is not None:
                self._record_warehouse_sync_warnings(database_table.table_id)

            # Always add an alias for function call tables. This way `select table.* from table` is replaced with
            # `select table.* from something() as table`, and not with `select something().* from something()`.
            if node.column_aliases:
                # Build alias→original mapping from the table's visible columns
                # A column-aliased table cannot resolve a join, so traversers stay out of the mapping.
                asterisk_fields = [
                    key for key, field in database_table.get_asterisk().items() if not isinstance(field, FieldTraverser)
                ]
                if len(node.column_aliases) > len(asterisk_fields):
                    raise QueryError(
                        f"Table has {len(asterisk_fields)} column(s) available for aliasing "
                        f"but {len(node.column_aliases)} alias(es) were provided"
                    )
                seen_aliases: set[str] = set()
                for alias_name in node.column_aliases:
                    if alias_name in seen_aliases:
                        raise QueryError(f"Duplicate column alias '{alias_name}' in table alias '{table_alias}'")
                    seen_aliases.add(alias_name)
                alias_to_original: dict[str, str] = {}
                aliased_originals = set()
                for alias_name, orig_name in zip(node.column_aliases, asterisk_fields):
                    alias_to_original[alias_name] = orig_name
                    aliased_originals.add(orig_name)
                # Remaining columns keep their original names, unless
                # their name collides with an already-defined alias.
                for orig_name in asterisk_fields:
                    if orig_name not in aliased_originals and orig_name not in alias_to_original:
                        alias_to_original[orig_name] = orig_name
                node_type = ast.ColumnAliasedTableType(
                    alias=table_alias, table_type=node_table_type, alias_to_original=alias_to_original
                )
            elif (
                table_alias != table_name_alias
                or isinstance(database_table, FunctionCallTable)
                # `persons` and `posthog.persons` resolve to the same table, and their types compare equal.
                # `get_alias_for_table_type` returns the first scope entry with an equal type. Without an alias,
                # the second scan prints with the first scan's name.
                or node_table_type in scope.tables.values()
            ):
                node_type = ast.TableAliasType(alias=table_alias, table_type=node_table_type)
            else:
                node_type = node_table_type

            node = self._copy(node)
            if node.constraint and node.constraint.constraint_type == "USING":
                # visit USING constraint before adding the table to avoid ambiguous names
                node.constraint = self.visit_join_constraint(node.constraint)

            scope.tables[table_alias] = node_type
            scope_table_names = self._get_scope_table_names(scope)
            scope_table_names[table_alias] = ".".join(table_name_chain)
            if node.column_aliases and not isinstance(node_type, ast.ColumnAliasedTableType):
                scope_table_column_aliases = self._get_scope_table_column_aliases(scope)
                scope_table_column_aliases[table_alias] = node.column_aliases

            # :TRICKY: Make sure to clone and visit _all_ JoinExpr fields/nodes.
            node.type = node_type
            assert node.table is not None

            node.table = cast(ast.Field, clone_expr(node.table))
            node.table.type = node_table_type
            if node.table_args is not None:
                node.table_args = [self.visit(arg) for arg in node.table_args]
            node.next_join = self.visit(node.next_join)

            # Look ahead if current is events table and next is s3 table, global join must be used for distributed query on external data to work
            if USE_GLOBAL_JOINS:
                global_table: ast.TableType | None = None

                if isinstance(node.type, (ast.TableAliasType, ast.ColumnAliasedTableType)) and isinstance(
                    node.type.table_type, ast.TableType
                ):
                    global_table = node.type.table_type
                elif isinstance(node.type, ast.TableType):
                    global_table = node.type

                if global_table and isinstance(global_table.table, EventsTable):
                    next_join = node.next_join
                    is_global = False

                    while next_join:
                        if self._is_next_s3(next_join):
                            is_global = True
                        # Use GLOBAL joins for nested subqueries for S3 tables until https://github.com/ClickHouse/ClickHouse/pull/85839 is in
                        elif isinstance(next_join.type, ast.SelectQueryAliasType):
                            select_query_type = next_join.type.select_query_type
                            tables = self._extract_tables_from_query_type(select_query_type)
                            if any(self._is_s3_table(table) for table in tables):
                                is_global = True

                        next_join = next_join.next_join

                    # If there exists a S3 table in the chain, then all joins require to be a GLOBAL join
                    if is_global:
                        next_join = node.next_join
                        while next_join:
                            next_join.join_type = f"GLOBAL {next_join.join_type}"
                            next_join = next_join.next_join

            node.constraint = self._resolve_join_constraint(node, using_column_names)
            node.sample = self.visit(node.sample)

            # In case we had a function call table, and had to add an alias where none was present, mark it here
            if isinstance(node_type, (ast.TableAliasType, ast.ColumnAliasedTableType)) and node.alias is None:
                node.alias = node_type.alias

            return node

        elif isinstance(node.table, ast.SelectQuery) or isinstance(node.table, ast.SelectSetQuery):
            view_name = self._pending_saved_view
            self._pending_saved_view = None
            node = self._copy(node)
            if node.constraint and node.constraint.constraint_type == "USING":
                # visit USING constraint before adding the table to avoid ambiguous names
                node.constraint = self.visit_join_constraint(node.constraint)
            if node.alias is None:
                if self._join_chain_has_using(node):
                    node.alias = self._synthesize_using_join_alias(scope)
                elif node.join_type is not None:
                    node.alias = self._synthesize_join_alias(scope, node)

            # Only the body is on the dependency path; next_join contains sibling views.
            if view_name is not None:
                self._resolving_saved_views.add(view_name)
                self.current_view_depth += 1
            try:
                node.table = cast("ast.SelectQuery | ast.SelectSetQuery", super().visit(node.table))
            finally:
                if view_name is not None:
                    self.current_view_depth -= 1
                    self._resolving_saved_views.remove(view_name)
            if view_name is not None and isinstance(node.table, ast.SelectSetQuery):
                self.union_view_name_by_id[id(node.table)] = view_name

            # Remap column names if column_aliases is provided (e.g. AS v(id, name))
            if node.column_aliases and node.table.type:
                # Find the SelectQuery to count columns from the select list
                inner_select: ast.SelectQuery | ast.SelectSetQuery = node.table
                if isinstance(inner_select, ast.SelectSetQuery):
                    inner = inner_select.initial_select_query
                    while isinstance(inner, ast.SelectSetQuery):
                        inner = inner.initial_select_query
                    inner_select = inner

                num_cols = len(cast(ast.SelectQuery, inner_select).select)
                if len(node.column_aliases) != num_cols:
                    raise QueryError(
                        f"Subquery has {num_cols} column(s) but {len(node.column_aliases)} column name(s) were provided"
                    )

                # Remap the SelectQueryType columns dict.
                if isinstance(node.table.type, ast.SelectSetQueryType):
                    first_type = node.table.type.types[0]
                    while isinstance(first_type, ast.SelectSetQueryType):
                        first_type = first_type.types[0]
                    select_query_type = cast(ast.SelectQueryType, first_type)
                else:
                    select_query_type = cast(ast.SelectQueryType, node.table.type)

                # Build new columns from the select list's types, keyed by the alias column names
                select_list = cast(ast.SelectQuery, inner_select).select
                select_query_type.columns = {
                    new_name: (expr.type if expr.type is not None else ast.UnknownType())
                    for new_name, expr in zip(node.column_aliases, select_list)
                }

                # For non-postgres dialects, bake column aliases into the inner
                # SELECT as AS aliases so ClickHouse/HogQL (which don't support
                # the ``AS t(col1, col2)`` syntax) get correct column names.
                if self.dialect not in _POSTGRES_FAMILY:
                    inner_query = cast(ast.SelectQuery, inner_select)
                    new_select: list[ast.Expr] = []
                    for i, expr in enumerate(inner_query.select):
                        if i < len(node.column_aliases):
                            alias_name = node.column_aliases[i]
                            # Avoid wrapping if the expression is already aliased with the same name
                            if isinstance(expr, ast.Alias) and expr.alias == alias_name:
                                new_select.append(expr)
                            else:
                                new_select.append(ast.Alias(alias=alias_name, expr=expr, type=expr.type))
                        else:
                            new_select.append(expr)
                    inner_query.select = new_select
                    node.column_aliases = None

            if isinstance(node.table, ast.SelectQuery) and node.table.view_name is not None and node.alias is not None:
                if node.alias in scope.tables:
                    raise QueryError(
                        f'Already have joined a table called "{node.alias}". Can\'t join another one with the same name.'
                    )
                node.type = ast.SelectViewType(
                    alias=node.alias,
                    view_name=node.table.view_name,
                    table=(
                        self.database.get_table(node.table.view_name)
                        if self.dialect == "trino" and self.database is not None
                        else None
                    ),
                    select_query_type=cast(ast.SelectQueryType, node.table.type),
                )
                scope.tables[node.alias] = node.type
            elif node.alias is not None:
                if node.alias in scope.tables:
                    raise QueryError(
                        f'Already have joined a table called "{node.alias}". Can\'t join another one with the same name.'
                    )
                node.type = ast.SelectQueryAliasType(
                    alias=node.alias, select_query_type=cast(ast.SelectQueryType, node.table.type)
                )
                scope.tables[node.alias] = node.type
            else:
                node.type = cast(ast.TableOrSelectType, node.table.type)
                scope.anonymous_tables.append(cast(ast.SelectQueryType | ast.SelectSetQueryType, node.type))

            # :TRICKY: Make sure to clone and visit _all_ JoinExpr fields/nodes.
            node.next_join = self.visit(node.next_join)
            node.constraint = self._resolve_join_constraint(node, using_column_names)
            node.sample = self.visit(node.sample)

            return node

        elif isinstance(node.table, ast.ValuesQuery):
            node = self._copy(node)
            if node.constraint and node.constraint.constraint_type == "USING":
                # visit USING constraint before adding the table to avoid ambiguous names
                node.constraint = self.visit_join_constraint(node.constraint)
            node.table = cast(ast.ValuesQuery, self.visit(node.table))

            # Auto-generate alias and column_aliases when omitted so the
            # printed SQL contains column names that match the resolved
            # SelectQueryType (sugar syntax like DuckDB's col0, col1, ...).
            if not node.column_aliases and node.table.type:
                node.column_aliases = list(node.table.type.columns.keys())
                if node.alias is None:
                    node.alias = "values"

            # Remap column names if column_aliases is provided
            if node.column_aliases and node.table.type:
                num_cols = len(node.table.type.columns)
                if len(node.column_aliases) != num_cols:
                    raise QueryError(
                        f"VALUES has {num_cols} column(s) but {len(node.column_aliases)} column name(s) were provided"
                    )
                original_columns = node.table.type.columns
                node.table.type.columns = {
                    new_name: list(original_columns.values())[i] for i, new_name in enumerate(node.column_aliases)
                }

            if node.alias is not None:
                if node.alias in scope.tables:
                    raise QueryError(
                        f'Already have joined a table called "{node.alias}". Can\'t join another one with the same name.'
                    )
                node.type = ast.SelectQueryAliasType(
                    alias=node.alias, select_query_type=cast(ast.SelectQueryType, node.table.type)
                )
                scope.tables[node.alias] = node.type
            else:
                node.type = cast(ast.TableOrSelectType, node.table.type)
                scope.anonymous_tables.append(cast(ast.SelectQueryType, node.type))

            node.next_join = self.visit(node.next_join)
            node.constraint = self._resolve_join_constraint(node, using_column_names)
            node.sample = self.visit(node.sample)

            return node

        elif isinstance(node.table, ast.UnpivotExpr):
            node = self._copy(node)
            if node.constraint and node.constraint.constraint_type == "USING":
                node.constraint = self.visit_join_constraint(node.constraint)
            if node.alias is None and self._join_chain_has_using(node):
                node.alias = self._synthesize_using_join_alias(scope)

            node.table = cast(ast.UnpivotExpr, self.visit(node.table))

            if node.alias is not None:
                if node.alias in scope.tables:
                    raise QueryError(
                        f'Already have joined a table called "{node.alias}". Can\'t join another one with the same name.'
                    )
                node.type = ast.SelectQueryAliasType(
                    alias=node.alias, select_query_type=cast(ast.SelectQueryType, node.table.type)
                )
                scope.tables[node.alias] = node.type
            else:
                node.type = cast(ast.TableOrSelectType, node.table.type)
                scope.anonymous_tables.append(cast(ast.SelectQueryType, node.type))

            node.next_join = self.visit(node.next_join)
            node.constraint = self._resolve_join_constraint(node, using_column_names)
            node.sample = self.visit(node.sample)

            return node
        elif isinstance(node.table, ast.PivotExpr):
            node = self._copy(node)
            if node.constraint and node.constraint.constraint_type == "USING":
                node.constraint = self.visit_join_constraint(node.constraint)
            if node.alias is None and self._join_chain_has_using(node):
                node.alias = self._synthesize_using_join_alias(scope)

            node.table = cast(ast.PivotExpr, self.visit(node.table))

            if node.alias is not None:
                if node.alias in scope.tables:
                    raise QueryError(
                        f'Already have joined a table called "{node.alias}". Can\'t join another one with the same name.'
                    )
                node.type = ast.SelectQueryAliasType(
                    alias=node.alias, select_query_type=cast(ast.SelectQueryType, node.table.type)
                )
                scope.tables[node.alias] = node.type
            else:
                node.type = cast(ast.TableOrSelectType, node.table.type)
                scope.anonymous_tables.append(cast(ast.SelectQueryType, node.type))

            node.next_join = self.visit(node.next_join)
            node.constraint = self._resolve_join_constraint(node, using_column_names)
            node.sample = self.visit(node.sample)

            return node
        else:
            raise QueryError(f"A {type(node.table).__name__} cannot be used as a SELECT source")

    def _join_chain_has_using(self, node: ast.JoinExpr) -> bool:
        current: Optional[ast.JoinExpr] = node
        while current is not None:
            if current.constraint and current.constraint.constraint_type == "USING":
                return True
            current = current.next_join
        return False

    def _synthesize_using_join_alias(self, scope: ast.SelectQueryType) -> str:
        """Alias an aliasless sub-select that takes part in a USING join.

        Fields of an anonymous sub-select print unqualified, which inside the ON constraint a
        USING join desugars to is ambiguous next to the other join side — or a tautological
        self-comparison when both sides are anonymous. A synthetic alias lets the constraint
        qualify the sub-select's columns.
        """
        index = 1
        while f"__using_join_{index}" in scope.tables:
            index += 1
        alias = f"__using_join_{index}"
        self._synthetic_using_join_aliases.add(alias)
        return scope.register_implicit_table_alias(alias)

    def _synthesize_join_alias(self, scope: ast.SelectQueryType, node: ast.JoinExpr) -> str:
        """Alias a joined sub-select because ClickHouse requires a name for it."""
        reserved_aliases = set(scope.tables)
        next_join = node.next_join
        while next_join is not None:
            if next_join.alias is not None:
                reserved_aliases.add(next_join.alias)
            next_join = next_join.next_join

        index = 1
        while f"__join_{index}" in reserved_aliases:
            index += 1
        return scope.register_implicit_table_alias(f"__join_{index}")

    def _using_constraint_column_names(self, constraint: ast.JoinConstraint) -> list[str]:
        exprs = constraint.expr.exprs if isinstance(constraint.expr, ast.Tuple) else [constraint.expr]
        column_names: list[str] = []
        for expr in exprs:
            if not isinstance(expr, ast.Field) or len(expr.chain) == 0 or not isinstance(expr.chain[-1], str):
                raise QueryError("JOIN ... USING expects a column name or a list of column names")
            column_names.append(expr.chain[-1])
        return column_names

    def _resolve_join_constraint(
        self, node: ast.JoinExpr, using_column_names: Optional[list[str]]
    ) -> Optional[ast.JoinConstraint]:
        if node.constraint is None:
            return None
        # The later joins are already resolved here. _later_join_tables reads them only when an alias needs it.
        self._join_constraints.append((self.scopes[-1], node.next_join))
        try:
            if node.constraint.constraint_type == "USING":
                return self._desugar_using_constraint(node, using_column_names)
            return self.visit_join_constraint(node.constraint)
        finally:
            self._join_constraints.pop()

    def _qualify_using_field(self, expr: ast.Expr) -> None:
        while isinstance(expr, ast.Alias):
            expr = expr.expr
        if not isinstance(expr, ast.Field):
            return
        field_type = expr.type
        while isinstance(field_type, ast.FieldAliasType):
            field_type = field_type.type
        if not isinstance(field_type, ast.FieldType):
            return
        for alias, table_type in self._get_scope().tables.items():
            if table_type is field_type.table_type:
                expr.chain = [alias, expr.chain[-1]]
                return

    def _desugar_using_constraint(
        self, node: ast.JoinExpr, using_column_names: Optional[list[str]]
    ) -> ast.JoinConstraint:
        """Rewrite `JOIN t USING (col)` into `JOIN t ON left.col = t.col`.

        The USING expression was resolved before the joined table entered the scope, so it
        points at the left-hand column and prints fully qualified — which SQL dialects reject
        inside USING. Resolve the same column names against the joined table alone and emit
        an equivalent ON constraint instead.
        """
        constraint = node.constraint
        assert constraint is not None
        left_exprs = constraint.expr.exprs if isinstance(constraint.expr, ast.Tuple) else [constraint.expr]
        if using_column_names is None or len(using_column_names) != len(left_exprs):
            raise ImpossibleASTError("USING constraint columns are out of sync with its resolved expressions")
        compare_exprs: list[ast.Expr] = []
        for left_expr, column_name in zip(left_exprs, using_column_names):
            right_expr = self._resolve_using_column_on_joined_table(node, column_name)
            if self.dialect == "trino":
                # Trino clears resolved types before a second pass, so both ON fields need source qualifiers.
                self._qualify_using_field(left_expr)
                self._qualify_using_field(right_expr)
            compare_exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.Eq,
                    left=left_expr,
                    right=right_expr,
                    type=ast.BooleanType(nullable=False),
                )
            )
        expr: ast.Expr = (
            compare_exprs[0]
            if len(compare_exprs) == 1
            else ast.And(exprs=compare_exprs, type=ast.BooleanType(nullable=False))
        )
        return ast.JoinConstraint(expr=expr, constraint_type="ON")

    def _resolve_using_column_on_joined_table(self, node: ast.JoinExpr, column_name: str) -> ast.Expr:
        assert node.type is not None
        # An isolated scope containing only the joined table, so the column can't resolve
        # ambiguously against the left-hand tables. The scope key never reaches the printed
        # SQL - fields print via their resolved type.
        scope_name = node.alias or "__using_join_table"
        self.scopes.append(ast.SelectQueryType(tables={scope_name: node.type}))
        try:
            return self.visit(ast.Field(chain=[scope_name, column_name]))
        except (QueryError, ResolutionError) as err:
            has_user_alias = node.alias is not None and node.alias not in self._synthetic_using_join_aliases
            table_name = f' "{node.alias}"' if has_user_alias else ""
            raise QueryError(
                f"Unable to resolve USING column '{column_name}' on the right-hand table{table_name} of the join"
            ) from err
        finally:
            self.scopes.pop()

    def visit_hogqlx_tag(self, node: ast.HogQLXTag):
        if node.kind in HOGQLX_TAGS or node.kind in HOGQLX_COMPONENTS:
            return self.visit(convert_to_hx(node))
        return self.visit(expand_hogqlx_query(node, self.context.team_id))

    def visit_alias(self, node: ast.Alias):
        """Visit column aliases. SELECT 1, (select 3 as y) as x."""
        if len(self.scopes) == 0:
            raise QueryError("Aliases are allowed only within SELECT queries")

        scope = self._get_scope()
        if node.alias in scope.aliases and not node.hidden:
            raise QueryError(f"Cannot redefine an alias with the name: {node.alias}")
        if node.alias == "":
            raise ImpossibleASTError("Alias cannot be empty")

        node = super().visit_alias(node)
        node.type = ast.FieldAliasType(alias=node.alias, type=node.expr.type or ast.UnknownType())
        if not node.hidden:
            scope.aliases[node.alias] = node.type
        return node

    def visit_arithmetic_operation(self, node: ast.ArithmeticOperation):
        node = super().visit_arithmetic_operation(node)

        if node.left.type is None or node.right.type is None:
            return node

        left_type = node.left.type.resolve_constant_type(self.context)
        right_type = node.right.type.resolve_constant_type(self.context)

        if self.dialect == "trino" and node.op == ast.ArithmeticOperationOp.Div:
            node.type = ast.FloatType()
        elif isinstance(left_type, ast.IntegerType) and isinstance(right_type, ast.IntegerType):
            node.type = ast.IntegerType()
        elif isinstance(left_type, ast.FloatType) and isinstance(right_type, ast.FloatType):
            node.type = ast.FloatType()
        elif isinstance(left_type, ast.IntegerType) and isinstance(right_type, ast.FloatType):
            node.type = ast.FloatType()
        elif isinstance(left_type, ast.FloatType) and isinstance(right_type, ast.IntegerType):
            node.type = ast.FloatType()
        elif (
            node.op == ast.ArithmeticOperationOp.Sub
            and isinstance(left_type, ast.DateTimeType | ast.DateType)
            and isinstance(right_type, ast.DateTimeType | ast.DateType)
        ):
            # ClickHouse returns a number here, not a datetime, and a DateTime type would make the
            # printer wrap later references in toTimeZone() and fail with code 43. `Date - Date` is
            # Int32, and an integer unifies with a Decimal branch as ClickHouse does, which keeps
            # divideDecimal on a division. A DateTime duration is Int32 or Decimal(18, 6), a precision
            # HogQL does not carry, so Float is the widest numeric safe for both.
            if isinstance(left_type, ast.DateType) and isinstance(right_type, ast.DateType):
                node.type = ast.IntegerType()
            else:
                node.type = ast.FloatType()
        elif isinstance(left_type, ast.DateTimeType) or isinstance(right_type, ast.DateTimeType):
            node.type = ast.DateTimeType()
        elif (
            self.dialect == "trino"
            and node.op in (ast.ArithmeticOperationOp.Add, ast.ArithmeticOperationOp.Sub)
            and isinstance(left_type, ast.DateType)
            and isinstance(right_type, ast.IntegerType)
        ):
            # ClickHouse reads `Date ± Int` as a day offset; the Trino printer lowers it to date_add by this type.
            node.type = ast.DateType()
        elif isinstance(left_type, ast.DecimalType) or isinstance(right_type, ast.DecimalType):
            # ClickHouse widens Decimal combined with a Float to Float; Decimal combined with a
            # Decimal or Integer stays Decimal. Anything else (e.g. Decimal + String) is unknown.
            if isinstance(left_type, ast.FloatType) or isinstance(right_type, ast.FloatType):
                node.type = ast.FloatType()
            elif isinstance(left_type, ast.DecimalType | ast.IntegerType) and isinstance(
                right_type, ast.DecimalType | ast.IntegerType
            ):
                node.type = ast.DecimalType()
            else:
                node.type = ast.UnknownType()
        elif isinstance(left_type, ast.UnknownType) or isinstance(right_type, ast.UnknownType):
            node.type = ast.UnknownType()
        else:
            node.type = ast.UnknownType()

        node.type.nullable = left_type.nullable or right_type.nullable
        return node

    def _expand_duplicating_macro(self, node: ast.Call, builder: Callable[[], ast.Expr]) -> ast.Expr:
        """Build and resolve a bot-lookup macro whose builder duplicates its argument.

        The bot-lookup helpers reference the same multiMatchAnyIndex node in two positions
        (`_build_bot_array_lookup`), so each level copies the unvisited argument subtree, and a
        user-written duplicating macro nested inside another's argument would expand ~2^depth
        during resolution. The flag is set across the visit so the inner macro is rejected before
        the blowup compounds; it persists through any non-duplicating macro's plain visit in
        between, so `getTrafficType(toString(getBotName(...)))` is still caught. Only the
        duplicating bot-lookup macros set the flag — macros that embed their argument once or
        expand bounded, user-authored content (matchesAction's action, the survey filters) must
        not, or they would reject a legitimate macro reached during their expansion.
        """
        if self._inside_posthog_macro_expansion:
            raise QueryError(f"Function '{node.name}' cannot be nested inside another expanded function call.")
        self._inside_posthog_macro_expansion = True
        try:
            return self.visit(builder())
        finally:
            self._inside_posthog_macro_expansion = False

    def visit_call(self, node: ast.Call) -> ast.Expr:
        """Visit function calls."""

        if is_decision_call(node.name):
            spec = PromptJevCall.parse(node)
            node = self._copy(node, clear_types=True)
            node.args[0] = self.visit(spec.input)
            node.type = ast.CallType(
                name=node.name.lower(),
                arg_types=[],
                return_type=constant_type_from_runtime_type(parse_clickhouse_type(spec.clickhouse_type)),
            )
            return node

        if self.dialect == "trino" and node.name.lower() == "date":
            node = self._copy(node)
            node.name = "toDate"

        if node.name in FUNCTION_ALIASES:
            node = self._copy(node)
            node.name = FUNCTION_ALIASES[node.name]

        # Expand *COLUMNS(...) in function arguments
        expanded_args: list[ast.Expr] = []
        has_spread = False
        for arg in node.args:
            if isinstance(arg, ast.SpreadExpr) and isinstance(arg.expr, ast.ColumnsExpr):
                expanded_args.extend(self._columns_expr_exprs(arg.expr))
                has_spread = True
            else:
                expanded_args.append(arg)
        if has_spread:
            node = ast.Call(
                name=node.name,
                args=expanded_args,
                params=node.params,
                distinct=node.distinct,
                start=node.start,
                end=node.end,
            )

        declared_return_type = self._declared_posthog_return_type(node.name)
        if declared_return_type is not None:
            node = super().visit_call(node)
            node.type = ast.CallType(name=node.name, arg_types=[], return_type=declared_return_type)
            return node

        if func_meta := find_hogql_posthog_function(node.name):
            validate_function_args(node.args, func_meta.min_args, func_meta.max_args, node.name)

            if node.name == "sparkline":
                return self.visit(sparkline(node=node, args=node.args))
            if node.name == "recordingButton":
                return self.visit(recording_button(node=node, args=node.args))
            if node.name == "withIcon":
                return self.visit(with_icon(node=node, args=node.args))
            if node.name == "explainCSPReport":
                return self.visit(explain_csp_report(node=node, args=node.args))
            if node.name == "matchesAction":
                events_alias, _ = self._get_events_table_current_scope()
                if events_alias is None:
                    raise QueryError("matchesAction can only be used with the events table")
                return self.visit(
                    matches_action(node=node, args=node.args, context=self.context, events_alias=events_alias)
                )
            if node.name == "matchesInsight":
                from posthog.hogql.functions.insight import (
                    matches_insight,  # noqa: PLC0415 -- keeps query schemas off Django's startup path
                )

                if self._inside_insight_selection:
                    raise QueryError("Insight selections cannot contain another insight selection")
                events_alias, _ = self._get_events_table_current_scope()
                if events_alias is None:
                    raise QueryError("matchesInsight can only be used with the events table")
                self._inside_insight_selection = True
                try:
                    return self.visit(matches_insight(node, self.context, events_alias))
                finally:
                    self._inside_insight_selection = False
            if node.name == "getSurveyResponse":
                return self.visit(
                    get_survey_response(node=node, args=node.args, use_new_schema=self.context.uses_new_events_schema())
                )
            if node.name == "uniqueSurveySubmissionsFilter":
                return self.visit(
                    unique_survey_submissions_filter(node=node, args=node.args, team_id=self.context.team_id)
                )
            if node.name in ("isLikelyBot", "__preview_isBot"):
                # The two-arg form duplicates its IP argument across the per-prefix-length range
                # checks, and a project's user-agent rules duplicate the user-agent argument the
                # same way, so guard the expansion whenever either can happen. A one-arg call with
                # no user-agent rule embeds its argument once — rules on other properties read a
                # sibling field, not the argument — so it stays unguarded and can still be reached
                # inside another macro's expansion.
                modifiers = self.context.modifiers
                duplicates_argument = len(node.args) > 1 or has_user_agent_rule(modifiers)
                if duplicates_argument:
                    return self._expand_duplicating_macro(
                        node, lambda: is_bot(node=node, args=node.args, modifiers=modifiers)
                    )
                return self.visit(is_bot(node=node, args=node.args, modifiers=modifiers))
            # The bot-lookup builders below duplicate their argument, so they must expand under the
            # re-entrancy guard to bound nested expansion (see _expand_duplicating_macro).
            if node.name in ("getTrafficType", "__preview_getTrafficType"):
                return self._expand_duplicating_macro(
                    node, lambda: get_traffic_type(node=node, args=node.args, modifiers=self.context.modifiers)
                )
            if node.name in ("getTrafficCategory", "__preview_getTrafficCategory"):
                return self._expand_duplicating_macro(
                    node, lambda: get_traffic_category(node=node, args=node.args, modifiers=self.context.modifiers)
                )
            if node.name in ("getBotType", "__preview_getBotType"):
                return self._expand_duplicating_macro(
                    node, lambda: get_bot_type(node=node, args=node.args, modifiers=self.context.modifiers)
                )
            if node.name in ("getBotName", "__preview_getBotName"):
                return self._expand_duplicating_macro(
                    node, lambda: get_bot_name(node=node, args=node.args, modifiers=self.context.modifiers)
                )
            if node.name in ("getBotOperator", "__preview_getBotOperator"):
                return self._expand_duplicating_macro(
                    node, lambda: get_bot_operator(node=node, args=node.args, modifiers=self.context.modifiers)
                )
            if node.name in ("_defaultChannelType", "_domainType"):
                from posthog.hogql.database.schema.channel_type import (  # noqa: PLC0415 — avoid resolver->schema import cycle
                    expand_default_channel_type_call,
                    expand_domain_type_call,
                )

                builder = (
                    expand_default_channel_type_call if node.name == "_defaultChannelType" else expand_domain_type_call
                )
                return self._expand_duplicating_macro(node, lambda: builder(node.args))

        if self._is_higher_order_array_call(node):
            node = self._visit_higher_order_array_call(node)
        elif self._is_higher_order_map_call(node):
            node = self._visit_higher_order_map_call(node)
        else:
            node = super().visit_call(node)
        arg_types: list[ast.ConstantType] = []
        for arg in node.args:
            if arg.type:
                arg_types.append(arg.type.resolve_constant_type(self.context))
            else:
                arg_types.append(ast.UnknownType())
        param_types: Optional[list[ast.ConstantType]] = None
        if node.params is not None:
            param_types = []
            for i, param in enumerate(node.params):
                if param.type:
                    param_types.append(param.type.resolve_constant_type(self.context))
                else:
                    raise ResolutionError(f"Unknown type for function '{node.name}', parameter {i}")

        func_meta = HOGQL_CLICKHOUSE_FUNCTIONS.get(node.name, None)
        inference = infer_function_return_type(
            node.name,
            arg_types,
            args=node.args,
            meta=func_meta,
            dialect=self.dialect,
        )
        return_type = inference.return_type

        if node.name == "concat":
            return_type.nullable = False  # valid only if at least 1 param is not null
        elif inference.source == "legacy_signature" and not isinstance(return_type, ast.UnknownType):
            return_type.nullable = any(arg_type.nullable for arg_type in arg_types)

        if node.name.lower() in ("nullif", "tonullable") or node.name.lower().endswith("ornull"):
            return_type.nullable = True
        elif node.name.lower() == "assumenotnull":
            return_type.nullable = False

        if self.context.type_observability is not None:
            self.context.type_observability.record_function_call(
                function_name=node.name,
                return_type=return_type,
                signatures_present=bool(func_meta and func_meta.signatures),
            )

        node.type = ast.CallType(
            name=node.name,
            arg_types=arg_types,
            param_types=param_types,
            return_type=return_type,
        )
        return node

    def _declared_posthog_return_type(self, name: str) -> ConstantType | None:
        if not self.type_posthog_calls_by_signature or name not in BOT_DETECTION_FUNCTIONS:
            return None
        meta = find_hogql_posthog_function(name)
        if meta is None or not meta.signatures:
            return None
        return dataclasses.replace(meta.signatures[0][1])

    def _is_higher_order_array_call(self, node: ast.Call) -> bool:
        return (
            (
                node.name.lower() in _HIGHER_ORDER_ARRAY_FUNCTIONS
                or self.dialect == "trino"
                and node.name.lower() in {"arraycumsum", "arraycumsumnonnegative"}
            )
            and bool(node.args)
            and isinstance(node.args[0], ast.Lambda)
        )

    def _visit_higher_order_array_call(self, node: ast.Call) -> ast.Call:
        resolved_array_args = [self.visit(arg) for arg in node.args[1:]]
        lambda_arg_types = self._lambda_argument_types_from_array_args(
            node.name,
            resolved_array_args,
            lambda_arg_count=len(cast(ast.Lambda, node.args[0]).args),
        )
        return self._rebuild_higher_order_call(node, resolved_array_args, lambda_arg_types)

    @staticmethod
    def _is_higher_order_map_call(node: ast.Call) -> bool:
        return (
            node.name.lower() in _HIGHER_ORDER_MAP_FUNCTIONS
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Lambda)
        )

    def _visit_higher_order_map_call(self, node: ast.Call) -> ast.Call:
        resolved_map_args = [self.visit(arg) for arg in node.args[1:]]
        lambda_arg_types = self._lambda_argument_types_from_map_arg(
            resolved_map_args[0],
            lambda_arg_count=len(cast(ast.Lambda, node.args[0]).args),
        )
        return self._rebuild_higher_order_call(node, resolved_map_args, lambda_arg_types)

    def _rebuild_higher_order_call(
        self, node: ast.Call, resolved_args: list[ast.Expr], lambda_arg_types: list[ast.ConstantType]
    ) -> ast.Call:
        return ast.Call(
            start=None if self.clear_locations else node.start,
            end=None if self.clear_locations else node.end,
            type=None if self.clear_types else node.type,
            name=node.name,
            args=[
                self._visit_lambda_with_argument_types(cast(ast.Lambda, node.args[0]), lambda_arg_types),
                *resolved_args,
            ],
            params=[self.visit(param) for param in node.params] if node.params is not None else None,
            distinct=node.distinct,
            within_group=[self.visit(order_by) for order_by in node.within_group] if node.within_group else None,
            order_by=[self.visit(expr) for expr in node.order_by] if node.order_by is not None else None,
            filter_expr=self.visit(node.filter_expr) if node.filter_expr is not None else None,
        )

    def _lambda_argument_types_from_array_args(
        self, function_name: str, array_args: list[ast.Expr], lambda_arg_count: int
    ) -> list[ast.ConstantType]:
        if function_name.lower() == "arrayfold":
            return self._lambda_argument_types_from_array_fold_args(array_args, lambda_arg_count)

        arg_types: list[ast.ConstantType] = []
        for index in range(lambda_arg_count):
            if index >= len(array_args):
                arg_types.append(ast.UnknownType())
                continue

            array_type = (array_args[index].type or ast.UnknownType()).resolve_constant_type(self.context)
            arg_types.append(infer_array_access_constant_type(array_type))
        return arg_types

    def _lambda_argument_types_from_array_fold_args(
        self, array_args: list[ast.Expr], lambda_arg_count: int
    ) -> list[ast.ConstantType]:
        if not array_args:
            return [ast.UnknownType() for _ in range(lambda_arg_count)]

        accumulator_type = (array_args[-1].type or ast.UnknownType()).resolve_constant_type(self.context)
        item_types = [
            infer_array_access_constant_type((array_arg.type or ast.UnknownType()).resolve_constant_type(self.context))
            for array_arg in array_args[:-1]
        ]
        available_types = [accumulator_type, *item_types]
        return [
            available_types[index] if index < len(available_types) else ast.UnknownType()
            for index in range(lambda_arg_count)
        ]

    def _lambda_argument_types_from_map_arg(self, map_arg: ast.Expr, lambda_arg_count: int) -> list[ast.ConstantType]:
        map_type = (map_arg.type or ast.UnknownType()).resolve_constant_type(self.context)
        if isinstance(map_type, ast.MapType):
            map_arg_types = [map_type.key_type, map_type.value_type]
        else:
            map_arg_types = [ast.UnknownType(), ast.UnknownType()]

        return [
            map_arg_types[index] if index < len(map_arg_types) else ast.UnknownType()
            for index in range(lambda_arg_count)
        ]

    def _visit_lambda_with_argument_types(self, node: ast.Lambda, arg_types: list[ast.ConstantType]) -> ast.Lambda:
        node_type = ast.SelectQueryType(parent=self.scopes[-1] if len(self.scopes) > 0 else None, is_lambda_type=True)

        for index, arg in enumerate(node.args):
            constant_type = arg_types[index] if index < len(arg_types) else ast.UnknownType()
            node_type.aliases[arg] = ast.FieldAliasType(
                alias=arg,
                type=ast.LambdaArgumentType(name=arg, constant_type=constant_type),
            )

        self.scopes.append(node_type)

        new_node = self._copy(node)
        new_node.type = node_type
        new_node.expr = self.visit(new_node.expr)

        self.scopes.pop()

        return new_node

    def visit_expr_call(self, node: ast.ExprCall):
        raise QueryError("You can only call simple functions in HogQL, not expressions")

    def visit_block(self, node: ast.Block):
        raise QueryError("You can not use blocks in HogQL")

    def visit_lambda(self, node: ast.Lambda):
        """Visit each SELECT query or subquery."""
        # Each Lambda is a new scope in field name resolution.
        # This type keeps track of all lambda arguments that are in scope.
        node_type = ast.SelectQueryType(parent=self.scopes[-1] if len(self.scopes) > 0 else None, is_lambda_type=True)

        for arg in node.args:
            node_type.aliases[arg] = ast.FieldAliasType(alias=arg, type=ast.LambdaArgumentType(name=arg))

        self.scopes.append(node_type)

        new_node = self._copy(node)
        new_node.type = node_type
        new_node.expr = self.visit(new_node.expr)

        self.scopes.pop()

        return new_node

    def visit_window_function(self, node: ast.WindowFunction):
        node = cast(ast.WindowFunction, super().visit_window_function(node))
        value_exprs = [*(node.exprs or []), *(node.args or [])]
        arg_types = [(expr.type or ast.UnknownType()).resolve_constant_type(self.context) for expr in value_exprs]
        func_meta = HOGQL_CLICKHOUSE_FUNCTIONS.get(node.name, None)
        inference = infer_function_return_type(
            node.name,
            arg_types,
            args=value_exprs,
            meta=func_meta,
            dialect=self.dialect,
        )
        node.type = inference.return_type
        return node

    def visit_try_cast(self, node: ast.TryCast):
        if self.dialect not in _POSTGRES_FAMILY and self.dialect != "trino":
            raise QueryError(f"TRY_CAST is not allowed in {self.dialect} dialect")
        node = self._copy(node)
        node.expr = self.visit(node.expr)
        node.type = infer_try_cast_constant_type(node.type_name, self.dialect)
        return node

    def visit_type_cast(self, node: ast.TypeCast):
        node = self._copy(node)
        node.expr = self.visit(node.expr)
        input_type = (node.expr.type or ast.UnknownType()).resolve_constant_type(self.context)
        node.type = infer_cast_constant_type(node.type_name, input_type, self.dialect)
        return node

    def visit_positional_ref(self, node: ast.PositionalRef):
        if self.dialect not in _POSTGRES_FAMILY and self.dialect != "trino":
            raise QueryError(f"Positional references are not allowed in {self.dialect} dialect")
        node = self._copy(node)
        node.type = ast.UnknownType()
        return node

    def visit_array_slice(self, node: ast.ArraySlice):
        if self.dialect not in _POSTGRES_FAMILY and self.dialect not in {"clickhouse", "trino"}:
            raise QueryError(f"Array slices are not allowed in {self.dialect} dialect")
        node = self._copy(node)
        node.array = self.visit(node.array)
        if node.start_expr is not None:
            node.start_expr = self.visit(node.start_expr)
        if node.end_expr is not None:
            node.end_expr = self.visit(node.end_expr)
        node.type = infer_array_slice_constant_type(
            (node.array.type or ast.UnknownType()).resolve_constant_type(self.context)
        )
        return node

    def visit_array(self, node: ast.Array):
        node = cast(ast.Array, super().visit_array(node))
        node.type = infer_array_constant_type(
            [(expr.type or ast.UnknownType()).resolve_constant_type(self.context) for expr in node.exprs],
            dialect=self.dialect,
        )
        return node

    def visit_tuple(self, node: ast.Tuple):
        node = cast(ast.Tuple, super().visit_tuple(node))
        node.type = ast.TupleType(
            nullable=False,
            item_types=[(expr.type or ast.UnknownType()).resolve_constant_type(self.context) for expr in node.exprs],
        )
        return node

    def visit_field(self, node: ast.Field):
        """Visit a field such as ast.Field(chain=["e", "properties", "$browser"])"""
        if len(node.chain) == 0:
            raise ResolutionError("Invalid field access with empty chain")

        scope = self._get_scope()
        name = str(node.chain[0])

        if self.dialect in SQL_TARGET_DIALECTS and len(node.chain) == 1:
            keyword = name.lower()
            if keyword in POSTGRES_KEYWORD_TYPES and name not in scope.columns and name not in scope.aliases:
                keyword_type = POSTGRES_KEYWORD_TYPES[keyword]
                return ast.Keyword(
                    name=keyword,
                    type=keyword_type(nullable=False),
                    start=node.start,
                    end=node.end,
                )

        # Apply virtual property mapping before field resolution
        node = map_virtual_properties(node)

        node = super().visit_field(node)
        name = str(node.chain[0])

        # Only look for fields in the last SELECT scope, instead of all previous select queries.
        # That's because ClickHouse does not support subqueries accessing "x.event". This is forbidden:
        # - "SELECT event, (select count() from events where event = x.event) as c FROM events x where event = '$pageview'",
        # But this is supported:
        # - "SELECT t.big_count FROM (select count() + 100 as big_count from events) as t JOIN events e ON (e.event = t.event)",
        type: Optional[ast.Type] = None

        # If the field contains at least two parts, the first might be a table.
        ctes = self.ctes
        if len(node.chain) > 1 and name not in scope.tables:
            cte = self._find_scalar_alias(name)
            if cte is not None and self.ctes.get(name) is not cte:
                ctes = {**self.ctes, name: cte}
        type = lookup_table_by_name(scope, ctes, node)

        # If it's a wildcard
        if name == "*" and len(node.chain) == 1:
            table_count = len(scope.anonymous_tables) + len(scope.tables)
            if table_count == 0:
                raise QueryError("Cannot use '*' when there are no tables in the query")
            if table_count > 1:
                raise QueryError("Cannot use '*' without table name when there are multiple tables in the query")
            table_type = (
                scope.anonymous_tables[0] if len(scope.anonymous_tables) > 0 else next(iter(scope.tables.values()))
            )
            type = ast.AsteriskType(table_type=table_type)

        # Field in scope
        if (
            not type
            and len(node.chain) == 1
            and self.dialect in SQL_TARGET_DIALECTS
            and name.lower() in POSTGRES_KEYWORD_TYPES
            and name in scope.columns
        ):
            type = scope.get_child(name, self.context)

        if not type:
            type = lookup_field_by_name(scope, name, self.context)

        # If scope is a lambda, check with the parent scope
        if not type and scope.is_lambda_type and len(self.scopes) > 1:
            type = lookup_table_by_name(self.scopes[-2], self.ctes, node)

            if not type:
                type = lookup_field_by_name(self.scopes[-2], name, self.context)

        # The number of leading chain segments that name the table or field found above.
        qualifier_length = 1
        if not type:
            nested_match = lookup_table_by_nested_name(scope, node)
            if nested_match:
                type, qualifier_length = nested_match

        if isinstance(type, (ast.FieldType, ast.PropertyType)) and len(node.chain) == 1 and name in self.ctes:
            # ClickHouse prefers a WITH alias over a column with the same name. A lambda argument or a SELECT alias wins.
            self._check_scalar_alias_scope(name)

        if not type:
            cte = self._find_scalar_alias(name)
            if cte:
                if len(node.chain) > 1:
                    raise QueryError(f"Cannot access fields on CTE {name} yet")

                assert isinstance(cte.type, ast.CTETableType)

                # Check if this is a table CTE (subquery style) vs scalar CTE (column style)
                # Table CTE: WITH x AS (SELECT ...) - can only be used in FROM clauses
                # Scalar CTE: WITH expr AS x or WITH (SELECT 1) AS x - can be used as scalar values
                if cte.cte_type == "subquery":
                    # Table CTE: can only be used in FROM clauses (handled in visit_join_expr)
                    raise QueryError(f"Cannot use table CTE {cte.name} as a value. Use it in a FROM clause instead.")
                elif cte.cte_type == "column":
                    # Try to extract the actual return type from the scalar CTE's SELECT query
                    # Scalar CTEs should return a single column, so we get the type of the first selected column
                    inner_type: ast.Type = ast.StringType()
                    if isinstance(cte.type.select_query_type, ast.SelectQueryType):
                        select_query_type = cte.type.select_query_type
                        if select_query_type.columns:
                            # Get the type of the first (and should be only) column
                            first_column_type = next(iter(select_query_type.columns.values()), None)
                            if first_column_type is not None:
                                inner_type = first_column_type
                    elif cte.expr.type is not None:
                        inner_type = (
                            cte.expr.type.return_type if isinstance(cte.expr.type, ast.CallType) else cte.expr.type
                        )
                    while isinstance(inner_type, ast.FieldAliasType):
                        inner_type = inner_type.type

                    return ast.Field(chain=node.chain, type=ast.FieldAliasType(alias=name, type=inner_type))
                else:
                    raise ImpossibleASTError(f"Cannot use CTE {cte.name} as a value. Use it in a FROM clause instead.")

        if not type:
            if self.context.globals is not None and name in self.context.globals:
                parsed_chain: list[str] = []
                value: Any = self.context.globals
                for link in node.chain:
                    parsed_chain.append(str(link))
                    if isinstance(value, dict):
                        value = value.get(str(link), None)
                    elif isinstance(value, list):
                        try:
                            value = value[int(link)]
                        except (ValueError, IndexError):
                            raise QueryError(f"Cannot resolve field: {'.'.join(parsed_chain)}")
                    else:
                        raise QueryError(f"Cannot resolve field: {'.'.join(parsed_chain)}")
                global_type = resolve_constant_data_type(value)
                if global_type:
                    self.context.add_notice(
                        start=node.start,
                        end=node.end,
                        message=f"Field '{'.'.join([str(c) for c in node.chain])}' is of type '{global_type.print_type()}'",
                    )
                return ast.Constant(value=value, type=global_type)

            suggestions = suggest_field_names(scope, name, self.context)
            function_call = zero_argument_function_call(name) if len(node.chain) == 1 else None
            if function_call is not None:
                suggestions = [function_call, *suggestions]
            suggestion_suffix = (
                f". Did you mean: {', '.join(suggestions)}?"
                if suggestions
                else available_fields_suffix(scope, node, self.context)
            )
            # The message lists every close match, but a quick fix can only substitute one, so it
            # offers the best of them. `get_close_matches` returns them in descending similarity.
            if function_call is not None:
                fix = function_call if node.start is not None and node.end is not None else None
            else:
                fix = suggested_field_fix(node, suggestions[0]) if suggestions else None
            if self.dialect == "clickhouse":
                # To debug, add a breakpoint() here and print self.context.database
                #
                # from rich.pretty import pprint
                # pprint(self.context.database, max_depth=3)
                # breakpoint()
                #
                # One likely cause is that the database context isn't set up as you
                # expect it to be.
                raise QueryError(f"{UNRESOLVED_FIELD_MESSAGE}: {name}{suggestion_suffix}", node=node, fix=fix)
            else:
                type = ast.UnresolvedFieldType(name=name)
                self.context.add_error(
                    start=node.start,
                    end=node.end,
                    message=f"Unable to resolve field: {name}{suggestion_suffix}",
                    fix=fix,
                )

        # Recursively resolve the rest of the chain until we can point to the deepest node.
        field_name = str(node.chain[-1])
        loop_type = type
        chain_to_parse = node.chain[qualifier_length:]
        previous_types = []
        resolved_chain: list[str] = [str(segment) for segment in node.chain[:qualifier_length]]
        while True:
            if isinstance(loop_type, FieldTraverserType):
                chain_to_parse = loop_type.chain + chain_to_parse
                loop_type = loop_type.table_type
                continue
            previous_types.append(loop_type)
            if len(chain_to_parse) == 0:
                break
            next_chain = chain_to_parse.pop(0)
            if isinstance(loop_type, (ast.FieldType, ast.FieldAliasType)) and self.dialect in {"hogql", "clickhouse"}:
                tuple_type = loop_type.resolve_constant_type(self.context)
                if isinstance(tuple_type, ast.TupleType) and str(next_chain) in tuple_type.field_names:
                    expression: ast.Expr = ast.Field(chain=list(resolved_chain))
                    for member in [next_chain, *chain_to_parse]:
                        expression = ast.Call(name="tupleElement", args=[expression, ast.Constant(value=member)])
                    return self.visit(expression)
            if next_chain == "..":  # only support one level of ".."
                del previous_types[-2:]
                if previous_types:
                    loop_type = previous_types[-1]
                elif isinstance(loop_type, ast.VirtualTableType):
                    loop_type = loop_type.table_type
                else:
                    raise QueryError(f"Cannot use '..' after '{'.'.join(str(c) for c in resolved_chain)}'")
                if not chain_to_parse:
                    raise QueryError("Expected a field after '..'")
                next_chain = chain_to_parse.pop(0)

            try:
                loop_type = loop_type.get_child(str(next_chain), self.context)
            except NotImplementedError:
                raise QueryError(
                    f"Cannot access property '{next_chain}' on '{'.'.join(resolved_chain)}'. "
                    f"This can happen when a column alias shadows a table field. Try renaming the alias."
                )
            resolved_chain.append(str(next_chain))
            # Note: get_child currently always raises rather than returning None,
            # but this guard is kept for safety in case that contract changes.
            if loop_type is None:
                raise ResolutionError(f"Cannot resolve type {'.'.join(node.chain)}. Unable to resolve {next_chain}.")
        node.type = loop_type

        if isinstance(node.type, ast.ExpressionFieldType):
            # HogQL preserves the virtual field name for display; execution dialects must expand
            # the expression so its child fields resolve before the target printer sees them.
            if self.dialect != "hogql":
                new_expr = clone_expr(node.type.expr)
                if self.join_sources is not None:
                    self.join_sources.record_added(new_expr)
                new_node: ast.Expr = ast.Alias(alias=node.type.name, expr=new_expr, hidden=True)

                if node.type.isolate_scope:
                    table_type = node.type.table_type
                    while isinstance(table_type, ast.VirtualTableType):
                        table_type = table_type.table_type
                    self.scopes.append(ast.SelectQueryType(tables={node.type.name: table_type}))

                try:
                    new_node = self.visit(new_node)
                except RecursionError:
                    # Saved expressions are validated against a database that may not yet contain a
                    # concurrently-saved sibling, so a mutually recursive pair can reach this point.
                    # Surface it as a query error instead of a 500.
                    raise QueryError(
                        f'Expression field "{node.type.name}" is nested too deeply. '
                        f"Expression fields can't reference themselves, directly or through another expression."
                    )

                if node.type.isolate_scope:
                    self.scopes.pop()
                return new_node

        if isinstance(node.type, ast.FieldType) and node.start is not None and node.end is not None:
            self.context.add_notice(
                start=node.start,
                end=node.end,
                message=f"Field '{node.type.name}' is of type '{node.type.resolve_constant_type(self.context).print_type()}'",
            )

        if isinstance(node.type, ast.FieldType):
            return ast.Alias(
                alias=field_name or node.type.name,
                expr=node,
                hidden=True,
                type=ast.FieldAliasType(alias=node.type.name, type=node.type),
            )
        elif isinstance(node.type, ast.PropertyType):
            property_alias = "__".join(str(s) for s in node.type.chain)
            return ast.Alias(
                alias=property_alias,
                expr=node,
                hidden=True,
                type=ast.FieldAliasType(alias=property_alias, type=node.type),
            )

        return node

    def visit_property_access(self, node: ast.PropertyAccess):
        node = super().visit_property_access(node)
        node.type = ast.StringType(nullable=True)
        return node

    def visit_array_access(self, node: ast.ArrayAccess):
        node = super().visit_array_access(node)

        if self.dialect == "clickhouse" and isinstance(node.property, ast.Constant) and node.property.value == 0:
            raise QueryError("SQL indexes start from one, not from zero. E.g: array[1]")

        array = node.array
        while isinstance(array, ast.Alias):
            array = array.expr

        if (
            isinstance(array, ast.Field)
            and isinstance(node.property, ast.Constant)
            and (isinstance(node.property.value, str) or isinstance(node.property.value, int))
            and (
                (isinstance(array.type, ast.PropertyType))
                or (
                    isinstance(array.type, ast.FieldType)
                    and isinstance(
                        array.type.resolve_database_field(self.context),
                        StringJSONDatabaseField,
                    )
                )
            )
        ):
            array.chain.append(node.property.value)
            array.type = array.type.get_child(node.property.value, self.context)
            return array

        node.type = infer_array_access_constant_type(
            (node.array.type or ast.UnknownType()).resolve_constant_type(self.context)
        )
        return node

    def visit_tuple_access(self, node: ast.TupleAccess):
        node = super().visit_tuple_access(node)

        if self.dialect == "clickhouse" and node.index == 0:
            raise QueryError("SQL indexes start from one, not from zero. E.g: array.1")

        tuple = node.tuple
        while isinstance(tuple, ast.Alias):
            tuple = tuple.expr

        if isinstance(tuple, ast.Field) and (
            (isinstance(tuple.type, ast.PropertyType))
            or (
                isinstance(tuple.type, ast.FieldType)
                and isinstance(tuple.type.resolve_database_field(self.context), StringJSONDatabaseField)
            )
        ):
            tuple.chain.append(node.index)
            tuple.type = tuple.type.get_child(node.index, self.context)
            return tuple

        node.type = infer_tuple_access_constant_type(
            (node.tuple.type or ast.UnknownType()).resolve_constant_type(self.context),
            node.index,
        )
        return node

    def visit_dict(self, node: ast.Dict):
        return self.visit(convert_to_hx(node))

    def visit_between_expr(self, node: ast.BetweenExpr):
        node = super().visit_between_expr(node)
        node.type = ast.BooleanType(nullable=False)
        return node

    def visit_is_distinct_from(self, node: ast.IsDistinctFrom):
        node = super().visit_is_distinct_from(node)
        node.type = ast.BooleanType(nullable=False)
        return node

    def visit_constant(self, node: ast.Constant):
        node = super().visit_constant(node)
        node.type = resolve_constant_data_type(node.value)
        return node

    def visit_and(self, node: ast.And):
        node = super().visit_and(node)
        node.type = ast.BooleanType(
            nullable=any(
                (expr.type or ast.UnknownType()).resolve_constant_type(self.context).nullable for expr in node.exprs
            )
        )
        return node

    def visit_or(self, node: ast.Or):
        node = super().visit_or(node)
        node.type = ast.BooleanType(
            nullable=any(
                (expr.type or ast.UnknownType()).resolve_constant_type(self.context).nullable for expr in node.exprs
            )
        )
        return node

    def visit_not(self, node: ast.Not):
        node = super().visit_not(node)
        node.type = ast.BooleanType(
            nullable=(node.expr.type or ast.UnknownType()).resolve_constant_type(self.context).nullable
        )
        return node

    def _cohort_query(self, cohort: ast.Expr) -> ast.Expr:
        query = cohort_query_node(cohort, context=self.context)
        if self.join_sources is not None:
            self.join_sources.record_added(query)
        return query

    def visit_compare_operation(self, node: ast.CompareOperation):
        if self.context.modifiers.inCohortVia == "subquery":
            if node.op == ast.CompareOperationOp.InCohort:
                return self.visit(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.In,
                        left=node.left,
                        right=self._cohort_query(node.right),
                    )
                )
            elif node.op == ast.CompareOperationOp.NotInCohort:
                return self.visit(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.NotIn,
                        left=node.left,
                        right=self._cohort_query(node.right),
                    )
                )

        node = super().visit_compare_operation(node)
        node.type = ast.BooleanType(nullable=False)
        self._raise_on_invalid_uuid_literal(node)
        self._raise_on_invalid_date_literal(node)

        if (
            USE_GLOBAL_JOINS
            and (node.op == ast.CompareOperationOp.In or node.op == ast.CompareOperationOp.NotIn)
            and self._is_events_table(node.left)
            and self._is_s3_cluster(node.right)
        ):
            if node.op == ast.CompareOperationOp.In:
                node.op = ast.CompareOperationOp.GlobalIn
            else:
                node.op = ast.CompareOperationOp.GlobalNotIn

        if (
            (node.op == ast.CompareOperationOp.In or node.op == ast.CompareOperationOp.NotIn)
            and isinstance(node.right, ast.SelectQuery)
            and (self._is_sessions_table(node.left) or self._select_reads_sessions(node.right))
        ):
            if node.op == ast.CompareOperationOp.In:
                node.op = ast.CompareOperationOp.GlobalIn
            else:
                node.op = ast.CompareOperationOp.GlobalNotIn

        # An IN-subquery reading a sharded table re-executes on every shard of a distributed
        # outer scan, multiplying its cost by the shard count. GLOBAL IN builds the set once
        # on the initiator and ships it to the shards, returning the same rows.
        if (
            (node.op == ast.CompareOperationOp.In or node.op == ast.CompareOperationOp.NotIn)
            and isinstance(node.right, (ast.SelectQuery, ast.SelectSetQuery))
            and _select_reads_sharded_table(node.right)
        ):
            if node.op == ast.CompareOperationOp.In:
                node.op = ast.CompareOperationOp.GlobalIn
            else:
                node.op = ast.CompareOperationOp.GlobalNotIn

        return node

    def _raise_on_invalid_uuid_literal(self, node: ast.CompareOperation) -> None:
        """A malformed string literal compared against a UUID column (events.uuid, person ids,
        warehouse UUID columns) would fail the whole query at execution time with ClickHouse's
        CANNOT_PARSE_UUID. Rewrite the ones that are recognizably a UUID into the canonical form
        ClickHouse accepts, and reject only what can't be a UUID at all. Only ClickHouse-bound
        queries are touched: other target dialects (postgres, snowflake, ...) accept UUID text
        forms ClickHouse doesn't, so normalizing or rejecting there would be wrong."""
        if self.dialect not in ("clickhouse", "hogql"):
            return
        if node.op not in _UUID_GUARDED_COMPARE_OPS:
            return
        for uuid_side, literal_side in ((node.left, node.right), (node.right, node.left)):
            if not self._resolves_to_uuid(uuid_side):
                continue
            for constant in _string_constants(literal_side):
                canonical = _canonical_uuid(constant.value)
                if canonical is not None:
                    constant.value = canonical
                    continue
                field_name = getattr(uuid_side.type, "name", None) or getattr(uuid_side.type, "alias", None)
                subject = f"'{field_name}'" if isinstance(field_name, str) else "a UUID column"
                stripped = constant.value.strip()
                # The digit count only helps a near miss like a truncated id; on text that was never
                # a UUID attempt it reads as noise, so save it for the values it explains.
                near_miss = bool(stripped) and all(char in string.hexdigits or char == "-" for char in stripped)
                detail = (
                    f" A UUID has 32 hexadecimal digits and this one has "
                    f"{sum(1 for char in stripped if char in string.hexdigits)}."
                    if near_miss
                    else ""
                )
                raise QueryError(
                    f"{constant.value!r} can never match {subject}, which holds UUIDs.{detail} "
                    f"Enter a full UUID, like '0198a4c2-8b3d-7e50-b4a1-2f9c6d8e0a1b'."
                )

    def _raise_on_invalid_date_literal(self, node: ast.CompareOperation) -> None:
        """An empty or blank string compared against a Date or DateTime column fails the whole query
        at execution time with ClickHouse's CANNOT_PARSE_DATE or CANNOT_PARSE_DATETIME. Other text is
        left to ClickHouse, which parses DateTime best effort and accepts forms such as 'December'.

        Only the ClickHouse dialect is checked. A direct query is resolved as HogQL and then runs on
        its own database, such as Postgres.

        Only table columns are checked. A property typed as DateTime is compared as text by a later
        transform, so `properties.signed_up_at = ''` is valid and must not be rejected here."""
        if self.dialect != "clickhouse":
            return
        if node.op not in _DATE_GUARDED_COMPARE_OPS:
            return
        for date_side, literal_side in ((node.left, node.right), (node.right, node.left)):
            holds = self._date_column_values(date_side)
            if holds is None:
                continue
            for constant in _string_constants(literal_side):
                if constant.value.strip():
                    continue
                field_name = _compared_field_name(date_side)
                subject = f"'{field_name}'" if field_name else "this column"
                null_check = f"{field_name} IS NOT NULL" if field_name else "an IS NOT NULL check"
                raise QueryError(
                    f"{constant.value!r} can never match {subject}, which holds {holds}. "
                    f"Compare it to a date, like '2026-01-31'. To skip empty values, use {null_check}."
                )

    def _date_column_values(self, node: ast.Expr) -> str | None:
        field_type = node.type
        while isinstance(field_type, ast.FieldAliasType):
            field_type = field_type.type
        if not isinstance(field_type, ast.FieldType):
            return None
        try:
            database_field = field_type.resolve_database_field(self.context)
        except Exception:
            return None
        if isinstance(database_field, DateTimeDatabaseField):
            return "dates and times"
        if isinstance(database_field, DateDatabaseField):
            return "dates"
        return None

    def _resolves_to_uuid(self, node: ast.Expr) -> bool:
        if node.type is None or isinstance(node, ast.Constant):
            return False
        try:
            return isinstance(node.type.resolve_constant_type(self.context), ast.UUIDType)
        except Exception:
            return False

    def _get_scope(self):
        if len(self.scopes) > 0:
            return self.scopes[-1]
        elif len(self.ctes) > 0:
            # Use an empty scope to allow lookups on any present CTEs
            return EMPTY_SCOPE
        else:
            raise QueryError("No scope or CTE available")

    # Used to find events table in current scope for action functions
    def _get_events_table_current_scope(self) -> tuple[Optional[str], Optional[EventsTable]]:
        scope = self._get_scope()
        for alias, table_type in scope.tables.items():
            if isinstance(table_type, ast.TableType) and isinstance(table_type.table, EventsTable):
                return alias, table_type.table

            if isinstance(table_type, (ast.TableAliasType, ast.ColumnAliasedTableType)):
                if isinstance(table_type.table_type, ast.TableType) and isinstance(
                    table_type.table_type.table, EventsTable
                ):
                    return alias, table_type.table_type.table

        return None, None

    def _is_events_table(self, node: ast.Expr) -> bool:
        while isinstance(node, ast.Alias):
            node = node.expr
        if isinstance(node, ast.Field) and isinstance(node.type, ast.FieldType):
            if isinstance(node.type.table_type, (ast.TableAliasType, ast.ColumnAliasedTableType)):
                return isinstance(node.type.table_type.table_type.table, EventsTable)
            if isinstance(node.type.table_type, ast.TableType):
                return isinstance(node.type.table_type.table, EventsTable)
        elif isinstance(node, ast.Field) and isinstance(node.type, ast.PropertyType):
            if isinstance(node.type.field_type.table_type, (ast.TableAliasType, ast.ColumnAliasedTableType)):
                return isinstance(node.type.field_type.table_type.table_type.table, EventsTable)
            if isinstance(node.type.field_type.table_type, ast.TableType):
                return isinstance(node.type.field_type.table_type.table, EventsTable)
        return False

    # The set of "sessions-cluster" tables is whatever the current database resolves
    # for these names — adding a new sessions version means wiring it up in
    # database.py, and this helper picks it up automatically.
    _SESSIONS_TABLE_NAMES = ("sessions", "raw_sessions", "raw_sessions_v3")

    def _sessions_table_classes(self) -> tuple[type, ...]:
        database = self.context.database
        if database is None:
            return ()
        return tuple(
            {type(database.get_table(name)) for name in self._SESSIONS_TABLE_NAMES if database.has_table(name)}
        )

    def _is_sessions_table(self, node: ast.Expr) -> bool:
        classes = self._sessions_table_classes()
        if not classes:
            return False
        while isinstance(node, ast.Alias):
            node = node.expr
        if not isinstance(node, ast.Field):
            return False
        field_type = node.type
        if isinstance(field_type, ast.PropertyType):
            field_type = field_type.field_type
        if not isinstance(field_type, ast.FieldType):
            return False
        table_type = field_type.table_type
        while isinstance(table_type, (ast.TableAliasType, ast.ColumnAliasedTableType)):
            table_type = table_type.table_type
        if isinstance(table_type, (ast.LazyTableType, ast.TableType)):
            return isinstance(table_type.table, classes)
        if isinstance(table_type, ast.LazyJoinType):
            return isinstance(table_type.lazy_join.join_table, classes)
        return False

    def _select_reads_sessions(self, node: ast.SelectQuery) -> bool:
        classes = self._sessions_table_classes()
        if not classes:
            return False
        join = node.select_from
        while join is not None:
            if isinstance(join.table, ast.Field) and isinstance(join.table.type, ast.BaseTableType):
                table_type: ast.Type = join.table.type
                while isinstance(table_type, (ast.TableAliasType, ast.ColumnAliasedTableType)):
                    table_type = table_type.table_type
                if isinstance(table_type, (ast.LazyTableType, ast.TableType)) and isinstance(table_type.table, classes):
                    return True
            join = join.next_join
        return False

    def _is_s3_cluster(self, node: ast.Expr) -> bool:
        while isinstance(node, ast.Alias):
            node = node.expr
        if (
            isinstance(node, ast.SelectQuery)
            and node.select_from
            and isinstance(node.select_from.type, ast.BaseTableType)
        ):
            if isinstance(node.select_from.type, (ast.TableAliasType, ast.ColumnAliasedTableType)):
                return isinstance(node.select_from.type.table_type.table, S3Table)
            elif isinstance(node.select_from.type, ast.TableType):
                return isinstance(node.select_from.type.table, S3Table)
        return False

    def _is_s3_table(self, table: ast.TableOrSelectType) -> bool:
        if isinstance(table, (ast.TableAliasType, ast.ColumnAliasedTableType)):
            return self._is_s3_table(table.table_type)

        if isinstance(table, ast.CTETableAliasType):
            return self._is_s3_table(table.cte_table_type)

        if isinstance(table, ast.CTETableType):
            tables = self._extract_tables_from_query_type(table.select_query_type)
            return any(self._is_s3_table(inner_table) for inner_table in tables)

        if isinstance(table, ast.TableType):
            return isinstance(table.table, S3Table)

        return False

    def _record_read(self, database_table: Table, table_name: str) -> None:
        if isinstance(database_table, SavedQuery):
            if type(database_table) is SavedQuery:
                self._record_saved_query_read(database_table.id)
            else:
                self.context.referenced_managed_view_ids.add(database_table.id)
        elif isinstance(database_table, S3Table) and database_table.saved_query_id is not None:
            self._record_saved_query_read(database_table.saved_query_id)
            self.context.materialized_saved_query_ids.add(database_table.saved_query_id)
        elif isinstance(database_table, S3Table) and database_table.table_id is not None:
            self.context.referenced_warehouse_table_ids.add(database_table.table_id)
            self._record_direct_read(database_table.table_id)
        else:
            self._record_direct_read(table_name)

    def _record_saved_query_read(self, saved_query_id: str) -> None:
        self.context.referenced_saved_query_ids.add(saved_query_id)
        self._record_direct_read(saved_query_id)

    def _record_direct_read(self, read_id: str) -> None:
        if self.context.view_body_depth == 0:
            self.context.directly_read_ids.add(read_id)

    def _record_warehouse_sync_warnings(self, table_id: str) -> None:
        if self.database is None:
            return
        warnings = getattr(self.database, "_data_warehouse_sync_warnings", {}).get(table_id)
        if not warnings:
            return
        for warning in warnings:
            self.context.add_data_warehouse_sync_warning(table_id, warning)

    def _build_opaque_table_function(
        self, table_name_chain: list[str], node: ast.JoinExpr
    ) -> Optional[FunctionCallTable]:
        # Only meaningful when the FROM looks like a function call (`FROM foo(args)`),
        # not a plain table reference. `table_args` is always set on a function call,
        # even if empty.
        if node.table_args is None:
            return None

        # Multi-segment names (`schema.func`) aren't supported by the opaque path.
        if len(table_name_chain) != 1:
            return None

        metadata = self.context.direct_postgres_connection_metadata
        if not isinstance(metadata, dict):
            return None

        available_table_functions = metadata.get("available_table_functions")
        if not isinstance(available_table_functions, list):
            return None

        function_name = table_name_chain[0].lower()
        if function_name not in {entry.lower() for entry in available_table_functions if isinstance(entry, str)}:
            return None

        if not _SAFE_TABLE_FUNCTION_NAME_RE.match(function_name):
            return None

        if is_dangerous_table_function(function_name):
            return None

        return build_opaque_function_call_table(function_name)

    def _is_next_s3(self, node: Optional[ast.JoinExpr]):
        if node is None:
            return False
        if isinstance(
            node.type,
            (ast.TableAliasType, ast.ColumnAliasedTableType, ast.CTETableAliasType, ast.CTETableType, ast.TableType),
        ):
            return self._is_s3_table(node.type)
        return False

    def _extract_tables_from_query_type(
        self, select_query_type: ast.SelectQueryType | ast.SelectSetQueryType
    ) -> list[ast.TableOrSelectType]:
        tables: list[ast.TableOrSelectType] = []
        if isinstance(select_query_type, ast.SelectQueryType):
            for t in select_query_type.tables.values():
                if isinstance(t, ast.SelectQueryAliasType):
                    tables.extend(self._extract_tables_from_query_type(t.select_query_type))
                else:
                    tables.append(t)

            for at in select_query_type.anonymous_tables:
                tables.extend(self._extract_tables_from_query_type(at))
        else:
            for sqt in select_query_type.types:
                tables.extend(self._extract_tables_from_query_type(sqt))

        return tables
