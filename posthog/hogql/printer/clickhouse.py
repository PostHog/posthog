import re
import dataclasses
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from typing import TYPE_CHECKING, ClassVar, Optional, cast
from uuid import UUID

from django.conf import settings as django_settings

from posthog.hogql import ast
from posthog.hogql.ast import AST, Constant, StringType
from posthog.hogql.constants import HogQLDialect, HogQLGlobalSettings, cap_flag_call_memory_settings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.direct_sql_table import DirectSQLTable
from posthog.hogql.database.models import (
    DANGEROUS_NoTeamIdCheckTable,
    DatabaseField,
    EventsRetentionTable,
    SavedQuery,
    StringJSONDatabaseField,
    StructDatabaseField,
    Table,
)
from posthog.hogql.database.s3_table import DataWarehouseTable, S3Table
from posthog.hogql.database.schema.events import EVENTS_TABLE_TYPES, EventsTable
from posthog.hogql.database.schema.flag_evaluations import FlagEvaluationsTable, flag_evaluations_coverage_start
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
from posthog.hogql.functions import ADD_OR_NULL_DATETIME_FUNCTIONS, FIRST_ARG_DATETIME_FUNCTIONS, find_hogql_aggregation
from posthog.hogql.functions.clickhouse.json import (
    JSON_FUNCTIONS,
    JSON_TYPED_PATH_FUNCTIONS,
    looks_like_clickhouse_type_name,
)
from posthog.hogql.functions.embed_text import resolve_embed_text
from posthog.hogql.functions.prompt_jev import is_decision_call
from posthog.hogql.functions.udfs import JSON_DROP_KEYS_CLICKHOUSE_NAME
from posthog.hogql.helpers.timestamp_visitor import parse_zoned_datetime_string
from posthog.hogql.printer.base import BasePrinter, get_channel_definition_dict, resolve_field_type
from posthog.hogql.printer.events_json_document import (
    event_document_matches_sql,
    event_document_sql,
    json_document_sql,
    matches_within_one_member,
    person_document_matches_sql,
    person_document_sql,
    wildcard_needs_json_text,
)
from posthog.hogql.printer.hogql import HogQLPrinter
from posthog.hogql.restricted_properties import (
    RESTRICTABLE_JSON_BLOB_COLUMNS,
    key_read_overlaps_restriction,
    restricted_feature_flag_names,
    restricted_property_keys_for_table_type,
)
from posthog.hogql.type_system import infer_tuple_access_constant_type, parse_sql_runtime_type
from posthog.hogql.visitor import GetFieldsTraverser, clone_expr

from posthog.clickhouse.client.connection import MAX_QUERY_SIZE_BYTES
from posthog.clickhouse.client.escape import placeholder_keys, substitute_params, substituted_size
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


def floor_at_start(table_type: ast.TableOrSelectType, field_name: str, start: datetime) -> ast.Expr:
    return ast.CompareOperation(
        op=ast.CompareOperationOp.GtEq,
        left=ast.Field(
            chain=[field_name], type=ast.FieldType(name=field_name, table_type=_table_filter_type(table_type))
        ),
        right=ast.Constant(value=start),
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


WHOLE_DOCUMENT_SEARCH_ERROR = (
    "Can't search the whole properties column. Use the properties you need, like properties.$current_url."
)


# The channel dictionary has no row for an empty domain, so a NULL key always misses. The `if` skips the lookups
# for a NULL key, because ClickHouse evaluates an `if` branch only for the rows that take it. Most sessions have no
# UTM source or medium, so this skips most lookups.
def _channel_source_lookup(channel_dict: str, attribute: str, key: str) -> str:
    exact = f"dictGetOrNull('{channel_dict}', '{attribute}', (coalesce({key}, ''), 'source'))"
    subdomain = f"dictGetOrNull('{channel_dict}', '{attribute}', (cutToFirstSignificantSubdomain(coalesce({key}, '')), 'source'))"
    return f"if(isNull({key}), NULL, coalesce({exact}, {subdomain}))"


def _channel_medium_lookup(channel_dict: str, attribute: str, key: str) -> str:
    return f"if(isNull({key}), NULL, dictGetOrNull('{channel_dict}', '{attribute}', (coalesce({key}, ''), 'medium')))"


# Some expansions print an argument more than once: comparisons of nullable sides, the channel lookups and
# convertCurrency. Each level of nesting multiplies the printed SQL, so a small query can make the printer build gigabytes.
# Every visit checks its printed size and the running total of its siblings' sizes, which stops the growth one level or
# one sibling past this budget. ClickHouse rejects a query over MAX_QUERY_SIZE_BYTES. The budget is twice that because
# a placeholder prints longer than most of its values.
MAX_PRINTED_SQL_LENGTH = 2 * MAX_QUERY_SIZE_BYTES
PRINTED_SQL_TOO_LARGE_ERROR = "This query is too large to run. Use fewer expressions, or nest them less deeply."

# A placeholder can repeat many times, so a small query can inline to gigabytes. ClickHouse rejects a query over
# MAX_QUERY_SIZE_BYTES, so a valid query never inlines to more than this.
MAX_SUBSTITUTED_SQL_BYTES = 2 * MAX_QUERY_SIZE_BYTES
SUBSTITUTED_SQL_TOO_LARGE_ERROR = "This query is too large to run. Use shorter values, or repeat them less."


def _group_type_index_of_blob(column_name: str) -> int | None:
    group_column_match = re.fullmatch(r"group(\d+)_properties", column_name)
    return int(group_column_match.group(1)) if group_column_match else None


class ClickHousePrinter(BasePrinter):
    DIALECT_NAME: ClassVar[HogQLDialect] = "clickhouse"
    _reads_native_events_table: bool = False
    _unmasked_blob_type: ast.FieldType | None = None
    _in_filter_condition: bool = False

    def __init__(
        self,
        context: HogQLContext,
        stack: list[AST] | None = None,
        settings: HogQLGlobalSettings | None = None,
        pretty: bool = False,
    ) -> None:
        super().__init__(context, stack, settings, pretty)
        # One entry per node being printed: the printed length of its children so far.
        self._printed_children_lengths: list[int] = []
        self._live_printed_length = 0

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
            return _channel_source_lookup(get_channel_definition_dict(), "type_if_paid", args[0])
        elif node.name == "lookupPaidMediumType":
            return _channel_medium_lookup(get_channel_definition_dict(), "type_if_paid", args[0])
        elif node.name == "lookupOrganicSourceType":
            return _channel_source_lookup(get_channel_definition_dict(), "type_if_organic", args[0])
        elif node.name == "lookupOrganicMediumType":
            return _channel_medium_lookup(get_channel_definition_dict(), "type_if_organic", args[0])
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

    @contextmanager
    def _printed_frame(self) -> Iterator[None]:
        self._printed_children_lengths.append(0)
        try:
            yield
        finally:
            self._live_printed_length -= self._printed_children_lengths.pop()

    def _check_printed_length(self, printed_length: int) -> None:
        # Every open node holds its finished children's strings until it joins them, so the budget covers all of them
        # together. Otherwise a deep chain of siblings, each just under the budget, would use gigabytes.
        if self._printed_children_lengths:
            self._printed_children_lengths[-1] += printed_length
            self._live_printed_length += printed_length
        if max(printed_length, self._live_printed_length) > MAX_PRINTED_SQL_LENGTH:
            raise QueryError(PRINTED_SQL_TOO_LARGE_ERROR)

    def visit(self, node: AST | None):
        if node is None:
            return ""
        with self._printed_frame():
            response = super().visit(node)
        # A join prints to a JoinExprResponse, and the select query that holds it is checked.
        if isinstance(response, str):
            # isascii() is constant time on CPython, so only non-ASCII output pays for the encode.
            self._check_printed_length(len(response) if response.isascii() else len(response.encode("utf-8")))
            # No open frame means this is the outermost visit. Not an empty stack: a caller that prints one
            # expression passes the query as the stack.
            if not self._printed_children_lengths:
                self._check_substituted_size(response)

        if len(self.stack) == 0 and self.settings:
            if not isinstance(node, ast.SelectQuery) and not isinstance(node, ast.SelectSetQuery):
                raise QueryError("Settings can only be applied to SELECT queries")
            merged = self._merge_table_top_level_settings(self.settings)
            if self.context.cap_flag_call_memory:
                cap_flag_call_memory_settings(merged)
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

        # A subquery inside a filter starts outside any filter: its select list runs for the rows its own filter keeps.
        with self._filter_condition(False):
            return super().visit_select_query(node)

    def _visit_filter_condition(self, node: ast.Expr) -> str:
        with self._filter_condition(True):
            return super()._visit_filter_condition(node)

    @contextmanager
    def _filter_condition(self, in_filter_condition: bool) -> Iterator[None]:
        previous = self._in_filter_condition
        self._in_filter_condition = in_filter_condition
        try:
            yield
        finally:
            self._in_filter_condition = previous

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
        if not self._document_read_is_allowed():
            raise QueryError(WHOLE_DOCUMENT_SEARCH_ERROR)
        if resolved_field.name == "properties":
            serialized = event_document_sql(
                field_sql,
                self._temporary_properties_sql(field_sql),
                self._document_feature_flags_sql(type, field_sql),
            )
        elif resolved_field.name == "person_properties":
            serialized = person_document_sql(field_sql)
        else:
            serialized = json_document_sql(field_sql)
        return serialized

    def _document_read_is_allowed(self) -> bool:
        """Whether the document being printed may be rebuilt where the query reads it.

        The native events table has no stored document, so the printer rebuilds one for every row the expression runs
        on. A filter and the arguments of an aggregate run on every row the query scans, so a search or a comparison
        of the document text there is rejected. A key read that no subcolumn answers, such as a restricted key or a
        JSON function with a computed key, still needs the rebuilt document and stays allowed. So does an aggregate
        that takes the document itself, such as `argMax(properties, timestamp)`, because no key can replace it.
        """
        index = len(self.stack) - 1
        if index >= 0 and isinstance(self.stack[index], ast.FieldType):
            index -= 1
        if index < 0:
            return True
        if isinstance(self.stack[index], ast.PropertyType):
            return True
        document = self.stack[index]
        reader, index = self._reader_of(index)
        if isinstance(reader, ast.Call) and reader.name == "toString" and len(reader.args) == 1:
            # On the legacy table `toString(properties)` is the stored document, so queries pass it to JSON functions.
            document = reader
            reader, index = self._reader_of(index)
        if isinstance(reader, ast.PropertyAccess):
            return True
        if isinstance(reader, ast.Call) and reader.name.startswith("JSON") and reader.args:
            first_arg = reader.args[0]
            while isinstance(first_arg, ast.Alias) and first_arg.hidden:
                first_arg = first_arg.expr
            if first_arg is document:
                return True
        if self._in_filter_condition:
            return False
        aggregate = self._enclosing_aggregate()
        if aggregate is None:
            return True
        # A tuple or an array only carries the document to the aggregate, as in `groupArray((uuid, properties))`.
        while isinstance(reader, (ast.Tuple, ast.Array)) or (
            isinstance(reader, ast.Call) and reader.name in ("tuple", "array")
        ):
            reader, index = self._reader_of(index)
        return reader is aggregate

    def _enclosing_aggregate(self) -> ast.Call | None:
        """The innermost aggregate whose arguments are being printed, within the query being printed."""
        for node in reversed(self.stack):
            if isinstance(node, ast.SelectQuery):
                return None
            if isinstance(node, ast.Call) and find_hogql_aggregation(node.name):
                return node
        return None

    def _reader_of(self, index: int) -> tuple[AST | None, int]:
        """The node that consumes `self.stack[index]`, and its index, past the hidden aliases in between."""
        index -= 1
        while index >= 0:
            node = self.stack[index]
            if not (isinstance(node, ast.Alias) and node.hidden):
                return node, index
            index -= 1
        return None, index

    def _temporary_properties_sql(self, properties_sql: str) -> str:
        prefix = properties_sql.removesuffix(self._print_identifier("properties"))
        return f"{prefix}{self._print_identifier(TEMPORARY_PROPERTIES_COLUMN)}"

    def _get_events_json_document_search(self, node: ast.CompareOperation) -> str | None:
        """Print a LIKE search of a whole native events document as a search of its names and values.

        Building the document text for every row costs several times more than the search itself.
        """
        function_name = {
            ast.CompareOperationOp.Like: "like",
            ast.CompareOperationOp.NotLike: "like",
            ast.CompareOperationOp.ILike: "ilike",
            ast.CompareOperationOp.NotILike: "ilike",
        }.get(node.op)
        if function_name is None or not isinstance(node.right, ast.Constant) or not isinstance(node.right.value, str):
            return None
        if not matches_within_one_member(node.right.value):
            return None

        document = node.left
        if isinstance(document, ast.Call) and document.name == "toString" and len(document.args) == 1:
            document = document.args[0]
        while isinstance(document, ast.Alias) and document.hidden:
            document = document.expr
        if not isinstance(document, ast.Field) or not isinstance(document.type, ast.FieldType):
            return None
        resolved_field = self._events_json_document_field(document.type)
        if resolved_field is None or self._restricted_blob_keys(document.type, resolved_field.name):
            return None

        pattern = self.visit(node.right)
        in_json_text = wildcard_needs_json_text(node.right.value)

        def matches(text_sql: str) -> str:
            return f"{function_name}({text_sql}, {pattern})"

        field_sql = super().visit_field_type(document.type)
        if resolved_field.name == "properties":
            feature_flags_sql = self._visible_feature_flags_sql(field_sql, restricted_flags=[])
            search = event_document_matches_sql(
                field_sql,
                self._temporary_properties_sql(field_sql),
                feature_flags_sql,
                matches,
                in_json_text=in_json_text,
            )
        elif resolved_field.name == "person_properties":
            search = person_document_matches_sql(field_sql, matches, in_json_text=in_json_text)
        else:
            return None
        is_negated = node.op in (ast.CompareOperationOp.NotLike, ast.CompareOperationOp.NotILike)
        return f"not({search})" if is_negated else search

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
        if document_search := self._get_events_json_document_search(node):
            return document_search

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

    @staticmethod
    def _check_type_name_arg(function_name: str, position: str, type_arg: ast.Expr) -> None:
        # Only literals are checked: ClickHouse also accepts expressions that it folds to a constant string.
        if (
            isinstance(type_arg, ast.Constant)
            and isinstance(type_arg.value, str)
            and not looks_like_clickhouse_type_name(type_arg.value)
        ):
            raise QueryError(
                f"The {position} argument of {function_name} must be a ClickHouse data type, such as 'String' or "
                f"'Array(Int64)'. '{type_arg.value}' is not a data type."
            )

    def visit_call(self, node: ast.Call):
        if is_decision_call(node.name):
            raise QueryError(f"{node.name} must run through the HogQL query executor. It cannot be embedded in SQL.")
        # Direct property reads keep their stored strings here even when metadata reports a different type.
        if (
            node.name in ("toFloatOrZero", "toIntOrZero")
            and node.args
            and node.args[0].type is not None
            and not isinstance(node.args[0].type, ast.PropertyType)
        ):
            first_type = node.args[0].type.resolve_constant_type(self.context)
            if not isinstance(first_type, (ast.StringType, ast.UnknownType)):
                # OrZero parsers require String inputs even when a projection exposes another scalar type.
                node = dataclasses.replace(node, args=[ast.Call(name="toString", args=[node.args[0]]), *node.args[1:]])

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
        # ClickHouse reports a malformed type name as SYNTAX_ERROR, which we treat as our own bad SQL.
        if node.name in JSON_TYPED_PATH_FUNCTIONS and len(node.args) >= 2:
            self._check_type_name_arg(node.name, "last", node.args[-1])
        elif node.name == "defaultValueOfTypeName" and node.args:
            self._check_type_name_arg(node.name, "first", node.args[0])

        return super().visit_call(node)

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

    def _flag_evaluations_coverage_floor(
        self,
        table_type: ast.TableType | ast.LazyTableType,
        node_type: ast.TableOrSelectType | None,
    ) -> ast.Expr | None:
        # The TTL drops a monthly partition only when its newest row expires, so the table holds up to a month of rows
        # older than the coverage start. This floor hides them from every read: a direct query, an events scan that
        # HogQL moved to this table, and the union's flag_evaluations branch.
        if (
            not self.context.apply_events_retention_floor
            or node_type is None
            or not isinstance(table_type, ast.TableType)
            or not isinstance(table_type.table, FlagEvaluationsTable)
        ):
            return None
        return floor_at_start(
            node_type,
            table_type.table.events_retention_field,
            flag_evaluations_coverage_start(self.context.flag_calls_now()),
        )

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

        return floor_at_start(node_type, table.retention_field, retention_start)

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
        # The columns print one by one outside any node, so one frame makes the budget cover all of them together.
        with self._printed_frame():
            return self._select_column_names(query)

    def _select_column_names(self, query: ast.SelectQuery) -> list[str]:
        # ClickHouse names an unaliased expression after the SQL it receives, with bound values inlined.
        names: list[str] = []
        names_size = 0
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
            names_size = self._check_substituted_size(rendered, names_size)
            values = {key: self.context.values[key] for key in placeholder_keys(rendered) if key in self.context.values}
            names.append(substitute_params(rendered, values))
        return names

    def _check_substituted_size(self, printed: str, size_so_far: int = 0) -> int:
        size = size_so_far + substituted_size(printed, self.context.values)
        if size > MAX_SUBSTITUTED_SQL_BYTES:
            raise QueryError(SUBSTITUTED_SQL_TOO_LARGE_ERROR)
        return size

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
