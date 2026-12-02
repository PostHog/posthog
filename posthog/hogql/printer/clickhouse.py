import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Optional, cast
from uuid import UUID

from django.conf import settings as django_settings

from posthog.hogql import ast
from posthog.hogql.ast import AST, Constant, StringType
from posthog.hogql.compilation import compilation_budget
from posthog.hogql.constants import HogQLDialect, HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.direct_sql_table import DirectSQLTable
from posthog.hogql.database.models import (
    DANGEROUS_NoTeamIdCheckTable,
    DatabaseField,
    EnumArrayDatabaseField,
    EventsRetentionTable,
    SavedQuery,
    StringJSONDatabaseField,
    StructDatabaseField,
    Table,
)
from posthog.hogql.database.s3_table import DataWarehouseTable, S3Table
from posthog.hogql.database.schema.events import EVENTS_TABLE_TYPES, EventsTable
from posthog.hogql.database.schema.util.where_clause_extractor import (
    extract_uuid_constants,
    get_events_session_id_table_type,
)
from posthog.hogql.errors import ImpossibleASTError, InternalHogQLError, QueryError
from posthog.hogql.escape_sql import (
    escape_clickhouse_identifier,
    escape_clickhouse_json_path,
    escape_clickhouse_string,
    safe_identifier,
)
from posthog.hogql.functions import ADD_OR_NULL_DATETIME_FUNCTIONS, FIRST_ARG_DATETIME_FUNCTIONS
from posthog.hogql.functions.clickhouse.json import JSON_FUNCTIONS
from posthog.hogql.functions.embed_text import resolve_embed_text
from posthog.hogql.functions.prompt_jev import is_decision_call
from posthog.hogql.functions.udfs import JSON_DROP_KEYS_CLICKHOUSE_NAME
from posthog.hogql.helpers.timestamp_visitor import parse_zoned_datetime_string
from posthog.hogql.printer.base import BasePrinter, get_channel_definition_dict, resolve_field_type
from posthog.hogql.printer.events_json_document import event_document_sql, json_document_sql, person_document_sql
from posthog.hogql.printer.hogql import HogQLPrinter
from posthog.hogql.resolver_utils import extract_select_queries
from posthog.hogql.restricted_properties import (
    RESTRICTABLE_JSON_BLOB_COLUMNS,
    key_read_overlaps_restriction,
    restricted_feature_flag_names,
    restricted_property_keys_for_table_type,
)
from posthog.hogql.type_system import infer_tuple_access_constant_type, parse_sql_runtime_type
from posthog.hogql.visitor import GetFieldsTraverser, clone_expr

from posthog.clickhouse.client.escape import substitute_params
from posthog.clickhouse.events_json import TEMPORARY_PROPERTIES_COLUMN
from posthog.exchange_rate_constants import EXCHANGE_RATE_DECIMAL_PRECISION, EXCHANGE_RATE_DICTIONARY_NAME
from posthog.uuidt import UUIDT
from posthog.week_start_day import WeekStartDay

if TYPE_CHECKING:
    from posthog.hogql.database.postgres_table import PostgresTable


def _table_filter_type(table_type: ast.TableOrSelectType) -> ast.TableOrSelectType:
    if isinstance(table_type, ast.ColumnAliasedTableType):
        return ast.TableAliasType(alias=table_type.alias, table_type=table_type.table_type)
    return table_type


def team_id_guard_for_table(table_type: ast.TableOrSelectType, context: HogQLContext) -> ast.Expr:
    """Add a mandatory "and(team_id, ...)" filter around the expression."""
    if not context.team_id:
        raise InternalHogQLError("context.team_id not found")

    field_table_type = _table_filter_type(table_type)
    return ast.CompareOperation(
        op=ast.CompareOperationOp.Eq,
        left=ast.Field(chain=["team_id"], type=ast.FieldType(name="team_id", table_type=field_table_type)),
        right=ast.Constant(value=context.team_id),
        type=ast.BooleanType(),
    )


def retention_floor_for_table(
    table_type: ast.TableOrSelectType, retention_months: int, field_name: str = "timestamp"
) -> ast.Expr:
    """Floor an events-derived scan to ``<field_name> > now() - toIntervalMonth(retention_months)``.

    Sibling to ``team_id_guard_for_table``: a mandatory, context-derived guard added at the lowest level on the
    events table, so the events-data-retention cap can't be bypassed by query-supplied date filters or modifiers.
    Uses a calendar-month interval so the boundary lands on the exact date (no leap-year / 365-day drift).
    """
    field_table_type = _table_filter_type(table_type)
    return ast.CompareOperation(
        op=ast.CompareOperationOp.Gt,
        left=ast.Field(chain=[field_name], type=ast.FieldType(name=field_name, table_type=field_table_type)),
        right=ast.ArithmeticOperation(
            op=ast.ArithmeticOperationOp.Sub,
            left=ast.Call(name="now", args=[]),
            right=ast.Call(name="toIntervalMonth", args=[ast.Constant(value=retention_months)]),
        ),
        type=ast.BooleanType(),
    )


# The $ai_* properties whose materialized columns carry bloom-filter skip indexes. We read them bare — no nullIf/ifNull
# wrapping — so the index stays usable. Canonical set; ClickHouse property resolution imports it to make the same call.
AI_BLOOM_FILTER_PROPERTIES = {"$ai_trace_id", "$ai_session_id", "$ai_is_error"}

AI_BLOOM_FILTER_COLUMNS = {f"mat_{prop}" for prop in AI_BLOOM_FILTER_PROPERTIES}


class _ComparisonFields(GetFieldsTraverser):
    def __init__(self, expr: ast.Expr):
        self.ai_property_documents: list[ast.Field] = []
        super().__init__(expr)

    def visit_json_subcolumn_access(self, node: ast.JsonSubcolumnAccess):
        if (
            node.map_subcolumn is None
            and len(node.keys) == 1
            and node.keys[0] in AI_BLOOM_FILTER_PROPERTIES
            and isinstance(node.expr, ast.Field)
        ):
            self.ai_property_documents.append(node.expr)
        super().visit_json_subcolumn_access(node)


# The only string literals a `Constant(inline_sentinel=True)` is allowed to render inline (escaped, unparameterized): the
# fixed scrubbing markers property resolution emits — the nullIf ''/'null' sentinels, the quote-trim regex, and the
# 'true'/'false' the property-group map stores booleans as. The printer refuses to inline anything else, so the flag can
# never be turned into an unparameterized read of arbitrary (e.g. user-supplied) text.
# The remaining values are structural literals of the dynamic-JSON property read, inlined to keep the printed
# expression stable instead of burning parameters per property read.
INLINE_SENTINEL_LITERALS = frozenset(
    {
        "",
        "null",
        "true",
        "false",
        '^"|"$',
        "{}",
        "Float64",
        "Int64",
        "String",
        "Array(String)",
        "[]",
    }
)

# Comparison ops where a datetime string with a timezone may be replaced by a datetime literal.
ZONED_DATETIME_COERCIBLE_COMPARE_OPS = frozenset(
    {
        ast.CompareOperationOp.Eq,
        ast.CompareOperationOp.NotEq,
        ast.CompareOperationOp.Gt,
        ast.CompareOperationOp.GtEq,
        ast.CompareOperationOp.Lt,
        ast.CompareOperationOp.LtEq,
    }
)


# ClickHouse JSON functions whose arguments after the document are all keys into it.
_JSON_KEY_PATH_FUNCTIONS = frozenset(
    {
        "JSONHas",
        "JSONLength",
        "JSONArrayLength",
        "JSONType",
        "JSONExtractUInt",
        "JSONExtractInt",
        "JSONExtractFloat",
        "JSONExtractBool",
        "JSONExtractString",
        "JSONExtractKeys",
        "JSONExtractRaw",
        "JSONExtractArrayRaw",
        "JSONExtractKeysAndValuesRaw",
    }
)
# JSON functions that take keys after the document and then a return type as the last argument.
_JSON_FUNCTIONS_WITH_TRAILING_TYPE = frozenset({"JSONExtract", "JSONExtractKeysAndValues"})


def _group_type_index_of_blob(column_name: str) -> int | None:
    group_column_match = re.fullmatch(r"group(\d+)_properties", column_name)
    return int(group_column_match.group(1)) if group_column_match else None


# Functions that return the default array item when they find none, and the position of the array they return it from.
_DEFAULT_ITEM_ARRAY_POSITION: dict[str, int] = {"arrayElement": 0, "arrayFirst": 1, "arrayLast": 1}
_ENUM_ARRAY_PRESERVING_FIRST_ARG = frozenset(
    {
        "arrayslice",
        "arrayreverse",
        "reverse",
        "arraydistinct",
        "arraypopback",
        "arraypopfront",
        "arraycompact",
        "arrayresize",
        "arrayrotateleft",
        "arrayrotateright",
        "any",
        "anylast",
        "argmin",
        "argmax",
    }
)
_ENUM_ARRAY_PRESERVING_HIGHER_ORDER = frozenset(
    {"arraysort", "arrayreversesort", "arrayfilter", "arrayfill", "arrayreversefill"}
)
_ENUM_ARRAY_PRESERVING_ALL_ARGS = frozenset(
    {"arrayconcat", "arrayintersect", "coalesce", "ifnull", "nullif", "assumenotnull"}
)


class ClickHousePrinter(BasePrinter):
    DIALECT_NAME: ClassVar[HogQLDialect] = "clickhouse"
    _reads_native_events_table: bool = False
    _unmasked_blob_type: ast.FieldType | None = None

    def __init__(
        self,
        context: HogQLContext,
        stack: list[AST] | None = None,
        settings: HogQLGlobalSettings | None = None,
        pretty: bool = False,
    ):
        super().__init__(context=context, stack=stack, settings=settings, pretty=pretty)
        self._query_nodes_by_type: dict[int, ast.SelectQuery | ast.SelectSetQuery] = {}
        self._alias_exprs_by_type: dict[int, tuple[ast.Expr, ast.SelectQuery]] = {}
        self._enum_array_cache: dict[Any, tuple[Any, bool]] = {}
        self._registered_query_nodes: set[int] = set()
        for stack_node in self.stack:
            if isinstance(stack_node, ast.SelectQuery | ast.SelectSetQuery):
                self._register_query_node(stack_node)

    def visit_cte(self, node: ast.CTE):
        if node.materialized is False:
            raise ImpossibleASTError("ClickHouse does not support NOT MATERIALIZED CTEs")
        if node.using_key is not None:
            raise ImpossibleASTError(f"CTE USING KEY is not supported in the '{self.DIALECT_NAME}' dialect")

        if node.cte_type == "subquery":
            if node.columns is not None:
                raise NotImplementedError("CTE column name lists are not supported in this dialect")
            materialized = " MATERIALIZED" if node.materialized else ""
            return f"{self._print_identifier(node.name)} AS{materialized} {self.visit(node.expr)}"
        return f"{self.visit(node.expr)} AS {self._print_identifier(node.name)}"

    def _render_set_query_limit_percent(self, limit: ast.Expr, limit_str: str) -> str:
        return str(self._limit_percent_constant_value(limit))

    def _render_select_query_limit_clause(self, limit: ast.Expr, is_percent: bool) -> str:
        if not is_percent:
            return f"LIMIT {self.visit(limit)}"
        return f"LIMIT {self._limit_percent_constant_value(limit)}"

    def _limit_percent_constant_value(self, limit: ast.Expr) -> float:
        if not isinstance(limit, ast.Constant) or not isinstance(limit.value, (int, float)):
            raise QueryError("LIMIT percent with expressions is not supported in clickhouse dialect")
        return limit.value / 100

    def _validate_within_group_for_aggregation(self, node: ast.Call, func_meta) -> None:
        if node.within_group is not None:
            raise QueryError(f"Aggregation '{node.name}' with WITHIN GROUP is not supported in ClickHouse dialect")

    def _render_function_call(self, node: ast.Call, func_meta) -> str:
        with self._without_json_drop_keys(self._unmasked_json_function_document(node, func_meta)):
            return self._render_clickhouse_function_call(node, func_meta)

    def _unmasked_json_function_document(self, node: ast.Call, func_meta) -> ast.FieldType | None:
        """The blob a constant-key JSON function call may read without JSONDropKeysPool, or None."""
        key_count = len(node.args) - 1
        if func_meta.clickhouse_name in _JSON_FUNCTIONS_WITH_TRAILING_TYPE:
            key_count -= 1
        elif func_meta.clickhouse_name not in _JSON_KEY_PATH_FUNCTIONS:
            return None
        if key_count < 1 or not all(isinstance(arg, ast.Constant) for arg in node.args[1:]):
            return None
        first_key = cast(ast.Constant, node.args[1]).value
        return self._unmasked_key_read_type(node.args[0], first_key)

    def _render_clickhouse_function_call(self, node: ast.Call, func_meta) -> str:
        args_count = len(node.args) - func_meta.passthrough_suffix_args_count
        node_args, passthrough_suffix_args = node.args[:args_count], node.args[args_count:]

        if node.name in FIRST_ARG_DATETIME_FUNCTIONS:
            args: list[str] = []
            for idx, arg in enumerate(node_args):
                if idx == 0:
                    if isinstance(arg, ast.Call) and arg.name in ADD_OR_NULL_DATETIME_FUNCTIONS:
                        args.append(f"assumeNotNull(toDateTime({self.visit(arg)}))")
                    else:
                        args.append(f"toDateTime({self.visit(arg)}, 'UTC')")
                else:
                    args.append(self.visit(arg))
        elif node.name == "concat":
            args = []
            for arg in node_args:
                if isinstance(arg, ast.Constant):
                    if arg.value is None:
                        args.append("''")
                    elif isinstance(arg.value, str):
                        args.append(self.visit(arg))
                    else:
                        args.append(f"toString({self.visit(arg)})")
                elif isinstance(arg, ast.Call) and arg.name == "toString":
                    if len(arg.args) == 1 and isinstance(arg.args[0], ast.Constant):
                        if arg.args[0].value is None:
                            args.append("''")
                        else:
                            args.append(self.visit(arg))
                    else:
                        args.append(f"ifNull({self.visit(arg)}, '')")
                else:
                    args.append(f"ifNull(toString({self.visit(arg)}), '')")
        # ClickHouse has no Nullable(Array) or Nullable(Map), so a nullable JSON input must become '' first.
        elif self._returns_json_container(node) and self._json_input_needs_null_guard(node_args[0]):
            args = [f"ifNull({self.visit(node_args[0])}, '')", *(self.visit(arg) for arg in node_args[1:])]
        else:
            args = [self.visit(arg) for arg in node_args]

        # Some of these `isinstance` checks are here just to make our type system happy
        # We have some guarantees in place to ensure that the arguments are string/constants anyway
        # Here's to hoping Python's type system gets as smart as TS's one day
        if func_meta.suffix_args:
            for suffix_arg in func_meta.suffix_args:
                if len(passthrough_suffix_args) > 0:
                    if not all(isinstance(arg, ast.Constant) for arg in passthrough_suffix_args):
                        raise QueryError(
                            f"Suffix argument '{suffix_arg.value}' expects ast.Constant arguments, but got {', '.join([type(arg).__name__ for arg in passthrough_suffix_args])}"
                        )

                    suffix_arg_args_values = [
                        arg.value for arg in passthrough_suffix_args if isinstance(arg, ast.Constant)
                    ]

                    if isinstance(suffix_arg.value, str):
                        # Every query in the process shares suffix_arg through the function table.
                        # Formatting it in place would print this call's arguments in every later call.
                        suffix_arg = ast.Constant(value=suffix_arg.value.format(*suffix_arg_args_values))
                    else:
                        raise QueryError(
                            f"Suffix argument '{suffix_arg.value}' expects a string, but got {type(suffix_arg.value).__name__}"
                        )
                args.append(self.visit(suffix_arg))

        relevant_clickhouse_name = func_meta.clickhouse_name
        if func_meta.overloads:
            # Prefer concrete fields/calls: transforms can leave a call's
            # recorded arg_types stale after fields are rewritten.
            first_arg = node.args[0] if len(node.args) > 0 else None
            first_arg_was_alias = False
            while isinstance(first_arg, ast.Alias):
                first_arg_was_alias = True
                first_arg = first_arg.expr
            first_arg_constant_type = None
            if (
                first_arg is not None
                and first_arg.type is not None
                and (
                    first_arg_was_alias
                    or isinstance(first_arg, ast.Call)
                    or isinstance(first_arg.type, (ast.FieldType, ast.FieldAliasType))
                )
            ):
                first_arg_constant_type = first_arg.type.resolve_constant_type(self.context)
            elif (
                isinstance(first_arg, ast.TupleAccess)
                and isinstance(first_arg.tuple, ast.Field)
                and isinstance(first_arg.tuple.type, ast.FieldAliasType)
            ):
                first_arg_constant_type = infer_tuple_access_constant_type(
                    first_arg.tuple.type.resolve_constant_type(self.context), first_arg.index
                )
            elif isinstance(node.type, ast.CallType) and len(node.type.arg_types) > 0:
                first_arg_constant_type = node.type.arg_types[0]

            if first_arg_constant_type is not None:
                for (
                    overload_types,
                    overload_clickhouse_name,
                ) in func_meta.overloads:
                    if isinstance(first_arg_constant_type, overload_types):
                        relevant_clickhouse_name = overload_clickhouse_name
                        break  # Found an overload matching the first function org

                # A Float duration is Decimal(18, 6) at runtime once the timestamps are DateTime64, and
                # both constructors reject a Decimal with code 44. toFloat64 is a no-op for a real float.
                if (
                    args
                    and relevant_clickhouse_name in ("toDate", "toDateTime")
                    and isinstance(first_arg_constant_type, ast.FloatType)
                ):
                    args[0] = f"toFloat64({args[0]})"

        if func_meta.tz_aware:
            has_tz_override = len(node.args) == func_meta.max_args

            if not has_tz_override:
                args.append(self.visit(ast.Constant(value=self._get_timezone())))

            # If the datetime is in correct format, use optimal toDateTime, it's stricter but faster
            # and it allows CH to use index efficiently.
            if (
                relevant_clickhouse_name == "parseDateTime64BestEffortOrNull"
                and len(node.args) == 1
                and isinstance(node.args[0], Constant)
                and isinstance(node.args[0].type, StringType)
            ):
                relevant_clickhouse_name = "parseDateTime64BestEffort"
                pattern_with_microseconds_str = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{1,6}$"
                pattern_mysql_str = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"
                if re.match(pattern_with_microseconds_str, node.args[0].value):
                    relevant_clickhouse_name = "toDateTime64"
                elif re.match(pattern_mysql_str, node.args[0].value) or re.match(
                    r"^\d{4}-\d{2}-\d{2}$", node.args[0].value
                ):
                    relevant_clickhouse_name = "toDateTime"
            if (
                relevant_clickhouse_name == "now64"
                and (len(node.args) == 0 or (has_tz_override and len(node.args) == 1))
            ) or (
                relevant_clickhouse_name
                in (
                    "parseDateTime64BestEffortOrNull",
                    "parseDateTime64BestEffortUSOrNull",
                    "parseDateTime64BestEffort",
                    "toDateTime64",
                )
                and (len(node.args) == 1 or (has_tz_override and len(node.args) == 2))
            ):
                # These two CH functions require a precision argument before timezone
                args = [*args[:-1], "6", *args[-1:]]

        if node.name == "toStartOfWeek" and len(node.args) == 1:
            # If week mode hasn't been specified, use the project's default.
            # For Monday-based weeks mode 3 is used (which is ISO 8601), for Sunday-based mode 0 (CH default)
            args.insert(1, WeekStartDay(self._get_week_start_day()).clickhouse_mode)

        if node.name == "trimLeft" and len(args) == 2:
            return f"trim(LEADING {args[1]} FROM {args[0]})"
        elif node.name == "trimRight" and len(args) == 2:
            return f"trim(TRAILING {args[1]} FROM {args[0]})"
        elif node.name == "trim" and len(args) == 2:
            return f"trim(BOTH {args[1]} FROM {args[0]})"

        params = [self.visit(param) for param in node.params] if node.params is not None else None
        params_part = f"({', '.join(params)})" if params is not None else ""
        order_by_part = f" ORDER BY {', '.join(self.visit(o) for o in node.order_by)}" if node.order_by else ""
        args_part = f"({', '.join(args)}{order_by_part})"
        filter_part = f" FILTER (WHERE {self.visit(node.filter_expr)})" if node.filter_expr else ""
        return f"{relevant_clickhouse_name}{params_part}{args_part}{filter_part}"

    @staticmethod
    def _returns_json_container(node: ast.Call) -> bool:
        return (
            node.name in JSON_FUNCTIONS
            and bool(node.args)
            and isinstance(node.type, ast.CallType)
            and isinstance(node.type.return_type, (ast.ArrayType, ast.MapType))
        )

    def _json_input_needs_null_guard(self, node: ast.Expr) -> bool:
        if self._reads_nullable_cte_column(node):
            return True
        input_type = node.type.resolve_constant_type(self.context) if node.type is not None else None
        # A vacuous unknown is a plain NULL, which ClickHouse accepts as Nullable(Nothing) and returns as NULL.
        if isinstance(input_type, ast.UnknownType) and not input_type.unanalyzable:
            return False
        return self._is_nullable(node)

    def _reads_nullable_cte_column(self, node: ast.Expr) -> bool:
        # A CTE column's own type keeps its nullability; the table rebuilt from the CTE drops it.
        if isinstance(node, ast.Call):
            return any(self._reads_nullable_cte_column(arg) for arg in node.args)
        if isinstance(node, ast.Alias):
            return self._reads_nullable_cte_column(node.expr)
        field_type = resolve_field_type(node)
        if not isinstance(field_type, ast.FieldType):
            return False
        table_type = field_type.table_type
        if isinstance(table_type, ast.CTETableAliasType):
            table_type = table_type.cte_table_type
        if not isinstance(table_type, ast.CTETableType):
            return False
        try:
            column_type = table_type.select_query_type.resolve_column_constant_type(field_type.name, self.context)
        except Exception:
            return True
        is_null_literal = isinstance(column_type, ast.UnknownType) and not column_type.unanalyzable
        return column_type.nullable and not is_null_literal

    def _render_posthog_function_call(self, node: ast.Call, func_meta) -> str:
        args = [self.visit(arg) for arg in node.args]

        if node.name == "embedText":
            return self.visit_constant(resolve_embed_text(self.context.team, node))
        elif node.name == "lookupDomainType":
            channel_dict = get_channel_definition_dict()
            return f"coalesce(dictGetOrNull('{channel_dict}', 'domain_type', (coalesce({args[0]}, ''), 'source')), dictGetOrNull('{channel_dict}', 'domain_type', (cutToFirstSignificantSubdomain(coalesce({args[0]}, '')), 'source')))"
        elif node.name == "lookupPaidSourceType":
            channel_dict = get_channel_definition_dict()
            return f"coalesce(dictGetOrNull('{channel_dict}', 'type_if_paid', (coalesce({args[0]}, ''), 'source')) , dictGetOrNull('{channel_dict}', 'type_if_paid', (cutToFirstSignificantSubdomain(coalesce({args[0]}, '')), 'source')))"
        elif node.name == "lookupPaidMediumType":
            channel_dict = get_channel_definition_dict()
            return f"dictGetOrNull('{channel_dict}', 'type_if_paid', (coalesce({args[0]}, ''), 'medium'))"
        elif node.name == "lookupOrganicSourceType":
            channel_dict = get_channel_definition_dict()
            return f"coalesce(dictGetOrNull('{channel_dict}', 'type_if_organic', (coalesce({args[0]}, ''), 'source')), dictGetOrNull('{channel_dict}', 'type_if_organic', (cutToFirstSignificantSubdomain(coalesce({args[0]}, '')), 'source')))"
        elif node.name == "lookupOrganicMediumType":
            channel_dict = get_channel_definition_dict()
            return f"dictGetOrNull('{channel_dict}', 'type_if_organic', (coalesce({args[0]}, ''), 'medium'))"
        elif node.name == "convertCurrency":
            # convertCurrency(from_currency, to_currency, amount, timestamp?)
            from_currency, to_currency, amount, *_rest = args
            date = args[3] if len(args) > 3 and args[3] else "today()"
            db = django_settings.CLICKHOUSE_DATABASE
            scale = EXCHANGE_RATE_DECIMAL_PRECISION
            # Build rate lookup expressions
            # A NULL currency makes the lookup return NULL, not the default. NULL = 0 is not true, so the guard
            # below would keep a NULL divisor, and divideDecimal fails on the zero under a NULL row.
            from_rate = f"ifNull(dictGetOrDefault(`{db}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', {from_currency}, {date}, toDecimal64(0, {scale})), toDecimal64(0, {scale}))"
            to_rate = f"dictGetOrDefault(`{db}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', {to_currency}, {date}, toDecimal64(0, {scale}))"
            # Use if() around divisor to avoid division by zero — with enable_analyzer=0, the old analyzer evaluates all branches regardless of condition.
            safe_from_rate = f"if({from_rate} = 0, toDecimal128(1, {scale}), {from_rate})"
            return f"if(equals({from_currency}, {to_currency}), toDecimal128({amount}, {scale}), if({from_rate} = 0, toDecimal128(0, {scale}), multiplyDecimal(divideDecimal(toDecimal128({amount}, {scale}), {safe_from_rate}), {to_rate})))"

        relevant_clickhouse_name = func_meta.clickhouse_name
        if "{}" in relevant_clickhouse_name:
            if len(args) != 1:
                raise QueryError(f"Function '{node.name}' requires exactly one argument")
            return relevant_clickhouse_name.format(args[0])

        params = [self.visit(param) for param in node.params] if node.params is not None else None
        params_part = f"({', '.join(params)})" if params is not None else ""
        args_part = f"({', '.join(args)})"
        return f"{relevant_clickhouse_name}{params_part}{args_part}"

    def visit(self, node: AST | None):
        if node is None:
            return ""
        if isinstance(node, ast.SelectQuery | ast.SelectSetQuery):
            self._register_query_node(node)
        response = super().visit(node)

        if len(self.stack) == 0 and self.settings:
            if not isinstance(node, ast.SelectQuery) and not isinstance(node, ast.SelectSetQuery):
                raise QueryError("Settings can only be applied to SELECT queries")
            merged = self._merge_table_top_level_settings(self.settings)
            # ClickHouse turns the `%2E` in a stored dotted key back into `.` only when the reading query sets this
            # too, so a query that formats the native JSON columns as text without it prints `a%2Eb`. It rides with
            # the global settings, not the table's required settings, so a query printed without settings keeps its
            # shape, and it is scoped to reads of the native table because an older ClickHouse rejects the name.
            if self._reads_native_events_table and merged.get("json_type_escape_dots_in_keys") is None:
                # Re-inserted so it prints after the global settings rather than at the field's declared position.
                merged.pop("json_type_escape_dots_in_keys", None)
                merged["json_type_escape_dots_in_keys"] = True
            if self._reads_native_events_table:
                # Property sub-objects and arrays must retain the slashes returned by legacy reads.
                merged["output_format_json_escape_forward_slashes"] = False
            if self.context.emit_top_level_settings:
                printed = self._print_settings(merged)
                if printed is not None:
                    response += " " + printed
            else:
                self.context.top_level_settings = {
                    key: value for key, value in self._normalize_settings(merged).items() if key != "readonly"
                }

        return response

    def visit_select_query(self, node: ast.SelectQuery):
        if not self.context.enable_select_queries:
            raise InternalHogQLError("Full SELECT queries are disabled if context.enable_select_queries is False")
        if not self.context.team_id:
            raise InternalHogQLError("Full SELECT queries are disabled if context.team_id is not set")

        return super().visit_select_query(node)

    def _collect_table_top_level_settings(self, table: Table) -> None:
        super()._collect_table_top_level_settings(table)
        if isinstance(table, EVENTS_TABLE_TYPES) and self.context.uses_new_events_schema():
            self._reads_native_events_table = True

    def visit_join_expr(self, node: ast.JoinExpr):
        if node.type is None:
            raise InternalHogQLError("Printing queries with a FROM clause is not permitted before type resolution")

        return super().visit_join_expr(node)

    def visit_values_query(self, node: ast.ValuesQuery):
        raise QueryError("VALUES clause is not supported in ClickHouse dialect")

    def visit_and(self, node: ast.And):
        """
        optimizations:
        1. and(expr0, 1, expr2, ...) <=> and(expr0, expr2, ...)
        2. and(expr0, 0, expr2, ...) <=> 0
        """
        if len(node.exprs) == 1:
            return self.visit(node.exprs[0])

        exprs: list[str] = []
        for expr in node.exprs:
            printed = self.visit(expr)
            if printed == "0":  # optimization 2
                return "0"
            if printed != "1":  # optimization 1
                exprs.append(printed)
        if len(exprs) == 0:
            return "1"
        elif len(exprs) == 1:
            return exprs[0]
        return f"and({', '.join(exprs)})"

    def visit_or(self, node: ast.Or):
        """
        optimizations:
        1. or(expr0, 1, expr2, ...) <=> 1
        2. or(expr0, 0, expr2, ...) <=> or(expr0, expr2, ...)
        """
        if len(node.exprs) == 1:
            return self.visit(node.exprs[0])

        exprs: list[str] = []
        for expr in node.exprs:
            printed = self.visit(expr)
            if printed == "1":
                return "1"
            if printed != "0":
                exprs.append(printed)
        if len(exprs) == 0:
            return "0"
        elif len(exprs) == 1:
            return exprs[0]
        return f"or({', '.join(exprs)})"

    def visit_between_expr(self, node: ast.BetweenExpr):
        op = super().visit_between_expr(node)

        nullable_expr = self._is_nullable(node.expr)
        nullable_low = self._is_nullable(node.low)
        nullable_high = self._is_nullable(node.high)
        not_nullable = not nullable_expr and not nullable_low and not nullable_high

        if not_nullable:
            return op

        return f"ifNull({op}, 0)"

    def visit_constant(self, node: ast.Constant):
        # Opt-in inline rendering for the fixed scrubbing sentinels property resolution emits, so its AST-built scrub renders
        # identically to the `json_extract_trim_quotes` helper's inline string. Gated to a fixed allowlist: the flag is set
        # only internally, so a value outside it is a bug — refuse to inline it rather than emit unparameterized text.
        if node.inline_sentinel and isinstance(node.value, str):
            if node.value not in INLINE_SENTINEL_LITERALS:
                raise ImpossibleASTError(f"inline_sentinel set on a non-sentinel constant: {node.value!r}")
            return self._print_escaped_string(node.value)
        if (
            node.value is None
            or isinstance(node.value, bool)
            or isinstance(node.value, int)
            or isinstance(node.value, float)
            or isinstance(node.value, UUID)
            or isinstance(node.value, UUIDT)
            or isinstance(node.value, datetime)
            or isinstance(node.value, date)
        ):
            # Inline some permitted types in ClickHouse
            value = self._print_escaped_string(node.value)
            if "%" in value:
                # We don't know if this will be passed on as part of a legacy ClickHouse query or not.
                # Ban % to be on the safe side. Who knows how it can end up in a UUID or datetime for example.
                raise QueryError(f"Invalid character '%' in constant: {value}")
            return value
        else:
            # Strings, lists, tuples, and any other random datatype printed in ClickHouse.
            if node.is_sensitive:
                return self.context.add_sensitive_value(node.value)
            return self.context.add_value(node.value)

    def visit_interpolate_expr(self, node: ast.InterpolateExpr):
        # ClickHouse requires backtick-quoted column references in INTERPOLATE clauses
        printed_expr = self.visit(node.expr)
        quoted_expr = escape_clickhouse_identifier(printed_expr)
        if node.value is not None:
            return f"{quoted_expr} AS {self.visit(node.value)}"
        return quoted_expr

    def visit_field(self, node: ast.Field):
        if node.type is None:
            field = ".".join([self._print_hogql_identifier_or_index(identifier) for identifier in node.chain])
            raise ImpossibleASTError(f"Field {field} has no type")

        if isinstance(node.type, ast.LazyJoinType) or isinstance(node.type, ast.VirtualTableType):
            raise QueryError(f"Can't select a table when a column is expected: {'.'.join(map(str, node.chain))}")

        return self.visit(node.type)

    def visit_field_type(self, type: ast.FieldType):
        field_sql = super().visit_field_type(type)
        if (
            self.context.uses_new_events_schema()
            and isinstance(type.table_type, ast.BaseTableType)
            and isinstance(type.table_type.resolve_database_table(self.context), EVENTS_TABLE_TYPES)
            and isinstance(field := type.resolve_database_field(self.context), DatabaseField)
        ):
            name = field.name
            if name in {
                "$session_id",
                "$window_id",
                "$session_id_uuid",
                "$group_0",
                "$group_1",
                "$group_2",
                "$group_3",
                "$group_4",
            }:
                # events_json has no columns for these; they are declared String paths in properties.
                prefix = field_sql.removesuffix(self._print_identifier(name))
                path = "$session_id" if name == "$session_id_uuid" else name
                field_sql = f"{prefix}properties.{self._print_identifier(path)}"
                if name == "$session_id_uuid":
                    field_sql = f"toUInt128(toUUIDOrNull({field_sql}))"
        serialized = self._serialize_events_json_field(type, field_sql)
        return self._maybe_apply_json_drop_keys(type, field_sql if serialized is None else serialized)

    def _events_json_document_field(self, type: ast.FieldType) -> StringJSONDatabaseField | None:
        """The field when it is a JSON document column of the native events table, otherwise None."""
        if not self.context.uses_new_events_schema():
            return None
        resolved_field = type.resolve_database_field(self.context)
        if not isinstance(resolved_field, StringJSONDatabaseField):
            return None
        if resolved_field.name not in ("properties", "person_properties", TEMPORARY_PROPERTIES_COLUMN):
            return None
        if not isinstance(type.table_type, ast.BaseTableType):
            return None
        if not isinstance(type.table_type.resolve_database_table(self.context), EVENTS_TABLE_TYPES):
            return None
        return resolved_field

    def _serialize_events_json_field(self, type: ast.FieldType, field_sql: str) -> str | None:
        resolved_field = self._events_json_document_field(type)
        if resolved_field is None:
            return None
        prefix = field_sql.removesuffix(self._print_identifier(resolved_field.name))
        if resolved_field.name == "properties":
            temporary_properties_sql = f"{prefix}{self._print_identifier(TEMPORARY_PROPERTIES_COLUMN)}"
            serialized = event_document_sql(
                field_sql,
                temporary_properties_sql,
                self._document_feature_flags_sql(type, field_sql),
            )
        elif resolved_field.name == "person_properties":
            serialized = person_document_sql(field_sql)
        else:
            serialized = json_document_sql(field_sql)
        return serialized

    def _document_feature_flags_sql(self, type: ast.FieldType, field_sql: str) -> str | None:
        """The `$feature_flags` map without restricted flags, or None when a restricted `$feature_flags` hides them all."""
        keys_to_drop = restricted_property_keys_for_table_type(type.table_type, self.context)
        if "$feature_flags" in keys_to_drop:
            return None
        return self._visible_feature_flags_sql(field_sql, restricted_feature_flag_names(keys_to_drop))

    def _visible_feature_flags_sql(self, field_sql: str, restricted_flags: list[str]) -> str:
        """The `$feature_flags` map of `field_sql` without the restricted flags."""
        flags = f"{field_sql}.{escape_clickhouse_identifier('$feature_flags')}"
        if not restricted_flags:
            return flags
        placeholder = self.context.add_sensitive_value(restricted_flags)
        return f"mapFilter((key, value) -> not(has({placeholder}, key)), {flags})"

    def _serialize_to_json_string_call(self, node: ast.Call) -> str | None:
        if node.name != "toJSONString" or len(node.args) != 1:
            return None
        arg = node.args[0]
        arg_type = resolve_field_type(arg)
        if not isinstance(arg_type, ast.FieldType):
            return None
        field_sql = super().visit_field_type(arg_type)
        serialized = self._serialize_events_json_field(arg_type, field_sql)
        if serialized is None:
            return None
        return self._maybe_apply_json_drop_keys(arg_type, serialized)

    def visit_property_access(self, node: ast.PropertyAccess) -> str:
        first_key = node.keys[0] if node.keys else None
        with self._without_json_drop_keys(self._unmasked_key_read_type(node.expr, first_key)):
            return super().visit_property_access(node)

    def _unmasked_key_read_type(self, document: ast.Expr, first_key: object) -> ast.FieldType | None:
        """The blob that a read of `first_key` may print without JSONDropKeysPool, or None to keep the mask.

        A key that no restricted path overlaps reads the same value from the stored blob as from the masked one, so
        the per-row UDF call only costs time. An integer first key reads by position, which dropping keys shifts.
        Native events documents are rebuilt by the printer and keep their own masking. A user-written alias keeps the
        mask, because ClickHouse lets the rest of the query read the aliased blob.
        """
        if not self.context.restricted_properties or not isinstance(first_key, str):
            return None
        while isinstance(document, ast.Alias) and document.hidden:
            document = document.expr
        if not isinstance(document, ast.Field) or not isinstance(document.type, ast.FieldType):
            return None
        field_type = document.type
        resolved_field = field_type.resolve_database_field(self.context)
        if not isinstance(resolved_field, StringJSONDatabaseField):
            return None
        if resolved_field.name not in RESTRICTABLE_JSON_BLOB_COLUMNS:
            return None
        if self._events_json_document_field(field_type) is not None:
            return None
        if key_read_overlaps_restriction(first_key, self._restricted_blob_keys(field_type, resolved_field.name)):
            return None
        return field_type

    def _restricted_blob_keys(self, type: ast.FieldType, blob_name: str) -> set[str]:
        return restricted_property_keys_for_table_type(
            type.table_type, self.context, group_type_index=_group_type_index_of_blob(blob_name)
        )

    @contextmanager
    def _without_json_drop_keys(self, field_type: ast.FieldType | None) -> Iterator[None]:
        if field_type is None:
            yield
            return
        previous = self._unmasked_blob_type
        self._unmasked_blob_type = field_type
        try:
            yield
        finally:
            self._unmasked_blob_type = previous

    def _maybe_apply_json_drop_keys(self, type: ast.FieldType, field_sql: str) -> str:
        """
        Wraps a StringJSONDatabaseField in JSONDropKeysPool() to strip restricted property keys
        when the raw JSON blob is selected directly (e.g., `SELECT properties FROM events`).
        """
        if not self.context.restricted_properties or type is self._unmasked_blob_type:
            return field_sql

        resolved_field = type.resolve_database_field(self.context)
        if not isinstance(resolved_field, StringJSONDatabaseField):
            return field_sql

        # Use the resolved DB column name, not ``type.name``. With column-alias table syntax
        # (``FROM events AS e(uuid, event, ..., p)``) the AST field name is the alias (``p``),
        # but ClickHouse resolves it back to the original column. Comparing ``type.name`` here
        # would incorrectly skip JSONDropKeysPool wrapping for the aliased ``properties`` column.
        # ``person_properties`` is the underlying DB column for ``EventsPersonSubTable.properties``
        # (PoE mode); it is also a JSON blob that must be stripped of restricted person-property keys.
        if resolved_field.name not in RESTRICTABLE_JSON_BLOB_COLUMNS:
            return field_sql

        keys_to_drop = self._restricted_blob_keys(type, resolved_field.name)
        if not keys_to_drop:
            return field_sql

        keys_placeholder = self.context.add_sensitive_value(sorted(keys_to_drop))
        if self._events_json_document_field(type) is not None:
            # A native events document is a JSON column or a document that concat rebuilds, so it is never ''.
            # The UDF reads RowBinary, which encodes a JSON column differently from a String. Without toString the
            # worker misreads the row and waits for more input until ClickHouse times out the pipe.
            stripped = f"{JSON_DROP_KEYS_CLICKHOUSE_NAME}(toString({field_sql}), {keys_placeholder})"
        else:
            # A String JSON column holds '' when its producer omits the value, and the UDF fails to parse ''.
            # ClickHouse can evaluate both branches of `if`, so the UDF gets '{}' in place of '' and the outer
            # `if` discards that result.
            guarded_sql = f"if(empty({field_sql}), '{{}}', {field_sql})"
            stripped = (
                f"if(empty({field_sql}), '', {JSON_DROP_KEYS_CLICKHOUSE_NAME}({guarded_sql}, {keys_placeholder}))"
            )
        return stripped

    def _get_optimized_session_id_compare_operation(self, node: ast.CompareOperation) -> str | None:
        """Rewrite $session_id comparisons against UUID constants to use the $session_id_uuid column."""
        op_name = {
            ast.CompareOperationOp.Eq: "equals",
            ast.CompareOperationOp.NotEq: "notEquals",
            ast.CompareOperationOp.In: "in",
            ast.CompareOperationOp.NotIn: "notIn",
        }.get(node.op)
        if op_name is None:
            return None

        session_id_table: ast.BaseTableType | None = None
        constants: list[ast.Constant] = []

        if table := get_events_session_id_table_type(node.left):
            session_id_table = table
            constants = extract_uuid_constants(node.right)
        elif node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            if table := get_events_session_id_table_type(node.right):
                session_id_table = table
                constants = extract_uuid_constants(node.left)

        if session_id_table is None or not constants:
            return None

        table_sql = self.visit(session_id_table)
        if self.context.uses_new_events_schema():
            field_sql = f"toUInt128(toUUIDOrNull({table_sql}.properties.{self._print_identifier('$session_id')}))"
        else:
            field_sql = f"{table_sql}.{self._print_identifier('$session_id_uuid')}"
        wrapped = [f"toUInt128(accurateCastOrNull({self.visit(c)}, 'UUID'))" for c in constants]

        if node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            return f"{op_name}({field_sql}, {wrapped[0]})"
        return f"{op_name}({field_sql}, tuple({', '.join(wrapped)}))"

    @staticmethod
    def _parse_zoned_datetime_constant(node: ast.Expr) -> datetime | None:
        return parse_zoned_datetime_string(node.value) if isinstance(node, ast.Constant) else None

    def _resolves_to_datetime(self, node: ast.Expr) -> bool:
        if node.type is None:
            return False
        try:
            constant_type = node.type.resolve_constant_type(self.context)
        except Exception:
            return False
        return isinstance(constant_type, ast.DateTimeType)

    def _physical_event_column(self, field: ast.Field) -> str | None:
        field_type = field.type
        if not isinstance(field_type, ast.FieldType) or not isinstance(
            field_type.table_type, (ast.TableType, ast.TableAliasType, ast.ColumnAliasedTableType)
        ):
            return None
        if not isinstance(field_type.table_type.resolve_database_table(self.context), EventsTable):
            return None
        column = field_type.resolve_database_field(self.context)
        return column.name if isinstance(column, DatabaseField) else None

    def _uses_indexed_comparison_column(self, node: ast.CompareOperation) -> bool:
        fields = _ComparisonFields(node)
        if any(self._physical_event_column(doc) == "properties" for doc in fields.ai_property_documents):
            return True

        for field in fields.fields:
            if not isinstance(field.type, ast.FieldType):
                continue
            table_type = field.type.table_type
            if field.type.name in AI_BLOOM_FILTER_COLUMNS or isinstance(table_type, ast.ColumnAliasedTableType):
                if self._physical_event_column(field) in AI_BLOOM_FILTER_COLUMNS:
                    return True
            field_name = str(field.chain[-1]) if field.chain else ""
            if field_name != "timestamp" and not field_name.endswith("_timestamp"):
                continue
            while isinstance(
                table_type, (ast.LazyJoinType, ast.VirtualTableType, ast.TableAliasType, ast.ColumnAliasedTableType)
            ):
                table_type = table_type.table_type
            if isinstance(table_type, ast.TableType) and table_type.table.to_printed_hogql() in (
                "events",
                "raw_sessions",
                "raw_sessions_v3",
                "session_replay_events",
                "raw_session_replay_events",
            ):
                return True
        return False

    def visit_compare_operation(self, node: ast.CompareOperation):
        # $session_id comparisons optimize a real column (not a property), so they stay on the printer. Every
        # property-based skip-index rewrite (materialized column, property group) now runs in ClickHouse property
        # resolution, which emits the optimized form as AST before printing (see clickhouse_property_resolution.py).
        if optimized_session_id := self._get_optimized_session_id_compare_operation(node):
            return optimized_session_id

        in_join_constraint = any(isinstance(item, ast.JoinConstraint) for item in self.stack)
        # indexHint() is purely an optimizer directive — its result is always true,
        # so ifNull wrapping inside it is unnecessary and prevents index usage.
        in_index_hint = any(isinstance(item, ast.Call) and item.name == "indexHint" for item in self.stack)
        left = self.visit(node.left)
        right = self.visit(node.right)
        nullable_left = self._is_nullable(node.left)
        nullable_right = self._is_nullable(node.right)
        not_nullable = not nullable_left and not nullable_right

        # :HACK: until the new type system is out: https://github.com/PostHog/posthog/pull/17267
        # Wrapping indexed timestamps or AI properties in ifNull prevents ClickHouse from using their indexes.
        if self._uses_indexed_comparison_column(node):
            not_nullable = True

        hack_sessions_timestamp = (
            "fromUnixTimestamp(intDiv(toUInt64(bitShiftRight(raw_sessions.session_id_v7, 80)), 1000))",
            "raw_sessions_v3.session_timestamp",
        )
        if left in hack_sessions_timestamp or right in hack_sessions_timestamp:
            not_nullable = True

        # ClickHouse can't parse datetime strings ending in 'Z' or an offset, so print those as datetime literals.
        if node.op in ZONED_DATETIME_COERCIBLE_COMPARE_OPS:
            if (
                zoned_left := self._parse_zoned_datetime_constant(node.left)
            ) is not None and self._resolves_to_datetime(node.right):
                left = self._print_escaped_string(zoned_left)
            elif (
                zoned_right := self._parse_zoned_datetime_constant(node.right)
            ) is not None and self._resolves_to_datetime(node.left):
                right = self._print_escaped_string(zoned_right)

        constant_lambda = None
        value_if_one_side_is_null = False
        value_if_both_sides_are_null = False

        op = self._get_compare_op(node.op, left, right)
        if node.op == ast.CompareOperationOp.Eq:
            constant_lambda = lambda left_op, right_op: left_op == right_op
            value_if_both_sides_are_null = True
        elif node.op == ast.CompareOperationOp.NotEq:
            constant_lambda = lambda left_op, right_op: left_op != right_op
            value_if_one_side_is_null = True
        elif node.op == ast.CompareOperationOp.Like:
            value_if_both_sides_are_null = True
        elif node.op == ast.CompareOperationOp.NotLike:
            value_if_one_side_is_null = True
        elif node.op == ast.CompareOperationOp.ILike:
            value_if_both_sides_are_null = True
        elif node.op == ast.CompareOperationOp.NotILike:
            value_if_one_side_is_null = True
        elif node.op == ast.CompareOperationOp.In:
            return op
        elif node.op == ast.CompareOperationOp.NotIn:
            # With transform_null_in=1, ClickHouse rewrites notIn() to notNullIn().
            # In Distributed aggregate plans this can make the coordinator expect
            # a pre-rewrite aggregate column name while shards return the rewritten
            # one, e.g. minIf(..., notIn(...)) vs minIf(..., notNullIn(...)).
            # Wrapping nullable NOT IN matches the existing nullable materialized
            # column path and preserves transform_null_in=1 semantics.
            if nullable_left and not not_nullable and not in_join_constraint and not in_index_hint:
                return f"ifNull({op}, 1)"
            return op
        elif node.op == ast.CompareOperationOp.GlobalIn:
            return op
        elif node.op == ast.CompareOperationOp.GlobalNotIn:
            # Mirror NotIn above: GLOBAL only changes where the set is built, never the
            # null semantics, so a nullable left keeps rows on NULL exactly like NOT IN.
            if nullable_left and not not_nullable and not in_join_constraint and not in_index_hint:
                return f"ifNull({op}, 1)"
            return op
        elif node.op == ast.CompareOperationOp.Regex:
            value_if_both_sides_are_null = True
        elif node.op == ast.CompareOperationOp.NotRegex:
            value_if_one_side_is_null = True
        elif node.op == ast.CompareOperationOp.IRegex:
            value_if_both_sides_are_null = True
        elif node.op == ast.CompareOperationOp.NotIRegex:
            value_if_one_side_is_null = True
        elif node.op == ast.CompareOperationOp.Gt:
            constant_lambda = lambda left_op, right_op: (
                left_op > right_op if left_op is not None and right_op is not None else False
            )
        elif node.op == ast.CompareOperationOp.GtEq:
            constant_lambda = lambda left_op, right_op: (
                left_op >= right_op if left_op is not None and right_op is not None else False
            )
        elif node.op == ast.CompareOperationOp.Lt:
            constant_lambda = lambda left_op, right_op: (
                left_op < right_op if left_op is not None and right_op is not None else False
            )
        elif node.op == ast.CompareOperationOp.LtEq:
            constant_lambda = lambda left_op, right_op: (
                left_op <= right_op if left_op is not None and right_op is not None else False
            )
        elif node.op == ast.CompareOperationOp.InCohort or node.op == ast.CompareOperationOp.NotInCohort:
            raise InternalHogQLError("Cohort operations should have been resolved before printing")
        else:
            raise ImpossibleASTError(f"Unknown CompareOperationOp: {node.op.name}")

        # Try to see if we can take shortcuts

        # Can we compare constants?
        if isinstance(node.left, ast.Constant) and isinstance(node.right, ast.Constant) and constant_lambda is not None:
            return "1" if constant_lambda(node.left.value, node.right.value) else "0"

        # In ClickHouse `equals(x, NULL)` is always NULL, so `IS [NOT] NULL` must print as a null check even when
        # the shortcut below skips the ifNull wrapping (for example on the $ai_* bloom-filter columns).
        if node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            null_check = "isNull" if node.op == ast.CompareOperationOp.Eq else "isNotNull"
            if isinstance(node.right, ast.Constant) and node.right.value is None:
                return f"{null_check}({left})"
            if isinstance(node.left, ast.Constant) and node.left.value is None:
                return f"{null_check}({right})"

        # Special cases when we should not add any null checks
        if in_join_constraint or not_nullable or in_index_hint:
            return op

        # Special optimization for "Eq" operator
        if (
            node.op == ast.CompareOperationOp.Eq
            or node.op == ast.CompareOperationOp.Like
            or node.op == ast.CompareOperationOp.ILike
        ):
            if isinstance(node.right, ast.Constant):
                if node.right.value is None:
                    return f"isNull({left})"
                return f"ifNull({op}, 0)"
            elif isinstance(node.left, ast.Constant):
                if node.left.value is None:
                    return f"isNull({right})"
                return f"ifNull({op}, 0)"
            return f"ifNull({op}, isNull({left}) and isNull({right}))"  # Worse case performance, but accurate

        # Special optimization for "NotEq" operator
        if (
            node.op == ast.CompareOperationOp.NotEq
            or node.op == ast.CompareOperationOp.NotLike
            or node.op == ast.CompareOperationOp.NotILike
        ):
            if isinstance(node.right, ast.Constant):
                if node.right.value is None:
                    return f"isNotNull({left})"
                return f"ifNull({op}, 1)"
            elif isinstance(node.left, ast.Constant):
                if node.left.value is None:
                    return f"isNotNull({right})"
                return f"ifNull({op}, 1)"
            return f"ifNull({op}, isNotNull({left}) or isNotNull({right}))"  # Worse case performance, but accurate

        # Return false if one, but only one of the two sides is a null constant
        if isinstance(node.right, ast.Constant) and node.right.value is None:
            # Both are a constant null
            if isinstance(node.left, ast.Constant) and node.left.value is None:
                return "1" if value_if_both_sides_are_null is True else "0"

            # Only the right side is null. Return a value only if the left side doesn't matter.
            if value_if_both_sides_are_null == value_if_one_side_is_null:
                return "1" if value_if_one_side_is_null is True else "0"
        elif isinstance(node.left, ast.Constant) and node.left.value is None:
            # Only the left side is null. Return a value only if the right side doesn't matter.
            if value_if_both_sides_are_null == value_if_one_side_is_null:
                return "1" if value_if_one_side_is_null is True else "0"

        # No constants, so check for nulls in SQL
        if value_if_one_side_is_null is True and value_if_both_sides_are_null is True:
            return f"ifNull({op}, 1)"
        elif value_if_one_side_is_null is True and value_if_both_sides_are_null is False:
            return f"ifNull({op}, isNotNull({left}) or isNotNull({right}))"
        elif value_if_one_side_is_null is False and value_if_both_sides_are_null is True:
            return f"ifNull({op}, isNull({left}) and isNull({right}))"  # Worse case performance, but accurate
        elif value_if_one_side_is_null is False and value_if_both_sides_are_null is False:
            return f"ifNull({op}, 0)"
        else:
            raise ImpossibleASTError("Impossible")

    def visit_arithmetic_operation(self, node: ast.ArithmeticOperation):
        # ClickHouse's plain divide() derives a decimal result scale of (dividend_scale - divisor_scale).
        # When the divisor's scale exceeds the dividend's — e.g. a Decimal(38, 2) column divided by a
        # Decimal(38, 18) one — that underflows to a negative scale and the query errors out with
        # "Decimal result's scale is less than argument's one". divideDecimal derives a valid result scale
        # (the max of the two operand scales, computed at runtime) instead, mirroring the currency-conversion
        # path in _render_posthog_function_call which uses divideDecimal for the same reason.
        if node.op == ast.ArithmeticOperationOp.Div and self._both_operands_decimal(node):
            return f"divideDecimal({self.visit(node.left)}, {self.visit(node.right)})"
        return super().visit_arithmetic_operation(node)

    def _both_operands_decimal(self, node: ast.ArithmeticOperation) -> bool:
        if node.left.type is None or node.right.type is None:
            return False
        left_type = node.left.type.resolve_constant_type(self.context)
        right_type = node.right.type.resolve_constant_type(self.context)
        return isinstance(left_type, ast.DecimalType) and isinstance(right_type, ast.DecimalType)

    def visit_call(self, node: ast.Call):
        if is_decision_call(node.name):
            raise QueryError(f"{node.name} must run through the HogQL query executor. It cannot be embedded in SQL.")
        serialized = self._serialize_to_json_string_call(node)
        if serialized is not None:
            return serialized

        # Property-group call optimizations (isNull/isNotNull/JSONHas over a property-group key) now run in ClickHouse
        # property resolution, which rewrites them to the keys-index `has(group, key)` form before printing.
        # The type-name argument reaches ClickHouse's type parser verbatim, so bound it to
        # type names we can classify — mirroring the whitelist CAST already enforces.
        if node.name.lower() in ("accuratecast", "accuratecastornull"):
            type_arg = node.args[1] if len(node.args) > 1 else None
            if not isinstance(type_arg, ast.Constant) or not isinstance(type_arg.value, str):
                raise QueryError(f"{node.name} requires a constant string type name as its second argument")
            if type_arg.value != "Dynamic" and parse_sql_runtime_type(type_arg.value).family == "unknown":
                raise QueryError(f"Unsupported type in {node.name}: '{type_arg.value}'")

        position = _DEFAULT_ITEM_ARRAY_POSITION.get(node.name)
        if position is not None and position < len(node.args) and self._is_enum_array_expr(node.args[position]):
            args = list(node.args)
            args[position] = self._enum_array_as_strings(args[position])
            node = replace(node, args=args)

        return super().visit_call(node)

    def visit_array_access(self, node: ast.ArrayAccess) -> str:
        if self._is_enum_array_expr(node.array):
            node = replace(node, array=self._enum_array_as_strings(node.array))
        return super().visit_array_access(node)

    def _register_query_node(self, node: ast.SelectQuery | ast.SelectSetQuery) -> None:
        node_id = id(node)
        if node_id in self._registered_query_nodes:
            return
        self._registered_query_nodes.add(node_id)
        if node.type is not None:
            type_id = id(node.type)
            if type_id not in self._query_nodes_by_type:
                self._query_nodes_by_type[type_id] = node
        if isinstance(node, ast.SelectQuery):
            for expr in node.select:
                if isinstance(expr, ast.Alias) and not expr.hidden and expr.type is not None:
                    self._alias_exprs_by_type[id(expr.type)] = (expr.expr, node)
            for cte in (node.ctes or {}).values():
                if isinstance(cte.expr, ast.SelectQuery | ast.SelectSetQuery):
                    self._register_query_node(cte.expr)
            join = node.select_from
            while isinstance(join, ast.JoinExpr):
                if isinstance(join.table, ast.SelectQuery | ast.SelectSetQuery):
                    self._register_query_node(join.table)
                join = join.next_join
        else:
            for branch in node.select_queries():
                self._register_query_node(branch)

    def _enum_array_as_strings(self, array: ast.Expr) -> ast.Call:
        used = {arg for node in self.stack if isinstance(node, ast.Lambda) for arg in node.args}
        name = "enum_item"
        suffix = 1
        while name in used:
            name = f"enum_item_{suffix}"
            suffix += 1
        item = ast.Field(chain=[name], type=ast.LambdaArgumentType(name=name))
        return ast.Call(
            name="arrayMap",
            args=[ast.Lambda(args=[name], expr=ast.Call(name="toString", args=[item])), array],
        )

    @staticmethod
    def _check_compilation_budget() -> None:
        budget = compilation_budget.get()
        if budget is not None:
            budget.check_time()

    @staticmethod
    def _ctes_from_query_node(node: AST) -> dict[str, ast.CTE] | None:
        if isinstance(node, ast.SelectSetQuery):
            node = node.initial_select_query
            while isinstance(node, ast.SelectSetQuery):
                node = node.initial_select_query
        if isinstance(node, ast.SelectQuery):
            return node.ctes
        return None

    def _find_scalar_cte(
        self,
        name: str,
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> tuple[ast.CTE, tuple[ast.SelectQuery | ast.SelectSetQuery, ...]] | None:
        for idx in range(len(cte_scopes) - 1, -1, -1):
            ctes = self._ctes_from_query_node(cte_scopes[idx])
            if ctes and name in ctes:
                cte = ctes[name]
                if cte.cte_type == "column":
                    return cte, cte_scopes[: idx + 1]
                return None
        return None

    def _is_enum_array_expr(self, expr: ast.Expr) -> bool:
        initial_scopes = tuple(node for node in self.stack if isinstance(node, ast.SelectQuery | ast.SelectSetQuery))
        result, _ = self._check_enum_array_expr(expr, frozenset(), initial_scopes)
        return result

    def _check_enum_array_expr(
        self,
        expr: ast.Expr,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> tuple[bool, bool]:
        self._check_compilation_budget()
        while isinstance(expr, ast.Alias):
            expr = expr.expr

        key = ("e", id(expr))
        cached = self._enum_array_cache.get(key)
        if cached is not None:
            return cached[1], False
        if key in seen:
            return False, True
        next_seen = seen | {key}

        result, hit_cycle = self._eval_enum_array_expr(expr, next_seen, cte_scopes)
        if result or not hit_cycle:
            self._enum_array_cache[key] = (expr, result)
        return result, False if result else hit_cycle

    def _eval_enum_array_expr(
        self,
        expr: ast.Expr,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> tuple[bool, bool]:
        if isinstance(expr, ast.ArraySlice):
            return self._check_enum_array_expr(expr.array, seen, cte_scopes)
        if isinstance(expr, ast.SelectQuery | ast.SelectSetQuery):
            self._register_query_node(expr)
            return self._any_enum_array_in_branches(list(extract_select_queries(expr)), 0, seen, cte_scopes)
        if isinstance(expr, ast.Call):
            name = expr.name.lower()
            if name in _ENUM_ARRAY_PRESERVING_FIRST_ARG and expr.args:
                return self._check_enum_array_expr(expr.args[0], seen, cte_scopes)
            if name in _ENUM_ARRAY_PRESERVING_HIGHER_ORDER and expr.args:
                arg_index = 1 if isinstance(expr.args[0], ast.Lambda) else 0
                if arg_index < len(expr.args):
                    return self._check_enum_array_expr(expr.args[arg_index], seen, cte_scopes)
                return False, False
            if name in _ENUM_ARRAY_PRESERVING_ALL_ARGS:
                return self._any_enum_array_exprs(expr.args, seen, cte_scopes)
            if name == "if" and len(expr.args) >= 3:
                return self._any_enum_array_exprs(expr.args[1:3], seen, cte_scopes)
            if name == "multiif" and len(expr.args) >= 3:
                value_args = list(expr.args[1::2])
                if len(expr.args) % 2 == 1:
                    value_args.append(expr.args[-1])
                return self._any_enum_array_exprs(value_args, seen, cte_scopes)
            if name in {"_casewithexpression", "casewithexpression"} and len(expr.args) >= 3:
                value_args = list(expr.args[2::2])
                if len(expr.args) % 2 == 0:
                    value_args.append(expr.args[-1])
                return self._any_enum_array_exprs(value_args, seen, cte_scopes)
            return False, False
        return self._check_enum_array_type(expr.type, seen, cte_scopes)

    def _any_enum_array_exprs(
        self,
        exprs: Iterable[ast.Expr],
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> tuple[bool, bool]:
        any_hit_cycle = False
        for expr in exprs:
            result, hit_cycle = self._check_enum_array_expr(expr, seen, cte_scopes)
            if result:
                return True, False
            any_hit_cycle = any_hit_cycle or hit_cycle
        return False, any_hit_cycle

    def _any_enum_array_in_branches(
        self,
        branches: list[ast.SelectQuery],
        position: int,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> tuple[bool, bool]:
        if not branches:
            return False, False
        initial_query = branches[0]
        any_hit_cycle = False
        for branch in branches:
            if position >= len(branch.select):
                continue
            branch_scopes = (*cte_scopes, branch) if branch is initial_query else (*cte_scopes, initial_query, branch)
            result, hit_cycle = self._check_enum_array_expr(branch.select[position], seen, branch_scopes)
            if result:
                return True, False
            any_hit_cycle = any_hit_cycle or hit_cycle
        return False, any_hit_cycle

    def _check_enum_array_type(
        self,
        type: ast.Type | None,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> tuple[bool, bool]:
        # An array join alias holds one item, not the array.
        if isinstance(type, ast.FieldAliasType) and not isinstance(type, ast.ArrayJoinAliasType):
            alias_entry = self._alias_exprs_by_type.get(id(type))
            if alias_entry is not None:
                key = ("a", id(type))
                cached = self._enum_array_cache.get(key)
                if cached is not None:
                    return cached[1], False
                if key in seen:
                    return False, True
                alias_expr, owner_query = alias_entry
                if owner_query in cte_scopes:
                    alias_scopes = cte_scopes[: cte_scopes.index(owner_query) + 1]
                else:
                    alias_scopes = (*cte_scopes, owner_query)
                result, hit_cycle = self._check_enum_array_expr(alias_expr, seen | {key}, alias_scopes)
                if result or not hit_cycle:
                    self._enum_array_cache[key] = (type, result)
                return result, False if result else hit_cycle
            if not isinstance(type.type, ast.LambdaArgumentType):
                cte_match = self._find_scalar_cte(type.alias, cte_scopes)
                if cte_match is not None:
                    cte, owner_scopes = cte_match
                    key = ("cte", id(cte))
                    cached = self._enum_array_cache.get(key)
                    if cached is not None:
                        return cached[1], False
                    if key in seen:
                        return False, True
                    result, hit_cycle = self._check_enum_array_expr(cte.expr, seen | {key}, owner_scopes)
                    if result or not hit_cycle:
                        self._enum_array_cache[key] = (cte, result)
                    return result, False if result else hit_cycle
            return self._check_enum_array_type(type.type, seen, cte_scopes)
        if not isinstance(type, ast.FieldType):
            return False, False
        table_type = type.table_type
        if isinstance(table_type, ast.CTETableAliasType):
            table_type = table_type.cte_table_type
        if isinstance(table_type, ast.CTETableType | ast.SelectQueryAliasType | ast.SelectViewType):
            table_type = table_type.select_query_type
        if isinstance(table_type, ast.BaseTableType):
            return isinstance(type.resolve_database_field(self.context), EnumArrayDatabaseField), False
        return self._check_subquery_column_is_enum_array(table_type, type.name, seen, cte_scopes)

    def _find_select_expr_and_index(
        self, select_query: ast.SelectQuery, query_type: ast.SelectQueryType, name: str
    ) -> tuple[int, ast.Expr] | None:
        target_type = query_type.columns.get(name)
        match: tuple[int, ast.Expr] | None = None
        match_visible = False
        match_is_alias = False
        for index, expr in enumerate(select_query.select):
            alias: str | None
            if target_type is not None and expr.type is target_type:
                alias = name
            elif isinstance(expr.type, ast.FieldAliasType):
                alias = expr.type.alias
            elif isinstance(expr.type, ast.FieldType | ast.ExpressionFieldType):
                alias = expr.type.name
            elif isinstance(expr, ast.Alias):
                alias = expr.alias
            else:
                alias = None

            if alias != name:
                continue
            is_hidden = isinstance(expr, ast.Alias) and expr.hidden
            is_defining_alias = isinstance(expr, ast.Alias) and not expr.hidden
            if (not is_hidden and (not match_is_alias or is_defining_alias)) or (is_hidden and not match_visible):
                match = (index, expr)
                match_visible = not is_hidden
                match_is_alias = is_defining_alias
        return match

    def _check_subquery_column_is_enum_array(
        self,
        query: ast.SelectQueryType | ast.SelectSetQueryType,
        name: str,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> tuple[bool, bool]:
        self._check_compilation_budget()
        key = ("q", id(query), name)
        cached = self._enum_array_cache.get(key)
        if cached is not None:
            return cached[1], False
        if key in seen:
            return False, True
        next_seen = seen | {key}
        query_node = self._query_nodes_by_type.get(id(query))

        if isinstance(query, ast.SelectQueryType):
            if isinstance(query_node, ast.SelectQuery):
                sub_scopes = (*cte_scopes, query_node)
                match = self._find_select_expr_and_index(query_node, query, name)
                if match is not None:
                    result, hit_cycle = self._check_enum_array_expr(match[1], next_seen, sub_scopes)
                else:
                    result, hit_cycle = self._check_enum_array_type(query.columns.get(name), next_seen, sub_scopes)
            else:
                result, hit_cycle = self._check_enum_array_type(query.columns.get(name), next_seen, cte_scopes)
        else:
            result, hit_cycle = self._check_set_query_column_is_enum_array(
                query,
                query_node if isinstance(query_node, ast.SelectSetQuery) else None,
                name,
                next_seen,
                cte_scopes,
            )

        if result or not hit_cycle:
            self._enum_array_cache[key] = (query, result)
        return result, False if result else hit_cycle

    def _check_set_query_column_is_enum_array(
        self,
        query: ast.SelectSetQueryType,
        query_node: ast.SelectSetQuery | None,
        name: str,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> tuple[bool, bool]:
        if query_node is not None:
            branches = list(extract_select_queries(query_node))
            if branches and isinstance(branches[0].type, ast.SelectQueryType):
                match = self._find_select_expr_and_index(branches[0], branches[0].type, name)
                if match is not None:
                    return self._any_enum_array_in_branches(branches, match[0], seen, cte_scopes)

        # UNION takes names from the first branch and matches subsequent columns by position.
        for names in zip(*(branch.columns for branch in query.types)):
            if names[0] == name:
                any_hit_cycle = False
                for branch, column in zip(query.types, names):
                    result, hit_cycle = self._check_subquery_column_is_enum_array(branch, column, seen, cte_scopes)
                    if result:
                        return True, False
                    any_hit_cycle = any_hit_cycle or hit_cycle
                return False, any_hit_cycle
        return False, False

    def visit_array_slice(self, node: ast.ArraySlice):
        array_str = self.visit(node.array)
        start_str = self.visit(node.start_expr) if node.start_expr is not None else "1"
        if node.end_expr is None:
            return f"arraySlice({array_str}, {start_str})"

        end_str = self.visit(node.end_expr)
        length_str = f"plus(minus({end_str}, {start_str}), 1)"
        return f"arraySlice({array_str}, {start_str}, {length_str})"

    def visit_hogqlx_tag(self, node: ast.HogQLXTag):
        raise QueryError("Printing HogQLX tags is only supported in HogQL queries")

    def visit_hogqlx_attribute(self, node: ast.HogQLXAttribute):
        raise QueryError("Printing HogQLX tags is only supported in HogQL queries")

    def visit_table_type(self, type: ast.TableType):
        return type.table.to_printed_clickhouse(self.context)

    def visit_unresolved_field_type(self, type: ast.UnresolvedFieldType):
        raise QueryError(f"Unable to resolve field: {type.name}")

    def _print_identifier(self, name: str) -> str:
        return escape_clickhouse_identifier(name)

    def _print_escaped_string(
        self, name: float | int | str | list | tuple | datetime | date | UUID | UUIDT | None
    ) -> str:
        return escape_clickhouse_string(name, timezone=self._get_timezone())

    def _ensure_team_id_where_clause(
        self,
        table_type: ast.TableType | ast.LazyTableType,
        node_type: ast.TableOrSelectType | None,
    ):
        # :IMPORTANT: This assures a "team_id" where clause is present on every selected table.
        # Skip warehouse tables and tables with an explicit skip.
        if isinstance(table_type.table, DirectSQLTable):
            # An external table has no team_id — the connection it belongs to is what scopes it to a team.
            # ClickHouse is both our own dialect and a direct engine, so refuse to print a direct table into a
            # query aimed at our cluster: without this, a mislabelled table would silently read whatever
            # `<database>.<table>` resolves to there, unfiltered.
            if not self.context.is_direct_query:
                raise QueryError(
                    f'Table "{table_type.table.to_printed_hogql()}" can only be queried through its direct connection.'
                )
            return None

        if isinstance(table_type.table, SavedQuery):
            # An unexpanded view would print as a bare table name with no team_id filter.
            raise ImpossibleASTError(f'View "{table_type.table.to_printed_hogql()}" was not expanded before printing.')

        if (
            not isinstance(table_type.table, DataWarehouseTable)
            and not isinstance(table_type.table, DANGEROUS_NoTeamIdCheckTable)
            and node_type is not None
        ):
            return team_id_guard_for_table(node_type, self.context)

    def _ensure_access_control_where_clause(
        self,
        table_type: ast.TableType | ast.LazyTableType,
        node_type: ast.TableOrSelectType | None,
    ):
        """Add access control guard for system tables"""
        from posthog.hogql.database.postgres_table import PostgresTable
        from posthog.hogql.printer.access_control import build_access_control_guard

        if node_type is None:
            return None
        if not isinstance(table_type.table, PostgresTable):
            return None
        if not self.context.database or not self.context.database.user_access_control:
            return None

        # Only apply access control to tables registered under the system namespace
        system_node = self.context.database.tables.children.get("system")
        if not system_node or table_type.table.name not in system_node.children:
            return None

        if not table_type.table.primary_key:
            return None

        return build_access_control_guard(table_type.table, node_type, self.context)

    def _events_retention_floor(
        self,
        table_type: ast.TableType | ast.LazyTableType,
        node_type: ast.TableOrSelectType | None,
    ) -> ast.Expr | None:
        months = self.context.events_retention_months
        if months is None or node_type is None or not isinstance(table_type, ast.TableType):
            return None
        if not isinstance(table_type.table, EventsRetentionTable):
            return None
        return retention_floor_for_table(node_type, months, field_name=table_type.table.events_retention_field)

    def _print_table_ref(self, table_type: ast.TableType | ast.LazyTableType, node: ast.JoinExpr) -> str:
        table = table_type.table
        if hasattr(table, "to_printed_clickhouse_table_ref"):
            use_logical_alias = not isinstance(node.type, (ast.TableAliasType, ast.ColumnAliasedTableType))
            sql = table.to_printed_clickhouse_table_ref(self.context, use_logical_alias=use_logical_alias)
        else:
            sql = table.to_printed_clickhouse(self.context)

        # The v3 Parquet reader crashes (NOT_FOUND_COLUMN_IN_BLOCK) when the analyzer moves a
        # computed predicate into the object-storage scan's PREWHERE. Wrap the read in a subquery
        # that disables PREWHERE locally, so the surrounding query (incl. MergeTree joins) keeps it.
        # See ClickHouse issue 80443.
        if isinstance(table, S3Table) and table.format in ("Parquet", "Delta", "DeltaS3Wrapper"):
            return f"(SELECT * FROM {sql} SETTINGS optimize_move_to_prewhere = 0)"

        # Edge case. If we are joining an s3 table, we must wrap it in a subquery for the join to work
        if isinstance(table, S3Table) and (
            node.next_join or node.join_type == "JOIN" or (node.join_type and node.join_type.startswith("GLOBAL "))
        ):
            sql = f"(SELECT * FROM {sql})"

        # ClickHouse doesn't push the outer team_id guard through joins into a postgresql()
        # read, so a joined federated table gets COPY'd out of Postgres in full. Repeat the
        # filter adjacent to the table function, where it does get pushed down; the outer
        # guard stays and column pruning still applies through the SELECT *. Tables with
        # predicates can opt into the wrapper when they also declare equality filters that
        # must prune the PostgreSQL read.
        from posthog.hogql.database.postgres_table import (
            PostgresTable,  # noqa: PLC0415 (keeps persons-DB deps off the printer import path)
        )

        if (
            isinstance(table, PostgresTable)
            # mypy proves this intersection impossible from signatures, but subclasses of
            # both exist at runtime (customer_analytics _AccountScopedPostgresTable).
            and not isinstance(table, DANGEROUS_NoTeamIdCheckTable)  # type: ignore[unreachable]
            and "team_id" in table.fields
            # A table declaring a retention floor still gets the wrap, because the floor is the
            # filter that has to reach Postgres: it is indexed there, and the rows it prunes are
            # the ones the organization is not entitled to read at all. Its other predicates stay
            # in the enclosing select and run in ClickHouse over the already-bounded row set.
            and (
                table.retention_field is not None
                or table.postgres_pushdown_values
                or table.push_team_guard_with_predicates
                or not table.get_predicates(self.context)
            )
            and self.context.team_id is not None
        ):
            pushdown_in_values = table.postgres_pushdown_in_values(self.context)
            # The HogQL `team_id` field may map to a differently named DB column (e.g.
            # system.teams exposes it as an alias of `id`), so filter the real column, not
            # the HogQL name. Skip the wrap when the field isn't a plain column.
            team_id_column = getattr(table.fields["team_id"], "name", None)
            if team_id_column:
                conditions = [f"{team_id_column} = {int(self.context.team_id)}"]
                for field_name, value in table.postgres_pushdown_values.items():
                    column_name = getattr(table.fields[field_name], "name", None)
                    if column_name:
                        conditions.append(f"{column_name} = {self.context.add_value(value)}")
                for field_name, values in pushdown_in_values.items():
                    column_name = getattr(table.fields[field_name], "name", None)
                    if column_name:
                        # `IN ()` is not valid SQL, and an empty set keeps no rows.
                        conditions.append(f"{column_name} IN {self.context.add_value(values)}" if values else "1 = 0")
                retention_start = self._postgres_retention_start(table)
                if retention_start is not None:
                    conditions.append(f"{table.retention_field} >= {self.context.add_value(retention_start)}")
                sql = f"(SELECT * FROM {sql} WHERE {' AND '.join(conditions)})"

        return sql

    def _postgres_retention_start(self, table: "PostgresTable") -> Optional[datetime]:
        """Oldest row timestamp the organization may read from a retention-bearing federated table.

        Resolved once per table per query, and only when that table is actually printed, so ordinary
        queries never pay the organization load. Each table computes its own window, so the memo is
        keyed by Postgres table name rather than shared.
        """
        if table.retention_field is None:
            return None

        memo = self.context.postgres_retention_starts
        if table.postgres_table_name not in memo:
            memo[table.postgres_table_name] = table.retention_start(self.context.team, self.context.team_id)

        return memo[table.postgres_table_name]

    def _postgres_retention_floor(
        self,
        table_type: ast.TableType | ast.LazyTableType,
        node_type: ast.TableOrSelectType | None,
    ) -> ast.Expr | None:
        """Floor a retention-bearing federated scan, as a predicate in the enclosing select.

        The wrap in `_print_table_ref` repeats this so Postgres prunes on its own index, but that
        wrap is an optimization with its own preconditions. Enforcement cannot ride on it, so the
        floor is emitted here too and survives when the wrap does not apply. Prints as a literal
        rather than `now() - interval`, which would not survive the trip into Postgres.
        """
        from posthog.hogql.database.postgres_table import PostgresTable  # noqa: PLC0415

        if node_type is None or not isinstance(table_type, ast.TableType):
            return None
        table = table_type.table
        if not isinstance(table, PostgresTable) or table.retention_field is None:
            return None

        retention_start = self._postgres_retention_start(table)
        if retention_start is None:
            return None

        field_table_type = _table_filter_type(node_type)
        return ast.CompareOperation(
            op=ast.CompareOperationOp.GtEq,
            left=ast.Field(
                chain=[table.retention_field],
                type=ast.FieldType(name=table.retention_field, table_type=field_table_type),
            ),
            right=ast.Constant(value=retention_start),
            type=ast.BooleanType(),
        )

    def _prepare_select_columns(self, columns: Iterable[ast.Expr]) -> list[tuple[ast.Expr, str | None]]:
        columns = list(columns)

        def _alias_from_column_type(column: ast.Expr) -> str | None:
            column_type = getattr(column, "type", None)
            if isinstance(column_type, ast.FieldAliasType):
                return column_type.alias
            if isinstance(column_type, ast.FieldType):
                return column_type.name
            if isinstance(column_type, ast.ExpressionFieldType):
                return column_type.name
            return None

        # Gather all visible aliases, and/or the last hidden alias for each unique alias name.
        found_aliases: dict[str, ast.Alias] = {}
        for alias in reversed(columns):
            if isinstance(alias, ast.Alias):
                if not found_aliases.get(alias.alias, None) or not alias.hidden:
                    found_aliases[alias.alias] = alias

        prepared_columns: list[tuple[ast.Expr, str | None]] = []
        used_aliases: set[str] = set()
        for column in columns:
            printed_alias: str | None = None
            dropped_hidden_alias = False
            if isinstance(column, ast.Alias):
                # It's either a visible alias, or the last hidden alias with this name.
                if found_aliases.get(column.alias) == column:
                    if column.hidden:
                        # Make the hidden alias visible
                        column = cast(ast.Alias, clone_expr(column))
                        column.hidden = False
                    else:
                        # Always print visible aliases.
                        pass
                    printed_alias = column.alias
                else:
                    # Non-unique hidden alias. Skip.
                    dropped_hidden_alias = True
                    column = column.expr

            if printed_alias is None:
                printed_alias = _alias_from_column_type(column)

            if isinstance(column, ast.Call) and not dropped_hidden_alias:
                with self.context.timings.measure("printer"):
                    column_alias = safe_identifier(HogQLPrinter(context=self.context).visit(column))
                # ClickHouse rejects duplicate aliases for different expressions in the
                # same SELECT. This can happen after "*" expansion if a subquery already
                # exposes a generated expression name like `toDate(period_end)`.
                if column_alias not in used_aliases:
                    column = ast.Alias(alias=column_alias, expr=column)
                    printed_alias = column_alias
                else:
                    printed_alias = None
            prepared_columns.append((column, printed_alias))
            if printed_alias is not None:
                used_aliases.add(printed_alias)

        return prepared_columns

    def _print_select_columns(self, columns: Iterable[ast.Expr]) -> list[str]:
        return [self.visit(column) for column, _ in self._prepare_select_columns(columns)]

    def select_column_names(self, query: ast.SelectQuery) -> list[str]:
        # ClickHouse names an unaliased expression after the SQL it receives, with bound values inlined.
        names: list[str] = []
        for column, _ in self._prepare_select_columns(query.select):
            if isinstance(column, ast.Alias) and not column.hidden:
                names.append(column.alias)
                continue

            rendered = (
                f"({', '.join(self.visit(expression) for expression in column.exprs)})"
                if isinstance(column, ast.Tuple)
                else self.visit(column)
            )
            if re.search(r"%\([^)]*_sensitive\)s", rendered):
                raise QueryError("An expression that reads sensitive source data needs an explicit alias")
            names.append(substitute_params(rendered, self.context.values))
        return names

    def _get_extra_select_clauses(
        self,
        node: ast.SelectQuery,
        is_top_level_query: bool,
        part_of_select_union: bool,
        is_last_query_in_union: bool,
        space: str,
    ) -> list[str]:
        clauses: list[str] = []

        if self.context.output_format and is_top_level_query and (not part_of_select_union or is_last_query_in_union):
            clauses.append(f"FORMAT{space}{self.context.output_format}")

        # When self.settings exists, table-level settings are merged in visit() instead
        merged = (
            None
            if is_top_level_query and not self.context.emit_top_level_settings
            else self._merge_table_top_level_settings(node.settings)
            if is_top_level_query and not self.settings
            else node.settings
        )
        if merged is not None:
            printed = self._print_settings(merged)
            if printed is not None:
                clauses.append(printed)

        return clauses

    def _get_table_name(self, table: ast.TableType) -> str:
        return table.table.to_printed_clickhouse(self.context)

    def visit_property_type(self, type: ast.PropertyType) -> str:
        # Respect the joined-subquery projection: if the property has already been
        # projected through a subquery, defer to base which renders the subquery alias
        # correctly, rather than re-resolving against the original struct column.
        if type.joined_subquery is not None and type.joined_subquery_field_name is not None:
            return super().visit_property_type(type)

        # Struct columns (e.g. Parquet structs from the data warehouse) are backed by a ClickHouse
        # Tuple, not a JSON string. Emit chained tupleElement() calls instead of JSONExtractRaw(),
        # which ClickHouse rejects on Tuple arguments. Closes #58480.
        database_field = type.field_type.resolve_database_field(self.context)
        if isinstance(database_field, StructDatabaseField):
            expr = self.visit(type.field_type)
            for link in type.chain:
                expr = f"tupleElement({expr}, {self.context.add_value(str(link))})"
            return expr

        return super().visit_property_type(type)

    def visit_json_subcolumn_access(self, node: ast.JsonSubcolumnAccess) -> str:
        if isinstance(node.expr, ast.Field) and isinstance(node.expr.type, ast.FieldType):
            expr = super().visit_field_type(node.expr.type)
        else:
            expr = self.visit(node.expr)

        # The native table stores a dotted key as one path named with `%2E` (EVENTS_JSON_INSERT_SETTINGS), so a
        # dot inside one key must not read as a path separator. A Map stores its keys as sent, so the subcolumn
        # of one map key keeps its dots.
        segments = [key.replace(".", "%2E") for key in node.keys]
        if node.map_subcolumn is not None:
            segments.append(node.map_subcolumn)

        # An empty key is not a valid SQL identifier, so that path goes to getSubcolumn as a bound value. Every
        # other key prints as a direct subcolumn read: getSubcolumn() reads every subcolumn and filters afterwards.
        if any(not segment for segment in segments):
            return f"getSubcolumn({expr}, {self.context.add_value('.'.join(segments))})"

        for segment in segments:
            expr = f"{expr}.{escape_clickhouse_json_path(segment)}"
        return expr
